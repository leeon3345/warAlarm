"""Offline tests for T14-2 direct httpx Gemini batch classifier, cache, 429 cooldown, and worker integration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.metrics import MetricsCollector
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Source, SourceRecord
from war_alarm.domain.enums import (
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SourceType,
)
from war_alarm.domain.keys import utc_now
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.classifier import (
    ArticleClassificationInput,
    ArticleClassificationResult,
    BaseArticleClassifier,
    ClassificationCache,
    ClassifierError,
    ClassifierTransientError,
    FallbackClassifierChain,
    GeminiArticleClassifier,
    apply_ai_classification,
    build_classifier_chain_from_settings,
    compute_classification_cache_key,
)
from war_alarm.pipeline.worker import RecordProcessingWorker


def _make_fake_google_key() -> str:
    """Dynamically assemble a synthetic Google-shaped key without storing raw literals in repo."""
    return "".join(["AI", "za", "Test", "Only", "Dummy", "Key", "0123456789", "AbCdEf"])


def _wrap_gemini_interaction(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "v1_mock_interaction_001",
        "status": "completed",
        "steps": [
            {
                "type": "model_output",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"results": results}, ensure_ascii=False),
                    }
                ],
            }
        ],
    }


def _make_item_payload(
    item_id: int,
    *,
    is_active_risk: bool = True,
    exclude_reason: str = "none",
    report_kind: str = "event",
    risk_domain: str = "war_geopolitics",
    incident_type: str = "missile",
    theater: str = "korea_peninsula",
    event_location: str = "",
    location_role: str = "none",
    severity_hint: str = "high",
    market_relevance: str = "medium",
    affected_sectors: list[str] | None = None,
    reason_ko: str = "테스트 분류 근거",
) -> dict[str, Any]:
    return {
        "id": item_id,
        "is_active_risk": is_active_risk,
        "exclude_reason": exclude_reason,
        "report_kind": report_kind,
        "risk_domain": risk_domain,
        "incident_type": incident_type,
        "theater": theater,
        "event_location": event_location,
        "location_role": location_role,
        "severity_hint": severity_hint,
        "market_relevance": market_relevance,
        "affected_sectors": affected_sectors if affected_sectors is not None else ["방위산업"],
        "reason_ko": reason_ko,
    }


@pytest.fixture
def sqlite_session_factory() -> sessionmaker[Session]:
    modified_cols: list[tuple[Any, Any]] = []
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
    try:
        yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig


def test_gemini_interactions_v1_wire_contract_and_header_auth() -> None:
    """Verify exact /v1/interactions endpoint, x-goog-api-key header, no ?key query, and response_format."""
    captured_requests: list[httpx.Request] = []
    captured_bodies: list[dict[str, Any]] = []
    fake_key = _make_fake_google_key()

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction(
                [
                    _make_item_payload(
                        101,
                        incident_type="missile",
                        event_location="순안",
                        location_role="occurred_at",
                    )
                ]
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        clf = GeminiArticleClassifier(
            api_key=fake_key,
            model="gemini-3.5-flash-lite",
            http_client=client,
        )
        assert fake_key not in repr(clf)

        out = clf.classify_batch(
            [
                ArticleClassificationInput(
                    id=101,
                    source_id="kr-yonhap-nk-rss",
                    published_at="2026-11-20T09:00:00+00:00",
                    title="북한, 평양 순안 일대서 동해상으로 탄도미사일 발사",
                    lead="합참은 오늘 오전 순안 일대에서 발사된 탄도미사일을 포착했다.",
                )
            ]
        )

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://generativelanguage.googleapis.com/v1/interactions"
    assert not req.url.query
    assert req.headers.get("x-goog-api-key") == fake_key

    body = captured_bodies[0]
    assert body["model"] == "gemini-3.5-flash-lite"
    assert body["store"] is False
    assert "temperature" not in body["generation_config"]
    assert "response_mime_type" not in body
    assert body["response_format"]["type"] == "text"
    assert body["response_format"]["mime_type"] == "application/json"
    assert "schema" in body["response_format"]

    assert 101 in out
    res = out[101]
    assert res.provider == "gemini"
    assert res.model == "gemini-3.5-flash-lite"
    assert res.event_location == "순안"
    assert res.location_role == "occurred_at"

    # Base URL with /v1beta resolves cleanly to /v1beta/interactions (no double /v1)
    assert (
        GeminiArticleClassifier(
            api_key=fake_key,
            base_url="https://generativelanguage.googleapis.com/v1beta",
        ).endpoint_url
        == "https://generativelanguage.googleapis.com/v1beta/interactions"
    )
    assert (
        GeminiArticleClassifier(
            api_key=fake_key,
            base_url="https://generativelanguage.googleapis.com/v1beta/interactions",
        ).endpoint_url
        == "https://generativelanguage.googleapis.com/v1beta/interactions"
    )


def test_micro_batching_dedupe_and_sha256_cache_across_restarts(tmp_path: Path) -> None:
    """25 items + duplicate text batch into 2 calls (15 + 10); repeat run hits disk cache with 0 calls."""
    fake_key = _make_fake_google_key()
    call_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        raw_input = body["input"]
        json_part = raw_input.split("\n", 1)[1]
        items = json.loads(json_part)
        call_sizes.append(len(items))
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction(
                [
                    _make_item_payload(
                        item["id"],
                        event_location="백령도",
                        location_role="occurred_at",
                    )
                    for item in items
                ]
            ),
        )

    now = utc_now()
    cache_dir = tmp_path / "llm_cache"
    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        llm_enabled=True,
        llm_providers=["gemini"],
        gemini_api_key=fake_key,
        llm_batch_size=15,
        llm_min_interval_sec=0.0,
        llm_cache_dir=cache_dir,
        llm_cache_ttl_days=7,
    )

    items = [
        ArticleClassificationInput(
            id=i + 1,
            source_id="kr-yonhap-nk-rss",
            title=f"테스트 속보 #{i + 1}",
            lead=f"서해 백령도 인근 상황 #{i + 1}",
        )
        for i in range(25)
    ]
    # Add an exact content duplicate of item #1 under id=999
    items.append(
        ArticleClassificationInput(
            id=999,
            source_id="kr-yonhap-nk-rss",
            title="테스트 속보 #1",
            lead="서해 백령도 인근 상황 #1",
        )
    )

    metrics = MetricsCollector()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        chain1 = build_classifier_chain_from_settings(
            settings,
            metrics=metrics,
            http_client=http_client,
        )
        assert chain1 is not None
        res1 = chain1.classify_batch(items, now=now)

        assert call_sizes == [15, 10]
        assert len(res1) == 26
        assert res1[999].event_location == "백령도"

        # Restart simulation: fresh chain instance pointing at the same cache directory -> 0 HTTP calls
        chain2 = build_classifier_chain_from_settings(
            settings,
            metrics=metrics,
            http_client=http_client,
        )
        assert chain2 is not None
        res2 = chain2.classify_batch(items, now=now + timedelta(hours=1))
        assert call_sizes == [15, 10]
        assert len(res2) == 26
        assert all(item.cached is True for item in res2.values())

    # Cache invalidation on prompt_version change
    key_v1 = compute_classification_cache_key(
        prompt_version="t14-v1",
        title="테스트 속보 #1",
        lead="서해 백령도 인근 상황 #1",
    )
    key_v2 = compute_classification_cache_key(
        prompt_version="t14-v2",
        title="테스트 속보 #1",
        lead="서해 백령도 인근 상황 #1",
    )
    assert key_v1 != key_v2
    cache_v2 = ClassificationCache(cache_dir, ttl_days=7)
    assert cache_v2.get(key_v2, item_id=1, now=now) is None

    prom_text = metrics.export_prometheus_bytes().decode("utf-8")
    assert "war_alarm_llm_requests_total" in prom_text
    assert 'outcome="cache_hit"' in prom_text


def test_apply_ai_classification_and_gazetteer_grounding() -> None:
    """Verify AI overlay drops non-risk/historical/mentioned and rejects unmapped LLM locations."""
    now = utc_now()

    # 1. Subtle historical article caught by AI -> ai_excluded_historical
    cand_hist = NormalizedIncidentCandidate(
        record_id=1,
        source_id="us-dod-releases-rss",
        title="Unresolved 1951 battlefield recovery report",
        content_text="Unresolved 1951 battlefield recovery near Pyongyang.",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        incident_type="missile",
        primary_region="평양",
        regions=["평양"],
        location_role="occurred_at",
    )
    ai_hist = ArticleClassificationResult(
        id=1,
        is_active_risk=False,
        exclude_reason="historical_event",
        report_kind="other",
        risk_domain="irrelevant",
        incident_type="general_alert",
        theater="korea_peninsula",
        reason_ko="과거 전쟁 유해 관련 기사",
    )
    out_hist = apply_ai_classification(cand_hist, ai_hist)
    assert out_hist.map_eligible is False
    assert out_hist.map_exclusion_reason == "ai_excluded_historical"
    assert out_hist.incident_type == "general_alert"
    assert out_hist.report_kind == "other"
    assert out_hist.primary_region is None

    # 2. Lifestyle article caught by AI -> ai_excluded_non_risk
    cand_life = NormalizedIncidentCandidate(
        record_id=2,
        source_id="kr-yonhap-nk-rss",
        title="원산 신축 휴양 시설 방문 보도",
        content_text="원산 방문 기사",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        incident_type="general_alert",
        primary_region="원산",
        regions=["원산"],
        location_role="occurred_at",
    )
    ai_life = ArticleClassificationResult(
        id=2,
        is_active_risk=False,
        exclude_reason="human_interest_lifestyle",
        report_kind="other",
        risk_domain="irrelevant",
        incident_type="general_alert",
        theater="korea_peninsula",
        reason_ko="비안보 생활·관광 홍보 기사",
    )
    out_life = apply_ai_classification(cand_life, ai_life)
    assert out_life.map_eligible is False
    assert out_life.map_exclusion_reason == "ai_excluded_non_risk"

    # 3. AI identifies background-mentioned region -> mentioned_only
    cand_mentioned = NormalizedIncidentCandidate(
        record_id=3,
        source_id="kr-yonhap-nk-rss",
        title="미상 발사체 발사",
        content_text="미상 발사체 발사…서울 포럼 언급",
        published_at=now - timedelta(minutes=30),
        observed_at=now,
        incident_type="missile",
        primary_region="서울",
        regions=["서울"],
        location_role="occurred_at",
    )
    ai_mentioned = ArticleClassificationResult(
        id=3,
        is_active_risk=True,
        exclude_reason="none",
        report_kind="event",
        risk_domain="war_geopolitics",
        incident_type="missile",
        theater="korea_peninsula",
        event_location="서울",
        location_role="mentioned",
        severity_hint="high",
    )
    out_mentioned = apply_ai_classification(cand_mentioned, ai_mentioned)
    assert out_mentioned.map_eligible is False
    assert out_mentioned.map_exclusion_reason == "mentioned_only"

    # 4. AI proposes valid Gazetteer location -> grounds cleanly to map_eligible=True
    cand_unloc = NormalizedIncidentCandidate(
        record_id=4,
        source_id="kr-yonhap-nk-rss",
        title="탄도미사일 발사 포착",
        content_text="탄도미사일 발사 포착",
        published_at=now - timedelta(minutes=20),
        observed_at=now,
        incident_type="missile",
        primary_region=None,
        regions=[],
        location_role="none",
    )
    ai_suna = ArticleClassificationResult(
        id=4,
        is_active_risk=True,
        exclude_reason="none",
        report_kind="event",
        risk_domain="war_geopolitics",
        incident_type="missile",
        theater="korea_peninsula",
        event_location="평양 순안",
        location_role="occurred_at",
        severity_hint="critical",
        reason_ko="평양 순안 일대 실제 미사일 발사",
    )
    out_suna = apply_ai_classification(cand_unloc, ai_suna)
    assert out_suna.primary_region == "순안"
    assert out_suna.map_eligible is True
    assert out_suna.map_exclusion_reason is None

    # 5. AI hallucinates unmapped place -> rejected by Gazetteer grounding -> location_unknown
    ai_hallucinated = ArticleClassificationResult(
        id=4,
        is_active_risk=True,
        exclude_reason="none",
        report_kind="event",
        risk_domain="war_geopolitics",
        incident_type="missile",
        theater="global",
        event_location="Atlantis Secret Base",
        location_role="occurred_at",
        severity_hint="high",
    )
    out_hallucinated = apply_ai_classification(cand_unloc, ai_hallucinated)
    assert out_hallucinated.primary_region is None
    assert out_hallucinated.map_eligible is False
    assert out_hallucinated.map_exclusion_reason == "location_unknown"

    # 6. [P1] Candidate has background-mentioned '서울' + AI proposes unmapped location -> must NOT plot Seoul
    cand_bg_seoul = NormalizedIncidentCandidate(
        record_id=5,
        source_id="kr-yonhap-nk-rss",
        title="미상 발사체 발사",
        content_text="미상 발사체 발사…서울 세미나 언급",
        published_at=now - timedelta(minutes=15),
        observed_at=now,
        incident_type="missile",
        primary_region="서울",
        regions=["서울"],
        location_role="mentioned",
    )
    out_bg_hall = apply_ai_classification(
        cand_bg_seoul,
        ai_hallucinated.model_copy(update={"id": 5}),
    )
    assert out_bg_hall.primary_region is None
    assert out_bg_hall.map_eligible is False
    assert out_bg_hall.map_exclusion_reason == "location_unknown"

    # 7. [P1] Candidate has background-mentioned '서울' + AI returns event_location=None -> keeps mentioned_only
    ai_no_loc = ArticleClassificationResult(
        id=5,
        is_active_risk=True,
        exclude_reason="none",
        report_kind="event",
        risk_domain="war_geopolitics",
        incident_type="missile",
        theater="korea_peninsula",
        event_location=None,
        location_role="occurred_at",
        severity_hint="high",
    )
    out_bg_none = apply_ai_classification(cand_bg_seoul, ai_no_loc)
    assert out_bg_none.location_role == "mentioned"
    assert out_bg_none.map_eligible is False
    assert out_bg_none.map_exclusion_reason == "mentioned_only"

    # 8. Active candidate location IS preserved when AI omits event_location
    cand_active_suna = NormalizedIncidentCandidate(
        record_id=6,
        source_id="kr-yonhap-nk-rss",
        title="북한, 평양 순안 일대서 탄도미사일 발사",
        content_text="평양 순안 일대 탄도미사일 발사",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
        incident_type="missile",
        primary_region="순안",
        regions=["순안"],
        location_role="occurred_at",
    )
    out_active_kept = apply_ai_classification(
        cand_active_suna,
        ai_no_loc.model_copy(update={"id": 6}),
    )
    assert out_active_kept.primary_region == "순안"
    assert out_active_kept.map_eligible is True
    assert out_active_kept.map_exclusion_reason is None


def test_http_429_cooldown_budget_partial_recovery_and_secret_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify 429 cooldown circuit breaker, failover, daily budget, partial JSON recovery, and key redaction."""
    fake_key = _make_fake_google_key()
    gemini_calls = 0

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gemini_calls
        gemini_calls += 1
        return httpx.Response(429, headers={"Retry-After": "120"}, text=f"quota exceeded {fake_key}")

    class _StubSecondaryProvider(BaseArticleClassifier):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "groq"

        @property
        def model_name(self) -> str:
            return "llama-fallback"

        def classify_batch(
            self,
            items: list[ArticleClassificationInput],
        ) -> dict[int, ArticleClassificationResult]:
            self.calls += 1
            return {
                item.id: ArticleClassificationResult(
                    id=item.id,
                    is_active_risk=True,
                    report_kind="event",
                    risk_domain="cyber_security",
                    incident_type="cyber_attack",
                    theater="both",
                    location_role="none",
                    provider=self.provider_name,
                    model=self.model_name,
                )
                for item in items
            }

    now = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    metrics = MetricsCollector()

    with httpx.Client(transport=httpx.MockTransport(rate_limit_handler)) as client:
        gemini = GeminiArticleClassifier(api_key=fake_key, http_client=client)
        secondary = _StubSecondaryProvider()
        chain = FallbackClassifierChain(
            [gemini, secondary],
            min_interval_sec=0.0,
            cooldown_sec=300,
            metrics=metrics,
        )

        batch = [ArticleClassificationInput(id=1, source_id="s1", title="사이버 공격 경보")]
        res1 = chain.classify_batch(batch, now=now)
        assert gemini_calls == 1
        assert secondary.calls == 1
        assert res1[1].provider == "groq"
        assert chain.is_in_cooldown("gemini", now=now + timedelta(seconds=60)) is True

        # Second call within cooldown window MUST NOT touch gemini at all
        res2 = chain.classify_batch(batch, now=now + timedelta(seconds=60))
        assert gemini_calls == 1
        assert secondary.calls == 2
        assert res2[1].provider == "groq"

        # After cooldown expires (> 300s), gemini is attempted again
        chain.classify_batch(batch, now=now + timedelta(seconds=301))
        assert gemini_calls == 2
        assert secondary.calls == 3

    # Daily budget gate
    budget_calls = 0

    def ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal budget_calls
        budget_calls += 1
        return httpx.Response(200, json=_wrap_gemini_interaction([_make_item_payload(1)]))

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as ok_client:
        gemini_budget = GeminiArticleClassifier(api_key=fake_key, http_client=ok_client)
        budget_chain = FallbackClassifierChain(
            [gemini_budget],
            max_daily_requests=1,
            min_interval_sec=0.0,
        )
        assert len(budget_chain.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="A")], now=now)) == 1
        assert budget_calls == 1
        assert budget_chain.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="B")], now=now + timedelta(minutes=1)) == {}
        assert budget_calls == 1
        # Resets on next UTC day
        assert len(budget_chain.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="C")], now=now + timedelta(days=1))) == 1
        assert budget_calls == 2

    # Partial item recovery + error redaction on 401
    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"invalid key x-goog-api-key={fake_key}")

    caplog.set_level(logging.WARNING)
    with httpx.Client(transport=httpx.MockTransport(auth_fail_handler)) as auth_client:
        gemini_err = GeminiArticleClassifier(api_key=fake_key, http_client=auth_client)
        with pytest.raises(ClassifierError) as exc_info:
            gemini_err.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="test")])
        assert fake_key not in exc_info.value.message
        assert "AIza" not in exc_info.value.message

        err_chain = FallbackClassifierChain([gemini_err], min_interval_sec=0.0)
        assert err_chain.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="test")]) == {}
    assert all(fake_key not in rec.getMessage() for rec in caplog.records)

    # Partial item validation inside batch: id=1 valid, id=2 bad schema, id=999 unrequested -> only id=1 kept
    def partial_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction(
                [
                    _make_item_payload(1, incident_type="missile", location_role="occurred_at", event_location="순안"),
                    {"id": "not-an-int", "is_active_risk": True},
                    _make_item_payload(999, incident_type="missile"),
                ]
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(partial_handler)) as partial_client:
        gemini_partial = GeminiArticleClassifier(api_key=fake_key, http_client=partial_client)
        parsed = gemini_partial.classify_batch(
            [
                ArticleClassificationInput(id=1, source_id="s1", title="순안 발사"),
                ArticleClassificationInput(id=2, source_id="s1", title="두번째 기사"),
            ]
        )
        assert list(parsed.keys()) == [1]

    # Timeout -> ClassifierTransientError -> fail-open empty dict
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout reaching upstream with {fake_key}", request=request)

    with httpx.Client(transport=httpx.MockTransport(timeout_handler)) as timeout_client:
        gemini_to = GeminiArticleClassifier(api_key=fake_key, http_client=timeout_client)
        with pytest.raises(ClassifierTransientError) as to_exc:
            gemini_to.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="test")])
        assert fake_key not in to_exc.value.message
        assert FallbackClassifierChain([gemini_to], min_interval_sec=0.0).classify_batch(
            [ArticleClassificationInput(id=1, source_id="s1", title="test")]
        ) == {}


def test_record_processing_worker_end_to_end_with_mock_gemini_chain(
    sqlite_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Verify 3-pass worker commits AI classification outside DB TX and skips hard-excluded items."""
    fake_key = _make_fake_google_key()
    now = utc_now()
    seen_ids_sent_to_llm: list[int] = []

    with sqlite_session_factory() as session:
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
        rec_live = SourceRecord(
            source_id="kr-yonhap-nk-rss",
            external_id="LIVE-1",
            url="https://www.yna.co.kr/view/LIVE1",
            title="북한 탄도미사일 발사 포착",
            body_or_summary="합참은 오늘 평양 순안 일대서 동해상으로 탄도미사일이 발사됐다고 밝혔다.",
            published_at=now - timedelta(minutes=15),
            observed_at=now,
            dedupe_key="worker-live-1",
            normalization_status=NormalizationStatus.PENDING,
            processing_status=RecordProcessingStatus.PENDING,
        )
        rec_digest = SourceRecord(
            source_id="kr-yonhap-nk-rss",
            external_id="DIGEST-1",
            url="https://www.yna.co.kr/view/DIGEST1",
            title="[이 시각 헤드라인] 주요 뉴스 모음",
            body_or_summary="오늘의 주요 기사 요약입니다.",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
            dedupe_key="worker-digest-1",
            normalization_status=NormalizationStatus.PENDING,
            processing_status=RecordProcessingStatus.PENDING,
        )
        rec_lifestyle = SourceRecord(
            source_id="kr-yonhap-nk-rss",
            external_id="LIFE-1",
            url="https://www.yna.co.kr/view/LIFE1",
            title="김정은 딸 김주애, 원산 마식령 스키장 방문",
            body_or_summary="북한 매체가 김주애 스키장 방문 사진을 공개했다.",
            published_at=now - timedelta(minutes=5),
            observed_at=now,
            dedupe_key="worker-life-1",
            normalization_status=NormalizationStatus.PENDING,
            processing_status=RecordProcessingStatus.PENDING,
        )
        session.add_all([rec_live, rec_digest, rec_lifestyle])
        session.commit()
        live_id = rec_live.id
        digest_id = rec_digest.id
        life_id = rec_lifestyle.id

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        items = json.loads(body["input"].split("\n", 1)[1])
        seen_ids_sent_to_llm.extend(int(item["id"]) for item in items)
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction(
                [
                    _make_item_payload(
                        item["id"],
                        is_active_risk=True,
                        report_kind="event",
                        risk_domain="war_geopolitics",
                        incident_type="missile",
                        theater="korea_peninsula",
                        event_location="순안",
                        location_role="occurred_at",
                        severity_hint="critical",
                        reason_ko="평양 순안 일대 실시간 미사일 발사",
                    )
                    for item in items
                ]
            ),
        )

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        heartbeat_enabled=False,
        llm_enabled=True,
        llm_providers=["gemini"],
        gemini_api_key=fake_key,
        llm_batch_size=15,
        llm_min_interval_sec=0.0,
        llm_cache_dir=tmp_path / "worker_cache",
    )
    metrics = MetricsCollector()

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        chain = build_classifier_chain_from_settings(settings, metrics=metrics, http_client=client)
        assert chain is not None
        worker = RecordProcessingWorker(
            sqlite_session_factory,
            settings=settings,
            classifier_chain=chain,
            metrics=metrics,
        )
        batch_result = worker.run_once(batch_size=10, now=now)

    assert batch_result.claimed_count == 3
    assert batch_result.processed_count == 3
    assert batch_result.failed_count == 0
    assert batch_result.retry_count == 0

    # Digest and deterministic lifestyle safety-net records MUST NOT burn free Gemini calls
    assert seen_ids_sent_to_llm == [live_id]

    with sqlite_session_factory() as session:
        live_row = session.get(SourceRecord, live_id)
        digest_row = session.get(SourceRecord, digest_id)
        life_row = session.get(SourceRecord, life_id)
        assert live_row is not None and digest_row is not None and life_row is not None

        assert live_row.processing_status == RecordProcessingStatus.PROCESSED
        assert live_row.normalized_payload is not None
        assert live_row.normalized_payload["map_eligible"] is True
        assert live_row.normalized_payload["primary_region"] == "순안"
        assert live_row.normalized_payload["risk_domain"] == "war_geopolitics"
        assert live_row.normalized_payload["theater"] == "korea_peninsula"
        assert live_row.normalized_payload["ai_classification"]["provider"] == "gemini"
        assert live_row.normalized_payload["ai_classification"]["model"] == "gemini-3.5-flash-lite"

        assert digest_row.normalized_payload is not None
        assert digest_row.normalized_payload["map_eligible"] is False
        assert digest_row.normalized_payload["map_exclusion_reason"] == "digest_article"

        assert life_row.normalized_payload is not None
        assert life_row.normalized_payload["map_eligible"] is False
        assert life_row.normalized_payload["map_exclusion_reason"] == "non_security_lifestyle"


def test_daily_budget_persists_across_chain_restarts_in_shared_state_dir(tmp_path: Path) -> None:
    """[P2] Per-host soft daily budget persists on disk across process/chain restarts."""
    fake_key = _make_fake_google_key()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        items = json.loads(body["input"].split("\n", 1)[1])
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction([_make_item_payload(items[0]["id"])]),
        )

    now = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
    state_dir = tmp_path / "shared_budget_cache"

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        chain_a = FallbackClassifierChain(
            [GeminiArticleClassifier(api_key=fake_key, http_client=client)],
            cache=ClassificationCache(state_dir, ttl_days=7),
            max_daily_requests=1,
            min_interval_sec=0.0,
        )
        res_a = chain_a.classify_batch(
            [ArticleClassificationInput(id=1, source_id="s1", title="사건 A")],
            now=now,
        )
        assert len(res_a) == 1
        assert calls == 1
        assert chain_a.daily_request_count("gemini", now=now) == 1

        # Fresh instance (simulates worker restart / sibling process sharing cache dir)
        chain_b = FallbackClassifierChain(
            [GeminiArticleClassifier(api_key=fake_key, http_client=client)],
            cache=ClassificationCache(state_dir, ttl_days=7),
            max_daily_requests=1,
            min_interval_sec=0.0,
        )
        assert chain_b.daily_request_count("gemini", now=now + timedelta(minutes=5)) == 1
        res_b = chain_b.classify_batch(
            [ArticleClassificationInput(id=2, source_id="s1", title="사건 B (신규 제목)")],
            now=now + timedelta(minutes=5),
        )
        assert res_b == {}
        assert calls == 1

        # Next UTC day resets persisted cap cleanly
        res_next_day = chain_b.classify_batch(
            [ArticleClassificationInput(id=3, source_id="s1", title="사건 C (익일)")],
            now=now + timedelta(days=1),
        )
        assert len(res_next_day) == 1
        assert calls == 2


def test_gemini_retries_503_and_read_timeout_with_model_fallback() -> None:
    """503 service_unavailable and ReadTimeout automatically retry with fallback models."""
    fake_key = _make_fake_google_key()
    models_attempted_503: list[str] = []
    sleeps_503: list[float] = []

    def handler_503(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        models_attempted_503.append(body["model"])
        if body["model"] == "gemini-3.5-flash-lite":
            return httpx.Response(
                503,
                headers={"Retry-After": "2"},
                json={
                    "error": {
                        "message": "gemini-3.5-flash-lite is currently experiencing high demand.",
                        "code": "service_unavailable",
                    }
                },
            )
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction([_make_item_payload(1, event_location="순안", location_role="occurred_at")]),
        )

    with httpx.Client(transport=httpx.MockTransport(handler_503)) as client:
        clf = GeminiArticleClassifier(
            api_key=fake_key,
            model="gemini-3.5-flash-lite",
            retry_backoff_sec=0.5,
            sleeper=sleeps_503.append,
            http_client=client,
        )
        out = clf.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="순안 미사일")])

    assert models_attempted_503 == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]
    assert sleeps_503 == [2.0]
    assert out[1].model == "gemini-3.6-flash"

    models_attempted_to: list[str] = []
    sleeps_to: list[float] = []

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        models_attempted_to.append(body["model"])
        if len(models_attempted_to) == 1:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction([_make_item_payload(2, event_location="동해", location_role="occurred_at")]),
        )

    with httpx.Client(transport=httpx.MockTransport(handler_timeout)) as client:
        clf_to = GeminiArticleClassifier(
            api_key=fake_key,
            model="gemini-3.5-flash-lite",
            retry_backoff_sec=0.5,
            sleeper=sleeps_to.append,
            http_client=client,
        )
        out_to = clf_to.classify_batch([ArticleClassificationInput(id=2, source_id="s1", title="동해 발사")])

    assert models_attempted_to == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]
    assert sleeps_to == [0.5]
    assert out_to[2].model == "gemini-3.6-flash"


def test_chain_splits_batch_on_transient_error_and_sets_short_cooldown() -> None:
    """Batch >= 4 splits in half on ClassifierTransientError; total failure activates short transient cooldown."""
    now = datetime(2026, 11, 21, 1, 0, 0, tzinfo=timezone.utc)

    class _SplitRecoveringProvider(BaseArticleClassifier):
        def __init__(self) -> None:
            self.call_sizes: list[int] = []

        @property
        def provider_name(self) -> str:
            return "gemini"

        @property
        def model_name(self) -> str:
            return "gemini-3.5-flash-lite"

        def classify_batch(
            self,
            items: list[ArticleClassificationInput],
        ) -> dict[int, ArticleClassificationResult]:
            self.call_sizes.append(len(items))
            if len(items) >= 4:
                raise ClassifierTransientError("simulated ReadTimeout on large batch", provider="gemini")
            return {
                item.id: ArticleClassificationResult(
                    id=item.id,
                    is_active_risk=True,
                    report_kind="event",
                    risk_domain="war_geopolitics",
                    incident_type="missile",
                    theater="korea_peninsula",
                    location_role="none",
                    provider=self.provider_name,
                    model=self.model_name,
                )
                for item in items
            }

    split_provider = _SplitRecoveringProvider()
    chain = FallbackClassifierChain(
        [split_provider],
        batch_size=4,
        min_interval_sec=0.0,
        transient_cooldown_sec=45,
    )
    items = [
        ArticleClassificationInput(id=i + 1, source_id="s1", title=f"미사일 테스트 #{i + 1}")
        for i in range(4)
    ]
    res = chain.classify_batch(items, now=now)
    assert split_provider.call_sizes == [4, 2, 2]
    assert set(res.keys()) == {1, 2, 3, 4}
    assert chain.is_in_cooldown("gemini", now=now + timedelta(seconds=1)) is False

    class _AlwaysTransientProvider(BaseArticleClassifier):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "gemini"

        @property
        def model_name(self) -> str:
            return "gemini-3.5-flash-lite"

        def classify_batch(
            self,
            items: list[ArticleClassificationInput],
        ) -> dict[int, ArticleClassificationResult]:
            self.calls += 1
            raise ClassifierTransientError("HTTP 503 service_unavailable", provider="gemini", status_code=503)

    failing = _AlwaysTransientProvider()
    cd_chain = FallbackClassifierChain(
        [failing],
        batch_size=4,
        min_interval_sec=0.0,
        cooldown_sec=300,
        transient_cooldown_sec=45,
    )
    assert cd_chain.classify_batch(items, now=now) == {}
    assert failing.calls == 3  # 1 full (4) + 2 halves (2, 2)
    assert cd_chain.is_in_cooldown("gemini", now=now + timedelta(seconds=10)) is True
    assert cd_chain.classify_batch(items, now=now + timedelta(seconds=10)) == {}
    assert failing.calls == 3  # skipped during short transient cooldown
    assert cd_chain.is_in_cooldown("gemini", now=now + timedelta(seconds=46)) is False


def test_gemini_prompt_explicitly_excludes_post_incident_prosecutions_and_disambiguates_published_at() -> None:
    """Prompt instructions must reject retrospective prosecution/trial articles even when published_at is today."""
    from war_alarm.pipeline.classifier.base import CLASSIFIER_PROMPT_VERSION
    from war_alarm.pipeline.classifier.gemini import GEMINI_CLASSIFIER_SYSTEM_INSTRUCTION

    assert CLASSIFIER_PROMPT_VERSION == "t15-v3"
    assert "post-incident follow-ups" in GEMINI_CLASSIFIER_SYSTEM_INSTRUCTION
    assert "published_at" in GEMINI_CLASSIFIER_SYSTEM_INSTRUCTION
    assert "기소" in GEMINI_CLASSIFIER_SYSTEM_INSTRUCTION
    assert "재판에 넘겨" in GEMINI_CLASSIFIER_SYSTEM_INSTRUCTION


def test_t18_per_model_429_failover_short_exponential_backoff_and_priority_quota_reserve(
    tmp_path: Path,
) -> None:
    """T18 Step 2: 429 on gemini-3.5-flash-lite with 17h Retry-After caps to short backoff (300s), fails over to gemini-3.6-flash, and reserves last 25% daily quota for Priority-1."""
    fake_key = _make_fake_google_key()
    now = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model_id = body["model"]
        seen_models.append(model_id)
        if model_id == "gemini-3.5-flash-lite":
            # Simulate operational 17-hour Retry-After header (62,346s) on primary model
            return httpx.Response(429, headers={"Retry-After": "62346"}, text="Resource has been exhausted")
        items = json.loads(body["input"].split("\n", 1)[1])
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction(
                [
                    _make_item_payload(
                        item["id"],
                        risk_domain="cyber_security",
                        incident_type="cyber_attack",
                        severity_hint="high",
                        reason_ko="삼성증권 해킹 8241명 개인정보 유출",
                    )
                    for item in items
                ]
            ),
        )

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        llm_enabled=True,
        llm_providers=["gemini"],
        gemini_api_key=fake_key,
        gemini_model="gemini-3.5-flash-lite",
        llm_min_interval_sec=0.0,
        llm_cooldown_sec=300,
        llm_max_daily_requests=4,
        llm_cache_dir=tmp_path / "t18_model_quota_cache",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        chain = build_classifier_chain_from_settings(settings, http_client=http_client)
        assert chain is not None

        # 1. Primary model 429s -> immediately fails over to gemini-3.6-flash in the same classify_batch call
        out1 = chain.classify_batch(
            [ArticleClassificationInput(id=1388, source_id="s1", title="[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출")],
            now=now,
            priority=1,
        )
        assert 1388 in out1
        assert out1[1388].model == "gemini-3.6-flash"
        assert seen_models == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]

        # 2. Primary model is in short 300s backoff (NOT 62,346s / 17 hours!), while overall chain is NOT in cooldown
        assert chain.is_in_cooldown("gemini:gemini-3.5-flash-lite", now=now + timedelta(seconds=60)) is True
        assert chain.is_in_cooldown("gemini:gemini-3.5-flash-lite", now=now + timedelta(seconds=301)) is False
        assert chain.is_in_cooldown("gemini:gemini-3.6-flash", now=now + timedelta(seconds=60)) is False
        assert chain.is_in_cooldown("gemini", now=now + timedelta(seconds=60)) is False

        # 3. Priority-2 quota reserve test: with max_daily_requests=4 and 25% reserve, Priority-2 cap is 3 requests per model
        # Put other models into 429 except gemini-3.6-flash (which already used 1 request)
        chain.classify_batch(
            [ArticleClassificationInput(id=2, source_id="s1", title="사이버 침해 #2")],
            now=now + timedelta(seconds=10),
            priority=2,
        )
        chain.classify_batch(
            [ArticleClassificationInput(id=3, source_id="s1", title="사이버 침해 #3")],
            now=now + timedelta(seconds=20),
            priority=2,
        )
        assert chain.daily_request_count("gemini:gemini-3.6-flash", now=now) == 3

        # 4th request on gemini-3.6-flash with priority=2 reaches the 75% low-priority cap (3/4), so it is reserved for Priority-1
        # while a Priority-1 request CAN use the reserved 4th slot on gemini-3.6-flash!
        for other_model in ("gemini-3.1-flash-lite", "gemini-2.5-flash"):
            chain._cooldown_until[f"gemini:{other_model}"] = now + timedelta(seconds=300)

        p2_blocked = chain.classify_batch(
            [ArticleClassificationInput(id=4, source_id="s1", title="저우선순위 일반 주의보 #4")],
            now=now + timedelta(seconds=30),
            priority=2,
        )
        assert p2_blocked == {}
        assert chain.daily_request_count("gemini:gemini-3.6-flash", now=now) == 3

        p1_allowed = chain.classify_batch(
            [ArticleClassificationInput(id=5, source_id="s1", title="고우선순위 긴급 경보 #5")],
            now=now + timedelta(seconds=35),
            priority=1,
        )
        assert 5 in p1_allowed
        assert chain.daily_request_count("gemini:gemini-3.6-flash", now=now) == 4


def test_t18_unverified_ai_fallback_cap_and_backfill_cli(
    sqlite_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """T18 Step 2: When LLM fails open (all 429), single-source non-official record gets needs_ai_review=True and CAUTION cap, then backfill-ai upgrades it once LLM recovers."""
    from war_alarm.cli import backfill_ai_incidents
    from war_alarm.domain.enums import AssessmentAction, SeverityLevel, VerificationStatus
    from war_alarm.engine.evaluator import RuleEvaluator

    fake_key = _make_fake_google_key()
    now = utc_now()
    llm_available = False

    def handler(request: httpx.Request) -> httpx.Response:
        if not llm_available:
            return httpx.Response(429, headers={"Retry-After": "120"}, text="quota exhausted")
        body = json.loads(request.content.decode("utf-8"))
        items = json.loads(body["input"].split("\n", 1)[1])
        return httpx.Response(
            200,
            json=_wrap_gemini_interaction(
                [
                    _make_item_payload(
                        item["id"],
                        is_active_risk=True,
                        report_kind="event",
                        risk_domain="cyber_security",
                        incident_type="cyber_attack",
                        theater="korea_peninsula",
                        severity_hint="high",
                        reason_ko="삼성증권 8241명 해킹 유출 확인",
                    )
                    for item in items
                ]
            ),
        )

    with sqlite_session_factory() as session:
        press_src = Source(
            id="kr-yonhap-economy-rss",
            name="연합뉴스 경제",
            url="https://www.yna.co.kr/rss/economy.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        official_src = Source(
            id="kr-jcs-official-rss",
            name="합동참모본부",
            url="https://www.jcs.mil.kr/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        rec_press = SourceRecord(
            source_id="kr-yonhap-economy-rss",
            external_id="T18-PRESS-1",
            url="https://www.yna.co.kr/view/T18PRESS1",
            title="[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출",
            body_or_summary="삼성증권 서버 해킹으로 8241명의 개인정보가 유출됐다.",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
            dedupe_key="t18-press-1",
            normalization_status=NormalizationStatus.PENDING,
            processing_status=RecordProcessingStatus.PENDING,
        )
        rec_gossip = SourceRecord(
            source_id="kr-yonhap-economy-rss",
            external_id="T18-GOSSIP-1",
            url="https://www.yna.co.kr/view/T18GOSSIP1",
            title="맥컬리 컬킨 할리우드 배우 근황 공개",
            body_or_summary="배우 맥컬리 컬킨이 가족 화보와 근황을 공개했다.",
            published_at=now - timedelta(minutes=8),
            observed_at=now,
            dedupe_key="t18-gossip-1",
            normalization_status=NormalizationStatus.PENDING,
            processing_status=RecordProcessingStatus.PENDING,
        )
        session.add_all([press_src, official_src, rec_press, rec_gossip])
        session.commit()
        press_id = rec_press.id

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        heartbeat_enabled=False,
        llm_enabled=True,
        llm_providers=["gemini"],
        gemini_api_key=fake_key,
        llm_min_interval_sec=0.0,
        llm_cache_dir=tmp_path / "t18_fallback_cache",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        chain = build_classifier_chain_from_settings(settings, http_client=client)
        assert chain is not None
        worker = RecordProcessingWorker(
            sqlite_session_factory,
            settings=settings,
            classifier_chain=chain,
        )
        worker.run_once(batch_size=10, now=now)

    # 1. During LLM 429 outage, single-source press Priority-1 record is marked needs_ai_review=True
    with sqlite_session_factory() as session:
        row = session.get(SourceRecord, press_id)
        db_press_src = session.get(Source, "kr-yonhap-economy-rss")
        db_official_src = session.get(Source, "kr-jcs-official-rss")
        assert row is not None and row.normalized_payload is not None
        assert db_press_src is not None and db_official_src is not None
        assert row.normalized_payload.get("ai_classification") is None
        assert row.normalized_payload.get("needs_ai_review") is True

        cand = NormalizedIncidentCandidate.model_validate(row.normalized_payload)
        evaluator = RuleEvaluator()
        # Single non-official press record with needs_ai_review=True is capped to CAUTION
        dec_single = evaluator.evaluate(
            1,
            [cand],
            {"kr-yonhap-economy-rss": db_press_src},
            now=now,
        )
        assert dec_single.severity == SeverityLevel.CAUTION
        assert dec_single.action == AssessmentAction.LOG_ONLY
        assert dec_single.matched_conditions["needs_ai_review"] is True
        assert dec_single.matched_conditions["unverified_rule_fallback_capped_from"] == "high"

        # Official source (합참/기상청/행안부) is NOT capped even when ai_classification is None
        cand_official = cand.model_copy(update={"source_id": "kr-jcs-official-rss", "is_official": True})
        dec_official = evaluator.evaluate(
            2,
            [cand_official],
            {"kr-jcs-official-rss": db_official_src},
            now=now,
        )
        assert dec_official.verification_status == VerificationStatus.OFFICIAL_CONFIRMED
        assert dec_official.severity == SeverityLevel.HIGH
        assert dec_official.action == AssessmentAction.STANDARD_ALERT
        assert dec_official.matched_conditions["needs_ai_review"] is False

    # 2. Now LLM recovers -> `backfill-ai` dry-run inspects, then `--apply` backfills Priority-1 record while skipping gossip
    llm_available = True
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fresh_chain = build_classifier_chain_from_settings(settings, http_client=client)
        assert fresh_chain is not None
        with sqlite_session_factory() as session:
            dry_stats = backfill_ai_incidents(session, hours=168, limit=50, apply=False)
            assert dry_stats["unverified_records"] == 2
            assert dry_stats["skipped_prefilter"] == 1  # Macaulay Culkin skipped by 1st-stage pre-filter
            assert dry_stats["priority_1_candidates"] == 1
            assert dry_stats["ai_classified"] == 0

            apply_stats = backfill_ai_incidents(
                session,
                hours=168,
                limit=50,
                apply=True,
                classifier_chain=fresh_chain,
            )
            session.commit()
            assert apply_stats["ai_classified"] == 1

        with sqlite_session_factory() as session:
            row_after = session.get(SourceRecord, press_id)
            assert row_after is not None and row_after.normalized_payload is not None
            assert row_after.normalized_payload["ai_classification"]["incident_type"] == "cyber_attack"
            assert row_after.normalized_payload["needs_ai_review"] is False


def test_gemini_classifier_falls_back_to_v1beta_generate_content_on_interactions_403() -> None:
    """When `/v1/interactions` returns HTTP 403 policy rejection, classifier seamlessly falls back to `:generateContent`."""
    fake_key = _make_fake_google_key()
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "/v1/interactions" in str(request.url):
            return httpx.Response(
                403,
                text="Request to POST /v1/interactions on generativelanguage.googleapis.com not allowed by policy",
            )
        assert ":generateContent" in str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        assert "contents" in body and "generationConfig" in body
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "results": [
                                                _make_item_payload(
                                                    1,
                                                    incident_type="cyber_attack",
                                                    risk_domain="cyber_security",
                                                    severity_hint="high",
                                                )
                                            ]
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        clf = GeminiArticleClassifier(api_key=fake_key, http_client=client)
        res = clf.classify_batch([ArticleClassificationInput(id=1, source_id="s1", title="삼성증권 해킹 8241명 유출")])
        assert 1 in res
        assert res[1].incident_type == "cyber_attack"
        assert res[1].severity_hint == "high"
        assert len(seen_urls) == 2
        assert seen_urls[0].endswith("/v1/interactions")
        assert ":generateContent" in seen_urls[1]

