"""
Opponent-adjusted team ratings, with shrinkage toward a prior.

Two problems have to be solved together.

**Schedule.** Raw EPA splits are confounded by who you played. A defence that
has faced three backup quarterbacks looks elite. The adjustment solves for
offensive and defensive ratings jointly via ridge regression, so each team's
rating is net of the opponents it actually faced:

    observed_off_epa[team, game] ≈ mean + off[team] - def[opponent] + home

**Sample size.** Week 3 EPA is close to noise, and a model that treats it as
signal will chase it. Two mechanisms handle this. The ridge penalty itself
pulls every rating toward the league mean, hardest when a team has few plays.
On top of that, the current season is blended with the previous season's final
rating by games played, so early weeks lean on what we already knew and the
blend crosses over around `CARRYOVER_GAMES`.

`CARRYOVER_GAMES` and `RIDGE_LAMBDA` are the two numbers that decide how fast
the model trusts new information. They are fitted on the validation seasons
(2020-2022 per docs/backtest_protocol.md), never on the holdout.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

from nfl.model.features import RATING_COLUMNS

logger = logging.getLogger(__name__)

# Ridge penalty on team effects. Higher pulls harder toward the league mean.
RIDGE_LAMBDA = 4.0

# Games of the current season at which it carries equal weight with the prior
# season's final rating. Below this, last year dominates.
CARRYOVER_GAMES = 6.0

# How much of a team's prior-season rating survives the offseason. Rosters,
# coordinators and quarterbacks turn over, so last year is informative but
# heavily discounted.
OFFSEASON_DECAY = 0.55


@dataclass
class RatingSet:
    """Opponent-adjusted ratings as of a point in time."""
    offense: dict[str, dict[str, float]]
    defense: dict[str, dict[str, float]]
    home_effect: dict[str, float]
    league_mean: dict[str, float]
    games_played: dict[str, int]

    def team_rating(self, team: str, metric: str, side: str) -> float:
        src = self.offense if side == "off" else self.defense
        return src.get(team, {}).get(metric, 0.0)


def _ridge_adjust(
    rows: pd.DataFrame, metric: str, lam: float = RIDGE_LAMBDA
) -> tuple[dict, dict, float, float]:
    """
    Solve for offensive and defensive team effects on one metric.

    Weighted by plays, so a 75-play game counts for more than a 45-play one.
    Returns (offense, defense, home_effect, league_mean).
    """
    df = rows.dropna(subset=[metric, "team", "opponent"])
    if df.empty:
        return {}, {}, 0.0, 0.0

    teams = sorted(set(df["team"]) | set(df["opponent"]))
    index = {t: i for i, t in enumerate(teams)}
    n_teams = len(teams)

    # Columns: [offence effects | defence effects | home]
    X = np.zeros((len(df), 2 * n_teams + 1))
    for row_i, (_, r) in enumerate(df.iterrows()):
        X[row_i, index[r["team"]]] = 1.0
        X[row_i, n_teams + index[r["opponent"]]] = -1.0
        X[row_i, -1] = 1.0 if r["is_home"] else 0.0

    y = df[metric].to_numpy(dtype=float)
    league_mean = float(np.average(y, weights=df.get("off_plays", pd.Series(1, index=df.index))))
    y = y - league_mean

    weights = df.get("off_plays", pd.Series(1.0, index=df.index)).to_numpy(dtype=float)
    weights = weights / weights.mean()
    W = np.diag(weights)

    # Penalise team effects but not the home term, which is a real constant.
    penalty = np.eye(X.shape[1]) * lam
    penalty[-1, -1] = 0.0

    try:
        beta = np.linalg.solve(X.T @ W @ X + penalty, X.T @ W @ y)
    except np.linalg.LinAlgError:
        logger.warning("ridge solve failed for %s; returning zeros", metric)
        return {}, {}, 0.0, league_mean

    offense = {t: float(beta[index[t]]) for t in teams}
    defense = {t: float(beta[n_teams + index[t]]) for t in teams}
    return offense, defense, float(beta[-1]), league_mean


def compute_ratings(
    current: pd.DataFrame,
    prior: RatingSet | None = None,
    *,
    lam: float = RIDGE_LAMBDA,
    carryover_games: float = CARRYOVER_GAMES,
    metrics: tuple = RATING_COLUMNS,
) -> RatingSet:
    """
    Ratings from the games played so far, blended with the prior season.

    Only the offensive metrics are solved. That is not a simplification: the
    regression

        observed_off[team, game] = mean + off[team] - def[opponent] + home

    yields BOTH sides from one fit — `off[]` is how much each offence
    produces, `def[]` is how much each defence suppresses. Solving the `def_*`
    columns separately, as an earlier version did, fits a second and
    conceptually different model whose coefficients then overwrite the first.
    That bug collapsed every matchup differential to roughly zero and left the
    margin model with nothing to work with.

    `current` must contain only games already played at the point being
    predicted. Passing future games is the leakage that makes a backtest
    meaningless, so the backtest slices before calling.
    """
    offense: dict[str, dict[str, float]] = {}
    defense: dict[str, dict[str, float]] = {}
    home_effect: dict[str, float] = {}
    league_mean: dict[str, float] = {}

    games_played = (
        current.groupby("team").size().to_dict() if not current.empty else {}
    )

    off_metrics = tuple(m for m in metrics if m.startswith("off_"))

    for metric in off_metrics:
        if metric not in current.columns:
            continue
        off, dfn, home, mean = _ridge_adjust(current, metric, lam=lam)
        home_effect[metric] = home
        league_mean[metric] = mean

        teams = set(off) | set(dfn)
        if prior:
            teams |= set(prior.offense) | set(prior.defense)

        off_out, def_out = {}, {}
        for team in teams:
            n = games_played.get(team, 0)
            # Weight on the current season rises with games played and reaches
            # parity with the prior at `carryover_games`.
            w = n / (n + carryover_games) if (n + carryover_games) else 0.0
            prior_off = (
                prior.team_rating(team, metric, "off") * OFFSEASON_DECAY if prior else 0.0
            )
            prior_def = (
                prior.team_rating(team, metric, "def") * OFFSEASON_DECAY if prior else 0.0
            )
            off_out[team] = w * off.get(team, 0.0) + (1 - w) * prior_off
            def_out[team] = w * dfn.get(team, 0.0) + (1 - w) * prior_def

        offense[metric] = off_out
        defense[metric] = def_out

    # Reshape to team -> metric -> value.
    by_team_off: dict[str, dict[str, float]] = {}
    by_team_def: dict[str, dict[str, float]] = {}
    for metric, values in offense.items():
        for team, v in values.items():
            by_team_off.setdefault(team, {})[metric] = v
    for metric, values in defense.items():
        for team, v in values.items():
            by_team_def.setdefault(team, {})[metric] = v

    return RatingSet(
        offense=by_team_off,
        defense=by_team_def,
        home_effect=home_effect,
        league_mean=league_mean,
        games_played=games_played,
    )


def matchup_features(
    ratings: RatingSet, home: str, away: str, *, metrics: tuple = RATING_COLUMNS
) -> dict:
    """
    Turn two teams' ratings into the matchup inputs the margin model consumes.

    Each entry nets one side's offence against the other's defence — the
    quantity that actually predicts production. Both come from the same
    offensive solve, so `off` and `def` are on one consistent scale.
    """
    features: dict[str, float] = {}
    for metric in metrics:
        if not metric.startswith("off_"):
            continue
        stem = metric[len("off_"):]
        home_off = ratings.team_rating(home, metric, "off")
        away_def = ratings.team_rating(away, metric, "def")
        away_off = ratings.team_rating(away, metric, "off")
        home_def = ratings.team_rating(home, metric, "def")

        features[f"home_{stem}_matchup"] = home_off - away_def
        features[f"away_{stem}_matchup"] = away_off - home_def
        features[f"{stem}_advantage"] = (home_off - away_def) - (away_off - home_def)

    features["home_games_played"] = ratings.games_played.get(home, 0)
    features["away_games_played"] = ratings.games_played.get(away, 0)
    # Early-season predictions lean on the prior and deserve less confidence.
    features["min_games_played"] = min(
        ratings.games_played.get(home, 0), ratings.games_played.get(away, 0)
    )
    return features
