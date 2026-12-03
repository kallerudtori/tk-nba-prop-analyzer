"""
Prop market definitions and the mapping to our stat keys.

The per-event odds endpoint is the expensive path: The Odds API bills per
market per event, so a five-market sweep of a 15-game slate costs 75 credits.
Two sweeps a week is roughly 600 a month against a 100,000 ceiling, which is
affordable; polling it hourly is not, and would exhaust the tier in days.

Markets are therefore fetched deliberately — once when the week's lines go up
and once near kickoff for the closing capture — rather than refreshed on a
timer. `MARKETS_PARAM` batches every market into one request per event, which
costs the same as fetching them separately but makes one call instead of five.
"""
from __future__ import annotations

# Odds API market key -> our stat key.
PROP_MARKET_MAP = {
    "player_reception_yds": "receiving_yards",
    "player_receptions": "receptions",
    "player_rush_yds": "rushing_yards",
    "player_rush_attempts": "rushing_attempts",
    "player_anytime_td": "anytime_td",
}
STAT_TO_MARKET = {v: k for k, v in PROP_MARKET_MAP.items()}

# One batched request per event.
MARKETS_PARAM = ",".join(PROP_MARKET_MAP)

# Credits per event for the batched call (one per market).
CREDITS_PER_EVENT = len(PROP_MARKET_MAP)

# Anytime-TD is a yes/no market with no line, so it arrives without a `point`.
# Treating a missing point as 0.0 would silently price it as "over zero
# touchdowns", which is a different and much likelier bet.
LINELESS_MARKETS = frozenset({"player_anytime_td"})


def is_lineless(market_key: str) -> bool:
    return market_key in LINELESS_MARKETS


def stat_for(market_key: str) -> str | None:
    return PROP_MARKET_MAP.get(market_key)
