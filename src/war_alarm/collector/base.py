"""Common Collector interfaces and data contracts (T02).

Implements the adapter abstraction required by Blueprint Section 3.1:
- Source-agnostic collector contract (`BaseCollector`, `CollectorProtocol`)
- Decoupled HTTP transport contract (`HTTPFetcherProtocol`)
- Explicit target specification (`CollectorTarget`)
- Raw HTTP response envelope (`HTTPResponsePayload`)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.enums import ParserType, SourceType
from war_alarm.domain.models import FetchResult


class CollectorTarget(BaseModel):
    """Specification of a source endpoint to collect from (Blueprint Section 3.1 & 3.3).

    Ensures that source URLs and policies are passed dynamically rather than hardcoded.
    """

    model_config = ConfigDict(frozen=True)

    source_id: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1)
    source_type: SourceType = SourceType.RSS
    parser_type: ParserType = ParserType.RSS_ATOM
    etag: str | None = None
    last_modified: str | None = None
    pagination_cursor: str | None = None
    http_connect_timeout_sec: float | None = Field(default=None, gt=0.0)
    http_read_timeout_sec: float | None = Field(default=None, gt=0.0)
    max_response_bytes: int | None = Field(default=None, ge=1024)
    custom_headers: dict[str, str] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class HTTPResponsePayload(BaseModel):
    """Raw response received by an HTTP fetcher before parsing."""

    model_config = ConfigDict(frozen=True)

    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    content_bytes: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    retry_after_seconds: int | None = None


@runtime_checkable
class HTTPFetcherProtocol(Protocol):
    """Protocol for fetching raw payloads over HTTP with timeouts and size limits."""

    def fetch(self, target: CollectorTarget) -> HTTPResponsePayload:
        """Fetch raw HTTP payload according to target specification."""
        ...


@runtime_checkable
class CollectorProtocol(Protocol):
    """Protocol for source collector adapters."""

    def collect(self, target: CollectorTarget) -> FetchResult:
        """Collect and normalize items from the specified target into a FetchResult."""
        ...


class BaseCollector(ABC):
    """Abstract base class for all source collector adapters (Blueprint Section 3.1)."""

    @abstractmethod
    def collect(self, target: CollectorTarget) -> FetchResult:
        """Collect and normalize items from the specified target into a FetchResult."""
        ...
