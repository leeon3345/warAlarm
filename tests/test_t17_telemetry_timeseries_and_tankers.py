"""Offline regression tests for Korea tanker classification/priority and 24h/48h/7d/30d telemetry time-series."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.api.schemas.status import TelemetryTimeseriesResponse
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import TelemetrySnapshot
from war_alarm.db.repositories import (
    query_telemetry_timeseries,
    record_telemetry_snapshot_if_due,
)
from war_alarm.domain.keys import utc_now
from war_alarm.monitoring import telemetry_signals as ts_mod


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


def test_korea_aisstream_prioritizes_korea_tankers_and_computes_strategic_counts() -> None:
    """In Korea mode, KR/foreign tankers and warships must not be dropped past the 150-vessel cap."""
    store: dict[str, dict[str, Any]] = {}
    # Populate 180 Chinese/Korean cargo & fishing vessels so a naive nationality sort would crowd out KR tankers
    for i in range(180):
        mmsi = f"41200{i:04d}"
        store[mmsi] = {
            "mmsi": mmsi,
            "flag_country": "중국",
            "flag_code": "CN",
            "ship_name": f"CN FISH {i}",
            "ship_type": "어선",
            "lat": 35.5,
            "lon": 124.5,
            "sog_kts": 6.0,
            "cog_deg": 90.0,
            "is_chinese": True,
            "_last_seen": 100.0,
        }
    store["440111222"] = {
        "mmsi": "440111222",
        "flag_country": "대한민국",
        "flag_code": "KR",
        "ship_name": "KOREA CHEM STAR",
        "ship_type": "유조선·케미컬",
        "lat": 35.1,
        "lon": 129.0,
        "sog_kts": 12.5,
        "cog_deg": 180.0,
        "is_chinese": False,
        "_last_seen": 100.0,
    }
    store["440999888"] = {
        "mmsi": "440999888",
        "flag_country": "대한민국",
        "flag_code": "KR",
        "ship_name": "KCG PATROL 3001",
        "ship_type": "군함·경비함",
        "lat": 37.4,
        "lon": 126.2,
        "sog_kts": 18.0,
        "cog_deg": 270.0,
        "is_chinese": False,
        "_last_seen": 100.0,
    }

    summary = ts_mod._summarize_vessel_store(store, connected=True, area_mode="korea")
    assert summary["aisstream_sample_count"] == 182
    assert summary["tanker_count"] == 1
    assert summary["korea_tanker_count"] == 1
    assert summary["tanker_flag_breakdown"] == [{"country": "대한민국", "flag_code": "KR", "count": 1}]
    assert summary["warship_count"] == 1
    assert "유조선/케미컬 1(한국 1)" in summary["aisstream_note"]
    returned_mmsis = [v["mmsi"] for v in summary["live_vessels"]]
    assert "440111222" in returned_mmsis
    assert "440999888" in returned_mmsis
    assert returned_mmsis.index("440999888") < 5
    assert returned_mmsis.index("440111222") < 5


def test_gfw_yellow_sea_builds_30d_daily_series_for_trend_charts() -> None:
    """GFW 4Wings parser extracts 35-day daily series while keeping 7d and 1d hotspot fields intact."""
    ts_mod.clear_telemetry_signal_cache()
    now = utc_now()
    dates = [(now - timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(25, 2, -1)]
    seen_ranges: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if "gateway.api.globalfishingwatch.org" in str(request.url):
            seen_ranges.append(str(request.url.params.get("date-range") or ""))
            ds = str(request.url.params.get("datasets[0]") or "")
            if "sar-presence" in ds:
                rows = [
                    {"date": d, "lat": 36.1, "lon": 124.2, "flag": "", "detections": 3 + (i % 4), "vesselIDs": 3}
                    for i, d in enumerate(dates)
                ]
                return httpx.Response(200, json={"entries": [{"public-global-sar-presence:latest": rows}]})
            rows = [
                {"date": d, "lat": 36.0, "lon": 124.1, "flag": "CHN", "hours": 40.0 + i * 2.0, "vesselIDs": 12}
                for i, d in enumerate(dates)
            ]
            return httpx.Response(200, json={"entries": [{"public-global-fishing-effort:latest": rows}]})
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        gfw = ts_mod._fetch_gfw_yellow_sea_vessels(
            client,
            token="test-gfw-token",
            now_utc=now,
            force_refresh=True,
            use_cache=False,
        )

    assert len(seen_ranges) >= 1
    daily = gfw["gfw_daily_series"]
    assert len(daily) == len(dates)
    assert daily[0]["date"] == dates[0]
    assert daily[-1]["chn_fishing_hours"] > daily[0]["chn_fishing_hours"]
    assert daily[-1]["sar_dark_detections"] >= 3
    assert daily[-1]["sar_total_detections"] >= daily[-1]["sar_dark_detections"]  # T21: denominator of the dark ratio


def test_telemetry_snapshot_persistence_and_anomaly_detection(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Snapshots respect interval/retention guards, aggregate across windows, and flag spikes."""
    now = utc_now()
    base_payload = {
        "overall_level": "normal",
        "elevated_count": 0,
        "signals": [
            {"key": "brent_crude", "numeric_value": 74.5},
            {"key": "usd_krw", "numeric_value": 1392.0},
            {"key": "kospi", "numeric_value": 2480.0},
            {"key": "noaa_space_weather", "numeric_value": 2.0},
        ],
        "korea_telemetry": {
            "military_korea_count": 2,
            "military_global_total": 42,
            "civilian_total": 120,
            "gps_low_nacp_count": 0,
            "gps_checked_count": 5,
            "earthquakes": [],
            "vessels": {
                "coastal_ais_count": 410,
                "aisstream_sample_count": 35,
                "tanker_count": 4,
                "korea_tanker_count": 2,
                "warship_count": 1,
                "gfw_configured": False,
            },
        },
    }

    with sqlite_session_factory() as session:
        # 1. Seed baseline points across 30d/7d/48h/24h (and one expired 100d old point to test pruning)
        old_snap = TelemetrySnapshot(
            scope="korea_impact",
            recorded_at=now - timedelta(days=100),
            military_count=1,
        )
        session.add(old_snap)
        for days_ago in (20, 10, 4, 2):
            assert record_telemetry_snapshot_if_due(
                session,
                scope="korea_impact",
                payload=base_payload,
                min_interval_sec=600,
                retention_days=90,
                now=now - timedelta(days=days_ago),
            ) is not None
        for hrs_ago in range(10, 0, -1):
            snap_ts = now - timedelta(hours=hrs_ago)
            inserted = record_telemetry_snapshot_if_due(
                session,
                scope="korea_impact",
                payload=base_payload,
                min_interval_sec=600,
                retention_days=90,
                now=snap_ts,
            )
            assert inserted is not None

        # Duplicate within 600s is skipped
        skipped = record_telemetry_snapshot_if_due(
            session,
            scope="korea_impact",
            payload=base_payload,
            min_interval_sec=600,
            retention_days=90,
            now=now - timedelta(minutes=55),
        )
        assert skipped is None

        # Insert an abnormal military & tanker spike at `now`
        spike_payload = {
            **base_payload,
            "elevated_count": 2,
            "korea_telemetry": {
                **base_payload["korea_telemetry"],
                "military_korea_count": 9,
                "gps_low_nacp_count": 3,
                "vessels": {
                    **base_payload["korea_telemetry"]["vessels"],
                    "tanker_count": 11,
                    "korea_tanker_count": 6,
                },
            },
        }
        spike_snap = record_telemetry_snapshot_if_due(
            session,
            scope="korea_impact",
            payload=spike_payload,
            min_interval_sec=600,
            retention_days=90,
            now=now,
        )
        assert spike_snap is not None
        session.commit()

    with sqlite_session_factory() as session:
        # Verify old 100-day snapshot was pruned
        for win in ("24h", "48h", "7d", "30d"):
            res = query_telemetry_timeseries(
                session,
                scope="korea_impact",
                window=win,
                now=now,
                gfw_daily_series=[
                    {"date": "2026-11-18", "chn_fishing_hours": 100.0, "chn_cell_count": 10, "sar_dark_detections": 5},
                    {"date": "2026-11-19", "chn_fishing_hours": 240.0, "chn_cell_count": 18, "sar_dark_detections": 14},
                ],
                market_history_30d={
                    "2026-11-16": {
                        "brent_crude": 72.0,
                        "usd_krw": 1334.0,
                        "kospi": 2470.0,
                        "dxy": 104.0,
                        "eur_usd": 1.0600,
                        "usd_jpy": 152.5,
                        "usd_cny": 7.2100,
                        "gbp_usd": 1.2700,
                        "usd_rub": 98.5,
                    },
                    "2026-11-17": {
                        "brent_crude": 72.1,
                        "usd_krw": 1334.5,
                        "kospi": 2468.0,
                        "dxy": 104.1,
                        "eur_usd": 1.0595,
                        "usd_jpy": 152.8,
                        "usd_cny": 7.2150,
                        "gbp_usd": 1.2690,
                        "usd_rub": 98.7,
                    },
                    "2026-11-18": {
                        "brent_crude": 72.0,
                        "usd_krw": 1334.2,
                        "kospi": 2472.0,
                        "dxy": 104.2,
                        "eur_usd": 1.0590,
                        "usd_jpy": 152.7,
                        "usd_cny": 7.2120,
                        "gbp_usd": 1.2685,
                        "usd_rub": 98.6,
                    },
                    "2026-11-19": {
                        "brent_crude": 76.5,
                        "usd_krw": 1347.3,
                        "kospi": 2310.0,
                        "dxy": 106.4,
                        "eur_usd": 1.0410,
                        "usd_jpy": 156.2,
                        "usd_cny": 7.3100,
                        "gbp_usd": 1.2490,
                        "usd_rub": 103.5,
                    },
                },
            )
            validated = TelemetryTimeseriesResponse(**res)
            assert validated.sample_count == (11 if win == "24h" else (12 if win == "48h" else (13 if win == "7d" else 15)))
            assert validated.summaries["military_count"].current == 9.0
            assert validated.summaries["military_count"].anomaly_level == "spike"
            assert validated.summaries["korea_tanker_count"].current == 6.0
            assert validated.summaries["korea_tanker_count"].anomaly_level == "spike"
            assert validated.summaries["gfw_chn_fishing_hours"].current == 240.0
            assert validated.summaries["gfw_chn_fishing_hours"].anomaly_level == "spike"
            # Small +1.0% FX drift must stay 'normal' instead of false spike alert
            assert validated.summaries["usd_krw"].anomaly_level == "normal"
            assert validated.summaries["kospi"].current == 2310.0
            assert validated.summaries["eur_usd"].current == 1.041
            assert validated.summaries["usd_rub"].current == 103.5
            assert len(validated.market_series) == 4


@pytest.mark.anyio
async def test_telemetry_history_endpoint_and_dashboard_ui(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """`/api/v1/status/signals/history` returns valid time-series JSON and dashboard renders tanker & chart UI."""
    now = utc_now()
    with sqlite_session_factory() as session:
        session.add(
            TelemetrySnapshot(
                scope="korea_impact",
                recorded_at=now - timedelta(hours=2),
                military_count=2,
                tanker_count=3,
                korea_tanker_count=1,
            )
        )
        session.add(
            TelemetrySnapshot(
                scope="korea_impact",
                recorded_at=now - timedelta(minutes=10),
                military_count=5,
                tanker_count=7,
                korea_tanker_count=4,
            )
        )
        session.commit()

    settings = Settings(environment="testing")
    app = create_app(settings=settings)
    app.state.engine = sqlite_session_factory.kw["bind"]
    app.state.session_factory = sqlite_session_factory
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        hist = await client.get("/api/v1/status/signals/history?scope=korea_impact&window=48h")
        assert hist.status_code == 200
        body = TelemetryTimeseriesResponse(**hist.json())
        assert body.window == "48h"
        assert body.sample_count == 2
        assert body.summaries["korea_tanker_count"].current == 4.0

        page = await client.get("/")
        assert page.status_code == 200
        html = page.text
        assert 'id="toggle-tankers-only"' in html
        assert 'id="telemetry-timeseries-panel"' in html
        assert 'data-ts-window="24h"' in html
        assert 'data-ts-window="48h"' in html
        assert 'data-ts-window="7d"' in html
        assert 'data-ts-window="30d"' in html
        assert 'id="ts-trend-canvas"' in html

    tpl = Path("src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    assert "v.ship_type ? shipTypeColor(v.ship_type) : flagColor" in tpl
    assert "한반도 AIS 선종·국적" in tpl
    assert "tanker_flag_breakdown" in tpl
    assert "selectTankerCountry" in tpl
    assert "코스피 (KOSPI)" in tpl
    assert "유로 (EUR/USD)" in tpl
    assert "루블 (USD/RUB)" in tpl
    assert "글로벌 주요 통화" in tpl
    assert "layer-toggle-nuclear" in tpl
    assert "KOREA_NUCLEAR_PLANTS" in tpl
    assert "GLOBAL_NUCLEAR_PLANTS" in tpl
    assert "sidebar-vessel-search-input" in tpl
    assert "syncTsWindowButtonsForTab" in tpl
    assert "천연가스·LNG (NG=F)" in tpl
    assert "스위스 프랑 (USD/CHF)" in tpl
    assert "급락 경보" in tpl
    assert "평소 대비 하락" in tpl
    assert "고리 원자력본부" in tpl
    assert "새울 원자력본부" in tpl


def test_aisstream_static_meta_cached_and_korea_bbox_expanded() -> None:
    """Static ship_name & ship_type persist across subsequent AISStream position reports."""
    ts_mod._AISSTREAM_STATIC_META.clear()
    kr_box = ts_mod._AISSTREAM_BBOX_PRESETS["korea"][0]
    assert kr_box[0][0] <= 30.0 and kr_box[1][0] >= 41.0
    store: dict[str, dict[str, Any]] = {}
    ts_mod._ingest_aisstream_message(
        {
            "MetaData": {"MMSI": "440123456", "ShipName": "HANARO PASSENGER", "latitude": 35.1, "longitude": 129.0},
            "Message": {"ShipStaticData": {"UserID": 440123456, "Type": 60, "Name": "HANARO PASSENGER"}},
        },
        store,
        now_mono=10.0,
    )
    assert store["440123456"]["ship_type"] == "여객선"
    fresh_store: dict[str, dict[str, Any]] = {}
    ts_mod._ingest_aisstream_message(
        {
            "MetaData": {"MMSI": "440123456", "latitude": 35.2, "longitude": 129.1},
            "Message": {"PositionReport": {"UserID": 440123456, "Sog": 14.2, "Cog": 45.0}},
        },
        fresh_store,
        now_mono=20.0,
    )
    assert fresh_store["440123456"]["ship_type"] == "여객선"
    assert fresh_store["440123456"]["ship_name"] == "HANARO PASSENGER"


def test_market_history_24h_48h_hourly_labels_korea_and_global(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """24h and 48h market time-series use hourly interval=1h points with MM/DD HH:00 labels for both Korea and Global."""
    ts_mod.clear_telemetry_signal_cache()
    now = utc_now().replace(minute=0, second=0, microsecond=0)
    hourly_epochs = [int((now - timedelta(hours=h)).timestamp()) for h in range(55, -1, -1)]
    seen_queries: list[str] = []

    def _yahoo_hourly_handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(str(request.url.query, "utf-8") if isinstance(request.url.query, bytes) else str(request.url.query))
        url_str = str(request.url)
        if "%5EKS11" in url_str or "^KS11" in url_str:
            # Simulate daytime-only KOSPI ticks every 3rd hour to verify forward-fill across all 24/48 hours
            closes = [2500.0 + i if i % 3 == 0 else None for i in range(len(hourly_epochs))]
        else:
            closes = [104.10 + (i * 0.01) for i in range(len(hourly_epochs))]
        return httpx.Response(
            200,
            json={
                "chart": {
                    "result": [
                        {
                            "timestamp": hourly_epochs,
                            "indicators": {"quote": [{"close": closes}]},
                        }
                    ]
                }
            },
        )

    with sqlite_session_factory() as session:
        hourly_hist = ts_mod.fetch_market_history_30d(
            transport=httpx.MockTransport(_yahoo_hourly_handler),
            use_cache=False,
            window="24h",
        )
        assert any("interval=1h" in q for q in seen_queries)
        assert len(hourly_hist) == 56

        for scope in ("korea_impact", "global"):
            res_24 = query_telemetry_timeseries(
                session,
                scope=scope,
                window="24h",
                now=now,
                market_history_30d=hourly_hist,
            )
            val_24 = TelemetryTimeseriesResponse(**res_24)
            assert len(val_24.market_series) == 24
            assert all(":" in pt.label for pt in val_24.market_series)
            assert all(pt.kospi is not None and pt.dxy is not None for pt in val_24.market_series)

            res_48 = query_telemetry_timeseries(
                session,
                scope=scope,
                window="48h",
                now=now,
                market_history_30d=hourly_hist,
            )
            val_48 = TelemetryTimeseriesResponse(**res_48)
            assert len(val_48.market_series) == 48
            assert all(":" in pt.label for pt in val_48.market_series)
            assert all(pt.kospi is not None and pt.dxy is not None for pt in val_48.market_series)


def test_telemetry_snapshot_zero_vessel_carry_forward_and_inplace_upgrade(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """Worker snapshots without AISStream (0 vessels) carry forward recent vessel counts or get upgraded in-place by API."""
    now = utc_now()
    zero_vessel_payload = {
        "overall_level": "normal",
        "elevated_count": 0,
        "signals": [{"key": "brent_crude", "numeric_value": 86.5}],
        "korea_telemetry": {
            "military_korea_count": 2,
            "vessels": {
                "aisstream_configured": False,
                "aisstream_sample_count": 0,
                "tanker_count": 0,
                "korea_tanker_count": 0,
                "warship_count": 0,
            },
        },
    }
    live_vessel_payload = {
        "overall_level": "normal",
        "elevated_count": 0,
        "signals": [{"key": "brent_crude", "numeric_value": 86.6}],
        "korea_telemetry": {
            "military_korea_count": 2,
            "vessels": {
                "aisstream_configured": True,
                "aisstream_sample_count": 131,
                "tanker_count": 12,
                "korea_tanker_count": 3,
                "warship_count": 1,
            },
        },
    }

    with sqlite_session_factory() as session:
        # 1. Worker inserts initial snapshot with 0 vessels
        snap1 = record_telemetry_snapshot_if_due(
            session,
            scope="korea_impact",
            payload=zero_vessel_payload,
            min_interval_sec=600,
            now=now - timedelta(minutes=20),
        )
        assert snap1 is not None
        assert snap1.aisstream_sample_count == 0

        # 2. API calls 30s later (< 600s) with 131 live vessels -> returns None (within interval) but upgrades snap1 in-place!
        skipped = record_telemetry_snapshot_if_due(
            session,
            scope="korea_impact",
            payload=live_vessel_payload,
            min_interval_sec=600,
            now=now - timedelta(minutes=19, seconds=30),
        )
        assert skipped is None
        assert snap1.aisstream_sample_count == 131
        assert snap1.tanker_count == 12
        assert snap1.korea_tanker_count == 3

        # 3. 15 minutes later, worker runs again with 0 vessels -> carries forward 131 vessels instead of dropping to 0
        snap2 = record_telemetry_snapshot_if_due(
            session,
            scope="korea_impact",
            payload=zero_vessel_payload,
            min_interval_sec=600,
            now=now,
        )
        assert snap2 is not None
        assert snap2.aisstream_sample_count == 131
        assert snap2.tanker_count == 12
        assert snap2.korea_tanker_count == 3


def test_p2_aisstream_redis_shared_cache_persists_across_warmup_and_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-2: AISStream vessel summary is cached in Redis and shared with warming-up API or unconfigured worker."""
    from war_alarm.api.cache import InMemoryRedisClient

    fake_redis = InMemoryRedisClient()
    sample_msgs = [
        {
            "MetaData": {
                "MMSI": "440300111",
                "ShipName": "KOREA ENERGY",
                "latitude": 35.05,
                "longitude": 129.10,
                "time_utc": "2026-11-24 09:00:00 UTC",
            },
            "Message": {
                "ShipStaticData": {"UserID": 440300111, "Type": 80, "Name": "KOREA ENERGY"},
                "PositionReport": {"UserID": 440300111, "Sog": 12.4, "Cog": 180.0},
            },
        }
    ]
    monkeypatch.setattr(ts_mod, "_collect_aisstream_messages", lambda key, sample_seconds=3.0: sample_msgs)

    # 1. API fetches live vessels and writes summary to Redis
    live_summary = ts_mod._fetch_aisstream_korea_vessels(
        api_key="test-ais-key",
        area_mode="korea",
        use_redis_cache=True,
        redis_client=fake_redis,
    )
    assert live_summary["aisstream_sample_count"] == 1
    assert live_summary["tanker_count"] == 1
    assert live_summary["korea_tanker_count"] == 1

    # 2. Worker (api_key=None) reads the exact live summary from Redis instead of returning 0
    worker_summary = ts_mod._fetch_aisstream_korea_vessels(
        api_key=None,
        area_mode="korea",
        use_redis_cache=True,
        redis_client=fake_redis,
    )
    assert worker_summary["aisstream_configured"] is True
    assert worker_summary["aisstream_sample_count"] == 1
    assert worker_summary["tanker_count"] == 1
    assert worker_summary["korea_tanker_count"] == 1

    # 3. API warmup after restart (0 messages collected yet) falls back to Redis summary instead of 0
    monkeypatch.setattr(ts_mod, "_collect_aisstream_messages", lambda key, sample_seconds=3.0: [])
    warmup_summary = ts_mod._fetch_aisstream_korea_vessels(
        api_key="test-ais-key",
        area_mode="korea",
        use_redis_cache=True,
        redis_client=fake_redis,
    )
    assert warmup_summary["aisstream_sample_count"] == 1
    assert warmup_summary["live_vessels"][0]["ship_name"] == "KOREA ENERGY"
