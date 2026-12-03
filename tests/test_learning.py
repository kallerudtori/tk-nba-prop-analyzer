"""
The weekly learning loop: bounded refits, promotion rules, honest reporting.
"""
from __future__ import annotations

import os

import pytest

from core.learning import (
    MAX_WEIGHT_MOVE, PROMOTION_MIN_PICKS, bound_weight_change,
)


class TestBoundedRefit:
    """
    Retraining on one week of NFL results is fitting noise. The bound is what
    separates learning from thrashing.
    """

    def test_a_large_proposed_move_is_clamped(self):
        assert bound_weight_change(1.0, 5.0) == pytest.approx(1.0 + MAX_WEIGHT_MOVE)

    def test_a_sign_flip_cannot_happen_in_one_week(self):
        moved = bound_weight_change(1.0, -3.0)
        assert moved > 0, "a weight must not flip sign on one week of evidence"

    def test_a_small_move_passes_through(self):
        assert bound_weight_change(1.0, 1.1) == pytest.approx(1.1)

    def test_a_zero_weight_gets_a_bounded_absolute_step(self):
        assert bound_weight_change(0.0, 0.9) == pytest.approx(MAX_WEIGHT_MOVE)
        assert bound_weight_change(0.0, -0.9) == pytest.approx(-MAX_WEIGHT_MOVE)

    def test_negative_weights_are_bounded_symmetrically(self):
        assert bound_weight_change(-2.0, -8.0) == pytest.approx(-2.4)


TEST_DB = os.getenv("TEST_DATABASE_URL", "")


@pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")
class TestWeeklyReport:
    @pytest.fixture
    def session(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from core.models import Base

        engine = create_engine(TEST_DB, future=True)
        Base.metadata.create_all(engine)
        s = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
        yield s
        s.rollback()
        s.close()

    def test_report_on_an_empty_database_is_valid_not_an_error(self, session):
        """Zero graded picks is a normal state for a new model."""
        from core.learning import weekly_report

        report = weekly_report(session, sport="nfl")
        assert report.graded >= 0
        assert report.calibration["is_provisional"] is True

    def test_provisional_model_reports_zero_kelly_scale(self, session):
        from core.learning import weekly_report

        report = weekly_report(session, sport="nfl")
        assert report.calibration["calibration_scale"] == 0.0
        assert any("provisional" in n.lower() for n in report.notes)

    def test_promotion_requires_a_minimum_sample(self, session):
        """
        A challenger cannot be promoted on a handful of picks, however good
        they look.
        """
        from datetime import datetime
        from core.learning import evaluate_promotion
        from core.models import ModelVersion

        stamp = datetime.now().timestamp()
        session.add_all([
            ModelVersion(sport="nfl", kind="game", version=f"champ-{stamp}",
                         status="champion"),
            ModelVersion(sport="nfl", kind="game", version=f"chal-{stamp}",
                         status="challenger"),
        ])
        session.flush()
        verdict = evaluate_promotion(session, sport="nfl", kind="game")
        assert verdict is not None
        assert str(PROMOTION_MIN_PICKS) in verdict


@pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")
class TestRoutes:
    """The pages must render and the APIs must answer, including when empty."""

    @pytest.fixture(scope="class")
    def client(self):
        os.environ["DATABASE_URL"] = TEST_DB
        import app as flask_app

        return flask_app.app.test_client()

    @pytest.mark.parametrize("path", ["/", "/lines", "/settle", "/nfl", "/performance"])
    def test_pages_render(self, client, path):
        assert client.get(path).status_code == 200

    @pytest.mark.parametrize("path", ["/api/nfl/games", "/api/nfl/props",
                                      "/api/performance"])
    def test_apis_succeed(self, client, path):
        res = client.get(path)
        assert res.status_code == 200
        assert res.get_json()["success"] is True

    def test_existing_nba_pages_still_work(self, client):
        """NBA must stay functional throughout; it is ported last, by design."""
        for path in ("/", "/lines", "/settle"):
            assert client.get(path).status_code == 200

    def test_nfl_page_states_shadow_mode(self, client):
        """
        The honest status has to be the first thing on the page, not a
        footnote under a list of confident-looking projections.
        """
        body = client.get("/nfl").get_data(as_text=True)
        assert "Shadow mode" in body
        assert "50.3% ATS" in body
