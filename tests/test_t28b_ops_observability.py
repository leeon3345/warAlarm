"""T28B Steps 5-7: admin tabs, ingest failure log and AI status (operator-only, Redis-backed, fail-open)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import SecretStr
import pytest

from war_alarm.api.cache import InMemoryRedisClient
from war_alarm.collector.service import SourceCollectionService
from war_alarm.config import Settings
from war_alarm.monitoring.ops_log import (
    AI_NOTICE_COOLDOWN_SEC,
    INGEST_ERROR_CLASSES,
    INGEST_LOG_PER_SOURCE,
    AiStatusRecorder,
    AiStatusStore,
    IngestFailureLog,
    build_ingest_failure_view,
    classify_ai_error,
    classify_ingest_error,
    evaluate_ai_state,
    mask_ops_text,
    send_ops_notice,
)
from war_alarm.pipeline.classifier.base import (
    ArticleClassificationInput,
    BaseArticleClassifier,
    ClassifierTransientError,
    QuotaExhaustedError,
)
from war_alarm.pipeline.classifier.chain import FallbackClassifierChain

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------------------------- classifier
@pytest.mark.parametrize(
    ("ft", "msg", "expected"),
    [
        ("timeout", "HTTP timeout connecting", "timeout"),
        ("network_error", "[Errno 8] nodename nor servname provided, or not known", "dns"),
        ("network_error", "getaddrinfo failed", "dns"),
        ("network_error", "SSL: CERTIFICATE_VERIFY_FAILED", "tls"),
        ("network_error", "ProxyError: tinyproxy refused CONNECT", "proxy_denied"),
        ("http_401_403", "HTTP 403 Access Denied from https://x", "http_4xx"),
        ("http_401_403", "HTTP 403 Filtered by proxy", "proxy_denied"),
        ("http_404", "HTTP 404 Not Found", "http_4xx"),
        ("http_5xx", "HTTP 503 Server Error", "http_5xx"),
        ("http_429", "HTTP 429", "rate_limited"),
        ("parse_error", "bad xml", "parse_error"),
        ("empty_anomaly", "", "empty_feed"),
        ("unknown", "boom", "other"),
        (
            "unknown",
            "Unexpected error fetching https://www.defense.gov/DesktopModules/ArticleCS/RSS.ashx?*** 403 Filtered",
            "proxy_denied",
        ),
        ("network_error", "HTTP 502 Unexpected Status Code", "http_5xx"),
        ("network_error", "something odd", "other"),
    ],
)
def test_ingest_error_classes(ft, msg, expected):
    assert classify_ingest_error(ft, msg) == expected
    assert expected in INGEST_ERROR_CLASSES


def test_masking_removes_query_strings_tokens_and_keys():
    raw = (
        "GET https://user:hunter2@feed.example.kr/rss?apikey=ABCDEF123&token=zzz failed; "
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789ABCDEF key=sekret123"
    )
    out = mask_ops_text(raw)
    for leak in ("hunter2", "ABCDEF123", "zzz", "abcdefghijklmnopqrstuvwxyz0123456789", "sekret123"):
        assert leak not in out
    assert "feed.example.kr/rss?***" in out
    assert len(mask_ops_text("x" * 5000)) <= 300


# ------------------------------------------------------------------------------------------ failure log
def test_failure_log_keeps_latest_20_per_source_and_counts_by_class():
    client = InMemoryRedisClient()
    log = IngestFailureLog(client)
    for i in range(25):
        log.record(
            source_id="s1", source_name="S1", failure_type="timeout",
            message=f"timeout #{i} https://x/rss?token=SECRET", at=NOW - timedelta(minutes=25 - i),
        )
    log.record(source_id="s1", source_name="S1", failure_type="http_5xx", message="HTTP 500", at=NOW)
    recent = log.recent("s1")
    assert len(recent) == INGEST_LOG_PER_SOURCE
    assert recent[0]["class"] == "http_5xx"  # newest first
    assert all("SECRET" not in r["message"] for r in recent)
    counts = log.counts_24h(NOW)
    assert counts["timeout"] == 25 and counts["http_5xx"] == 1
    assert log.counts_24h(NOW + timedelta(hours=30))["timeout"] == 0  # outside the 24h window


class _BrokenRedis:
    def __getattr__(self, name):
        def boom(*a, **k):
            raise ConnectionError("redis down password=hunter2")

        return boom


def test_failure_log_is_fail_open_when_redis_breaks_or_is_missing():
    for client in (_BrokenRedis(), None):
        log = IngestFailureLog(client)
        log.record(source_id="s", source_name="S", failure_type="timeout", message="x", at=NOW)
        assert log.recent("s") == []
        assert sum(log.counts_24h(NOW).values()) == 0
        view = build_ingest_failure_view([{"id": "s", "name": "S", "consecutive_failures": 0, "last_success_at": NOW.isoformat()}], log, now=NOW)
        assert view["rows"][0]["recent"] == []


def test_broken_sources_sort_first():
    log = IngestFailureLog(InMemoryRedisClient())
    sources = [
        {"id": "ok", "name": "A-ok", "consecutive_failures": 0, "last_success_at": (NOW - timedelta(minutes=2)).isoformat()},
        {"id": "stale", "name": "B-stale", "consecutive_failures": 1, "last_success_at": (NOW - timedelta(minutes=16)).isoformat()},
        {"id": "fail3", "name": "C-fail3", "consecutive_failures": 3, "last_success_at": (NOW - timedelta(minutes=1)).isoformat()},
        {"id": "never", "name": "D-never", "consecutive_failures": 0, "last_success_at": None},
    ]
    view = build_ingest_failure_view(sources, log, now=NOW)
    names = [r["name"] for r in view["rows"]]
    assert names[-1] == "A-ok"
    assert names[0] == "C-fail3"  # most consecutive failures among the broken ones
    assert set(names[:3]) == {"B-stale", "C-fail3", "D-never"}
    assert view["broken_count"] == 3


def test_collection_service_records_a_failure_without_affecting_the_result():
    from war_alarm.db.models import Source
    from war_alarm.domain.enums import ParserType, SourceType

    client = InMemoryRedisClient()
    svc = SourceCollectionService(settings=Settings(environment="testing"), ops_client=client)
    src = Source(id="f1", name="Feed One", url="https://f.example/rss", source_type=SourceType.RSS,
                 parser_type=ParserType.RSS_ATOM, poll_interval_seconds=60, is_enabled=True)
    svc._log_ingest_failure(src, "network_error", "nodename nor servname https://f.example/rss?key=abc", NOW)
    got = IngestFailureLog(client).recent("f1")
    assert got[0]["class"] == "dns" and "abc" not in got[0]["message"]


# ------------------------------------------------------------------------------------------------- AI
def test_ai_error_classes():
    assert classify_ai_error(QuotaExhaustedError("429")) == "rate_limited_429"
    assert classify_ai_error(ClassifierTransientError("request timed out")) == "timeout"
    assert classify_ai_error(ClassifierTransientError("HTTP 503 upstream")) == "server_error"
    assert classify_ai_error(ClassifierTransientError("HTTP 403 API key not valid")) == "auth_error"
    assert classify_ai_error(ClassifierTransientError("could not parse JSON")) == "parse_error"


class _Raises(BaseArticleClassifier):
    def __init__(self, exc, model="m1"):
        self._exc, self._model = exc, model

    provider_name = "gemini"

    @property
    def model_name(self):
        return self._model

    def classify_batch(self, items):
        raise self._exc


def _items():
    return [ArticleClassificationInput(id=1, source_id="s", title="t")]


def test_chain_publishes_failures_cooldown_budget_and_rule_fallback():
    client = InMemoryRedisClient()
    settings = Settings(environment="testing", llm_enabled=False)
    rec = AiStatusRecorder(client, settings, now_fn=lambda: NOW)
    chain = FallbackClassifierChain(
        [_Raises(QuotaExhaustedError("429 quota"))], min_interval_sec=0, max_daily_requests=400,
        status_recorder=rec, sleeper=lambda s: None, now_fn=lambda: NOW,
    )
    assert chain.classify_batch(_items()) == {}  # fails open to the rule engine
    summary = AiStatusStore(client).summary(NOW)
    (name, m), = summary["models"].items()
    assert m["fail_24h"] == 1 and m["last_error_class"] == "rate_limited_429"
    assert m["in_cooldown"] is True and m["daily_count"] == 1
    assert summary["daily_cap"] == 400 and summary["rule_fallback_24h"] >= 1
    info = evaluate_ai_state(summary, llm_enabled=True, now=NOW)
    assert info["state"] == "down"  # the only model is in cooldown


def test_chain_without_recorder_behaves_as_before():
    chain = FallbackClassifierChain(
        [_Raises(ClassifierTransientError("timeout"))], min_interval_sec=0, sleeper=lambda s: None, now_fn=lambda: NOW
    )
    assert chain.classify_batch(_items()) == {}


def test_state_machine_ok_degraded_down_and_warn_color():
    store = AiStatusStore(InMemoryRedisClient())
    assert evaluate_ai_state(store.summary(NOW), llm_enabled=True, now=NOW)["state"] == "unknown"
    assert evaluate_ai_state(store.summary(NOW), llm_enabled=False, now=NOW)["state"] == "disabled"
    store.record_success("a", NOW - timedelta(minutes=3))
    store.publish_snapshot({"models": {"a": {"cooldown_until": None, "daily_count": 3}, "b": {"cooldown_until": None, "daily_count": 0}}, "daily_cap": 400, "updated_at": NOW.isoformat()})
    assert evaluate_ai_state(store.summary(NOW), llm_enabled=True, now=NOW)["state"] == "ok"
    store.record_failure("b", "timeout", NOW - timedelta(minutes=2))
    assert evaluate_ai_state(store.summary(NOW), llm_enabled=True, now=NOW)["state"] == "degraded"
    # 40 minutes later with errors only and no fresh success -> 중단, and the last success is warn-coloured
    later = NOW + timedelta(minutes=40)
    store.record_failure("a", "server_error", later - timedelta(minutes=5))
    info = evaluate_ai_state(store.summary(later), llm_enabled=True, now=later)
    assert info["state"] == "down" and info["last_success_warn"] is True


def test_transition_notice_goes_to_ops_channel_once_per_cooldown():
    sent: list[tuple[str, str]] = []

    class _Resp:
        status_code = 204

    def post(url, json=None, timeout=None):
        sent.append((url, json["content"]))
        return _Resp()

    clock = {"now": NOW}
    client = InMemoryRedisClient()
    settings = Settings(
        environment="testing", llm_enabled=True, gemini_api_key=SecretStr("test-key"),
        discord_ops_webhook_url=SecretStr("https://discord.example/api/webhooks/1/OPS"),
        discord_webhook_url=SecretStr("https://discord.example/api/webhooks/2/INCIDENT"),
    )
    rec = AiStatusRecorder(client, settings, post=post, now_fn=lambda: clock["now"])
    rec.store.record_success("a", NOW)
    rec.on_snapshot({"models": {"a": {"cooldown_until": None, "daily_count": 1}}, "daily_cap": 400})  # first state: ok, silent
    assert sent == []
    rec.on_failure("a", "rate_limited_429")
    rec.on_snapshot({"models": {"a": {"cooldown_until": (NOW + timedelta(minutes=5)).isoformat(), "daily_count": 2}}, "daily_cap": 400})
    assert len(sent) == 1 and sent[0][0].endswith("/OPS") and "INCIDENT" not in sent[0][0]
    # recovery inside the cooldown window must not send a second notice
    clock["now"] = NOW + timedelta(minutes=10)
    rec.on_success("a")
    rec.on_snapshot({"models": {"a": {"cooldown_until": None, "daily_count": 3}}, "daily_cap": 400})
    assert len(sent) == 1
    # a new transition after the cooldown does notify
    clock["now"] = NOW + timedelta(seconds=AI_NOTICE_COOLDOWN_SEC + 600)
    rec.on_failure("a", "timeout")
    rec.on_snapshot({"models": {"a": {"cooldown_until": (clock["now"] + timedelta(minutes=5)).isoformat(), "daily_count": 4}}, "daily_cap": 400})
    assert len(sent) == 2


def test_no_ops_webhook_means_no_notice_and_incident_webhook_is_never_used():
    calls = []
    settings = Settings(environment="testing", discord_webhook_url=SecretStr("https://discord.example/api/webhooks/2/INCIDENT"))
    assert send_ops_notice(settings, "x", post=lambda *a, **k: calls.append(a)) is False
    assert calls == []


# ------------------------------------------------------------------------------------- pages / privacy
def _tpl(name: str) -> str:
    return (ROOT / "src/war_alarm/web/templates" / name).read_text(encoding="utf-8")


def test_admin_template_has_six_tabs_with_hash_routing_and_badges():
    admin = _tpl("admin.html")
    for key in ("overview", "maperr", "success", "freshness", "ingest", "ai"):
        assert f"('{key}'" in admin and f'id="admin-panel-{key}"' in admin or f"admin-panel-{key}" in admin + _tpl("_admin_ops_tabs.html")
    assert "location.hash" in admin and "hashchange" in admin
    assert "X-War-Alarm-Instance" in admin and "인스턴스별 메모리" in admin
    assert "tab_badges" in admin


def test_public_templates_never_include_ops_panels():
    for name in ("dashboard.html", "incident_detail.html", "about.html", "base.html"):
        text = _tpl(name)
        assert "_admin_ops_tabs" not in text and "ingest-failure-log" not in text and "ai-status" not in text


def test_healthy_sources_with_recent_logged_failures_come_before_silent_ones():
    log = IngestFailureLog(InMemoryRedisClient())
    fresh = (NOW - timedelta(minutes=1)).isoformat()
    sources = [
        {"id": "a", "name": "A-silent", "consecutive_failures": 0, "last_success_at": fresh},
        {"id": "b", "name": "B-flaky", "consecutive_failures": 0, "last_success_at": fresh},
    ]
    log.record(source_id="b", source_name="B-flaky", failure_type="timeout", message="t", at=NOW)
    names = [r["name"] for r in build_ingest_failure_view(sources, log, now=NOW)["rows"]]
    assert names == ["B-flaky", "A-silent"]
