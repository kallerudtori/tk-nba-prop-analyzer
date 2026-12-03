"""
Weekly projection job — the piece that turns the model into output.

Runs in the pipeline order the whole system is built around, and the order is
visible in the code rather than merely intended:

    1. ingest schedule and build ratings from games ALREADY PLAYED
    2. project each game and WRITE THE PREDICTION           <- no odds in scope
    3. generate the explanation from the attribution        <- still no odds
    4. only now fetch the market and join it
    5. compute edge = projection - market, downstream

Steps 1-3 happen inside `_project_and_store`, which never receives an odds
client. Step 4 opens one. If that separation is ever broken,
`store_prediction` raises on the feature snapshot and
`tests/test_anti_anchoring.py` fails on the import graph.

Scheduled on Railway, Tuesday after the grading job:

    python -m jobs.project_week --season 2026 --week 14
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import select

from core.config import NFL
from core.db import session_scope
from core.explanations import build as build_explanation
from core.models import Game, ModelVersion, Prediction
from core.predictions import attach_explanation, store_prediction
from nfl import nflverse, schedule
from nfl.model import game_model, totals
from nfl.model.features import RATING_COLUMNS, team_game_rows
from nfl.model.ratings import compute_ratings, matchup_features
from nfl.props import usage as prop_usage
from nfl.props.model import project as project_prop

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("project_week")

TRAIN_SEASONS = 6          # seasons of history used to fit the margin model

# Players per team to project props for. Books do not post markets for deep
# reserves, so projecting them spends effort on lines that do not exist.
PROP_PLAYERS_PER_TEAM = 5

# Stats projected per player, filtered by position below.
PROP_STATS = {
    "WR": ("receptions", "receiving_yards", "anytime_td"),
    "TE": ("receptions", "receiving_yards", "anytime_td"),
    "RB": ("rushing_yards", "rushing_attempts", "receptions", "anytime_td"),
    "QB": (),          # passing props need a passer-volume model; not built yet
}

# Below this, refuse to fit rather than publish projections from a model that
# learned nothing. Roughly two seasons.
MIN_TRAIN_GAMES = 500


def ensure_prop_version(session) -> ModelVersion:
    """
    The prop model version. Always a challenger: it starts cold.

    No historical prop lines are cheaply available, so unlike the game model
    there is nothing to backtest against. It learns from our own captured
    snapshots, and every projection is flagged provisional until roughly six
    weeks of graded predictions exist.
    """
    from nfl.props.model import MODEL_VERSION as PROP_VERSION

    version = f"props-{PROP_VERSION}"
    existing = session.execute(
        select(ModelVersion).where(
            ModelVersion.sport == NFL, ModelVersion.kind == "prop",
            ModelVersion.version == version,
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    model_version = ModelVersion(
        sport=NFL, kind="prop", version=version, status="challenger",
        params={"source": "volume-first usage model"},
        notes=(
            "Cold start. No historical prop lines are cheaply available, so "
            "this model has never been backtested and learns from our own "
            "captured line snapshots. Every projection is provisional until "
            "~40 graded predictions exist."
        ),
    )
    session.add(model_version)
    session.flush()
    return model_version


def _project_props(session, *, model_version, games, profiles, availability) -> int:
    """
    Project player props for the week.

    Usage profiles are built only from games already played (the caller passes
    `through_week`), so a player's own performance in the game being predicted
    never informs his projection.
    """
    written = 0
    for game in games:
        for team, opponent in ((game.home_team, game.away_team),
                               (game.away_team, game.home_team)):
            for profile in prop_usage.top_by_usage(
                profiles, team, limit=PROP_PLAYERS_PER_TEAM
            ):
                stats = PROP_STATS.get(profile.position, ("receptions",))
                for stat in stats:
                    available = availability.get(profile.player_id, 1.0)
                    if available <= 0.0:
                        continue      # ruled out; no market worth projecting
                    projection = project_prop(
                        profile, stat, availability=available,
                        graded_predictions=0,
                    )
                    if projection.projection.mean <= 0.05:
                        continue      # no meaningful role in this stat
                    store_prediction(
                        session, sport=NFL, game_id=game.id,
                        model_version_id=model_version.id, target="prop",
                        subject=profile.player_name, stat=stat,
                        projection=projection.projection.mean,
                        distribution={
                            **projection.projection.as_dict(),
                            "provisional_reason": projection.provisional_reason,
                            "team": profile.team,
                            "opponent": opponent,
                        },
                        feature_snapshot=projection.features,
                        attribution=projection.attribution,
                        is_shadow=True,
                    )
                    written += 1
    return written


def _availability_map(session, season: int, week: int) -> dict:
    """
    Probability each player is active, from the injury snapshots.

    Availability multiplies projected volume rather than acting as a flag: a
    player at 72% to play is a genuinely smaller bet, not the same bet with a
    warning attached.
    """
    from core.models import InjurySnapshot
    from nfl.injuries import PLAY_PROBABILITY_PRIOR, trajectory

    rows = session.execute(
        select(InjurySnapshot).where(
            InjurySnapshot.season == season, InjurySnapshot.week == week
        )
    ).scalars().all()
    by_player: dict[str, list] = {}
    for row in rows:
        by_player.setdefault(row.gsis_id, []).append(row)
    out = {}
    for gsis, snaps in by_player.items():
        t = trajectory(snaps)
        out[gsis] = t.get("play_probability_prior")
        if out[gsis] is None:
            out[gsis] = PLAY_PROBABILITY_PRIOR.get(t.get("report_status"), 1.0)
    return out


def ensure_totals_version(session, params: dict) -> ModelVersion:
    """
    The totals champion, also in shadow mode.

    Walk-forward 2009-2025: RMSE 13.597 vs market 13.253 (a smaller gap than
    the sides model managed), full-slate 51.0% which fails, and a rising
    edge-threshold curve whose top bucket hits 56.2% on n=381 with a 95%
    interval of [51.1%, 61.1%]. That interval contains the 52.4% break-even,
    so the edge is consistent with the data but not demonstrated by it, and
    a 5.2% rise against a 5.0% noise band is too close to call. Shadow mode
    tracks it on live CLV instead of acting on it.
    """
    version = params.get("version", totals.MODEL_VERSION)
    existing = session.execute(
        select(ModelVersion).where(
            ModelVersion.sport == NFL, ModelVersion.kind == "game",
            ModelVersion.version == f"totals-{version}",
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    model_version = ModelVersion(
        sport=NFL, kind="game", version=f"totals-{version}", status="challenger",
        params=params, feature_list=list(totals.FEATURE_ORDER),
        notes=(
            "Totals, shadow mode. Walk-forward 2009-2025: RMSE 13.597 vs "
            "market 13.253; full slate 51.0% (fails); top edge bucket 56.2% "
            "on n=381, CI [51.1%, 61.1%] which includes the 52.4% "
            "break-even. Promising, not demonstrated. ~1.2 qualifying games "
            "per week at that threshold."
        ),
    )
    session.add(model_version)
    session.flush()
    return model_version


def ensure_model_version(session, params: dict) -> ModelVersion:
    """
    Get the champion game model, creating it on first run.

    A new champion is created in shadow mode: `is_shadow` on its predictions
    means they are published and graded but never staked. The backtest found
    no edge on sides, so shadow is the correct default and promotion has to be
    earned on live CLV rather than assumed at deploy time.
    """
    version = params.get("version", game_model.MODEL_VERSION)
    existing = session.execute(
        select(ModelVersion).where(
            ModelVersion.sport == NFL, ModelVersion.kind == "game",
            ModelVersion.version == version,
        )
    ).scalar_one_or_none()
    if existing:
        return existing

    model_version = ModelVersion(
        sport=NFL, kind="game", version=version, status="champion",
        params=params, feature_list=list(game_model.FEATURE_ORDER),
        notes=(
            "Shadow mode. Walk-forward 2009-2025 over 4,630 out-of-sample "
            "games: RMSE 13.665 vs market 13.117, ATS 50.3% "
            "[48.9%, 51.8%] against a 52.4% break-even, flat edge-threshold "
            "curve. No demonstrated edge; publishes projections and captures "
            "CLV, recommends no stakes."
        ),
    )
    session.add(model_version)
    session.flush()
    return model_version


def _season_team_games(season: int) -> pd.DataFrame:
    """Team-game aggregates for a season, from cache when available."""
    import os
    path = f"/tmp/nflverse-cache/agg/team_games_{season}.parquet"
    if os.path.exists(path):
        return pd.read_parquet(path)
    rows = team_game_rows(nflverse.load_play_by_play(season))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rows.to_parquet(path, index=False)
    return rows


def fit_model(sched: pd.DataFrame, season: int) -> game_model.GameModel:
    """Fit the margin model on completed seasons before `season`."""
    rows, margins = [], []
    failed_seasons: list[str] = []
    prior = None
    for train_season in range(season - TRAIN_SEASONS, season):
        try:
            tg = _season_team_games(train_season)
        except Exception as exc:
            logger.warning("skipping %s: %s", train_season, exc)
            failed_seasons.append(f"{train_season}: {exc}")
            continue
        ratings = compute_ratings(tg, prior)
        played = sched[(sched["season"] == train_season) & sched["home_score"].notna()]
        for _, g in played.iterrows():
            feats = _features(g, ratings)
            if feats:
                rows.append(feats)
                margins.append(float(g["home_score"] - g["away_score"]))
        prior = ratings
    # A model fitted on nothing still produces numbers — HFA 0.00 and every
    # coefficient zero — and would publish them as projections. An earlier
    # version swallowed per-season load failures and did exactly that before
    # crashing later for an unrelated reason. Refuse instead.
    if len(rows) < MIN_TRAIN_GAMES:
        raise RuntimeError(
            f"only {len(rows)} training games available (need "
            f"{MIN_TRAIN_GAMES}); refusing to fit a model on this. "
            + (f"Seasons that failed to load: {'; '.join(failed_seasons)}"
               if failed_seasons else "No season data loaded at all.")
        )
    logger.info("fitting margin model on %d completed games", len(rows))
    return game_model.fit(rows, margins)


def _features(game_row, ratings) -> dict | None:
    """Matchup + situational inputs. Contains no market data, by construction."""
    home, away = game_row.get("home_team"), game_row.get("away_team")
    if not home or not away:
        return None
    feats = matchup_features(ratings, home, away, metrics=RATING_COLUMNS)
    feats.update(schedule.situational_features(dict(game_row)))
    wind = game_row.get("wind")
    try:
        feats["wind_mph"] = float(wind) if wind not in (None, "", "NA") else 0.0
    except (TypeError, ValueError):
        feats["wind_mph"] = 0.0
    return feats


def _pace(tg) -> dict:
    """Plays per game by team. Pace matters for totals and cancels for margins."""
    if tg is None or len(tg) == 0:
        return {}
    return tg.groupby("team")["off_plays"].mean().to_dict()


def fit_totals(sched, season: int) -> "totals.TotalsModel":
    rows, ys, prior = [], [], None
    for train_season in range(season - TRAIN_SEASONS, season):
        try:
            tg = _season_team_games(train_season)
        except Exception:
            continue
        ratings = compute_ratings(tg, prior)
        pace = _pace(tg)
        played = sched[(sched["season"] == train_season) & sched["home_score"].notna()]
        for _, g in played.iterrows():
            f = _totals_features(g, ratings, pace)
            if f:
                rows.append(f)
                ys.append(float(g["home_score"] + g["away_score"]))
        prior = ratings
    if len(rows) < MIN_TRAIN_GAMES:
        raise RuntimeError(
            f"only {len(rows)} training games for the totals model (need "
            f"{MIN_TRAIN_GAMES}); refusing to fit."
        )
    return totals.fit(rows, ys)


def _totals_features(row, ratings, pace) -> dict | None:
    home, away = row.get("home_team"), row.get("away_team")
    if not home or not away:
        return None
    sit = schedule.situational_features(dict(row))
    sit["combined_pace"] = pace.get(home, 63.0) + pace.get(away, 63.0)
    wind = row.get("wind")
    try:
        sit["wind_mph"] = float(wind) if wind not in (None, "", "NA") else 0.0
    except (TypeError, ValueError):
        sit["wind_mph"] = 0.0
    return totals.normalise_features(ratings, home, away, sit)


def _project_totals(session, *, model, model_version, games, ratings, sched, pace) -> int:
    """Totals projections, written before any line is fetched."""
    written = 0
    by_id = {r["game_id"]: r for _, r in sched.iterrows()}
    for game in games:
        row = by_id.get(game.source_game_id)
        if row is None:
            continue
        feats = _totals_features(row, ratings, pace)
        if feats is None:
            continue
        proj = totals.predict(model, feats)
        prediction = store_prediction(
            session, sport=NFL, game_id=game.id,
            model_version_id=model_version.id, target="total",
            subject=f"{game.away_team} @ {game.home_team}",
            projection=proj.total, feature_snapshot=proj.features,
            attribution=proj.attribution, is_shadow=True,
        )
        explanation = build_explanation(
            proj.attribution, proj.features,
            subject=f"the combined total in {game.away_team} @ {game.home_team}",
            units="points",
        )
        attach_explanation(session, prediction.id, explanation.as_dict())
        written += 1
    return written


def _project_and_store(session, *, model, model_version, games, ratings, sched) -> int:
    """
    Steps 2 and 3: project, persist, explain. No odds client is in scope here.

    The prediction is committed before anything fetches a line, which is the
    whole anti-anchoring guarantee — not a convention but the order of
    operations in this function.
    """
    written = 0
    by_source_id = {r["game_id"]: r for _, r in sched.iterrows()}

    for game in games:
        row = by_source_id.get(game.source_game_id)
        if row is None:
            continue
        feats = _features(row, ratings)
        if feats is None:
            continue

        projection = game_model.predict(model, feats)

        prediction = store_prediction(
            session, sport=NFL, game_id=game.id,
            model_version_id=model_version.id,
            target="spread", subject=game.home_team,
            projection=projection.margin,
            win_probability=projection.win_probability,
            feature_snapshot=projection.features,
            attribution=projection.attribution,
            is_shadow=True,          # no edge demonstrated; see model notes
        )

        # Margin is home-positive, so the subject must name the home team or
        # "+10.0 for CIN @ BUF" leaves the reader guessing who is favoured.
        explanation = build_explanation(
            projection.attribution, projection.features,
            subject=f"{game.home_team} (home vs {game.away_team})", units="points",
        )
        attach_explanation(session, prediction.id, explanation.as_dict())
        written += 1

    return written


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--week", type=int, required=True)
    ap.add_argument("--skip-odds", action="store_true",
                    help="project only; do not spend Odds API credits")
    args = ap.parse_args()

    raw = nflverse.load_schedules(force=True)
    sched = pd.DataFrame(raw)
    for col in ("season", "week", "home_score", "away_score"):
        sched[col] = pd.to_numeric(sched[col], errors="coerce")

    with session_scope() as session:
        # ── 1. schedule and ratings from games already played ───────────
        schedule.upsert_games(session, raw, seasons={args.season})

        model = fit_model(sched, args.season)
        model_version = ensure_model_version(session, model.as_params())
        logger.info("model %s: HFA %+.2f, sigma %.2f, trained on %d games",
                    model_version.version, model.intercept, model.sigma,
                    model.n_train)

        current = _season_team_games(args.season)
        played = current[current["week"] < args.week]
        ratings = compute_ratings(played, None)
        logger.info("ratings built from %d team-games before week %d",
                    len(played), args.week)

        games = session.execute(
            select(Game).where(
                Game.sport == NFL, Game.season == args.season, Game.week == args.week,
            )
        ).scalars().all()
        if not games:
            logger.warning("no games found for %s week %s", args.season, args.week)
            return 0

        # ── 2 & 3. project, store, explain — still no odds in scope ─────
        week_rows = sched[(sched["season"] == args.season) & (sched["week"] == args.week)]
        written = _project_and_store(
            session, model=model, model_version=model_version,
            games=games, ratings=ratings, sched=week_rows,
        )
        logger.info("stored %d margin projections with explanations", written)

        # Totals, same pipeline order: projected and written before any line.
        totals_model = fit_totals(sched, args.season)
        totals_version = ensure_totals_version(session, totals_model.as_params())
        pace = _pace(played)
        t_written = _project_totals(
            session, model=totals_model, model_version=totals_version,
            games=games, ratings=ratings, sched=week_rows, pace=pace,
        )
        logger.info("stored %d totals projections", t_written)

        # ── Player props ────────────────────────────────────────────────
        try:
            pbp = nflverse.load_play_by_play(args.season)
            snaps = nflverse.load_snap_counts(args.season)
            profiles = prop_usage.build_profiles(pbp, snaps, through_week=args.week)
            availability = _availability_map(session, args.season, args.week)
            prop_version = ensure_prop_version(session)
            p_written = _project_props(
                session, model_version=prop_version, games=games,
                profiles=profiles, availability=availability,
            )
            logger.info("stored %d prop projections (%d usage profiles, "
                        "%d players with injury status)",
                        p_written, len(profiles), len(availability))
        except Exception as exc:
            # Props failing must not discard the game projections already
            # committed above; they are the more established output.
            logger.error("prop projection failed: %s", exc, exc_info=True)

    if args.skip_odds:
        logger.info("--skip-odds set; market join skipped")
        return 0

    # ── 4 & 5. market join, in a separate transaction after the above ──
    return _join_market(args.season, args.week)


def _match_event_to_game(session, event: dict, season: int, week: int):
    """
    Match an Odds API event to a scheduled game by team.

    The feed gives full display names ("Kansas City Chiefs") while the
    schedule stores nflverse codes ("KC"), so the join needs the name table
    rather than a string comparison.
    """
    from nfl.teams import resolve_by_name

    home = resolve_by_name(event.get("home_team"))
    away = resolve_by_name(event.get("away_team"))
    if not home or not away:
        logger.warning("unresolved odds event teams: %r vs %r",
                       event.get("home_team"), event.get("away_team"))
        return None
    return session.execute(
        select(Game).where(
            Game.sport == NFL, Game.season == season, Game.week == week,
            Game.home_team == home.code, Game.away_team == away.code,
        )
    ).scalar_one_or_none()


def _join_market(season: int, week: int) -> int:
    """
    Fetch the market and snapshot it against already-stored predictions.

    Deliberately a separate function, opened after projections are committed.
    No pick is created: the game model is in shadow mode, so the market is
    captured for CLV and displayed for reference only.
    """
    from core.credits import BudgetExceeded
    from core.odds_client import OddsApiError, OddsClient
    from core.snapshots import PICK, parse_event_payload, record_snapshots

    with session_scope() as session:
        client = OddsClient(session)
        try:
            response = client.get_game_lines(NFL)
        except BudgetExceeded as exc:
            logger.error("%s", exc)
            return 2
        except OddsApiError as exc:
            logger.error("odds fetch failed, projections are already stored: %s", exc)
            return 1

        captured = 0
        matched = 0
        for event in response.data or []:
            game = _match_event_to_game(session, event, season, week)
            if game is not None and not game.odds_event_id:
                # Persist the match so downstream jobs (prop pricing, closing
                # capture) can find the event without re-deriving it. Nothing
                # set this before, so every per-event lookup found no games.
                game.odds_event_id = event.get("id")
                matched += 1
            rows = parse_event_payload(event, book_filter="draftkings")
            if not rows:
                continue
            record_snapshots(
                session, sport=NFL, odds_event_id=event["id"], rows=rows,
                snapshot_type=PICK, game=game, api_call_id=response.call_id,
                captured_at=datetime.now(timezone.utc),
            )
            captured += len(rows)

        session.flush()
        logger.info("captured %d market snapshots for %d credits; "
                    "matched %d games to odds events",
                    captured, response.credits_charged, matched)
    return 0


if __name__ == "__main__":
    sys.exit(main())
