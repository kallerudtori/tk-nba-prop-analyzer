"""
Player usage profiles from play-by-play and snap counts.

Volume is the stable part of a prop; efficiency is the noisy part. This module
measures the volume — the share of his team's opportunities a player actually
commands — which is what the prop model multiplies by expected team volume.

Three things worth stating about how the shares are computed:

**Shares are of team opportunities, not raw counts.** A receiver with 7
targets on a team that threw 40 times is a very different player from one with
7 targets on a team that threw 22. Raw counts conflate the player's role with
his team's pace and game script; shares do not.

**Recent games are weighted more heavily.** Roles change — injuries ahead on
the depth chart, a new coordinator, a trade. An exponential decay over the
last `LOOKBACK_GAMES` keeps the profile responsive without letting one game
dominate.

**Red-zone share is measured separately.** Touchdown props are not scaled
versions of yardage props: a goal-line back can have a trivial target share
and a large share of the scoring opportunities. Measuring it separately is the
difference between pricing an anytime-TD market and guessing at it.
"""
from __future__ import annotations

import logging
from collections import defaultdict

import numpy as np
import pandas as pd

from nfl.props.model import UsageProfile
from nfl.teams import canonical_code

logger = logging.getLogger(__name__)

# Games of history used to build a profile.
LOOKBACK_GAMES = 8

# Exponential decay per game going back. 0.85 means a game 5 weeks ago counts
# roughly 44% as much as the most recent one.
RECENCY_DECAY = 0.85

# Inside this yard line counts as a scoring opportunity.
RED_ZONE_YARDLINE = 20


def _name_key(name: str) -> str:
    """
    Normalise a player name so play-by-play and snap counts join.

    Play-by-play abbreviates to "K.Hunt"; snap counts spell "Kareem Hunt".
    Without reducing both to (first initial, last name) the join silently
    matches nothing, and snap share — a core model input — comes back null
    for every player while everything else looks fine.
    """
    if not name:
        return ""
    cleaned = name.replace(".", " ").replace("'", "").strip()
    parts = [p for p in cleaned.split() if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0].lower()
    # Drop generational suffixes so "Odell Beckham Jr" matches "O.Beckham".
    if parts[-1].lower().rstrip(".") in {"jr", "sr", "ii", "iii", "iv", "v"}:
        parts = parts[:-1]
    if len(parts) == 1:
        return parts[0].lower()
    return f"{parts[0][0].lower()}.{parts[-1].lower()}"


def _weighted(pairs: list[tuple[float, float]]) -> float | None:
    """
    Recency-weighted mean of (value, weight) pairs.

    Values carry their own weight rather than being zipped against a shared
    list: a player can have targets in five weeks and carries in eight, and
    pairing them positionally against one weights list silently misaligns the
    decay — or raises, which is how this was caught.
    """
    if not pairs:
        return None
    values = [v for v, _ in pairs]
    weights = [w for _, w in pairs]
    if sum(weights) <= 0:
        return None
    return float(np.average(values, weights=weights))


def build_profiles(
    pbp: pd.DataFrame,
    snap_counts: list[dict] | None = None,
    *,
    through_week: int | None = None,
    lookback: int = LOOKBACK_GAMES,
) -> dict[str, UsageProfile]:
    """
    Usage profiles keyed by gsis player id.

    `through_week` must be set when projecting: a profile built from games
    that include the one being predicted is leakage, and it is the kind that
    makes a prop model look brilliant in testing and useless live.
    """
    df = pbp.copy()
    if through_week is not None:
        df = df[df["week"] < through_week]
    if df.empty:
        return {}

    weeks = sorted(df["week"].unique())[-lookback:]
    df = df[df["week"].isin(weeks)]
    # Most recent week gets weight 1.0, each earlier week decays.
    week_weight = {w: RECENCY_DECAY ** (len(weeks) - 1 - i)
                   for i, w in enumerate(weeks)}

    # ── Team opportunity totals, per team-week ──────────────────────────
    team_pass = defaultdict(float)
    team_rush = defaultdict(float)
    team_rz = defaultdict(float)
    for (team, week), grp in df.groupby(["posteam", "week"], sort=False):
        if not team:
            continue
        team_pass[(team, week)] = float(grp["pass_attempt"].fillna(0).sum())
        team_rush[(team, week)] = float(grp["rush_attempt"].fillna(0).sum())
        rz = grp[grp["yardline_100"] <= RED_ZONE_YARDLINE]
        team_rz[(team, week)] = float(
            rz["pass_attempt"].fillna(0).sum() + rz["rush_attempt"].fillna(0).sum()
        )

    # ── Per-player, per-week usage ──────────────────────────────────────
    acc: dict[str, dict] = {}

    def slot(pid, name, team):
        if pid not in acc:
            acc[pid] = {
                "name": name, "team": team,
                "target_share": [], "carry_share": [], "rz_share": [],
                "targets": 0.0, "receptions": 0.0,
                "rec_yards": 0.0, "carries": 0.0, "rush_yards": 0.0,
                "weeks": set(),
            }
        return acc[pid]

    # Quarterbacks are identified from the passer column. Inferring position
    # from targets and carries alone labels a rushing QB as a running back,
    # which then applies the wrong efficiency prior to his projections.
    passers: set = set()
    if "passer_player_id" in df.columns:
        attempts = df[df["passer_player_id"].notna()].groupby("passer_player_id").size()
        passers = set(attempts[attempts >= 10].index)

    receiving = df[df["receiver_player_id"].notna()]
    for (pid, week), grp in receiving.groupby(["receiver_player_id", "week"], sort=False):
        first = grp.iloc[0]
        team = first["posteam"]
        s = slot(pid, first.get("receiver_player_name"), canonical_code(team))
        denom = team_pass.get((team, week), 0.0)
        if denom > 0:
            s["target_share"].append((len(grp) / denom, week_weight.get(week, 1.0)))
        rz = grp[grp["yardline_100"] <= RED_ZONE_YARDLINE]
        rz_denom = team_rz.get((team, week), 0.0)
        if rz_denom > 0:
            s["rz_share"].append((len(rz) / rz_denom, week_weight.get(week, 1.0)))
        s["targets"] += len(grp)
        s["receptions"] += float(grp["complete_pass"].fillna(0).sum())
        s["rec_yards"] += float(
            grp.loc[grp["complete_pass"] == 1, "yards_gained"].fillna(0).sum()
        )
        s["weeks"].add(week)

    rushing = df[df["rusher_player_id"].notna()]
    for (pid, week), grp in rushing.groupby(["rusher_player_id", "week"], sort=False):
        first = grp.iloc[0]
        team = first["posteam"]
        s = slot(pid, first.get("rusher_player_name"), canonical_code(team))
        denom = team_rush.get((team, week), 0.0)
        if denom > 0:
            s["carry_share"].append((len(grp) / denom, week_weight.get(week, 1.0)))
        rz = grp[grp["yardline_100"] <= RED_ZONE_YARDLINE]
        rz_denom = team_rz.get((team, week), 0.0)
        if rz_denom > 0:
            s["rz_share"].append((len(rz) / rz_denom, week_weight.get(week, 1.0)))
        s["carries"] += len(grp)
        s["rush_yards"] += float(grp["yards_gained"].fillna(0).sum())
        s["weeks"].add(week)

    # ── Snap share, where snap counts are available ─────────────────────
    snap_share: dict[tuple, float] = {}
    position: dict[tuple, str] = {}
    if snap_counts:
        by_player: dict[tuple, list] = defaultdict(list)
        for row in snap_counts:
            try:
                week = int(row.get("week"))
            except (TypeError, ValueError):
                continue
            if week not in week_weight:
                continue
            name = _name_key(row.get("player") or "")
            team = canonical_code(row.get("team"))
            if not name or not team:
                continue
            try:
                pct = float(row.get("offense_pct") or 0.0)
            except ValueError:
                pct = 0.0
            by_player[(name, team)].append(pct)
            position[(name, team)] = (row.get("position") or "").strip()
        for key, values in by_player.items():
            snap_share[key] = float(np.mean(values)) if values else 0.0

    # ── Assemble ────────────────────────────────────────────────────────
    profiles: dict[str, UsageProfile] = {}
    for pid, s in acc.items():
        name = s["name"] or ""
        key = (_name_key(name), s["team"])

        targets = s["targets"]
        carries = s["carries"]
        profiles[pid] = UsageProfile(
            player_id=pid,
            player_name=name,
            position=(
                "QB" if pid in passers
                else position.get(key) or _infer_position(targets, carries)
            ),
            team=s["team"] or "",
            snap_share=snap_share.get(key),
            # Route participation is not published; snap share is the closest
            # available proxy and is labelled as itself rather than dressed up.
            route_participation=snap_share.get(key),
            target_share=_weighted(s["target_share"]),
            carry_share=_weighted(s["carry_share"]),
            red_zone_share=_weighted(s["rz_share"]),
            yards_per_target=(s["rec_yards"] / targets) if targets else None,
            yards_per_carry=(s["rush_yards"] / carries) if carries else None,
            catch_rate=(s["receptions"] / targets) if targets else None,
            games_observed=len(s["weeks"]),
        )

    logger.info("built %d usage profiles from %d weeks", len(profiles), len(weeks))
    return profiles


def _infer_position(targets: float, carries: float) -> str:
    """Fallback when snap counts carry no position for this player."""
    if carries > targets * 1.5:
        return "RB"
    if targets > 0:
        return "WR"
    return "UNK"


def top_by_usage(profiles: dict[str, UsageProfile], team: str, *, limit: int = 6) -> list:
    """
    The players on a team worth projecting.

    Books do not post props for deep reserves, and projecting them wastes
    credits on markets that do not exist. Ranking by combined opportunity
    share keeps the list to players who actually have a role.
    """
    members = [p for p in profiles.values() if p.team == team]
    members.sort(
        key=lambda p: (p.target_share or 0.0) + (p.carry_share or 0.0), reverse=True
    )
    return members[:limit]
