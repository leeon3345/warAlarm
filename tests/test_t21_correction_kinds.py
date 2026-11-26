"""T21 Step 0: two kinds of correction (alert text misfire vs. incident denial)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import AlertOutbox, Incident, SourceRecord
from war_alarm.db.repositories import list_corrected_incident_ids, recheck_correction_links
from war_alarm.domain.corrections import (
    CORRECTION_KIND_ALERT_MISFIRE,
    CORRECTION_KIND_INCIDENT_DENIAL,
    correction_suppresses_alerts,
    stronger_correction_kind,
)
from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
from war_alarm.domain.keys import utc_now
from war_alarm.pipeline.normalizer import classify_correction_kind
from war_alarm.web.display import group_incident_items
from war_alarm.web.router import _group_domain_key

from test_t19_correction_reports import (  # noqa: E402  (tests dir is on sys.path)
    T0,
    _add_sources,
    _run,
    _seed_legacy_event_incident,
    _seed_official_follow_up,
    _seed_record,
)

MISFIRE_TITLE = "잘못 보낸 '북한 항공기' 경보 문자…'전쟁 났나' 당황"  # real #2805 (Ulleungdo: Russian aircraft mislabelled)
MISFIRE_TITLE_2 = "북 항공기도 영공 침범도 '오류'…울릉 문자 혼선"  # real #2692
DENIAL_TITLE = "울릉 경계경보 사이렌 사실무근 해프닝…오보로 확인"


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "title",
    [
        MISFIRE_TITLE,
        MISFIRE_TITLE_2,
        "울릉도 재난문자 잘못 발송…주민 혼란",
        "경보 혼선에 주민 불안, 경계경보 문자 오발송 사과",
        "경계경보 오인 경보에 대피 소동",
        "이른 아침 경계경보에 놀란 울릉 주민…재난문자오류, 혼란 가중(종합)",  # real #2072 (the real Ulleungdo alert)
    ],
)
def test_alert_misfire_wordings(title: str) -> None:
    assert classify_correction_kind(title) == CORRECTION_KIND_ALERT_MISFIRE


@pytest.mark.parametrize(
    "title",
    [
        DENIAL_TITLE,
        "공습경보 소식은 오보…당국 \"사실무근\"",
        "백령도 사이렌 소동 해프닝으로 끝나",
        "대피 문자는 사실과 다르다…경보 발령된 적 없어",
        "공습경보 오발령 사과…정정 문자 발송",
        "울릉 경계경보 재난문자 오류…오발령 확인",  # alert text error AND wrongly issued: the denial wins
    ],
)
def test_incident_denial_wordings(title: str) -> None:
    assert classify_correction_kind(title) == CORRECTION_KIND_INCIDENT_DENIAL


def test_denial_wins_when_a_report_has_both_cues() -> None:
    assert classify_correction_kind("경계경보 문자 오발송…알고 보니 오보였다") == CORRECTION_KIND_INCIDENT_DENIAL


def test_other_correction_wordings_default_to_denial_and_non_corrections_are_none() -> None:
    assert classify_correction_kind("공습경보 사과…정정 문자 발송") == CORRECTION_KIND_INCIDENT_DENIAL
    assert classify_correction_kind("울릉도 경계경보 발령…주민 대피 사이렌") is None
    assert classify_correction_kind("울릉 경계경보 오발령 아냐…잘못 보낸 게 아니라 실제 상황") is None  # negated


def test_kind_helpers() -> None:
    assert correction_suppresses_alerts(None) is True, "legacy corrected rows keep the T19 'stay silent' meaning"
    assert correction_suppresses_alerts(CORRECTION_KIND_INCIDENT_DENIAL) is True
    assert correction_suppresses_alerts(CORRECTION_KIND_ALERT_MISFIRE) is False
    assert stronger_correction_kind(CORRECTION_KIND_ALERT_MISFIRE, CORRECTION_KIND_INCIDENT_DENIAL) == CORRECTION_KIND_INCIDENT_DENIAL
    assert stronger_correction_kind(CORRECTION_KIND_INCIDENT_DENIAL, CORRECTION_KIND_ALERT_MISFIRE) == CORRECTION_KIND_INCIDENT_DENIAL
    assert stronger_correction_kind(None, CORRECTION_KIND_ALERT_MISFIRE) == CORRECTION_KIND_ALERT_MISFIRE


# ---------------------------------------------------------------------------
# Badge wording (grouping layer)
# ---------------------------------------------------------------------------
def _item(item_id: int, title: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": item_id,
        "representative_title": title,
        "summary": title,
        "region": "울릉도",
        "incident_type": "air_raid",
        "severity": "high",
        "report_kind": "event",
        "event_time": T0.isoformat(),
        "last_observed_at": T0.isoformat(),
    }
    base.update(extra)
    return base


@pytest.mark.parametrize(
    ("kind", "label"),
    [
        (CORRECTION_KIND_ALERT_MISFIRE, "경보 문자 정정 있음"),
        (CORRECTION_KIND_INCIDENT_DENIAL, "정정 보도 있음"),
        (None, "정정 보도 있음"),  # legacy row
    ],
)
def test_group_badge_label_follows_correction_kind(kind: str | None, label: str) -> None:
    items = [_item(1, "울릉도 경계경보 발령", corrected_at=T0.isoformat(), correction_kind=kind, correction_note="정정")]
    (group,) = group_incident_items(items, domain_of=_group_domain_key)
    assert group["corrected"] is True and group["correction_label"] == label


def test_group_with_a_correcting_report_reads_its_kind_from_the_text() -> None:
    items = [
        _item(1, "울릉도 경계경보 발령"),
        _item(2, MISFIRE_TITLE, report_kind="correction"),
    ]
    (group,) = group_incident_items(items, domain_of=_group_domain_key)
    assert group["correction_kind"] == CORRECTION_KIND_ALERT_MISFIRE
    assert group["correction_label"] == "경보 문자 정정 있음"


def test_denial_anywhere_in_a_story_beats_alert_text_correction() -> None:
    items = [
        _item(1, "울릉도 경계경보 발령", corrected_at=T0.isoformat(), correction_kind=CORRECTION_KIND_ALERT_MISFIRE),
        _item(2, DENIAL_TITLE, report_kind="correction"),
    ]
    (group,) = group_incident_items(items, domain_of=_group_domain_key)
    assert group["correction_label"] == "정정 보도 있음"


# ---------------------------------------------------------------------------
# Rendering: dashboard card + detail notice (SQLite app)
# ---------------------------------------------------------------------------
@pytest.fixture
def kinds_app(tmp_path: Path) -> Any:
    modified: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    now = utc_now()
    rows = [
        ("울릉도 경계경보 발령…러 군용기 접근", "울릉도", CORRECTION_KIND_ALERT_MISFIRE),
        ("백령도 공습경보 발령 소식", "백령도", CORRECTION_KIND_INCIDENT_DENIAL),
    ]
    with factory() as session:
        for title, region, kind in rows:
            session.add(
                Incident(
                    representative_title=title,
                    summary=title,
                    incident_type="air_raid",
                    region=region,
                    report_kind="event",
                    map_eligible=True,
                    severity=SeverityLevel.HIGH,
                    verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
                    status=IncidentStatus.ACTIVE,
                    first_observed_at=now - timedelta(hours=2),
                    last_observed_at=now - timedelta(hours=2),
                    event_time=now - timedelta(hours=2),
                    corrected_at=now - timedelta(hours=1),
                    correction_note="정정 안내",
                    correction_kind=kind,
                )
            )
        session.commit()
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't21k.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't21k_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    try:
        yield app
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


@pytest.mark.anyio
async def test_cards_and_detail_use_the_right_badge_and_notice(kinds_app: Any) -> None:
    async with kinds_app.router.lifespan_context(kinds_app):
        async with AsyncClient(transport=ASGITransport(app=kinds_app), base_url="http://testserver") as client:
            page = await client.get("/?window=24h&scope=all")
            assert page.status_code == 200
            assert page.text.count("경보 문자 정정 있음</span>") == 1
            assert page.text.count(">정정 보도 있음</span>") == 1

            misfire = (await client.get("/incidents/1")).text
            assert "경보 문자 정정 있음" in misfire
            assert "추가 알림을 막지 않습니다" in misfire and "추가 알림은 발송되지 않습니다" not in misfire

            denial = (await client.get("/incidents/2")).text
            assert "정정 보도 있음" in denial and "경보 문자 정정 있음" not in denial
            assert "추가 알림은 발송되지 않습니다" in denial

            api = (await client.get("/api/v1/incidents/1")).json()
            assert api["correction_kind"] == CORRECTION_KIND_ALERT_MISFIRE


# ---------------------------------------------------------------------------
# Outbox suppression (PostgreSQL engine flow)
# ---------------------------------------------------------------------------
def _seed_original_then_correction(factory: sessionmaker[Session], correction_title: str, tag: str) -> None:
    with factory() as session:
        _add_sources(session)
        _seed_record(
            session, "src_press", f"t21:orig:{tag}",
            dict(title="울릉도 경계경보 발령…주민 대피 사이렌", region="울릉도", observed_at=T0, is_official=False),
        )
        session.commit()
    _run(factory)
    with factory() as session:
        _seed_record(
            session, "src_press", f"t21:corr:{tag}",
            dict(title=correction_title, region="울릉도", observed_at=T0 + timedelta(hours=2), report_kind="correction"),
        )
        session.commit()
    _run(factory)


@pytest.mark.postgres
def test_alert_misfire_correction_does_not_suppress_further_alerts(pg_session_factory: sessionmaker[Session]) -> None:
    _seed_original_then_correction(pg_session_factory, MISFIRE_TITLE, "misfire")
    with pg_session_factory() as session:
        inc = session.scalars(select(Incident)).one()
        assert inc.corrected_at is not None and inc.correction_kind == CORRECTION_KIND_ALERT_MISFIRE
        assert list_corrected_incident_ids(session, window_hours=24 * 3650) == [], "event is real: no dimmed marker"
    _seed_official_follow_up(pg_session_factory, "misfire")
    with pg_session_factory() as session:
        assert len(list(session.scalars(select(Incident)).all())) == 1
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 1, "official follow-up must still alert"


@pytest.mark.postgres
def test_incident_denial_correction_still_suppresses_further_alerts(pg_session_factory: sessionmaker[Session]) -> None:
    _seed_original_then_correction(pg_session_factory, DENIAL_TITLE, "denial")
    with pg_session_factory() as session:
        inc = session.scalars(select(Incident)).one()
        assert inc.corrected_at is not None and inc.correction_kind == CORRECTION_KIND_INCIDENT_DENIAL
        assert list_corrected_incident_ids(session, window_hours=24 * 3650) == [inc.id]
    _seed_official_follow_up(pg_session_factory, "denial")
    with pg_session_factory() as session:
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 0


@pytest.mark.postgres
def test_denial_after_misfire_upgrades_and_then_suppresses(pg_session_factory: sessionmaker[Session]) -> None:
    _seed_original_then_correction(pg_session_factory, MISFIRE_TITLE, "upgrade")
    with pg_session_factory() as session:
        _seed_record(
            session, "src_press", "t21:corr2:upgrade",
            dict(title=DENIAL_TITLE, region="울릉도", observed_at=T0 + timedelta(hours=3), report_kind="correction"),
        )
        session.commit()
    _run(pg_session_factory)
    with pg_session_factory() as session:
        assert session.scalars(select(Incident)).one().correction_kind == CORRECTION_KIND_INCIDENT_DENIAL
    _seed_official_follow_up(pg_session_factory, "upgrade")
    with pg_session_factory() as session:
        assert len(list(session.scalars(select(AlertOutbox)).all())) == 0


# ---------------------------------------------------------------------------
# Recheck: dry-run reports both kinds; legacy rows get their real kind
# ---------------------------------------------------------------------------
@pytest.mark.postgres
def test_recheck_reports_both_kinds_and_relabels_legacy_rows(pg_session_factory: sessionmaker[Session]) -> None:
    with pg_session_factory() as session:
        _add_sources(session)
        ulleung_id = _seed_legacy_event_incident(
            session, title="울릉도 경계경보 발령…주민 대피 사이렌", observed_at=T0, dedupe="t21:ull", region="울릉도"
        )
        baengnyeong_id = _seed_legacy_event_incident(
            session, title="백령도 공습경보 발령…주민 대피 사이렌", observed_at=T0, dedupe="t21:bae", region="백령도"
        )
        for dedupe in ("t21:ull", "t21:bae"):  # the helper's default body reads like a correction; these are the events
            session.scalars(select(SourceRecord).where(SourceRecord.dedupe_key == dedupe)).one().body_or_summary = "경계경보 발령"
        # Both were corrected before T21, so neither carries a kind (legacy = treated as a denial).
        for inc_id in (ulleung_id, baengnyeong_id):
            inc = session.get(Incident, inc_id)
            inc.corrected_at = T0 + timedelta(hours=1)
            inc.correction_note = "정정 보도"
            inc.correction_kind = None
        misfire_report = _seed_legacy_event_incident(
            session, title=MISFIRE_TITLE, observed_at=T0 + timedelta(hours=3), dedupe="t21:m", region="울릉도"
        )
        denial_report = _seed_legacy_event_incident(
            session, title="백령도 공습경보 사이렌 사실무근 해프닝", observed_at=T0 + timedelta(hours=3),
            dedupe="t21:d", region="백령도",
        )
        session.commit()

    now = T0 + timedelta(hours=6)
    with pg_session_factory() as session:
        plan = recheck_correction_links(session, hours=72, apply=False, now=now)
        assert plan["by_kind"][CORRECTION_KIND_ALERT_MISFIRE] == [ulleung_id]
        assert plan["by_kind"][CORRECTION_KIND_INCIDENT_DENIAL] == [baengnyeong_id]
        kinds = {c["incident_id"]: c["correction_kind"] for c in plan["correction_incidents"]}
        assert kinds == {misfire_report: CORRECTION_KIND_ALERT_MISFIRE, denial_report: CORRECTION_KIND_INCIDENT_DENIAL}
        assert plan["relabeled_ids"] == [ulleung_id, baengnyeong_id]
        session.rollback()
    with pg_session_factory() as session:
        assert session.get(Incident, ulleung_id).correction_kind is None, "dry-run changes nothing"

    with pg_session_factory() as session:
        recheck_correction_links(session, hours=72, apply=True, now=now)
        session.commit()
    with pg_session_factory() as session:
        assert session.get(Incident, ulleung_id).correction_kind == CORRECTION_KIND_ALERT_MISFIRE
        assert session.get(Incident, baengnyeong_id).correction_kind == CORRECTION_KIND_INCIDENT_DENIAL
        assert session.get(Incident, ulleung_id).correction_note == "정정 보도", "existing note is left alone"
        assert list_corrected_incident_ids(session, window_hours=24 * 3650) == [baengnyeong_id]
        assert session.scalars(select(AlertOutbox)).all() == []
    with pg_session_factory() as session:
        again = recheck_correction_links(session, hours=72, apply=True, now=now)
        assert again["relabeled_ids"] == [], "idempotent"
