"""
Player prop projections: volume first, efficiency second.

Volume is the stable part of a prop and efficiency is the noisy part. A
receiver's route participation and target share persist week to week; his
yards per target does not. So the projection is built as

    volume  =  role share  x  expected team volume
    stat    =  volume      x  efficiency (heavily regressed)

and the uncertainty is carried by the distribution, not by a confidence
label (see nfl/props/distributions.py).

**This model starts cold and says so.** No historical prop lines are cheaply
available, so unlike the game model there is nothing to backtest against. It
learns from our own captured line snapshots, and until roughly six weeks of
graded predictions exist every projection it produces is flagged provisional.
`provisional_reason` carries the specific reason, so the UI can state it
rather than showing a confidence number that has never been checked.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from core.anchoring import assert_market_free
from nfl.props import distributions

logger = logging.getLogger(__name__)

MODEL_KIND = "prop"
MODEL_VERSION = "0.2.0"

# Graded predictions before prop confidence stops being provisional. Roughly
# six NFL weeks of picks.
CALIBRATION_THRESHOLD = 40

# How hard recent efficiency is pulled toward a positional baseline. Efficiency
# is the noisiest input in the chain, and a receiver who averaged 18 yards per
# catch over three games has told you very little.
EFFICIENCY_REGRESSION_GAMES = 8.0

# Volume share is regressed too, and for the same reason. An earlier version
# regressed only efficiency, which was inconsistent: a 40.6% target share over
# three games is no more trustworthy than an 18-yard-per-target average over
# three games, and it drove the single largest projection on the board.
# League-leading target share is roughly 30-32%, so 40.6% was noise presented
# as a role.
#
# Lower than the efficiency constant because share stabilises faster — it is
# bounded, and a player's snap count constrains it — so three games carry real
# information about role even when they say little about efficiency.
USAGE_REGRESSION_GAMES = 3.0

# Priors are the share a rotation player at that position typically commands,
# not a league average across all players (which would be dragged down by
# deep reserves who never see the field).
POSITION_USAGE_PRIOR = {
    "WR": {"target_share": 0.15, "carry_share": 0.01},
    "TE": {"target_share": 0.12, "carry_share": 0.00},
    "RB": {"target_share": 0.08, "carry_share": 0.35},
    "QB": {"target_share": 0.00, "carry_share": 0.10},
}
DEFAULT_USAGE_PRIOR = {"target_share": 0.10, "carry_share": 0.05}

# Positional priors for yards per opportunity, used as the regression target.
POSITION_EFFICIENCY_PRIOR = {
    "WR": {"yards_per_target": 8.4, "catch_rate": 0.63},
    "TE": {"yards_per_target": 7.6, "catch_rate": 0.69},
    "RB": {"yards_per_target": 6.2, "catch_rate": 0.76, "yards_per_carry": 4.3},
    "QB": {"yards_per_attempt": 7.1},
}
DEFAULT_TEAM_PLAYS = 63.0


@dataclass
class UsageProfile:
    """
    A player's role, measured over recent games.

    These are the inputs that persist. `games_observed` is carried through so
    a projection built on two games cannot be mistaken for one built on eight.
    """
    player_id: str
    player_name: str
    position: str
    team: str
    snap_share: float | None = None
    route_participation: float | None = None
    target_share: float | None = None
    carry_share: float | None = None
    red_zone_share: float | None = None
    yards_per_target: float | None = None
    yards_per_carry: float | None = None
    catch_rate: float | None = None
    games_observed: int = 0

    def as_features(self) -> dict:
        return {
            "snap_share": self.snap_share,
            "route_participation": self.route_participation,
            "target_share": self.target_share,
            "carry_share": self.carry_share,
            "red_zone_share": self.red_zone_share,
            "yards_per_target": self.yards_per_target,
            "yards_per_carry": self.yards_per_carry,
            "catch_rate": self.catch_rate,
            "games_observed": self.games_observed,
            "position": self.position,
        }


@dataclass
class PropProjection:
    stat: str
    projection: distributions.Projection
    attribution: dict
    features: dict
    is_provisional: bool = True
    provisional_reason: str | None = None
    warnings: list = field(default_factory=list)


def _regress(observed: float | None, prior: float, games: int,
             k: float = EFFICIENCY_REGRESSION_GAMES) -> float:
    """Shrink an observed rate toward a positional prior by sample size."""
    if observed is None:
        return prior
    w = games / (games + k)
    return w * observed + (1 - w) * prior


def _regressed_share(usage: "UsageProfile", key: str) -> float:
    """
    A player's volume share, shrunk toward the prior for his position.

    Returns 0.0 rather than the prior when the player has never recorded this
    kind of opportunity: a receiver with no carries should project zero rushing
    yards, not a replacement-level back's workload.
    """
    observed = getattr(usage, key, None)
    if not observed:
        return 0.0
    prior = POSITION_USAGE_PRIOR.get(usage.position, DEFAULT_USAGE_PRIOR).get(key, 0.0)
    return _regress(observed, prior, usage.games_observed, k=USAGE_REGRESSION_GAMES)


def project(
    usage: UsageProfile,
    stat: str,
    *,
    expected_team_plays: float = DEFAULT_TEAM_PLAYS,
    opponent_adjustment: float = 1.0,
    pace_adjustment: float = 1.0,
    availability: float = 1.0,
    graded_predictions: int = 0,
) -> PropProjection:
    """
    Project one stat for one player.

    `availability` is the probability the player is active and in his usual
    role, from the injury layer. It multiplies volume rather than being a
    separate flag, because a 72%-to-play player is a genuinely smaller bet,
    not the same bet with a warning attached.

    Takes no line and no price. There is no parameter one could arrive in.
    """
    features = usage.as_features()
    features.update({
        "expected_team_plays": expected_team_plays,
        "opponent_adjustment": opponent_adjustment,
        "pace_adjustment": pace_adjustment,
        "availability": availability,
    })
    assert_market_free(features, context="prop projection features")

    prior = POSITION_EFFICIENCY_PRIOR.get(usage.position, {})
    games = usage.games_observed
    warnings: list[str] = []
    plays = expected_team_plays * pace_adjustment

    contributions: dict[str, float] = {}

    if stat == "receptions":
        share = _regressed_share(usage, "target_share")
        targets = plays * 0.58 * share            # ~58% of plays are dropbacks
        catch = _regress(usage.catch_rate, prior.get("catch_rate", 0.65), games)
        mean = targets * catch * opponent_adjustment * availability
        contributions = {
            "target_volume": round(targets, 3),
            "catch_rate": round(catch, 3),
            "opponent_adjustment": round((opponent_adjustment - 1) * mean, 3),
            "availability": round((availability - 1) * mean, 3),
        }

    elif stat in ("receiving_yards",):
        share = _regressed_share(usage, "target_share")
        targets = plays * 0.58 * share
        ypt = _regress(usage.yards_per_target, prior.get("yards_per_target", 8.0), games)
        mean = targets * ypt * opponent_adjustment * availability
        contributions = {
            "target_volume": round(targets, 3),
            "yards_per_target": round(ypt, 3),
            "opponent_adjustment": round((opponent_adjustment - 1) * mean, 3),
            "availability": round((availability - 1) * mean, 3),
        }

    elif stat in ("rushing_yards",):
        share = _regressed_share(usage, "carry_share")
        carries = plays * 0.42 * share
        ypc = _regress(usage.yards_per_carry, prior.get("yards_per_carry", 4.3), games)
        mean = carries * ypc * opponent_adjustment * availability
        contributions = {
            "carry_volume": round(carries, 3),
            "yards_per_carry": round(ypc, 3),
            "opponent_adjustment": round((opponent_adjustment - 1) * mean, 3),
            "availability": round((availability - 1) * mean, 3),
        }

    elif stat in ("rushing_attempts",):
        share = _regressed_share(usage, "carry_share")
        mean = plays * 0.42 * share * availability
        contributions = {"carry_share": round(share, 4),
                         "expected_plays": round(plays, 2)}

    elif stat == "anytime_td":
        rz = usage.red_zone_share or (
            _regressed_share(usage, "target_share")
            or _regressed_share(usage, "carry_share")
        )
        rz = _regress(
            rz, POSITION_USAGE_PRIOR.get(usage.position, DEFAULT_USAGE_PRIOR)
            .get("target_share", 0.1),
            usage.games_observed, k=USAGE_REGRESSION_GAMES,
        ) if rz else 0.0
        # Teams average roughly 2.3 offensive touchdowns a game.
        mean = 2.3 * rz * opponent_adjustment * availability
        contributions = {
            "red_zone_share": round(rz, 4),
            "opponent_adjustment": round((opponent_adjustment - 1) * mean, 3),
            "availability": round((availability - 1) * mean, 3),
        }

    else:
        warnings.append(f"no projection rule for stat {stat!r}")
        mean = 0.0

    dist = distributions.build(stat, max(mean, 1e-6))
    if dist.is_fallback:
        warnings.append(
            f"{stat} has no modelled distribution; falling back to Normal, "
            "which is wrong for counts and bounded stats"
        )

    # ── Provisional status ──────────────────────────────────────────────
    reasons = []
    if graded_predictions < CALIBRATION_THRESHOLD:
        reasons.append(
            f"prop model has {graded_predictions} graded predictions; "
            f"confidence is uncalibrated below {CALIBRATION_THRESHOLD}"
        )
    if games < 4:
        reasons.append(f"usage measured over only {games} games")
    if availability < 0.9:
        reasons.append(f"availability {availability:.0%} — role is uncertain")

    attribution = {
        "baseline": round(mean, 4),
        "baseline_meaning": f"projected {stat} from role volume and regressed efficiency",
        "factors": {k: v for k, v in contributions.items()
                    if isinstance(v, (int, float))},
        "total": round(mean, 4),
        "model_version": MODEL_VERSION,
        "distribution": dist.family,
    }

    return PropProjection(
        stat=stat,
        projection=dist,
        attribution=attribution,
        features=features,
        is_provisional=bool(reasons),
        provisional_reason="; ".join(reasons) or None,
        warnings=warnings,
    )
