"""Operator-only observability logs kept in Redis (T28B Steps 6-7).

* Ingest failure log: latest 20 failures per source (7-day TTL), per-class hourly counters, error classifier
  and secret/query masking. The public API and pages never read this module.
* AI status: per-model last success/error, 24h success/fail/rule-fallback counters, a snapshot of the classifier
  chain (cooldown + daily budget) published by the worker, the 정상/저하/중단 state machine and a
  rate-limited Discord ops notice.

Every Redis access is fail-open: an unreachable Redis must never break collection, classification or /admin.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any

from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------------------ ingest failures
INGEST_ERROR_CLASSES: tuple[str, ...] = (
    "timeout",
    "dns",
    "tls",
    "http_4xx",
    "http_5xx",
    "proxy_denied",
    "parse_error",
    "empty_feed",
    "rate_limited",
    "other",
)
INGEST_LOG_PER_SOURCE = 20
INGEST_LOG_TTL_SEC = 7 * 24 * 3600
COUNTER_TTL_SEC = 3 * 24 * 3600
BROKEN_CONSECUTIVE_FAILURES = 3
BROKEN_STALE_SECONDS = 15 * 60
MAX_MESSAGE_CHARS = 300

_URL_QUERY_RE = re.compile(r"(https?://[^\s?#'\"<>]+)\?[^\s'\"<>]*")
_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@]+@")
_LONG_SECRET_RE = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")
_KV_SECRET_RE = re.compile(r"(?i)\b(api[_-]?key|key|token|secret|password|passwd|auth|signature|sig)\b\s*[=:]\s*[^\s&'\",;]+")

_DNS_HINTS = ("name or service not known", "nodename nor servname", "getaddrinfo", "temporary failure in name resolution", "dns")
_TLS_HINTS = ("ssl", "tls", "certificate", "handshake")
_PROXY_HINTS = ("proxy", "tinyproxy", "connect tunnel", "filtered", "not allowed by proxy")


def mask_ops_text(text: str | None, *, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Strip URL query strings / userinfo, key=value secrets and long token-like strings; cap the length."""
    if not text:
        return ""
    out = sanitize_error_message(str(text)) or ""
    out = _URL_USERINFO_RE.sub(r"\1***@", out)
    out = _URL_QUERY_RE.sub(r"\1?***", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=***", out)
    out = _LONG_SECRET_RE.sub("***", out)
    out = " ".join(out.split())
    return out if len(out) <= limit else out[: limit - 1] + "…"


def classify_ingest_error(failure_type: Any, message: str | None = None) -> str:
    """Map the collector's failure type (+ message hints) to one of :data:`INGEST_ERROR_CLASSES`."""
    ft = str(getattr(failure_type, "value", failure_type) or "").lower()
    msg = (message or "").lower()
    if ft == "timeout":
        return "timeout"
    if ft == "http_429":
        return "rate_limited"
    if ft == "http_5xx":
        return "http_5xx"
    if ft == "parse_error":
        return "parse_error"
    if ft == "empty_anomaly":
        return "empty_feed"
    if ft in ("http_401_403", "http_404"):
        return "proxy_denied" if any(h in msg for h in _PROXY_HINTS) else "http_4xx"
    if ft == "network_error":
        if any(h in msg for h in _PROXY_HINTS):
            return "proxy_denied"
        if any(h in msg for h in _DNS_HINTS):
            return "dns"
        if any(h in msg for h in _TLS_HINTS):
            return "tls"
        m = re.search(r"http (\d{3})", msg)
        if m:
            code = int(m.group(1))
            return "http_5xx" if code >= 500 else "http_4xx" if 400 <= code < 500 else "other"
        return "other"
    # UNKNOWN / anything else: httpx.ProxyError ("403 Filtered" from tinyproxy) is not a NetworkError, so the
    # collector reports it as UNKNOWN. Seen on NCP 2026-12-06 (U.S. DoD RSS redirect outside the allowlist).
    if any(h in msg for h in _PROXY_HINTS):
        return "proxy_denied"
    return "other"


def _hour_key(prefix: str, at: datetime) -> str:
    return f"{prefix}:{at.astimezone(timezone.utc).strftime('%Y%m%d%H')}"


def _utc(at: datetime | None) -> datetime:
    at = at or datetime.now(timezone.utc)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


class IngestFailureLog:
    """Redis-backed latest-N failure log per source with hourly per-class counters (fail-open)."""

    def __init__(self, client: Any | None) -> None:
        self._c = client

    def record(
        self,
        *,
        source_id: str,
        source_name: str,
        failure_type: Any,
        message: str | None,
        at: datetime | None = None,
    ) -> str | None:
        """Append one failure; returns the error class (or None when Redis is unavailable)."""
        cls = classify_ingest_error(failure_type, message)
        if self._c is None:
            return None
        at = _utc(at)
        entry = json.dumps(
            {
                "at": at.isoformat(),
                "class": cls,
                "failure_type": str(getattr(failure_type, "value", failure_type)),
                "message": mask_ops_text(message),
                "source_name": mask_ops_text(source_name, limit=80),
            },
            ensure_ascii=False,
        )
        try:
            key = f"ops:ingest:fail:{source_id}"
            self._c.lpush(key, entry)
            self._c.ltrim(key, 0, INGEST_LOG_PER_SOURCE - 1)
            self._c.expire(key, INGEST_LOG_TTL_SEC)
            ck = _hour_key("ops:ingest:cnt", at)
            self._c.hincrby(ck, cls, 1)
            self._c.expire(ck, COUNTER_TTL_SEC)
        except Exception as exc:  # fail-open
            logger.warning("ingest failure log write skipped: %s", mask_ops_text(str(exc)))
            return cls
        return cls

    def recent(self, source_id: str, n: int = INGEST_LOG_PER_SOURCE) -> list[dict[str, Any]]:
        if self._c is None:
            return []
        try:
            raw = self._c.lrange(f"ops:ingest:fail:{source_id}", 0, max(0, n) - 1)
        except Exception as exc:
            logger.warning("ingest failure log read skipped: %s", mask_ops_text(str(exc)))
            return []
        out: list[dict[str, Any]] = []
        for item in raw or []:
            try:
                out.append(json.loads(item))
            except (TypeError, ValueError):
                continue
        return out

    def counts_24h(self, now: datetime | None = None) -> dict[str, int]:
        now = _utc(now)
        totals = {c: 0 for c in INGEST_ERROR_CLASSES}
        if self._c is None:
            return totals
        try:
            for h in range(24):
                data = self._c.hgetall(_hour_key("ops:ingest:cnt", now - timedelta(hours=h))) or {}
                for k, v in data.items():
                    if k in totals:
                        totals[k] += int(v)
        except Exception as exc:
            logger.warning("ingest failure counters read skipped: %s", mask_ops_text(str(exc)))
        return totals


def build_ingest_failure_view(
    sources: Sequence[Mapping[str, Any]],
    log: IngestFailureLog,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Admin tab payload: broken sources first, each with its latest failures; plus 24h per-class counts."""
    now = _utc(now)
    rows: list[dict[str, Any]] = []
    for src in sources:
        failures = int(src.get("consecutive_failures") or 0)
        raw = src.get("last_success_at")
        age = None
        if raw:
            try:
                last = datetime.fromisoformat(str(raw))
                last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
                age = max(0.0, (now - last).total_seconds())
            except ValueError:
                age = None
        broken = failures >= BROKEN_CONSECUTIVE_FAILURES or age is None or age > BROKEN_STALE_SECONDS
        recent = log.recent(str(src.get("id")), 5)
        rows.append(
            {
                "id": src.get("id"),
                "name": src.get("name"),
                "consecutive_failures": failures,
                "last_success_at": raw,
                "age_minutes": None if age is None else int(age // 60),
                "broken": broken,
                "last_class": recent[0]["class"] if recent else None,
                "recent": recent,
            }
        )
    rows.sort(key=lambda r: (not r["broken"], -r["consecutive_failures"], not r["recent"], str(r["name"])))
    counts = log.counts_24h(now)
    return {
        "rows": rows,
        "broken_count": sum(1 for r in rows if r["broken"]),
        "counts_24h": counts,
        "total_24h": sum(counts.values()),
        "classes": list(INGEST_ERROR_CLASSES),
        "redis_available": log._c is not None,
    }


# ------------------------------------------------------------------------------------------------ AI status
AI_ERROR_CLASSES: tuple[str, ...] = (
    "quota_exhausted",
    "rate_limited_429",
    "auth_error",
    "timeout",
    "server_error",
    "parse_error",
)
AI_WARN_SECONDS = 30 * 60
AI_NOTICE_COOLDOWN_SEC = 60 * 60
AI_STATE_LABELS = {"ok": "정상", "degraded": "저하", "down": "중단", "unknown": "기록 없음", "disabled": "규칙 전용(AI 꺼짐)"}


def classify_ai_error(exc: BaseException) -> str:
    """Map a classifier exception to one of :data:`AI_ERROR_CLASSES`."""
    name = exc.__class__.__name__
    msg = str(getattr(exc, "message", None) or exc).lower()
    if name == "QuotaExhaustedError":
        return "rate_limited_429"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    if any(t in msg for t in ("401", "403", "api key", "permission", "unauthorized", "forbidden", "auth")):
        return "auth_error"
    if any(t in msg for t in ("parse", "json", "schema", "decode", "malformed")):
        return "parse_error"
    return "server_error"


class AiStatusStore:
    """Redis summary of classifier health, written by the worker, read by /admin (fail-open)."""

    def __init__(self, client: Any | None) -> None:
        self._c = client

    def _get(self, key: str) -> dict[str, Any]:
        if self._c is None:
            return {}
        try:
            raw = self._c.get(key)
            return json.loads(raw) if raw else {}
        except Exception as exc:
            logger.warning("ai status read skipped: %s", mask_ops_text(str(exc)))
            return {}

    def _set(self, key: str, value: Mapping[str, Any], ttl: int = INGEST_LOG_TTL_SEC) -> None:
        if self._c is None:
            return
        try:
            self._c.set(key, json.dumps(value, ensure_ascii=False), ex=ttl)
        except Exception as exc:
            logger.warning("ai status write skipped: %s", mask_ops_text(str(exc)))

    def _count(self, at: datetime, field: str) -> None:
        if self._c is None:
            return
        try:
            ck = _hour_key("ops:ai:cnt", at)
            self._c.hincrby(ck, field, 1)
            self._c.expire(ck, COUNTER_TTL_SEC)
        except Exception as exc:
            logger.warning("ai status counter skipped: %s", mask_ops_text(str(exc)))

    def record_success(self, model: str, at: datetime | None = None) -> None:
        at = _utc(at)
        last = self._get(f"ops:ai:last:{model}")
        last["last_success_at"] = at.isoformat()
        self._set(f"ops:ai:last:{model}", last)
        self._count(at, f"{model}|ok")

    def record_failure(self, model: str, error_class: str, at: datetime | None = None) -> None:
        at = _utc(at)
        error_class = error_class if error_class in AI_ERROR_CLASSES else "server_error"
        last = self._get(f"ops:ai:last:{model}")
        last["last_error_at"] = at.isoformat()
        last["last_error_class"] = error_class
        self._set(f"ops:ai:last:{model}", last)
        self._count(at, f"{model}|fail")

    def record_rule_fallback(self, at: datetime | None = None) -> None:
        self._count(_utc(at), "rule_fallback")

    def publish_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        self._set("ops:ai:snapshot", snapshot, ttl=24 * 3600)

    def summary(self, now: datetime | None = None) -> dict[str, Any]:
        now = _utc(now)
        snap = self._get("ops:ai:snapshot")
        models: dict[str, dict[str, Any]] = {}
        for name, info in (snap.get("models") or {}).items():
            models[name] = {
                "cooldown_until": info.get("cooldown_until"),
                "daily_count": int(info.get("daily_count") or 0),
                "ok_24h": 0,
                "fail_24h": 0,
            }
        rule_fallback = 0
        if self._c is not None:
            try:
                for h in range(24):
                    data = self._c.hgetall(_hour_key("ops:ai:cnt", now - timedelta(hours=h))) or {}
                    for k, v in data.items():
                        if k == "rule_fallback":
                            rule_fallback += int(v)
                            continue
                        model, _, kind = k.partition("|")
                        entry = models.setdefault(
                            model, {"cooldown_until": None, "daily_count": 0, "ok_24h": 0, "fail_24h": 0}
                        )
                        if kind == "ok":
                            entry["ok_24h"] += int(v)
                        elif kind == "fail":
                            entry["fail_24h"] += int(v)
            except Exception as exc:
                logger.warning("ai status counters read skipped: %s", mask_ops_text(str(exc)))
        for name, entry in models.items():
            entry.update({k: v for k, v in self._get(f"ops:ai:last:{name}").items()})
            cd = entry.get("cooldown_until")
            entry["in_cooldown"] = bool(cd and _parse_iso(cd) > now)
        return {
            "models": models,
            "daily_cap": int(snap.get("daily_cap") or 0),
            "snapshot_at": snap.get("updated_at"),
            "ok_24h": sum(m["ok_24h"] for m in models.values()),
            "fail_24h": sum(m["fail_24h"] for m in models.values()),
            "rule_fallback_24h": rule_fallback,
            "redis_available": self._c is not None,
        }


def _parse_iso(raw: Any) -> datetime:
    try:
        return _utc(datetime.fromisoformat(str(raw)))
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)


def evaluate_ai_state(summary: Mapping[str, Any], *, llm_enabled: bool, now: datetime | None = None) -> dict[str, Any]:
    """Return {state, label, reason, last_success_at, last_success_warn, error_count} (정상/저하/중단)."""
    now = _utc(now)
    models = summary.get("models") or {}
    successes = [_parse_iso(m["last_success_at"]) for m in models.values() if m.get("last_success_at")]
    errors = [_parse_iso(m["last_error_at"]) for m in models.values() if m.get("last_error_at")]
    last_success = max(successes) if successes else None
    last_error = max(errors) if errors else None
    warn = last_success is not None and (now - last_success).total_seconds() >= AI_WARN_SECONDS
    result: dict[str, Any] = {
        "last_success_at": last_success.isoformat() if last_success else None,
        "last_error_at": last_error.isoformat() if last_error else None,
        "last_success_warn": warn,
        "error_count": int(summary.get("fail_24h") or 0),
    }
    if not llm_enabled:
        state, reason = "disabled", "AI 분류가 꺼져 있어 규칙 기반으로만 동작합니다."
    elif not models and not summary.get("rule_fallback_24h"):
        state, reason = "unknown", "워커가 아직 AI 상태를 기록하지 않았습니다 (Redis 미연결이거나 호출 전)."
    else:
        in_cd = [n for n, m in models.items() if m.get("in_cooldown")]
        capped = [
            n for n, m in models.items()
            if summary.get("daily_cap") and int(m.get("daily_count") or 0) >= int(summary["daily_cap"])
        ]
        blocked = set(in_cd) | set(capped)
        recent_err = last_error is not None and (now - last_error).total_seconds() < AI_WARN_SECONDS
        stale_success = last_success is None or (now - last_success).total_seconds() >= AI_WARN_SECONDS
        if models and len(blocked) == len(models):
            state, reason = "down", "모든 모델이 쿨다운 또는 일일 한도 소진 상태입니다 (규칙 기반으로 대체 중)."
        elif recent_err and stale_success:
            state, reason = "down", "최근 30분간 성공한 호출이 없고 오류가 계속되고 있습니다."
        elif blocked or recent_err:
            state, reason = "degraded", "일부 모델이 쿨다운/한도 소진이거나 최근 30분 내 오류가 있었습니다."
        else:
            state, reason = "ok", "최근 호출이 정상입니다."
    result.update({"state": state, "label": AI_STATE_LABELS[state], "reason": reason})
    return result


def send_ops_notice(settings: Any, text: str, *, post: Any | None = None) -> bool:
    """Post one short ops notice to the ops Discord channel (never the incident channels). Fail-open."""
    secret = getattr(settings, "discord_ops_webhook_url", None)
    url = secret.get_secret_value().strip() if secret is not None and hasattr(secret, "get_secret_value") else ""
    if not url:
        return False
    try:
        if post is None:
            import httpx

            post = httpx.post
        resp = post(url, json={"content": mask_ops_text(text, limit=500)}, timeout=5.0)
        return 200 <= int(getattr(resp, "status_code", 0)) < 300
    except Exception as exc:
        logger.warning("ops notice not sent: %s", mask_ops_text(str(exc)))
        return False


class AiStatusRecorder:
    """Worker-side facade: record events, publish the chain snapshot, log state transitions, notify (60 min cooldown)."""

    def __init__(self, client: Any | None, settings: Any, *, post: Any | None = None, now_fn: Any = None) -> None:
        self.store = AiStatusStore(client)
        self._c = client
        self._settings = settings
        self._post = post
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    def on_success(self, model: str) -> None:
        self.store.record_success(model, self._now())

    def on_failure(self, model: str, error_class: str) -> None:
        self.store.record_failure(model, error_class, self._now())

    def on_rule_fallback(self) -> None:
        self.store.record_rule_fallback(self._now())

    def on_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        now = self._now()
        self.store.publish_snapshot({**snapshot, "updated_at": now.isoformat()})
        self.check_transition(now)

    def check_transition(self, now: datetime | None = None) -> str | None:
        """Detect a state change; log it and send at most one ops notice per cooldown. Returns the new state."""
        now = _utc(now or self._now())
        if self._c is None:
            return None
        info = evaluate_ai_state(
            self.store.summary(now), llm_enabled=bool(getattr(self._settings, "llm_enabled", False)), now=now
        )
        new = info["state"]
        prev_doc = self.store._get("ops:ai:state")
        prev = prev_doc.get("state")
        if prev == new:
            return None
        self.store._set("ops:ai:state", {"state": new, "since": now.isoformat()})
        logger.warning("AI status transition: %s -> %s (%s)", prev or "-", new, info["reason"])
        if prev is None or new in ("unknown", "disabled"):
            return new
        last_notice = _parse_iso(self.store._get("ops:ai:notice").get("at", "1970-01-01T00:00:00+00:00"))
        if (now - last_notice).total_seconds() < AI_NOTICE_COOLDOWN_SEC:
            return new
        sent = send_ops_notice(
            self._settings,
            f"[운영] AI 분류 상태 {AI_STATE_LABELS.get(prev, prev)} → {info['label']}: {info['reason']}",
            post=self._post,
        )
        if sent:
            self.store._set("ops:ai:notice", {"at": now.isoformat()}, ttl=2 * AI_NOTICE_COOLDOWN_SEC)
        return new


# --------------------------------------------------------------------------------------------- wiring helpers
def resolve_ops_redis_client(settings: Any | None = None, preferred: Any | None = None) -> Any | None:
    """Redis client for ops logs: the app's own client when it has one, else the worker-side fail-open client."""
    if preferred is not None:
        return preferred
    try:
        from war_alarm.monitoring.telemetry_signals import _get_aisstream_redis_client

        return _get_aisstream_redis_client(settings)
    except Exception as exc:
        logger.debug("ops redis client unavailable: %s", exc)
        return None


def make_ai_status_recorder(settings: Any) -> AiStatusRecorder | None:
    """Recorder for the classifier chain; None when no shared Redis exists (status simply is not recorded)."""
    client = resolve_ops_redis_client(settings)
    return AiStatusRecorder(client, settings) if client is not None else None
