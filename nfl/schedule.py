"""
Schedule ingestion: nflverse games -> the shared `games` table.

The schedule file is the single most valuable free input in this project. It
carries, for every game back to 1999:

  - closing spread, total and moneylines — the Phase 4 backtest baseline, and
    the reason we never pay for The Odds API's historical endpoint
  - `away_rest` / `home_rest` — situational rest, already computed
  - `roof` — the authoritative per-game indoor/outdoor state
  - `temp` / `wind` for completed games
  - starting QB ids, which the game model needs because team-level efficiency
    with a different quarterback is not the same team

Market columns are deliberately NOT read in this module. They live in
`nfl/market.py`, which is registered in `core.anchoring.MARKET_MODULES`, so
a projection module that reaches them fails the import-graph test rather
than relying on key names being caught at runtime.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import NFL
from core.models import Game
from nfl.teams import canonical_code, resolve

logger = logging.getLogger(__name__)

# Roof states that mean the field is enclosed, so weather does not apply.
INDOOR_ROOFS = frozenset({"dome", "closed"})
# Roof states that mean the field is exposed.
OUTDOOR_ROOFS = frozenset({"outdoors", "open"})


def _num(value, cast=float):
    if value in (None, "", "NA"):
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def is_indoor(row: dict) -> bool | None:
    """
    Whether this specific game is played under a roof.

    Deliberately read per game rather than from a static stadium flag.
    Retractable roofs were open or closed in 289 games since 2020 alone, so a
    team-level dome lookup would be wrong every one of those times — in both
    directions. Returns None when nflverse has no roof value, so callers can
    tell "outdoors" from "unknown" instead of silently assuming good weather.
    """
    roof = (row.get("roof") or "").strip().lower()
    if roof in INDOOR_ROOFS:
        return True
    if roof in OUTDOOR_ROOFS:
        return False
    return None


def kickoff_utc(row: dict) -> datetime | None:
    """
    Combine the local gameday and gametime into a UTC instant.

    nflverse gives the date and a wall-clock time in US/Eastern. Kickoff drives
    the closing-line capture window, so an hour's error there means snapshotting
    the wrong number.
    """
    gameday = (row.get("gameday") or "").strip()
    gametime = (row.get("gametime") or "").strip()
    if not gameday:
        return None
    try:
        from zoneinfo import ZoneInfo

        if gametime:
            naive = datetime.strptime(f"{gameday} {gametime}", "%Y-%m-%d %H:%M")
        else:
            naive = datetime.strptime(gameday, "%Y-%m-%d")
        eastern = naive.replace(tzinfo=ZoneInfo("America/New_York"))
        return eastern.astimezone(timezone.utc)
    except Exception:
        logger.warning("unparseable kickoff: %r %r", gameday, gametime)
        return None


def situational_features(row: dict) -> dict:
    """
    Schedule-derived model inputs. No market data — safe for a projection.

    Rest days come straight from nflverse. A short week is six days or fewer
    (the Thursday game after a Sunday); extended rest is ten or more (a bye, or
    the Sunday after a Thursday game).
    """
    home_rest = _num(row.get("home_rest"), int)
    away_rest = _num(row.get("away_rest"), int)
    home_team = resolve(row.get("home_team"))
    away_team = resolve(row.get("away_team"))

    indoor = is_indoor(row)
    features = {
        "home_rest_days": home_rest,
        "away_rest_days": away_rest,
        "rest_differential": (
            home_rest - away_rest if home_rest is not None and away_rest is not None
            else None
        ),
        "home_short_week": home_rest is not None and home_rest <= 6,
        "away_short_week": away_rest is not None and away_rest <= 6,
        "home_extended_rest": home_rest is not None and home_rest >= 10,
        "away_extended_rest": away_rest is not None and away_rest >= 10,
        "is_divisional": (row.get("div_game") or "").strip() in ("1", "TRUE", "True"),
        "is_indoor": indoor,
        "roof_state": (row.get("roof") or "").strip().lower() or None,
        "altitude_ft": home_team.altitude_ft if home_team else None,
        "surface": (row.get("surface") or "").strip().lower() or None,
        "home_qb_id": (row.get("home_qb_id") or "").strip() or None,
        "away_qb_id": (row.get("away_qb_id") or "").strip() or None,
    }
    if home_team and away_team:
        features["travel_miles"] = round(
            _haversine_miles(
                away_team.latitude, away_team.longitude,
                home_team.latitude, home_team.longitude,
            )
        )
        features["altitude_gain_ft"] = home_team.altitude_ft - away_team.altitude_ft
    return features


def _haversine_miles(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance, for the cross-country travel feature."""
    from math import asin, cos, radians, sin, sqrt

    r = 3958.8
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * r * asin(sqrt(a))


def upsert_games(session: Session, rows: list[dict], *, seasons: set[int] | None = None) -> int:
    """
    Insert or refresh `games` rows from the nflverse schedule.

    Games are ordinary mutable rows — scores and kickoff times legitimately
    change — unlike predictions and picks, which are append-only.
    """
    written = 0
    for row in rows:
        season = _num(row.get("season"), int)
        if season is None or (seasons and season not in seasons):
            continue
        source_id = (row.get("game_id") or "").strip()
        if not source_id:
            continue

        home = canonical_code(row.get("home_team"))
        away = canonical_code(row.get("away_team"))
        if not home or not away:
            logger.warning("unresolved teams in %s: %r vs %r",
                           source_id, row.get("home_team"), row.get("away_team"))
            continue

        game = session.execute(
            select(Game).where(Game.sport == NFL, Game.source_game_id == source_id)
        ).scalar_one_or_none()
        if game is None:
            game = Game(sport=NFL, source_game_id=source_id,
                        home_team=home, away_team=away)
            session.add(game)

        game.season = season
        game.week = _num(row.get("week"), int)
        game.season_type = (row.get("game_type") or "REG").strip()
        game.home_team = home
        game.away_team = away
        game.kickoff_utc = kickoff_utc(row)
        game.home_score = _num(row.get("home_score"), int)
        game.away_score = _num(row.get("away_score"), int)
        game.status = "final" if game.home_score is not None else "scheduled"
        written += 1

    session.flush()
    logger.info("upserted %d NFL games", written)
    return written
