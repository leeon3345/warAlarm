"""Fail-open classifier chain orchestrating cache, batching, rate limits, cooldowns, and fallback (T14-2)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.ops_log import classify_ai_error
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.pipeline.classifier.base import (
    CLASSIFIER_PROMPT_VERSION,
    ArticleClassificationInput,
    ArticleClassificationResult,
    BaseArticleClassifier,
    ClassifierError,
    ClassifierTransientError,
    QuotaExhaustedError,
)
from war_alarm.pipeline.classifier.cache import (
    ClassificationCache,
    compute_classification_cache_key,
)
from war_alarm.pipeline.classifier.gemini import (
    DEFAULT_GEMINI_FALLBACK_MODELS,
    GeminiArticleClassifier,
)

if TYPE_CHECKING:
    from war_alarm.config import Settings

logger = logging.getLogger(__name__)


class FallbackClassifierChain:
    """Orchestrates cache lookup, micro-batching, budget/cooldown gating, and fail-open fallback.

    Note: `max_daily_requests` acts as a per-host / per-`state_dir` soft daily cap persisted in
    `_daily_budget.json` across restarts. Strict account-wide enforcement across multiple independent
    hosts requires a shared Redis/database counter.
    """

    def __init__(
        self,
        providers: Sequence[BaseArticleClassifier],
        *,
        cache: ClassificationCache | None = None,
        state_dir: Path | str | None = None,
        batch_size: int = 15,
        min_interval_sec: float = 5.0,
        max_daily_requests: int = 400,
        cooldown_sec: int = 300,
        max_cooldown_sec: int = 1800,
        transient_cooldown_sec: int = 45,
        low_priority_reserve_ratio: float = 0.25,
        prompt_version: str = CLASSIFIER_PROMPT_VERSION,
        metrics: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = utc_now,
        status_recorder: Any | None = None,
    ) -> None:
        self._status_recorder = status_recorder  # T28B: operator AI-status log (fail-open, optional)
        self._providers = list(providers)
        self._cache = cache
        resolved_state_dir = state_dir if state_dir is not None else (cache.cache_dir if cache is not None else None)
        self._state_dir = Path(resolved_state_dir) if resolved_state_dir is not None else None
        self._batch_size = max(1, int(batch_size))
        self._min_interval_sec = max(0.0, float(min_interval_sec))
        self._max_daily_requests = max(1, int(max_daily_requests))
        self._cooldown_sec = max(1, int(cooldown_sec))
        self._max_cooldown_sec = max(self._cooldown_sec, int(max_cooldown_sec))
        self._transient_cooldown_sec = max(1, min(int(transient_cooldown_sec), self._cooldown_sec))
        self._low_priority_reserve_ratio = min(0.9, max(0.0, float(low_priority_reserve_ratio)))
        self._prompt_version = prompt_version
        self._metrics = metrics
        self._clock = clock
        self._sleeper = sleeper
        self._now_fn = now_fn

        provider_name_counts: dict[str, int] = {}
        for p in self._providers:
            provider_name_counts[p.provider_name] = provider_name_counts.get(p.provider_name, 0) + 1
        self._multi_model_providers: frozenset[str] = frozenset(
            pname for pname, cnt in provider_name_counts.items() if cnt > 1
        )

        self._budget_lock = threading.Lock()
        self._last_request_mono: dict[str, float] = {}
        self._cooldown_until: dict[str, datetime] = {}
        self._consecutive_429_counts: dict[str, int] = {}
        self._daily_counts: dict[str, tuple[str, int]] = {}

    def _quota_key(self, provider: BaseArticleClassifier) -> str:
        """Return model-scoped quota/cooldown key when multiple models of the same provider are chained."""
        pname = provider.provider_name
        if pname in self._multi_model_providers:
            return f"{pname}:{provider.model_name}"
        return pname

    def _matching_quota_keys(self, name: str) -> list[str]:
        if ":" in name:
            for p in self._providers:
                if f"{p.provider_name}:{p.model_name}" == name:
                    return [self._quota_key(p)]
            return [name]
        matched = [self._quota_key(p) for p in self._providers if p.provider_name == name]
        return matched if matched else [name]

    def close(self) -> None:
        for provider in self._providers:
            try:
                provider.close()
            except Exception as exc:
                logger.debug("LLM provider %r close failed: %s", provider.provider_name, exc)

    # ---- T28B: operator AI status (Redis summary written through ``status_recorder``; never raises) ----
    def status_snapshot(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Cooldown + daily budget per model, as published to the operator console."""
        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None
        models: dict[str, Any] = {}
        for provider in self._providers:
            qkey = self._quota_key(provider)
            until = self._cooldown_until.get(qkey)
            active = until is not None and current_time < until
            models[qkey] = {
                "cooldown_until": until.isoformat() if active and until is not None else None,
                "daily_count": self.daily_request_count(qkey, now=current_time),
            }
        return {"models": models, "daily_cap": self._max_daily_requests}

    def _ai_event(self, kind: str, model: str = "", error_class: str = "") -> None:
        rec = self._status_recorder
        if rec is None:
            return
        try:
            if kind == "ok":
                rec.on_success(model)
            elif kind == "fail":
                rec.on_failure(model, error_class)
            elif kind == "fallback":
                rec.on_rule_fallback()
            rec.on_snapshot(self.status_snapshot())
        except Exception as exc:  # observability must never affect classification
            logger.debug("AI status recording skipped: %s", exc)

    def _emit_request_metric(self, *, provider: str, outcome: str) -> None:
        if self._metrics is not None and hasattr(self._metrics, "record_llm_request"):
            try:
                self._metrics.record_llm_request(provider=provider, outcome=outcome)
            except Exception as exc:
                logger.debug("LLM request metric emit failed: %s", exc)

    def _emit_fallback_metric(self, *, reason: str) -> None:
        if self._metrics is not None and hasattr(self._metrics, "record_llm_fallback"):
            try:
                self._metrics.record_llm_fallback(reason=reason)
            except Exception as exc:
                logger.debug("LLM fallback metric emit failed: %s", exc)

    def _is_quota_key_in_cooldown(self, qkey: str, current_time: datetime) -> bool:
        until = self._cooldown_until.get(qkey)
        if until is None:
            return False
        if current_time >= until:
            self._cooldown_until.pop(qkey, None)
            return False
        return True

    def is_in_cooldown(self, provider_name: str, *, now: datetime | None = None) -> bool:
        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None
        if provider_name in self._cooldown_until:
            return self._is_quota_key_in_cooldown(provider_name, current_time)
        keys = self._matching_quota_keys(provider_name)
        active_flags = [self._is_quota_key_in_cooldown(k, current_time) for k in keys]
        return bool(active_flags) and all(active_flags)

    def _compute_429_backoff_seconds(self, qkey: str, retry_after_sec: float | None) -> float:
        """Compute short exponential backoff on 429 (300s -> 600s -> 1200s -> max 1800s), avoiding 17h locks."""
        strike = self._consecutive_429_counts.get(qkey, 0) + 1
        self._consecutive_429_counts[qkey] = strike
        exp_cd = float(self._cooldown_sec) * (2 ** (strike - 1))
        retry_hint = min(float(retry_after_sec or 0.0), exp_cd)
        return min(float(self._max_cooldown_sec), max(exp_cd, retry_hint))

    def _read_budget_file(self) -> dict[str, tuple[str, int]]:
        if self._state_dir is None:
            return dict(self._daily_counts)
        budget_file = self._state_dir / "_daily_budget.json"
        if not budget_file.is_file():
            return dict(self._daily_counts)
        try:
            raw = json.loads(budget_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return dict(self._daily_counts)
            loaded: dict[str, tuple[str, int]] = {}
            for pname, entry in raw.items():
                if isinstance(entry, dict) and isinstance(entry.get("day"), str):
                    loaded[str(pname)] = (entry["day"], max(0, int(entry.get("count", 0))))
            return loaded
        except Exception:
            return dict(self._daily_counts)

    def _write_budget_file(self, counts: dict[str, tuple[str, int]]) -> None:
        if self._state_dir is None:
            return
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            budget_file = self._state_dir / "_daily_budget.json"
            temp_file = self._state_dir / f"._daily_budget.{os.getpid()}.{threading.get_ident()}.tmp"
            payload = {
                pname: {"day": day_str, "count": cnt}
                for pname, (day_str, cnt) in counts.items()
            }
            temp_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(temp_file, budget_file)
        except Exception as exc:
            logger.debug(
                "Failed to persist LLM daily budget counter: %s",
                sanitize_error_message(str(exc)),
            )

    def _with_budget_state(
        self,
        fn: Callable[[dict[str, tuple[str, int]]], Any],
        *,
        persist: bool = False,
    ) -> Any:
        with self._budget_lock:
            lock_fh = None
            try:
                if self._state_dir is not None and fcntl is not None:
                    self._state_dir.mkdir(parents=True, exist_ok=True)
                    lock_path = self._state_dir / "_daily_budget.lock"
                    lock_fh = lock_path.open("a+", encoding="utf-8")
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                if lock_fh is not None:
                    lock_fh.close()
                    lock_fh = None

            try:
                counts = self._read_budget_file()
                result = fn(counts)
                self._daily_counts.update(counts)
                if persist:
                    self._write_budget_file(counts)
                return result
            finally:
                if lock_fh is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_fh.close()

    def daily_request_count(self, provider_name: str, *, now: datetime | None = None) -> int:
        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None
        day_str = current_time.date().isoformat()
        keys = self._matching_quota_keys(provider_name)

        def _read(counts: dict[str, tuple[str, int]]) -> int:
            if provider_name in counts:
                s_day, cnt = counts[provider_name]
                return cnt if s_day == day_str else 0
            total = 0
            for k in keys:
                stored_day, count = counts.get(k, (day_str, 0))
                if stored_day == day_str:
                    total += count
            return total

        return int(self._with_budget_state(_read, persist=False))

    def _effective_daily_cap(self, *, priority: int = 1) -> int:
        if priority <= 1 or self._max_daily_requests < 4:
            return self._max_daily_requests
        return max(1, int(self._max_daily_requests * (1.0 - self._low_priority_reserve_ratio)))

    def has_residual_quota_for_low_priority(self, *, now: datetime | None = None) -> bool:
        """Return True if at least one non-cooled-down provider has budget below the Priority-2 cap."""
        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None
        low_cap = self._effective_daily_cap(priority=2)
        for provider in self._providers:
            qkey = self._quota_key(provider)
            if self._is_quota_key_in_cooldown(qkey, current_time):
                continue
            if self.daily_request_count(qkey, now=current_time) < low_cap:
                return True
        return False

    def _enforce_min_interval(self, quota_key: str) -> None:
        if self._min_interval_sec <= 0.0:
            return
        last_mono = self._last_request_mono.get(quota_key)
        if last_mono is not None:
            elapsed = self._clock() - last_mono
            if elapsed < self._min_interval_sec:
                self._sleeper(self._min_interval_sec - elapsed)
        self._last_request_mono[quota_key] = self._clock()

    def _consume_daily_budget(
        self,
        quota_key: str,
        current_time: datetime,
        *,
        priority: int = 1,
    ) -> bool:
        day_str = current_time.date().isoformat()
        effective_cap = self._effective_daily_cap(priority=priority)

        def _consume(counts: dict[str, tuple[str, int]]) -> bool:
            stored_day, count = counts.get(quota_key, (day_str, 0))
            if stored_day != day_str:
                count = 0
            if count >= effective_cap:
                return False
            counts[quota_key] = (day_str, count + 1)
            return True

        return bool(self._with_budget_state(_consume, persist=True))

    def classify_batch(
        self,
        items: list[ArticleClassificationInput],
        *,
        now: datetime | None = None,
        priority: int = 1,
    ) -> dict[int, ArticleClassificationResult]:
        """Classify items via cache + batched providers; fails open cleanly per item on errors."""
        if not items:
            return {}

        current_time = ensure_utc(now, field_name="now") if now else self._now_fn()
        assert current_time is not None

        results: dict[int, ArticleClassificationResult] = {}
        key_groups: dict[str, list[ArticleClassificationInput]] = {}

        for item in items:
            key = compute_classification_cache_key(
                prompt_version=self._prompt_version,
                title=item.title,
                lead=item.lead,
            )
            if self._cache is not None:
                cached = self._cache.get(key, item_id=item.id, now=current_time)
                if cached is not None:
                    results[item.id] = cached
                    self._emit_request_metric(
                        provider=cached.provider or "cache",
                        outcome="cache_hit",
                    )
                    continue
            key_groups.setdefault(key, []).append(item)

        if not key_groups:
            return results

        if not self._providers:
            self._emit_fallback_metric(reason="no_provider_configured")
            self._ai_event("fallback")
            return results

        unique_items: list[tuple[str, ArticleClassificationInput]] = [
            (key, group[0]) for key, group in key_groups.items()
        ]

        for start in range(0, len(unique_items), self._batch_size):
            chunk_pairs = unique_items[start : start + self._batch_size]
            chunk_inputs = [rep for _, rep in chunk_pairs]
            id_to_key = {rep.id: key for key, rep in chunk_pairs}
            chunk_results = self._classify_chunk_with_fallback(
                chunk_inputs,
                current_time=current_time,
                priority=priority,
            )

            for rep_id, res in chunk_results.items():
                key = id_to_key[rep_id]
                if self._cache is not None:
                    self._cache.put(key, res, now=current_time)
                for member in key_groups[key]:
                    if member.id == rep_id:
                        results[member.id] = res
                    else:
                        results[member.id] = res.model_copy(update={"id": member.id})

            if len(chunk_results) < len(chunk_pairs):
                self._emit_fallback_metric(reason="deterministic_fallback")
                self._ai_event("fallback")

        return results

    def _try_split_transient_batch(
        self,
        provider: BaseArticleClassifier,
        chunk_inputs: list[ArticleClassificationInput],
        *,
        current_time: datetime,
        priority: int = 1,
    ) -> tuple[dict[int, ArticleClassificationResult], bool]:
        """Attempt one adaptive halving split for >= 4 item batches after a transient error.

        Returns `(partial_or_full_results, quota_hit)`.
        """
        if len(chunk_inputs) < 4:
            return {}, False
        pname = provider.provider_name
        qkey = self._quota_key(provider)
        mid = len(chunk_inputs) // 2
        halves = (chunk_inputs[:mid], chunk_inputs[mid:])
        merged: dict[int, ArticleClassificationResult] = {}

        for sub_idx, sub_chunk in enumerate(halves, start=1):
            if not sub_chunk:
                continue
            if not self._consume_daily_budget(qkey, current_time, priority=priority):
                self._emit_fallback_metric(reason="daily_budget_exhausted")
                self._ai_event("fail", qkey, "quota_exhausted")
                break
            self._enforce_min_interval(qkey)
            try:
                sub_out = provider.classify_batch(sub_chunk)
            except QuotaExhaustedError as exc:
                cd_sec = self._compute_429_backoff_seconds(qkey, exc.retry_after_sec)
                self._cooldown_until[qkey] = current_time + timedelta(seconds=cd_sec)
                self._emit_request_metric(provider=pname, outcome="rate_limited")
                self._ai_event("fail", qkey, "rate_limited_429")
                self._emit_fallback_metric(reason="rate_limit_429")
                logger.warning(
                    "LLM provider %r rate-limited during split batch (cooldown %.0fs): %s",
                    qkey,
                    cd_sec,
                    sanitize_error_message(exc.message),
                )
                return merged, True
            except ClassifierTransientError as exc:
                logger.warning(
                    "LLM provider %r split sub-batch %d/2 transient failure: %s",
                    qkey,
                    sub_idx,
                    sanitize_error_message(exc.message),
                )
                continue
            except ClassifierError as exc:
                logger.warning(
                    "LLM provider %r split sub-batch %d/2 rejected request: %s",
                    qkey,
                    sub_idx,
                    sanitize_error_message(exc.message),
                )
                continue
            except Exception as exc:
                logger.warning(
                    "LLM provider %r split sub-batch %d/2 unexpected error: %s",
                    qkey,
                    sub_idx,
                    sanitize_error_message(f"{exc.__class__.__name__}: {exc}"),
                )
                continue

            if sub_out:
                self._consecutive_429_counts.pop(qkey, None)
                merged.update(sub_out)

        return merged, False

    def _classify_chunk_with_fallback(
        self,
        chunk_inputs: list[ArticleClassificationInput],
        *,
        current_time: datetime,
        priority: int = 1,
    ) -> dict[int, ArticleClassificationResult]:
        for provider in self._providers:
            pname = provider.provider_name
            qkey = self._quota_key(provider)
            if self._is_quota_key_in_cooldown(qkey, current_time):
                self._emit_fallback_metric(reason="cooldown_active")
                continue

            if not self._consume_daily_budget(qkey, current_time, priority=priority):
                logger.warning(
                    "LLM provider %r reached daily request budget (priority=%d, cap=%d); failing open.",
                    qkey,
                    priority,
                    self._effective_daily_cap(priority=priority),
                )
                self._emit_fallback_metric(reason="daily_budget_exhausted")
                self._ai_event("fail", qkey, "quota_exhausted")
                continue

            self._enforce_min_interval(qkey)
            try:
                batch_out = provider.classify_batch(chunk_inputs)
            except QuotaExhaustedError as exc:
                cd_sec = self._compute_429_backoff_seconds(qkey, exc.retry_after_sec)
                self._cooldown_until[qkey] = current_time + timedelta(seconds=cd_sec)
                self._emit_request_metric(provider=pname, outcome="rate_limited")
                self._ai_event("fail", qkey, "rate_limited_429")
                self._emit_fallback_metric(reason="rate_limit_429")
                logger.warning(
                    "LLM provider %r rate-limited (cooldown %.0fs): %s",
                    qkey,
                    cd_sec,
                    sanitize_error_message(exc.message),
                )
                continue
            except ClassifierTransientError as exc:
                logger.warning(
                    "LLM provider %r transient failure: %s",
                    qkey,
                    sanitize_error_message(exc.message),
                )
                split_out, quota_hit = self._try_split_transient_batch(
                    provider,
                    chunk_inputs,
                    current_time=current_time,
                    priority=priority,
                )
                if split_out:
                    outcome = "success" if len(split_out) == len(chunk_inputs) else "partial_success"
                    self._emit_request_metric(provider=pname, outcome=outcome)
                    self._ai_event("ok", qkey)
                    return split_out
                if not quota_hit:
                    transient_cd = min(float(self._transient_cooldown_sec), float(self._cooldown_sec))
                    self._cooldown_until[qkey] = current_time + timedelta(seconds=transient_cd)
                    self._emit_request_metric(provider=pname, outcome="transient_error")
                    self._ai_event("fail", qkey, classify_ai_error(exc))
                    self._emit_fallback_metric(reason="transient_error")
                continue
            except ClassifierError as exc:
                self._emit_request_metric(provider=pname, outcome="client_error")
                self._ai_event("fail", qkey, classify_ai_error(exc))
                self._emit_fallback_metric(reason="client_error")
                logger.warning(
                    "LLM provider %r rejected request: %s",
                    qkey,
                    sanitize_error_message(exc.message),
                )
                continue
            except Exception as exc:
                self._emit_request_metric(provider=pname, outcome="unexpected_error")
                self._ai_event("fail", qkey, classify_ai_error(exc))
                self._emit_fallback_metric(reason="unexpected_error")
                logger.warning(
                    "LLM provider %r unexpected error: %s",
                    qkey,
                    sanitize_error_message(f"{exc.__class__.__name__}: {exc}"),
                )
                continue

            if not batch_out:
                self._emit_request_metric(provider=pname, outcome="empty_result")
                self._ai_event("fail", qkey, "parse_error")
                self._emit_fallback_metric(reason="empty_result")
                continue

            self._consecutive_429_counts.pop(qkey, None)
            outcome = "success" if len(batch_out) == len(chunk_inputs) else "partial_success"
            self._emit_request_metric(provider=pname, outcome=outcome)
            self._ai_event("ok", qkey)
            return batch_out

        return {}


def build_classifier_chain_from_settings(
    settings: Settings,
    *,
    metrics: Any | None = None,
    http_client: httpx.Client | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] = utc_now,
    status_recorder: Any | None = None,
) -> FallbackClassifierChain | None:
    """Construct a `FallbackClassifierChain` from `Settings` when `llm_enabled=True` (fail-open).

    Registers per-model Gemini classifiers (`settings.gemini_model` + `DEFAULT_GEMINI_FALLBACK_MODELS`)
    so each model maintains an isolated daily quota and short exponential 429 cooldown (T18 Step 2).
    """
    if not settings.llm_enabled:
        return None

    providers: list[BaseArticleClassifier] = []
    for raw_name in settings.llm_providers:
        name = str(raw_name).strip().lower()
        if name == "gemini":
            api_key = (
                settings.gemini_api_key.get_secret_value().strip()
                if settings.gemini_api_key is not None
                else ""
            )
            if not api_key:
                logger.warning("llm_providers includes 'gemini' but gemini_api_key is missing; skipping.")
                continue
            primary_model = settings.gemini_model.strip()
            ordered_models: list[str] = [primary_model]
            for fb_model in DEFAULT_GEMINI_FALLBACK_MODELS:
                if fb_model not in ordered_models:
                    ordered_models.append(fb_model)
            for idx, model_id in enumerate(ordered_models):
                providers.append(
                    GeminiArticleClassifier(
                        api_key=api_key,
                        model=model_id,
                        base_url=settings.gemini_api_base_url,
                        timeout_sec=settings.llm_timeout_sec,
                        prompt_version=CLASSIFIER_PROMPT_VERSION,
                        fallback_models=DEFAULT_GEMINI_FALLBACK_MODELS if idx == 0 else (),
                        http_client=http_client,
                    )
                )
        else:
            logger.info("Skipping unimplemented LLM provider %r in current phase (fail-open).", name)

    if not providers:
        return None

    cache = ClassificationCache(
        settings.llm_cache_dir,
        ttl_days=settings.llm_cache_ttl_days,
        now_fn=now_fn,
    )
    return FallbackClassifierChain(
        providers,
        cache=cache,
        batch_size=settings.llm_batch_size,
        min_interval_sec=settings.llm_min_interval_sec,
        max_daily_requests=settings.llm_max_daily_requests,
        cooldown_sec=settings.llm_cooldown_sec,
        prompt_version=CLASSIFIER_PROMPT_VERSION,
        metrics=metrics,
        clock=clock,
        sleeper=sleeper,
        now_fn=now_fn,
        status_recorder=status_recorder,
    )
