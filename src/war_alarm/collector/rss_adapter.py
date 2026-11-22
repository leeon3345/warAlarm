"""RSS and Atom collector adapter assembling HTTP fetcher and feed parser (T02).

Implements Blueprint Section 3.1:
- Orchestrates HTTP fetching and feed parsing
- Transforms HTTP errors, timeouts, and parse failures into structured `FetchResult`
- Handles 304 Not Modified without raising errors
- Computes suggested next_checkpoint from the latest published timestamp in batch
"""

from __future__ import annotations

from war_alarm.collector.base import (
    BaseCollector,
    CollectorTarget,
    HTTPFetcherProtocol,
)
from war_alarm.collector.feed_parser import FeedParseError, RSSFeedParser
from war_alarm.collector.http_client import HTTPFetchError, SafeHTTPFetcher
from war_alarm.domain.enums import CollectionFailureType
from war_alarm.domain.keys import utc_now
from war_alarm.domain.models import FetchResult, RawRecordCandidate


class RSSCollectorAdapter(BaseCollector):
    """Collector adapter for RSS 0.9x, RSS 2.0, and Atom 1.0 feeds."""

    def __init__(
        self,
        *,
        http_fetcher: HTTPFetcherProtocol | None = None,
        feed_parser: RSSFeedParser | None = None,
    ) -> None:
        self._fetcher = http_fetcher or SafeHTTPFetcher()
        self._parser = feed_parser or RSSFeedParser()

    def collect(self, target: CollectorTarget) -> FetchResult:
        """Fetch and parse feed items from the specified target into a unified FetchResult."""
        now = utc_now()

        # Step 1: HTTP Fetch
        try:
            http_res = self._fetcher.fetch(target)
        except HTTPFetchError as exc:
            return FetchResult(
                ok=False,
                failure_type=exc.failure_type,
                records=[],
                error_message=exc.message,
                retry_after_seconds=exc.retry_after_seconds,
                raw_sample=exc.raw_sample,
                fetched_at=now,
            )
        except Exception as exc:
            return FetchResult(
                ok=False,
                failure_type=CollectionFailureType.UNKNOWN,
                records=[],
                error_message=f"Unhandled transport error: {exc}",
                fetched_at=now,
            )

        # Step 2: Handle HTTP 304 Not Modified
        if http_res.status_code == 304:
            return FetchResult(
                ok=True,
                failure_type=CollectionFailureType.NONE,
                records=[],
                etag=http_res.etag,
                last_modified=http_res.last_modified,
                fetched_at=now,
            )

        # Step 3: Parse Feed Content
        try:
            cfg = target.config or {}
            raw_allowed = cfg.get("allowed_article_hosts") or cfg.get("allowed_article_domains")
            parse_kwargs: dict[str, object] = {}
            if isinstance(self._parser, RSSFeedParser):
                parse_kwargs["pin_to_base_domain"] = bool(cfg.get("pin_article_domain", True))
                if isinstance(raw_allowed, (list, tuple)):
                    parse_kwargs["allowed_domains"] = [str(x) for x in raw_allowed if str(x).strip()]
            raw_candidates = self._parser.parse(
                http_res.content_bytes,
                source_id=target.source_id,
                base_url=target.url,
                **parse_kwargs,
            )
        except FeedParseError as exc:
            return FetchResult(
                ok=False,
                failure_type=exc.failure_type,
                records=[],
                error_message=exc.message,
                raw_sample=exc.raw_sample,
                etag=http_res.etag,
                last_modified=http_res.last_modified,
                fetched_at=now,
            )
        except Exception as exc:
            return FetchResult(
                ok=False,
                failure_type=CollectionFailureType.PARSE_ERROR,
                records=[],
                error_message=f"Unexpected parsing error: {exc}",
                etag=http_res.etag,
                last_modified=http_res.last_modified,
                fetched_at=now,
            )

        # Step 4: In-batch deduplication (suppress duplicate entries in the same feed document)
        seen_keys: set[str] = set()
        deduped: list[RawRecordCandidate] = []
        latest_published = None

        for candidate in raw_candidates:
            key = candidate.resolved_dedupe_key()
            if key in seen_keys:
                continue
            seen_keys.add(key)
            deduped.append(candidate)

            if candidate.published_at is not None:
                if latest_published is None or candidate.published_at > latest_published:
                    latest_published = candidate.published_at

        next_checkpoint = latest_published.isoformat() if latest_published else None

        return FetchResult(
            ok=True,
            failure_type=CollectionFailureType.NONE,
            records=deduped,
            next_checkpoint=next_checkpoint,
            etag=http_res.etag,
            last_modified=http_res.last_modified,
            fetched_at=now,
        )
