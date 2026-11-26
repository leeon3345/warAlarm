"""Operator-facing display helpers shared by Jinja templates (T19 Step 2).

The JavaScript twin lives in ``static/js/display_format.js`` and MUST stay behaviour-identical
(``tests/test_t19_display_noise_and_time.py`` runs both against the same fixtures).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import re
from typing import Any

from jinja2 import Undefined

from war_alarm.domain.corrections import (
    CORRECTION_BADGE_LABELS,
    effective_correction_kind,
    stronger_correction_kind,
)
from war_alarm.pipeline.normalizer import DISPLAY_NOISE_RULES, scrub_display_noise

KST = timezone(timedelta(hours=9))
UNKNOWN_LABEL = "미상"
_EMPTY_TOKENS = frozenset({"", "none", "null", "nan", "undefined"})
_FRACTION_RE = re.compile(r"(\.\d{3})\d+")


def display_value(value: Any, default: str = UNKNOWN_LABEL) -> str:
    """Return a printable value; None/empty/'None' become ``default`` (never the literal 'None')."""
    if value is None or isinstance(value, Undefined):
        return default
    raw = getattr(value, "value", value)
    text = str(raw).strip()
    if text.lower() in _EMPTY_TOKENS:
        return default
    return text


def clean_display_text(value: Any) -> str:
    """Scrub copyright notices/markdown residue from text stored before the ingest fix."""
    if value is None or isinstance(value, Undefined):
        return ""
    return scrub_display_noise(str(value))


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, Undefined):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.lower() in _EMPTY_TOKENS:
            return None
        text = _FRACTION_RE.sub(r"\1", text.replace("Z", "+00:00").replace(" UTC", "+00:00"))
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_kst(value: Any, now: datetime | None = None) -> str:
    """Format as ``<relative> · MM/DD HH:MM KST`` (``YYYY/MM/DD`` when the year differs); '미상' if unparsable."""
    dt = _parse_timestamp(value)
    if dt is None:
        return UNKNOWN_LABEL
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    seconds = (current - dt.astimezone(timezone.utc)).total_seconds()
    if seconds < 60:
        relative = "방금 전"
    elif seconds < 3600:
        relative = f"{int(seconds // 60)}분 전"
    elif seconds < 86400:
        relative = f"{int(seconds // 3600)}시간 전"
    else:
        relative = f"{int(seconds // 86400)}일 전"
    local = dt.astimezone(KST)
    pattern = "%m/%d %H:%M" if local.year == current.astimezone(KST).year else "%Y/%m/%d %H:%M"
    return f"{relative} · {local.strftime(pattern)} KST"


# ---------------------------------------------------------------------------
# Display-time incident grouping (T20 Step 3)
# ---------------------------------------------------------------------------
# One real-world story (e.g. Russian military aircraft near Ulleungdo) produces many incidents. Merging them in the
# database would delete incidents (decided against in T19-B), so the feed only *shows* them as one card with a
# "관련 보도 N건" fold. Nothing here touches the DB or the JSON API.
GROUP_WINDOW_HOURS = 36
_UNLOCATED_REGIONS = frozenset({"", "미지정", "위치 미상", "전국/미지정", "__global_unassigned__"})
_TOKEN_RE = re.compile(r"[가-힣A-Za-z][가-힣A-Za-z0-9]*")
_JOSA_SUFFIXES = ("에서", "으로", "까지", "부터", "에게", "에는", "에도", "도", "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "만")
_HEADLINE_STOPWORDS = frozenset(
    {
        "속보", "종합", "단독", "영상", "뉴스", "자막뉴스", "사진", "오늘", "관련", "이후", "대한", "위해", "통해", "따라",
        "발령", "발생", "보도", "확인", "논란", "현재", "이날", "지난", "올해", "오전", "오후", "추가", "지금", "주민",
        "북한", "한국", "정부", "대한민국", "채널a", "연합뉴스", "sbs", "kbs", "mbc", "ytn", "the", "and", "for", "with",
    }
)
_RAW_STOPWORD_SUFFIXES = ("뉴스",)


def _stem_token(token: str) -> str:
    low = token.lower()
    for suffix in _JOSA_SUFFIXES:
        if len(low) - len(suffix) >= 2 and low.endswith(suffix):
            return low[: -len(suffix)]
    return low


def title_key_nouns(title: str | None, region: str | None = None) -> frozenset[str]:
    """Distinctive headline tokens (josa stripped, generic headline words and the region name removed)."""
    region_text = (region or "").strip().lower()
    nouns: set[str] = set()
    for raw in _TOKEN_RE.findall(title or ""):
        stem = _stem_token(raw)
        if len(stem) < 2 or stem in _HEADLINE_STOPWORDS:
            continue
        if region_text and (stem in region_text or (len(region_text) >= 2 and region_text in stem)):
            continue
        nouns.add(stem)
    return frozenset(nouns)


def _region_key(region: Any) -> str | None:
    text = str(region or "").strip()
    if text in _UNLOCATED_REGIONS:
        return None
    from war_alarm.engine.rules import GLOBAL_UNASSIGNED_ROOT, resolve_canonical_root

    root = resolve_canonical_root(text)
    return text if root == GLOBAL_UNASSIGNED_ROOT else root


def _item_time(item: Mapping[str, Any]) -> datetime | None:
    return _parse_timestamp(item.get("event_time")) or _parse_timestamp(item.get("last_observed_at"))


def _enum_text(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


_SEVERITY_ORDER = {"critical": 5, "high": 4, "caution": 3, "low": 2, "info": 1}


def is_correction_item(item: Mapping[str, Any]) -> bool:
    return str(item.get("report_kind") or "").strip().lower() == "correction"


def _item_correction_kind(item: Mapping[str, Any]) -> str:
    """Kind of the correction an item represents: a corrected incident carries it, a correcting report is re-read."""
    if item.get("corrected_at"):
        return effective_correction_kind(item.get("correction_kind"))
    from war_alarm.pipeline.normalizer import classify_correction_kind

    text_kind = classify_correction_kind(
        str(item.get("representative_title") or ""), str(item.get("summary") or "")
    )
    return effective_correction_kind(text_kind)


def same_incident_group(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    *,
    domain_of: Callable[[Mapping[str, Any]], str],
    window_hours: int = GROUP_WINDOW_HOURS,
) -> bool:
    """Same region + same risk domain + within `window_hours` + (shared key noun | same type | a correction report)."""
    region_a, region_b = _region_key(a.get("region")), _region_key(b.get("region"))
    if region_a is None or region_a != region_b:
        return False
    if domain_of(a) != domain_of(b):
        return False
    time_a, time_b = _item_time(a), _item_time(b)
    if time_a is None or time_b is None:
        return False
    if abs((time_a - time_b).total_seconds()) > window_hours * 3600:
        return False
    if is_correction_item(a) or is_correction_item(b):
        return True  # a correction always belongs to the story it corrects (same place, same domain, same day-ish)
    if _enum_text(a.get("incident_type")) and _enum_text(a.get("incident_type")) == _enum_text(b.get("incident_type")):
        return True
    nouns_a = title_key_nouns(a.get("representative_title"), a.get("region"))
    nouns_b = title_key_nouns(b.get("representative_title"), b.get("region"))
    return bool(nouns_a & nouns_b)


def group_incident_items(
    items: Sequence[Mapping[str, Any]],
    *,
    domain_of: Callable[[Mapping[str, Any]], str],
    window_hours: int = GROUP_WINDOW_HOURS,
) -> list[dict[str, Any]]:
    """Fold related incidents of ONE feed page into cards (single linkage, page-local, order preserved).

    Each group is `{"rep", "members", "size", "corrected", "correction_note"}`: `rep` is the highest-severity item (the
    newest on ties), `members` are the other items newest first, and a correction anywhere in the group surfaces on
    the representative card. Groups appear at the position of their first (= highest ranked) member.
    """
    count = len(items)
    parent = list(range(count))

    def find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    for i in range(count):
        for j in range(i + 1, count):
            if find(i) != find(j) and same_incident_group(items[i], items[j], domain_of=domain_of, window_hours=window_hours):
                parent[find(j)] = find(i)

    buckets: dict[int, list[int]] = {}
    for idx in range(count):
        buckets.setdefault(find(idx), []).append(idx)

    def rank(idx: int) -> tuple[int, float]:
        when = _item_time(items[idx])
        return (_SEVERITY_ORDER.get(_enum_text(items[idx].get("severity")), 0), when.timestamp() if when else 0.0)

    groups: list[dict[str, Any]] = []
    for indexes in sorted(buckets.values(), key=min):
        ordered = sorted(indexes, key=rank, reverse=True)
        rep = items[ordered[0]]
        members = [items[i] for i in ordered[1:]]
        member_times = {id(m): (_item_time(m) or datetime.min.replace(tzinfo=timezone.utc)) for m in members}
        members.sort(key=lambda m: member_times[id(m)], reverse=True)
        correction_sources = [m for m in [rep, *members] if m.get("corrected_at") or is_correction_item(m)]
        correction_source = correction_sources[0] if correction_sources else None
        note = ""
        correction_kind: str | None = None
        if correction_source is not None:
            note = str(correction_source.get("correction_note") or correction_source.get("representative_title") or "")
            for source in correction_sources:  # a denial anywhere in the story wins over an alert-text correction
                correction_kind = stronger_correction_kind(correction_kind, _item_correction_kind(source))
        groups.append(
            {
                "rep": rep,
                "members": members,
                "size": len(indexes),
                "corrected": correction_source is not None,
                "correction_note": note,
                "correction_kind": correction_kind,
                "correction_label": CORRECTION_BADGE_LABELS[effective_correction_kind(correction_kind)],
            }
        )
    return groups


# ---------------------------------------------------------------------------
# Card labels (T20 Step 4): Korean text for raw enums, one status per card, relative time
# ---------------------------------------------------------------------------
INCIDENT_TYPE_LABELS: dict[str, str] = {
    "air_raid": "공습·영공",
    "missile": "미사일",
    "satellite_launch": "위성 발사",
    "border_clash": "접경 충돌",
    "nuclear_cbrn": "핵·화생방",
    "force_protection": "군사 경계·방호",
    "military_exercise": "군사훈련",
    "military_talks": "군사회담",
    "military_action": "군사 행동",
    "crisis_air": "항공 위기",
    "evacuation": "대피·민방위",
    "cyber_attack": "사이버 공격",
    "market_shock": "시장 충격",
    "disease_outbreak": "감염병",
    "natural_disaster": "자연재난",
    "major_fire": "대형 화재",
    "general_alert": "일반 동향",
}
VERIFICATION_LABELS: dict[str, str] = {
    "official_confirmed": "공식확인",
    "multi_source_confirmed": "다중출처",
    "single_source": "단일출처",
    "unverified": "미검증",
}
ACTION_LABELS: dict[str, str] = {
    "urgent_alert": "긴급 알림 발송",
    "standard_alert": "일반 알림 발송",
    "operator_review": "운영자 확인 필요",
    "log_only": "알림 없음(기록만)",
}


def incident_type_label(value: Any) -> str:
    """Korean label for an `incident_type` enum string; unknown values fall back to the raw text (shown as tooltip too)."""
    raw = display_value(value, "")
    if not raw:
        return UNKNOWN_LABEL
    return INCIDENT_TYPE_LABELS.get(raw.lower(), raw)


def verification_label(value: Any) -> str:
    return VERIFICATION_LABELS.get(_enum_text(value), VERIFICATION_LABELS["unverified"])


def format_relative(value: Any, now: datetime | None = None) -> str:
    """Relative time only ('3시간 전'); '미상' if unparsable. Full timestamp stays available via `format_kst`."""
    return format_kst(value, now).split(" · ", 1)[0]


def card_status(item: Mapping[str, Any]) -> dict[str, str] | None:
    """The ONE status chip a feed card shows (T20 Step 4).

    Priority: AI dissent > operator review needed > alert dispatched > AI verdict. Showing "운영자 확인 필요" next to
    "AI 위험 확인" read as a contradiction, so lower-priority statuses are suppressed instead of stacked.
    """
    ai = item.get("ai_classification")
    ai = ai if isinstance(ai, Mapping) else None
    if ai and ai.get("ai_dissent"):
        return {"label": "AI 이견", "title": "규칙은 위험으로 판정했으나 AI는 비위험으로 판단", "kind": "dissent"}
    action = _enum_text(item.get("latest_action"))
    if action == "operator_review":
        return {"label": ACTION_LABELS[action], "title": action, "kind": "review"}
    if action in ("urgent_alert", "standard_alert"):
        return {"label": ACTION_LABELS[action], "title": action, "kind": "alert"}
    if ai:
        risky = bool(ai.get("is_active_risk"))
        return {
            "label": "AI 위험 확인" if risky else "AI 비위험 판단",
            "title": f"is_active_risk={'true' if risky else 'false'}",
            "kind": "ai",
        }
    if action == "log_only":
        return {"label": ACTION_LABELS[action], "title": action, "kind": "log"}
    return None


__all__ = [
    "DISPLAY_NOISE_RULES",
    "UNKNOWN_LABEL",
    "clean_display_text",
    "display_value",
    "format_kst",
    "ACTION_LABELS",
    "GROUP_WINDOW_HOURS",
    "INCIDENT_TYPE_LABELS",
    "VERIFICATION_LABELS",
    "card_status",
    "format_relative",
    "incident_type_label",
    "verification_label",
    "group_incident_items",
    "is_correction_item",
    "same_incident_group",
    "title_key_nouns",
]
