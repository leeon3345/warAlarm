"""Source collection execution service coordinating adapter and database (T03).

Implements Blueprint Section 3.1, 3.3, 4.1, 4.2, and 5.1:
- Bridges `RSSCollectorAdapter` with `Source` and `SourceState` DB entities
- Enforces atomic persistence of records, checkpoints, and HTTP conditional headers
- Records audit telemetry in `collection_runs`
- Applies exponential backoff with Full Jitter on failures
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import time
import logging
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from war_alarm.collector.base import BaseCollector, CollectorTarget
from war_alarm.collector.json_adapter import JSONCollectorAdapter
from war_alarm.collector.retry import classify_retry_decision
from war_alarm.collector.rss_adapter import RSSCollectorAdapter
from war_alarm.config import Settings, get_settings
from war_alarm.db.models import CollectionRun, Source, SourceState
from war_alarm.db.repositories import (
    ensure_source_state,
    persist_records_and_advance_checkpoint,
    record_collection_failure,
)
from war_alarm.domain.enums import (
    CollectionFailureType,
    ParserType,
    SourceHealthStatus,
    SourceType,
)
from war_alarm.domain.keys import ensure_utc, utc_now

# 출처별 본문 상한 오버라이드의 절대 천장 (설정 실수로 무제한 다운로드가 되지 않도록).
_MAX_RESPONSE_BYTES_CEILING = 16 * 1024 * 1024


def _resolve_max_response_bytes(config_json: dict[str, Any] | None, default: int) -> int:
    """Per-source `config_json.max_response_bytes` override, clamped to [1 KiB, 16 MiB].

    Some official feeds (e.g. MOIS) embed full press-release HTML in every <item>, so a 27-item
    feed is ~3 MB and trips the global 2 MiB guard. Raising the global limit would weaken the
    memory guard for every feed; a per-source override keeps the default tight.
    """
    raw = (config_json or {}).get("max_response_bytes")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return max(1024, min(raw, _MAX_RESPONSE_BYTES_CEILING))


logger = logging.getLogger(__name__)

class CollectionExecutionResult(BaseModel):
    """Result of an individual source collection execution."""

    model_config = ConfigDict(frozen=True)

    source_id: str
    ok: bool
    fetched_count: int = 0
    new_records_count: int = 0
    failure_type: CollectionFailureType = CollectionFailureType.NONE
    duration_ms: int = 0
    next_poll_at: datetime | None = None
    health_status: SourceHealthStatus = SourceHealthStatus.HEALTHY
    error_message: str | None = None


class SourceCollectionService:
    """Coordinates adapter fetching with transactional persistence and retry tracking."""

    def __init__(
        self,
        adapter: BaseCollector | None = None,
        settings: Settings | None = None,
        ops_client: Any | None = None,
    ) -> None:
        self._ops_client = ops_client  # injectable Redis client (tests); default resolves from settings
        self._custom_adapter = adapter
        self._adapter = adapter or RSSCollectorAdapter()
        self._json_adapter = JSONCollectorAdapter()
        self._settings = settings or get_settings()

    def _resolve_adapter(self, target: CollectorTarget) -> BaseCollector:
        if self._custom_adapter is not None:
            return self._custom_adapter
        if target.parser_type == ParserType.JSON or target.source_type == SourceType.JSON_API:
            return self._json_adapter
        return self._adapter

    def _log_ingest_failure(
        self, source: Source, failure_type: Any, message: str | None, at: datetime
    ) -> None:
        """T28B Step 6: operator-only failure log (Redis, fail-open). Must never affect collection."""
        try:
            from war_alarm.monitoring.ops_log import IngestFailureLog, resolve_ops_redis_client

            IngestFailureLog(resolve_ops_redis_client(self._settings, self._ops_client)).record(
                source_id=source.id,
                source_name=source.name,
                failure_type=failure_type,
                message=message,
                at=at,
            )
        except Exception as exc:
            logger.debug("ingest failure log skipped: %s", exc)

    def execute_collection(
        self,
        session: Session,
        source_id: str,
        *,
        now: datetime | None = None,
        rng: Callable[[float, float], float] | None = None,
    ) -> CollectionExecutionResult:
        """Collect from a single source, commit records + checkpoints or record failure."""
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None

        source = session.get(Source, source_id)
        if source is None:
            raise ValueError(f"Source {source_id!r} not found in database")

        state = ensure_source_state(session, source_id)

        if not source.is_enabled:
            return CollectionExecutionResult(
                source_id=source_id,
                ok=False,
                failure_type=CollectionFailureType.NONE,
                error_message="Source is disabled",
                health_status=SourceHealthStatus.DISABLED,
            )

        target = CollectorTarget(
            source_id=source.id,
            url=source.url,
            source_type=source.source_type,
            parser_type=source.parser_type,
            etag=state.etag,
            last_modified=state.last_modified,
            pagination_cursor=state.pagination_cursor,
            http_connect_timeout_sec=self._settings.http_connect_timeout_sec,
            http_read_timeout_sec=self._settings.http_read_timeout_sec,
            max_response_bytes=_resolve_max_response_bytes(
                source.config_json, self._settings.max_response_bytes
            ),
            config=source.config_json or {},
        )

        t_start = time.perf_counter()
        adapter = self._resolve_adapter(target)
        fetch_res = adapter.collect(target)
        duration_ms = max(0, int((time.perf_counter() - t_start) * 1000))

        if fetch_res.ok:
            # Atomic persistence: records + state + checkpoint in same transaction
            new_records_count = persist_records_and_advance_checkpoint(
                session,
                source_id=source_id,
                records=fetch_res.records,
                next_checkpoint=fetch_res.next_checkpoint or state.checkpoint,
                pagination_cursor=fetch_res.pagination_cursor,
                has_more=fetch_res.has_more,
                etag=fetch_res.etag,
                last_modified=fetch_res.last_modified,
                attempted_at=current_time,
            )

            # If more pages remain, schedule next page collection immediately; otherwise standard interval
            if fetch_res.has_more:
                next_poll = current_time
            else:
                next_poll = current_time + timedelta(seconds=source.poll_interval_seconds)

            state.next_poll_at = next_poll
            state.locked_until = None

            run_record = CollectionRun(
                source_id=source.id,
                started_at=current_time,
                finished_at=current_time + timedelta(milliseconds=duration_ms),
                fetched_count=len(fetch_res.records),
                new_records_count=new_records_count,
                failure_type=CollectionFailureType.NONE,
                error_detail=None,
                duration_ms=duration_ms,
            )
            session.add(run_record)
            session.flush()

            return CollectionExecutionResult(
                source_id=source_id,
                ok=True,
                fetched_count=len(fetch_res.records),
                new_records_count=new_records_count,
                failure_type=CollectionFailureType.NONE,
                duration_ms=duration_ms,
                next_poll_at=next_poll,
                health_status=state.health_status,
            )
        else:
            # Failure path: calculate backoff with Full Jitter, preserve checkpoint
            decision = classify_retry_decision(
                fetch_res.failure_type,
                consecutive_failures=state.consecutive_failures,
                retry_after_seconds=fetch_res.retry_after_seconds,
                base_delay=self._settings.backoff_base_delay_sec,
                max_delay=self._settings.backoff_max_delay_sec,
                now=current_time,
                rng=rng,
            )

            record_collection_failure(
                session,
                source_id=source_id,
                error_message=fetch_res.error_message or "Collection failed",
                next_retry_at=decision.next_retry_at,
                health_status=decision.health_status,
                attempted_at=current_time,
            )
            state.locked_until = None

            self._log_ingest_failure(source, fetch_res.failure_type, fetch_res.error_message, current_time)

            run_record = CollectionRun(
                source_id=source.id,
                started_at=current_time,
                finished_at=current_time + timedelta(milliseconds=duration_ms),
                fetched_count=0,
                new_records_count=0,
                failure_type=fetch_res.failure_type,
                error_detail=fetch_res.error_message,
                duration_ms=duration_ms,
            )
            session.add(run_record)
            session.flush()

            return CollectionExecutionResult(
                source_id=source_id,
                ok=False,
                fetched_count=0,
                new_records_count=0,
                failure_type=fetch_res.failure_type,
                duration_ms=duration_ms,
                next_poll_at=decision.next_retry_at,
                health_status=decision.health_status,
                error_message=fetch_res.error_message,
            )
