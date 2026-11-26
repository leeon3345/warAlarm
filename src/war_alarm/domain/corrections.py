"""Correction kinds (T21 Step 0).

Two different things get "corrected" and they must not be mixed up:

- ``alert_misfire``: the alert / notice TEXT was wrong (e.g. a Russian aircraft labelled "North Korean"), but the
  underlying event was real. Badge "경보 문자 정정 있음"; further alerts are NOT suppressed.
- ``incident_denial``: the event itself was denied (오보, 사실무근, 해프닝 ...). Badge "정정 보도 있음"; further alerts
  are suppressed (T19 Step 4 behaviour).

A corrected incident without a kind (rows written before T21) behaves as ``incident_denial``.
"""

from __future__ import annotations

CORRECTION_KIND_ALERT_MISFIRE = "alert_misfire"
CORRECTION_KIND_INCIDENT_DENIAL = "incident_denial"
CORRECTION_KINDS: tuple[str, ...] = (CORRECTION_KIND_ALERT_MISFIRE, CORRECTION_KIND_INCIDENT_DENIAL)

CORRECTION_BADGE_LABELS: dict[str, str] = {
    CORRECTION_KIND_ALERT_MISFIRE: "경보 문자 정정 있음",
    CORRECTION_KIND_INCIDENT_DENIAL: "정정 보도 있음",
}


def effective_correction_kind(kind: str | None) -> str:
    """Legacy corrected rows (no kind recorded) are treated as an incident denial."""
    return kind if kind in CORRECTION_KINDS else CORRECTION_KIND_INCIDENT_DENIAL


def correction_suppresses_alerts(kind: str | None) -> bool:
    """Only an incident denial stops further outbound alerts; a misfired alert text does not."""
    return effective_correction_kind(kind) == CORRECTION_KIND_INCIDENT_DENIAL


def stronger_correction_kind(current: str | None, new: str | None) -> str | None:
    """Merge two kinds: a denial always wins over an alert-text correction."""
    if current is None:
        return new
    if new is None:
        return current
    if CORRECTION_KIND_INCIDENT_DENIAL in (current, new):
        return CORRECTION_KIND_INCIDENT_DENIAL
    return CORRECTION_KIND_ALERT_MISFIRE
