"""Shared "근거 보기" (evidence drill-down) payload shape for sensor / market cards and tension reasons (T28 Step 2-B).

The shape is intentionally string-only and flat so the browser can escape and render it without interpretation:

    {"source_name": str, "source_url": https-or-site-path | None, "observed_at": iso | None,
     "facts": [{"label": str, "value": str}], "records": [{"title": str, "detail": str, "url": link | None}]}

Links are surfaced only when they are absolute ``https://`` URLs or same-site paths (``/incidents/12``); anything else is
dropped. Raw feed strings are NOT escaped here - the renderer escapes them (and the tests assert it does).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from war_alarm.domain.keys import ensure_utc


def safe_link(url: Any) -> str | None:
    """Only absolute https links or same-site paths are ever surfaced as evidence links."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if url.startswith("https://") or (url.startswith("/") and not url.startswith("//")):
        return url
    return None


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    utc = ensure_utc(dt)
    assert utc is not None
    return utc.isoformat().replace("+00:00", "Z")


def build_evidence(
    *,
    source_name: str,
    source_url: str | None,
    observed_at: datetime | str | None,
    facts: Sequence[tuple[str, str]] = (),
    records: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    return {
        "source_name": source_name,
        "source_url": safe_link(source_url),
        "observed_at": observed_at if isinstance(observed_at, str) or observed_at is None else iso_utc(observed_at),
        "facts": [{"label": str(k), "value": str(v)} for k, v in facts],
        "records": [
            {
                "title": str(r.get("title") or ""),
                "detail": str(r.get("detail") or ""),
                "url": safe_link(r.get("url")),
            }
            for r in records
        ],
    }
