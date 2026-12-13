# -*- coding: utf-8 -*-
"""cloud.py - runs on GitHub Actions (no PC needed).

Every run (every ~10 min, and right after Claude pushes picks.json):
  1. logs in with the SG_USER / SG_PIN secrets (set by Ahmed in GitHub -> Settings -> Secrets)
  2. sends Claude's picks from picks.json:
       - the pick Claude made from the OFFICIAL line-up ("xi": true), as soon as it is pushed
       - only if that never came: Claude's earlier pick, 15 minutes before kickoff (safety net)
       - again whenever the pick changes, until the match locks
       - never touches a match Ahmed predicted himself on the site
  3. writes squads.txt (players for Claude), status.json (for the phone page),
     and every hour performance.txt + review.txt
"""
import os, sys, json, hashlib, time, traceback
os.environ.setdefault("TZ", "Asia/Muscat")
try:
    time.tzset()
except Exception:
    pass
from datetime import datetime, timezone, timedelta

import predictor as P

HERE = P.HERE
SENT = os.path.join(P.CACHE, "sent.json")
STATE = os.path.join(P.CACHE, "cloud_state.json")
FALLBACK = timedelta(minutes=15)


def jload(fn, default):
    try:
        return json.load(open(fn, encoding="utf-8"))
    except Exception:
        return default


def jsave(fn, obj):
    os.makedirs(os.path.dirname(fn), exist_ok=True)
    tmp = fn + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, fn)


def pick_hash(pk):
    keep = {k: pk.get(k) for k in ("score", "scorers", "assists", "motm")}
    return hashlib.sha1(json.dumps(keep, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def find_pick(picks, f):
    return next((p for p in picks if P.find_fixture([f], p.get("match", ""))), None)


def missing_names(pk, players):
    out = []
    for nm in list(pk.get("scorers", [])) + list(pk.get("assists", [])) + ([pk["motm"]] if pk.get("motm") else []):
        p = P._find_player(players, nm)
        if (p is None or p.get("available") is False) and nm not in out:
            out.append(nm)
    return out


def creds():
    user, pin = os.environ.get("SG_USER", ""), os.environ.get("SG_PIN", "")
    if not user or not pin:
        sys.exit("SG_USER / SG_PIN secrets are missing (GitHub -> Settings -> Secrets and variables -> Actions)")
    return user, pin


def repair(api, f, pk, players):
    """The site refused the pick (e.g. PREDICTION_PLAYER_INVALID). Find the name it refuses by
    leaving out one name at a time; send the first version it accepts. Returns that name or None."""
    names = []
    for nm in list(pk.get("scorers", [])) + list(pk.get("assists", [])) + [pk.get("motm")]:
        if nm and nm not in names:
            names.append(nm)
    for nm in names:
        alt = dict(pk)
        alt["scorers"] = [x for x in pk.get("scorers", []) if x != nm]
        alt["assists"] = [x for x in pk.get("assists", []) if x != nm]
        if pk.get("motm") == nm:
            alt["motm"] = next((x for x in alt["scorers"] if x), None)
        try:
            api.call("PUT", f"/fixtures/{f['id']}/prediction", P.plan_exact(f, alt, players))
            print(f"  repaired {f['home_name']} v {f['away_name']}: left out {nm}")
            return nm
        except Exception as e:
            print(f"  without {nm}: still refused ({str(e)[:80]})")
    return None


def main(api=None, me_id=None):
    """One pass. Returns minutes until the next kickoff that still needs watching."""
    user, pin = creds()
    if api is None:
        api = P.Api()
        me_id = api.login(user, pin)["user"]["id"]
    relogin = lambda: api.login(user, pin)
    now = datetime.now(timezone.utc)
    fixtures = api.get("/fixtures").get("fixtures", [])
    picks = P.load_picks("picks.json")
    sent = jload(SENT, {})
    state = jload(STATE, {})
    status_rows, problems = [], []

    def ko(f):
        return P.parse_t(f["kickoff_at"])

    upcoming = [f for f in fixtures if f.get("status") == "scheduled" and not f.get("date_pending")
                and ko(f) and now < ko(f) <= now + timedelta(days=3)]
    upcoming.sort(key=ko)

    # ---- 1. send picks
    plans = []
    for f in upcoming:
        pk = find_pick(picks, f)
        if not pk or f.get("lock", {}).get("locked"):
            continue
        # Ahmed (12/12): send only the line-up-checked pick (xi). The early pick is sent only as a
        # safety net in the last FALLBACK minutes if the line-up check did not come.
        if not pk.get("xi") and ko(f) - now > FALLBACK:
            continue
        fid = str(f["id"])
        mine = (f.get("prediction_status") or {}).get("predicted")
        if mine and fid not in sent and not pk.get("force"):
            continue                       # Ahmed predicted this one himself - leave it alone
        h = pick_hash(pk)
        if sent.get(fid, {}).get("hash") == h:
            continue                       # already sent exactly this pick
        try:
            players = api.get(f"/fixtures/{f['id']}/players")["players"]
        except Exception as e:
            problems.append(f"{f['home_name']} v {f['away_name']}: players not loaded ({e})")
            continue
        miss = missing_names(pk, players)
        if miss:
            problems.append(f"{f['home_name']} v {f['away_name']}: not found or injured/out {miss}")
        tag = "line-up checked by Claude" if pk.get("xi") else "Claude's early analysis"
        plans.append((f, P.plan_exact(f, pk, players), tag, players, h, bool(pk.get("xi"))))
    if plans:
        ok = P.show_and_submit(api, [p[:4] for p in plans], ask=False, relogin=relogin)
        for f, _, _, players, h, xi in plans:
            if f["id"] not in ok:
                bad = repair(api, f, find_pick(picks, f), players)
                if bad is not None:
                    ok.add(f["id"])
                    problems.append(f"{f['home_name']} v {f['away_name']}: the site refused {bad} - sent without that name")
            if f["id"] in ok:
                sent[str(f["id"])] = {"hash": h, "xi": xi, "at": datetime.now(timezone.utc).isoformat()}
            else:
                problems.append(f"{f['home_name']} v {f['away_name']}: sending failed, will retry")
        jsave(SENT, sent)

    # ---- 2. squads.txt for Claude (all of it hourly, every run when a match is < 2 h away)
    soon = any(ko(f) - now < timedelta(hours=2) for f in upcoming)
    last_sq = state.get("squads_at")
    if soon or not last_sq or now - datetime.fromisoformat(last_sq) > timedelta(minutes=55):
        try:
            P.write_squads(api, upcoming)
            state["squads_at"] = now.isoformat()
        except Exception as e:
            problems.append(f"squads.txt not updated: {e}")

    # ---- 3. hourly: leaderboard + learning file
    last_slow = state.get("slow_at")
    if not last_slow or now - datetime.fromisoformat(last_slow) > timedelta(minutes=58):
        try:
            P.update_performance(api, me_id)
        except Exception as e:
            problems.append(f"performance.txt: {e}")
        try:
            import review
            review.write_review(api, fixtures, HERE, P.CACHE)
        except Exception as e:
            problems.append(f"review.txt: {e}")
        state["slow_at"] = now.isoformat()

    # ---- 4. status.json for the phone page
    fresh = {str(f["id"]): f for f in fixtures}
    try:
        fixtures2 = api.get("/fixtures").get("fixtures", []) if plans else fixtures
        fresh = {str(f["id"]): f for f in fixtures2}
    except Exception:
        pass
    show = [f for f in fresh.values() if f.get("kickoff_at") and
            now - timedelta(days=2) <= ko(f) <= now + timedelta(days=3)]
    show.sort(key=ko)
    for f in show:
        fid = str(f["id"])
        pk = find_pick(picks, f)
        s = sent.get(fid)
        pst = f.get("prediction_status") or {}
        if f.get("status") == "finished":
            state_ = "finished"
        elif f.get("lock", {}).get("locked"):
            state_ = "locked"
        elif s and pk and s.get("hash") == pick_hash(pk):
            state_ = "sent_xi" if s.get("xi") else "sent_early"
        elif pst.get("predicted") and not s:
            state_ = "manual"
        elif pk:
            state_ = "waiting"
        else:
            state_ = "no_pick"
        status_rows.append({
            "id": fid, "home": f["home_name"], "away": f["away_name"],
            "home_ar": f.get("home_name_ar"), "away_ar": f.get("away_name_ar"),
            "comp": f.get("competition_name_ar") or f.get("competition_name"),
            "kickoff": f["kickoff_at"], "state": state_,
            "sent_at": (s or {}).get("at"),
            "pick": {k: pk.get(k) for k in ("score", "scorers", "assists", "motm", "xi")} if pk else None,
            "site": {"score": (f"{f['predicted_home_goals']}-{f['predicted_away_goals']}"
                               if f.get("predicted_home_goals") is not None else None),
                     "scorers": [x.get("name") for x in f.get("predicted_scorers") or []
                                 for _ in range(int(x.get("predicted_goals") or 1))],
                     "assists": [x.get("name") for x in f.get("predicted_assists") or []
                                 for _ in range(int(x.get("predicted_assists") or 1))],
                     "motm": f.get("predicted_man_of_match_name")},
            "result": (f"{f['result_home_goals']}-{f['result_away_goals']}"
                       if f.get("result_home_goals") is not None else None),
            "real_motm": f.get("man_of_match_name"),
            "points": f.get("live_points"),
        })
    lb = []
    try:
        for i, r in enumerate(api.get("/leaderboard").get("leaderboard", [])[:15], 1):
            lb.append({"rank": i, "name": r.get("display_name"), "points": r.get("points"),
                       "me": str(r.get("id")) == str(me_id)})
    except Exception:
        pass
    jsave(os.path.join(HERE, "status.json"), {
        "updated": datetime.now(timezone.utc).isoformat(), "matches": status_rows,
        "problems": problems, "leaderboard": lb})
    jsave(STATE, state)
    for p in problems:
        print("PROBLEM:", p)
    nxt = [(ko(f) - now).total_seconds() / 60 for f in upcoming if not f.get("lock", {}).get("locked")]
    return min(nxt) if nxt else 9999


def git(*a):
    import subprocess
    return subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True)


def save():
    git("add", "status.json", "squads.txt", "performance.txt", "review.txt", "cache")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-q", "-m", f"update {datetime.now():%d/%m %H:%M}")
    for _ in range(3):
        if git("pull", "--rebase", "-q", "origin", "main").returncode == 0 and \
                git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return
        time.sleep(5)
    print("could not push updates")


def loop(minutes):
    """Keep running for `minutes`: every 3 min when a kickoff is < 90 min away, else every 15 min.
    Picks pushed by Claude are pulled in at the start of every pass."""
    user, pin = creds()
    api = P.Api()
    me_id = api.login(user, pin)["user"]["id"]
    end = time.time() + minutes * 60
    while True:
        git("pull", "--rebase", "-q", "origin", "main")
        try:
            gap = main(api, me_id)
        except Exception:
            traceback.print_exc()
            try:
                me_id = api.login(user, pin)["user"]["id"]
            except Exception:
                pass
            gap = 9999
        save()
        wait = 180 if gap < 90 else 900
        if time.time() + wait > end:
            break
        print(f"{datetime.now():%H:%M} next pass in {wait // 60} min (next kickoff in {gap:.0f} min)")
        time.sleep(wait)


if __name__ == "__main__":
    try:
        if len(sys.argv) > 2 and sys.argv[1] == "--loop":
            loop(float(sys.argv[2]))
            sys.exit(0)
        main()
    except Exception:
        traceback.print_exc()
        try:
            st = jload(os.path.join(HERE, "status.json"), {})
            st["problems"] = (st.get("problems") or []) + [
                f"{datetime.now():%d/%m %H:%M} run failed: {traceback.format_exc().splitlines()[-1]}"]
            st["updated"] = datetime.now(timezone.utc).isoformat()
            jsave(os.path.join(HERE, "status.json"), st)
        except Exception:
            pass
        sys.exit(1)
