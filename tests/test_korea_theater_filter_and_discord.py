"""Tests for Korea Theater Filter, 250-char summary truncation, and Discord notification enrichment.

All tests run fully offline with in-memory SQLite fixtures (no network dependencies, no live PostgreSQL).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.db.base import Base
from war_alarm.db.models import AlertOutbox, Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.repositories import (
    create_incident_with_link,
    ensure_source_state,
    record_assessment_and_enqueue_alerts,
)
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    ParserType,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.models import AlertOutboxItemInput, AssessmentDecision
from war_alarm.engine.evaluator import RuleEvaluator, compute_escalation_identifier
from war_alarm.engine.rules import (
    KOREA_THEATER_ENTITIES,
    OUT_OF_THEATER_REASON,
    evaluate_record_severity,
    has_korea_theater_context,
)
from war_alarm.engine.service import _resolve_first_article_url
from war_alarm.notifier.base import AlertMessage, ClaimedOutboxContext
from war_alarm.notifier.webhook_adapter import DiscordWebhookAdapter
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.normalizer import SUMMARY_MAX_CHARS, RecordNormalizer, truncate_summary

NOW = datetime(2026, 11, 6, 23, 0, tzinfo=timezone.utc)


@pytest.fixture()
def sqlite_session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def _make_candidate(
    *,
    record_id: int = 1,
    source_id: str = "intl-foxnews-politics-rss",
    title: str = "Test Title",
    summary: str | None = None,
    content_text: str | None = None,
    url: str | None = "https://example.com/article/1",
    is_official: bool = False,
    incident_type: str = "missile",
    regions: list[str] | None = None,
    keywords: list[str] | None = None,
) -> NormalizedIncidentCandidate:
    ct = content_text or (f"{title}\n\n{summary}" if summary else title)
    return NormalizedIncidentCandidate(
        record_id=record_id,
        source_id=source_id,
        title=title,
        summary=summary,
        content_text=ct,
        published_at=NOW - timedelta(minutes=10),
        observed_at=NOW,
        event_time=NOW - timedelta(minutes=10),
        url=url,
        normalized_url=url,
        is_official=is_official,
        incident_type=incident_type,
        primary_region=regions[0] if regions else None,
        regions=regions or [],
        keywords=keywords or ["missile"],
        normalized_at=NOW,
    )


# ---------------------------------------------------------------------------
# 1. Korea Theater Filter Tests
# ---------------------------------------------------------------------------
def test_fetterman_israel_missile_aid_downgraded_to_info_and_log_only() -> None:
    """Non-Korea foreign news with crisis keywords ('missile') must downgrade to INFO and LOG_ONLY."""
    headline = "Sen. Fetterman defends Israel missile aid in fiery speech"
    body = (
        "Sen. John Fetterman pushed back against critics of defensive military aid packages "
        "and missile interceptor funding for Middle East allies on Capitol Hill."
    )
    content_text = f"{headline}\n\n{body}"

    # Verify context detection
    assert not has_korea_theater_context(content_text)

    # 1. Direct severity evaluation: foreign wire without Korea entities -> INFO with explicit reason
    sev, terms, reason = evaluate_record_severity(
        content_text,
        base_incident_type="missile",
        source_id="intl-foxnews-politics-rss",
    )
    assert sev == SeverityLevel.INFO
    assert OUT_OF_THEATER_REASON in reason

    # 2. RuleEvaluator: must result in LOG_ONLY (no notifications dispatched)
    cand = _make_candidate(
        record_id=1,
        source_id="intl-foxnews-politics-rss",
        title=headline,
        summary=body,
        content_text=content_text,
        url="https://foxnews.com/politics/fetterman-missile-aid",
        is_official=False,
        incident_type="missile",
        regions=[],
    )

    evaluator = RuleEvaluator()
    decision = evaluator.evaluate(incident_id=101, records=[cand], sources={})

    assert decision.severity == SeverityLevel.INFO
    assert decision.action == AssessmentAction.LOG_ONLY
    assert OUT_OF_THEATER_REASON in decision.decision_reason

    # Escalation token must be None -> completely blocks alert outbox enqueueing
    escalation_token = compute_escalation_identifier(None, None, None, decision)
    assert escalation_token is None


def test_ukraine_drone_strike_out_of_theater_downgraded_to_info() -> None:
    """Ukraine drone strike wire must be quarantined to INFO due to lack of Korea theater entities."""
    text = "Air raid siren sounds across Kyiv following massive drone attack on energy infrastructure"
    assert not has_korea_theater_context(text)

    sev, terms, reason = evaluate_record_severity(
        text,
        base_incident_type="air_raid",
        source_id="intl-bbc-asia-rss",
    )
    assert sev == SeverityLevel.INFO
    assert OUT_OF_THEATER_REASON in reason


def test_dprk_missile_launch_triggers_critical_and_urgent_alert() -> None:
    """Actual North Korean missile provocation must preserve CRITICAL and trigger URGENT_ALERT."""
    headline = "USFK Statement on DPRK Missile Launch"
    body = (
        "United States Forces Korea released an official statement condemning the recent "
        "DPRK ballistic missile launch toward the East Sea."
    )
    content_text = f"{headline}\n\n{body}"

    # Verify Korea context detected (dprk, usfk, east sea)
    assert has_korea_theater_context(content_text)

    # 1. Severity evaluation: must preserve CRITICAL
    sev, terms, reason = evaluate_record_severity(
        content_text,
        base_incident_type="missile",
        source_id="us-indopacom-news-rss",
    )
    assert sev == SeverityLevel.CRITICAL
    assert any("missile" in t for t in terms)

    # 2. RuleEvaluator with verified official source -> URGENT_ALERT (R001)
    cand = _make_candidate(
        record_id=2,
        source_id="us-indopacom-news-rss",
        title=headline,
        summary=body,
        content_text=content_text,
        url="https://www.pacom.mil/news/dprk-missile-launch",
        is_official=True,
        incident_type="missile",
        regions=[],
        keywords=["ballistic missile", "missile launch"],
    )

    sources = {"us-indopacom-news-rss": SimpleNamespace(is_official=True)}
    evaluator = RuleEvaluator()
    decision = evaluator.evaluate(incident_id=202, records=[cand], sources=sources)

    assert decision.verification_status == VerificationStatus.OFFICIAL_CONFIRMED
    assert decision.severity == SeverityLevel.CRITICAL
    assert decision.action == AssessmentAction.URGENT_ALERT
    assert decision.rule_id == "R001"

    # Escalation token must generate initial alert dispatch
    escalation_token = compute_escalation_identifier(None, None, None, decision)
    assert escalation_token == "initial"


def test_korea_theater_entities_exhaustive_membership() -> None:
    """Ensure key theater entity variants are present in KOREA_THEATER_ENTITIES."""
    for entity in ("dprk", "rok", "usfk", "camp humphreys", "osan", "dmz", "kim jong", "북한", "주한미군"):
        assert entity in KOREA_THEATER_ENTITIES


# ---------------------------------------------------------------------------
# 2. Summary Truncation (250 chars) Tests
# ---------------------------------------------------------------------------
def test_summary_truncation_2000_char_body_truncated_safely() -> None:
    """2000-character description must be truncated to <= 250 characters with ellipsis."""
    sentence = "North Korea conducted another military test near the frontier line on Friday morning. "
    long_body = sentence * 30  # ~2,600 characters
    assert len(long_body) > 2000

    truncated = truncate_summary(long_body)
    assert len(truncated) <= SUMMARY_MAX_CHARS
    assert truncated.endswith("...")
    # Cut must preserve complete sentence or word boundary
    assert not truncated.endswith(" ...")


def test_short_summary_not_truncated() -> None:
    """Summaries already within 250 characters must not be modified or get ellipsis."""
    short_text = "USFK conducted defensive readiness drill at Osan Air Base."
    result = truncate_summary(short_text)
    assert result == short_text
    assert not result.endswith("...")


def test_normalizer_applies_summary_truncation_while_preserving_full_content_text() -> None:
    """RecordNormalizer must truncate summary to <=250 chars while preserving full body in content_text."""
    raw_record = SimpleNamespace(
        id=99,
        source_id="intl-foxnews-world-rss",
        title="Breaking Defense Update",
        body_or_summary="Defense officials detailed new strategic postures. " * 30,  # ~1,500 chars
        url="https://foxnews.com/world/update-99",
        published_at=NOW,
        observed_at=NOW,
        event_time=None,
    )

    cand = RecordNormalizer().normalize(raw_record, now=NOW)
    assert cand.summary is not None
    assert len(cand.summary) <= SUMMARY_MAX_CHARS
    assert cand.summary.endswith("...")
    # Full text must remain intact in content_text for keyword & region matching
    assert len(cand.content_text) > 1000


# ---------------------------------------------------------------------------
# 3. Discord Webhook Payload & Outbox Context Tests
# ---------------------------------------------------------------------------
def test_discord_webhook_payload_builds_url_description_and_reason_fields() -> None:
    """DiscordWebhookAdapter must embed title url, summary description, and decision reason field."""
    msg = AlertMessage(
        outbox_id=10,
        incident_id=55,
        channel="discord",
        idempotency_key="outbox-55-initial",
        title="USFK Statement on DPRK Missile Launch",
        severity="critical",
        verification="official_confirmed",
        action="urgent_alert",
        region="경기",
        change_identifier="initial",
        decision_reason="[R001] Official confirmed critical crisis: urgent alert dispatched.",
        url="https://www.pacom.mil/news/article-12345",
        summary="USFK officially condemned the recent ballistic missile launch conducted by DPRK...",
    )

    adapter = DiscordWebhookAdapter(webhook_url="https://discord.com/api/webhooks/999/dummy_token")
    payload = adapter._build_payload(msg)

    assert "embeds" in payload
    assert len(payload["embeds"]) == 1
    embed = payload["embeds"][0]

    # 1. Title click navigates to original article URL
    assert embed.get("url") == "https://www.pacom.mil/news/article-12345"

    # 2. Embed body displays clean 250-char summary
    assert embed.get("description") == msg.summary

    # 3. Decision reason placed prominently as non-inline field
    fields = embed.get("fields", [])
    reason_fields = [f for f in fields if f.get("name") == "판정 근거"]
    assert len(reason_fields) == 1
    assert reason_fields[0]["value"] == msg.decision_reason
    assert reason_fields[0]["inline"] is False


def test_alert_message_from_outbox_context_maps_url_and_summary() -> None:
    """AlertMessage.from_outbox_context must extract url and summary from payload dictionary."""
    ctx = ClaimedOutboxContext(
        outbox_id=77,
        incident_id=88,
        channel="discord",
        idempotency_key="key-88",
        claim_generation=1,
        locked_until=NOW + timedelta(minutes=1),
        attempt_count=0,
        payload={
            "incident_id": 88,
            "title": "Osan Air Base Readiness Exercise",
            "severity": "caution",
            "verification": "single_source",
            "action": "standard_alert",
            "region": "경기",
            "change_identifier": "initial",
            "decision_reason": "[R003] Official notice: standard alert.",
            "url": "https://www.osan.af.mil/News/1",
            "summary": "Brief 2-line summary text...",
        },
    )

    msg = AlertMessage.from_outbox_context(ctx)
    assert msg.url == "https://www.osan.af.mil/News/1"
    assert msg.summary == "Brief 2-line summary text..."
    assert msg.decision_reason == "[R003] Official notice: standard alert."


def test_resolve_first_article_url_orders_by_earliest_link(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """_resolve_first_article_url must return the URL of the earliest linked source article."""
    with sqlite_session_factory() as session:
        src = Source(
            id="src-1",
            name="Test Source",
            url="https://feed.test/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=180,
            is_enabled=True,
        )
        session.add(src)
        ensure_source_state(session, "src-1")

        rec1 = SourceRecord(
            id=101,
            source_id="src-1",
            dedupe_key="fp-101",
            url="https://news.example.com/original-article-1",
            title="First Article",
            observed_at=NOW,
        )
        rec2 = SourceRecord(
            id=102,
            source_id="src-1",
            dedupe_key="fp-102",
            url="https://news.example.com/later-article-2",
            title="Second Article",
            observed_at=NOW,
        )
        session.add_all([rec1, rec2])

        inc = Incident(
            id=1,
            representative_title="Merged Crisis Event",
            incident_type="missile",
            first_observed_at=NOW,
            last_observed_at=NOW,
            status=IncidentStatus.ACTIVE,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(inc)
        session.flush()

        link1 = IncidentSource(
            id=1,
            incident_id=inc.id,
            source_record_id=rec1.id,
            link_reason="Initial event report",
            linked_at=NOW - timedelta(minutes=5),
        )
        link2 = IncidentSource(
            id=2,
            incident_id=inc.id,
            source_record_id=rec2.id,
            link_reason="Corroborating wire",
            linked_at=NOW,
        )
        session.add_all([link1, link2])
        inc.source_links.extend([link1, link2])
        session.flush()

        resolved_url = _resolve_first_article_url(inc, fallback="https://fallback.com")
        assert resolved_url == "https://news.example.com/original-article-1"
