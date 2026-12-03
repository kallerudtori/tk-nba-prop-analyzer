"""
Walk-forward backtest, per docs/backtest_protocol.md.

Train on everything through season N, predict season N+1, roll forward. Every
game is predicted by a model that never saw it, and ratings for a game in week
W use only weeks before W, so nothing leaks.

Why walk-forward rather than the single split originally specified: a 544-game
holdout has a ±2.1% standard error, which puts the 52.4% break-even point 1.1σ
from a coin flip. It cannot distinguish a working model from a broken one in
either direction. Rolling 2006-2025 gives roughly 5,300 out-of-sample games
and ±0.7%, and shows whether an edge is stable across eras or concentrated in
one lucky stretch.

The market line enters this module only as a *scoring* benchmark, after every
projection is already formed. That is why this file lives outside
`nfl/model/`'s projection path for market purposes — it imports `nfl.market`
deliberately, and is therefore excluded from the projection package scan by
being named in `MARKET_EVALUATION_MODULES`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from core.calibration import wilson_interval
from nfl.model import game_model
from nfl.model.features import RATING_COLUMNS
from nfl.model.ratings import compute_ratings, matchup_features
from nfl.schedule import situational_features

logger = logging.getLogger(__name__)

# Threshold grid for the monotonicity check, in points of edge.
EDGE_THRESHOLDS = (0.0, 1.0, 2.0, 3.0, 4.0, 6.0)


@dataclass
class BacktestResult:
    predictions: pd.DataFrame
    n: int = 0
    model_rmse: float | None = None
    model_mae: float | None = None
    market_rmse: float | None = None
    market_mae: float | None = None
    ats_by_threshold: list = field(default_factory=list)
    brier: float | None = None
    seasons: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "n": self.n,
            "model_rmse": self.model_rmse,
            "model_mae": self.model_mae,
            "market_rmse": self.market_rmse,
            "market_mae": self.market_mae,
            "rmse_gap_vs_market": (
                round(self.model_rmse - self.market_rmse, 4)
                if self.model_rmse and self.market_rmse else None
            ),
            "brier": self.brier,
            "ats_by_threshold": self.ats_by_threshold,
            "seasons": self.seasons,
        }


def _load_team_games(seasons, agg_dir="/tmp/nflverse-cache/agg") -> pd.DataFrame:
    frames = []
    for s in seasons:
        path = f"{agg_dir}/team_games_{s}.parquet"
        try:
            frames.append(pd.read_parquet(path))
        except Exception:
            logger.warning("no cached team-games for %s", s)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _schedule_frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    for col in ("season", "week", "home_score", "away_score"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    for col in ("spread_line", "total_line"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def run(
    *,
    schedule_rows: list[dict],
    train_through: int,
    test_seasons: list[int],
    agg_dir: str = "/tmp/nflverse-cache/agg",
    min_train_seasons: int = 3,
) -> BacktestResult:
    """
    Walk forward across `test_seasons`, refitting after each one.

    For each test season the margin model is fitted on every completed game up
    to the start of that season; within the season, team ratings are rebuilt
    each week from games already played.
    """
    sched = _schedule_frame(schedule_rows)
    all_seasons = sorted(set(range(max(2006, train_through - 20), max(test_seasons) + 1)))
    team_games = _load_team_games(all_seasons, agg_dir)
    if team_games.empty:
        raise RuntimeError("no cached team-game aggregates; build them first")

    records: list[dict] = []

    for test_season in sorted(test_seasons):
        train_seasons = [s for s in all_seasons if s < test_season]
        if len(train_seasons) < min_train_seasons:
            continue

        # ── Fit the margin model on completed prior seasons ──────────────
        train_rows, train_margins = [], []
        prior_ratings = None
        for season in train_seasons:
            season_tg = team_games[team_games["season"] == season]
            season_sched = sched[(sched["season"] == season) &
                                 sched["home_score"].notna()]
            ratings = compute_ratings(season_tg, prior_ratings)
            for _, g in season_sched.iterrows():
                feats = _features_for(g, ratings)
                if feats is None:
                    continue
                train_rows.append(feats)
                train_margins.append(float(g["home_score"] - g["away_score"]))
            prior_ratings = ratings

        model = game_model.fit(train_rows, train_margins)
        logger.info(
            "season %s: fitted on %d games, HFA=%.2f, sigma=%.2f",
            test_season, model.n_train, model.intercept, model.sigma,
        )

        # ── Predict the test season week by week ─────────────────────────
        season_tg = team_games[team_games["season"] == test_season]
        season_sched = sched[(sched["season"] == test_season) &
                             sched["home_score"].notna()]
        weeks = sorted(season_sched["week"].dropna().unique())

        for week in weeks:
            # Ratings use only games already played this season.
            played = season_tg[season_tg["week"] < week]
            ratings = compute_ratings(played, prior_ratings)

            for _, g in season_sched[season_sched["week"] == week].iterrows():
                feats = _features_for(g, ratings)
                if feats is None:
                    continue
                proj = game_model.predict(model, feats)
                actual = float(g["home_score"] - g["away_score"])
                records.append({
                    "season": int(g["season"]),
                    "week": int(g["week"]),
                    "game_id": g["game_id"],
                    "home_team": g["home_team"],
                    "away_team": g["away_team"],
                    "projected_margin": proj.margin,
                    "win_probability": proj.win_probability,
                    "actual_margin": actual,
                    # Market columns are scoring inputs only, joined after the
                    # projection already exists.
                    "closing_spread": g.get("spread_line"),
                    "min_games_played": feats.get("min_games_played", 0),
                })

        prior_ratings = compute_ratings(season_tg, prior_ratings)

    return _score(pd.DataFrame(records), test_seasons)


def _features_for(game_row, ratings) -> dict | None:
    """Matchup + situational inputs for one game. No market data."""
    home, away = game_row["home_team"], game_row["away_team"]
    if not home or not away:
        return None
    raw = dict(game_row)
    feats = matchup_features(ratings, home, away, metrics=RATING_COLUMNS)
    feats.update(situational_features(raw))
    # Historical observed wind, where nflverse has it.
    wind = raw.get("wind")
    try:
        feats["wind_mph"] = float(wind) if wind not in (None, "", "NA") else 0.0
    except (TypeError, ValueError):
        feats["wind_mph"] = 0.0
    return feats


def _score(df: pd.DataFrame, seasons: list[int]) -> BacktestResult:
    """Compute the acceptance criteria from docs/backtest_protocol.md."""
    if df.empty:
        return BacktestResult(predictions=df)

    err = df["projected_margin"] - df["actual_margin"]
    result = BacktestResult(
        predictions=df,
        n=len(df),
        model_rmse=round(float(np.sqrt((err ** 2).mean())), 4),
        model_mae=round(float(err.abs().mean()), 4),
        seasons=sorted(int(s) for s in df["season"].unique()),
    )

    # Criterion 1: margin accuracy versus the closing line, on the same games.
    with_line = df[df["closing_spread"].notna()].copy()
    if not with_line.empty:
        # nflverse `spread_line` is positive when the home team is favoured,
        # matching our margin convention.
        merr = with_line["closing_spread"] - with_line["actual_margin"]
        result.market_rmse = round(float(np.sqrt((merr ** 2).mean())), 4)
        result.market_mae = round(float(merr.abs().mean()), 4)

        # Criterion 2: ATS hit rate by edge threshold (the monotonicity test).
        with_line["edge"] = with_line["projected_margin"] - with_line["closing_spread"]
        # nflverse `spread_line` is the EXPECTED HOME MARGIN: positive when the
        # home team is favoured (verified — games at spread_line >= 7 are won
        # by the home team 80% of the time). So the home side covers when the
        # actual margin exceeds it. Negating here instead produced a 24% ATS
        # rate, which is how the error announced itself.
        with_line["home_covered"] = (
            with_line["actual_margin"] > with_line["closing_spread"]
        )
        pushes = with_line["actual_margin"] == with_line["closing_spread"]
        graded = with_line[~pushes]

        rows = []
        for threshold in EDGE_THRESHOLDS:
            sel = graded[graded["edge"].abs() >= threshold]
            if sel.empty:
                rows.append({"threshold": threshold, "n": 0, "ats": None, "ci": None})
                continue
            # Back the side the model's edge points to.
            backed_home = sel["edge"] > 0
            won = np.where(backed_home, sel["home_covered"], ~sel["home_covered"])
            hits = int(won.sum())
            rows.append({
                "threshold": threshold,
                "n": int(len(sel)),
                "ats": round(hits / len(sel), 4),
                "ci": wilson_interval(hits, len(sel)),
            })
        result.ats_by_threshold = rows

    # Criterion 3: calibration of the win probability.
    wp = df["win_probability"].astype(float)
    outcome = (df["actual_margin"] > 0).astype(int)
    result.brier = round(float(((wp - outcome) ** 2).mean()), 5)

    return result
