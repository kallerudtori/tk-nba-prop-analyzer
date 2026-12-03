"""
NBA persistence after the Postgres port.

The bug being fixed: the NBA tables lived in a SQLite file on Railway's
container filesystem, which is replaced on every deploy. Every settled bet,
injury override and Finals row was destroyed each time the app shipped, so
the accuracy tracking the app displays was silently reset on each release.
"""
from __future__ import annotations

import os

import pytest

from database import db

TEST_DB = os.getenv("TEST_DATABASE_URL", "")


class TestBackendSelection:
    def test_sqlite_is_used_when_no_database_url(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        assert db.using_postgres() is False

    def test_postgres_is_used_when_database_url_is_set(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/x")
        assert db.using_postgres() is True

    def test_sqlalchemy_driver_prefix_is_stripped_for_psycopg2(self, monkeypatch):
        """
        core.config normalises URLs to SQLAlchemy's driver-qualified form.
        psycopg2 wants a plain libpq URL and rejects the other, so the two
        consumers of DATABASE_URL must not disagree about its shape.
        """
        monkeypatch.setenv("DATABASE_URL",
                           "postgresql+psycopg2://u:p@localhost:5432/x")
        assert "+psycopg2" not in db._postgres_url()
        assert db._postgres_url().startswith("postgresql://")

    def test_railway_postgres_scheme_is_accepted(self, monkeypatch):
        """Railway hands out `postgres://`, which psycopg2 and SQLAlchemy differ on."""
        monkeypatch.setenv("DATABASE_URL", "postgres://u:p@localhost:5432/x")
        assert db.using_postgres() is True


@pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")
class TestPostgresRoundTrip:
    @pytest.fixture(autouse=True)
    def _pg(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", TEST_DB)
        db.init_db()

    def test_placeholders_are_rewritten_for_psycopg2(self):
        """
        The NBA routes are written with SQLite `?` placeholders. They are
        unchanged by this port, so the connection wrapper has to translate.
        """
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT INTO bets (bet_type, pick_label, game_date, line, over_under) "
                "VALUES (?,?,?,?,?)",
                ("prop", "pytest-roundtrip", "2026-12-03", 4.5, "over"),
            )
            conn.commit()
            rows = conn.execute(
                "SELECT pick_label, line FROM bets WHERE pick_label = ?",
                ("pytest-roundtrip",),
            ).fetchall()
            assert len(rows) == 1
            assert dict(rows[0])["line"] == 4.5
        finally:
            conn.execute("DELETE FROM bets WHERE pick_label = ?", ("pytest-roundtrip",))
            conn.commit()
            conn.close()

    def test_rows_behave_like_mappings(self):
        """app.py does dict(row) on results; both backends must support it."""
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT 1 AS one").fetchone()
            assert dict(row)["one"] == 1
        finally:
            conn.close()

    def test_init_db_is_idempotent(self):
        db.init_db()
        db.init_db()
