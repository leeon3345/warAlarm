"""Database engine and transactional session management (T01)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.config import Settings, get_settings


def create_db_engine(
    settings: Settings | None = None,
    *,
    database_url: str | None = None,
) -> Engine:
    """Create a SQLAlchemy 2.0 Engine configured with connection pooling and UTC timezone."""
    cfg = settings or get_settings()
    url = database_url or cfg.active_database_url

    connect_args: dict[str, object] = {}
    if url.startswith("postgresql"):
        timeout_ms = int(cfg.db_statement_timeout_sec * 1000)
        connect_args["options"] = f"-c timezone=utc -c statement_timeout={timeout_ms}"
        connect_args["connect_timeout"] = max(1, int(cfg.db_connect_timeout_sec))

    return create_engine(
        url,
        pool_size=cfg.db_pool_size,
        max_overflow=cfg.db_max_overflow,
        pool_timeout=cfg.db_pool_timeout,
        pool_pre_ping=True,
        echo=cfg.db_echo,
        connect_args=connect_args,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured SQLAlchemy sessionmaker (`expire_on_commit=False`)."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional scope around a series of database operations.

    Commits on clean exit, rolls back immediately on any exception, and always
    closes the session so DB connections are never leaked during long-running
    external HTTP calls.
    """
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
