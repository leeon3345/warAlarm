"""FastAPI dependency providers for read-only database sessions and settings (T07)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import inspect
import logging
import re

from fastapi import Request
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from war_alarm.config import Settings, get_settings

logger = logging.getLogger(__name__)

_SQL_COMMENT_BLOCK_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_COMMENT_LINE_RE = re.compile(r"--[^\n]*")
_SQL_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")
_SQL_DML_PATTERN = re.compile(
    r"(?i)\b(INSERT\s+INTO|UPDATE\s+[a-zA-Z0-9_\"'`]+|DELETE\s+FROM|DROP\s+|ALTER\s+|CREATE\s+|REPLACE\s+INTO|TRUNCATE\s+)\b"
)


def _prevent_flush_in_readonly(session: Session, flush_context: object, instances: object) -> None:
    """SQLAlchemy before_flush listener strictly barring write operations in read-only sessions."""
    raise RuntimeError("Write operations (INSERT/UPDATE/DELETE) are strictly prohibited in read-only sessions.")


def _prevent_write_execution_in_readonly(orm_execute_state: object) -> None:
    """SQLAlchemy do_orm_execute listener strictly barring Core DML and raw write statements.

    NOTE ON DEFENSE MODEL & LIMITATIONS:
    - On PostgreSQL: Authoritative write protection is enforced at the database transaction
      level via `SET TRANSACTION READ ONLY`.
    - On SQLite / In-Memory: This listener acts as a supplementary, cooperative application-level
      guard (defense-in-depth) primarily to catch unintentional writes during unit/ASGI testing.
      It parses Core DML and analyzes raw SQL text by stripping comments and string literals
      to detect direct DML (INSERT/UPDATE/DELETE/DDL) and CTE-prefixed DML (WITH ... INSERT/UPDATE/DELETE).
    """
    is_dml = getattr(orm_execute_state, "is_dml", False)
    is_insert = getattr(orm_execute_state, "is_insert", False)
    is_update = getattr(orm_execute_state, "is_update", False)
    is_delete = getattr(orm_execute_state, "is_delete", False)

    if is_dml or is_insert or is_update or is_delete:
        raise RuntimeError("Core DML write operations (INSERT/UPDATE/DELETE) are strictly prohibited in read-only sessions.")

    statement = getattr(orm_execute_state, "statement", None)
    if statement is not None and hasattr(statement, "text"):
        raw_sql = statement.text
        # Strip block and line comments, and string literals to prevent both evasions and false positives
        clean = _SQL_COMMENT_BLOCK_RE.sub(" ", raw_sql)
        clean = _SQL_COMMENT_LINE_RE.sub(" ", clean)
        clean = _SQL_STRING_LITERAL_RE.sub(" ", clean).strip()
        clean_upper = clean.upper()

        if clean_upper.startswith(("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "REPLACE", "TRUNCATE")):
            verb = clean_upper.split()[0] if clean_upper.split() else "DML"
            raise RuntimeError(f"Raw write SQL statements are strictly prohibited in read-only sessions: {verb}")

        if clean_upper.startswith("WITH") and _SQL_DML_PATTERN.search(clean):
            raise RuntimeError("CTE write SQL statements (WITH ... INSERT/UPDATE/DELETE) are strictly prohibited in read-only sessions.")


def get_readonly_db_session(request: Request) -> Iterator[Session]:
    """Provide a strictly read-only database session for querying (T07 Section 2.3).

    Defense Architecture:
    1. Primary (PostgreSQL): Executes `SET TRANSACTION READ ONLY` on session checkout.
       PostgreSQL transaction engine authoritatively rejects any DML/DDL write operations.
    2. Supplementary (In-Memory / SQLite): Attaches `before_flush` and `do_orm_execute`
       listeners to catch ORM flushes, Core DML, comment-prefixed DML, and CTE write statements
       in application memory (cooperative defense-in-depth).
    3. Guarantees: Always executes `rollback()` on exit to release connection state and prevent
       unintended transaction commits.
    """
    session_factory = request.app.state.session_factory
    session: Session = session_factory()

    # In-memory safety guards: abort ORM flush and Core DML/raw SQL on all SQL dialects
    event.listen(session, "before_flush", _prevent_flush_in_readonly)
    event.listen(session, "do_orm_execute", _prevent_write_execution_in_readonly)

    try:
        # Enforce database engine-level read-only transaction on PostgreSQL
        bind_engine = session.get_bind()
        if bind_engine.dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        yield session
    finally:
        # Cleanup listeners and always roll back
        try:
            event.remove(session, "before_flush", _prevent_flush_in_readonly)
            event.remove(session, "do_orm_execute", _prevent_write_execution_in_readonly)
        except Exception:
            pass
        session.rollback()
        session.close()


@contextmanager
def readonly_session_context(request: Request) -> Iterator[Session]:
    """Acquire a read-only session lazily (respecting test dependency_overrides)."""
    overrides = getattr(request.app, "dependency_overrides", {}) or {}
    override = overrides.get(get_readonly_db_session)
    if override is not None:
        sig = inspect.signature(override)
        result = override(request) if sig.parameters else override()
        if inspect.isgenerator(result):
            try:
                yield next(result)
            finally:
                result.close()
            return
        yield result
        return

    gen = get_readonly_db_session(request)
    try:
        yield next(gen)
    finally:
        gen.close()


def get_writable_db_session(request: Request) -> Iterator[Session]:
    """Provide a transactional writable DB session exclusively for operator preference mutations."""
    from war_alarm.db.session import session_scope

    session_factory = request.app.state.session_factory
    with session_scope(session_factory) as session:
        yield session


def get_app_settings() -> Settings:
    """Provide application configuration settings instance."""
    return get_settings()
