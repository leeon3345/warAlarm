"""JSON Feed and structured JSON API collector adapter and parser (Task S-06).

Implements Blueprint Section 3.1 collector abstraction for `ParserType.JSON` / `SourceType.JSON_API`:
- Supports top-level JSON arrays and structured JSON Feed 1.1 / API objects (`items`, `data`, `results`, etc.)
- Configurable field mapping via `CollectorTarget.config` (`items_key`, `id_field`, `title_field`, `url_field`, `summary_field`, `published_field`, `next_cursor_field`)
- Transforms HTTP transport errors, 304 Not Modified, and parse errors into structured `FetchResult`
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

from war_alarm.collector.base import (
    BaseCollector,
    CollectorTarget,
    HTTPFetcherProtocol,
)
from war_alarm.collector.feed_parser import (
    FeedParseError,
    clean_html_to_text,
    parse_date_string_to_utc,
)
from war_alarm.collector.http_client import HTTPFetchError, SafeHTTPFetcher
from war_alarm.domain.enums import CollectionFailureType
from war_alarm.domain.keys import compute_dedupe_key, utc_now
from war_alarm.domain.models import FetchResult, RawRecordCandidate

_DEFAULT_ITEMS_KEYS = ("items", "data", "results", "entries", "articles")
_DEFAULT_ID_KEYS = ("id", "guid", "external_id", "article_id")
_DEFAULT_TITLE_KEYS = ("title", "headline", "subject")
_DEFAULT_URL_KEYS = ("url", "link", "external_url", "html_url")
_DEFAULT_SUMMARY_KEYS = ("summary", "content_text", "content_html", "description", "body")
_DEFAULT_PUBLISHED_KEYS = (
    "date_published",
    "published_at",
    "pubDate",
    "published",
    "created_at",
    "updated_at",
)
_DEFAULT_CURSOR_KEYS = ("next_cursor", "next_page_token")


def _extract_first_value(
    mapping: dict[str, Any],
    *,
    configured_key: Any,
    fallback_keys: tuple[str, ...],
) -> Any:
    """Return the first present, non-empty value using configured override first."""
    if isinstance(configured_key, str) and configured_key.strip():
        val = mapping.get(configured_key.strip())
        if val is not None and (not isinstance(val, str) or val.strip()):
            return val
    for key in fallback_keys:
        val = mapping.get(key)
        if val is not None and (not isinstance(val, str) or val.strip()):
            return val
    return None


def _coerce_optional_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _apply_pagination_cursor(target: CollectorTarget) -> CollectorTarget:
    """Attach `target.pagination_cursor` via configured header or query param."""
    if not target.pagination_cursor or not target.pagination_cursor.strip():
        return target

    cursor = target.pagination_cursor.strip()
    cfg = target.config or {}
    header_key = cfg.get("pagination_header") or cfg.get("cursor_header")
    param_key = cfg.get("pagination_param") or cfg.get("cursor_param")

    updates: dict[str, Any] = {
        "etag": None,
        "last_modified": None,
    }

    has_header = isinstance(header_key, str) and bool(header_key.strip())
    has_param = isinstance(param_key, str) and bool(param_key.strip())

    if has_header:
        updates["custom_headers"] = {
            **target.custom_headers,
            header_key.strip(): cursor,
        }

    if not has_header or has_param:
        query_param = param_key.strip() if has_param else "cursor"
        parsed = urlsplit(target.url)
        kept_params = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k != query_param
        ]
        kept_params.append((query_param, cursor))
        new_query = urlencode(kept_params, doseq=True)
        updates["url"] = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment)
        )

    return target.model_copy(update=updates)


class JSONFeedParser:
    """Stateless parser transforming raw JSON bytes into normalized `RawRecordCandidate` objects."""

    def parse(
        self,
        content_bytes: bytes,
        *,
        source_id: str,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        current_cursor: str | None = None,
    ) -> tuple[list[RawRecordCandidate], str | None, bool]:
        """Parse raw JSON feed/API bytes into `(candidates, next_cursor, has_more)`."""
        if not content_bytes or not content_bytes.strip():
            return [], None, False

        cfg = config or {}
        try:
            text = content_bytes.decode("utf-8", errors="strict")
            data = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            sample = content_bytes[:512].decode("utf-8", errors="replace")
            raise FeedParseError(
                message=f"Malformed JSON payload from source {source_id!r}: {exc}",
                failure_type=CollectionFailureType.PARSE_ERROR,
                raw_sample=sample,
            ) from exc

        root_dict: dict[str, Any] | None = None
        raw_items: Any = None

        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            root_dict = data
            items_key = cfg.get("items_key")
            if isinstance(items_key, str) and items_key.strip():
                key = items_key.strip()
                if key not in data:
                    sample = text[:512]
                    raise FeedParseError(
                        message=f"JSON payload from source {source_id!r} missing configured items_key {key!r}",
                        failure_type=CollectionFailureType.PARSE_ERROR,
                        raw_sample=sample,
                    )
                raw_items = data[key]
            else:
                for key in _DEFAULT_ITEMS_KEYS:
                    if key in data:
                        raw_items = data[key]
                        break
        else:
            sample = text[:512]
            raise FeedParseError(
                message=f"Unsupported JSON root type ({type(data).__name__}) from source {source_id!r}",
                failure_type=CollectionFailureType.PARSE_ERROR,
                raw_sample=sample,
            )

        if not isinstance(raw_items, list):
            sample = text[:512]
            raise FeedParseError(
                message=f"JSON payload from source {source_id!r} does not contain an items array",
                failure_type=CollectionFailureType.PARSE_ERROR,
                raw_sample=sample,
            )

        next_cursor: str | None = None
        has_more = False
        if root_dict is not None:
            raw_cursor = _extract_first_value(
                root_dict,
                configured_key=cfg.get("next_cursor_field"),
                fallback_keys=_DEFAULT_CURSOR_KEYS,
            )
            next_cursor = _coerce_optional_str(raw_cursor)
            raw_has_more = root_dict.get("has_more")
            if raw_has_more is False:
                next_cursor = None
                has_more = False
            elif next_cursor is not None:
                if current_cursor and next_cursor == current_cursor.strip():
                    logger.warning(
                        "JSON source %r returned unchanged pagination cursor %r; stopping pagination",
                        source_id,
                        next_cursor,
                    )
                    next_cursor = None
                    has_more = False
                else:
                    has_more = True
            else:
                if bool(raw_has_more):
                    logger.warning(
                        "JSON source %r reported has_more=True without next cursor; stopping pagination",
                        source_id,
                    )
                has_more = False

        now = utc_now()
        candidates: list[RawRecordCandidate] = []

        for entry in raw_items:
            if not isinstance(entry, dict):
                continue

            raw_title = _coerce_optional_str(
                _extract_first_value(
                    entry,
                    configured_key=cfg.get("title_field"),
                    fallback_keys=_DEFAULT_TITLE_KEYS,
                )
            )
            title = clean_html_to_text(raw_title)

            raw_summary = _coerce_optional_str(
                _extract_first_value(
                    entry,
                    configured_key=cfg.get("summary_field"),
                    fallback_keys=_DEFAULT_SUMMARY_KEYS,
                )
            )
            summary = clean_html_to_text(raw_summary)

            if not title and not summary:
                continue
            resolved_title = title if title else "(untitled notice)"

            raw_url = _coerce_optional_str(
                _extract_first_value(
                    entry,
                    configured_key=cfg.get("url_field"),
                    fallback_keys=_DEFAULT_URL_KEYS,
                )
            )
            if raw_url and base_url and not urlsplit(raw_url).scheme:
                raw_url = urljoin(base_url, raw_url)

            external_id = _coerce_optional_str(
                _extract_first_value(
                    entry,
                    configured_key=cfg.get("id_field"),
                    fallback_keys=_DEFAULT_ID_KEYS,
                )
            )
            if external_id and len(external_id) > 512:
                external_id = external_id[:512]

            raw_pub = _extract_first_value(
                entry,
                configured_key=cfg.get("published_field"),
                fallback_keys=_DEFAULT_PUBLISHED_KEYS,
            )
            published_at = parse_date_string_to_utc(raw_pub if isinstance(raw_pub, str) else None)

            dedupe_key = compute_dedupe_key(
                source_id=source_id,
                external_id=external_id,
                url=raw_url,
                title=resolved_title,
                published_at=published_at,
                body_or_summary=summary,
            )

            raw_payload: dict[str, Any] = {
                "id": external_id,
                "url": raw_url,
                "title": resolved_title,
                "summary": summary,
            }
            if isinstance(entry.get("tags"), list):
                tags = [str(tag).strip() for tag in entry["tags"] if isinstance(tag, (str, int, float)) and str(tag).strip()]
                if tags:
                    raw_payload["tags"] = tags

            candidates.append(
                RawRecordCandidate(
                    source_id=source_id,
                    external_id=external_id,
                    url=raw_url,
                    title=resolved_title,
                    body_or_summary=summary,
                    published_at=published_at,
                    observed_at=now,
                    dedupe_key=dedupe_key,
                    raw_payload=raw_payload,
                )
            )

        return candidates, next_cursor, has_more


class JSONCollectorAdapter(BaseCollector):
    """Collector adapter for JSON Feed 1.1 and structured JSON API sources."""

    def __init__(
        self,
        *,
        http_fetcher: HTTPFetcherProtocol | None = None,
        feed_parser: JSONFeedParser | None = None,
    ) -> None:
        self._fetcher = http_fetcher or SafeHTTPFetcher()
        self._parser = feed_parser or JSONFeedParser()

    def collect(self, target: CollectorTarget) -> FetchResult:
        """Fetch and parse JSON feed items from the specified target into a unified FetchResult."""
        now = utc_now()
        request_target = _apply_pagination_cursor(target)

        try:
            http_res = self._fetcher.fetch(request_target)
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

        if http_res.status_code == 304:
            return FetchResult(
                ok=True,
                failure_type=CollectionFailureType.NONE,
                records=[],
                etag=http_res.etag,
                last_modified=http_res.last_modified,
                fetched_at=now,
            )

        try:
            raw_candidates, next_cursor, has_more = self._parser.parse(
                http_res.content_bytes,
                source_id=request_target.source_id,
                base_url=request_target.url,
                config=request_target.config,
                current_cursor=target.pagination_cursor,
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
                error_message=f"Unexpected JSON parsing error: {exc}",
                etag=http_res.etag,
                last_modified=http_res.last_modified,
                fetched_at=now,
            )

        seen_keys: set[str] = set()
        deduped: list[RawRecordCandidate] = []
        latest_published: datetime | None = None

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
            pagination_cursor=next_cursor,
            has_more=has_more,
            etag=http_res.etag,
            last_modified=http_res.last_modified,
            fetched_at=now,
        )
