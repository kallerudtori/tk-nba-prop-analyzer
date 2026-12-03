"""
Run the walk-forward backtest and print the acceptance criteria.

Usage:
    python -m jobs.run_backtest [--start 2009] [--end 2025]

Prints every criterion from docs/backtest_protocol.md in order, including the
ones that fail. The point of a pre-registered protocol is that the report does
not get to choose which numbers to show.
"""
from __future__ import annotations

import argparse
import logging
import sys

from core.calibration import required_sample_size
from nfl import nflverse
from nfl.backtest import run

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

BREAKEVEN = 0.5238


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=2009)
    ap.add_argument("--end", type=int, default=2025)
    ap.add_argument("--agg-dir", default="/tmp/nflverse-cache/agg")
    args = ap.parse_args()

    test_seasons = list(range(args.start, args.end + 1))
    print(f"Walk-forward backtest: predicting {args.start}-{args.end}")
    print("Each season is predicted by a model fitted only on prior seasons;")
    print("within a season, ratings use only games already played.\n")

    result = run(
        schedule_rows=nflverse.load_schedules(),
        train_through=args.start - 1,
        test_seasons=test_seasons,
        agg_dir=args.agg_dir,
    )

    if result.n == 0:
        print("No predictions produced.")
        return 1

    print("=" * 72)
    print(f"OUT-OF-SAMPLE GAMES: {result.n:,}   seasons {result.seasons[0]}-{result.seasons[-1]}")
    print("=" * 72)

    # ── Criterion 1: margin accuracy vs the closing line ────────────────
    print("\n[1] MARGIN ACCURACY vs CLOSING LINE  (gate: model RMSE within 1.5 of market)")
    print(f"    model   RMSE {result.model_rmse:7.3f}   MAE {result.model_mae:7.3f}")
    if result.market_rmse:
        print(f"    market  RMSE {result.market_rmse:7.3f}   MAE {result.market_mae:7.3f}")
        gap = result.model_rmse - result.market_rmse
        print(f"    gap     RMSE {gap:+7.3f}")
        print("    ->", "PASS" if gap <= 1.5 else "FAIL — model is not competitive; fix inputs")

    # ── Criterion 2: edge-threshold monotonicity ────────────────────────
    print("\n[2] ATS BY EDGE THRESHOLD  (the real test: must rise monotonically)")
    print(f"    {'edge>=':>8} {'n':>6} {'ATS':>8} {'95% CI':>18}")
    rates = []
    for row in result.ats_by_threshold:
        if row["n"] == 0:
            print(f"    {row['threshold']:>8.1f} {0:>6} {'-':>8}")
            continue
        lo, hi = row["ci"]
        flag = "  <= breakeven" if row["ats"] < BREAKEVEN else ""
        print(f"    {row['threshold']:>8.1f} {row['n']:>6} {row['ats']:>7.1%} "
              f"   [{lo:.1%}, {hi:.1%}]{flag}")
        rates.append(row["ats"])
    if len(rates) >= 3:
        # A real edge shows a RISING curve: filtering to the games the model
        # disagrees with most should raise the hit rate. An earlier version
        # only checked that the curve did not fall much, and so called a flat
        # 50.8 -> 50.2 decline "monotone". Require an actual rise, and require
        # it to be larger than the noise in the smallest bucket.
        rise = rates[-1] - rates[0]
        non_decreasing = all(b >= a - 0.002 for a, b in zip(rates, rates[1:]))
        smallest_n = min(r["n"] for r in result.ats_by_threshold if r["n"])
        noise = 1.96 * (0.25 / max(smallest_n, 1)) ** 0.5
        if non_decreasing and rise > noise:
            print(f"    -> RISING (+{rise:.1%} across the grid, > {noise:.1%} noise)"
                  " — consistent with real signal")
        elif rise > 0:
            print(f"    -> rises {rise:.1%} but within the {noise:.1%} noise band"
                  " of the top bucket — not evidence of signal")
        else:
            print("    -> FLAT or FALLING — the model's disagreements with the"
                  " line carry no information")

    # ── Criterion 3: calibration ────────────────────────────────────────
    print(f"\n[3] CALIBRATION\n    Brier {result.brier:.5f}   (0.25 = coin flip)")

    # ── Criterion 4: headline ATS, reported not optimised ───────────────
    base = next((r for r in result.ats_by_threshold if r["threshold"] == 0.0), None)
    if base and base["n"]:
        lo, hi = base["ci"]
        print(f"\n[4] FULL-SLATE ATS: {base['ats']:.1%} on {base['n']:,} games "
              f"[{lo:.1%}, {hi:.1%}]")
        print(f"    breakeven at -110 is {BREAKEVEN:.1%}")
        print(f"    games needed to prove a {BREAKEVEN:.1%} edge at 80% power: "
              f"{required_sample_size(BREAKEVEN - 0.5):,}")
        if lo > 0.50 and base["ats"] > BREAKEVEN:
            print("    -> PASS")
        elif base["ats"] > BREAKEVEN:
            print("    -> consistent with an edge, NOT demonstrated "
                  "(interval includes a coin flip)")
        else:
            print("    -> FAIL — no edge on the full slate")

    print("\n" + "=" * 72)
    return 0


if __name__ == "__main__":
    sys.exit(main())
