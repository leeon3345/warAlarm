"""Collector adapters and interfaces for OSINT crisis data ingestion (T02)."""

from war_alarm.collector.base import (
    BaseCollector,
    CollectorProtocol,
    CollectorTarget,
    HTTPFetcherProtocol,
    HTTPResponsePayload,
)
from war_alarm.collector.feed_parser import (
    FeedParseError,
    RSSFeedParser,
    clean_html_to_text,
    struct_time_to_utc,
)
from war_alarm.collector.http_client import (
    DEFAULT_USER_AGENT,
    HTTPFetchError,
    SafeHTTPFetcher,
    parse_retry_after,
)
from war_alarm.collector.json_adapter import JSONCollectorAdapter, JSONFeedParser
from war_alarm.collector.retry import (
    RetryDecision,
    calculate_backoff_delay,
    classify_retry_decision,
)
from war_alarm.collector.rss_adapter import RSSCollectorAdapter
from war_alarm.collector.scheduler import CollectionScheduler
from war_alarm.collector.service import (
    CollectionExecutionResult,
    SourceCollectionService,
)

__all__ = [
    "DEFAULT_USER_AGENT",
    "BaseCollector",
    "CollectionExecutionResult",
    "CollectionScheduler",
    "CollectorProtocol",
    "CollectorTarget",
    "FeedParseError",
    "HTTPFetchError",
    "HTTPFetcherProtocol",
    "HTTPResponsePayload",
    "JSONCollectorAdapter",
    "JSONFeedParser",
    "RSSCollectorAdapter",
    "RSSFeedParser",
    "RetryDecision",
    "SafeHTTPFetcher",
    "SourceCollectionService",
    "calculate_backoff_delay",
    "classify_retry_decision",
    "clean_html_to_text",
    "parse_retry_after",
    "struct_time_to_utc",
]
