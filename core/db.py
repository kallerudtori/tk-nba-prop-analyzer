"""
Database engine and session handling.

Postgres only. SQLite is deliberately not supported: the learning loop depends
on durable storage, and Railway's container filesystem is ephemeral, so a
SQLite file silently loses every graded prediction on redeploy.
"""
from __future__ import annotations

import contextlib
import os
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from core.config import settings

_engine: Engine | None = None
_Session: sessionmaker | None = None


class DatabaseNotConfigured(RuntimeError):
    pass


def _database_url() -> str:
    """
    Resolve DATABASE_URL at call time, not import time.

    `core.config.settings` is a module-level singleton built when the module
    is first imported. Anything that imports it before the environment is
    populated freezes an empty URL, and the failure is order-dependent and
    confusing — it showed up as route tests passing alone and failing in the
    full suite. Re-reading here means the engine is built from the
    environment as it actually is when a connection is first needed.
    """
    from core.config import _normalise_db_url

    return _normalise_db_url(os.getenv("DATABASE_URL", "")) or settings.database_url


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        url = _database_url()
        if not url:
            raise DatabaseNotConfigured(
                "DATABASE_URL is not set. On Railway, add a PostgreSQL service "
                "and reference it from the web service as "
                "DATABASE_URL=${{Postgres.DATABASE_URL}}."
            )
        _engine = create_engine(
            url,
            pool_pre_ping=True,   # Railway recycles connections aggressively
            pool_size=5,
            max_overflow=5,
            future=True,
        )
    return _engine


def get_sessionmaker() -> sessionmaker:
    global _Session
    if _Session is None:
        _Session = sessionmaker(bind=get_engine(), expire_on_commit=False, future=True)
    return _Session


@contextlib.contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope. Commits on clean exit, rolls back on exception."""
    session = get_sessionmaker()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine() -> None:
    """Drop cached engine/sessionmaker — used by tests that swap DATABASE_URL."""
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _Session = None
