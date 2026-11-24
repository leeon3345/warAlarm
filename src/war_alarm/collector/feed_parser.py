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
from collections.abc import Sequence
from datetime import datetime, timezone
import logging
from typing import Any
from urllib.parse import urljoin, urlsplit

import feedparser

from war_alarm.domain.enums import CollectionFailureType
from war_alarm.domain.keys import compute_dedupe_key, utc_now
from war_alarm.domain.models import RawRecordCandidate

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_TWO_LEVEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset({
    "co.kr", "or.kr", "go.kr", "ne.kr", "re.kr", "ac.kr", "pe.kr",
    "co.uk", "org.uk", "gov.uk", "ac.uk", "net.uk",
    "com.au", "org.au", "gov.au", "net.au",
    "co.jp", "or.jp", "go.jp", "ne.jp", "ac.jp",
    "europa.eu",
})
_KNOWN_PUBLISHER_DOMAIN_ALIASES: dict[str, tuple[str, ...]] = {
    "bbci.co.uk": ("bbc.co.uk", "bbc.com"),
    "defense.gov": ("defense.gov", "war.gov"),
    "krcert.or.kr": ("krcert.or.kr", "boho.or.kr"),
    "yna.co.kr": ("yna.co.kr", "yonhapnews.co.kr"),
}
_KNOWN_SYNDICATED_AD_DOMAINS: frozenset[str] = frozenset({
    "fool.com",
    "lendingtree.com",
    "bankrate.com",
    "nerdwallet.com",
    "creditcards.com",
    "comparecards.com",
})


def is_syndicated_ad_entry_url(
    raw_url: str | None,
    *,
    base_url: str | None = None,
    pin_to_base_domain: bool = False,
) -> bool:
    """Return True when raw_url points to a known third-party ad-syndication domain outside the feed publisher."""
    if not pin_to_base_domain or not raw_url or not isinstance(raw_url, str):
        return False
    cleaned = raw_url.strip()
    if not cleaned.lower().startswith(("http://", "https://")):
        return False
    try:
        article_host = (urlsplit(cleaned).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not article_host:
        return False
    article_reg = _registrable_domain(article_host)
    if article_reg not in _KNOWN_SYNDICATED_AD_DOMAINS:
        return False
    if base_url:
        try:
            base_host = (urlsplit(base_url).hostname or "").strip().lower().rstrip(".")
        except ValueError:
            base_host = ""
        if base_host and _registrable_domain(base_host) == article_reg:
            return False
    return True


def _registrable_domain(hostname: str) -> str:
    """Return conservative eTLD+1 registrable domain label for host comparison."""
    host = hostname.strip().lower().rstrip(".")
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return host
    last_two = ".".join(parts[-2:])
    if last_two in _TWO_LEVEL_PUBLIC_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def validate_article_url(
    raw_url: str | None,
    *,
    base_url: str | None = None,
    allowed_domains: Sequence[str] | None = None,
    pin_to_base_domain: bool = False,
    source_id: str | None = None,
) -> str | None:
    """Validate an extracted article URL and optionally pin links to trusted publisher domains.

    Always rejects non-HTTP(S) schemes (e.g. javascript:/data:), control chars, and userinfo
    credential spoofing (https://trusted.com@evil.example). When ``pin_to_base_domain=True``
    or ``allowed_domains`` is provided, cross-domain URLs outside the publisher's registered
    domain / configured aliases are stripped as well.
    """
    if not raw_url or not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None

    lowered = cleaned.lower()
    if ":" in cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]:
        if not lowered.startswith(("http://", "https://")):
            return None
    elif base_url:
        cleaned = urljoin(base_url, cleaned)
    else:
        return None

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None

    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    article_host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not article_host:
        return None

    if (pin_to_base_domain and base_url) or allowed_domains:
        permitted_domains: set[str] = set()
        if pin_to_base_domain and base_url:
            try:
                base_host = (urlsplit(base_url).hostname or "").strip().lower().rstrip(".")
            except ValueError:
                base_host = ""
            if base_host:
                base_reg = _registrable_domain(base_host)
                permitted_domains.add(base_reg)
                permitted_domains.update(_KNOWN_PUBLISHER_DOMAIN_ALIASES.get(base_reg, ()))
        if allowed_domains:
            for item in allowed_domains:
                item_clean = str(item or "").strip().lower().rstrip(".")
                if item_clean:
                    permitted_domains.add(_registrable_domain(item_clean))
                    permitted_domains.add(item_clean)

        article_reg = _registrable_domain(article_host)
        if (
            permitted_domains
            and article_host not in permitted_domains
            and article_reg not in permitted_domains
        ):
            logger.warning(
                "Stripped cross-domain article URL from source=%s: %s (expected one of %s)",
                source_id or "unknown",
                article_host,
                sorted(permitted_domains),
            )
            return None

    return cleaned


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
        allowed_domains: Sequence[str] | None = None,
        pin_to_base_domain: bool = False,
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

        for entry in parsed.entries[:100]:
            raw_link = entry.get("link")
            if is_syndicated_ad_entry_url(
                raw_link,
                base_url=base_url,
                pin_to_base_domain=pin_to_base_domain,
            ):
                logger.debug(
                    "Skipped syndicated ad entry from source=%s: %s",
                    source_id,
                    raw_link,
                )
                continue

            # 1. External ID extraction (id or guid)
            external_id = (entry.get("id") or entry.get("guid") or "").strip() or None

            # 2. URL extraction (link) with scheme & optional publisher-domain pinning
            url = validate_article_url(
                raw_link,
                base_url=base_url,
                allowed_domains=allowed_domains,
                pin_to_base_domain=pin_to_base_domain,
                source_id=source_id,
            )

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
