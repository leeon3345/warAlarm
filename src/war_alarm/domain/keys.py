"""Deterministic deduplication keys, idempotency keys, and UTC helpers (T01).

Implements:
- Blueprint Section 3.4: 3-tier deduplication key priority
  1. Source-provided stable external_id
  2. Source ID + normalized URL
  3. Fallback dedupe_key when neither external_id nor URL is available
- Blueprint Section 3.5: Strict UTC timestamp handling
- Blueprint Section 6.3: Alert idempotency key construction
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_QUERY_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
    }
)

_WHITESPACE_RE = re.compile(r"\s+")


def utc_now() -> datetime:
    """Return current timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | str | None, *, field_name: str = "timestamp") -> datetime | None:
    """Ensure a datetime is timezone-aware and normalized to UTC.

    Accepts timezone-aware datetime or ISO 8601 string representation.
    Raises ValueError if a naive datetime or string without tzinfo is passed, preventing
    silent timezone confusion across `published_at`, `observed_at`, and `event_time`.
    """
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception as exc:
            raise ValueError(
                f"{field_name} must be a valid ISO 8601 datetime string, got: {dt!r}"
            ) from exc
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(
            f"{field_name} must be a timezone-aware datetime (UTC required), got naive datetime: {dt!r}"
        )
    return dt.astimezone(timezone.utc)


def normalize_text(value: str | None) -> str:
    """Collapse internal whitespace and strip leading/trailing spaces."""
    if not value:
        return ""
    return _WHITESPACE_RE.sub(" ", value).strip()


def normalize_url(url: str | None) -> str | None:
    """Normalize URL for consistent deduplication (Blueprint Section 3.4).

    - Lowercases scheme and hostname
    - Removes default ports (:80 for http, :443 for https)
    - Drops URL fragments (#...)
    - Removes common tracking query parameters (utm_*, fbclid, gclid)
    - Sorts remaining query parameters deterministically
    """
    if not url or not url.strip():
        return None

    raw = url.strip()
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw

    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    port = parsed.port

    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    netloc = f"{hostname}:{port}" if port else hostname
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    filtered_query.sort(key=lambda pair: (pair[0], pair[1]))
    query_str = urlencode(filtered_query, doseq=True)

    return urlunsplit((scheme, netloc, path, query_str, ""))


def compute_dedupe_key(
    *,
    source_id: str,
    external_id: str | None = None,
    url: str | None = None,
    title: str | None = None,
    published_at: datetime | None = None,
    body_or_summary: str | None = None,
) -> str:
    """Compute a deterministic deduplication key following Blueprint Section 3.4.

    Priority:
    1. Source-provided stable unique ID (`external_id`) -> `ext:<sha256>`
    2. Source ID + normalized URL -> `url:<sha256>`
    3. Fallback fingerprint (`source_id` + normalized `title` + `published_at` or summary) -> `fbk:<sha256>`
    """
    clean_source = source_id.strip()
    if not clean_source:
        raise ValueError("source_id must not be empty when computing dedupe_key")

    clean_external_id = (external_id or "").strip()
    if clean_external_id:
        digest = _sha256_hex(f"{clean_source}\x1f{clean_external_id}")
        return f"ext:{digest}"

    norm_url = normalize_url(url)
    if norm_url:
        digest = _sha256_hex(f"{clean_source}\x1f{norm_url}")
        return f"url:{digest}"

    norm_title = normalize_text(title).lower()
    norm_body = normalize_text(body_or_summary)[:512].lower()
    pub_iso = ""
    if published_at is not None:
        utc_pub = ensure_utc(published_at, field_name="published_at")
        pub_iso = utc_pub.isoformat() if utc_pub else ""

    if not norm_title and not norm_body:
        raise ValueError(
            "Cannot compute fallback dedupe_key when external_id, url, title, and body_or_summary are all empty"
        )

    digest = _sha256_hex(f"{clean_source}\x1f{norm_title}\x1f{pub_iso}\x1f{norm_body}")
    return f"fbk:{digest}"


def compute_alert_idempotency_key(
    *,
    incident_id: int,
    channel: str,
    action: str,
    policy_version: str,
    change_identifier: str = "initial",
) -> str:
    """Compute a deterministic alert idempotency key (Blueprint Section 6.3).

    Format combines:
    - incident_id
    - channel & alert action type
    - policy_version (e.g., `R001:v1`)
    - change_identifier (e.g., `initial` or severity escalation token `severity:high->critical`)
    """
    if incident_id <= 0:
        raise ValueError("incident_id must be a positive integer")
    clean_channel = channel.strip().lower()
    clean_action = action.strip().lower()
    clean_policy = policy_version.strip()
    clean_change = change_identifier.strip()
    if not (clean_channel and clean_action and clean_policy and clean_change):
        raise ValueError(
            "channel, action, policy_version, and change_identifier must all be non-empty"
        )

    raw_token = f"{incident_id}:{clean_channel}:{clean_action}:{clean_policy}:{clean_change}"
    if len(raw_token) <= 200:
        return f"alert:{raw_token}"
    digest = _sha256_hex(raw_token)
    return f"alert:{incident_id}:{clean_channel}:{clean_action}:{digest[:32]}"


def _sha256_hex(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
