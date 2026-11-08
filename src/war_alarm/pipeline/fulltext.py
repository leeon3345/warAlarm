"""Selective full-text fetching and extraction for public-domain OSINT sources (A''-2).

Enforces:
- Source whitelist gating (`fulltext_allowed_source_ids`: `us-indopacom-news-rss`, `us-dod-releases-rss`, `us-dvids-news-rss` by default).
- Strictly excludes copyright/ToS-restricted or already-complete feeds (`kr-yonhap-nk-rss`, `intl-bbc-asia-rss`, `us-stripes-pacific-rss`, `intl-foxnews-world-rss`).
- Gating condition: Korean Peninsula theater filter passed + severity >= CAUTION + unresolved region (or incomplete role).
- `trafilatura.extract(..., favor_precision=True)` extraction.
- Per-domain minimum request interval (2~3s), 5s timeout, `robots.txt` compliance, and honest `User-Agent`.
- SHA-256(`normalized_url`) cache with 7-day TTL.
- Fail-open: any network/robots/extraction failure returns `None` so the pipeline proceeds with the RSS summary.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from war_alarm.config import Settings, get_settings
from war_alarm.domain.enums import SeverityLevel
from war_alarm.domain.keys import ensure_utc, normalize_url, utc_now

logger = logging.getLogger(__name__)

_ALERT_ELIGIBLE_SEVERITIES: frozenset[SeverityLevel] = frozenset(
    {
        SeverityLevel.CAUTION,
        SeverityLevel.HIGH,
        SeverityLevel.CRITICAL,
    }
)


def compute_url_cache_key(url_or_normalized: str) -> str:
    """Compute deterministic SHA-256 hex key from normalized URL."""
    canonical = normalize_url(url_or_normalized) or url_or_normalized.strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def extract_precision_body(html_text: str) -> str | None:
    """Extract clean article body using `trafilatura(favor_precision=True)`."""
    if not html_text or not html_text.strip():
        return None
    try:
        import trafilatura

        extracted = trafilatura.extract(
            html_text,
            favor_precision=True,
            include_comments=False,
            include_tables=False,
        )
        if extracted and extracted.strip():
            return extracted.strip()
    except Exception as exc:
        logger.warning("trafilatura extraction failed: %s", exc)
    return None


class PublicDomainFullTextFetcher:
    """Selective, rate-limited, robots-compliant full-text fetcher with 7-day SHA-256 caching."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = http_client
        self._clock = clock
        self._sleeper = sleeper
        self._now_fn = now_fn

        self._last_request_by_domain: dict[str, float] = {}
        self._robots_by_domain: dict[str, RobotFileParser | None] = {}
        self._memory_cache: dict[str, tuple[datetime, str]] = {}

    @property
    def allowed_source_ids(self) -> frozenset[str]:
        return frozenset(self._settings.fulltext_allowed_source_ids)

    @property
    def user_agent(self) -> str:
        """Resolve User-Agent header, appending optional `user_agent_contact` when configured (B-0)."""
        base_ua = self._settings.fulltext_user_agent.strip()
        contact = (self._settings.user_agent_contact or "").strip()
        if not contact:
            return base_ua
        if base_ua.endswith(")"):
            return f"{base_ua[:-1]}; +{contact})"
        return f"{base_ua} (+{contact})"

    def should_fetch(
        self,
        *,
        source_id: str,
        url: str | None,
        is_korea_relevant: bool,
        severity: SeverityLevel,
        primary_region: str | None,
        role_incomplete: bool = False,
    ) -> bool:
        """Evaluate whether a record qualifies for full-text fetching."""
        if not self._settings.fulltext_fetch_enabled:
            return False
        if source_id not in self.allowed_source_ids:
            return False
        if not url or not url.strip().startswith(("http://", "https://")):
            return False
        if not is_korea_relevant:
            return False
        if severity not in _ALERT_ELIGIBLE_SEVERITIES:
            return False
        if primary_region is not None and not role_incomplete:
            return False
        return True

    def get_cached(self, normalized_url: str, *, now: datetime | None = None) -> str | None:
        """Return cached extracted body if present and within TTL (default 7 days)."""
        current_time = ensure_utc(now) if now else self._now_fn()
        assert current_time is not None
        ttl = timedelta(days=self._settings.fulltext_cache_ttl_days)
        key = compute_url_cache_key(normalized_url)

        mem_hit = self._memory_cache.get(key)
        if mem_hit is not None:
            fetched_at, body = mem_hit
            if current_time - fetched_at <= ttl:
                return body
            self._memory_cache.pop(key, None)

        cache_file = Path(self._settings.fulltext_cache_dir) / f"{key}.json"
        if not cache_file.is_file():
            return None

        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            fetched_at_raw = datetime.fromisoformat(payload["fetched_at"])
            fetched_at = ensure_utc(fetched_at_raw) or current_time
            if current_time - fetched_at <= ttl:
                body = str(payload.get("extracted_text") or "")
                if body:
                    self._memory_cache[key] = (fetched_at, body)
                    return body
        except Exception as exc:
            logger.debug("Full-text cache read failed for key=%s: %s", key, exc)
        return None

    def _save_cache(self, normalized_url: str, extracted_text: str, *, now: datetime | None = None) -> None:
        current_time = ensure_utc(now) if now else self._now_fn()
        assert current_time is not None
        key = compute_url_cache_key(normalized_url)
        self._memory_cache[key] = (current_time, extracted_text)

        try:
            cache_dir = Path(self._settings.fulltext_cache_dir)
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = cache_dir / f"{key}.json"
            payload = {
                "key": key,
                "normalized_url": normalized_url,
                "fetched_at": current_time.isoformat(),
                "extracted_text": extracted_text,
            }
            cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.debug("Full-text cache write failed for key=%s: %s", key, exc)

    def _enforce_domain_rate_limit(self, domain: str) -> None:
        min_interval = float(self._settings.fulltext_min_domain_interval_sec)
        if min_interval <= 0.0:
            return
        now_mono = self._clock()
        last_mono = self._last_request_by_domain.get(domain)
        if last_mono is not None:
            elapsed = now_mono - last_mono
            if elapsed < min_interval:
                self._sleeper(min_interval - elapsed)
        self._last_request_by_domain[domain] = self._clock()

    def _is_allowed_by_robots(self, client: httpx.Client, url: str) -> bool:
        parts = urlsplit(url)
        domain = parts.netloc.lower()
        if not domain:
            return False

        if domain not in self._robots_by_domain:
            robots_url = f"{parts.scheme or 'https'}://{domain}/robots.txt"
            try:
                self._enforce_domain_rate_limit(domain)
                resp = client.get(
                    robots_url,
                    headers={"User-Agent": self.user_agent},
                    timeout=float(self._settings.fulltext_timeout_sec),
                )
                if resp.status_code == 200 and resp.text:
                    rp = RobotFileParser()
                    rp.parse(resp.text.splitlines())
                    self._robots_by_domain[domain] = rp
                else:
                    # Standard RFC 9309: 4xx/5xx on robots.txt treats crawling as allowed
                    self._robots_by_domain[domain] = None
            except Exception as exc:
                logger.debug("robots.txt check failed for %s: %s", domain, exc)
                self._robots_by_domain[domain] = None

        rp = self._robots_by_domain.get(domain)
        if rp is None:
            return True
        return rp.can_fetch(self.user_agent, url)

    def fetch_fulltext(
        self,
        *,
        source_id: str,
        url: str | None,
        normalized_url: str | None = None,
        now: datetime | None = None,
    ) -> str | None:
        """Fetch and extract full article text with caching, robots.txt check, rate limit, and fail-open."""
        if not self._settings.fulltext_fetch_enabled:
            return None
        if source_id not in self.allowed_source_ids:
            return None
        if not url or not url.strip():
            return None

        target_url = url.strip()
        norm_url = normalized_url or normalize_url(target_url) or target_url

        # 1. Check 7-day SHA-256 cache first
        cached = self.get_cached(norm_url, now=now)
        if cached is not None:
            logger.info("Full-text cache hit: source_id=%r url=%r", source_id, norm_url)
            return cached

        parts = urlsplit(target_url)
        domain = parts.netloc.lower()
        if not domain:
            return None

        headers = {"User-Agent": self.user_agent}
        timeout = float(self._settings.fulltext_timeout_sec)

        try:
            if self._client is not None:
                if not self._is_allowed_by_robots(self._client, target_url):
                    logger.info("Full-text skipped due to robots.txt disallow: url=%r", target_url)
                    return None
                self._enforce_domain_rate_limit(domain)
                resp = self._client.get(target_url, headers=headers, timeout=timeout)
            else:
                with httpx.Client(
                    headers=headers,
                    timeout=timeout,
                    follow_redirects=True,
                ) as temp_client:
                    if not self._is_allowed_by_robots(temp_client, target_url):
                        logger.info("Full-text skipped due to robots.txt disallow: url=%r", target_url)
                        return None
                    self._enforce_domain_rate_limit(domain)
                    resp = temp_client.get(target_url)

            if resp.status_code != 200 or not resp.text:
                logger.info(
                    "Full-text HTTP non-200: source_id=%r status=%d url=%r",
                    source_id,
                    resp.status_code,
                    target_url,
                )
                return None

            extracted = extract_precision_body(resp.text)
            if not extracted:
                logger.info("Full-text extraction returned empty: source_id=%r url=%r", source_id, target_url)
                return None

            self._save_cache(norm_url, extracted, now=now)
            logger.info(
                "Full-text fetched and cached: source_id=%r chars=%d url=%r",
                source_id,
                len(extracted),
                norm_url,
            )
            return extracted
        except Exception as exc:
            logger.warning(
                "Full-text fetch failed (fail-open to summary): source_id=%r url=%r err=%s",
                source_id,
                target_url,
                exc,
            )
            return None
