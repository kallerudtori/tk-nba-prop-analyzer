"""
NBA persistence — Postgres, with a SQLite fallback for local development.

This used to be SQLite only, with the database file committed to the repo.
On Railway that file lives on the container filesystem, which is replaced on
every deploy, so every settled bet, injury override and Finals row was
destroyed each time the app shipped. The learning loop the rest of this
project depends on could not have worked.

The module keeps its original `get_conn()` / cursor interface so the NBA
routes in app.py are unchanged. Only the connection underneath moved. Porting
those routes onto the shared SQLAlchemy core is the remainder of Phase 9 and
is deliberately separate: this change is small, contained, and fixes the data
loss on its own.

Placeholders differ between drivers (`?` for SQLite, `%s` for psycopg2), so
`get_conn()` returns a thin wrapper that rewrites them. Without it the same
SQL cannot serve both backends and every call site would need touching.
"""
from __future__ import annotations

import logging
import os
import sqlite3

logger = logging.getLogger(__name__)

SQLITE_PATH = os.path.join(os.path.dirname(__file__), "bets.db")


def _postgres_url() -> str:
    from core.config import _normalise_db_url

    raw = _normalise_db_url(os.getenv("DATABASE_URL", ""))
    # psycopg2 wants a plain libpq URL, not SQLAlchemy's driver-qualified form.
    return raw.replace("postgresql+psycopg2://", "postgresql://") if raw else ""


def using_postgres() -> bool:
    return bool(_postgres_url())


class _PgConnection:
    """
    psycopg2 connection with a SQLite-compatible surface.

    Rewrites `?` placeholders to `%s` and exposes `.execute()` on the
    connection itself, both of which the existing NBA routes rely on.
    """

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql: str, params=()):
        cur = self._conn.cursor()
        cur.execute(sql.replace("?", "%s"), params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def cursor(self):
        return self._conn.cursor()


def get_conn():
    """A connection whose rows behave like mappings, on either backend."""
    url = _postgres_url()
    if url:
        import psycopg2
        from psycopg2.extras import RealDictCursor

        return _PgConnection(psycopg2.connect(url, cursor_factory=RealDictCursor))

    conn = sqlite3.connect(SQLITE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# Column types that differ between the two backends.
_PG = {"pk": "BIGSERIAL PRIMARY KEY", "ts": "TIMESTAMPTZ DEFAULT NOW()"}
_LITE = {"pk": "INTEGER PRIMARY KEY AUTOINCREMENT", "ts": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bets (
    id               {pk},
    created_at       {ts},
    bet_type         TEXT NOT NULL DEFAULT 'prop',
    player_name      TEXT,
    prop_type        TEXT,
    line             REAL,
    over_under       TEXT,
    odds             INTEGER,
    model_projection REAL,
    model_edge       REAL,
    model_confidence TEXT,
    model_prob_over  REAL,
    game_label       TEXT,
    game_date        TEXT,
    pick_label       TEXT,
    placed           INTEGER DEFAULT 1,
    status           TEXT NOT NULL DEFAULT 'pending',
    actual_value     REAL,
    settled_at       TIMESTAMP
);

CREATE TABLE IF NOT EXISTS injury_overrides (
    id          {pk},
    player_id   INTEGER,
    player_name TEXT,
    team_id     INTEGER,
    status      TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'manual',
    notes       TEXT,
    game_date   TEXT,
    created_at  {ts}
);
CREATE INDEX IF NOT EXISTS idx_injury_date ON injury_overrides(game_date);

CREATE TABLE IF NOT EXISTS finals_series (
    id          {pk},
    year        INTEGER NOT NULL,
    game_number INTEGER NOT NULL,
    game_date   TEXT,
    away_team   TEXT,
    home_team   TEXT,
    away_score  INTEGER,
    home_score  INTEGER,
    created_at  {ts},
    UNIQUE(year, game_number)
);

CREATE TABLE IF NOT EXISTS finals_player_stats (
    id          {pk},
    year        INTEGER NOT NULL,
    game_number INTEGER NOT NULL,
    player_id   INTEGER,
    player_name TEXT,
    team        TEXT,
    pts REAL, reb REAL, ast REAL, min REAL, fg3m REAL, usg REAL,
    created_at  {ts},
    UNIQUE(year, game_number, player_id)
);
"""


def init_db() -> None:
    """Create the NBA tables on whichever backend is configured."""
    types = _PG if using_postgres() else _LITE
    conn = get_conn()
    try:
        for statement in _SCHEMA.format(**types).split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.commit()
        logger.info("NBA tables ready on %s",
                    "postgres" if using_postgres() else "sqlite")
    finally:
        conn.close()
