"""Property-based invariant tests using Hypothesis (security redaction, AI overlay, linking, cache, text cleaning)."""

from __future__ import annotations

from datetime import timedelta
import string
from typing import Any

from hypothesis import given, settings, strategies as st
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.db.base import Base
from war_alarm.db.models import Source, SourceRecord
from war_alarm.db.repositories import create_incident_with_link, link_record_to_incident
from war_alarm.domain.enums import (
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SourceType,
)
from war_alarm.domain.keys import utc_now
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.classifier import (
    ArticleClassificationResult,
    apply_ai_classification,
    compute_classification_cache_key,
)
from war_alarm.pipeline.normalizer import (
    MAP_ELIGIBLE_INCIDENT_TYPES,
    clean_and_normalize_text,
    truncate_summary,
)

_TOKEN_ALPHABET = string.ascii_letters + string.digits + "_-"


@settings(max_examples=120, deadline=None)
@given(
    prefix=st.text(max_size=40),
    suffix=st.text(max_size=40),
    key_tail=st.text(alphabet=_TOKEN_ALPHABET, min_size=24, max_size=36),
    bot_digits=st.text(alphabet=string.digits, min_size=6, max_size=10),
    bot_secret=st.text(alphabet=_TOKEN_ALPHABET, min_size=16, max_size=24),
    pg_pass=st.text(
        alphabet=string.ascii_letters + string.digits,
        min_size=10,
        max_size=20,
    ),
)
def test_prop_sanitize_error_message_never_leaks_secrets(
    prefix: str,
    suffix: str,
    key_tail: str,
    bot_digits: str,
    bot_secret: str,
    pg_pass: str,
) -> None:
    """Arbitrary error wrappers must never retain API keys, bot tokens, or PG passwords."""
    fake_google_key = "".join(["AI", "za", key_tail])
    raw_msg = (
        f"{prefix} x-goog-api-key: {fake_google_key} "
        f"https://api.telegram.org/bot{bot_digits}:{bot_secret}/sendMessage "
        f"postgresql://waralarm:{pg_pass}@db.internal:5432/war_alarm {suffix}"
    )
    sanitized = sanitize_error_message(raw_msg, extra_secrets=[fake_google_key])
    assert sanitized is not None
    assert fake_google_key not in sanitized
    assert f"bot{bot_digits}:{bot_secret}" not in sanitized
    assert f":{pg_pass}@" not in sanitized


@settings(max_examples=180, deadline=None)
@given(
    cand_region=st.sampled_from([None, "서울", "순안", "백령도", "평택"]),
    cand_role=st.sampled_from([None, "occurred_at", "targeted", "affected", "mentioned", "none"]),
    cand_hard_excl=st.sampled_from([None, "digest_article", "historical_event", "non_security_lifestyle"]),
    ai_active=st.booleans(),
    ai_exclude=st.sampled_from(["historical_event", "human_interest_lifestyle", "opinion_commentary"]),
    ai_role=st.sampled_from(["occurred_at", "targeted", "affected", "mentioned", "none"]),
    ai_location=st.sampled_from([None, "", "순안", "서울", "Atlantis Unknown Base"]),
    ai_report_kind=st.sampled_from(["event", "reaction", "analysis", "other"]),
    ai_incident_type=st.sampled_from(["missile", "cyber_attack", "general_alert", "military_talks"]),
)
def test_prop_overlay_invariants_prevent_false_positive_promotion(
    cand_region: str | None,
    cand_role: str | None,
    cand_hard_excl: str | None,
    ai_active: bool,
    ai_exclude: str,
    ai_role: str,
    ai_location: str | None,
    ai_report_kind: str,
    ai_incident_type: str,
) -> None:
    """Invariants: inactive AI, hard deterministic skips, and ungrounded locations can never reach the map."""
    now = utc_now()
    is_digest = cand_hard_excl == "digest_article"
    is_hist = cand_hard_excl == "historical_event"
    is_life = cand_hard_excl == "non_security_lifestyle"
    base_type = "missile" if cand_hard_excl is None else "general_alert"
    base_report = "event" if cand_hard_excl is None else "other"

    candidate = NormalizedIncidentCandidate(
        record_id=101,
        source_id="kr-yonhap-nk-rss",
        title="[이 시각 헤드라인] 테스트" if is_digest else "테스트 안보 기사",
        content_text="테스트 안보 기사 본문",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
        incident_type=base_type,
        primary_region=cand_region if cand_hard_excl is None else None,
        regions=[cand_region] if (cand_region and cand_hard_excl is None) else [],
        location_role=cand_role if cand_hard_excl is None else "none",
        report_kind=base_report,
        is_digest=is_digest,
        map_eligible=False if cand_hard_excl else True,
        map_exclusion_reason=cand_hard_excl,
    )

    ai_result = ArticleClassificationResult(
        id=101,
        is_active_risk=ai_active,
        exclude_reason="none" if ai_active else ai_exclude,  # type: ignore[arg-type]
        report_kind=ai_report_kind,  # type: ignore[arg-type]
        risk_domain="war_geopolitics" if ai_active else "irrelevant",
        incident_type=ai_incident_type,
        theater="korea_peninsula",
        event_location=ai_location,
        location_role=ai_role,  # type: ignore[arg-type]
        severity_hint="high" if ai_active else "info",
    )

    out = apply_ai_classification(candidate, ai_result)

    if is_digest or is_hist or is_life:
        assert out.map_eligible is False

    if not ai_active:
        assert out.map_eligible is False

    # [P1] If candidate had non-active role and AI gave an unmapped non-empty location, must never map
    if (
        cand_role not in ("occurred_at", "targeted", "affected")
        and ai_location == "Atlantis Unknown Base"
    ):
        assert out.map_eligible is False

    # Universal post-condition for any mapped candidate
    if out.map_eligible:
        assert out.report_kind == "event"
        assert bool((out.primary_region or "").strip())
        assert out.location_role in ("occurred_at", "targeted", "affected")
        assert out.incident_type in MAP_ELIGIBLE_INCIDENT_TYPES


def _create_isolated_sqlite_session() -> tuple[Any, sessionmaker[Session]]:
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


@settings(max_examples=25, deadline=None)
@given(
    followup_title=st.text(alphabet=string.ascii_letters + "가나다라마바사 ", min_size=3, max_size=40),
    followup_region=st.sampled_from(["서울", "원산", "평양", "오산", None]),
    followup_role=st.sampled_from(["mentioned", "none"]),
)
def test_prop_link_record_never_demotes_eligible_incident(
    followup_title: str,
    followup_region: str | None,
    followup_role: str,
) -> None:
    """Mentioned-only or unlocated follow-up records can never demote an already eligible incident."""
    clean_followup = followup_title.strip() or "후속 언급 기사"
    now = utc_now()
    engine, factory = _create_isolated_sqlite_session()
    try:
        with factory() as session:
            src = Source(
                id="kr-yonhap-nk-rss",
                name="Yonhap NK",
                url="https://www.yna.co.kr/rss",
                source_type=SourceType.RSS,
                parser_type=ParserType.RSS_ATOM,
                poll_interval_seconds=180,
                is_enabled=True,
                is_official=False,
                created_at=now,
            )
            session.add(src)
            r1 = SourceRecord(
                source_id="kr-yonhap-nk-rss",
                external_id="P-1",
                title="북한 평양 순안 일대 탄도미사일 발사",
                published_at=now - timedelta(minutes=10),
                observed_at=now - timedelta(minutes=9),
                dedupe_key="prop-1",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
            )
            r2 = SourceRecord(
                source_id="kr-yonhap-nk-rss",
                external_id="P-2",
                title=clean_followup,
                published_at=now - timedelta(minutes=2),
                observed_at=now,
                dedupe_key="prop-2",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
            )
            session.add_all([r1, r2])
            session.flush()

            cand1 = NormalizedIncidentCandidate(
                record_id=r1.id,
                source_id="kr-yonhap-nk-rss",
                title=r1.title,
                content_text=r1.title,
                published_at=r1.published_at,
                observed_at=r1.observed_at,
                incident_type="missile",
                primary_region="순안",
                location_role="occurred_at",
                report_kind="event",
            )
            r1.normalized_payload = cand1.model_dump(mode="json")
            inc, _ = create_incident_with_link(
                session,
                candidate=cand1,
                link_reason="initial",
                source_record_id=r1.id,
                now=now,
            )
            assert inc.map_eligible is True

            cand2 = NormalizedIncidentCandidate(
                record_id=r2.id,
                source_id="kr-yonhap-nk-rss",
                title=clean_followup,
                content_text=clean_followup,
                published_at=r2.published_at,
                observed_at=r2.observed_at,
                incident_type="missile",
                primary_region=followup_region,
                location_role=followup_role,  # type: ignore[arg-type]
                report_kind="event",
            )
            r2.normalized_payload = cand2.model_dump(mode="json")
            link_record_to_incident(
                session,
                incident_id=inc.id,
                candidate=cand2,
                link_reason="similarity",
                source_record_id=r2.id,
                now=now,
            )
            assert inc.map_eligible is True
            assert inc.region == "순안"
    finally:
        engine.dispose()


@settings(max_examples=100, deadline=None)
@given(
    title=st.text(alphabet=string.ascii_letters + "가나다라 ", min_size=1, max_size=50),
    lead=st.text(alphabet=string.ascii_letters + "마바사아 ", max_size=80),
    spaces=st.sampled_from([" ", "   ", "\t", "\n"]),
)
def test_prop_cache_key_whitespace_invariance_and_version_isolation(
    title: str,
    lead: str,
    spaces: str,
) -> None:
    """Whitespace padding collapses identically while prompt_version isolates keys."""
    k1 = compute_classification_cache_key(prompt_version="t14-v1", title=title, lead=lead)
    k2 = compute_classification_cache_key(
        prompt_version="t14-v1",
        title=f"{spaces}{title}{spaces}",
        lead=f"{spaces}{lead}{spaces}",
    )
    k_other_ver = compute_classification_cache_key(prompt_version="t14-v2", title=title, lead=lead)
    assert k1 == k2
    assert len(k1) == 64
    assert k1 != k_other_ver


@settings(max_examples=100, deadline=None)
@given(
    raw_text=st.text(max_size=400),
    script_secret=st.text(alphabet=string.ascii_letters + string.digits, min_size=8, max_size=24),
    max_chars=st.integers(min_value=10, max_value=300),
)
def test_prop_text_cleaning_and_summary_bounds(
    raw_text: str,
    script_secret: str,
    max_chars: int,
) -> None:
    """Text sanitization never crashes, strips <script> blocks, and truncate_summary respects bounds."""
    cleaned = clean_and_normalize_text(raw_text)
    assert "\x00" not in cleaned
    assert "\u200b" not in cleaned

    with_script = f"안전뉴스 <script>alert('{script_secret}')</script> 본문 내용"
    cleaned_script = clean_and_normalize_text(with_script)
    assert script_secret not in cleaned_script

    truncated = truncate_summary(raw_text, max_chars=max_chars)
    assert len(truncated) <= max_chars
