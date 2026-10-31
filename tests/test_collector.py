"""Unit and integration tests for Collector interface and RSS adapter (T02).

All tests use MockTransport or in-memory fixtures. No external network access is required.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
import httpx
import pytest

from war_alarm.collector.base import CollectorTarget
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
from war_alarm.collector.rss_adapter import RSSCollectorAdapter
from war_alarm.domain.enums import CollectionFailureType

SAMPLE_RSS_20 = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Official Crisis Alerts Feed</title>
    <link>https://alerts.gov.example/rss</link>
    <description>Emergency notices</description>
    <item>
      <title>Urgent Evacuation Order - Sector 4</title>
      <link>https://alerts.gov.example/notice/101?utm_source=rss</link>
      <guid isPermaLink="false">NOTICE-2026-101</guid>
      <pubDate>Thu, 29 Oct 2026 14:00:00 +0000</pubDate>
      <description><![CDATA[<p>Immediate evacuation ordered for Sector 4 residents.</p>]]></description>
    </item>
    <item>
      <title>Shelter Advisory - Sector 2</title>
      <link>https://alerts.gov.example/notice/102</link>
      <guid isPermaLink="false">NOTICE-2026-102</guid>
      <pubDate>Thu, 29 Oct 2026 14:30:00 +0000</pubDate>
      <description>Shelter in place confirmed.</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM_10 = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Regional Safety Updates</title>
  <link href="https://safety.gov.example/atom"/>
  <updated>2026-10-29T15:00:00Z</updated>
  <entry>
    <id>urn:safety:item:201</id>
    <title>Travel Warning Level 3</title>
    <link href="https://safety.gov.example/warnings/201"/>
    <updated>2026-10-29T15:00:00Z</updated>
    <summary type="html">&lt;b&gt;Level 3&lt;/b&gt; travel warning issued.</summary>
  </entry>
</feed>
"""

SAMPLE_FEED_NO_EXTERNAL_ID = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Notices Without GUID</title>
    <link>https://example.org/feed</link>
    <item>
      <title>Notice with URL only</title>
      <link>https://example.org/news/500?utm_source=feed#frag</link>
      <pubDate>Thu, 29 Oct 2026 10:00:00 +0000</pubDate>
      <description>Notice has link but no guid.</description>
    </item>
    <item>
      <title>Notice without GUID or Link</title>
      <pubDate>Thu, 29 Oct 2026 11:00:00 +0000</pubDate>
      <description>Fallback item.</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_FEED_WITH_DUPLICATES = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Duplicate Feed</title>
    <link>https://example.org/feed</link>
    <item>
      <title>Notice A</title>
      <guid>ITEM-1</guid>
      <link>https://example.org/1</link>
      <pubDate>Thu, 29 Oct 2026 10:00:00 +0000</pubDate>
    </item>
    <item>
      <title>Notice A Duplicate</title>
      <guid>ITEM-1</guid>
      <link>https://example.org/1</link>
      <pubDate>Thu, 29 Oct 2026 10:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_EMPTY_CHANNEL = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Empty Notice Channel</title>
    <link>https://example.org/empty</link>
    <description>No current alerts</description>
  </channel>
</rss>
"""


def test_clean_html_to_text() -> None:
    raw = "<p>Emergency &amp; <b>Evacuation</b> notice.<br/>Please proceed to sector &gt; 4.</p>"
    assert clean_html_to_text(raw) == "Emergency & Evacuation notice. Please proceed to sector > 4."
    assert clean_html_to_text(None) is None
    assert clean_html_to_text("   ") is None


def test_parse_retry_after() -> None:
    assert parse_retry_after("120") == 120
    assert parse_retry_after(" 0 ") == 0
    assert parse_retry_after(None) is None
    assert parse_retry_after("invalid-value") is None


def test_feed_parser_rss_20_extracts_and_converts_utc() -> None:
    parser = RSSFeedParser()
    items = parser.parse(SAMPLE_RSS_20, source_id="test_rss")
    assert len(items) == 2

    first = items[0]
    assert first.source_id == "test_rss"
    assert first.external_id == "NOTICE-2026-101"
    assert first.url == "https://alerts.gov.example/notice/101?utm_source=rss"
    assert first.normalized_url == "https://alerts.gov.example/notice/101"
    assert first.title == "Urgent Evacuation Order - Sector 4"
    assert first.body_or_summary == "Immediate evacuation ordered for Sector 4 residents."
    assert first.published_at == datetime(2026, 10, 29, 14, 0, tzinfo=timezone.utc)
    assert first.observed_at.tzinfo == timezone.utc
    assert first.resolved_dedupe_key().startswith("ext:")

    second = items[1]
    assert second.external_id == "NOTICE-2026-102"
    assert second.published_at == datetime(2026, 10, 29, 14, 30, tzinfo=timezone.utc)


def test_feed_parser_atom_10_extracts_and_strips_html() -> None:
    parser = RSSFeedParser()
    items = parser.parse(SAMPLE_ATOM_10, source_id="test_atom")
    assert len(items) == 1

    item = items[0]
    assert item.external_id == "urn:safety:item:201"
    assert item.title == "Travel Warning Level 3"
    assert item.body_or_summary == "Level 3 travel warning issued."
    assert item.published_at == datetime(2026, 10, 29, 15, 0, tzinfo=timezone.utc)


def test_feed_parser_fallback_dedupe_keys_without_external_id() -> None:
    parser = RSSFeedParser()
    items = parser.parse(SAMPLE_FEED_NO_EXTERNAL_ID, source_id="no_id_src")
    assert len(items) == 2

    # Item 1 has no external_id, so dedupe_key falls back to normalized url
    assert items[0].external_id is None
    assert items[0].resolved_dedupe_key().startswith("url:")

    # Item 2 has neither external_id nor url, falls back to fingerprint
    assert items[1].external_id is None
    assert items[1].url is None
    assert items[1].resolved_dedupe_key().startswith("fbk:")


def test_feed_parser_valid_empty_channel_returns_empty_list() -> None:
    parser = RSSFeedParser()
    items = parser.parse(SAMPLE_EMPTY_CHANNEL, source_id="empty_src")
    assert items == []


def test_feed_parser_malformed_xml_and_non_feed_raise_parse_error() -> None:
    parser = RSSFeedParser()

    # Totally broken XML
    with pytest.raises(FeedParseError) as exc_info:
        parser.parse(b"<rss><broken xml <<<<>>", source_id="broken_src")
    assert exc_info.value.failure_type == CollectionFailureType.PARSE_ERROR

    # Plain text / HTML document (not a feed)
    with pytest.raises(FeedParseError) as exc_info2:
        parser.parse(b"<html><body><h1>Not a Feed</h1></body></html>", source_id="html_src")
    assert exc_info2.value.failure_type == CollectionFailureType.PARSE_ERROR


def test_rss_adapter_successful_collect_and_in_batch_deduplication() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("User-Agent") == DEFAULT_USER_AGENT
        return httpx.Response(
            status_code=200,
            content=SAMPLE_FEED_WITH_DUPLICATES,
            headers={"ETag": '"etag-v1"', "Last-Modified": "Thu, 29 Oct 2026 12:00:00 GMT"},
        )

    transport = httpx.MockTransport(handler)
    fetcher = SafeHTTPFetcher(transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)

    target = CollectorTarget(
        source_id="dup_src",
        url="https://example.org/feed",
    )
    result = adapter.collect(target)

    assert result.ok is True
    assert result.failure_type == CollectionFailureType.NONE
    # Duplicate item in the same feed document was deduplicated to 1 item
    assert len(result.records) == 1
    assert result.records[0].external_id == "ITEM-1"
    assert result.etag == '"etag-v1"'
    assert result.last_modified == "Thu, 29 Oct 2026 12:00:00 GMT"
    assert result.next_checkpoint == "2026-10-29T10:00:00+00:00"


def test_rss_adapter_handles_304_not_modified() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("If-None-Match") == '"existing-etag"'
        assert request.headers.get("If-Modified-Since") == "Wed, 28 Oct 2026 10:00:00 GMT"
        return httpx.Response(status_code=304)

    transport = httpx.MockTransport(handler)
    fetcher = SafeHTTPFetcher(transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)

    target = CollectorTarget(
        source_id="src_304",
        url="https://example.org/feed",
        etag='"existing-etag"',
        last_modified="Wed, 28 Oct 2026 10:00:00 GMT",
    )
    result = adapter.collect(target)

    assert result.ok is True
    assert result.failure_type == CollectionFailureType.NONE
    assert result.records == []
    assert result.etag == '"existing-etag"'
    assert result.last_modified == "Wed, 28 Oct 2026 10:00:00 GMT"


def test_rss_adapter_handles_http_429_with_retry_after() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=429,
            content=b"Too Many Requests",
            headers={"Retry-After": "180"},
        )

    transport = httpx.MockTransport(handler)
    fetcher = SafeHTTPFetcher(transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)

    target = CollectorTarget(
        source_id="src_429",
        url="https://example.org/rate-limited",
    )
    result = adapter.collect(target)

    assert result.ok is False
    assert result.failure_type == CollectionFailureType.HTTP_429
    assert result.retry_after_seconds == 180
    assert result.records == []
    assert "429" in result.error_message


def test_rss_adapter_handles_http_500_and_404_and_403() -> None:
    status_cases = [
        (500, CollectionFailureType.HTTP_5XX),
        (503, CollectionFailureType.HTTP_5XX),
        (404, CollectionFailureType.HTTP_404),
        (403, CollectionFailureType.HTTP_401_403),
    ]

    for status_code, expected_failure in status_cases:
        def handler(request: httpx.Request, sc=status_code) -> httpx.Response:
            return httpx.Response(status_code=sc, content=b"Error")

        transport = httpx.MockTransport(handler)
        fetcher = SafeHTTPFetcher(transport=transport)
        adapter = RSSCollectorAdapter(http_fetcher=fetcher)

        target = CollectorTarget(source_id="status_src", url="https://example.org/err")
        res = adapter.collect(target)
        assert res.ok is False
        assert res.failure_type == expected_failure


def test_rss_adapter_handles_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Connection read timed out")

    transport = httpx.MockTransport(handler)
    fetcher = SafeHTTPFetcher(transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)

    target = CollectorTarget(source_id="timeout_src", url="https://example.org/slow")
    res = adapter.collect(target)
    assert res.ok is False
    assert res.failure_type == CollectionFailureType.TIMEOUT


def test_rss_adapter_aborts_when_response_exceeds_max_bytes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # Generate 20 KB of data when limit is 2 KB
        return httpx.Response(status_code=200, content=b"X" * 20480)

    transport = httpx.MockTransport(handler)
    fetcher = SafeHTTPFetcher(transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)

    target = CollectorTarget(
        source_id="large_src",
        url="https://example.org/huge",
        max_response_bytes=2048,  # 2 KB limit
    )
    res = adapter.collect(target)
    assert res.ok is False
    assert res.failure_type == CollectionFailureType.PARSE_ERROR
    assert "exceeded maximum allowed limit" in res.error_message


def test_rss_adapter_handles_broken_feed_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, content=b"<!DOCTYPE html><html>Broken</html>")

    transport = httpx.MockTransport(handler)
    fetcher = SafeHTTPFetcher(transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)

    target = CollectorTarget(source_id="broken_feed", url="https://example.org/bad-feed")
    res = adapter.collect(target)
    assert res.ok is False
    assert res.failure_type == CollectionFailureType.PARSE_ERROR
    assert res.records == []
