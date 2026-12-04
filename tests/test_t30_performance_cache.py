"""T30: process-memory response cache (Redis fallback), its cache-OFF coupling, and the equivalence of the faster paths."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import time
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.api.cache import (
    InMemoryRedisClient,
    ProcessTTLCache,
    ResponseCache,
    build_memory_cache,
    memory_cache_enabled,
)
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.repositories import list_scoped_incident_severity_events
from war_alarm.domain.enums import (
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------------------------------------------------
# ProcessTTLCache
# ---------------------------------------------------------------------------------------------------------------------
def test_process_cache_expires_and_caps_the_ttl() -> None:
    c = ProcessTTLCache(ttl_sec=0.05, max_entries=8)
    c.set("a", "1", ttl_sec=600)  # the caller's 600 s is capped to the cache's own 0.05 s
    assert c.get("a") == "1"
    time.sleep(0.08)
    assert c.get("a") is None
    assert len(c) == 0


def test_process_cache_is_bounded_and_evicts_oldest_first() -> None:
    c = ProcessTTLCache(ttl_sec=60, max_entries=3)
    for i in range(5):
        c.set(f"k{i}", str(i))
    assert len(c) == 3
    assert c.get("k0") is None and c.get("k1") is None
    assert [c.get(f"k{i}") for i in (2, 3, 4)] == ["2", "3", "4"]


# ---------------------------------------------------------------------------------------------------------------------
# cache-OFF coupling: the production baseline (Redis flag false) must also switch the memory cache off
# ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("environment", "redis", "explicit", "expected"),
    [
        ("development", False, None, True),  # local dev server without Redis: the point of T30 Step 3
        ("testing", False, None, False),  # tests keep the historical "disabled" behaviour
        ("production", False, None, False),  # NCP baseline: WAR_ALARM_REDIS_CACHE_ENABLED=false => memory cache off too
        ("production", True, None, True),  # cache_on: memory only backs Redis up
        ("production", False, True, True),  # explicit override
        ("development", True, False, False),
    ],
)
def test_memory_cache_follows_the_redis_switch(environment, redis, explicit, expected) -> None:
    cfg = SimpleNamespace(environment=environment, redis_cache_enabled=redis, memory_cache_enabled=explicit)
    assert memory_cache_enabled(cfg) is expected


def test_build_memory_cache_none_when_off() -> None:
    cfg = Settings(environment="testing", database_url="sqlite:///x.db", test_database_url="sqlite:///y_test.db")
    assert build_memory_cache(cfg) is None
    on = cfg.model_copy(update={"memory_cache_enabled": True, "memory_cache_ttl_sec": 7, "memory_cache_max_entries": 9})
    cache = build_memory_cache(on)
    assert cache is not None and cache.ttl_sec == 7 and cache.max_entries == 9


def test_ncp_compose_files_tie_memory_cache_to_the_redis_switch() -> None:
    """``run_ncp_benchmark.sh switch baseline`` exports WAR_ALARM_REDIS_CACHE_ENABLED=false before ``docker compose up``;
    both API compose files must derive the memory-cache flag from it unless it is set explicitly."""
    expected = 'WAR_ALARM_MEMORY_CACHE_ENABLED: "${WAR_ALARM_MEMORY_CACHE_ENABLED:-${WAR_ALARM_REDIS_CACHE_ENABLED:-true}}"'
    for rel in ("deploy/ncp/web01/docker-compose.yml", "deploy/ncp/web02-data/docker-compose.yml"):
        assert expected in (ROOT / rel).read_text(encoding="utf-8"), rel
    runner = (ROOT / "scripts/loadtest/run_ncp_benchmark.sh").read_text(encoding="utf-8")
    # the runner proves cache-OFF by the response header, which the memory cache also uses ("memory-hit"/"memory-miss")
    assert 'direct_redis_hdr}" != "disabled"' in runner
    k6 = (ROOT / "scripts/loadtest/k6_waralarm_loadtest.js").read_text(encoding="utf-8")
    assert 'redisStatus === "disabled"' in k6


# ---------------------------------------------------------------------------------------------------------------------
# ResponseCache layering
# ---------------------------------------------------------------------------------------------------------------------
class _DeadRedis:
    def get(self, key):
        raise ConnectionError("down")

    def set(self, key, value, *, ex=None):
        raise ConnectionError("down")


def _cache(redis, memory):
    return ResponseCache(redis_enabled=redis is not None, redis_client=redis, memory=memory)


def test_healthy_redis_miss_is_authoritative_and_memory_is_not_consulted() -> None:
    mem = ProcessTTLCache()
    mem.set("k", "from-memory")
    cache = _cache(InMemoryRedisClient(), mem)
    assert cache.read("k") == (None, "miss")
    cache.write("k", "v", ttl_sec=30)
    assert cache.read("k") == ("v", "hit")
    assert mem.get("k") == "from-memory"  # Redis took the write; memory stayed untouched


def test_memory_takes_over_when_redis_errors() -> None:
    mem = ProcessTTLCache()
    cache = _cache(_DeadRedis(), mem)
    assert cache.read("k") == (None, "error")
    cache.write("k", "v", ttl_sec=30)  # Redis write fails -> memory
    assert cache.read("k") == ("v", "memory-hit")
    assert cache.header_value("memory-hit") == "memory-hit"


def test_memory_only_and_fully_disabled_outcomes() -> None:
    mem_only = ResponseCache(redis_enabled=False, redis_client=None, memory=ProcessTTLCache())
    assert mem_only.read("k") == (None, "memory-miss")
    mem_only.write("k", "v", ttl_sec=5)
    assert mem_only.read("k") == ("v", "memory-hit")

    off = ResponseCache(redis_enabled=False, redis_client=None, memory=None)
    assert off.active is False
    assert off.read("k") == (None, "disabled")
    off.write("k", "v", ttl_sec=5)  # no-op
    assert off.read("k") == (None, "disabled")
    assert off.header_value("disabled") == "disabled"


# ---------------------------------------------------------------------------------------------------------------------
# endpoints: X-Redis-Cache with the memory cache on / off
# ---------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def sqlite_engine_and_factory():
    modified_cols = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, original_type in modified_cols:
            col.type = original_type


def _seed(factory, *, specs) -> None:
    """specs: (title, severity, incident_type, region, report_kind, map_eligible, hours_ago)."""
    now = utc_now()
    with factory() as session:
        session.add(
            Source(
                id="kr-test-feed",
                name="KR Feed",
                url="https://example.test/rss",
                source_type=SourceType.OFFICIAL_FEED,
                parser_type=ParserType.RSS_ATOM,
                poll_interval_seconds=180,
                is_enabled=True,
                is_official=True,
                created_at=now,
            )
        )
        for i, (title, sev, itype, region, kind, eligible, ago) in enumerate(specs):
            rec = SourceRecord(
                source_id="kr-test-feed",
                external_id=f"T30-{i}",
                url=f"https://example.test/{i}",
                title=title,
                body_or_summary=title,
                published_at=now - timedelta(hours=ago),
                observed_at=now - timedelta(hours=ago),
                dedupe_key=f"t30-{i}",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
            )
            session.add(rec)
            session.flush()
            inc = Incident(
                representative_title=title,
                summary=title,
                incident_type=itype,
                region=region,
                report_kind=kind,
                map_eligible=eligible,
                severity=sev,
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                status=IncidentStatus.ACTIVE,
                first_observed_at=now - timedelta(hours=ago),
                last_observed_at=now - timedelta(hours=ago),
                event_time=now - timedelta(hours=ago),
                created_at=now,
                updated_at=now,
            )
            session.add(inc)
            session.flush()
            session.add(
                IncidentSource(
                    incident_id=inc.id, source_record_id=rec.id, link_reason="official_statement",
                    linked_at=now - timedelta(hours=ago),
                )
            )
        session.commit()


SPECS = [
    ("DPRK missile launch near Osan", SeverityLevel.HIGH, "missile", "경기", "event", True, 2),
    ("Iran strikes Tel Aviv", SeverityLevel.CRITICAL, "air_raid", "텔아비브", "event", True, 3),
    ("Kyiv missile attack overnight", SeverityLevel.INFO, "missile", "키이우", "event", True, 4),  # global: re-scored
    ("Cyber attack on a bank", SeverityLevel.INFO, "cyber_attack", None, "event", False, 5),  # eligible type, not mappable
    ("Local fire in a warehouse", SeverityLevel.INFO, "general_alert", "서울", "event", False, 6),  # never alert-grade
    ("Weather advisory", SeverityLevel.LOW, "general_alert", "서울", "other", False, 7),
    ("Analysis: Hormuz tensions", SeverityLevel.INFO, "missile", "호르무즈 해협", "analysis", False, 8),
]

CACHED_PATHS = [
    "/api/v1/map/incidents?days=7&hours=168&scope=global",
    "/api/v1/analysis/country-risk?hours=168",
    "/api/v1/analysis/tension?scope=korea_impact",
    "/api/v1/analysis/tension/history?scope=korea_impact",
]


def _app(factory, engine, **overrides):
    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        redis_cache_enabled=False,
        **overrides,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    return app


@pytest.mark.anyio
async def test_memory_cache_serves_the_second_request_when_redis_is_off(sqlite_engine_and_factory) -> None:
    engine, factory = sqlite_engine_and_factory
    _seed(factory, specs=SPECS)
    app = _app(factory, engine, memory_cache_enabled=True)
    assert app.state.memory_cache is not None
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            for path in CACHED_PATHS:
                first = await client.get(path)
                second = await client.get(path)
                assert first.status_code == second.status_code == 200, path
                assert first.headers["x-redis-cache"] == "memory-miss", path
                assert second.headers["x-redis-cache"] == "memory-hit", path
                assert first.json() == second.json(), path


@pytest.mark.anyio
async def test_cache_off_switch_disables_the_memory_cache_on_every_cached_endpoint(sqlite_engine_and_factory) -> None:
    """Baseline mode: Redis flag false and no memory cache => ``disabled`` on every request and nothing is stored."""
    engine, factory = sqlite_engine_and_factory
    _seed(factory, specs=SPECS)
    app = _app(factory, engine)  # testing environment, memory flag unset -> follows Redis flag (false) -> off
    assert app.state.memory_cache is None
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            for path in CACHED_PATHS:
                for _ in range(2):
                    resp = await client.get(path)
                    assert resp.status_code == 200, path
                    assert resp.headers["x-redis-cache"] == "disabled", path


@pytest.mark.anyio
async def test_dev_environment_defaults_to_memory_cache_and_explicit_off_wins(sqlite_engine_and_factory) -> None:
    engine, factory = sqlite_engine_and_factory
    _seed(factory, specs=SPECS)
    dev = create_app(
        Settings(environment="development", database_url="sqlite:///main.db", test_database_url="sqlite:///t_test.db")
    )
    assert dev.state.memory_cache is not None
    dev_off = create_app(
        Settings(
            environment="development",
            database_url="sqlite:///main.db",
            test_database_url="sqlite:///t_test.db",
            memory_cache_enabled=False,
        )
    )
    assert dev_off.state.memory_cache is None


@pytest.mark.anyio
async def test_redis_outage_falls_back_to_memory_then_redis_wins_again(sqlite_engine_and_factory) -> None:
    engine, factory = sqlite_engine_and_factory
    _seed(factory, specs=SPECS)
    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
        redis_cache_enabled=True,
        redis_url="memory://",
        memory_cache_enabled=True,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    app.state.redis_client = _DeadRedis()
    path = "/api/v1/analysis/country-risk?hours=168"
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            r1 = await client.get(path)
            r2 = await client.get(path)
            assert r1.headers["x-redis-cache"] == "error"
            assert r2.headers["x-redis-cache"] == "memory-hit"
            app.state.redis_client = InMemoryRedisClient()  # Redis is back and empty: it is authoritative again
            r3 = await client.get(path)
            assert r3.headers["x-redis-cache"] == "miss"
            assert r3.json() == r1.json()


# ---------------------------------------------------------------------------------------------------------------------
# the severity push-down is equivalent to filtering afterwards
# ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("scope", ["korea_impact", "global", "korea", "all"])
def test_severity_pushdown_matches_post_filtering(sqlite_engine_and_factory, scope) -> None:
    engine, factory = sqlite_engine_and_factory
    _seed(factory, specs=SPECS)
    since = utc_now() - timedelta(days=14)
    wanted = [SeverityLevel.CRITICAL, SeverityLevel.HIGH]
    with factory() as session:
        everything = list_scoped_incident_severity_events(session, scope=scope, since=since)
        pushed = list_scoped_incident_severity_events(session, scope=scope, since=since, severities=wanted)
    expected = [e for e in everything if e["severity"] in {"critical", "high"}]
    assert sorted(e["id"] for e in pushed) == sorted(e["id"] for e in expected)
    assert {e["id"]: e["severity"] for e in pushed} == {e["id"]: e["severity"] for e in expected}
    assert pushed, "the fixture must contain alert-grade incidents for the comparison to mean anything"


# ---------------------------------------------------------------------------------------------------------------------
# memoized pure functions keep their answers
# ---------------------------------------------------------------------------------------------------------------------
def test_overseas_region_and_standin_memoization_preserve_results() -> None:
    from war_alarm.pipeline import normalizer as nz

    texts = {
        "이란이 이스라엘 텔아비브를 미사일로 공격했다": "텔아비브",
        "우크라이나 키이우에 야간 공습": "키이우",
        "북한 탄도미사일 발사, 합참 발표": None,  # Korean peninsula context
        "": None,
    }
    for text, expected in texts.items():
        assert nz.RecordNormalizer.extract_overseas_region(text) == expected
        assert nz.RecordNormalizer.extract_overseas_region(text) == expected  # second call comes from the cache
    info = nz._extract_overseas_region_cached.cache_info()
    assert info.hits >= len(texts) - 1

    assert nz.overseas_hub_standin_conflict("모스크바", "러시아 캄차카반도 옐리조보") is True
    assert nz.overseas_hub_standin_conflict("모스크바", "러시아") is False
    assert nz.overseas_hub_standin_conflict("워싱턴 D.C.", "United States") is False
    assert nz.overseas_hub_standin_conflict("서울", "서울") is False  # not a hub
    assert nz.overseas_hub_standin_conflict(None, "러시아 캄차카반도") is False


def test_cluster_member_articles_have_a_fixed_order(sqlite_engine_and_factory) -> None:
    """``Incident.source_links`` has no ORDER BY; the member's articles must come out oldest-first regardless."""
    from war_alarm.db.repositories import _incident_to_cluster_member

    engine, factory = sqlite_engine_and_factory
    now = utc_now()
    with factory() as session:
        session.add(
            Source(
                id="s1", name="S1", url="https://e.test", source_type=SourceType.OFFICIAL_FEED,
                parser_type=ParserType.RSS_ATOM, poll_interval_seconds=60, is_enabled=True, is_official=False, created_at=now,
            )
        )
        inc = Incident(
            representative_title="t", summary="s", incident_type="missile", region="경기", severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED, status=IncidentStatus.ACTIVE,
            first_observed_at=now, last_observed_at=now, event_time=now, created_at=now, updated_at=now,
        )
        session.add(inc)
        session.flush()
        for i, hours in enumerate((1, 5, 3)):  # linked out of chronological order
            rec = SourceRecord(
                source_id="s1", external_id=f"x{i}", url=f"https://e.test/{i}", title=f"article {hours}h",
                body_or_summary="b", published_at=now - timedelta(hours=hours), observed_at=now, dedupe_key=f"d{i}",
                normalization_status=NormalizationStatus.NORMALIZED, processing_status=RecordProcessingStatus.PROCESSED,
            )
            session.add(rec)
            session.flush()
            session.add(IncidentSource(incident_id=inc.id, source_record_id=rec.id, link_reason="r", linked_at=now))
        session.commit()
        session.refresh(inc)
        member = _incident_to_cluster_member(inc)
    assert [a["title"] for a in member.articles] == ["article 5h", "article 3h", "article 1h"]
