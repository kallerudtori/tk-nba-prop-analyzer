"""
nflverse data access.

nflverse publishes its datasets as release assets on GitHub, free and
unauthenticated. That is why the backtest costs nothing: historical closing
lines come from here rather than from The Odds API's historical endpoint,
which bills at 10x.

Downloads are cached on disk, because these files are large (play-by-play runs
to tens of megabytes a season) and a backtest sweeping twenty seasons would
otherwise re-fetch the same bytes repeatedly.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import time
from pathlib import Path
from typing import Iterator

import requests

logger = logging.getLogger(__name__)

RELEASE_BASE = "https://github.com/nflverse/nflverse-data/releases/download"
# Schedules, with historical closing lines, live in a different repo.
SCHEDULE_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"

CACHE_DIR = Path(os.getenv("NFLVERSE_CACHE_DIR", "/tmp/nflverse-cache"))
# Season files are rewritten as results come in, so a cached copy goes stale
# during the season but never changes for a completed one.
DEFAULT_TTL_SECONDS = int(os.getenv("NFLVERSE_CACHE_TTL", 6 * 3600))
TIMEOUT = 120


class NflverseError(RuntimeError):
    pass


def _cache_path(name: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / name


def _is_fresh(path: Path, ttl: int) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    if ttl <= 0:
        return True
    return (time.time() - path.stat().st_mtime) < ttl


def fetch(url: str, cache_name: str, *, ttl: int = DEFAULT_TTL_SECONDS,
          force: bool = False) -> bytes:
    """Fetch a file, serving a fresh cached copy when one exists."""
    path = _cache_path(cache_name)
    if not force and _is_fresh(path, ttl):
        return path.read_bytes()

    logger.info("nflverse fetch %s", url)
    try:
        resp = requests.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as exc:
        # A stale cached copy beats no data at all when the network is down.
        if path.exists() and path.stat().st_size > 0:
            logger.warning("nflverse fetch failed (%s); serving stale cache", exc)
            return path.read_bytes()
        raise NflverseError(f"{url}: {exc}") from exc

    path.write_bytes(resp.content)
    return resp.content


def _rows(raw: bytes) -> list[dict]:
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


# ── Datasets ─────────────────────────────────────────────────────────────────

def load_schedules(*, force: bool = False) -> list[dict]:
    """
    Every NFL game from 1999 to the current season, with closing lines.

    The columns that matter downstream: `spread_line`, `total_line`,
    `away_moneyline`/`home_moneyline` (the Phase 4 backtest baseline),
    `away_rest`/`home_rest` (situational rest, free), `roof` (the authoritative
    per-game indoor/outdoor signal), and `temp`/`wind` for completed games.
    """
    return _rows(fetch(SCHEDULE_URL, "games.csv", force=force))


def load_injuries(season: int, *, force: bool = False) -> list[dict]:
    """
    Weekly injury reports.

    One row per player per week: a single `practice_status` and a single
    `report_status`, NOT a Wed/Thu/Fri series. See `nfl.injuries` for how the
    daily progression is reconstructed going forward.
    """
    name = f"injuries_{season}.csv"
    return _rows(fetch(f"{RELEASE_BASE}/injuries/{name}", name, force=force))


def load_snap_counts(season: int, *, force: bool = False) -> list[dict]:
    """Per-player offensive / defensive / special-teams snap shares."""
    name = f"snap_counts_{season}.csv"
    return _rows(fetch(f"{RELEASE_BASE}/snap_counts/{name}", name, force=force))


def load_players(*, force: bool = False) -> list[dict]:
    """Player identity crosswalk (gsis_id, pfr_id, names, positions)."""
    return _rows(fetch(f"{RELEASE_BASE}/players/players.csv", "players.csv", force=force))


def play_by_play_url(season: int) -> str:
    """
    Play-by-play is parquet and large; the modelling layer reads it with
    pandas rather than the csv reader above.
    """
    return f"{RELEASE_BASE}/pbp/play_by_play_{season}.parquet"


def load_play_by_play(season: int, *, force: bool = False):
    """Load one season of play-by-play into a DataFrame (requires pandas)."""
    import pandas as pd

    name = f"play_by_play_{season}.parquet"
    raw = fetch(play_by_play_url(season), name, force=force)
    return pd.read_parquet(io.BytesIO(raw))


def seasons_in(rows: list[dict]) -> list[int]:
    return sorted({int(r["season"]) for r in rows if r.get("season")})


def iter_season(rows: list[dict], season: int) -> Iterator[dict]:
    for row in rows:
        if row.get("season") and int(row["season"]) == season:
            yield row
