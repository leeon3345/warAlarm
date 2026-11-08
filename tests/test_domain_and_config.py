"""Unit tests for configuration, UTC enforcement, deduplication keys, and domain models (T01)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from war_alarm.config import Settings
from war_alarm.domain.enums import (
    AssessmentAction,
    CollectionFailureType,
    SeverityLevel,
    VerificationStatus,
)
from war_alarm.domain.keys import (
    compute_alert_idempotency_key,
    compute_dedupe_key,
    ensure_utc,
    normalize_url,
)
from war_alarm.domain.models import (
    AlertOutboxItemInput,
    AssessmentDecision,
    FetchResult,
    RawRecordCandidate,
)


def test_settings_rejects_identical_primary_and_test_database() -> None:
    with pytest.raises(ValidationError, match="must not point to the same database name"):
        Settings(
            database_url="postgresql+psycopg://localhost:5432/war_alarm_test",
            test_database_url="postgresql+psycopg://localhost:5432/war_alarm_test",
        )


def test_settings_rejects_non_test_database_name_for_tests() -> None:
    with pytest.raises(ValidationError, match="must explicitly contain 'test'"):
        Settings(
            database_url="postgresql+psycopg://localhost:5432/war_alarm_prod",
            test_database_url="postgresql+psycopg://localhost:5432/war_alarm_staging",
        )


def test_settings_active_database_url_switches_by_environment() -> None:
    dev_cfg = Settings(environment="development")
    test_cfg = Settings(environment="testing")
    assert dev_cfg.active_database_url == dev_cfg.database_url
    assert test_cfg.active_database_url == test_cfg.test_database_url


def test_ensure_utc_rejects_naive_datetime_and_converts_offset_to_utc() -> None:
    naive = datetime(2026, 10, 29, 23, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware datetime"):
        ensure_utc(naive, field_name="published_at")

    kst = timezone(timedelta(hours=9))
    dt_kst = datetime(2026, 10, 29, 23, 0, 0, tzinfo=kst)
    dt_utc = ensure_utc(dt_kst, field_name="published_at")
    assert dt_utc is not None
    assert dt_utc.tzinfo == timezone.utc
    assert dt_utc.hour == 14


def test_normalize_url_strips_tracking_params_fragments_and_default_ports() -> None:
    url_a = "HTTPS://Example.Gov:443/alerts/notice/?utm_source=rss&b=2&a=1#section"
    url_b = "https://example.gov/alerts/notice?a=1&b=2&fbclid=xyz123"
    assert normalize_url(url_a) == "https://example.gov/alerts/notice?a=1&b=2"
    assert normalize_url(url_a) == normalize_url(url_b)


def test_dedupe_key_three_tier_priority() -> None:
    # Tier 1: external_id takes precedence even if URL or title changes
    k1 = compute_dedupe_key(
        source_id="mofa_kr",
        external_id="NOTICE-2026-001",
        url="https://0404.go.kr/post/1?v=1",
        title="Original Title",
    )
    k2 = compute_dedupe_key(
        source_id="mofa_kr",
        external_id="NOTICE-2026-001",
        url="https://0404.go.kr/post/1?v=2",
        title="Updated Title",
    )
    assert k1.startswith("ext:")
    assert k1 == k2

    # Tier 2: when external_id is absent, normalized URL is used
    u1 = compute_dedupe_key(
        source_id="mofa_kr",
        external_id=None,
        url="https://0404.go.kr/notice/100/?utm_medium=feed#top",
        title="Title A",
    )
    u2 = compute_dedupe_key(
        source_id="mofa_kr",
        external_id="",
        url="https://0404.go.kr:443/notice/100",
        title="Title B",
    )
    assert u1.startswith("url:")
    assert u1 == u2

    # Tier 3: fallback when both external_id and url are missing
    pub_time = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    f1 = compute_dedupe_key(
        source_id="civil_defense",
        external_id=None,
        url=None,
        title="  Safety   Advisory  ",
        published_at=pub_time,
        body_or_summary="Shelter notice",
    )
    f2 = compute_dedupe_key(
        source_id="civil_defense",
        external_id=None,
        url=None,
        title="safety advisory",
        published_at=pub_time,
        body_or_summary="Shelter notice",
    )
    assert f1.startswith("fbk:")
    assert f1 == f2


def test_raw_record_candidate_separates_three_utc_timestamps() -> None:
    kst = timezone(timedelta(hours=9))
    rec = RawRecordCandidate(
        source_id="reuters_world",
        external_id="item-1",
        url="https://example.com/news/1",
        title="Official travel advisory updated",
        published_at=datetime(2026, 10, 29, 20, 0, tzinfo=kst),
        observed_at=datetime(2026, 10, 29, 20, 5, tzinfo=kst),
        event_time=datetime(2026, 10, 29, 19, 30, tzinfo=kst),
    )
    assert rec.published_at == datetime(2026, 10, 29, 11, 0, tzinfo=timezone.utc)
    assert rec.observed_at == datetime(2026, 10, 29, 11, 5, tzinfo=timezone.utc)
    assert rec.event_time == datetime(2026, 10, 29, 10, 30, tzinfo=timezone.utc)
    assert rec.resolved_dedupe_key().startswith("ext:")


def test_fetch_result_prevents_disguising_failure_as_normal_empty_result() -> None:
    # Valid empty result
    empty_ok = FetchResult(ok=True, failure_type=CollectionFailureType.NONE, records=[])
    assert empty_ok.ok is True
    assert empty_ok.records == []

    # Invalid: ok=False with NONE failure_type
    with pytest.raises(ValidationError, match="must specify a non-NONE failure_type"):
        FetchResult(ok=False, failure_type=CollectionFailureType.NONE, records=[])

    # Invalid: ok=True with non-NONE failure_type
    with pytest.raises(ValidationError, match="must have failure_type=NONE"):
        FetchResult(ok=True, failure_type=CollectionFailureType.HTTP_5XX, records=[])


def test_alert_idempotency_key_is_deterministic_and_distinguishes_escalations() -> None:
    k_initial_1 = compute_alert_idempotency_key(
        incident_id=42,
        channel="telegram",
        action=AssessmentAction.URGENT_ALERT.value,
        policy_version="R001:v1",
        change_identifier="initial",
    )
    k_initial_2 = compute_alert_idempotency_key(
        incident_id=42,
        channel="telegram",
        action=AssessmentAction.URGENT_ALERT.value,
        policy_version="R001:v1",
        change_identifier="initial",
    )
    k_escalated = compute_alert_idempotency_key(
        incident_id=42,
        channel="telegram",
        action=AssessmentAction.URGENT_ALERT.value,
        policy_version="R001:v1",
        change_identifier="escalation:caution->critical",
    )
    assert k_initial_1 == k_initial_2
    assert k_initial_1 != k_escalated

    outbox_input = AlertOutboxItemInput(
        incident_id=42,
        channel="telegram",
        action=AssessmentAction.URGENT_ALERT,
        policy_version="R001:v1",
        change_identifier="initial",
    )
    assert outbox_input.resolved_idempotency_key() == k_initial_1

    decision = AssessmentDecision(
        incident_id=42,
        rule_id="R001",
        rule_version="v1",
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        severity=SeverityLevel.CRITICAL,
        action=AssessmentAction.URGENT_ALERT,
        decision_reason="Official evacuation order confirmed",
        matched_conditions={"is_official": True, "directive": "evacuate"},
    )
    assert decision.assessed_at.tzinfo == timezone.utc


# ===========================================================================
# B''-3: Event clustering thresholds are config-driven and kept in sync
# ===========================================================================
def test_b_double_prime_cluster_threshold_defaults_and_env_example_sync() -> None:
    """B''-3: cluster thresholds live in config/.env only, and both .env.example files agree.

    The title n-gram threshold was raised 0.40 -> 0.60 because the highest measured
    "different event" pair on tests/fixtures/yonhap_northkorea_83.xml scored 0.545
    (#77 tactical ballistic cluster warhead vs #58 cruise cluster warhead), while real
    follow-up merges are carried by the strong same-source signal (measured minimum
    "same event" Jaccard: 0.000). The near-miss log threshold stays at 0.25.
    """
    from pathlib import Path

    settings = Settings(war_alarm_database_url="postgresql+psycopg://u:p@localhost/war_alarm_test")
    assert settings.cluster_anchor_window_hours == 12
    assert settings.cluster_title_ngram_threshold == 0.60
    assert settings.cluster_near_miss_threshold == 0.25

    expected = {
        "WAR_ALARM_CLUSTER_ANCHOR_WINDOW_HOURS": "12",
        "WAR_ALARM_CLUSTER_TITLE_NGRAM_THRESHOLD": "0.60",
        "WAR_ALARM_CLUSTER_NEAR_MISS_THRESHOLD": "0.25",
    }
    repo_root = Path(__file__).resolve().parent.parent
    for rel in (".env.example", "deploy/.env.example"):
        text = (repo_root / rel).read_text(encoding="utf-8")
        declared = dict(
            line.split("=", 1)
            for line in text.splitlines()
            if line.startswith("WAR_ALARM_CLUSTER_") and "=" in line
        )
        for key, value in expected.items():
            assert declared.get(key) == value, f"{rel}: {key}={declared.get(key)!r}, expected {value!r}"
