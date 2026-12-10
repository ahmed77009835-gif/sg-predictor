# -*- coding: utf-8 -*-
"""
predictor.py - توقعات تلقائية لموقع SG International Predictions

التشغيل:
    py predictor.py              -> يحلل المباريات القادمة (3 أيام) ويعرض التوقعات ثم يسألك قبل الإرسال
    py predictor.py --days 7     -> مباريات 7 أيام قادمة
    py predictor.py --yes        -> يرسل بدون سؤال
    py predictor.py --overwrite  -> يعدّل حتى المباريات اللي توقعتها بنفسك
    py predictor.py --picks picks.json  -> يرسل توقعات جاهزة من ملف (تحليل Claude)

لا يحتاج أي مكتبات إضافية. يحفظ اسم المستخدم والرمز في config.json على جهازك فقط.
"""
import sys, os, json, math, time, argparse, getpass, difflib, unicodedata, re
import urllib.request, urllib.error, http.cookiejar
from datetime import datetime, timezone, timedelta

HIDDEN = sys.stdout is None  # started with pyw (no window)
if HIDDEN:
    _log = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "watch_log.txt"), "a",
                encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def keep_awake(on):
    """Windows only: stop the PC from sleeping while a prediction is coming up."""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


_instance_lock = None


def single_instance():
    global _instance_lock
    import socket
    _instance_lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _instance_lock.bind(("127.0.0.1", 47831))
        return True
    except OSError:
        return False

BASE = "https://sg-tournament-396x.onrender.com/api/v2"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
CACHE = os.path.join(HERE, "cache")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"


# ----------------------------------------------------------------- API
class Api:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.token = None

    def call(self, method, path, body=None, retries=3):
        url = BASE + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        for attempt in range(retries):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Accept", "application/json")
            req.add_header("User-Agent", UA)
            req.add_header("Origin", "https://sg-tournament-396x.onrender.com")
            req.add_header("Referer", "https://sg-tournament-396x.onrender.com/")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            if self.token:
                req.add_header("Authorization", "Bearer " + self.token)
            try:
                with self.op.open(req, timeout=90) as r:
                    txt = r.read().decode("utf-8")
                    return json.loads(txt) if txt.strip() else {}
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")[:300]
                if e.code in (502, 503, 504) and attempt < retries - 1:
                    time.sleep(5); continue
                raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {msg}")
            except urllib.error.URLError as e:
                if attempt < retries - 1:
                    time.sleep(5); continue
                raise RuntimeError(f"{method} {path} -> {e}")

    def get(self, path):
        res = self.call("GET", path)
        if path.endswith("/players") and isinstance(res, dict):
            normalize_positions(res.get("players", []))
            remember_names(res.get("players", []))
        return res

    def login(self, username, pin):
        u = re.sub(r"\s+", " ", unicodedata.normalize("NFC", username)).strip()
        u = u.replace("‏", "").replace("‎", "")
        variants = [u]
        alefs = "اأإآ"
        words = u.split(" ")
        if words and words[0][:1] in alefs:
            for a in alefs:
                v = " ".join([a + words[0][1:]] + words[1:])
                if v not in variants:
                    variants.append(v)
        res, last = None, None
        for v in variants:
            try:
                res = self.call("POST", "/auth/login", {"username": v, "pin": pin.strip(), "locale": "ar"})
                break
            except RuntimeError as e:
                last = e
                if "LOGIN_INVALID" not in str(e):
                    raise
        if res is None:
            if os.path.exists(CONFIG):
                os.remove(CONFIG)
            raise RuntimeError("Wrong username or PIN. Run again and re-type them "
                               "(username exactly as on the site, PIN = the numbers you log in with).")
        if isinstance(res, dict):
            for k in ("token", "accessToken", "access_token", "jwt"):
                if isinstance(res.get(k), str):
                    self.token = res[k]
        st = self.get("/status")
        if not st.get("user"):
            raise RuntimeError("Login failed - check username / pin in config.json")
        return st


POS_CODES = {"G": "Goalkeeper", "GK": "Goalkeeper", "D": "Defender", "DF": "Defender",
             "M": "Midfielder", "MF": "Midfielder", "F": "Attacker", "FW": "Attacker", "A": "Attacker"}
FULL_POS = ("Goalkeeper", "Defender", "Midfielder", "Attacker")


def remember_names(players):
    fn = os.path.join(CACHE, "names.json")
    try:
        known = json.load(open(fn, encoding="utf-8"))
    except Exception:
        known = {}
    changed = False
    for p in players:
        key = " ".join(norm(p.get("name", "")))
        if key and known.get(key) != str(p.get("id")):
            known[key] = str(p.get("id"))
            changed = True
    if changed:
        os.makedirs(CACHE, exist_ok=True)
        json.dump(known, open(fn, "w", encoding="utf-8"), ensure_ascii=False)


def name_to_id(name):
    try:
        known = json.load(open(os.path.join(CACHE, "names.json"), encoding="utf-8"))
    except Exception:
        return None
    return known.get(" ".join(norm(name)))


def normalize_positions(players):
    """Once line-ups are out the site may send short codes (G/D/M/F) or nothing.
    Convert them, and remember each player's position so it is never lost."""
    fn = os.path.join(CACHE, "positions.json")
    try:
        known = json.load(open(fn, encoding="utf-8"))
    except Exception:
        known = {}
    changed = False
    for p in players:
        pid = str(p.get("id"))
        pos = p.get("position")
        if isinstance(pos, str) and pos.strip().upper() in POS_CODES:
            pos = POS_CODES[pos.strip().upper()]
        if pos in FULL_POS:
            if known.get(pid) != pos:
                known[pid] = pos
                changed = True
        else:
            pos = known.get(pid)
        p["position"] = pos
    if changed:
        os.makedirs(CACHE, exist_ok=True)
        json.dump(known, open(fn, "w", encoding="utf-8"))


def load_config():
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    print("First run: enter your site login (saved only on this computer in config.json)")
    u = input("Username: ").strip()
    p = getpass.getpass("PIN (hidden while typing): ").strip()
    cfg = {"username": u, "pin": p}
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def cached(api, path, name):
    os.makedirs(CACHE, exist_ok=True)
    fn = os.path.join(CACHE, name)
    if os.path.exists(fn):
        with open(fn, encoding="utf-8") as f:
            return json.load(f)
    data = api.get(path)
    with open(fn, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    time.sleep(0.2)
    return data


# ----------------------------------------------------------------- helpers
def parse_t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(fc|cf|ac|as|ssc|afc|sc|cp|kv|vfb|club|de|calcio|1\.)\b", " ", s)
    return re.sub(r"[^a-z0-9 ]", " ", s).split()


def poisson(k, lam):
    return math.exp(-lam) * lam ** k / math.factorial(k)


# ----------------------------------------------------------------- ClubElo (free, no key)
ELO_ALIASES = {
    "manchester united": "Man United", "manchester city": "Man City", "atletico madrid": "Atletico",
    "paris saint germain": "Paris SG", "bayern munchen": "Bayern", "inter": "Inter", "as roma": "Roma",
    "ac milan": "Milan", "nottingham forest": "Forest", "tottenham": "Tottenham", "athletic club": "Bilbao",
    "deportivo la coruna": "Depor", "club brugge kv": "Brugge", "sporting cp": "Sporting",
    "wolves": "Wolves", "newcastle": "Newcastle", "real sociedad": "Sociedad", "celta vigo": "Celta",
    "rayo vallecano": "Rayo Vallecano", "borussia dortmund": "Dortmund", "bayer leverkusen": "Leverkusen",
    "eintracht frankfurt": "Frankfurt", "vfb stuttgart": "Stuttgart", "psv eindhoven": "PSV",
    "sabah fa": "Sabah", "fc porto": "Porto", "sl benfica": "Benfica", "benfica": "Benfica",
    "red bull salzburg": "Salzburg", "olympiakos piraeus": "Olympiakos", "fc copenhagen": "FC Kobenhavn",
    "union st. gilloise": "St Gillis", "real betis": "Betis", "deportivo alaves": "Alaves",
}


def load_elo():
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    fn = os.path.join(CACHE, f"elo_{day}.csv")
    os.makedirs(CACHE, exist_ok=True)
    txt = None
    if os.path.exists(fn):
        txt = open(fn, encoding="utf-8").read()
    else:
        for url in (f"https://api.clubelo.com/{day}", f"http://api.clubelo.com/{day}", f"http://clubelo.com/API/{day}"):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                txt = urllib.request.urlopen(req, timeout=40).read().decode("utf-8")
                open(fn, "w", encoding="utf-8").write(txt)
                break
            except Exception:
                txt = None
    if not txt:
        print("  (ClubElo not reachable - using site results only)")
        return {}
    elo = {}
    for line in txt.splitlines()[1:]:
        p = line.split(",")
        if len(p) > 4:
            try:
                elo[p[1]] = float(p[4])
            except ValueError:
                pass
    return elo


def match_elo(name, elo):
    if not elo:
        return None
    key = " ".join(norm(name))
    raw = (name or "").lower()
    if raw in ELO_ALIASES and ELO_ALIASES[raw] in elo:
        return elo[ELO_ALIASES[raw]]
    if name in elo:
        return elo[name]
    names = list(elo)
    normed = {" ".join(norm(n)): n for n in names}
    if key in normed:
        return elo[normed[key]]
    best = difflib.get_close_matches(key, list(normed), n=1, cutoff=0.72)
    if best:
        return elo[normed[best[0]]]
    for w in key.split():
        if len(w) >= 5:
            hits = [n for k, n in normed.items() if w in k.split()]
            if len(hits) == 1:
                return elo[hits[0]]
    return None


# ----------------------------------------------------------------- team model
class TeamModel:
    """Poisson attack/defence ratings from this season's results (time-weighted)."""

    def __init__(self, fixtures, now):
        self.games = []
        for f in fixtures:
            if f.get("status") == "finished" and f.get("result_home_goals") is not None:
                t = parse_t(f["kickoff_at"])
                age = max(0.0, (now - t).total_seconds() / 86400)
                self.games.append(dict(h=f["home_team_id"], a=f["away_team_id"],
                                       hg=f["result_home_goals"], ag=f["result_away_goals"],
                                       w=0.5 ** (age / 90), t=t))
        teams = {g["h"] for g in self.games} | {g["a"] for g in self.games}
        self.att = {t: 1.0 for t in teams}
        self.dfn = {t: 1.0 for t in teams}
        self.n = {t: 0 for t in teams}
        for g in self.games:
            self.n[g["h"]] += 1; self.n[g["a"]] += 1
        self.bh, self.ba = 1.5, 1.2
        self._fit()

    def _fit(self, k=7.0):
        G = self.games
        if not G:
            return
        for _ in range(60):
            fa = {t: [k, k] for t in self.att}
            for g in G:
                fa[g["h"]][0] += g["w"] * g["hg"]; fa[g["h"]][1] += g["w"] * self.bh * self.dfn[g["a"]]
                fa[g["a"]][0] += g["w"] * g["ag"]; fa[g["a"]][1] += g["w"] * self.ba * self.dfn[g["h"]]
            self.att = {t: v[0] / v[1] for t, v in fa.items()}
            fd = {t: [k, k] for t in self.dfn}
            for g in G:
                fd[g["h"]][0] += g["w"] * g["ag"]; fd[g["h"]][1] += g["w"] * self.ba * self.att[g["a"]]
                fd[g["a"]][0] += g["w"] * g["hg"]; fd[g["a"]][1] += g["w"] * self.bh * self.att[g["h"]]
            self.dfn = {t: v[0] / v[1] for t, v in fd.items()}
            sw = sum(g["w"] for g in G)
            self.bh = sum(g["w"] * g["hg"] for g in G) / max(1e-9, sum(g["w"] * self.att[g["h"]] * self.dfn[g["a"]] for g in G))
            self.ba = sum(g["w"] * g["ag"] for g in G) / max(1e-9, sum(g["w"] * self.att[g["a"]] * self.dfn[g["h"]] for g in G))

    def lam(self, h, a):
        return (self.bh * self.att.get(h, 1) * self.dfn.get(a, 1),
                self.ba * self.att.get(a, 1) * self.dfn.get(h, 1))

    def similar_opponent_factor(self, team, opp):
        """How 'team' scored vs past opponents with a profile (attack/defence) close to 'opp'."""
        if opp not in self.att:
            return 1.0, 0
        po = (math.log(self.att[opp]), math.log(self.dfn[opp]))
        rows = []
        for g in self.games:
            if g["h"] == team:
                o, gf, exp = g["a"], g["hg"], self.lam(g["h"], g["a"])[0]
            elif g["a"] == team:
                o, gf, exp = g["h"], g["ag"], self.lam(g["h"], g["a"])[1]
            else:
                continue
            d = math.hypot(math.log(self.att[o]) - po[0], math.log(self.dfn[o]) - po[1])
            rows.append((d, math.log((gf + 0.5) / (exp + 0.5)), o == opp))
        rows.sort(key=lambda r: r[0])
        near = [r for r in rows if r[0] < 0.35 or r[2]][:5]
        if not near:
            return 1.0, 0
        r = sum(x[1] for x in near) / len(near)
        return max(0.8, min(1.25, math.exp(0.4 * r))), len(near)

    def form(self, team, k=5):
        gs = [g for g in self.games if team in (g["h"], g["a"])]
        gs.sort(key=lambda g: g["t"])
        out = ""
        for g in gs[-k:]:
            gf, ga = (g["hg"], g["ag"]) if g["h"] == team else (g["ag"], g["hg"])
            out += "W" if gf > ga else ("D" if gf == ga else "L")
        return out or "-"


def expected_goals(model, elo, f):
    h, a = f["home_team_id"], f["away_team_id"]
    sh, sa = model.lam(h, a)
    eh, ea = match_elo(f["home_name"], elo), match_elo(f["away_name"], elo)
    if eh is not None and ea is not None:
        d = (eh - ea + 65) / 200.0
        d = max(-3.2, min(3.2, d))
        tot = 2.6 + 0.25 * abs(d)
        lh_e, la_e = max(0.2, (tot + d) / 2), max(0.2, (tot - d) / 2)
        n = min(model.n.get(h, 0), model.n.get(a, 0))
        w = n / (n + 6.0)
        lh = math.exp(w * math.log(sh) + (1 - w) * math.log(lh_e))
        la = math.exp(w * math.log(sa) + (1 - w) * math.log(la_e))
    else:
        lh, la = sh, sa
    fh, nh = model.similar_opponent_factor(h, a)
    fa, na = model.similar_opponent_factor(a, h)
    return lh * fh, la * fa, (eh, ea, nh, na)


def score_grid(lh, la, rho=-0.08, N=8):
    g = {}
    for i in range(N):
        for j in range(N):
            p = poisson(i, lh) * poisson(j, la)
            if i == 0 and j == 0: p *= 1 - lh * la * rho
            elif i == 0 and j == 1: p *= 1 + lh * rho
            elif i == 1 and j == 0: p *= 1 + la * rho
            elif i == 1 and j == 1: p *= 1 - rho
            g[(i, j)] = p
    s = sum(g.values())
    return {k: v / s for k, v in g.items()}


def best_score(grid, pts_exact, pts_outcome):
    ph = sum(p for (i, j), p in grid.items() if i > j)
    pd = sum(p for (i, j), p in grid.items() if i == j)
    pa = 1 - ph - pd
    best, bv = None, -1
    for (i, j), p in grid.items():
        po = ph if i > j else (pd if i == j else pa)
        v = p * pts_exact + po * pts_outcome
        if v > bv:
            best, bv = (i, j), v
    return best, (ph, pd, pa), bv


def rule_points(rules, f):
    base = {r["code"]: r["points"] for r in rules.get("rules", []) if r.get("is_enabled")}
    ko = parse_t(f["kickoff_at"])
    out = dict(base)
    rr = [r for r in rules.get("ruleRounds", []) if str(r["competition_id"]) == str(f["competition_id"])
          and parse_t(r["from_kickoff"]) <= ko]
    for code in set(r["rule_code"] for r in rr):
        last = max((r for r in rr if r["rule_code"] == code), key=lambda r: parse_t(r["from_kickoff"]))
        out[code] = last["points"]
    return out


# ----------------------------------------------------------------- players
POS_GOAL = {"Attacker": 1.0, "Midfielder": 0.42, "Defender": 0.12, "Goalkeeper": 0.0}
POS_AST = {"Attacker": 0.75, "Midfielder": 1.0, "Defender": 0.35, "Goalkeeper": 0.01}
POS_MOTM = {"Attacker": 1.0, "Midfielder": 0.9, "Defender": 0.55, "Goalkeeper": 0.35}


class PlayerHistory:
    def __init__(self, api, fixtures, team_ids, per_team=6):
        self.motm, self.starts, self.apps, self.goals, self.assists = {}, {}, {}, {}, {}
        self.team_games = {}
        fin = [f for f in fixtures if f.get("status") == "finished"]
        for f in fin:
            m = f.get("man_of_match_player_id")
            if m:
                self.motm[str(m)] = self.motm.get(str(m), 0) + 1
        fin.sort(key=lambda f: f["kickoff_at"], reverse=True)
        todo = {}
        for t in team_ids:
            mine = [f for f in fin if t in (f["home_team_id"], f["away_team_id"])][:per_team]
            self.team_games[t] = len(mine)
            for f in mine:
                todo[f["id"]] = f
        print(f"  reading lineups of {len(todo)} past matches (cached after first run)...")
        for fid in todo:
            try:
                data = cached(api, f"/fixtures/{fid}/players", f"players_{fid}.json")
            except Exception:
                continue
            for p in data.get("players", []):
                pid = str(p["id"])
                if p.get("own_goal"):
                    continue
                if p.get("in_lineup") or p.get("is_starter"):
                    self.apps[pid] = self.apps.get(pid, 0) + 1
                if p.get("is_starter"):
                    self.starts[pid] = self.starts.get(pid, 0) + 1
                for k, store in (("goals", self.goals), ("assists", self.assists)):
                    v = p.get(k)
                    if isinstance(v, (int, float)):
                        store[pid] = store.get(pid, 0) + v


def player_weights(players, team_id, hist, kind):
    tbl = {"goal": POS_GOAL, "ast": POS_AST, "motm": POS_MOTM}[kind]
    ps = [p for p in players if p["team_id"] == team_id and not p.get("own_goal") and p.get("available", True)]
    lineup_known = any(p.get("is_starter") for p in ps)
    ng = max(1, hist.team_games.get(team_id, 0))
    out = []
    for p in ps:
        pid = str(p["id"])
        pos = p.get("position")
        if pos == "Goalkeeper" and kind in ("goal", "ast"):
            continue
        w = tbl.get(pos, 0.05)
        num = p.get("squad_number") or 99
        if pos in ("Attacker", "Midfielder") and num in (7, 9, 10, 11):
            w *= 1.25
        if lineup_known:
            w *= 1.0 if p.get("is_starter") else 0.15
        elif hist.team_games.get(team_id, 0) >= 2 and hist.starts:
            share = hist.starts.get(pid, 0) / ng
            w *= 0.08 + share
        else:
            num = p.get("squad_number") or 99
            w *= 1.3 if num in (7, 9, 10, 11) else (1.0 if num <= 23 else 0.5)
        m = hist.motm.get(pid, 0)
        g, a = hist.goals.get(pid, 0), hist.assists.get(pid, 0)
        if kind == "goal":
            w *= (1 + 0.35 * m) * (1 + 0.6 * g / ng * 3)
        elif kind == "ast":
            w *= (1 + 0.3 * m) * (1 + 0.6 * a / ng * 3)
        else:
            w *= (1 + 0.8 * m) * (1 + 0.4 * (g + a) / ng * 3)
        if w > 0:
            out.append([w, p])
    out.sort(key=lambda x: -x[0])
    return out


def pick_n(weighted, n, decay=0.3, avoid=None):
    pool = [[w * (0.7 if avoid and str(p["id"]) in avoid else 1), p] for w, p in weighted]
    chosen = {}
    for _ in range(n):
        if not pool:
            break
        pool.sort(key=lambda x: -x[0])
        w, p = pool[0]
        chosen[str(p["id"])] = chosen.get(str(p["id"]), [p, 0])
        chosen[str(p["id"])][1] += 1
        pool[0][0] = w * decay
    return list(chosen.values())


# ----------------------------------------------------------------- picks file (manual / Claude analysis)
def find_player(players, name):
    p = _find_player(players, name)
    if p is not None and p.get("available") is False:
        why = (p.get("availability") or {}).get("reason") or "unavailable"
        print(f"   !! {p['name']} is OUT ({why}) - replacing")
        return None
    return p


def _find_player(players, name):
    p = _find_player_by_name(players, name)
    if p is not None:
        return p
    pid = name_to_id(name)                     # same player seen earlier under another spelling
    if pid:
        for c in players:
            if str(c.get("id")) == pid and not c.get("own_goal"):
                return c
    return None


def _same_person(q, t):
    """'julian alvarez' ~ 'j alvarez', 'alejandro baena rodriguez' ~ 'alex baena', 'alexander sorloth' ~ 'a sorloth'."""
    qs, ts = [w for w in q if len(w) > 2], [w for w in t if len(w) > 2]
    common = set(qs) & set(ts)
    if not common:
        return False
    rest_q = [w for w in q if w not in common]
    rest_t = [w for w in t if w not in common]
    if not rest_q or not rest_t:
        return True
    return rest_q[0][0] == rest_t[0][0]


def _find_player_by_name(players, name):
    cands = [p for p in players if not p.get("own_goal")]
    q = norm(name)
    if not q:
        return None
    exactish = [p for p in cands if norm(p["name"]) and _same_person(q, norm(p["name"]))]
    if len(exactish) == 1 and " ".join(norm(exactish[0]["name"])) != " ".join(q):
        pass  # fall through to the normal scoring, which will also see it
    qkey = " ".join(q)
    best, bs = None, 0.0
    for p in cands:
        t = norm(p["name"])
        if not t:
            continue
        key = " ".join(t)
        if key == qkey:
            return p
        s = 0.0
        long_q = [w for w in q if len(w) > 1]
        if long_q and all(any(w == x or (len(w) > 3 and difflib.SequenceMatcher(None, w, x).ratio() > 0.85) for x in t) for w in long_q):
            s = 0.9
            inits = [w for w in q if len(w) == 1]
            if inits and not any(x.startswith(inits[0]) for x in t if x not in long_q):
                s = 0.6
        elif _same_person(q, t):
            s = 0.85
        else:
            s = difflib.SequenceMatcher(None, qkey, key).ratio() * 0.8
        if s > bs:
            best, bs = p, s
    return best if bs >= 0.7 else None


def find_fixture(fixtures, text):
    parts = re.split(r"\s+(?:v|vs|-|ضد)\s+", text, maxsplit=1)
    best, bs = None, 0
    for f in fixtures:
        s = difflib.SequenceMatcher(None, " ".join(norm(parts[0])), " ".join(norm(f["home_name"]))).ratio()
        if len(parts) > 1:
            s += difflib.SequenceMatcher(None, " ".join(norm(parts[1])), " ".join(norm(f["away_name"]))).ratio()
        if s > bs:
            best, bs = f, s
    return best if bs > (1.2 if len(parts) > 1 else 0.6) else None


# ----------------------------------------------------------------- main
def build_body(hg, ag, qual, motm, scorers, assists):
    return {
        "homeGoals": hg, "awayGoals": ag, "qualifierTeamId": qual,
        "manOfMatchPlayerId": int(motm["id"]) if motm else None,
        "scorers": [{"playerId": int(p["id"]), "goals": c} for p, c in scorers],
        "assists": [{"playerId": int(p["id"]), "assists": c} for p, c in assists],
    }


def needs_qualifier(f):
    return bool(f.get("tie_id") or f.get("stage_code")) and f.get("competition_type") == "cup"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=3)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--picks")
    ap.add_argument("--squads", action="store_true", help="save available/injured players of upcoming matches to squads.txt")
    ap.add_argument("--watch", action="store_true", help="stay running; predict every match X minutes before kickoff")
    ap.add_argument("--before", type=float, default=10, help="minutes before kickoff for --watch (default 10)")
    ap.add_argument("--exact", action="store_true", help="watch: only submit Claude's picks exactly, never predict or replace players")
    ap.add_argument("--model", action="store_true", help="build player_model.txt (scorer/assist probabilities) and exit")
    ap.add_argument("--setup-wake", action="store_true", help="one-time: allow the PC to wake itself from sleep")
    args = ap.parse_args()

    if args.setup_wake:
        return setup_wake()
    cfg = load_config()
    api = Api()
    print("Connecting (the site may take ~30s to wake up)...")
    st = api.login(cfg["username"], cfg["pin"])
    print("Logged in as user #", st["user"]["id"])

    fixtures = api.get("/fixtures")["fixtures"]
    rules = api.get("/rules")
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=args.days)

    def open_fx(f):
        ko = parse_t(f.get("kickoff_at"))
        return (f.get("status") == "scheduled" and ko and not f.get("lock", {}).get("locked")
                and ko <= horizon and not f.get("date_pending"))

    targets = [f for f in fixtures if open_fx(f)]
    if not args.overwrite and not args.picks:
        targets = [f for f in targets if not (f.get("prediction_status") or {}).get("predicted")]
    targets.sort(key=lambda f: f["kickoff_at"])

    if args.model:
        n = update_player_model(api, [f for f in fixtures if open_fx(f)])
        print(f"Saved player model for {n} matches to player_model.txt")
        return
    if args.squads:
        n = write_squads(api, [f for f in fixtures if open_fx(f)])
        print(f"Saved {n} matches to squads.txt  -> send this file to Claude")
        return

    picks = load_picks(args.picks)
    if args.watch:
        return watch(api, cfg, args, picks)

    plans = []
    if args.picks:
        openf = [f for f in fixtures if f.get("status") == "scheduled" and not f.get("lock", {}).get("locked")]
        for pk in picks:
            f = find_fixture(openf, pk["match"])
            if not f:
                print("!! match not found:", pk["match"]); continue
            players = api.get(f"/fixtures/{f['id']}/players")["players"]
            plans.append((f, plan_from_pick(f, pk, players), "", players))
    else:
        if not targets:
            print("No open matches to predict in the next", args.days, "days.")
            return
        print(f"{len(targets)} matches to predict. Building model...")
        ctx = build_context(api, fixtures, targets, now)
        for f in targets:
            players = api.get(f"/fixtures/{f['id']}/players")["players"]
            body, note = plan_auto(f, players, rules, ctx)
            plans.append((f, body, note, players))

    show_and_submit(api, plans, ask=not args.yes)


# ----------------------------------------------------------------- planning
class _NoHist:
    motm, starts, goals, assists, team_games = {}, {}, {}, {}, {}


def load_picks(path):
    if not path:
        return []
    if not os.path.isabs(path):
        path = os.path.join(HERE, path)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def lineup_known(players, team_id):
    return any(p.get("is_starter") for p in players if p["team_id"] == team_id)


def resolve(players, name, f):
    """find player; reject injured, and reject non-starters once the official XI is out."""
    p = find_player(players, name)
    if p is None:
        if _find_player(players, name) is None:
            print(f"   ?? not found: {name}")
        return None
    if lineup_known(players, p["team_id"]) and not p.get("is_starter"):
        print(f"   !! {p['name']} is NOT in the starting XI - replacing")
        return None
    return p


def plan_exact(f, pk, players):
    """Submit Claude's pick exactly as written - no replacements, no auto-fill."""
    hg, ag = [int(x) for x in str(pk["score"]).replace(":", "-").split("-")]
    sc, asv = {}, {}
    for names, store in ((pk.get("scorers", []), sc), (pk.get("assists", []), asv)):
        for nm in names:
            p = _find_player(players, nm)
            if p: store.setdefault(p["id"], [p, 0])[1] += 1
            else: print(f"   ?? not found on site, skipped: {nm}")
    motm = _find_player(players, pk["motm"]) if pk.get("motm") else None
    qual = int(f["home_team_id"] if hg >= ag else f["away_team_id"]) if needs_qualifier(f) else None
    return build_body(hg, ag, qual, motm, list(sc.values()), list(asv.values()))


def plan_from_pick(f, pk, players):
    hg, ag = [int(x) for x in str(pk["score"]).replace(":", "-").split("-")]
    sc, asv = {}, {}
    for nm in pk.get("scorers", []):
        p = resolve(players, nm, f)
        if p: sc.setdefault(p["id"], [p, 0])[1] += 1
    for nm in pk.get("assists", []):
        p = resolve(players, nm, f)
        if p: asv.setdefault(p["id"], [p, 0])[1] += 1
    for store, kind in ((sc, "goal"), (asv, "ast")):
        for tid, need in ((f["home_team_id"], hg), (f["away_team_id"], ag)):
            have = sum(c for p, c in store.values() if p["team_id"] == tid)
            # drop extras if a team got more picks than its goals
            if have > need:
                for k in [k for k, (p, c) in store.items() if p["team_id"] == tid][need:]:
                    store.pop(k)
                have = need
            if have < need:
                for p, c in pick_n(player_weights(players, tid, _NoHist, kind), need - have):
                    store.setdefault(p["id"], [p, 0])[1] += c
                    print(f"   -> auto-filled {kind}: {p['name']}")
    motm = resolve(players, pk["motm"], f) if pk.get("motm") else None
    if motm is None:
        win = f["home_team_id"] if hg >= ag else f["away_team_id"]
        mw = player_weights(players, win, _NoHist, "motm")
        motm = mw[0][1] if mw else None
        if motm:
            print(f"   -> auto-filled man of match: {motm['name']}")
    qual = int(f["home_team_id"] if hg >= ag else f["away_team_id"]) if needs_qualifier(f) else None
    return build_body(hg, ag, qual, motm, list(sc.values()), list(asv.values()))


def build_context(api, fixtures, targets, now):
    model = TeamModel(fixtures, now)
    elo = load_elo()
    teams = {f["home_team_id"] for f in targets} | {f["away_team_id"] for f in targets}
    hist = PlayerHistory(api, fixtures, teams)
    return dict(model=model, elo=elo, hist=hist)


def plan_auto(f, players, rules, ctx):
    model, elo, hist = ctx["model"], ctx["elo"], ctx["hist"]
    pts = rule_points(rules, f)
    lh, la, info = expected_goals(model, elo, f)
    grid = score_grid(lh, la)
    (hg, ag), (ph, pd, pa), ev = best_score(grid, pts.get("match.exact_score", 4), pts.get("match.correct_outcome", 2))
    H, A = f["home_team_id"], f["away_team_id"]
    sc = pick_n(player_weights(players, H, hist, "goal"), hg) + pick_n(player_weights(players, A, hist, "goal"), ag)
    sids = {str(p["id"]) for p, _ in sc}
    asv = (pick_n(player_weights(players, H, hist, "ast"), hg, avoid=sids)
           + pick_n(player_weights(players, A, hist, "ast"), ag, avoid=sids))
    win_team = H if hg > ag else (A if ag > hg else (H if lh >= la else A))
    mw = player_weights(players, win_team, hist, "motm")
    for row in mw:
        if str(row[1]["id"]) in sids:
            row[0] *= 1.6
    mw.sort(key=lambda x: -x[0])
    motm = mw[0][1] if mw else None
    qual = int(H if ph >= pa else A) if needs_qualifier(f) else None
    note = (f"xG {lh:.2f}-{la:.2f} | H/D/A {ph:.0%}/{pd:.0%}/{pa:.0%} | "
            f"form {model.form(H)} v {model.form(A)} | elo {info[0] or '-'} v {info[1] or '-'}")
    return build_body(hg, ag, qual, motm, sc, asv), note


def show_and_submit(api, plans, ask=True, relogin=None):
    now = datetime.now(timezone.utc)
    os.makedirs(os.path.join(HERE, "output"), exist_ok=True)
    report = []
    print("\n" + "=" * 70)
    for f, b, note, players in plans:
        ko = parse_t(f["kickoff_at"]).astimezone()
        pmap = {int(p["id"]): p["name"] for p in players}
        nm = lambda i: pmap.get(i, str(i))
        xi = " (official XI)" if lineup_known(players, f["home_team_id"]) else ""
        line = (f"{ko:%a %d/%m %H:%M}  [{f['competition_name']}]{xi}\n"
                f"  {f['home_name']} {b['homeGoals']} - {b['awayGoals']} {f['away_name']}\n"
                f"  scorers: {', '.join(nm(s['playerId']) + ('' if s['goals'] == 1 else ' x' + str(s['goals'])) for s in b['scorers']) or '-'}\n"
                f"  assists: {', '.join(nm(s['playerId']) + ('' if s['assists'] == 1 else ' x' + str(s['assists'])) for s in b['assists']) or '-'}\n"
                f"  man of match: {nm(b['manOfMatchPlayerId']) if b['manOfMatchPlayerId'] else '-'}\n"
                + (f"  {note}\n" if note else ""))
        print(line)
        report.append(line)
    out = os.path.join(HERE, "output", f"predictions_{now:%Y%m%d_%H%M%S}.txt")
    open(out, "w", encoding="utf-8").write("\n".join(report))
    print("Saved report:", out)
    if not plans:
        return set()
    if ask:
        ans = input(f"\nSubmit these {len(plans)} predictions to the site? (y/n): ").strip().lower()
        if ans not in ("y", "yes", "نعم", "ن"):
            print("Nothing submitted.")
            return set()
    ok = 0
    sent = set()
    for f, b, _, _ in plans:
        try:
            try:
                res = api.call("PUT", f"/fixtures/{f['id']}/prediction", b)
            except RuntimeError as e:
                if "401" in str(e) and relogin:
                    relogin()
                    res = api.call("PUT", f"/fixtures/{f['id']}/prediction", b)
                else:
                    raise
            sent.add(f["id"])
            stt = ((res.get("fixture") or {}).get("prediction_status") or {})
            flag = "OK" if stt.get("complete", True) else f"saved, missing: {stt.get('missing')}"
            print(f"  {flag}: {f['home_name']} v {f['away_name']}")
            ok += 1
        except Exception as e:
            print(f"  FAILED: {f['home_name']} v {f['away_name']} -> {e}")
        time.sleep(0.3)
    print(f"Done: {ok}/{len(plans)} submitted.")
    return sent


def update_performance(api, me_id):
    """Daily snapshots of the leaderboard -> performance.txt: where points come from, me vs the leader."""
    try:
        lb = api.get("/leaderboard").get("leaderboard", [])
    except Exception as e:
        print(f"  (leaderboard failed: {e})")
        return
    fn = os.path.join(CACHE, "leaderboard_history.json")
    try:
        hist = json.load(open(fn, encoding="utf-8"))
    except Exception:
        hist = {}
    day = datetime.now().strftime("%Y-%m-%d")
    hist[day] = {str(r["id"]): {"name": r.get("display_name"), "points": r.get("points", 0),
                                "preds": r.get("predictions", 0), "b": r.get("breakdown") or {}} for r in lb}
    os.makedirs(CACHE, exist_ok=True)
    json.dump(hist, open(fn, "w", encoding="utf-8"), ensure_ascii=False)
    cats = [("match.correct_outcome", "outcome"), ("match.exact_score", "exact"), ("match.correct_scorer_goal", "scorers"),
            ("match.correct_assist", "assists"), ("match.correct_man_of_match", "motm")]
    lines = [f"# leaderboard tracker - {datetime.now():%Y-%m-%d %H:%M}", ""]
    lines.append(f"{'#':<3}{'name':<18}{'pts':>5}{'preds':>6}{'pts/pred':>9} " + " ".join(f"{c[1]:>8}" for c in cats))
    for i, r in enumerate(lb, 1):
        b = r.get("breakdown") or {}
        ppp = r.get("points", 0) / max(1, r.get("predictions", 0))
        mark = "  <== YOU" if str(r["id"]) == str(me_id) else ""
        lines.append(f"{i:<3}{(r.get('display_name') or '')[:17]:<18}{r.get('points', 0):>5}{r.get('predictions', 0):>6}{ppp:>9.2f} "
                     + " ".join(f"{b.get(c[0], 0):>8}" for c in cats) + mark)
    days = sorted(hist)
    if len(days) >= 2:
        lines += ["", "# points gained per day (by category): me vs leader"]
        for d0, d1 in list(zip(days[:-1], days[1:]))[-7:]:
            a, b_ = hist[d0], hist[d1]
            lead = max(b_.values(), key=lambda x: x["points"])
            lead_id = next(k for k, v in b_.items() if v is lead)
            for who, key in (("me", str(me_id)), ("leader " + (lead["name"] or ""), lead_id)):
                if key in a and key in b_:
                    g = {c[1]: b_[key]["b"].get(c[0], 0) - a[key]["b"].get(c[0], 0) for c in cats}
                    lines.append(f"{d1} {who:<22} +{b_[key]['points'] - a[key]['points']:<4} "
                                 + " ".join(f"{k}+{v}" for k, v in g.items()))
    open(os.path.join(HERE, "performance.txt"), "w", encoding="utf-8").write("\n".join(lines))


def update_player_model(api, fixtures_sel):
    try:
        import deepmodel
    except Exception as e:
        print(f"  (deepmodel.py missing: {e})")
        return 0
    try:
        return deepmodel.write_model(api, fixtures_sel, os.path.join(HERE, "player_model.txt"),
                                     CACHE, norm, _same_person, parse_t)
    except Exception as e:
        print(f"  (player model failed: {e})")
        return 0


def write_squads(api, sel):
    """Save available / injured players (and official XI if out) of the given fixtures to squads.txt."""
    sel = sorted(sel, key=lambda f: f["kickoff_at"])
    out = [f"# updated {datetime.now():%Y-%m-%d %H:%M} (local time)", ""]
    order = {"Goalkeeper": 0, "Defender": 1, "Midfielder": 2, "Attacker": 3}
    for f in sel:
        players = api.get(f"/fixtures/{f['id']}/players")["players"]
        ko = parse_t(f["kickoff_at"]).astimezone()
        pred = "  (you predicted)" if (f.get("prediction_status") or {}).get("predicted") else ""
        out.append(f"### {f['home_name']} v {f['away_name']}  [{f['competition_name']}]  {ko:%a %d/%m %H:%M}{pred}")
        for tid, tname in ((f["home_team_id"], f["home_name"]), (f["away_team_id"], f["away_name"])):
            ps = [p for p in players if p["team_id"] == tid and not p.get("own_goal")]
            ps.sort(key=lambda p: (order.get(p.get("position"), 9), p["name"]))
            lineup = any(p.get("is_starter") for p in ps)
            out.append(f"{tname}" + ("  (OFFICIAL LINEUP OUT)" if lineup else ""))
            ok = [p for p in ps if p.get("available") is not False and p.get("position") != "Goalkeeper"]
            for pos in ("Attacker", "Midfielder", "Defender"):
                names = [p["name"] + (" *XI" if p.get("is_starter") else "") for p in ok if p.get("position") == pos]
                out.append(f"  {pos}: " + ", ".join(names))
            bad = [f"{p['name']} ({(p.get('availability') or {}).get('reason', 'out')})" for p in ps if p.get("available") is False]
            out.append("  OUT: " + (", ".join(bad) if bad else "-"))
        out.append("")
        time.sleep(0.2)
    tmp = os.path.join(HERE, "squads.tmp")
    open(tmp, "w", encoding="utf-8").write("\n".join(out))
    os.replace(tmp, os.path.join(HERE, "squads.txt"))
    return len(sel)


# ----------------------------------------------------------------- sleep / wake (Windows)
WAKE_FOLDER = "SGPredictor"
LINEUP_LEAD = 30                  # wake this many minutes before the prediction time so Claude can analyse the line-ups
ANALYSIS_WAKE = (12, 25)          # local time Claude's daily analysis needs the PC awake
ANALYSIS_AWAKE_MIN = 55           # keep awake this long after ANALYSIS_WAKE


def _wake_xml(start_local, daily=False):
    st = start_local.strftime("%Y-%m-%dT%H:%M:%S")
    trig = (f"<CalendarTrigger><StartBoundary>{st}</StartBoundary><Enabled>true</Enabled>"
            f"<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>") if daily else (
            f"<TimeTrigger><StartBoundary>{st}</StartBoundary><Enabled>true</Enabled></TimeTrigger>")
    vbs = os.path.join(HERE, "wake.vbs")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>{trig}</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <WakeToRun>true</WakeToRun>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>wscript.exe</Command><Arguments>"{vbs}"</Arguments></Exec></Actions>
</Task>"""


def _schtasks(args):
    import subprocess
    r = subprocess.run(["schtasks"] + args, capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def create_wake_task(name, start_local, daily=False):
    if os.name != "nt":
        return False
    vbs = os.path.join(HERE, "wake.vbs")
    if not os.path.exists(vbs):
        open(vbs, "w").write("' does nothing - only used to wake the PC\n")
    xml = os.path.join(CACHE, f"{name}.xml")
    os.makedirs(CACHE, exist_ok=True)
    with open(xml, "w", encoding="utf-16") as fh:
        fh.write(_wake_xml(start_local, daily))
    ok, msg = _schtasks(["/create", "/tn", f"{WAKE_FOLDER}\\{name}", "/xml", xml, "/f"])
    if not ok:
        print(f"  (could not create wake task {name}: {msg})")
    return ok


def delete_wake_task(name):
    if os.name == "nt":
        _schtasks(["/delete", "/tn", f"{WAKE_FOLDER}\\{name}", "/f"])


def sync_wake_tasks(wake_times_local):
    """Keep one wake task per upcoming time (local, naive datetimes); remove old ones."""
    if os.name != "nt":
        return
    state_fn = os.path.join(CACHE, "wake_tasks.json")
    try:
        have = json.load(open(state_fn, encoding="utf-8"))
    except Exception:
        have = {}
    want = {f"wake_{t:%Y%m%d_%H%M}": t for t in wake_times_local}
    for name in list(have):
        if name not in want:
            delete_wake_task(name)
            have.pop(name)
    for name, t in want.items():
        if name not in have and create_wake_task(name, t):
            have[name] = t.isoformat()
    os.makedirs(CACHE, exist_ok=True)
    json.dump(have, open(state_fn, "w", encoding="utf-8"))


def in_analysis_window(now_local):
    start = now_local.replace(hour=ANALYSIS_WAKE[0], minute=ANALYSIS_WAKE[1], second=0, microsecond=0)
    return start - timedelta(minutes=5) <= now_local <= start + timedelta(minutes=ANALYSIS_AWAKE_MIN)


def setup_wake():
    """One-time: allow wake timers (plugged in) and create the daily analysis wake-up."""
    import subprocess
    print("Enabling wake timers on this PC (power plan, when plugged in)...")
    for cmd in (["powercfg", "/SETACVALUEINDEX", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"],
                ["powercfg", "/SETDCVALUEINDEX", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"],
                ["powercfg", "/SETACTIVE", "SCHEME_CURRENT"]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        print("  ", " ".join(cmd[1:3]), "OK" if r.returncode == 0 else (r.stdout + r.stderr).strip())
    now = datetime.now()
    first = now.replace(hour=ANALYSIS_WAKE[0], minute=ANALYSIS_WAKE[1], second=0, microsecond=0)
    if first < now:
        first += timedelta(days=1)
    print("Daily wake-up for Claude's analysis:", "OK" if create_wake_task("daily_analysis", first, daily=True) else "FAILED")
    t = now + timedelta(minutes=3)
    print("Test wake-up in 3 minutes:", "OK" if create_wake_task(f"wake_{t:%Y%m%d_%H%M}_test", t) else "FAILED")
    print("\nNow put the PC to Sleep (Start > Power > Sleep). It should wake by itself in ~3 minutes.")


# ----------------------------------------------------------------- watch mode
def watch(api, cfg, args, picks):
    if not single_instance():
        print("Watch mode is already running in the background - nothing to do.")
        return
    before = timedelta(minutes=args.before)
    try:
        me_id = api.get("/status")["user"]["id"]
    except Exception:
        me_id = None
    done = set()
    fixtures, rules, last_fetch, last_squads, last_model = None, None, None, None, None
    print(f"\n[{datetime.now():%Y-%m-%d %H:%M}] WATCH MODE: each match is predicted {args.before:g} min before kickoff, "
          f"using the official line-ups. Keep this window open and the PC awake. Ctrl+C to stop.\n")
    while True:
        try:
            now = datetime.now(timezone.utc)
            if fixtures is None or (now - last_fetch) > timedelta(minutes=10):
                if fixtures is not None and (now - last_fetch) > timedelta(minutes=30):
                    print(f"\n{datetime.now():%H:%M} woke up - reconnecting")
                    try:
                        api.login(cfg["username"], cfg["pin"])
                    except Exception as e:
                        print(f"  (re-login failed: {e})")
                try:
                    fixtures = api.get("/fixtures")["fixtures"]
                except RuntimeError as e:
                    if "401" in str(e):
                        api.login(cfg["username"], cfg["pin"])
                        fixtures = api.get("/fixtures")["fixtures"]
                    else:
                        raise
                rules = api.get("/rules")
                last_fetch = now
                if args.picks:
                    try:
                        picks = load_picks(args.picks)   # re-read: picks.json can be updated during the day
                    except Exception as e:
                        print(f"  (could not read {args.picks}: {e} - keeping previous picks)")
                try:
                    kos = sorted({parse_t(f["kickoff_at"]) for f in fixtures if f.get("status") == "scheduled"
                                  and now < parse_t(f["kickoff_at"]) <= now + timedelta(days=3)})
                    sync_wake_tasks([(k - before - timedelta(minutes=LINEUP_LEAD)).astimezone().replace(tzinfo=None, second=0, microsecond=0)
                                     for k in kos if k - before - timedelta(minutes=LINEUP_LEAD) > now])
                except Exception as e:
                    print(f"  (wake tasks update failed: {e})")
            soon = any(now < parse_t(f["kickoff_at"]) <= now + before + timedelta(minutes=LINEUP_LEAD + 10)
                       for f in fixtures if f.get("status") == "scheduled")
            if last_squads is None or (now - last_squads) > timedelta(minutes=30) or (
                    in_analysis_window(datetime.now()) and (now - last_squads) > timedelta(minutes=12)) or (
                    soon and (now - last_squads) > timedelta(minutes=4)):
                try:
                    horizon = now + timedelta(days=3)
                    write_squads(api, [f for f in fixtures if f.get("status") == "scheduled"
                                       and not f.get("lock", {}).get("locked")
                                       and now < parse_t(f["kickoff_at"]) <= horizon])
                except Exception as e:
                    print(f"  (squads.txt update failed: {e})")
                last_squads = now
                if last_model is None or (now - last_model) > timedelta(minutes=60) or (
                        soon and (now - last_model) > timedelta(minutes=8)):
                    update_performance(api, me_id)
                    try:
                        import review
                        review.write_review(api, fixtures, HERE, CACHE)
                    except Exception as e:
                        print(f"  (review failed: {e})")
                    update_player_model(api, [f for f in fixtures if f.get("status") == "scheduled"
                                              and not f.get("lock", {}).get("locked")
                                              and now < parse_t(f["kickoff_at"]) <= now + timedelta(days=3)])
                    last_model = now
            open_f = [f for f in fixtures if f.get("status") == "scheduled" and not f.get("date_pending")
                      and f["id"] not in done and parse_t(f["kickoff_at"]) > now]
            due = [f for f in open_f if parse_t(f["kickoff_at"]) - before <= now]
            ready = []
            if due:
                keep_awake(True)
            if args.picks:
                try:
                    picks = load_picks(args.picks)
                except Exception:
                    pass
            for f in due:
                ko = parse_t(f["kickoff_at"])
                pk = next((p for p in picks if find_fixture([f], p["match"])), None)
                if args.exact:
                    # submit only Claude's own line-up-checked pick; wait for it until 3 min before kickoff
                    if pk and (pk.get("xi") or now >= ko - timedelta(minutes=3)):
                        ready.append((f, api.get(f"/fixtures/{f['id']}/players")["players"]))
                    elif not pk and now >= ko - timedelta(minutes=3):
                        print(f"  !! no analysis from Claude for {f['home_name']} v {f['away_name']} - NOT submitted")
                        done.add(f["id"])
                    continue
                players = api.get(f"/fixtures/{f['id']}/players")["players"]
                has_xi = lineup_known(players, f["home_team_id"]) and lineup_known(players, f["away_team_id"])
                if has_xi or now >= ko - timedelta(minutes=4):
                    if not has_xi:
                        print(f"  (no official line-up for {f['home_name']} v {f['away_name']} yet - predicting anyway)")
                    ready.append((f, players))
            if ready:
                if args.picks:
                    try:
                        picks = load_picks(args.picks)   # newest analysis (Claude may have just updated it)
                    except Exception as e:
                        print(f"  (could not read {args.picks}: {e} - keeping previous picks)")
                plans = []
                auto = []
                for f, players in ready:
                    pk = next((p for p in picks if find_fixture([f], p["match"])), None)
                    if pk and args.exact:
                        tag = "line-up checked by Claude" if pk.get("xi") else "Claude's earlier analysis (no line-up check arrived)"
                        print(f"[{f['home_name']} v {f['away_name']}] {tag}")
                        plans.append((f, plan_exact(f, pk, players), tag, players))
                    elif pk:
                        print(f"[{f['home_name']} v {f['away_name']}] using Claude's picks + official XI")
                        plans.append((f, plan_from_pick(f, pk, players), "from picks.json", players))
                    else:
                        auto.append((f, players))
                if auto and not args.exact:
                    ctx = build_context(api, fixtures, [f for f, _ in auto], now)
                    for f, players in auto:
                        print(f"[{f['home_name']} v {f['away_name']}] automatic model + official XI")
                        body, note = plan_auto(f, players, rules, ctx)
                        plans.append((f, body, note, players))
                sent = show_and_submit(api, plans, ask=False,
                                       relogin=lambda: api.login(cfg["username"], cfg["pin"]))
                for f, _ in ready:
                    if f["id"] in sent:
                        done.add(f["id"])
                    else:
                        print(f"  will retry {f['home_name']} v {f['away_name']} next minute")
            nxt = min((parse_t(f["kickoff_at"]) - before for f in open_f if f["id"] not in done), default=None)
            if nxt:
                wait = (nxt - datetime.now(timezone.utc)).total_seconds()
                keep_awake(wait < (LINEUP_LEAD + 5) * 60 or in_analysis_window(datetime.now()))
                if wait > 60:
                    msg = f"{datetime.now():%H:%M}  next prediction at {nxt.astimezone():%a %d/%m %H:%M}"
                    if HIDDEN:
                        if datetime.now().minute % 30 == 0:
                            print(msg)
                    else:
                        print(msg + " ...", end="\r")
            time.sleep(60)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"\n{datetime.now():%H:%M} problem: {e} - retrying in 1 min")
            time.sleep(60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except Exception as e:
        print("\nERROR:", e)
    if os.name == "nt" and not HIDDEN and sys.stdin and not sys.stdin.isatty():
        input("Press Enter to close")
