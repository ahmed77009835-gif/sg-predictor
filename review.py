"""Learning loop: compares every finished prediction with the real result -> review.txt.

Shows where our points are lost (outcome / exact / draws / goal bias / man of the match /
scorers) so the analyst can correct its biases.  Uses only data the site already shows
the user about his own predictions.
"""
import json, os
from collections import Counter, defaultdict
from datetime import datetime, timezone


def _load(fn, default):
    try:
        return json.load(open(fn, encoding="utf-8"))
    except Exception:
        return default


def _outcome(h, a):
    return "home" if h > a else "away" if a > h else "draw"


def _players(api, fid, cache_dir, budget):
    """Players of a finished fixture (cached forever; finished matches do not change)."""
    d = os.path.join(cache_dir, "review_players")
    fn = os.path.join(d, f"{fid}.json")
    if os.path.exists(fn):
        return _load(fn, None), budget
    if budget <= 0:
        return None, budget
    try:
        pl = api.get(f"/fixtures/{fid}/players").get("players", [])
    except Exception:
        return None, budget - 1
    os.makedirs(d, exist_ok=True)
    json.dump(pl, open(fn, "w", encoding="utf-8"), ensure_ascii=False)
    return pl, budget - 1


def _actual_counts(pl, key_words):
    """Find real goals/assists per player if the site provides them after the match."""
    out = {}
    if not pl:
        return None
    found = False
    for p in pl:
        for k, v in p.items():
            kl = k.lower()
            if any(w in kl for w in key_words) and isinstance(v, (int, float)) and not isinstance(v, bool):
                found = True
                if v:
                    out[str(p.get("id"))] = out.get(str(p.get("id")), 0) + int(v)
    return out if found else None


def write_review(api, fixtures, here, cache_dir, days=45, fetch_budget=25):
    now = datetime.now(timezone.utc)
    fin = []
    for f in fixtures:
        if f.get("status") != "finished" or f.get("result_home_goals") is None:
            continue
        ko = datetime.fromisoformat(f["kickoff_at"].replace("Z", "+00:00"))
        if (now - ko).days > days:
            continue
        fin.append(f)
    fin.sort(key=lambda f: f["kickoff_at"])
    mine = [f for f in fin if f.get("prediction_id") and f.get("predicted_home_goals") is not None]

    budget = fetch_budget
    pos_cache = _load(os.path.join(cache_dir, "positions.json"), {})
    motm_pos, motm_side, motm_scored = Counter(), Counter(), Counter()
    sc_hit = sc_pick = as_hit = as_pick = 0
    have_events = False
    rows = []
    for f in reversed(fin):  # newest first so the budget covers recent games
        pl, budget = _players(api, f["id"], cache_dir, budget)
        f["_pl"] = pl
    for f in fin:
        rh, ra = f["result_home_goals"], f["result_away_goals"]
        pl = f.get("_pl")
        byid = {str(p.get("id")): p for p in (pl or [])}
        mid = str(f.get("man_of_match_player_id") or "")
        if mid:
            p = byid.get(mid)
            pos = (p or {}).get("position") or pos_cache.get(mid)
            if pos:
                motm_pos[pos] += 1
            if p:
                tid = str(p.get("team_id"))
                win = str(f.get("winner_team_id") or "")
                motm_side["winner" if win and tid == win else "draw" if not win else "loser"] += 1
        goals = _actual_counts(pl, ("goal",)) if pl else None
        if goals is not None:
            goals = {k: v for k, v in goals.items() if not (byid.get(k) or {}).get("own_goal")}
        assists = _actual_counts(pl, ("assist",)) if pl else None
        if goals is not None:
            have_events = True
            if mid:
                motm_scored["scored" if goals.get(mid) else "did not score"] += 1
        if not f.get("prediction_id") or f.get("predicted_home_goals") is None:
            continue
        ph, pa = f["predicted_home_goals"], f["predicted_away_goals"]
        hit_s = hit_a = None
        if goals is not None:
            hit_s = sum(min(s.get("predicted_goals", 1), goals.get(str(s["player_id"]), 0))
                        for s in f.get("predicted_scorers") or [])
            sc_hit += hit_s
            sc_pick += sum(s.get("predicted_goals", 1) for s in f.get("predicted_scorers") or [])
        if assists is not None:
            hit_a = sum(min(s.get("predicted_assists", 1), assists.get(str(s["player_id"]), 0))
                        for s in f.get("predicted_assists") or [])
            as_hit += hit_a
            as_pick += sum(s.get("predicted_assists", 1) for s in f.get("predicted_assists") or [])
        real_scorers = []
        if goals:
            for k, v in goals.items():
                nm = (byid.get(k) or {}).get("name", k)
                real_scorers.append(nm + (f" x{v}" if v > 1 else ""))
        rows.append(dict(f=f, ph=ph, pa=pa, rh=rh, ra=ra, hs=hit_s, ha=hit_a, real=real_scorers,
                         motm_ok=str(f.get("predicted_man_of_match_player_id") or "") == mid and bool(mid)))

    L = [f"# prediction review - {datetime.now():%Y-%m-%d %H:%M} (last {days} days, {len(rows)} of your predictions)", ""]
    n = len(rows)
    if n:
        out_ok = sum(_outcome(r["ph"], r["pa"]) == _outcome(r["rh"], r["ra"]) for r in rows)
        ex_ok = sum(r["ph"] == r["rh"] and r["pa"] == r["ra"] for r in rows)
        motm_ok = sum(r["motm_ok"] for r in rows)
        L.append(f"outcome correct: {out_ok}/{n} = {out_ok / n:.0%}   exact: {ex_ok}/{n} = {ex_ok / n:.0%}   "
                 f"man of match: {motm_ok}/{n} = {motm_ok / n:.0%}")
        pdr = sum(r["ph"] == r["pa"] for r in rows); rdr = sum(r["rh"] == r["ra"] for r in rows)
        L.append(f"draws: predicted {pdr}/{n} ({pdr / n:.0%}), real {rdr}/{n} ({rdr / n:.0%})")
        dr_ok = sum(r["ph"] == r["pa"] and r["rh"] == r["ra"] for r in rows)
        L.append(f"  when we predicted a draw it was right {dr_ok}/{pdr}" if pdr else "  (no draws predicted)")
        ph = sum(r["ph"] for r in rows) / n; pa = sum(r["pa"] for r in rows) / n
        rh = sum(r["rh"] for r in rows) / n; ra = sum(r["ra"] for r in rows) / n
        L.append(f"avg goals: predicted {ph:.2f}-{pa:.2f} (total {ph + pa:.2f}), real {rh:.2f}-{ra:.2f} (total {rh + ra:.2f})")
        fav_wrong = [r for r in rows if _outcome(r["ph"], r["pa"]) != "draw"
                     and _outcome(r["rh"], r["ra"]) != _outcome(r["ph"], r["pa"])]
        L.append(f"picked winner but it went the other way / draw: {len(fav_wrong)} "
                 f"(of these ended in a draw: {sum(r['rh'] == r['ra'] for r in fav_wrong)})")
        close = [r for r in rows if abs(r["ph"] - r["pa"]) == 1]
        if close:
            cd = sum(r["rh"] == r["ra"] for r in close)
            L.append(f"when we predicted a 1-goal win, the match was a draw {cd}/{len(close)} ({cd / len(close):.0%})")
        if sc_pick:
            L.append(f"scorer picks correct: {sc_hit}/{sc_pick} = {sc_hit / sc_pick:.0%}")
        if as_pick:
            L.append(f"assist picks correct: {as_hit}/{as_pick} = {as_hit / as_pick:.0%}")
        if not have_events:
            L.append("(the site does not show real scorers per player here - scorer hit rate not available)")
        by_comp = defaultdict(lambda: [0, 0])
        for r in rows:
            c = by_comp[r["f"].get("competition_name", "?")]
            c[0] += _outcome(r["ph"], r["pa"]) == _outcome(r["rh"], r["ra"]); c[1] += 1
        L.append("outcome by competition: " + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in by_comp.items()))
        team = defaultdict(lambda: [0, 0])
        for r in rows:
            ok = _outcome(r["ph"], r["pa"]) == _outcome(r["rh"], r["ra"])
            for t in (r["f"]["home_name"], r["f"]["away_name"]):
                team[t][0] += ok; team[t][1] += 1
        bad = sorted(((v[0] / v[1], v[1], k) for k, v in team.items() if v[1] >= 3))[:8]
        if bad:
            L.append("teams we read worst (outcome right / games): " + ", ".join(f"{k} {int(a * c)}/{c}" for a, c, k in bad))
    L += ["", "# who wins man of the match (all finished games)"]
    if motm_pos:
        t = sum(motm_pos.values())
        L.append("position: " + ", ".join(f"{k} {v / t:.0%}" for k, v in motm_pos.most_common()))
    if motm_side:
        t = sum(motm_side.values())
        L.append("team: " + ", ".join(f"{k} {v / t:.0%}" for k, v in motm_side.most_common()))
    if motm_scored:
        t = sum(motm_scored.values())
        L.append("MOTM " + ", ".join(f"{k} {v / t:.0%}" for k, v in motm_scored.most_common()))
    L += ["", "# last 25 predictions (newest first): prediction -> result | MOTM predicted / real | real scorers"]
    for r in list(reversed(rows))[:25]:
        f = r["f"]
        mark = "EXACT" if (r["ph"], r["pa"]) == (r["rh"], r["ra"]) else \
            "ok" if _outcome(r["ph"], r["pa"]) == _outcome(r["rh"], r["ra"]) else "WRONG"
        ko = f["kickoff_at"][:10]
        extra = ""
        if r["hs"] is not None:
            extra += f" scorers+{r['hs']}"
        if r["ha"] is not None:
            extra += f" assists+{r['ha']}"
        L.append(f"{ko} {f['home_name']} v {f['away_name']}: {r['ph']}-{r['pa']} -> {r['rh']}-{r['ra']} {mark}{extra} | "
                 f"{f.get('predicted_man_of_match_name') or '-'} / {f.get('man_of_match_name') or '-'}"
                 + (f" | {', '.join(r['real'])}" if r["real"] else ""))
    open(os.path.join(here, "review.txt"), "w", encoding="utf-8").write("\n".join(L))
    # one raw sample so the format of finished-match player data can be checked
    for f in reversed(fin):
        if f.get("_pl"):
            json.dump(f["_pl"][:40], open(os.path.join(cache_dir, "finished_players_sample.json"), "w",
                                           encoding="utf-8"), ensure_ascii=False, indent=1)
            break
    return len(rows)
