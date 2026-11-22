#!/usr/bin/env python3
"""Offline local execution and smoke-verification runner for WarAlarm.

Runs the complete WarAlarm stack without external internet access, PostgreSQL, or
live cloud dependencies (unless explicitly targeted via flags):
  1. Initializes a clean SQLite database via Alembic migrations (never modifies root demo.db)
  2. Seeds default OSINT sources and source_state rows
  3. Feeds offline synthetic RSS 2.0 XML via httpx.MockTransport across Stage 1 -> Stage 4
  4. Runs PipelineOrchestrator watchdog health check
  5. Boots FastAPI (`create_app`) with `memory://` fail-open L2 cache (or custom Redis URL)
  6. Either runs full HTTP endpoint smoke checks (`--smoke`, default) or serves UI/API (`--serve`)
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
from xml.sax.saxutils import escape

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import httpx
from sqlalchemy import func, select

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from war_alarm.api.app import create_app  # noqa: E402
from war_alarm.collector.http_client import SafeHTTPFetcher  # noqa: E402
from war_alarm.collector.rss_adapter import RSSCollectorAdapter  # noqa: E402
from war_alarm.collector.scheduler import CollectionScheduler  # noqa: E402
from war_alarm.collector.seed import seed_default_sources  # noqa: E402
from war_alarm.collector.service import SourceCollectionService  # noqa: E402
from war_alarm.config import Settings  # noqa: E402
from war_alarm.db.models import AlertDelivery, AlertOutbox, CollectionRun, Incident, Source  # noqa: E402
from war_alarm.db.session import create_db_engine, create_session_factory, session_scope  # noqa: E402
from war_alarm.orchestrator.scheduler import PipelineOrchestrator  # noqa: E402
from war_alarm.worker import UnifiedPipelineWorker  # noqa: E402

FORBIDDEN_DEMO_DB = (REPO_ROOT / "demo.db").resolve()


def _guard_db_path(db_path: Path) -> Path:
    resolved = db_path.resolve()
    if resolved == FORBIDDEN_DEMO_DB:
        raise ValueError(
            f"Refusing to mutate protected repository artifact {FORBIDDEN_DEMO_DB}. "
            "Pass a separate --db-path or omit it to use an ephemeral directory."
        )
    return resolved


def _rss_document(
    *,
    channel_title: str,
    channel_link: str,
    items: list[dict[str, str]],
) -> bytes:
    rendered_items: list[str] = []
    for item in items:
        rendered_items.append(
            "    <item>\n"
            f"      <title>{escape(item['title'])}</title>\n"
            f"      <link>{escape(item['link'])}</link>\n"
            f"      <guid isPermaLink=\"true\">{escape(item['link'])}</guid>\n"
            f"      <pubDate>{escape(item['pub_date'])}</pubDate>\n"
            f"      <description>{escape(item['description'])}</description>\n"
            "    </item>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>{escape(channel_title)}</title>\n"
        f"    <link>{escape(channel_link)}</link>\n"
        f"    <description>{escape(channel_title)} offline mock feed</description>\n"
        + "\n".join(rendered_items)
        + ("\n" if rendered_items else "")
        + "  </channel>\n"
        "</rss>\n"
    )
    return xml.encode("utf-8")


def build_offline_rss_transport(now_utc: datetime | None = None) -> httpx.MockTransport:
    """Create a deterministic offline httpx.MockTransport covering all seeded feeds."""
    ref_time = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pub_20m = format_datetime(ref_time - timedelta(minutes=20))
    pub_15m = format_datetime(ref_time - timedelta(minutes=15))
    pub_10m = format_datetime(ref_time - timedelta(minutes=10))
    pub_8m = format_datetime(ref_time - timedelta(minutes=8))

    yonhap_body = _rss_document(
        channel_title="연합뉴스 북한·안보 (Mock)",
        channel_link="https://www.yna.co.kr/rss/northkorea.xml",
        items=[
            {
                "title": "[긴급] 연평도 서해 북방한계선 인근 해안포 사격 포착 및 주민 대피령",
                "link": "https://www.yna.co.kr/view/mock-ak1",
                "pub_date": pub_20m,
                "description": (
                    "합동참모본부는 인천 옹진군 연평도 서방 NLL 인근에서 해안포 포격 징후를 포착해 "
                    "주민 대피령과 즉각 대응 태세를 발령했다고 밝혔다."
                ),
            },
            {
                "title": "[속보] 합참 '경기도 오산·평택 일대 탄도미사일 요격 대비 경계태세 2급 격상'",
                "link": "https://www.yna.co.kr/view/mock-ak2",
                "pub_date": pub_10m,
                "description": (
                    "군 당국은 경기도 오산 기지와 평택 일대 방공 포대에 탄도미사일 경보 및 "
                    "요격 대비 태세 격상을 하달했다."
                ),
            },
            {
                "title": "유럽 중앙은행 통화정책 회의, 기준금리 동결 시사",
                "link": "https://www.yna.co.kr/view/mock-noise1",
                "pub_date": pub_15m,
                "description": "프랑크푸르트에서 열린 회의에서 물가 안정 기조를 재확인했다.",
            },
        ],
    )

    dvids_body = _rss_document(
        channel_title="DVIDS Military Newswire (Mock)",
        channel_link="https://www.dvidshub.net/rss/news",
        items=[
            {
                "title": "USFK and 8th Army issue force protection ballistic missile readiness alert at Osan and Seoul",
                "link": "https://www.dvidshub.net/news/mock-usfk-001",
                "pub_date": pub_8m,
                "description": (
                    "U.S. Forces Korea elevated force protection posture across Osan Air Base and Seoul "
                    "following ballistic missile launch detection on the Korean Peninsula."
                ),
            },
        ],
    )

    cisa_body = _rss_document(
        channel_title="U.S. CISA Cybersecurity Advisories (Mock)",
        channel_link="https://www.cisa.gov/cybersecurity-advisories/all.xml",
        items=[
            {
                "title": "CISA Releases Critical Cybersecurity Advisory on Cloud Edge Zero-Day Ransomware",
                "link": "https://www.cisa.gov/news-events/alerts/mock-cisa-001",
                "pub_date": pub_15m,
                "description": (
                    "CISA warned critical infrastructure operators to patch an actively exploited "
                    "zero-day ransomware vulnerability affecting global cloud edge gateways."
                ),
            },
        ],
    )

    who_body = _rss_document(
        channel_title="WHO Health News & Emergencies (Mock)",
        channel_link="https://www.who.int/rss-feeds/news-english.xml",
        items=[
            {
                "title": "Public health emergency surveillance heightened over avian influenza outbreak",
                "link": "https://www.who.int/emergencies/disease-outbreak-news/mock-who-001",
                "pub_date": pub_15m,
                "description": (
                    "World Health Organization emergency teams reported cross-border avian influenza "
                    "outbreak monitoring and international travel quarantine advisories."
                ),
            },
        ],
    )

    fed_body = _rss_document(
        channel_title="Federal Reserve Press Releases (Mock)",
        channel_link="https://www.federalreserve.gov/feeds/press_all.xml",
        items=[
            {
                "title": "Federal Reserve activates emergency liquidity swap lines amid dollar funding squeeze",
                "link": "https://www.federalreserve.gov/newsevents/pressreleases/mock-fed-001.htm",
                "pub_date": pub_10m,
                "description": (
                    "Central banks coordinated emergency liquidity swap facilities to stabilize global "
                    "short-term dollar funding markets."
                ),
            },
        ],
    )

    un_body = _rss_document(
        channel_title="UN News Peace and Security (Mock)",
        channel_link="https://news.un.org/feed/subscribe/en/news/topic/peace-and-security/feed/rss.xml",
        items=[
            {
                "title": "Ballistic missile strikes reported in Strait of Hormuz threatening South Korean tankers",
                "link": "https://news.un.org/en/story/mock-un-hormuz-001",
                "pub_date": pub_8m,
                "description": (
                    "Maritime monitors confirmed anti-ship ballistic missile attacks in the Strait of Hormuz, "
                    "disrupting oil transit corridors used by South Korean energy importers."
                ),
            },
        ],
    )

    kdca_body = _rss_document(
        channel_title="질병관리청 (KDCA 보도자료 Mock)",
        channel_link="https://www.kdca.go.kr/kdcaBbs/kdca/41/rssList.do?row=50",
        items=[
            {
                "title": "부산 항만 검역서 콜레라 환자 확인, 법정감염병 방역 강화",
                "link": "/bbs/kdca/41/313518/artclView.do",
                "pub_date": pub_8m,
                "description": (
                    "질병관리청은 부산 검역 관리지역에서 콜레라 환자가 확인돼 감염병 유행 차단과 예방수칙 준수를 당부했다."
                ),
            },
        ],
    )

    krcert_body = _rss_document(
        channel_title="KISA 보호나라 (KrCERT 보안공지 Mock)",
        channel_link="https://knvd.krcert.or.kr/rss/security/notice",
        items=[
            {
                "title": "긴급 보안 권고: 원격 코드 실행 취약점 보안 업데이트 권고",
                "link": "https://knvd.krcert.or.kr/info/vuln/notice/detail?id=mock-krcert-001",
                "pub_date": pub_8m,
                "description": (
                    "한국인터넷진흥원 보호나라는 원격 코드 실행 위험에 따른 긴급 보안 업데이트 권고를 공지했다."
                ),
            },
        ],
    )

    mois_body = _rss_document(
        channel_title="행정안전부 (MOIS 재난·안전 보도자료 Mock)",
        channel_link="https://www.mois.go.kr/gpms/view/jsp/rss/rss.jsp?ctxCd=1012",
        items=[
            {
                "title": "경북 의성군 산불 대응 2단계 발령 및 주민 대피 지원",
                "link": "https://www.mois.go.kr/frt/bbs/mock-mois-001",
                "pub_date": pub_8m,
                "description": (
                    "행정안전부는 경북 산불 확산에 따라 산불 대응 2단계를 가동하고 인근 주민 대피 및 안전 조치를 지시했다."
                ),
            },
        ],
    )

    yna_society_body = _rss_document(
        channel_title="연합뉴스 (사회·재난·기상특보 Mock)",
        channel_link="https://www.yna.co.kr/rss/society.xml",
        items=[
            {
                "title": "전북 고창·부안군에 대설주의보 발령",
                "link": "https://www.yna.co.kr/view/mock-soc-001",
                "pub_date": pub_8m,
                "description": (
                    "기상청은 전북 서해안 일대에 대설주의보를 발령하고 시설물 피해 예방을 당부했다."
                ),
            },
        ],
    )

    empty_feed = _rss_document(
        channel_title="WarAlarm Offline Quiet Feed",
        channel_link="https://example.invalid/rss.xml",
        items=[],
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        headers = {"Content-Type": "application/rss+xml; charset=utf-8", "ETag": '"mock-v1"'}
        if "yna.co.kr/rss/northkorea.xml" in url_str:
            return httpx.Response(200, content=yonhap_body, headers=headers)
        if "yna.co.kr/rss/society.xml" in url_str:
            return httpx.Response(200, content=yna_society_body, headers=headers)
        if "dvidshub.net" in url_str:
            return httpx.Response(200, content=dvids_body, headers=headers)
        if "cisa.gov" in url_str:
            return httpx.Response(200, content=cisa_body, headers=headers)
        if "who.int" in url_str:
            return httpx.Response(200, content=who_body, headers=headers)
        if "federalreserve.gov" in url_str:
            return httpx.Response(200, content=fed_body, headers=headers)
        if "news.un.org" in url_str:
            return httpx.Response(200, content=un_body, headers=headers)
        if "kdca.go.kr" in url_str:
            return httpx.Response(200, content=kdca_body, headers=headers)
        if "knvd.krcert.or.kr" in url_str:
            return httpx.Response(200, content=krcert_body, headers=headers)
        if "mois.go.kr" in url_str:
            return httpx.Response(200, content=mois_body, headers=headers)
        return httpx.Response(200, content=empty_feed, headers=headers)

    return httpx.MockTransport(_handler)


def run_alembic_upgrade(database_url: str) -> None:
    """Apply Alembic migrations up to head against the specified database URL."""
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    alembic_command.upgrade(cfg, "head")


def build_local_settings(
    *,
    database_url: str,
    redis_url: str = "memory://",
    redis_cache_enabled: bool = True,
) -> Settings:
    """Instantiate local non-production Settings for offline execution."""
    return Settings(
        environment="development",
        database_url=database_url,
        test_database_url="postgresql+psycopg://localhost:5432/war_alarm_test",
        restore_drill_database_url="postgresql+psycopg://localhost:5433/war_alarm_drill_test",
        alert_channels=["mock"],
        redis_cache_enabled=redis_cache_enabled,
        redis_url=redis_url,
        heartbeat_enabled=False,
        fulltext_fetch_enabled=False,
    )


def seed_and_run_pipeline(
    settings: Settings,
    *,
    max_ticks: int = 12,
    now_utc: datetime | None = None,
) -> tuple[Any, Any, dict[str, Any]]:
    """Upgrade DB schema, seed sources, and execute offline Stage 1-4 + watchdog."""
    run_alembic_upgrade(settings.database_url)
    engine = create_db_engine(settings)
    session_factory = create_session_factory(engine)

    with session_scope(session_factory) as session:
        seeded_ids = seed_default_sources(session)

    transport = build_offline_rss_transport(now_utc=now_utc)
    fetcher = SafeHTTPFetcher(settings=settings, transport=transport)
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)
    collection_svc = SourceCollectionService(adapter=adapter, settings=settings)
    scheduler = CollectionScheduler(
        session_factory=session_factory,
        service=collection_svc,
        settings=settings,
    )
    worker = UnifiedPipelineWorker(
        session_factory=session_factory,
        settings=settings,
        scheduler=scheduler,
    )

    ticks_executed = 0
    collection_executed = 0
    records_normalized = 0
    incidents_created = 0
    incidents_merged = 0
    alerts_sent = 0
    consecutive_idle = 0

    for _ in range(max_ticks):
        res = worker.run_tick(batch_size=50)
        ticks_executed += 1
        collection_executed += res.collection_executed
        records_normalized += res.records_normalized
        incidents_created += res.incidents_created
        incidents_merged += res.incidents_merged
        alerts_sent += res.alerts_sent

        if (
            res.collection_executed == 0
            and res.records_normalized == 0
            and res.incidents_created == 0
            and res.incidents_merged == 0
            and res.alerts_sent == 0
        ):
            consecutive_idle += 1
            if consecutive_idle >= 1:
                break
        else:
            consecutive_idle = 0

    orchestrator = PipelineOrchestrator(
        settings=settings,
        session_factory=session_factory,
    )
    watchdog_res = orchestrator.run_job("watchdog")

    with session_scope(session_factory) as session:
        total_sources = session.scalar(select(func.count()).select_from(Source)) or 0
        total_collection_runs = session.scalar(select(func.count()).select_from(CollectionRun)) or 0
        total_incidents = session.scalar(select(func.count()).select_from(Incident)) or 0
        map_incidents = (
            session.scalar(
                select(func.count()).select_from(Incident).where(Incident.map_eligible.is_(True))
            )
            or 0
        )
        total_outbox = session.scalar(select(func.count()).select_from(AlertOutbox)) or 0
        total_deliveries = session.scalar(select(func.count()).select_from(AlertDelivery)) or 0

    pipeline_summary = {
        "seeded_sources_count": len(seeded_ids),
        "ticks_executed": ticks_executed,
        "collection_executed": collection_executed,
        "records_normalized": records_normalized,
        "incidents_created": incidents_created,
        "incidents_merged": incidents_merged,
        "alerts_sent": alerts_sent,
        "watchdog_status": watchdog_res.status.value,
        "db_counts": {
            "sources": total_sources,
            "collection_runs": total_collection_runs,
            "incidents": total_incidents,
            "map_eligible_incidents": map_incidents,
            "alert_outbox": total_outbox,
            "alert_deliveries": total_deliveries,
        },
    }
    return engine, session_factory, pipeline_summary


def verify_http_endpoints(settings: Settings) -> dict[str, Any]:
    """Boot create_app(settings) via ASGI AsyncClient and verify all key HTTP endpoints."""
    app = create_app(settings)

    async def _probe() -> tuple[
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
        httpx.Response,
    ]:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                live = await client.get("/health/live")
                ready = await client.get("/health/ready")
                status_resp = await client.get("/api/v1/status")
                sources_resp = await client.get("/api/v1/sources")
                incidents_resp = await client.get("/api/v1/incidents")
                map_first = await client.get("/api/v1/map/incidents")
                map_second = await client.get("/api/v1/map/incidents")
                metrics_resp = await client.get("/metrics")
                dashboard_resp = await client.get("/")
        return (
            live,
            ready,
            status_resp,
            sources_resp,
            incidents_resp,
            map_first,
            map_second,
            metrics_resp,
            dashboard_resp,
        )

    (
        live,
        ready,
        status_resp,
        sources_resp,
        incidents_resp,
        map_first,
        map_second,
        metrics_resp,
        dashboard_resp,
    ) = asyncio.run(_probe())

    for name, resp in (
        ("/health/live", live),
        ("/health/ready", ready),
        ("/api/v1/status", status_resp),
        ("/api/v1/sources", sources_resp),
        ("/api/v1/incidents", incidents_resp),
        ("/api/v1/map/incidents [1]", map_first),
        ("/api/v1/map/incidents [2]", map_second),
        ("/metrics", metrics_resp),
        ("/", dashboard_resp),
    ):
        if resp.status_code != 200:
            raise RuntimeError(f"Endpoint {name} returned HTTP {resp.status_code}: {resp.text[:300]}")

    status_json = status_resp.json()
    sources_json = sources_resp.json()
    incidents_json = incidents_resp.json()
    map_json = map_second.json()

    return {
        "health_live": live.json().get("status"),
        "health_ready": ready.json().get("status"),
        "system_status": status_json.get("status"),
        "database_status": status_json.get("database", {}).get("status"),
        "sources_returned": len(sources_json.get("sources", [])),
        "incidents_returned": len(incidents_json.get("items", [])),
        "map_incidents_returned": len(map_json.get("incidents", [])),
        "map_cache_headers": [
            map_first.headers.get("X-Redis-Cache"),
            map_second.headers.get("X-Redis-Cache"),
        ],
        "metrics_bytes": len(metrics_resp.text),
        "dashboard_bytes": len(dashboard_resp.text),
    }


def run_smoke(
    *,
    db_path: Path | None = None,
    redis_url: str = "memory://",
    reset_db: bool = False,
) -> dict[str, Any]:
    """Run an end-to-end offline local smoke verification and return structured summary."""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="war_alarm_smoke_")
        resolved_db = Path(temp_dir.name) / "war_alarm_smoke.db"
    else:
        resolved_db = _guard_db_path(db_path)
        resolved_db.parent.mkdir(parents=True, exist_ok=True)
        if reset_db and resolved_db.exists():
            resolved_db.unlink()

    settings = build_local_settings(
        database_url=f"sqlite:///{resolved_db}",
        redis_url=redis_url,
        redis_cache_enabled=True,
    )
    engine = None
    try:
        engine, _, pipeline_summary = seed_and_run_pipeline(settings)
        engine.dispose()
        engine = None
        http_summary = verify_http_endpoints(settings)
        return {
            "mode": "smoke",
            "database_url": f"sqlite:///{resolved_db}",
            "redis_url": redis_url,
            "pipeline": pipeline_summary,
            "http": http_summary,
        }
    finally:
        if engine is not None:
            engine.dispose()
        if temp_dir is not None:
            temp_dir.cleanup()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run WarAlarm offline local mock pipeline and FastAPI UI/API server."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--smoke",
        action="store_true",
        help="Run end-to-end offline smoke test and print JSON summary (default).",
    )
    mode_group.add_argument(
        "--serve",
        action="store_true",
        help="Populate offline mock data and serve FastAPI/SSR dashboard via uvicorn.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite file path (never pass root demo.db). Default: temp dir for --smoke, .cache/local_mock/war_alarm_local.db for --serve.",
    )
    parser.add_argument(
        "--redis-url",
        type=str,
        default="memory://",
        help="Redis URL or 'memory://' for local in-memory fail-open L2 cache (default: memory://).",
    )
    parser.add_argument(
        "--reset-db",
        action="store_true",
        help="Remove existing SQLite file at --db-path before initializing schema.",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host interface when using --serve (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="TCP port when using --serve (default: 8000).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.serve:
        import uvicorn

        target_db = _guard_db_path(
            args.db_path or (REPO_ROOT / ".cache" / "local_mock" / "war_alarm_local.db")
        )
        target_db.parent.mkdir(parents=True, exist_ok=True)
        if args.reset_db and target_db.exists():
            target_db.unlink()

        settings = build_local_settings(
            database_url=f"sqlite:///{target_db}",
            redis_url=args.redis_url,
            redis_cache_enabled=True,
        )
        engine, _, pipeline_summary = seed_and_run_pipeline(settings)
        engine.dispose()
        print(
            json.dumps(
                {
                    "mode": "serve",
                    "database_url": f"sqlite:///{target_db}",
                    "redis_url": args.redis_url,
                    "listen": f"http://{args.host}:{args.port}",
                    "pipeline": pipeline_summary,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        app = create_app(settings)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return 0

    summary = run_smoke(
        db_path=args.db_path,
        redis_url=args.redis_url,
        reset_db=args.reset_db,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
