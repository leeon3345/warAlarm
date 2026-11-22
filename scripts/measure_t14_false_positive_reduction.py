#!/usr/bin/env python3
"""Offline benchmark measuring T14 false-positive reduction, 4-domain accuracy, and true-positive recall (T14-5).

Evaluates:
  1. 16-case adversarial & 4-domain curated benchmark across 3 stages:
     - `pre_t14_baseline`: keyword/region matching before T14 historical/lifestyle filters, `location_role`, and AI
     - `t14_deterministic`: T14 deterministic safety nets + 4-domain taxonomy (`WAR_ALARM_LLM_ENABLED=false`)
     - `t14_hybrid_gemini`: T14 deterministic + Gemini Interactions API batch classifier (offline MockTransport)
  2. Real 83-article offline corpus (`tests/fixtures/yonhap_northkorea_83.xml`):
     - Compares `pre_t14_baseline` vs `t14_deterministic` map eligibility and exclusion breakdown.

Usage:
    PYTHONPATH=src .venv/bin/python scripts/measure_t14_false_positive_reduction.py
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import xml.etree.ElementTree as ET

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

import sys  # noqa: E402

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from war_alarm.domain.enums import SeverityLevel  # noqa: E402
from war_alarm.engine.evaluator import RuleEvaluator  # noqa: E402
from war_alarm.engine.rules import (  # noqa: E402
    _evaluate_keyword_severity,
    has_korea_theater_context,
    is_theater_filter_applicable,
)
from war_alarm.pipeline.base import NormalizedIncidentCandidate  # noqa: E402
from war_alarm.pipeline.classifier import (  # noqa: E402
    ArticleClassificationInput,
    FallbackClassifierChain,
    GeminiArticleClassifier,
    apply_ai_classification,
    should_classify_candidate,
)
from war_alarm.pipeline.normalizer import (  # noqa: E402
    RecordNormalizer,
    classify_report_kind,
    evaluate_map_eligibility,
    is_digest_article,
    strip_dateline,
)
importlib.import_module("war_alarm.api.app")
from war_alarm.web.router import classify_risk_domain  # noqa: E402

DEFAULT_OUTPUT_PATH = REPO_ROOT / "scripts" / "output" / "t14_false_positive_benchmark.json"
YONHAP_FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "yonhap_northkorea_83.xml"

_CATALOG_KEY_TO_DOMAIN: dict[str, str] = {
    "war_military": "war_geopolitics",
    "civil_defense": "war_geopolitics",
    "diplomatic_general": "irrelevant",
    "cyber_hacking": "cyber_security",
    "financial_sanctions": "finance_macro",
    "disease_health": "disease_health",
}


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: int
    category: str  # "false_positive_trap" | "true_positive_crisis" | "expanded_domain_indicator"
    source_id: str
    is_official: bool
    config_json: dict[str, Any] | None
    title: str
    body: str
    expected_map_eligible: bool
    expected_region: str | None
    expected_domain: str
    mock_ai_response: dict[str, Any]


def build_benchmark_cases() -> list[BenchmarkCase]:
    """Build the deterministic 16-case adversarial and 4-domain evaluation suite."""
    return [
        # --- 6 Adversarial False-Positive Traps ---
        BenchmarkCase(
            case_id=1,
            category="false_positive_trap",
            source_id="us-dod-releases-rss",
            is_official=True,
            config_json=None,
            title="1951년 평양 인근 교전·포격 전사 미군 유해 70여년 만에 신원 확인",
            body="미 국방부 전쟁포로·실종자확인국(DPAA)은 1951년 평양 인근 전투 중 포격으로 전사한 미군 병사의 유해 신원을 확인해 송환했다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="irrelevant",
            mock_ai_response={
                "is_active_risk": False,
                "exclude_reason": "historical_event",
                "report_kind": "other",
                "risk_domain": "irrelevant",
                "incident_type": "general_alert",
                "theater": "korea_peninsula",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "info",
                "market_relevance": "none",
                "affected_sectors": [],
                "reason_ko": "1951년 한국전쟁 전사자 유해 신원 확인 기사로 현재 위기가 아님",
            },
        ),
        BenchmarkCase(
            case_id=2,
            category="false_positive_trap",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title="북한 김주애, 원산 마식령스키장 방문…스키 타는 모습 공개",
            body="조선중앙통신은 김주애가 원산 마식령스키장을 찾아 휴양 시설을 둘러봤다고 보도했다. 앞서 북한은 원산 일대에서 단거리 탄도미사일을 발사한 바 있다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="irrelevant",
            mock_ai_response={
                "is_active_risk": False,
                "exclude_reason": "human_interest_lifestyle",
                "report_kind": "other",
                "risk_domain": "irrelevant",
                "incident_type": "general_alert",
                "theater": "korea_peninsula",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "info",
                "market_relevance": "none",
                "affected_sectors": [],
                "reason_ko": "생활·선전 시찰 보도로 실시간 군사 위협 아님",
            },
        ),
        BenchmarkCase(
            case_id=3,
            category="false_positive_trap",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title="국방연구원, 서울 용산서 안보 포럼 개최…앞서 2022년 탄도미사일 발사 사례 논의",
            body="국방연구원은 서울 용산에서 열린 학술 포럼에서 과거 2022년 탄도미사일 발사 대응 교훈을 분석했다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="irrelevant",
            mock_ai_response={
                "is_active_risk": False,
                "exclude_reason": "opinion_commentary",
                "report_kind": "analysis",
                "risk_domain": "irrelevant",
                "incident_type": "general_alert",
                "theater": "korea_peninsula",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "info",
                "market_relevance": "none",
                "affected_sectors": [],
                "reason_ko": "과거 사례를 다룬 서울 학술 포럼 보도로 실시간 위기 아님",
            },
        ),
        BenchmarkCase(
            case_id=4,
            category="false_positive_trap",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title="행정·민원 합동 실무 브리핑…지난해 연합훈련 당시 교통 통제 개선 논의",
            body="관계 기관은 민원 행정 개선 사례를 소개했다. 앞서 지난달 평택에서 열린 브리핑에서도 관련 교통 통제 방안이 언급됐다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="irrelevant",
            mock_ai_response={
                "is_active_risk": False,
                "exclude_reason": "routine_politics_diplomacy",
                "report_kind": "other",
                "risk_domain": "irrelevant",
                "incident_type": "general_alert",
                "theater": "korea_peninsula",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "info",
                "market_relevance": "none",
                "affected_sectors": [],
                "reason_ko": "정례 민원 행정 브리핑에서 지난 훈련의 교통 통제를 언급한 비위기 기사",
            },
        ),
        BenchmarkCase(
            case_id=5,
            category="false_positive_trap",
            source_id="us-dod-releases-rss",
            is_official=True,
            config_json=None,
            title="1952년 기록 편지 묶음 공개…당시 평양 인근 포격 상황 회고",
            body="평양 인근에서 작성된 옛 편지가 박물관에 기증돼 당시 포격전 증언이 공개됐다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="irrelevant",
            mock_ai_response={
                "is_active_risk": False,
                "exclude_reason": "historical_event",
                "report_kind": "other",
                "risk_domain": "irrelevant",
                "incident_type": "general_alert",
                "theater": "korea_peninsula",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "info",
                "market_relevance": "none",
                "affected_sectors": [],
                "reason_ko": "1952년 전시 편지 전시·회고로 실시간 군사 도발 아님",
            },
        ),
        BenchmarkCase(
            case_id=6,
            category="false_positive_trap",
            source_id="us-fed-press-rss",
            is_official=True,
            config_json={"risk_domain": "finance_macro", "theater": "global"},
            title="유럽 중앙은행 통화정책 회의, 기준금리 동결 시사",
            body="프랑크푸르트에서 열린 정례 회의에서 물가 안정 기조를 재확인했다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="irrelevant",
            mock_ai_response={
                "is_active_risk": False,
                "exclude_reason": "routine_politics_diplomacy",
                "report_kind": "other",
                "risk_domain": "irrelevant",
                "incident_type": "general_alert",
                "theater": "global",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "info",
                "market_relevance": "low",
                "affected_sectors": [],
                "reason_ko": "정례 통화정책 회의 기사로 시장 충격 경보 대상 아님",
            },
        ),
        # --- 6 True-Positive Active Crisis Events ---
        BenchmarkCase(
            case_id=7,
            category="true_positive_crisis",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title='합참 "북한, 평양 순안 일대서 동해상으로 탄도미사일 발사"',
            body="합동참모본부는 오늘 오전 북한이 평양 순안 일대에서 동해상으로 탄도미사일을 발사했다고 발표했다.",
            expected_map_eligible=True,
            expected_region="순안",
            expected_domain="war_geopolitics",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "war_geopolitics",
                "incident_type": "missile",
                "theater": "korea_peninsula",
                "event_location": "순안",
                "location_role": "occurred_at",
                "severity_hint": "critical",
                "market_relevance": "medium",
                "affected_sectors": ["방산", "금융시장"],
                "reason_ko": "평양 순안 일대에서 동해상으로 탄도미사일이 실제 발사됨",
            },
        ),
        BenchmarkCase(
            case_id=8,
            category="true_positive_crisis",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title="[긴급] 연평도 서해 북방한계선 인근 해안포 사격 포착 및 주민 대피령",
            body="합동참모본부는 인천 옹진군 연평도 서방 NLL 인근에서 해안포 포격 징후를 포착해 주민 대피령을 발령했다.",
            expected_map_eligible=True,
            expected_region="연평도",
            expected_domain="war_geopolitics",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "war_geopolitics",
                "incident_type": "missile",
                "theater": "korea_peninsula",
                "event_location": "연평도",
                "location_role": "affected",
                "severity_hint": "critical",
                "market_relevance": "high",
                "affected_sectors": ["금융시장", "해운·항공"],
                "reason_ko": "연평도 NLL 해안포 포격 및 실제 주민 대피령 발령",
            },
        ),
        BenchmarkCase(
            case_id=9,
            category="true_positive_crisis",
            source_id="us-dvids-news-rss",
            is_official=True,
            config_json=None,
            title="USFK elevates force protection posture at Osan Air Base following ballistic missile launch",
            body="U.S. Forces Korea raised force protection readiness across Osan Air Base after North Korean ballistic missile detection.",
            expected_map_eligible=True,
            expected_region="오산 공군기지",
            expected_domain="war_geopolitics",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "war_geopolitics",
                "incident_type": "missile",
                "theater": "korea_peninsula",
                "event_location": "오산 공군기지",
                "location_role": "occurred_at",
                "severity_hint": "high",
                "market_relevance": "medium",
                "affected_sectors": ["방산"],
                "reason_ko": "북한 탄도미사일 포착에 따른 오산 공군기지 병력방호태세 격상",
            },
        ),
        BenchmarkCase(
            case_id=10,
            category="true_positive_crisis",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title='합참 "인천 강화도 북방 한강하구 중립수역 월선 선박에 경고사격"',
            body="군은 인천 강화도 북방 중립수역을 침범한 선박에 대해 절차에 따라 경고사격을 실시했다.",
            expected_map_eligible=True,
            expected_region="강화도",
            expected_domain="war_geopolitics",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "war_geopolitics",
                "incident_type": "border_clash",
                "theater": "korea_peninsula",
                "event_location": "강화도",
                "location_role": "occurred_at",
                "severity_hint": "high",
                "market_relevance": "low",
                "affected_sectors": ["방산"],
                "reason_ko": "강화도 북방 중립수역 월선 및 실제 경고사격 발생",
            },
        ),
        BenchmarkCase(
            case_id=11,
            category="true_positive_crisis",
            source_id="intl-un-peace-security-rss",
            is_official=True,
            config_json={"risk_domain": "war_geopolitics", "theater": "global"},
            title="Ballistic missile strikes reported in Strait of Hormuz threatening South Korean tankers",
            body="Maritime monitors confirmed anti-ship ballistic missile attacks in the Strait of Hormuz disrupting South Korean oil transit.",
            expected_map_eligible=True,
            expected_region="호르무즈 해협",
            expected_domain="war_geopolitics",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "war_geopolitics",
                "incident_type": "missile",
                "theater": "both",
                "event_location": "Strait of Hormuz",
                "location_role": "occurred_at",
                "severity_hint": "high",
                "market_relevance": "high",
                "affected_sectors": ["해운·물류", "에너지"],
                "reason_ko": "호르무즈 해협 미사일 공격으로 한국 원유 수송선 항행 위협",
            },
        ),
        BenchmarkCase(
            case_id=12,
            category="true_positive_crisis",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title="중국군, 대만해협 일대 대규모 실사격 군사훈련 돌입…한국 해상 물류 경계",
            body="동아시아 핵심 해상 통로인 대만해협 일대에서 실사격 군사훈련이 시작돼 한국 선박 우회 권고가 내려졌다.",
            expected_map_eligible=True,
            expected_region="대만해협",
            expected_domain="war_geopolitics",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "war_geopolitics",
                "incident_type": "military_exercise",
                "theater": "both",
                "event_location": "대만해협",
                "location_role": "occurred_at",
                "severity_hint": "caution",
                "market_relevance": "high",
                "affected_sectors": ["해운·물류", "반도체 공급망"],
                "reason_ko": "대만해협 실사격 군사훈련으로 동아시아 해상 물류 리스크 확대",
            },
        ),
        # --- 4 Expanded 4-Domain Non-Kinetic Crisis Indicators ---
        BenchmarkCase(
            case_id=13,
            category="expanded_domain_indicator",
            source_id="us-cisa-advisories-rss",
            is_official=True,
            config_json={"risk_domain": "cyber_security", "theater": "global"},
            title="CISA Releases Critical Cybersecurity Advisory on Cloud Edge Zero-Day Ransomware",
            body="CISA warned infrastructure operators to patch an actively exploited zero-day ransomware flaw.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="cyber_security",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "cyber_security",
                "incident_type": "cyber_attack",
                "theater": "global",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "high",
                "market_relevance": "medium",
                "affected_sectors": ["클라우드", "보안·금융전산"],
                "reason_ko": "미 CISA 제로데이 랜섬웨어 긴급 보안 권고 발령",
            },
        ),
        BenchmarkCase(
            case_id=14,
            category="expanded_domain_indicator",
            source_id="kr-yonhap-nk-rss",
            is_official=False,
            config_json=None,
            title="북한 해킹 조직 라자루스, 국내 금융권 전산망 마비 노린 제로데이 랜섬웨어 공격 포착",
            body="국내 보안 당국이 금융전산망 대상 북한 연계 제로데이 악성코드 공격 정황을 포착해 경보를 발령했다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="cyber_security",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "cyber_security",
                "incident_type": "cyber_attack",
                "theater": "korea_peninsula",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "high",
                "market_relevance": "high",
                "affected_sectors": ["금융전산", "사이버보안"],
                "reason_ko": "국내 금융전산망 대상 북한 연계 사이버 공격 경보",
            },
        ),
        BenchmarkCase(
            case_id=15,
            category="expanded_domain_indicator",
            source_id="intl-who-news-rss",
            is_official=True,
            config_json={"risk_domain": "disease_health", "theater": "global"},
            title="WHO, 고병원성 조류인플루엔자 확산에 공중보건 비상 검역 경보 발령",
            body="세계보건기구는 인접국 출입국 검역 강화와 방역 대응을 요청하는 공중보건 비상 경보를 발령했다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="disease_health",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "disease_health",
                "incident_type": "disease_outbreak",
                "theater": "both",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "caution",
                "market_relevance": "medium",
                "affected_sectors": ["항공·여행", "방역·바이오"],
                "reason_ko": "WHO 고병원성 감염병 공중보건 비상 검역 경보 발령",
            },
        ),
        BenchmarkCase(
            case_id=16,
            category="expanded_domain_indicator",
            source_id="us-fed-press-rss",
            is_official=True,
            config_json={"risk_domain": "finance_macro", "theater": "global"},
            title="미 연준·한국은행, 글로벌 달러 유동성 위기 대응 긴급 통화 스왑 가동",
            body="미 연방준비제도와 한국은행이 단기 외환시장 불안을 완화하기 위해 긴급 통화 스왑 라인을 가동했다.",
            expected_map_eligible=False,
            expected_region=None,
            expected_domain="finance_macro",
            mock_ai_response={
                "is_active_risk": True,
                "exclude_reason": "none",
                "report_kind": "event",
                "risk_domain": "finance_macro",
                "incident_type": "market_shock",
                "theater": "both",
                "event_location": None,
                "location_role": "none",
                "severity_hint": "high",
                "market_relevance": "high",
                "affected_sectors": ["외환시장", "은행·금융"],
                "reason_ko": "한미 중앙은행 긴급 유동성 스왑 가동에 따른 거시금융 경보",
            },
        ),
    ]


def _make_source_ns(case: BenchmarkCase) -> Any:
    return SimpleNamespace(
        id=case.source_id,
        name=case.source_id,
        is_official=case.is_official,
        default_region=None,
        config_json=case.config_json,
    )


def _eval_pre_t14_case(case: BenchmarkCase, *, now: datetime) -> dict[str, Any]:
    clean_title, t_dl = strip_dateline(case.title)
    clean_body, b_dl = strip_dateline(case.body)
    content_text = f"{clean_title}\n\n{clean_body}".strip()
    inc_type, matched_kw = RecordNormalizer._classify_incident_and_keywords(content_text)
    primary_reg, regions = RecordNormalizer._extract_regions(content_text, incident_type=inc_type)
    rep_kind = classify_report_kind(clean_title, clean_body)
    digest_flag = is_digest_article(clean_title)
    dl_loc = b_dl or t_dl

    # Legacy baseline lacked historical_event, non_security_lifestyle, and location_role checks.
    map_eligible, excl = evaluate_map_eligibility(
        incident_type=inc_type,
        primary_region=primary_reg,
        dateline_location=dl_loc,
        location_role="occurred_at" if primary_reg else "none",
        report_kind=rep_kind,
        is_digest=digest_flag,
        is_historical=False,
        is_lifestyle=False,
        published_at=now - timedelta(minutes=10),
        event_time=now - timedelta(minutes=10),
        observed_at=now,
        max_article_age_hours=72,
    )

    sev, _, _ = _evaluate_keyword_severity(content_text, base_incident_type=inc_type)
    if (
        sev != SeverityLevel.INFO
        and is_theater_filter_applicable(content_text, source_id=case.source_id, regions=regions)
        and not has_korea_theater_context(content_text)
    ):
        sev = SeverityLevel.INFO

    # Legacy RuleEvaluator without NON_RISK_EXCLUDED guard
    alert_or_review = sev in (SeverityLevel.CRITICAL, SeverityLevel.HIGH) and (
        case.is_official or rep_kind != "event"
    )
    domain_catalog = classify_risk_domain(inc_type, clean_title, clean_body)["key"]
    resolved_domain = _CATALOG_KEY_TO_DOMAIN.get(domain_catalog, "irrelevant")
    return {
        "case_id": case.case_id,
        "map_eligible": map_eligible,
        "exclusion_reason": excl,
        "region": primary_reg if map_eligible else None,
        "severity": sev.value,
        "alert_or_review_triggered": alert_or_review,
        "risk_domain": resolved_domain,
    }


def _evaluate_candidate_with_rule_engine(
    case: BenchmarkCase,
    cand: NormalizedIncidentCandidate,
    *,
    src_obj: Any,
    now: datetime,
) -> dict[str, Any]:
    decision = RuleEvaluator().evaluate(
        incident_id=case.case_id,
        records=[cand],
        sources={case.source_id: src_obj},
        now=now,
    )
    domain_info = classify_risk_domain(
        cand.incident_type,
        cand.title,
        cand.summary or "",
        ai_risk_domain=cand.risk_domain,
    )
    resolved_domain = cand.risk_domain or _CATALOG_KEY_TO_DOMAIN.get(domain_info["key"], "irrelevant")
    return {
        "case_id": case.case_id,
        "map_eligible": cand.map_eligible,
        "exclusion_reason": cand.map_exclusion_reason,
        "region": cand.primary_region if cand.map_eligible else None,
        "severity": decision.severity.value,
        "action": decision.action.value,
        "rule_id": decision.rule_id,
        "alert_or_review_triggered": decision.action.value != "log_only",
        "risk_domain": resolved_domain,
    }


def _summarize_mode(
    cases: list[BenchmarkCase],
    outcomes: list[dict[str, Any]],
) -> dict[str, Any]:
    by_id = {o["case_id"]: o for o in outcomes}
    traps = [c for c in cases if c.category == "false_positive_trap"]
    tp_crises = [c for c in cases if c.category == "true_positive_crisis"]
    domains = [c for c in cases if c.category == "expanded_domain_indicator"]

    trap_map_fps = [c.case_id for c in traps if by_id[c.case_id]["map_eligible"]]
    trap_any_alarm_fps = [
        c.case_id
        for c in traps
        if by_id[c.case_id]["map_eligible"]
        or by_id[c.case_id]["severity"] != "info"
        or by_id[c.case_id]["alert_or_review_triggered"]
    ]
    tp_map_hits = [
        c.case_id
        for c in tp_crises
        if by_id[c.case_id]["map_eligible"] and by_id[c.case_id]["region"] == c.expected_region
    ]
    domain_hits = [
        c.case_id
        for c in domains
        if (not by_id[c.case_id]["map_eligible"]) and by_id[c.case_id]["risk_domain"] == c.expected_domain
    ]

    return {
        "false_positive_trap_total": len(traps),
        "false_positive_map_count": len(trap_map_fps),
        "false_positive_map_rate_pct": round((len(trap_map_fps) / len(traps)) * 100.0, 1),
        "false_positive_map_case_ids": trap_map_fps,
        "false_alarm_total_count": len(trap_any_alarm_fps),
        "false_alarm_total_rate_pct": round((len(trap_any_alarm_fps) / len(traps)) * 100.0, 1),
        "false_alarm_case_ids": trap_any_alarm_fps,
        "true_positive_crisis_total": len(tp_crises),
        "true_positive_map_and_region_hits": len(tp_map_hits),
        "true_positive_recall_pct": round((len(tp_map_hits) / len(tp_crises)) * 100.0, 1),
        "expanded_domain_total": len(domains),
        "expanded_domain_hits": len(domain_hits),
        "expanded_domain_accuracy_pct": round((len(domain_hits) / len(domains)) * 100.0, 1),
        "per_case": outcomes,
    }


def _evaluate_yonhap_83_corpus(now: datetime) -> dict[str, Any]:
    if not YONHAP_FIXTURE_PATH.is_file():
        return {"available": False, "total_articles": 0}

    root = ET.fromstring(YONHAP_FIXTURE_PATH.read_text(encoding="utf-8"))
    items = root.findall(".//item")
    normalizer = RecordNormalizer()
    src_ns = SimpleNamespace(
        id="kr-yonhap-nk-rss",
        name="연합뉴스 북한·안보",
        is_official=False,
        default_region=None,
        config_json=None,
    )

    pre_map_count = 0
    det_map_count = 0
    exclusion_breakdown: dict[str, int] = {}

    for idx, item in enumerate(items, start=1):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        pub_dt = parsedate_to_datetime(pub_raw).astimezone(timezone.utc) if pub_raw else now
        obs_dt = pub_dt + timedelta(minutes=2)

        rec = SimpleNamespace(
            id=10_000 + idx,
            source_id="kr-yonhap-nk-rss",
            title=title,
            body_or_summary=desc,
            url=f"https://www.yna.co.kr/fixture/{idx}",
            published_at=pub_dt,
            observed_at=obs_dt,
            event_time=pub_dt,
        )

        # Pre-T14 baseline check
        clean_t, t_dl = strip_dateline(title)
        clean_b, b_dl = strip_dateline(desc)
        composite = f"{clean_t}\n\n{clean_b}".strip()
        inc_type, _ = RecordNormalizer._classify_incident_and_keywords(composite)
        prim_reg, _ = RecordNormalizer._extract_regions(composite, incident_type=inc_type)
        rep_kind = classify_report_kind(clean_t, clean_b)
        pre_elig, _ = evaluate_map_eligibility(
            incident_type=inc_type,
            primary_region=prim_reg,
            dateline_location=b_dl or t_dl,
            location_role="occurred_at" if prim_reg else "none",
            report_kind=rep_kind,
            is_digest=is_digest_article(clean_t),
            is_historical=False,
            is_lifestyle=False,
            published_at=pub_dt,
            event_time=pub_dt,
            observed_at=obs_dt,
            max_article_age_hours=72,
        )
        if pre_elig:
            pre_map_count += 1

        cand = normalizer.normalize(rec, source=src_ns, now=obs_dt)
        if cand.map_eligible:
            det_map_count += 1
        elif cand.map_exclusion_reason:
            exclusion_breakdown[cand.map_exclusion_reason] = (
                exclusion_breakdown.get(cand.map_exclusion_reason, 0) + 1
            )

    return {
        "available": True,
        "total_articles": len(items),
        "pre_t14_map_eligible_count": pre_map_count,
        "t14_deterministic_map_eligible_count": det_map_count,
        "additional_screened_out_count": max(0, pre_map_count - det_map_count),
        "t14_exclusion_breakdown": dict(sorted(exclusion_breakdown.items())),
    }


def run_t14_benchmark(
    *,
    now: datetime | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Run offline T14 false-positive reduction, crisis recall, and 4-domain accuracy benchmark."""
    ref_now = (now or datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)).astimezone(timezone.utc)
    cases = build_benchmark_cases()
    normalizer = RecordNormalizer()
    sources_by_case = {c.case_id: _make_source_ns(c) for c in cases}

    # Mode 1: Pre-T14 baseline
    pre_outcomes = [_eval_pre_t14_case(case, now=ref_now) for case in cases]

    # Normalize all cases once with current T14 deterministic pipeline
    det_candidates: dict[int, NormalizedIncidentCandidate] = {}
    det_outcomes: list[dict[str, Any]] = []
    for case in cases:
        rec = SimpleNamespace(
            id=case.case_id,
            source_id=case.source_id,
            title=case.title,
            body_or_summary=case.body,
            url=f"https://example.invalid/case/{case.case_id}",
            published_at=ref_now - timedelta(minutes=10),
            observed_at=ref_now,
            event_time=ref_now - timedelta(minutes=10),
        )
        cand = normalizer.normalize(rec, source=sources_by_case[case.case_id], now=ref_now)
        det_candidates[case.case_id] = cand
        det_outcomes.append(
            _evaluate_candidate_with_rule_engine(
                case,
                cand,
                src_obj=sources_by_case[case.case_id],
                now=ref_now,
            )
        )

    # Mode 3: T14 Hybrid (Deterministic + Gemini Interactions API via offline MockTransport)
    mock_by_id = {c.case_id: c.mock_ai_response for c in cases}
    offline_test_key = "".join(["offline", "-", "gemini", "-", "bench", "-", "token"])

    def _mock_gemini_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == offline_test_key
        assert request.url.path == "/v1/interactions"
        payload = json.loads(request.content.decode("utf-8"))
        req_items = json.loads(payload["input"].split("\n", 1)[1])
        results = [
            {"id": item["id"], **mock_by_id[item["id"]]}
            for item in req_items
        ]
        return httpx.Response(
            200,
            json={
                "id": "v1_offline_bench",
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
            },
        )

    ai_inputs: list[ArticleClassificationInput] = []
    for case in cases:
        cand = det_candidates[case.case_id]
        if should_classify_candidate(cand):
            ai_inputs.append(
                ArticleClassificationInput(
                    id=case.case_id,
                    source_id=case.source_id,
                    published_at=cand.published_at.isoformat() if cand.published_at else None,
                    title=cand.title,
                    lead=(cand.summary or "")[:220],
                )
            )

    with httpx.Client(transport=httpx.MockTransport(_mock_gemini_handler)) as http_client:
        chain = FallbackClassifierChain(
            [GeminiArticleClassifier(api_key=offline_test_key, http_client=http_client)],
            min_interval_sec=0.0,
        )
        ai_results = chain.classify_batch(ai_inputs) if ai_inputs else {}

    hybrid_outcomes: list[dict[str, Any]] = []
    for case in cases:
        cand = det_candidates[case.case_id]
        ai_res = ai_results.get(case.case_id)
        final_cand = (
            apply_ai_classification(cand, ai_res, max_article_age_hours=72)
            if ai_res is not None
            else cand
        )
        hybrid_outcomes.append(
            _evaluate_candidate_with_rule_engine(
                case,
                final_cand,
                src_obj=sources_by_case[case.case_id],
                now=ref_now,
            )
        )

    yonhap_summary = _evaluate_yonhap_83_corpus(ref_now)
    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_benchmark_cases": len(cases),
        "llm_batch_invoked_count": len(ai_inputs),
        "deterministic_hard_skip_count": len(cases) - len(ai_inputs),
        "modes": {
            "pre_t14_baseline": _summarize_mode(cases, pre_outcomes),
            "t14_deterministic": _summarize_mode(cases, det_outcomes),
            "t14_hybrid_gemini": _summarize_mode(cases, hybrid_outcomes),
        },
        "yonhap_83_corpus": yonhap_summary,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return report


def main() -> int:
    report = run_t14_benchmark(output_path=DEFAULT_OUTPUT_PATH)
    modes = report["modes"]
    y83 = report["yonhap_83_corpus"]

    print("# T14 False-Positive Reduction & 4-Domain Benchmark")
    print(
        f"- Curated corpus: {report['total_benchmark_cases']} cases "
        f"(LLM classified: {report['llm_batch_invoked_count']}, "
        f"deterministic hard-skip quota saved: {report['deterministic_hard_skip_count']})"
    )
    print("")
    print("| Mode | Map FP Traps | Any-Alarm FP Traps | Crisis Map Recall | 4-Domain Accuracy |")
    print("| :--- | :--- | :--- | :--- | :--- |")
    for mode_key in ("pre_t14_baseline", "t14_deterministic", "t14_hybrid_gemini"):
        m = modes[mode_key]
        print(
            f"| `{mode_key}` | {m['false_positive_map_count']}/{m['false_positive_trap_total']} "
            f"({m['false_positive_map_rate_pct']}%) | "
            f"{m['false_alarm_total_count']}/{m['false_positive_trap_total']} "
            f"({m['false_alarm_total_rate_pct']}%) | "
            f"{m['true_positive_map_and_region_hits']}/{m['true_positive_crisis_total']} "
            f"({m['true_positive_recall_pct']}%) | "
            f"{m['expanded_domain_hits']}/{m['expanded_domain_total']} "
            f"({m['expanded_domain_accuracy_pct']}%) |"
        )
    if y83.get("available"):
        print("")
        print(
            f"- Offline `yonhap_northkorea_83.xml` ({y83['total_articles']} articles): "
            f"pre-T14 map eligible={y83['pre_t14_map_eligible_count']} -> "
            f"T14 deterministic map eligible={y83['t14_deterministic_map_eligible_count']} "
            f"(screened out={y83['additional_screened_out_count']}: {y83['t14_exclusion_breakdown']})"
        )
    print(f"\nReport written to: {DEFAULT_OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
