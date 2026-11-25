"""T20 Step 6: public /about page. Numbers come from the DB / evidence file, never from the template."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Source, SourceRecord
from war_alarm.domain.enums import NormalizationStatus, ParserType, RecordProcessingStatus, SourceType
from war_alarm.web import about as about_data

TEMPLATES = Path(__file__).resolve().parents[1] / "src" / "war_alarm" / "web" / "templates"
CSS = Path(__file__).resolve().parents[1] / "src" / "war_alarm" / "web" / "static" / "css"


@pytest.fixture
def seeded(tmp_path: Path) -> Any:
    modified: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with factory() as session:
        for i in range(3):
            session.add(Source(id=f"s{i}", name=f"s{i}", url=f"https://example.test/{i}", source_type=SourceType.RSS,
                               parser_type=ParserType.RSS_ATOM, is_enabled=True))
        session.add(Source(id="off", name="off", url="https://example.test/off", source_type=SourceType.RSS,
                           parser_type=ParserType.RSS_ATOM, is_enabled=False))
        session.flush()
        for i in range(5):
            session.add(SourceRecord(source_id="s0", external_id=f"r{i}", title=f"t{i}", dedupe_key=f"d{i}",
                                     normalization_status=NormalizationStatus.NORMALIZED,
                                     processing_status=RecordProcessingStatus.PROCESSED))
        session.commit()
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't20a.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't20a_test.db'}",
        telemetry_snapshot_interval_sec=600,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    try:
        yield app, factory
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


def _stat(html: str, key: str) -> str | None:
    m = re.search(rf'data-card="{key}">\s*<div class="about-stat-value">([^<]+)</div>', html)
    return m.group(1) if m else None


@pytest.mark.anyio
async def test_about_is_public_and_numbers_match_the_database(seeded: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app, _ = seeded
    bench = tmp_path / "bench.txt"
    bench.write_text(
        "pre_t14_baseline: FP_map=4/6 (66.7%) ids=[1]\nt14_hybrid_gemini: FP_map=0/6 (0.0%) ids=[]\n", encoding="utf-8"
    )
    monkeypatch.setattr(about_data, "BENCHMARK_PATH", bench)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            resp = await client.get("/about")  # no auth header on purpose
            assert resp.status_code == 200
            html = resp.text
            assert "Signal before noise." in html and "상황판 열기 →" in html and "data-dashboard-link" in html
            assert _stat(html, "sources") == "3", "only enabled sources are counted"
            assert _stat(html, "records") == "5"
            assert _stat(html, "interval") == "10분"
            assert _stat(html, "benchmark") == "66.7% → 0%"
            assert "공개 신호만 집계합니다" in html and "공식 경보는 재난문자와 정부 발표를 우선하세요" in html


@pytest.mark.anyio
async def test_benchmark_card_is_hidden_when_the_evidence_file_is_missing(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, _ = seeded
    monkeypatch.setattr(about_data, "BENCHMARK_PATH", tmp_path / "does-not-exist.txt")
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            html = (await client.get("/about")).text
    assert _stat(html, "benchmark") is None and 'data-card="sources"' in html


def test_benchmark_parser_rejects_incomplete_files(tmp_path: Path) -> None:
    only_before = tmp_path / "b.txt"
    only_before.write_text("pre_t14_baseline: FP_map=4/6 (66.7%)\n", encoding="utf-8")
    assert about_data.load_map_fp_benchmark(only_before) is None
    real = about_data.load_map_fp_benchmark(about_data.REPO_ROOT / "evidence" / "t14_benchmark_after_t19.txt")
    assert real is None or (real["before_pct"] > real["after_pct"] and real["cases"] > 0)


def test_template_has_no_external_resources_and_no_hardcoded_numbers() -> None:
    html = (TEMPLATES / "about.html").read_text(encoding="utf-8")
    css = (CSS / "about.css").read_text(encoding="utf-8")
    assert re.findall(r"https?://|//cdn|@import", html + css) == [], "no external URL of any kind"
    assert "<img" in html and html.count("<img") == 1, "one image: the real dashboard capture"
    assert not re.search(r'about-stat-value">\s*[\d,]+\s*<', html), "stat values must be rendered from data"
    assert "{{ card.value }}" in html


@pytest.mark.anyio
async def test_rendered_about_contains_no_absolute_urls_and_header_links_it(seeded: Any) -> None:
    app, _ = seeded
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            html = (await client.get("/about")).text
            dash = (await client.get("/")).text
    assert not re.search(r"(?:src|href)=\"https?://", html)
    assert 'id="nav-about-link"' in html and 'id="nav-about-link"' in dash
    assert 'id="nav-dashboard-link" class="nav-pill "' in html, "dashboard tab is not active on /about"
