"""SHA-256 content-keyed cache for batch LLM article classifications (T14-2)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import threading
from typing import Any

from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.pipeline.classifier.base import ArticleClassificationResult

logger = logging.getLogger(__name__)


def compute_classification_cache_key(
    *,
    prompt_version: str,
    title: str,
    lead: str = "",
) -> str:
    """Compute a deterministic SHA-256 key from prompt version, normalized title, and lead."""
    clean_version = str(prompt_version or "").strip()
    clean_title = " ".join(str(title or "").split())
    clean_lead = " ".join(str(lead or "").split())[:220]
    raw = f"{clean_version}|{clean_title}|{clean_lead}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ClassificationCache:
    """Fail-open memory + file JSON cache keyed by SHA-256(prompt_version|title|lead)."""

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        ttl_days: int = 7,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._ttl = timedelta(days=max(1, int(ttl_days)))
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._memory: dict[str, tuple[datetime, dict[str, Any]]] = {}

    @property
    def cache_dir(self) -> Path:
        """Directory storing SHA-256 cached classification files."""
        return self._cache_dir

    def get(
        self,
        key: str,
        *,
        item_id: int,
        now: datetime | None = None,
    ) -> ArticleClassificationResult | None:
        """Look up a cached classification if present and within TTL."""
        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None

        payload: dict[str, Any] | None = None
        with self._lock:
            mem_entry = self._memory.get(key)
            if mem_entry is not None:
                cached_at, stored_payload = mem_entry
                if current_time - cached_at <= self._ttl:
                    payload = dict(stored_payload)
                else:
                    self._memory.pop(key, None)

        if payload is None:
            cache_file = self._cache_dir / f"{key}.json"
            if not cache_file.is_file():
                return None
            try:
                envelope = json.loads(cache_file.read_text(encoding="utf-8"))
                cached_at_raw = datetime.fromisoformat(str(envelope["cached_at"]))
                cached_at = ensure_utc(cached_at_raw) or current_time
                if current_time - cached_at > self._ttl:
                    return None
                raw_result = envelope.get("result")
                if not isinstance(raw_result, dict):
                    return None
                with self._lock:
                    self._memory[key] = (cached_at, dict(raw_result))
                payload = dict(raw_result)
            except Exception as exc:
                logger.debug(
                    "LLM cache read failed for key=%s: %s",
                    key,
                    sanitize_error_message(str(exc)),
                )
                return None

        payload["id"] = item_id
        payload["cached"] = True
        try:
            return ArticleClassificationResult.model_validate(payload)
        except Exception as exc:
            logger.debug(
                "LLM cache entry invalid for key=%s: %s",
                key,
                sanitize_error_message(str(exc)),
            )
            return None

    def put(
        self,
        key: str,
        result: ArticleClassificationResult,
        *,
        now: datetime | None = None,
    ) -> None:
        """Persist a validated classification result to memory and disk (fail-open on IO error)."""
        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None

        stored = result.model_dump(mode="json")
        stored.pop("id", None)
        stored.pop("cached", None)

        with self._lock:
            self._memory[key] = (current_time, stored)

        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = self._cache_dir / f"{key}.json"
            envelope = {
                "key": key,
                "cached_at": current_time.isoformat(),
                "result": stored,
            }
            cache_file.write_text(
                json.dumps(envelope, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug(
                "LLM cache write failed for key=%s: %s",
                key,
                sanitize_error_message(str(exc)),
            )
