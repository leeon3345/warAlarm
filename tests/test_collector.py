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
from war_alarm.collector.json_adapter import JSONCollectorAdapter, JSONFeedParser
from war_alarm.collector.rss_adapter import RSSCollectorAdapter
from war_alarm.collector.service import SourceCollectionService
from war_alarm.domain.enums import CollectionFailureType, ParserType, SourceType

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


def test_json_feed_parser_supports_json_feed_array_and_custom_mapping() -> None:
    parser = JSONFeedParser()

    # 1. JSON Feed 1.1 envelope with relative URL and pagination cursor
    json_feed_bytes = b"""{
      "version": "https://jsonfeed.org/version/1.1",
      "next_cursor": "cursor-page-2",
      "items": [
        {
          "id": "jf-101",
          "url": "/bulletins/101?utm_source=json",
          "title": "Coast Guard <b>Advisory</b>",
          "content_html": "<p>Maritime drill declared in Yellow Sea.</p>",
          "date_published": "2026-10-29T14:00:00Z",
          "tags": ["maritime", "advisory"]
        }
      ]
    }"""
    records, next_cursor, has_more = parser.parse(
        json_feed_bytes,
        source_id="official_json",
        base_url="https://api.defense.example/feeds/latest.json",
    )
    assert len(records) == 1
    assert next_cursor == "cursor-page-2"
    assert has_more is True
    rec = records[0]
    assert rec.external_id == "jf-101"
    assert rec.url == "https://api.defense.example/bulletins/101?utm_source=json"
    assert rec.normalized_url == "https://api.defense.example/bulletins/101"
    assert rec.title == "Coast Guard Advisory"
    assert rec.body_or_summary == "Maritime drill declared in Yellow Sea."
    assert rec.published_at == datetime(2026, 10, 29, 14, 0, tzinfo=timezone.utc)
    assert rec.raw_payload is not None and rec.raw_payload["tags"] == ["maritime", "advisory"]

    # 2. Top-level array with custom config field mappings
    custom_array_bytes = b"""[
      {
        "article_no": 77,
        "headline": "Emergency Siren Drill",
        "description": "Routine test alert",
        "html_url": "https://alerts.example/item/77",
        "issued_at": "Thu, 29 Oct 2026 16:30:00 +0000"
      }
    ]"""
    custom_records, c_cursor, c_more = parser.parse(
        custom_array_bytes,
        source_id="custom_json",
        config={
            "id_field": "article_no",
            "title_field": "headline",
            "url_field": "html_url",
            "summary_field": "description",
            "published_field": "issued_at",
        },
    )
    assert len(custom_records) == 1
    assert c_cursor is None
    assert c_more is False
    assert custom_records[0].external_id == "77"
    assert custom_records[0].published_at == datetime(2026, 10, 29, 16, 30, tzinfo=timezone.utc)


def test_json_feed_parser_rejects_malformed_or_missing_items() -> None:
    parser = JSONFeedParser()

    with pytest.raises(FeedParseError) as exc_info:
        parser.parse(b"{not-valid-json", source_id="bad_json")
    assert exc_info.value.failure_type == CollectionFailureType.PARSE_ERROR

    with pytest.raises(FeedParseError) as exc_info2:
        parser.parse(b'{"status": "ok"}', source_id="missing_items")
    assert exc_info2.value.failure_type == CollectionFailureType.PARSE_ERROR


def test_json_collector_adapter_collects_dedupes_handles_304_and_errors() -> None:
    payload = b"""{
      "items": [
        {
          "id": "ITEM-1",
          "title": "First Notice",
          "url": "https://api.example/1",
          "published_at": "2026-10-29T10:00:00Z"
        },
        {
          "id": "ITEM-1",
          "title": "Duplicate Notice",
          "url": "https://api.example/1",
          "published_at": "2026-10-29T11:00:00Z"
        },
        {
          "id": "ITEM-2",
          "title": "Second Notice",
          "url": "https://api.example/2",
          "published_at": "2026-10-29T12:00:00Z"
        }
      ],
      "next_page_token": "tok-99"
    }"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("If-None-Match") == '"json-v1"':
            return httpx.Response(status_code=304, headers={"ETag": '"json-v1"'})
        return httpx.Response(
            status_code=200,
            content=payload,
            headers={"ETag": '"json-v2"'},
        )

    fetcher = SafeHTTPFetcher(transport=httpx.MockTransport(handler))
    adapter = JSONCollectorAdapter(http_fetcher=fetcher)

    res = adapter.collect(
        CollectorTarget(
            source_id="json_src",
            url="https://api.example/feed.json",
            source_type=SourceType.JSON_API,
            parser_type=ParserType.JSON,
        )
    )
    assert res.ok is True
    assert len(res.records) == 2
    assert res.pagination_cursor == "tok-99"
    assert res.has_more is True
    assert res.next_checkpoint == "2026-10-29T12:00:00+00:00"
    assert res.etag == '"json-v2"'

    res_304 = adapter.collect(
        CollectorTarget(
            source_id="json_src",
            url="https://api.example/feed.json",
            source_type=SourceType.JSON_API,
            parser_type=ParserType.JSON,
            etag='"json-v1"',
        )
    )
    assert res_304.ok is True
    assert res_304.records == []
    assert res_304.etag == '"json-v1"'


def test_json_feed_parser_handles_has_more_without_cursor_and_stagnant_cursor() -> None:
    parser = JSONFeedParser()

    # 1. has_more=True without next_cursor must stop pagination to prevent infinite loop
    _, cursor1, has_more1 = parser.parse(
        b'{"items": [{"id": "1", "title": "Notice"}], "has_more": true}',
        source_id="json_missing_cursor",
    )
    assert cursor1 is None
    assert has_more1 is False

    # 2. Explicit has_more=False overrides trailing cursor token
    _, cursor2, has_more2 = parser.parse(
        b'{"items": [{"id": "2", "title": "Notice"}], "has_more": false, "next_cursor": "stale-tok"}',
        source_id="json_false_has_more",
    )
    assert cursor2 is None
    assert has_more2 is False

    # 3. Unchanged cursor relative to current_cursor must stop pagination
    _, cursor3, has_more3 = parser.parse(
        b'{"items": [{"id": "3", "title": "Notice"}], "next_cursor": "same-tok"}',
        source_id="json_stagnant",
        current_cursor="same-tok",
    )
    assert cursor3 is None
    assert has_more3 is False


def test_json_collector_adapter_sends_pagination_cursor_via_query_or_header() -> None:
    seen_requests: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), dict(request.headers)))
        return httpx.Response(
            status_code=200,
            content=b'{"items": [{"id": "page-item", "title": "Paged Event"}], "has_more": false}',
        )

    fetcher = SafeHTTPFetcher(transport=httpx.MockTransport(handler))
    adapter = JSONCollectorAdapter(http_fetcher=fetcher)

    # 1. Default query parameter (?cursor=...), stripping page-1 conditional headers
    res_default = adapter.collect(
        CollectorTarget(
            source_id="json_q",
            url="https://api.example/alerts?limit=20",
            source_type=SourceType.JSON_API,
            parser_type=ParserType.JSON,
            pagination_cursor="tok-99",
            etag='"page-1-etag"',
            last_modified="Thu, 29 Oct 2026 10:00:00 GMT",
        )
    )
    assert res_default.ok is True
    assert seen_requests[-1][0] == "https://api.example/alerts?limit=20&cursor=tok-99"
    assert "if-none-match" not in seen_requests[-1][1]
    assert "if-modified-since" not in seen_requests[-1][1]

    # 2. Custom query parameter name
    adapter.collect(
        CollectorTarget(
            source_id="json_custom_q",
            url="https://api.example/alerts?cursor=old",
            source_type=SourceType.JSON_API,
            parser_type=ParserType.JSON,
            pagination_cursor="tok-100",
            config={"pagination_param": "page_token"},
        )
    )
    assert seen_requests[-1][0] == "https://api.example/alerts?cursor=old&page_token=tok-100"

    # 3. Custom pagination header without modifying URL
    adapter.collect(
        CollectorTarget(
            source_id="json_hdr",
            url="https://api.example/alerts",
            source_type=SourceType.JSON_API,
            parser_type=ParserType.JSON,
            pagination_cursor="hdr-200",
            config={"pagination_header": "X-Page-Cursor"},
        )
    )
    assert seen_requests[-1][0] == "https://api.example/alerts"
    assert seen_requests[-1][1].get("x-page-cursor") == "hdr-200"


def test_source_collection_service_dispatches_json_sources() -> None:
    from sqlalchemy import BigInteger, Integer, create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from war_alarm.db.base import Base
    from war_alarm.db.models import Source, SourceRecord, SourceState

    service = SourceCollectionService()
    json_target = CollectorTarget(
        source_id="s-json",
        url="https://api.example/alerts.json",
        source_type=SourceType.JSON_API,
        parser_type=ParserType.JSON,
    )
    rss_target = CollectorTarget(
        source_id="s-rss",
        url="https://feed.example/rss.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
    )
    assert service._resolve_adapter(json_target) is service._json_adapter
    assert service._resolve_adapter(rss_target) is service._adapter

    custom = RSSCollectorAdapter()
    custom_service = SourceCollectionService(adapter=custom)
    assert custom_service._resolve_adapter(json_target) is custom

    # End-to-end two-page DB dispatch verifying cursor propagation & termination
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.params.get("cursor") == "c-2":
            return httpx.Response(
                status_code=200,
                content=b'{"items": [{"id": "srv-2", "title": "JSON API Page 2", "url": "https://api.example/2", "published_at": "2026-10-30T09:05:00Z"}], "has_more": false}',
            )
        return httpx.Response(
            status_code=200,
            content=b'{"items": [{"id": "srv-1", "title": "JSON API Page 1", "url": "https://api.example/1", "published_at": "2026-10-30T09:00:00Z"}], "next_cursor": "c-2"}',
        )

    service._json_adapter = JSONCollectorAdapter(
        http_fetcher=SafeHTTPFetcher(transport=httpx.MockTransport(handler))
    )

    modified_cols = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        with session_factory() as session:
            session.add(
                Source(
                    id="src-json-dispatch",
                    name="Test JSON Feed",
                    url="https://api.example/alerts.json",
                    source_type=SourceType.JSON_API,
                    parser_type=ParserType.JSON,
                    poll_interval_seconds=180,
                    is_official=True,
                    is_enabled=True,
                    config_json={},
                )
            )
            session.commit()

            t0 = datetime(2026, 10, 30, 9, 5, tzinfo=timezone.utc)
            res1 = service.execute_collection(session, "src-json-dispatch", now=t0)
            session.commit()

            assert res1.ok is True
            assert res1.fetched_count == 1
            assert res1.new_records_count == 1
            assert res1.next_poll_at == t0
            state1 = session.get(SourceState, "src-json-dispatch")
            assert state1 is not None
            assert state1.pagination_cursor == "c-2"

            # Second sweep passes stored cursor c-2 and completes pagination
            t1 = datetime(2026, 10, 30, 9, 6, tzinfo=timezone.utc)
            res2 = service.execute_collection(session, "src-json-dispatch", now=t1)
            session.commit()

            assert res2.ok is True
            assert res2.fetched_count == 1
            assert res2.new_records_count == 1
            assert requested_urls == [
                "https://api.example/alerts.json",
                "https://api.example/alerts.json?cursor=c-2",
            ]

            saved = list(session.scalars(select(SourceRecord).order_by(SourceRecord.id.asc())).all())
            assert [rec.title for rec in saved] == ["JSON API Page 1", "JSON API Page 2"]
            state2 = session.get(SourceState, "src-json-dispatch")
            assert state2 is not None
            assert state2.pagination_cursor is None
            assert state2.checkpoint == "2026-10-30T09:05:00+00:00"
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig


def test_rss_feed_parser_pins_article_urls_and_strips_poisoned_links() -> None:
    """Reject cross-domain hijacked URLs, credentials, and script schemes while allowing aliases."""
    from war_alarm.collector.feed_parser import validate_article_url

    poisoned_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Korea News</title>
    <link>https://www.yna.co.kr</link>
    <item>
      <title>Valid article</title>
      <guid>ITEM-VALID</guid>
      <link>https://www.yna.co.kr/view/AKR202611210001</link>
      <pubDate>Sat, 21 Nov 2026 11:00:00 +0900</pubDate>
    </item>
    <item>
      <title>Cross-domain phishing link</title>
      <guid>ITEM-PHISH</guid>
      <link>https://evil-exfil.example/steal?token=1</link>
      <pubDate>Sat, 21 Nov 2026 11:01:00 +0900</pubDate>
    </item>
    <item>
      <title>Userinfo spoof link</title>
      <guid>ITEM-USERINFO</guid>
      <link>https://www.yna.co.kr@evil-exfil.example/login</link>
      <pubDate>Sat, 21 Nov 2026 11:02:00 +0900</pubDate>
    </item>
    <item>
      <title>JavaScript XSS link</title>
      <guid>ITEM-XSS</guid>
      <link>javascript:fetch('https://evil.example')</link>
      <pubDate>Sat, 21 Nov 2026 11:03:00 +0900</pubDate>
    </item>
  </channel>
</rss>
"""
    parser = RSSFeedParser()
    records = parser.parse(
        poisoned_rss,
        source_id="kr-yonhap-society-rss",
        base_url="https://www.yna.co.kr/rss/society.xml",
        pin_to_base_domain=True,
    )
    assert [r.url for r in records] == [
        "https://www.yna.co.kr/view/AKR202611210001",
        None,
        None,
        None,
    ]
    # Also verify RSSCollectorAdapter enables domain pinning by default
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=poisoned_rss))
    adapter = RSSCollectorAdapter(http_fetcher=SafeHTTPFetcher(transport=transport))
    collected = adapter.collect(
        CollectorTarget(
            source_id="kr-yonhap-society-rss",
            url="https://www.yna.co.kr/rss/society.xml",
        )
    )
    assert collected.ok is True
    assert [r.url for r in collected.records] == [
        "https://www.yna.co.kr/view/AKR202611210001",
        None,
        None,
        None,
    ]
    # Legitimate publisher alias pairs must remain valid
    assert (
        validate_article_url(
            "https://www.bbc.co.uk/news/world-123",
            base_url="http://feeds.bbci.co.uk/news/world/rss.xml",
            pin_to_base_domain=True,
        )
        == "https://www.bbc.co.uk/news/world-123"
    )
    assert (
        validate_article_url(
            "https://www.war.gov/News/Releases/Release/Article/1/",
            base_url="https://www.defense.gov/DesktopModules/ArticleCS/RSS.ashx",
            pin_to_base_domain=True,
        )
        == "https://www.war.gov/News/Releases/Release/Article/1/"
    )
    assert (
        validate_article_url(
            "https://www.donga.com/news/Society/article/all/20261121/1/1",
            base_url="https://rss.donga.com/national.xml",
            pin_to_base_domain=True,
        )
        == "https://www.donga.com/news/Society/article/all/20261121/1/1"
    )
    assert (
        validate_article_url(
            "https://www.lendingtree.com/sponsored-ad",
            base_url="http://rss.cnn.com/rss/edition_world.rss",
            pin_to_base_domain=True,
        )
        is None
    )


def test_p2_syndicated_ad_entries_skipped_and_un_feed_curl_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1: Syndicated third-party ads in CNN RSS are dropped before creating source records, and UN RSS uses curl fallback on Fastly 404."""
    from war_alarm.collector.http_client import _try_curl_fallback_for_cdn_feed

    cnn_with_ads = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>CNN World</title>
    <link>http://rss.cnn.com/rss/edition_world.rss</link>
    <item>
      <title>Ukraine air defense intercepts missile barrage</title>
      <guid>CNN-1</guid>
      <link>https://www.cnn.com/2026/11/24/europe/ukraine-missile/index.html</link>
      <pubDate>Tue, 24 Nov 2026 09:00:00 GMT</pubDate>
    </item>
    <item>
      <title>2 Top Dividend Stocks to Buy Now</title>
      <guid>FOOL-AD-1</guid>
      <link>https://www.fool.com/investing/2026/11/24/top-dividend-stocks/</link>
      <pubDate>Tue, 24 Nov 2026 09:05:00 GMT</pubDate>
    </item>
    <item>
      <title>Compare Today's Mortgage Refinance Rates</title>
      <guid>LT-AD-1</guid>
      <link>https://www.lendingtree.com/home/mortgage/rates/</link>
      <pubDate>Tue, 24 Nov 2026 09:06:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""
    parser = RSSFeedParser()
    records = parser.parse(
        cnn_with_ads,
        source_id="intl-cnn-world-rss",
        base_url="http://rss.cnn.com/rss/edition_world.rss",
        pin_to_base_domain=True,
    )
    assert len(records) == 1
    assert records[0].external_id == "CNN-1"
    assert records[0].url == "https://www.cnn.com/2026/11/24/europe/ukraine-missile/index.html"

    # Verify curl fallback for news.un.org when Fastly CDN rejects Python httpx
    class _FakeCompletedProc:
        returncode = 0
        stdout = b'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>UN News</title></channel></rss>'
        stderr = b""

    monkeypatch.setattr("war_alarm.collector.http_client.shutil.which", lambda _: "/usr/bin/curl")
    monkeypatch.setattr("war_alarm.collector.http_client.subprocess.run", lambda *a, **kw: _FakeCompletedProc())

    un_target = CollectorTarget(
        source_id="intl-un-peace-security-rss",
        url="https://news.un.org/feed/subscribe/en/news/topic/peace-and-security/feed/rss.xml",
    )
    fallback_payload = _try_curl_fallback_for_cdn_feed(
        un_target,
        request_headers={"User-Agent": "WarAlarm-Test"},
        timeout_sec=10.0,
        max_bytes=1024 * 1024,
    )
    assert fallback_payload is not None
    assert fallback_payload.status_code == 200
    assert b"<title>UN News</title>" in fallback_payload.content_bytes

    # Non-allowlisted hosts must never trigger curl fallback
    other_target = CollectorTarget(
        source_id="other-rss",
        url="https://example.org/rss.xml",
    )
    assert (
        _try_curl_fallback_for_cdn_feed(
            other_target,
            request_headers={"User-Agent": "WarAlarm-Test"},
            timeout_sec=10.0,
            max_bytes=1024 * 1024,
        )
        is None
    )
