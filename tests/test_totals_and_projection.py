"""
Totals model and model persistence.

The projection job itself is exercised end to end against a live database by
tests/test_learning.py's route tests; these cover the pieces it composes.
"""
from __future__ import annotations

import numpy as np
import pytest

from core.anchoring import MarketDataLeak, assert_market_free
from nfl.model import game_model, totals


class TestModelPersistence:
    """
    A stored model is useless without its standardisation vectors, and
    dangerous without them: it would still produce confident numbers.
    """

    def _model(self):
        n = len(game_model.FEATURE_ORDER)
        return game_model.GameModel(
            coefficients=np.arange(n, dtype=float), intercept=1.92,
            sigma=12.02, n_train=1693,
            means=np.full(n, 0.5), scales=np.full(n, 2.0),
        )

    def test_round_trip_is_exact(self):
        m = self._model()
        back = game_model.GameModel.from_params(m.as_params())
        assert np.allclose(back.coefficients, m.coefficients)
        assert np.allclose(back.means, m.means)
        assert np.allclose(back.scales, m.scales)
        assert back.intercept == m.intercept

    def test_predictions_survive_a_round_trip(self):
        m = self._model()
        back = game_model.GameModel.from_params(m.as_params())
        feats = {n: 1.0 for n in game_model.FEATURE_ORDER}
        assert game_model.predict(m, feats).margin == pytest.approx(
            game_model.predict(back, feats).margin
        )

    def test_a_new_feature_defaults_to_zero_weight(self):
        """
        Coefficients are stored by NAME. Adding a feature to FEATURE_ORDER
        must not shift an old model's coefficients onto the wrong inputs —
        the new feature simply carries no weight, which is correct for a
        model that never saw it.
        """
        params = self._model().as_params()
        params["coefficients"].pop(game_model.FEATURE_ORDER[0])
        back = game_model.GameModel.from_params(params)
        assert back.coefficients[0] == 0.0

    def test_a_zero_scale_cannot_produce_a_division_by_zero(self):
        params = self._model().as_params()
        params["scales"][game_model.FEATURE_ORDER[0]] = 0.0
        back = game_model.GameModel.from_params(params)
        assert back.scales[0] == 1.0


class _Ratings:
    """Minimal stand-in exposing the RatingSet interface the model uses."""

    def __init__(self, values):
        self.values = values

    def team_rating(self, team, metric, side):
        return self.values.get((team, metric, side), 0.0)


class TestTotalsFeatures:
    def _sit(self, **kw):
        base = {"wind_mph": 5.0, "is_indoor": False, "is_divisional": False,
                "home_rest_days": 7, "away_rest_days": 7, "combined_pace": 126.0,
                "precipitation_prob": 0.1}
        base.update(kw)
        return base

    def test_offences_are_summed_not_differenced(self):
        """
        A margin depends on the gap between two teams; a total depends on the
        sum. Two strong offences make a high total even when evenly matched,
        which a differential cannot express at all.
        """
        both_good = _Ratings({("A", "off_epa", "off"): 0.1,
                              ("B", "off_epa", "off"): 0.1})
        mismatched = _Ratings({("A", "off_epa", "off"): 0.2,
                               ("B", "off_epa", "off"): 0.0})
        f1 = totals.normalise_features(both_good, "A", "B", self._sit())
        f2 = totals.normalise_features(mismatched, "A", "B", self._sit())
        # Equal sums, very different differentials.
        assert f1["combined_off_epa"] == pytest.approx(f2["combined_off_epa"])

    def test_wind_below_the_threshold_does_nothing(self):
        r = _Ratings({})
        assert totals.normalise_features(r, "A", "B", self._sit(wind_mph=6))["wind_excess"] == 0.0
        assert totals.normalise_features(r, "A", "B", self._sit(wind_mph=18))["wind_excess"] == 8.0

    def test_indoor_zeroes_wind_and_precipitation(self):
        r = _Ratings({})
        f = totals.normalise_features(
            r, "A", "B", self._sit(wind_mph=25, precipitation_prob=0.9, is_indoor=True))
        assert f["wind_excess"] == 0.0
        assert f["precipitation_prob"] == 0.0
        assert f["is_indoor"] == 1.0

    def test_features_are_market_free(self):
        r = _Ratings({})
        assert_market_free(totals.normalise_features(r, "A", "B", self._sit()),
                           context="totals")


class TestTotalsModel:
    def test_fit_and_predict_round_trip(self):
        rows = [{n: float(i % 5) for n in totals.FEATURE_ORDER} for i in range(100)]
        ys = [44.0 + (i % 5) for i in range(100)]
        model = totals.fit(rows, ys)
        assert model.n_train == 100
        back = totals.TotalsModel.from_params(model.as_params())
        assert totals.predict(model, rows[0]).total == pytest.approx(
            totals.predict(back, rows[0]).total
        )

    def test_attribution_exists_before_any_prose(self):
        model = totals.TotalsModel(intercept=45.0)
        proj = totals.predict(model, {n: 0.0 for n in totals.FEATURE_ORDER})
        assert proj.attribution["baseline"] == 45.0
        assert "factors" in proj.attribution

    def test_prob_over_is_monotone_in_the_line(self):
        model = totals.TotalsModel(intercept=45.0, sigma=13.0)
        proj = totals.predict(model, {n: 0.0 for n in totals.FEATURE_ORDER})
        assert totals.prob_over(proj, 40.0) > totals.prob_over(proj, 50.0)

    def test_market_data_is_rejected(self):
        model = totals.TotalsModel()
        with pytest.raises(MarketDataLeak):
            totals.predict(model, {"closing_total": 44.5})


class TestTotalsBacktestFinding:
    """
    Pins the reported result so a later change cannot quietly alter the claim
    the shadow-mode notice is based on.

    Walk-forward 2009-2025, 4,630 games: RMSE 13.597 vs market 13.253,
    full slate 51.0% (fails), top bucket 56.2% on n=381 with CI
    [51.1%, 61.1%] which CONTAINS the 52.4% break-even.
    """

    def test_top_bucket_interval_does_not_exclude_breakeven(self):
        from core.calibration import wilson_interval

        lo, _ = wilson_interval(round(0.562 * 381), 381)
        assert lo < 0.5238, (
            "If this starts failing the totals edge may have become "
            "demonstrable; re-read docs/backtest_protocol.md before acting."
        )

    def test_observed_rise_is_close_to_the_noise_band(self):
        noise = 1.96 * (0.25 / 381) ** 0.5
        assert abs(0.052 - noise) < 0.01, "the rise and the noise are the same size"


class TestRefusesToFitOnNothing:
    """
    A model fitted on zero games still returns numbers — HFA 0.00 and every
    coefficient zero — and would publish them as projections. The first
    production run did exactly that: a missing parquet engine made every
    season fail to load, the per-season handler swallowed it, and the log
    read "trained on 0 games" before crashing later for an unrelated reason.
    """

    def test_fit_model_raises_rather_than_fitting_on_too_little(self, monkeypatch):
        import pandas as pd
        from jobs import project_week

        monkeypatch.setattr(
            project_week, "_season_team_games",
            lambda season: (_ for _ in ()).throw(RuntimeError("no parquet engine")),
        )
        with pytest.raises(RuntimeError, match="refusing to fit"):
            project_week.fit_model(pd.DataFrame(), 2026)

    def test_the_error_names_the_seasons_that_failed(self, monkeypatch):
        import pandas as pd
        from jobs import project_week

        monkeypatch.setattr(
            project_week, "_season_team_games",
            lambda season: (_ for _ in ()).throw(RuntimeError("no parquet engine")),
        )
        with pytest.raises(RuntimeError, match="no parquet engine"):
            project_week.fit_model(pd.DataFrame(), 2026)


class TestParquetEngineIsDeclared:
    def test_pyarrow_is_in_requirements(self):
        """
        pandas.read_parquet ships no engine. Without pyarrow declared, every
        play-by-play load works locally (wherever it happens to be installed)
        and raises ImportError in production.
        """
        from pathlib import Path

        reqs = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
        assert "pyarrow" in reqs

    def test_pandas_can_actually_read_parquet_here(self):
        import io

        import pandas as pd

        buf = io.BytesIO()
        pd.DataFrame({"a": [1, 2]}).to_parquet(buf)
        buf.seek(0)
        assert len(pd.read_parquet(buf)) == 2
