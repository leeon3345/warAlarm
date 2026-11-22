"""Pytest fixtures for isolated PostgreSQL schema and concurrency testing (T01).

Strictly enforces separation between test data and operational/development data:
- Refuses to run against any database whose name does not contain 'test'
- Uses two independent database connections to verify `FOR UPDATE SKIP LOCKED`
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.config import Settings, get_settings
from war_alarm.db.base import Base
from war_alarm.db.session import create_db_engine


def _build_admin_url(test_db_url: str) -> tuple[str, str]:
    parsed = urlsplit(test_db_url)
    db_name = parsed.path.lstrip("/")
    if not db_name or "test" not in db_name.lower():
        raise RuntimeError(
            f"Refusing to run destructive test fixtures against non-test database: {db_name!r}"
        )
    admin_url = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, parsed.fragment))
    return admin_url, db_name


def _ensure_test_database_exists(test_db_url: str) -> None:
    admin_url, db_name = _build_admin_url(test_db_url)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :db_name"),
                {"db_name": db_name},
            ).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def _isolate_pytest_from_local_dotenv() -> Iterator[None]:
    """Prevent local developer `.env` files from leaking into automated test Settings()."""
    original_env_file = Settings.model_config.get("env_file")
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()
    try:
        yield
    finally:
        Settings.model_config["env_file"] = original_env_file
        get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _clear_settings_cache_per_test() -> Iterator[None]:
    """Ensure monkeypatch env changes are never masked by cached get_settings()."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(scope="session")
def test_settings(_isolate_pytest_from_local_dotenv: None) -> Settings:
    """Return Settings forced into `testing` environment."""
    return Settings(environment="testing")


@pytest.fixture(scope="session")
def alembic_config(test_settings: Settings) -> AlembicConfig:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = AlembicConfig(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", test_settings.test_database_url)
    return cfg


@pytest.fixture(scope="session")
def pg_engine(test_settings: Settings, alembic_config: AlembicConfig) -> Iterator[Engine]:
    """Session-scoped PostgreSQL engine connected to the isolated test database."""
    url = test_settings.test_database_url
    is_explicit = bool(os.environ.get("WAR_ALARM_TEST_DATABASE_URL"))
    try:
        _ensure_test_database_exists(url)
        engine = create_db_engine(
            test_settings,
            database_url=url,
        )
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError as exc:
        if is_explicit:
            pytest.fail(
                f"Explicit WAR_ALARM_TEST_DATABASE_URL failed to connect ({exc.__class__.__name__}). Refusing to skip."
            )
        pytest.skip(
            "WAR_ALARM_TEST_DATABASE_URL is not explicitly configured and default connection is unreachable."
        )

    # Clean slate & apply Alembic migration up to head
    Base.metadata.drop_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
    command.upgrade(alembic_config, "head")

    try:
        yield engine
    finally:
        Base.metadata.drop_all(bind=engine)
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        engine.dispose()


@pytest.fixture()
def pg_session_factory(pg_engine: Engine) -> Iterator[sessionmaker[Session]]:
    """Function-scoped sessionmaker that truncates all tables before each test."""
    with pg_engine.begin() as conn:
        table_names = [table.name for table in reversed(Base.metadata.sorted_tables)]
        if table_names:
            joined = ", ".join(f'"{name}"' for name in table_names)
            conn.execute(text(f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE"))

    factory = sessionmaker(
        bind=pg_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    yield factory
