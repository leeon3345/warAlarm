"""Operator-facing display helpers shared by Jinja templates (T19 Step 2).

The JavaScript twin lives in ``static/js/display_format.js`` and MUST stay behaviour-identical
(``tests/test_t19_display_noise_and_time.py`` runs both against the same fixtures).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

from jinja2 import Undefined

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


__all__ = [
    "DISPLAY_NOISE_RULES",
    "UNKNOWN_LABEL",
    "clean_display_text",
    "display_value",
    "format_kst",
]
