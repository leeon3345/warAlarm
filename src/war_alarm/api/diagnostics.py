"""Operator-only request diagnostics (T27 Step 5).

The public dashboard shows neutral wording only ("일시적으로 불러오지 못했습니다"); the HTTP status, timestamp and
``X-Request-ID`` of a failed map API call are kept here so the admin console (``require_admin``) can show them.
State is per process (each web VM keeps its own short ring buffer), which is enough to answer "did the map API fail
recently on this instance?" without adding a table or a migration.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import re
from threading import Lock
from uuid import uuid4

REQUEST_ID_HEADER = "X-Request-ID"
MAP_INCIDENTS_PATH = "/api/v1/map/incidents"
_MAX_FAILURES = 20
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve_request_id(incoming: str | None) -> str:
    """Reuse a well-formed inbound ``X-Request-ID`` (e.g. from the load balancer); otherwise mint one."""
    candidate = (incoming or "").strip()
    if candidate and _SAFE_REQUEST_ID.match(candidate):
        return candidate
    return uuid4().hex


@dataclass(frozen=True)
class RequestFailure:
    status_code: int
    occurred_at: datetime
    request_id: str


class MapApiFailureLog:
    """Thread-safe ring buffer of the most recent failed ``GET /api/v1/map/incidents`` responses."""

    def __init__(self, max_entries: int = _MAX_FAILURES) -> None:
        self._entries: deque[RequestFailure] = deque(maxlen=max_entries)
        self._lock = Lock()

    def record(self, *, status_code: int, occurred_at: datetime, request_id: str) -> None:
        with self._lock:
            self._entries.append(
                RequestFailure(status_code=status_code, occurred_at=occurred_at, request_id=request_id)
            )

    def recent(self, limit: int = 5) -> list[RequestFailure]:
        """Newest first."""
        with self._lock:
            return list(reversed(self._entries))[:limit]
