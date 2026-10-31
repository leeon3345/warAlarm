"""Deterministic text cleaning, metadata enrichment, and normalization pipeline (T04).

Implements Blueprint Section 5.1 & Section 14 requirements:
- Strictly deterministic rule-based processing (no LLM, no external network dependencies)
- Complete sanitization of HTML including <script> and <style> contents
- Unicode NFC normalization, control character purging, zero-width space elimination
- Crisis keyword classification and regional entity mapping grounded in source configuration
- Title/body validation and permanent error isolation for unrecoverable/empty items
"""

from __future__ import annotations

from datetime import datetime, timedelta
import html
import re
import unicodedata
from typing import Any

from war_alarm.domain.keys import ensure_utc, normalize_url, utc_now
from war_alarm.pipeline.base import (
    BaseNormalizer,
    NormalizedIncidentCandidate,
    PermanentRecordError,
)

# Regular expressions for deterministic HTML and text cleaning
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_HORIZONTAL_WHITESPACE_RE = re.compile(r"[^\S\n\r]+")
_CONSECUTIVE_NEWLINES_RE = re.compile(r"\n{3,}")

# Taxonomy of crisis keywords mapped to incident categories (ordered by evaluation priority)
_CRISIS_TAXONOMY: list[tuple[str, list[str]]] = [
    (
        "air_raid",
        ["공습경보", "공습", "경계경보", "사이렌", "air raid", "siren"],
    ),
    (
        "missile",
        [
            "탄도미사일",
            "순항미사일",
            "미사일",
            "발사체",
            "발사",
            "방사포",
            "포격",
            "missile",
            "artillery",
            "rocket",
            "shelling",
        ],
    ),
    (
        "evacuation",
        ["대피령", "대피", "방공호", "피난", "evacuation", "shelter"],
    ),
    (
        "border_clash",
        ["무인기", "드론", "침투", "도발", "교전", "border clash", "provocation", "drone"],
    ),
    (
        "nuclear_cbrn",
        ["핵실험", "방사능", "화생방", "nuclear", "cbrn"],
    ),
]

# Recognized geographic entities (Korean crisis regions and administrative divisions)
_RECOGNIZED_REGIONS: list[tuple[str, list[str]]] = [
    ("백령도", ["백령도", "백령"]),
    ("연평도", ["연평도", "연평"]),
    ("대청도", ["대청도", "대청"]),
    ("소청도", ["소청도", "소청"]),
    ("서해5도", ["서해5도", "서해 5도"]),
    ("강화", ["강화도", "강화군", "강화"]),
    ("철원", ["철원군", "철원"]),
    ("화천", ["화천군", "화천"]),
    ("양구", ["양구군", "양구"]),
    ("인제", ["인제군", "인제"]),
    ("고성", ["고성군", "고성"]),
    ("파주", ["파주시", "파주"]),
    ("연천", ["연천군", "연천"]),
    ("김포", ["김포시", "김포"]),
    ("울릉도", ["울릉도", "울릉"]),
    ("독도", ["독도"]),
    ("서울", ["서울", "서울특별시"]),
    ("경기", ["경기", "경기도"]),
    ("인천", ["인천", "인천광역시"]),
    ("강원", ["강원", "강원도", "강원특별자치도"]),
    ("부산", ["부산", "부산광역시"]),
    ("대구", ["대구", "대구광역시"]),
    ("광주", ["광주", "광주광역시"]),
    ("대전", ["대전", "대전광역시"]),
    ("울산", ["울산", "울산광역시"]),
    ("세종", ["세종", "세종특별자치시"]),
    ("충북", ["충북", "충청북도"]),
    ("충남", ["충남", "충청남도"]),
    ("전북", ["전북", "전라북도", "전북특별자치도"]),
    ("전남", ["전남", "전라남도"]),
    ("경북", ["경북", "경상북도"]),
    ("경남", ["경남", "경상남도"]),
    ("제주", ["제주", "제주도", "제주특별자치도"]),
]


def clean_and_normalize_text(raw_text: str | None) -> str:
    """Sanitize and normalize text with deterministic, robust rules.

    1. Removes <script> and <style> tags and all enclosed contents.
    2. Strips HTML comments and tags.
    3. Unescapes HTML entities (&amp;, &nbsp;, etc.).
    4. Applies Unicode NFC normalization.
    5. Strips zero-width characters and converts non-breaking/ideographic spaces.
    6. Removes non-printable control characters except newline and tab.
    7. Normalizes horizontal whitespace and collapses excessive newlines.
    """
    if not raw_text or not isinstance(raw_text, str):
        return ""

    # 1. Strip script and style blocks completely
    text = _SCRIPT_STYLE_RE.sub(" ", raw_text)

    # 2. Strip HTML comments and remaining tags
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)

    # 3. Unescape HTML entities
    text = html.unescape(text)

    # 4. Unicode NFC normalization
    text = unicodedata.normalize("NFC", text)

    # 5. Remove zero-width spaces & normalize special spaces
    text = _ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\u00a0", " ").replace("\u3000", " ")

    # 6. Purge control characters (preserve newline \n and tab \t)
    cleaned_chars: list[str] = []
    for ch in text:
        if ch in ("\n", "\t"):
            cleaned_chars.append(ch)
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            cleaned_chars.append(ch)
    text = "".join(cleaned_chars)

    # 7. Normalize whitespace
    text = _HORIZONTAL_WHITESPACE_RE.sub(" ", text)
    text = _CONSECUTIVE_NEWLINES_RE.sub("\n\n", text)
    return text.strip()


class RecordNormalizer(BaseNormalizer):
    """Deterministic, production-grade normalizer for crisis source records."""

    def normalize(
        self,
        record: Any,
        source: Any | None = None,
        *,
        now: datetime | None = None,
    ) -> NormalizedIncidentCandidate:
        """Transform a raw source record into a validated `NormalizedIncidentCandidate`.

        Raises:
            PermanentRecordError: If both title and body are completely empty or irrecoverable.
        """
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None

        raw_title = getattr(record, "title", None)
        raw_body = getattr(record, "body_or_summary", None)

        cleaned_title = clean_and_normalize_text(raw_title)
        cleaned_body = clean_and_normalize_text(raw_body)

        # Permanent error check: unrecoverable if both are empty
        if not cleaned_title and not cleaned_body:
            record_id = getattr(record, "id", None)
            raise PermanentRecordError(
                f"Record {record_id} has both title and body empty after normalization",
                record_id=record_id,
            )

        # Fallback handling: derive title from body if title is empty
        if not cleaned_title and cleaned_body:
            first_line = cleaned_body.split("\n", 1)[0].strip()
            cleaned_title = first_line[:120] if len(first_line) > 120 else first_line
            if not cleaned_title:
                cleaned_title = "Untitled Event"

        final_summary: str | None = cleaned_body if cleaned_body else None

        # Build composite content text for keyword & region matching
        if final_summary and final_summary != cleaned_title:
            content_text = f"{cleaned_title}\n\n{final_summary}"
        else:
            content_text = cleaned_title

        # Metadata & Source Reliability strictly grounded in Source configuration
        is_official = bool(getattr(source, "is_official", False)) if source else False
        source_reliability = self._resolve_reliability(source)

        # Keyword matching and incident classification
        incident_type, matched_keywords = self._classify_incident_and_keywords(content_text)

        # Regional entity extraction
        primary_region, detected_regions = self._extract_regions(content_text, source=source)

        # Timestamp validation & synchronization
        published_at = ensure_utc(getattr(record, "published_at", None), field_name="published_at")
        observed_at = ensure_utc(getattr(record, "observed_at", None), field_name="observed_at") or current_time
        raw_event_time = ensure_utc(getattr(record, "event_time", None), field_name="event_time")

        event_time = self._resolve_event_time(
            raw_event_time=raw_event_time,
            published_at=published_at,
            observed_at=observed_at,
        )

        url = getattr(record, "url", None)
        normalized_url = getattr(record, "normalized_url", None) or normalize_url(url)

        return NormalizedIncidentCandidate(
            record_id=getattr(record, "id", 0),
            source_id=getattr(record, "source_id", "unknown"),
            title=cleaned_title,
            summary=final_summary,
            content_text=content_text,
            published_at=published_at,
            observed_at=observed_at,
            event_time=event_time,
            url=url,
            normalized_url=normalized_url,
            is_official=is_official,
            source_reliability=source_reliability,
            incident_type=incident_type,
            primary_region=primary_region,
            regions=detected_regions,
            keywords=matched_keywords,
            normalized_at=current_time,
        )

    @staticmethod
    def _resolve_reliability(source: Any | None) -> float | None:
        """Resolve source reliability strictly from Source config_json.

        Returns:
            float in [0.0, 1.0] if explicitly configured in source.config_json["reliability"].
            None if not configured (unconfirmed / unmeasured), avoiding arbitrary invented numbers.
        """
        if source is not None:
            config = getattr(source, "config_json", None)
            if isinstance(config, dict) and "reliability" in config:
                try:
                    val = float(config["reliability"])
                    return max(0.0, min(1.0, val))
                except (ValueError, TypeError):
                    pass
        return None

    @staticmethod
    def _classify_incident_and_keywords(text: str) -> tuple[str, list[str]]:
        """Classify incident type and extract crisis keywords via deterministic matching."""
        lower_text = text.lower()
        matched_keywords: list[str] = []
        primary_incident_type = "general_alert"

        for category, keywords in _CRISIS_TAXONOMY:
            category_matched = False
            for kw in keywords:
                # Match Korean directly or Latin case-insensitively
                if kw in text or kw.lower() in lower_text:
                    if kw not in matched_keywords:
                        matched_keywords.append(kw)
                    category_matched = True

            if category_matched and primary_incident_type == "general_alert":
                primary_incident_type = category

        return primary_incident_type, matched_keywords

    @staticmethod
    def _extract_regions(text: str, source: Any | None = None) -> tuple[str | None, list[str]]:
        """Extract geographic regions grounded in text content and source default region."""
        detected_regions: list[str] = []

        for canonical_name, variants in _RECOGNIZED_REGIONS:
            for variant in variants:
                if variant in text:
                    if canonical_name not in detected_regions:
                        detected_regions.append(canonical_name)
                    break

        default_region = getattr(source, "default_region", None) if source else None
        if detected_regions:
            primary_region = detected_regions[0]
        elif default_region:
            primary_region = default_region
            detected_regions.append(default_region)
        else:
            primary_region = None

        return primary_region, detected_regions

    @staticmethod
    def _resolve_event_time(
        *,
        raw_event_time: datetime | None,
        published_at: datetime | None,
        observed_at: datetime,
    ) -> datetime:
        """Resolve event occurrence timestamp with sanity bounds against future dates."""
        if raw_event_time is not None:
            candidate = raw_event_time
        elif published_at is not None:
            candidate = published_at
        else:
            candidate = observed_at

        # Sanity check: if publication timestamp is more than 24h into the future, clamp to observed_at
        if candidate > observed_at + timedelta(hours=24):
            return observed_at
        return candidate
