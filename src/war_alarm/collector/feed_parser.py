"""Pure RSS and Atom feed parser decoupled from HTTP transport (T02).

Implements Blueprint Section 3.1, 3.4, and 3.5:
- Robust parsing of RSS 0.9x, 2.0, and Atom 1.0 feeds via feedparser
- Bozo exception detection and error classification (PARSE_ERROR vs lenient entries)
- Strict UTC conversion from feed timestamp tuples
- Deduplication key generation following the 3-tier priority
- Clean text extraction from HTML summary/content tags
"""

from __future__ import annotations

import email.utils
import html
import re
import time
from datetime import datetime, timezone
from typing import Any

import feedparser

from war_alarm.domain.enums import CollectionFailureType
from war_alarm.domain.keys import compute_dedupe_key, utc_now
from war_alarm.domain.models import RawRecordCandidate

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


class FeedParseError(Exception):
    """Exception raised when feed content cannot be parsed as valid RSS/Atom."""

    def __init__(
        self,
        *,
        message: str,
        failure_type: CollectionFailureType = CollectionFailureType.PARSE_ERROR,
        raw_sample: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.failure_type = failure_type
        self.raw_sample = raw_sample


def clean_html_to_text(raw_html: str | None) -> str | None:
    """Strip HTML tags and unescape entities for clean plain text."""
    if not raw_html:
        return None
    no_tags = _HTML_TAG_RE.sub(" ", raw_html)
    unescaped = html.unescape(no_tags)
    collapsed = _WHITESPACE_RE.sub(" ", unescaped).strip()
    return collapsed or None


def parse_date_string_to_utc(date_str: str | None) -> datetime | None:
    """Attempt robust fallback parsing for raw date strings (RFC 2822, ISO 8601) (A-2)."""
    if not date_str or not isinstance(date_str, str):
        return None
    cleaned = date_str.strip()
    if not cleaned:
        return None

    # 1. RFC 2822 / 822 via email.utils
    try:
        dt = email.utils.parsedate_to_datetime(cleaned)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            if dt.year <= 1970:
                return None
            return dt
    except Exception:
        pass

    # 2. ISO 8601
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        if dt.year <= 1970:
            return None
        return dt
    except Exception:
        pass

    return None


def struct_time_to_utc(st: time.struct_time | None) -> datetime | None:
    """Convert feedparser UTC time.struct_time tuple to timezone-aware UTC datetime.

    Note: feedparser's published_parsed and updated_parsed are already normalized
    to UTC (GMT). We construct the UTC datetime directly from the struct_time fields.
    If the struct_time represents Unix Epoch (<= 1970) or is invalid, returns None
    so it routes to 'published_at_missing' (A-2).
    """
    if st is None:
        return None
    try:
        if st.tm_year <= 1970:
            return None
        return datetime(
            year=st.tm_year,
            month=st.tm_mon,
            day=st.tm_mday,
            hour=st.tm_hour,
            minute=st.tm_min,
            second=st.tm_sec,
            tzinfo=timezone.utc,
        )
    except Exception:
        return None


class RSSFeedParser:
    """Stateless parser that transforms raw feed bytes into normalized candidates."""

    def parse(
        self,
        content_bytes: bytes,
        *,
        source_id: str,
        base_url: str | None = None,
    ) -> list[RawRecordCandidate]:
        """Parse raw RSS/Atom XML bytes into a list of normalized `RawRecordCandidate` objects."""
        if not content_bytes or not content_bytes.strip():
            # Truly empty payload is considered an empty feed if permitted or handled by caller
            return []

        parsed = feedparser.parse(content_bytes)

        # Fatal bozo exceptions where zero entries were extracted
        if parsed.bozo and not parsed.entries:
            exc = getattr(parsed, "bozo_exception", None)
            sample = content_bytes[:512].decode("utf-8", errors="replace")
            raise FeedParseError(
                message=f"Malformed XML/Feed from source {source_id!r}: {exc}",
                raw_sample=sample,
            )

        # Check if root is recognized as a feed format (channel, feed, or entries present)
        has_feed_headers = bool(parsed.feed and (parsed.feed.get("title") or parsed.feed.get("link")))
        if not has_feed_headers and not parsed.entries:
            sample = content_bytes[:512].decode("utf-8", errors="replace")
            # If neither feed headers nor entries exist, the document is not an RSS/Atom document
            raise FeedParseError(
                message=f"Document from source {source_id!r} is not a valid RSS/Atom feed",
                raw_sample=sample,
            )

        now = utc_now()
        candidates: list[RawRecordCandidate] = []

        for entry in parsed.entries:
            # 1. External ID extraction (id or guid)
            external_id = (entry.get("id") or entry.get("guid") or "").strip() or None

            # 2. URL extraction (link)
            url = (entry.get("link") or "").strip() or None

            # 3. Title extraction
            raw_title = clean_html_to_text(entry.get("title"))
            title = raw_title if raw_title else "(untitled notice)"

            # 4. Summary or body extraction
            summary: str | None = None
            if entry.get("content"):
                first_content = entry.content[0].get("value")
                summary = clean_html_to_text(first_content)
            if not summary:
                summary = clean_html_to_text(entry.get("summary") or entry.get("description"))

            # 5. Timestamp extraction (published_parsed or updated_parsed with raw string fallback)
            time_struct = entry.get("published_parsed") or entry.get("updated_parsed")
            published_at = struct_time_to_utc(time_struct)
            if published_at is None:
                raw_date = entry.get("published") or entry.get("pubDate") or entry.get("updated")
                published_at = parse_date_string_to_utc(raw_date)

            # 6. Deduplication key computation (follows Blueprint Section 3.4)
            dedupe_key = compute_dedupe_key(
                source_id=source_id,
                external_id=external_id,
                url=url,
                title=title,
                published_at=published_at,
                body_or_summary=summary,
            )

            # 7. Raw payload preservation (safe subset)
            raw_payload: dict[str, Any] = {
                "id": external_id,
                "link": url,
                "title": title,
                "summary": summary,
            }
            if entry.get("tags"):
                raw_payload["tags"] = [t.get("term") for t in entry.get("tags") if t.get("term")]

            candidate = RawRecordCandidate(
                source_id=source_id,
                external_id=external_id,
                url=url,
                title=title,
                body_or_summary=summary,
                published_at=published_at,
                observed_at=now,
                dedupe_key=dedupe_key,
                raw_payload=raw_payload,
            )
            candidates.append(candidate)

        return candidates
