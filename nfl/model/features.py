"""
Team-game efficiency features from play-by-play.

EPA per play is the base currency, split four ways — offence and defence,
pass and rush — because those split abilities move independently and a single
blended number hides the matchup that actually decides games.

Three choices worth stating:

**Early-down EPA is tracked separately.** Late-down and late-game play is
contaminated by game script: a team trailing by 17 throws on every down
against a defence happy to concede yards. Early-down efficiency is closer to
the underlying ability the model wants.

**Garbage time is excluded** from the headline rates, using win probability
rather than score margin, because a 14-point lead means something very
different in the first quarter than in the fourth.

**Explosive plays are counted separately** from mean EPA. A 60-yard touchdown
and six good runs can produce the same average, and they do not predict the
same future.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from nfl.teams import canonical_code

logger = logging.getLogger(__name__)

# Plays outside this win-probability band are garbage time: the trailing team
# is not trying to be efficient and the leading team is not trying to score.
WP_LOW, WP_HIGH = 0.05, 0.95

# Explosive thresholds, by play type, in yards.
EXPLOSIVE_PASS_YARDS = 20
EXPLOSIVE_RUSH_YARDS = 10


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    """Keep only competitive, attributable scrimmage plays."""
    mask = (
        df["posteam"].notna()
        & df["defteam"].notna()
        & df["epa"].notna()
        & df["play_type"].isin(["pass", "run"])
    )
    if "wp" in df.columns:
        mask &= df["wp"].between(WP_LOW, WP_HIGH, inclusive="both").fillna(True)
    return df.loc[mask].copy()


def team_game_rows(pbp: pd.DataFrame) -> pd.DataFrame:
    """
    Collapse play-by-play into one row per team per game.

    Each row holds that team's offensive production and, separately, what its
    defence allowed, so an opponent adjustment can net the two.
    """
    df = _clean(pbp)
    if df.empty:
        return pd.DataFrame()

    df["is_pass"] = df["play_type"].eq("pass")
    df["is_rush"] = df["play_type"].eq("run")
    df["early_down"] = df["down"].isin([1, 2]) if "down" in df.columns else False
    df["explosive"] = np.where(
        df["is_pass"],
        df["yards_gained"] >= EXPLOSIVE_PASS_YARDS,
        df["yards_gained"] >= EXPLOSIVE_RUSH_YARDS,
    )
    if "success" not in df.columns:
        df["success"] = (df["epa"] > 0).astype(float)

    def agg(group: pd.DataFrame, side: str) -> dict:
        p = group[group["is_pass"]]
        r = group[group["is_rush"]]
        early = group[group["early_down"]]
        return {
            f"{side}_plays": len(group),
            f"{side}_epa": group["epa"].mean(),
            f"{side}_epa_pass": p["epa"].mean() if len(p) else np.nan,
            f"{side}_epa_rush": r["epa"].mean() if len(r) else np.nan,
            f"{side}_epa_early": early["epa"].mean() if len(early) else np.nan,
            f"{side}_success": group["success"].mean(),
            f"{side}_explosive_rate": group["explosive"].mean(),
            f"{side}_pass_rate": len(p) / len(group) if len(group) else np.nan,
        }

    rows = []
    for (game_id, team), grp in df.groupby(["game_id", "posteam"], sort=False):
        offence = agg(grp, "off")
        defence_grp = df[(df["game_id"] == game_id) & (df["defteam"] == team)]
        defence = agg(defence_grp, "def") if len(defence_grp) else {}
        first = grp.iloc[0]
        rows.append({
            "game_id": game_id,
            "season": int(first["season"]),
            "week": int(first["week"]),
            "team": canonical_code(team) or team,
            "opponent": canonical_code(
                defence_grp.iloc[0]["posteam"] if len(defence_grp) else None
            ),
            "is_home": bool(first["posteam"] == first["home_team"]),
            **offence,
            **defence,
        })

    out = pd.DataFrame(rows)
    logger.info("built %d team-game rows from %d plays", len(out), len(df))
    return out


def season_team_games(season: int, *, loader=None) -> pd.DataFrame:
    """Team-game rows for one season, fetching play-by-play if needed."""
    from nfl import nflverse

    loader = loader or nflverse.load_play_by_play
    return team_game_rows(loader(season))


# Columns the rating layer consumes. Defined once so the model, the backtest
# and the feature snapshot cannot drift apart.
RATING_COLUMNS = (
    "off_epa", "off_epa_pass", "off_epa_rush", "off_epa_early",
    "off_success", "off_explosive_rate",
    "def_epa", "def_epa_pass", "def_epa_rush", "def_epa_early",
    "def_success", "def_explosive_rate",
)
