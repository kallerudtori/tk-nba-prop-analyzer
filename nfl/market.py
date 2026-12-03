"""
Market data from the nflverse schedule — the backtest baseline.

This lives in its own module so the anti-anchoring boundary is enforceable by
the import graph rather than only by key-name inspection at runtime. It is
registered in `core.anchoring.MARKET_MODULES`, so the moment a projection
module imports it — directly or through any chain —
`tests/test_anti_anchoring.py` fails.

The alternative, which this replaces, was keeping `market_baseline()` beside
the situational features in `nfl/schedule.py`. That worked, because the
runtime guard rejects the column names, but it meant a projection module could
import the market reader without any static check noticing. The names are the
last line of defence, not the first.
"""
from __future__ import annotations


def _num(value, cast=float):
    if value in (None, "", "NA"):
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def market_baseline(row: dict) -> dict:
    """
    The closing market for one game, for backtesting and CLV only.

    Never a model input. `core.anchoring.assert_market_free` rejects every key
    returned here, so passing this into a feature snapshot raises rather than
    quietly producing an anchored model.
    """
    return {
        "closing_spread": _num(row.get("spread_line")),
        "closing_total": _num(row.get("total_line")),
        "home_moneyline": _num(row.get("home_moneyline"), int),
        "away_moneyline": _num(row.get("away_moneyline"), int),
        "home_spread_odds": _num(row.get("home_spread_odds"), int),
        "away_spread_odds": _num(row.get("away_spread_odds"), int),
        "over_odds": _num(row.get("over_odds"), int),
        "under_odds": _num(row.get("under_odds"), int),
    }
