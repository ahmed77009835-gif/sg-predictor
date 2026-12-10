"""Expected-points calculator for the SG prediction game.

Picks the scoreline (and how many scorer/assist picks) that maximises EXPECTED POINTS,
not just the most likely score.  Wrong scorer/assist picks cost nothing, so a bigger
score can be worth it when the favourite's goals are likely and its scorers are clear.

Usage examples
  python ev.py --odds 1.45 4.8 6.5 --ou 1.70 2.15
  python ev.py --lh 2.1 --la 0.9 --hs "Kane:0.38,Olise:0.15,Musiala:0.14" --as "Kimmich:0.2,Olise:0.2"
Options
  --odds H D A        1X2 decimal odds (margin removed automatically)
  --ou OVER UNDER     over/under 2.5 goals odds (optional, sharpens the fit)
  --lh/--la           expected goals directly (skip the odds fit)
  --hs/--aws          home/away scorer shares  "Name:share,..." (share of TEAM goals, ~ npxG share)
  --has/--aas         home/away assist shares  "Name:share,..."
  --exact/--outcome   points for exact score / outcome (default 6 / 3)
  --rho               Dixon-Coles low-score correction (default -0.08 = slightly more 0-0/1-1)
"""
import argparse, math

def pois(k, l):
    return math.exp(-l) * l ** k / math.factorial(k)

def grid(lh, la, rho=-0.08, n=9):
    g = [[pois(i, lh) * pois(j, la) for j in range(n)] for i in range(n)]
    # Dixon-Coles adjustment for 0-0,1-0,0-1,1-1
    g[0][0] *= 1 - lh * la * rho
    g[0][1] *= 1 + lh * rho
    g[1][0] *= 1 + la * rho
    g[1][1] *= 1 - rho
    s = sum(map(sum, g))
    return [[x / s for x in r] for r in g]

def outcome_probs(g):
    n = len(g)
    h = sum(g[i][j] for i in range(n) for j in range(n) if i > j)
    d = sum(g[i][i] for i in range(n))
    return h, d, 1 - h - d

def fit(odds, ou, rho):
    inv = [1 / o for o in odds]
    t = [x / sum(inv) for x in inv]
    tov = None
    if ou:
        a, b = 1 / ou[0], 1 / ou[1]
        tov = a / (a + b)
    best = None
    for i in range(5, 450):
        lh = i / 100
        for j in range(5, 400, 1):
            la = j / 100
            if best and abs(lh + la - (best[1] + best[2])) > 1.5:
                pass
            g = grid(lh, la, rho)
            h, d, a = outcome_probs(g)
            err = (h - t[0]) ** 2 + (d - t[1]) ** 2 + (a - t[2]) ** 2
            if tov is not None:
                over = 1 - sum(g[x][y] for x in range(9) for y in range(9) if x + y <= 2)
                err += (over - tov) ** 2
            if best is None or err < best[0]:
                best = (err, lh, la)
    return best[1], best[2], t, tov

def shares(s, default):
    if not s:
        return default
    out = []
    for part in s.split(","):
        name, v = part.rsplit(":", 1)
        out.append((name.strip(), float(v)))
    return out

DEF_S = [("striker", .32), ("forward2", .17), ("forward3", .12), ("mid", .08), ("other", .06)]
DEF_A = [("creator1", .22), ("creator2", .16), ("creator3", .11), ("other", .08)]

def picks_value(lam_team, sh, k, assist=False):
    """Expected correct picks if we pick k names greedily (repeats allowed = brace)."""
    rate = lam_team * (0.72 if assist else 0.97)   # ~72% of goals are assisted, ~3% own goals
    chosen, total = [], 0.0
    used = {n: 0 for n, _ in sh}
    for _ in range(k):
        best = None
        for n, s in sh:
            l = rate * s
            # marginal value of the (used+1)-th pick = P(N >= used+1)
            j = used[n] + 1
            p = 1 - sum(pois(x, l) for x in range(j))
            if best is None or p > best[1]:
                best = (n, p)
        used[best[0]] += 1
        chosen.append(best[0])
        total += best[1]
    return total, chosen

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--odds", nargs=3, type=float)
    ap.add_argument("--ou", nargs=2, type=float)
    ap.add_argument("--lh", type=float)
    ap.add_argument("--la", type=float)
    ap.add_argument("--hs"); ap.add_argument("--aws")
    ap.add_argument("--has"); ap.add_argument("--aas")
    ap.add_argument("--exact", type=float, default=6)
    ap.add_argument("--outcome", type=float, default=3)
    ap.add_argument("--rho", type=float, default=-0.08)
    ap.add_argument("--top", type=int, default=8)
    a = ap.parse_args()
    if a.lh is None:
        if not a.odds:
            ap.error("give --odds or --lh/--la")
        lh, la, t, tov = fit(a.odds, a.ou, a.rho)
        print(f"market (no margin): home {t[0]:.0%} draw {t[1]:.0%} away {t[2]:.0%}"
              + (f"  over2.5 {tov:.0%}" if tov is not None else ""))
    else:
        lh, la = a.lh, a.la
    g = grid(lh, la, a.rho)
    h, d, aw = outcome_probs(g)
    print(f"expected goals: home {lh:.2f}  away {la:.2f}   model: H {h:.0%} D {d:.0%} A {aw:.0%}")
    hs, as_ = shares(a.hs, DEF_S), shares(a.aws, DEF_S)
    has, aas = shares(a.has, DEF_A), shares(a.aas, DEF_A)
    rows = []
    for i in range(7):
        for j in range(7):
            pe = g[i][j]
            po = h if i > j else d if i == j else aw
            base = pe * a.exact + (po - pe) * a.outcome   # exact already includes outcome? see note
            sv_h, ch = picks_value(lh, hs, i)
            sv_a, ca = picks_value(la, as_, j)
            av_h, cah = picks_value(lh, has, i, True)
            av_a, caa = picks_value(la, aas, j, True)
            extra = sv_h + sv_a + av_h + av_a
            rows.append((base + extra, base, extra, i, j, pe, ch, ca, cah, caa))
    rows.sort(reverse=True)
    print(f"\n{'score':<6}{'EV total':>9}{'result':>8}{'picks':>7}{'P(exact)':>10}")
    for r in rows[:a.top]:
        print(f"{r[3]}-{r[4]:<4}{r[0]:>9.2f}{r[1]:>8.2f}{r[2]:>7.2f}{r[5]:>10.1%}")
    b = rows[0]
    print(f"\nBEST: {b[3]}-{b[4]}  scorers home {b[6]} away {b[7]}  assists home {b[8]} away {b[9]}")
    ml = max(((g[i][j], i, j) for i in range(7) for j in range(7)))
    print(f"most likely score: {ml[1]}-{ml[2]} ({ml[0]:.1%})")
    print("note: result EV assumes exact score pays --exact in total (outcome included). "
          "If the game pays exact ON TOP of outcome, run with --exact <exact+outcome>.")

if __name__ == "__main__":
    main()
