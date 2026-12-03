"""Discord alert for the 한반도 긴장도 지수 (T28 Step 3).

* :func:`decide_alert` is pure: alert only when the (debounced) level rises to 주의(2) or higher; a drop is accepted only
  after two consecutive lower computations; the same level is not re-announced within 60 minutes.
* The last-announced state lives in Redis (``war_alarm:tension:alert_state:<scope>``) or, when Redis is unavailable, in
  process memory (fail-open: a lost state can at worst repeat one alert after a restart).
* Delivery goes through the existing alert outbox / notifier (never a direct webhook call). ``alert_outbox.incident_id`` is
  NOT NULL, so rows hang off one resolved "system" anchor incident that never reaches the feed, map or safety score.
  The alert is a separate kind (``action="tension_index"``) from incident alerts: it is not an incident, so AI dissent and
  corrections (which attach to incidents) do not apply to it.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json
import logging
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from war_alarm.analysis.tension_index import DISCLAIMER, TensionResult
from war_alarm.db.models import AlertOutbox, Incident
from war_alarm.domain.enums import AlertOutboxStatus, IncidentStatus, SeverityLevel, VerificationStatus
from war_alarm.domain.keys import ensure_utc, utc_now

logger = logging.getLogger(__name__)

ALERT_MIN_LEVEL = 2  # 주의
ALERT_COOLDOWN_MINUTES = 60
DOWN_CONFIRMATIONS = 2  # consecutive lower computations needed to accept a drop
ANCHOR_INCIDENT_TYPE = "tension_index"
ANCHOR_TITLE = "한반도 긴장도 지수 알림 (시스템)"
_SEVERITY_BY_LEVEL = {2: SeverityLevel.CAUTION, 3: SeverityLevel.HIGH, 4: SeverityLevel.CRITICAL}
_STATE_KEY = "war_alarm:tension:alert_state:{scope}"
_STATE_TTL_SEC = 7 * 86400


@dataclass(frozen=True)
class AlertState:
    announced_level: int = 0
    pending_down: int = 0
    last_alert_at: dict[str, str] = field(default_factory=dict)  # level (as str) -> ISO time

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str | None) -> "AlertState":
        if not raw:
            return cls()
        try:
            d = json.loads(raw)
            return cls(
                announced_level=int(d.get("announced_level", 0)),
                pending_down=int(d.get("pending_down", 0)),
                last_alert_at={str(k): str(v) for k, v in (d.get("last_alert_at") or {}).items()},
            )
        except (ValueError, TypeError, AttributeError):
            return cls()


def decide_alert(
    state: AlertState,
    new_level: int,
    now: datetime,
    *,
    cooldown_minutes: int = ALERT_COOLDOWN_MINUTES,
) -> tuple[bool, AlertState]:
    """``(should_alert, next_state)``. Pure.

    - rise (new_level > announced): accepted at once; alert if ``new_level >= 2`` and that level was not announced
      within the cooldown;
    - drop (new_level < announced): accepted only after ``DOWN_CONFIRMATIONS`` consecutive lower values, never alerts;
    - equal: clears the pending drop counter.
    """
    ref = ensure_utc(now)
    assert ref is not None
    last = dict(state.last_alert_at)
    if new_level > state.announced_level:
        alert = new_level >= ALERT_MIN_LEVEL
        if alert:
            prev = last.get(str(new_level))
            if prev:
                try:
                    prev_dt = ensure_utc(datetime.fromisoformat(prev))
                    if prev_dt is not None and ref - prev_dt < timedelta(minutes=cooldown_minutes):
                        alert = False
                except ValueError:
                    pass
        if alert:
            last[str(new_level)] = ref.isoformat()
        return alert, AlertState(announced_level=new_level, pending_down=0, last_alert_at=last)
    if new_level < state.announced_level:
        pending = state.pending_down + 1
        if pending >= DOWN_CONFIRMATIONS:
            return False, AlertState(announced_level=new_level, pending_down=0, last_alert_at=last)
        return False, AlertState(announced_level=state.announced_level, pending_down=pending, last_alert_at=last)
    return False, AlertState(announced_level=state.announced_level, pending_down=0, last_alert_at=last)


# ---------------------------------------------------------------------------------------------------------------------
# state store (Redis, else process memory; fail-open)
# ---------------------------------------------------------------------------------------------------------------------
_MEMORY: dict[str, str] = {}
_MEMORY_LOCK = threading.Lock()


def _redis_client(settings: Any) -> Any | None:
    try:
        from war_alarm.monitoring.telemetry_signals import _get_aisstream_redis_client  # shared fail-open client factory

        return _get_aisstream_redis_client(settings)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("tension: redis client unavailable: %s", exc)
        return None


def load_state(settings: Any, scope: str, *, redis_client: Any | None = None) -> AlertState:
    key = _STATE_KEY.format(scope=scope)
    client = redis_client if redis_client is not None else _redis_client(settings)
    if client is not None:
        try:
            raw = client.get(key)
            return AlertState.from_json(raw.decode() if isinstance(raw, bytes) else raw)
        except Exception as exc:
            logger.debug("tension: redis read failed, using memory: %s", exc)
    with _MEMORY_LOCK:
        return AlertState.from_json(_MEMORY.get(key))


def save_state(settings: Any, scope: str, state: AlertState, *, redis_client: Any | None = None) -> None:
    key = _STATE_KEY.format(scope=scope)
    raw = state.to_json()
    with _MEMORY_LOCK:
        _MEMORY[key] = raw  # always mirror in memory so a Redis outage mid-run keeps the last value
    client = redis_client if redis_client is not None else _redis_client(settings)
    if client is not None:
        try:
            client.set(key, raw, ex=_STATE_TTL_SEC)
        except Exception as exc:
            logger.debug("tension: redis write failed (memory kept): %s", exc)


def clear_memory_state() -> None:
    with _MEMORY_LOCK:
        _MEMORY.clear()


# ---------------------------------------------------------------------------------------------------------------------
# message + outbox
# ---------------------------------------------------------------------------------------------------------------------
def resolve_tension_channels(settings: Any) -> list[str]:
    """Discord only: the korea_security topic channel when configured, else the default Discord webhook."""
    channels: list[str] = []
    for ch in getattr(settings, "alert_channels", []) or []:
        if str(ch).strip().lower() != "discord":
            continue
        if getattr(settings, "discord_korea_security_webhook_url", None) is not None:
            channels.append("discord:korea_security")
        elif getattr(settings, "discord_webhook_url", None) is not None:
            channels.append("discord")
    return list(dict.fromkeys(channels))


def build_alert_payload(result: TensionResult, *, dashboard_url: str | None) -> dict[str, Any]:
    reasons = [f"{i}) {r['text']}" for i, r in enumerate(result.reasons[:3], start=1)] or ["(근거 지표 없음)"]
    gaps = ", ".join(g["label"] for g in result.data_gaps) or "없음"
    lines = [*reasons, f"빠진 지표(기준선 축적 중): {gaps}"]
    lines.append(f"상황판: {dashboard_url}" if dashboard_url else "상황판: 한반도 긴장도 지수 카드")
    lines.append(f"※ {DISCLAIMER}. 사건 알림과 별개의 지수 알림입니다.")
    return {
        "title": f"한반도 긴장도 {result.label} ({result.level}단계) — 지수 상승",
        "severity": _SEVERITY_BY_LEVEL.get(result.level, SeverityLevel.CAUTION).value,
        "verification": VerificationStatus.UNVERIFIED.value,
        "action": "tension_index",
        "alert_kind": "tension_index",
        "region": "한반도",
        "incident_type": ANCHOR_INCIDENT_TYPE,
        "risk_domain": None,
        "theater": "korea_peninsula",
        "change_identifier": f"tension-L{result.level}",
        "decision_reason": f"규칙: {result.rule}",
        "url": dashboard_url,
        "summary": "\n".join(lines),
        "method_version": result.method_version,
    }


def _anchor_incident(session: Session, now: datetime) -> Incident:
    row = session.scalar(
        select(Incident).where(Incident.incident_type == ANCHOR_INCIDENT_TYPE, Incident.report_kind == "system").limit(1)
    )
    if row is not None:
        return row
    row = Incident(
        representative_title=ANCHOR_TITLE,
        summary="긴장도 지수 알림이 매달리는 시스템 기록입니다(사건 아님). 피드·지도·안전 점수에 나타나지 않습니다.",
        incident_type=ANCHOR_INCIDENT_TYPE,
        region="한반도",
        report_kind="system",
        map_eligible=False,
        map_exclusion_reason="system_notice",
        first_observed_at=now,
        last_observed_at=now,
        severity=SeverityLevel.INFO,
        verification_status=VerificationStatus.UNVERIFIED,
        status=IncidentStatus.RESOLVED,
    )
    session.add(row)
    session.flush()
    return row


def enqueue_tension_alert(session: Session, settings: Any, result: TensionResult, *, now: datetime) -> int:
    """Insert one outbox row per resolved channel. Returns the number of new rows (0 when no channel / duplicate)."""
    channels = resolve_tension_channels(settings)
    if not channels:
        logger.info("tension alert skipped: no Discord channel configured in alert_channels")
        return 0
    ref = ensure_utc(now) or utc_now()
    anchor = _anchor_incident(session, ref)
    base = getattr(settings, "public_base_url", None)
    dashboard_url = base.strip().rstrip("/") + "/" if isinstance(base, str) and base.strip().startswith("https://") else None
    payload = build_alert_payload(result, dashboard_url=dashboard_url)
    created = 0
    for ch in channels:
        key = f"tension:{result.scope}:L{result.level}:{ref:%Y%m%d%H%M}:{ch}"
        stmt = (
            pg_insert(AlertOutbox)
            .values(
                incident_id=anchor.id,
                assessment_id=None,
                channel=ch,
                idempotency_key=key,
                status=AlertOutboxStatus.PENDING,
                claim_generation=0,
                attempt_count=0,
                next_attempt_at=ref,
                locked_until=None,
                payload={**payload, "incident_id": anchor.id},
                created_at=ref,
                updated_at=ref,
            )
            .on_conflict_do_nothing(index_elements=[AlertOutbox.idempotency_key])
            .returning(AlertOutbox.id)
        )
        if session.execute(stmt).scalar_one_or_none() is not None:
            created += 1
    session.flush()
    return created


def evaluate_and_alert(
    session: Session,
    settings: Any,
    result: TensionResult,
    *,
    now: datetime,
    redis_client: Any | None = None,
) -> bool:
    """Debounce → (maybe) enqueue. Returns True when an alert was enqueued. Only the korea_impact index alerts."""
    if result.scope != "korea_impact":
        return False
    state = load_state(settings, result.scope, redis_client=redis_client)
    should, nxt = decide_alert(state, result.level, now)
    enqueued = 0
    if should:
        enqueued = enqueue_tension_alert(session, settings, result, now=now)
    save_state(settings, result.scope, nxt, redis_client=redis_client)
    return enqueued > 0
