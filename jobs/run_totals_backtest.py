"""
Walk-forward backtest for the totals model, same protocol as sides.

Reported under exactly the criteria in docs/backtest_protocol.md. The totals
market being thinner is a reason to look, not a reason to grade on a curve.
"""
from __future__ import annotations

import argparse
import logging
import sys

import numpy as np
import pandas as pd

from core.calibration import wilson_interval
from nfl import nflverse
from nfl.model import totals
from nfl.model.features import RATING_COLUMNS
from nfl.model.ratings import compute_ratings
from nfl.schedule import situational_features

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
BREAKEVEN = 0.5238
THRESHOLDS = (0.0, 1.0, 2.0, 3.0, 4.0, 6.0)
AGG = "/tmp/nflverse-cache/agg"


def _tg(season):
    return pd.read_parquet(f"{AGG}/team_games_{season}.parquet")


def _pace(tg: pd.DataFrame) -> dict:
    """Plays per game by team — the pace input the margin model can ignore."""
    if tg.empty:
        return {}
    return (tg.groupby("team")["off_plays"].mean()).to_dict()


def _features(row, ratings, pace):
    home, away = row.get("home_team"), row.get("away_team")
    if not home or not away:
        return None
    sit = situational_features(dict(row))
    sit["combined_pace"] = pace.get(home, 63.0) + pace.get(away, 63.0)
    wind = row.get("wind")
    try:
        sit["wind_mph"] = float(wind) if wind not in (None, "", "NA") else 0.0
    except (TypeError, ValueError):
        sit["wind_mph"] = 0.0
    return totals.normalise_features(ratings, home, away, sit)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=2009)
    ap.add_argument("--end", type=int, default=2025)
    args = ap.parse_args()

    sched = pd.DataFrame(nflverse.load_schedules())
    for c in ("season", "week", "home_score", "away_score", "total_line"):
        sched[c] = pd.to_numeric(sched[c], errors="coerce")

    records = []
    for season in range(args.start, args.end + 1):
        # Fit on completed prior seasons.
        rows, ys, prior = [], [], None
        for train in range(max(2006, season - 6), season):
            try:
                tg = _tg(train)
            except Exception:
                continue
            ratings = compute_ratings(tg, prior)
            pace = _pace(tg)
            played = sched[(sched.season == train) & sched.home_score.notna()]
            for _, g in played.iterrows():
                f = _features(g, ratings, pace)
                if f:
                    rows.append(f)
                    ys.append(float(g.home_score + g.away_score))
            prior = ratings
        model = totals.fit(rows, ys)

        cur = _tg(season)
        season_sched = sched[(sched.season == season) & sched.home_score.notna()]
        for week in sorted(season_sched.week.dropna().unique()):
            played = cur[cur.week < week]
            ratings = compute_ratings(played, prior)
            pace = _pace(played) if len(played) else _pace(cur)
            for _, g in season_sched[season_sched.week == week].iterrows():
                f = _features(g, ratings, pace)
                if not f:
                    continue
                proj = totals.predict(model, f)
                records.append({
                    "season": season,
                    "projected_total": proj.total,
                    "actual_total": float(g.home_score + g.away_score),
                    "market_total": g.total_line,
                })

    df = pd.DataFrame(records)
    if df.empty:
        print("no predictions")
        return 1

    err = df.projected_total - df.actual_total
    print("=" * 70)
    print(f"TOTALS — walk-forward {args.start}-{args.end}: {len(df):,} games")
    print("=" * 70)
    print(f"\n[1] ACCURACY\n    model  RMSE {np.sqrt((err**2).mean()):7.3f}"
          f"   MAE {err.abs().mean():7.3f}")

    wl = df[df.market_total.notna()].copy()
    if wl.empty:
        print("    no market totals available")
        return 0
    merr = wl.market_total - wl.actual_total
    gap = np.sqrt((err**2).mean()) - np.sqrt((merr**2).mean())
    print(f"    market RMSE {np.sqrt((merr**2).mean()):7.3f}   MAE {merr.abs().mean():7.3f}")
    print(f"    gap    RMSE {gap:+7.3f}")

    wl["edge"] = wl.projected_total - wl.market_total
    wl["over_won"] = wl.actual_total > wl.market_total
    graded = wl[wl.actual_total != wl.market_total]

    print("\n[2] OVER/UNDER BY EDGE THRESHOLD")
    print(f"    {'edge>=':>8} {'n':>6} {'hit':>8} {'95% CI':>18}")
    rates = []
    for t in THRESHOLDS:
        sel = graded[graded.edge.abs() >= t]
        if sel.empty:
            continue
        backed_over = sel.edge > 0
        won = np.where(backed_over, sel.over_won, ~sel.over_won)
        hits = int(won.sum())
        lo, hi = wilson_interval(hits, len(sel))
        flag = "  <= breakeven" if hits / len(sel) < BREAKEVEN else "  ** clears"
        print(f"    {t:>8.1f} {len(sel):>6} {hits/len(sel):>7.1%}    "
              f"[{lo:.1%}, {hi:.1%}]{flag}")
        rates.append(hits / len(sel))

    if len(rates) >= 3:
        rise = rates[-1] - rates[0]
        print(f"    -> {'RISES' if rise > 0 else 'FLAT/FALLS'} {rise:+.1%} across the grid")

    base = graded
    backed_over = base.edge > 0
    won = np.where(backed_over, base.over_won, ~base.over_won)
    hits = int(won.sum())
    lo, hi = wilson_interval(hits, len(base))
    print(f"\n[3] FULL SLATE: {hits/len(base):.1%} on {len(base):,} games [{lo:.1%}, {hi:.1%}]")
    print(f"    breakeven {BREAKEVEN:.1%}")
    print("    ->", "PASS" if lo > 0.50 and hits/len(base) > BREAKEVEN
          else "consistent with an edge, not demonstrated" if hits/len(base) > BREAKEVEN
          else "FAIL — no edge")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
