"""Event clustering for crisis incident deduplication and map marking (B'-3, B'-5, B'-6, B''-1).

 Implements deterministic 4-stage clustering (B''-1):
1. Conflict check (strict split if any triggers):
   - Weapon category conflict (`WEAPON_CATEGORY_KEYWORDS`: ICBM, IRBM, SRBM, SLBM, hypersonic, cruise,
     mlrs, anti_air, satellite, nuclear_test, cluster_munition, ballistic_generic).
   - Region conflict (both non-null and `region_a != region_b`, e.g. '동해' vs '서해').
   - Fixed anchor time window: compares `published_at` (fallback `observed_at`) against the cluster's
     first `event` article timestamp (`anchor_timestamp`). Default window: 12h (`cluster_anchor_window_hours`).
     Cascading window expansion is prohibited.
2. Strong merge signal:
   - Same `source_id` and sequential follow-up headline relationship after stripping press tags
     (`(속보)`, `(1보)`, `(2보)`, `(종합)`, `(종합2보)`, `[속보]`, `[영상]`, etc.).
3. Title n-gram similarity:
   - Word-internal Korean character bigrams + whole-word English acronyms (`icbm`, `srbm`, `slbm`, `mdl`, `gps`).
   - Merges only when `Jaccard >= cluster_title_ngram_threshold` (default `0.60`, raised from `0.40` in B''-3
     because the highest measured "different event" pair on the Yonhap-83 fixture scored `0.545` (#77 vs #58)).
   - Logs near-miss without merging when `cluster_near_miss_threshold <= Jaccard < cluster_title_ngram_threshold` (`0.25..0.60`).
4. Best-score cluster assignment & order independence:
   - Attaches to the candidate cluster with the highest similarity score under canonical chronological ordering.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import Any

from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.pipeline.normalizer import (
    DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES,
    HARD_MAP_EXCLUSION_REASONS,
    classify_report_kind,
    evaluate_map_eligibility,
    is_digest_article,
)

logger = logging.getLogger(__name__)

# Bracket/parenthesis prefixes and suffixes stripped before title n-gram extraction (B'-3, B''-1)
_TITLE_TAG_RE = re.compile(
    r"(\[[^\]]*\]|\([^\)]*\)|【[^】]*】|＜[^＞]*＞|<[^>]*>)"
)
_ALNUM_HANGUL_RE = re.compile(r"[a-zA-Z0-9가-힣]+")
_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9]+$")
_CLAUSE_SPLIT_RE = re.compile(r"(?:…|\.{2,}|‥|\s+[—–]\s+|\s+/\s+)")

# Standalone '러' token replacement regex (B''-1):
# Matches '러' ONLY when it is a standalone token (e.g. '北·러', '러,', '러에', '러와') and never inside words like '러시아' or '테러'.
_STANDALONE_RU_RE = re.compile(
    r"(?<![가-힣A-Za-z0-9])러(?P<particle>에|와|과|의|는|가|를|도|만)?(?=$|[\s,·/\-\)\]\}\"'\.…‥])"
)

# Follow-up press tag detector for Strong Merge Signal (B''-1 Step 2)
_FOLLOWUP_TAG_RE = re.compile(
    r"(?:\(|\[|【|＜|<)\s*(?:속보|긴급|1보|2보|3보|상보|종합(?:\d*보)?|영상|포토)\s*(?:\)|\]|】|＞|>)"
)
_BREAKING_LAUNCH_CUE_RE = re.compile(
    r"(?:미상\s*발사체\s*발사|발사체\s*발사|미사일\s*발사|미사일\s*도발)"
)

# Weapon category dictionary for B''-1 conflict detection (Step 1)
WEAPON_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "icbm": ("icbm", "대륙간탄도", "대륙간 탄도", "화성-15", "화성-17", "화성-18", "화성-19", "화성포-17", "화성포-18", "화성포-19"),
    "irbm": ("irbm", "중거리탄도", "중거리 탄도", "중장거리탄도", "화성-12", "화성-16", "화성포-12", "화성포-16"),
    "srbm": ("srbm", "crbm", "단거리탄도", "단거리 탄도", "전술탄도", "전술유도", "근거리탄도", "화성-11", "kn-23", "kn-24"),
    "slbm": ("slbm", "잠수함발사", "잠수함 발사", "북극성-"),
    "hypersonic": ("극초음속", "hypersonic"),
    "cruise": ("순항미사일", "순항 미사일", "전략순항", "장거리순항", "장거리전략순항", "화살-1", "화살-2", "불화살", "cruise missile"),
    "mlrs": ("방사포", "초대형방사포", "초대형 방사포", "다연장로켓", "kn-25"),
    "anti_air": ("대공미사일", "반항공미사일", "반항공", "지대공", "별찌"),
    "satellite": ("정찰위성", "군사정찰위성", "위성 발사", "위성발사", "우주발사체", "천리마-1", "만리경-1"),
    "nuclear_test": ("핵실험", "핵시험", "전술핵 공격", "수소탄 시험"),
    "cluster_munition": ("집속탄", "집속탄두", "강철비", "자탄"),
    "ballistic_generic": ("탄도미사일", "탄도 미사일", "ballistic missile"),
}

_SPECIFIC_BALLISTIC_SUBTYPES: frozenset[str] = frozenset({"icbm", "irbm", "srbm", "slbm", "hypersonic"})
_SPECIFIC_SIGNATURE_WEAPONS: frozenset[str] = frozenset(
    {"cluster_munition", "anti_air", "hypersonic", "slbm", "satellite", "nuclear_test"}
)

# Generic category/actor/country stopwords removed during bigram extraction (B''-1)
_GENERIC_TITLE_STOPWORDS: tuple[str, ...] = (
    "북한은",
    "북한이",
    "북한의",
    "북한",
    "미국은",
    "미국이",
    "미국의",
    "미국",
    "한국은",
    "한국이",
    "한국의",
    "한국",
    "중국은",
    "중국이",
    "중국의",
    "중국",
    "일본은",
    "일본이",
    "일본의",
    "일본",
    "러시아는",
    "러시아가",
    "러시아의",
    "러시아에",
    "러시아와",
    "러시아",
    "합동참모본부",
    "합참은",
    "합참",
    "조선중앙통신",
    "중통",
    "탄도미사일",
    "순항미사일",
    "미사일",
    "발사체",
    "시험발사",
    "발사",
    "시험",
    "훈련",
    "포착",
    "탐지",
    "동해상으로",
    "동해상",
    "서해상으로",
    "서해상",
    "일대서",
    "일대에서",
    "일대",
    "방향으로",
    "추정",
    "미상",
    "오늘",
    "오전",
    "오후",
)


def extract_weapon_categories(text: str | None) -> set[str]:
    """Extract canonical weapon categories from article title/text for B''-1 conflict checking."""
    if not text:
        return set()
    clean = text.strip()
    lower = clean.lower()
    found: set[str] = set()

    for category, keywords in WEAPON_CATEGORY_KEYWORDS.items():
        if category == "ballistic_generic":
            continue
        for kw in keywords:
            if kw in clean or kw in lower:
                found.add(category)
                break

    if not (found & _SPECIFIC_BALLISTIC_SUBTYPES):
        for kw in WEAPON_CATEGORY_KEYWORDS["ballistic_generic"]:
            if kw in clean or kw in lower:
                # Ignore hypothetical '탄도미사일이면' ('if it is a ballistic missile')
                if kw == "탄도미사일" and "탄도미사일이면" in clean and clean.count("탄도미사일") == 1:
                    continue
                found.add("ballistic_generic")
                break

    return found


def has_weapon_conflict(weapons_a: set[str], weapons_b: set[str]) -> bool:
    """Return True if two non-empty weapon category sets represent conflicting weapon types (B''-1 Step 1)."""
    if not weapons_a or not weapons_b:
        return False
    if weapons_a == weapons_b:
        return False

    # Separate payload/warhead category ('cluster_munition') from delivery platforms
    platforms_a = weapons_a - {"cluster_munition"}
    platforms_b = weapons_b - {"cluster_munition"}

    if platforms_a and platforms_b:
        if platforms_a.isdisjoint(platforms_b):
            return True

    if weapons_a.isdisjoint(weapons_b):
        return True

    return False


def normalize_title_for_clustering(title: str | None, *, remove_stopwords: bool = False) -> str:
    """Normalize an article title by stripping press tags and expanding Hanja/standalone actor abbreviations (B''-1).

    - Standalone `러` is expanded to `러시아` without corrupting words like `러시아` or `테러`.
    - When `remove_stopwords=False` (default), country and actor words (`러시아`, `테러`, etc.) are preserved
      in the normalized string.
    - When `remove_stopwords=True` (used by bigram/token extraction), `_GENERIC_TITLE_STOPWORDS` (including
      country names `미국`, `한국`, `중국`, `일본`, `러시아`) are stripped.
    """
    if not title:
        return ""
    cleaned = _TITLE_TAG_RE.sub(" ", title)
    cleaned = (
        cleaned.replace("北", " 북한 ")
        .replace("美", " 미국 ")
        .replace("韓", " 한국 ")
        .replace("軍", " 군 ")
        .replace("中", " 중국 ")
        .replace("日", " 일본 ")
    )
    cleaned = _STANDALONE_RU_RE.sub(
        lambda m: f" 러시아{m.group('particle') or ''} ",
        cleaned,
    )
    words = _ALNUM_HANGUL_RE.findall(cleaned.lower())
    if not remove_stopwords:
        return " ".join(w for w in words if len(w) >= 2)

    filtered_words: list[str] = []
    for w in words:
        w_clean = w
        for stop in _GENERIC_TITLE_STOPWORDS:
            w_clean = w_clean.replace(stop, "")
        if len(w_clean) >= 2:
            filtered_words.append(w_clean)
    return " ".join(filtered_words)


def extract_event_title_bigrams(title: str | None) -> set[str]:
    """Extract normalized title tokens/bigrams for B''-1 similarity calculation.

    Tokenizer rules (B''-1):
    - English acronyms and alphanumeric tokens (`icbm`, `srbm`, `slbm`, `mdl`, `gps`, etc.)
      are kept as single whole-word tokens instead of being split into character bigrams (`bm`).
    - Country names (`미국`, `한국`, `중국`, `일본`, `러시아`) and generic launch words are removed via `_GENERIC_TITLE_STOPWORDS`.
    - Remaining Korean words (`len >= 2`) are tokenized into word-internal character bigrams.
    """
    norm = normalize_title_for_clustering(title, remove_stopwords=True)
    words = norm.split()
    tokens: set[str] = set()
    for w in words:
        if len(w) < 2:
            continue
        if _ASCII_TOKEN_RE.match(w):
            tokens.add(w)
        else:
            for i in range(len(w) - 1):
                tokens.add(w[i : i + 2])
    if not tokens and title:
        raw_norm = normalize_title_for_clustering(title, remove_stopwords=False)
        for w in raw_norm.split():
            if len(w) < 2 or w in _GENERIC_TITLE_STOPWORDS:
                continue
            if _ASCII_TOKEN_RE.match(w):
                tokens.add(w)
            else:
                for i in range(len(w) - 1):
                    tokens.add(w[i : i + 2])
    return tokens


def compute_title_ngram_similarity(title_a: str | None, title_b: str | None) -> tuple[float, float]:
    """Return `(jaccard, overlap_coefficient)` between normalized title tokens/bigrams."""
    bg_a = extract_event_title_bigrams(title_a)
    bg_b = extract_event_title_bigrams(title_b)
    if not bg_a or not bg_b:
        return 0.0, 0.0
    inter = len(bg_a & bg_b)
    union = len(bg_a | bg_b)
    min_len = min(len(bg_a), len(bg_b))
    jaccard = inter / union if union > 0 else 0.0
    overlap = inter / min_len if min_len > 0 else 0.0
    return jaccard, overlap


def representative_title_priority(title: str | None, report_kind: str = "event") -> int:
    """Assign higher priority to comprehensive follow-up reports (`(종합2보)` > `(종합)` > `(상보)` > regular `event`)."""
    if report_kind != "event":
        return 0
    t = title or ""
    if "종합3보" in t:
        return 60
    if "종합2보" in t:
        return 50
    if "종합" in t:
        return 40
    if "상보" in t or "3보" in t:
        return 30
    if "2보" in t:
        return 25
    if "1보" in t or "속보" in t:
        return 10
    return 20


@dataclass
class ClusterMember:
    """Normalized representation of a single article or incident participating in event clustering."""

    item_id: int
    title: str
    summary: str
    incident_type: str
    region: str | None
    dateline_location: str | None
    report_kind: str
    is_digest: bool
    timestamp: datetime
    first_observed_at: datetime
    last_observed_at: datetime
    source_ids: set[str] = field(default_factory=set)
    article_count: int = 1
    article_url: str | None = None
    severity: str = "caution"
    verification_status: str = "single_source"
    raw_obj: Any = None
    bigrams: set[str] = field(default_factory=set)
    weapons: set[str] = field(default_factory=set)
    map_exclusion_reason: str | None = None
    location_role: str | None = None
    risk_domain: str | None = None
    articles: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.bigrams and self.title:
            self.bigrams = extract_event_title_bigrams(self.title)
        if not self.weapons and self.title:
            self.weapons = extract_weapon_categories(self.title)


@dataclass
class EventCluster:
    """Aggregated event cluster produced by `EventClusterer` (B'-3, B'-5, B'-6, B''-1)."""

    cluster_id: int
    incident_type: str
    representative_title: str
    summary: str
    region: str | None
    report_kind: str
    map_eligible: bool
    map_exclusion_reason: str | None
    first_observed_at: datetime
    last_observed_at: datetime
    article_count: int
    source_count: int
    article_url: str | None
    severity: str
    verification_status: str
    anchor_timestamp: datetime | None = None
    risk_domain: str | None = None
    weapons: set[str] = field(default_factory=set)
    members: list[ClusterMember] = field(default_factory=list)
    supplementary_members: list[ClusterMember] = field(default_factory=list)
    articles: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.anchor_timestamp is None:
            if self.members:
                self.anchor_timestamp = self.members[0].timestamp
            else:
                self.anchor_timestamp = self.first_observed_at
        if not self.weapons and self.members:
            for m in self.members:
                self.weapons.update(m.weapons)
        if not self.articles and self.members:
            for m in self.members:
                for art in m.articles:
                    if art not in self.articles:
                        self.articles.append(art)


_SEVERITY_ORDER: dict[str, int] = {
    "info": 1,
    "low": 2,
    "caution": 3,
    "high": 4,
    "critical": 5,
}

_VERIFICATION_ORDER: dict[str, int] = {
    "unverified": 1,
    "single_source": 2,
    "multi_source_confirmed": 3,
    "official_confirmed": 4,
}


class EventClusterer:
    """Deterministic event clustering engine for follow-up news deduplication (B'-3, B''-1)."""

    def __init__(
        self,
        *,
        anchor_window_hours: int | None = None,
        title_window_hours: int | None = None,
        region_window_hours: int | None = None,
        cross_source_window_hours: int | None = None,
        title_ngram_threshold: float | None = None,
        near_miss_threshold: float | None = None,
        eligible_types: frozenset[str] | set[str] | None = None,
    ) -> None:
        from war_alarm.config import get_settings

        settings = get_settings()
        self.anchor_window_hours = (
            anchor_window_hours
            if anchor_window_hours is not None
            else settings.cluster_anchor_window_hours
        )
        self.title_window_hours = (
            title_window_hours
            if title_window_hours is not None
            else settings.cluster_title_window_hours
        )
        self.region_window_hours = (
            region_window_hours
            if region_window_hours is not None
            else settings.cluster_region_window_hours
        )
        self.cross_source_window_hours = (
            cross_source_window_hours
            if cross_source_window_hours is not None
            else getattr(settings, "cluster_cross_source_window_hours", 3)
        )
        self.title_ngram_threshold = (
            title_ngram_threshold
            if title_ngram_threshold is not None
            else settings.cluster_title_ngram_threshold
        )
        self.near_miss_threshold = (
            near_miss_threshold
            if near_miss_threshold is not None
            else settings.cluster_near_miss_threshold
        )
        self.eligible_types = (
            frozenset(eligible_types)
            if eligible_types is not None
            else DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES
        )

    @staticmethod
    def _extract_core_clause(title: str) -> str:
        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(title) if c.strip()]
        first = clauses[0] if clauses else title
        return normalize_title_for_clustering(first, remove_stopwords=True)

    def _is_strong_followup_signal(
        self,
        member: ClusterMember,
        cluster: EventCluster,
        anchor_dt: timedelta,
    ) -> bool:
        """Step 2 (Strong Merge Signal): Check if `member` is a same-source sequential follow-up report."""
        cluster_sources: set[str] = set()
        for existing in cluster.members:
            cluster_sources.update(existing.source_ids)
        if not (member.source_ids & cluster_sources):
            return False

        core_m = normalize_title_for_clustering(member.title, remove_stopwords=True)
        clause_m = self._extract_core_clause(member.title)
        has_m_tag = _FOLLOWUP_TAG_RE.search(member.title) is not None

        for existing in cluster.members:
            if not (member.source_ids & existing.source_ids):
                continue
            core_e = normalize_title_for_clustering(existing.title, remove_stopwords=True)
            clause_e = self._extract_core_clause(existing.title)
            has_e_tag = _FOLLOWUP_TAG_RE.search(existing.title) is not None

            # 2a. Identical or substring tag-stripped core stem / primary clause
            if core_m and core_e and (
                core_m == core_e
                or (len(core_m) >= 5 and len(core_e) >= 5 and (core_m in core_e or core_e in core_m))
            ):
                return True
            if clause_m and clause_e and len(clause_m) >= 5 and len(clause_e) >= 5 and (
                clause_m == clause_e or clause_m in clause_e or clause_e in clause_m
            ):
                return True

            # 2b. Same-source follow-up series on a specific weapon test signature (e.g. '집속탄') within anchor window
            shared_sig = (member.weapons & existing.weapons) & _SPECIFIC_SIGNATURE_WEAPONS
            if shared_sig and (has_m_tag or has_e_tag or "지난 주말" in member.title or "지난 주말" in existing.title):
                return True

            # 2c. Same-source breaking-to-comprehensive progression in the same region within region_window_hours
            if (
                member.report_kind == "event"
                and cluster.report_kind == "event"
                and member.region
                and existing.region
                and member.region == existing.region
                and anchor_dt <= timedelta(hours=self.region_window_hours)
                and (has_m_tag or has_e_tag)
                and (
                    _BREAKING_LAUNCH_CUE_RE.search(member.title) is not None
                    or _BREAKING_LAUNCH_CUE_RE.search(existing.title) is not None
                )
            ):
                return True

        return False

    def _is_cross_source_same_event_signal(
        self,
        member: ClusterMember,
        cluster: EventCluster,
        anchor_dt: timedelta,
    ) -> bool:
        """Step 2-b (Cross-Source Same-Event Signal, B-1):
        Check if `member` represents the same real-world event reported by another source.

        Conditions (B-1):
        1. Both reports must be 'event' (report_kind == 'event').
        2. Same incident_type.
        3. Same non-null region (member.region == cluster.region != None).
        4. Time difference <= cluster_cross_source_window_hours (default 3h) from anchor & existing event members.
        5. No weapon conflict.
        6. Age gate passed (neither member nor cluster is stale / missing published timestamp).
        """
        # 1. Both must be 'event'
        if member.report_kind != "event" or cluster.report_kind != "event":
            return False

        # 2. Same incident_type
        if member.incident_type != cluster.incident_type:
            return False

        # 3. Same region != None (strict: if either region is None or they differ, split)
        if not member.region or not cluster.region or member.region != cluster.region:
            return False

        for existing in cluster.members:
            if not existing.region or existing.region != member.region:
                return False

        # 4. Time difference <= cross_source_window_hours against anchor and all existing event members
        max_dt = timedelta(hours=self.cross_source_window_hours)
        if anchor_dt > max_dt:
            return False

        for existing in cluster.members:
            if existing.report_kind == "event":
                if abs(member.timestamp - existing.timestamp) > max_dt:
                    return False

        # 5. No weapon conflict
        if has_weapon_conflict(member.weapons, cluster.weapons):
            return False
        for existing in cluster.members:
            if has_weapon_conflict(member.weapons, existing.weapons):
                return False

        # 6. Age gate passed (exclude stale or missing publication date)
        stale_reasons = ("stale_article", "published_at_missing")
        if getattr(member, "map_exclusion_reason", None) in stale_reasons:
            return False
        if getattr(cluster, "map_exclusion_reason", None) in stale_reasons:
            return False

        return True

    def _score_cluster_match(self, member: ClusterMember, cluster: EventCluster) -> float | None:
        """Evaluate whether `member` matches `cluster` following the strict 4-step order of B''-1.

        Returns:
            Match score (`float > 0.0`) if matched, or `None` if separated.
        """
        if member.incident_type != cluster.incident_type:
            return None

        # =====================================================================
        # Step 1: Conflict Check (if ANY triggers -> strictly SPLIT / return None)
        # =====================================================================
        # 1-1. Weapon category conflict
        if has_weapon_conflict(member.weapons, cluster.weapons):
            return None
        for existing in cluster.members:
            if has_weapon_conflict(member.weapons, existing.weapons):
                return None

        # 1-2. Region conflict (both non-null and different, e.g. '동해' vs '서해')
        if member.region and cluster.region and member.region != cluster.region:
            return None
        for existing in cluster.members:
            if member.region and existing.region and member.region != existing.region:
                return None

        # 1-3. Time window against fixed anchor (first event article's timestamp; no cascading expansion)
        anchor_ts = cluster.anchor_timestamp or cluster.first_observed_at
        anchor_dt = abs(member.timestamp - anchor_ts)
        if anchor_dt > timedelta(hours=self.anchor_window_hours):
            return None

        # =====================================================================
        # Step 2: Strong Merge Signal (same source_id + sequential follow-up stem)
        # =====================================================================
        if self._is_strong_followup_signal(member, cluster, anchor_dt):
            # Compute Jaccard bonus for deterministic tie-breaking among strong matches
            max_j = 0.0
            for existing in cluster.members:
                if member.bigrams and existing.bigrams:
                    u = len(member.bigrams | existing.bigrams)
                    if u > 0:
                        max_j = max(max_j, len(member.bigrams & existing.bigrams) / u)
            return 1.0 + max_j

        # =====================================================================
        # Step 2-b: Cross-Source Same-Event Signal (B-1: different sources, same region, <= 3h)
        # =====================================================================
        if self._is_cross_source_same_event_signal(member, cluster, anchor_dt):
            max_j = 0.0
            for existing in cluster.members:
                if member.bigrams and existing.bigrams:
                    u = len(member.bigrams | existing.bigrams)
                    if u > 0:
                        max_j = max(max_j, len(member.bigrams & existing.bigrams) / u)
            return 0.8 + (0.19 * max_j)

        # =====================================================================
        # Step 3: Similarity (Jaccard >= title_ngram_threshold, default 0.40)
        # =====================================================================
        max_jaccard = 0.0
        best_existing_title = ""
        if member.bigrams:
            for existing in cluster.members:
                if not existing.bigrams:
                    continue
                inter = len(member.bigrams & existing.bigrams)
                union = len(member.bigrams | existing.bigrams)
                jaccard = inter / union if union > 0 else 0.0
                if jaccard > max_jaccard:
                    max_jaccard = jaccard
                    best_existing_title = existing.title

        if max_jaccard >= self.title_ngram_threshold:
            return max_jaccard

        if self.near_miss_threshold <= max_jaccard < self.title_ngram_threshold:
            logger.info(
                "Cluster near-miss (not merged): jaccard=%.3f (threshold=%.2f) member=%r vs existing=%r",
                max_jaccard,
                self.title_ngram_threshold,
                member.title,
                best_existing_title,
            )

        return None

    def _matches_cluster(self, member: ClusterMember, cluster: EventCluster) -> bool:
        """Return True if `member` matches `cluster` under B''-1 rules."""
        return self._score_cluster_match(member, cluster) is not None

    def cluster_members(self, members: list[ClusterMember]) -> list[EventCluster]:
        """Cluster a sequence of `ClusterMember` items in canonical order with best-score selection (B''-1)."""
        # Canonical deterministic sort guarantees identical clusters regardless of input permutation
        ordered = sorted(
            members,
            key=lambda m: (
                m.timestamp,
                normalize_title_for_clustering(m.title, remove_stopwords=False),
                m.title,
                m.item_id,
            ),
        )

        event_clusters: list[EventCluster] = []
        non_event_members: list[ClusterMember] = []

        for m in ordered:
            if m.is_digest:
                continue
            if m.report_kind != "event":
                non_event_members.append(m)
                continue

            # Step 4: Select the candidate cluster with the highest match score
            best_cluster: EventCluster | None = None
            best_key: tuple[float, float] | None = None
            for cl in event_clusters:
                score = self._score_cluster_match(m, cl)
                if score is not None:
                    anchor_ts = cl.anchor_timestamp or cl.first_observed_at
                    dt_sec = abs((m.timestamp - anchor_ts).total_seconds())
                    cand_key = (score, -dt_sec)
                    if best_key is None or cand_key > best_key:
                        best_key = cand_key
                        best_cluster = cl

            if best_cluster is None:
                if getattr(m, "map_exclusion_reason", None) in HARD_MAP_EXCLUSION_REASONS:
                    eligible, reason = False, m.map_exclusion_reason
                else:
                    eligible, reason = evaluate_map_eligibility(
                        incident_type=m.incident_type,
                        primary_region=m.region,
                        dateline_location=m.dateline_location,
                        location_role=m.location_role,
                        report_kind="event",
                        is_digest=False,
                        eligible_types=self.eligible_types,
                        check_age_gate=False,
                    )
                new_cluster = EventCluster(
                    cluster_id=m.item_id,
                    incident_type=m.incident_type,
                    representative_title=m.title,
                    summary=m.summary,
                    region=m.region,
                    report_kind="event",
                    map_eligible=eligible,
                    map_exclusion_reason=reason,
                    first_observed_at=m.first_observed_at,
                    last_observed_at=m.last_observed_at,
                    article_count=m.article_count,
                    source_count=max(1, len(m.source_ids)),
                    article_url=m.article_url,
                    severity=m.severity,
                    verification_status=m.verification_status,
                    anchor_timestamp=m.timestamp,
                    risk_domain=m.risk_domain,
                    weapons=set(m.weapons),
                    members=[m],
                    articles=list(m.articles),
                )
                event_clusters.append(new_cluster)
            else:
                self._merge_member_into_cluster(best_cluster, m, is_supplementary=False)

        # Attach reaction/analysis articles to best-matching event clusters as supplementary records (B'-5)
        for rm in non_event_members:
            best_cluster = None
            best_key = None
            for cl in event_clusters:
                score = self._score_cluster_match(rm, cl)
                if score is not None:
                    anchor_ts = cl.anchor_timestamp or cl.first_observed_at
                    dt_sec = abs((rm.timestamp - anchor_ts).total_seconds())
                    cand_key = (score, -dt_sec)
                    if best_key is None or cand_key > best_key:
                        best_key = cand_key
                        best_cluster = cl
            if best_cluster is not None:
                self._merge_member_into_cluster(best_cluster, rm, is_supplementary=True)

        return event_clusters

    def _merge_member_into_cluster(
        self,
        cluster: EventCluster,
        member: ClusterMember,
        *,
        is_supplementary: bool,
    ) -> None:
        if is_supplementary:
            cluster.supplementary_members.append(member)
        else:
            cluster.members.append(member)
            cluster.weapons.update(member.weapons)

        # Update display temporal bounds (note: cluster.anchor_timestamp is NEVER expanded!)
        if member.first_observed_at < cluster.first_observed_at:
            cluster.first_observed_at = member.first_observed_at
        if member.last_observed_at > cluster.last_observed_at:
            cluster.last_observed_at = member.last_observed_at

        # Recompute total article_count and distinct source_count across all members
        all_members = cluster.members + cluster.supplementary_members
        cluster.article_count = sum(max(1, x.article_count) for x in all_members)
        all_sources: set[str] = set()
        for x in all_members:
            all_sources.update(x.source_ids)
        cluster.source_count = max(1, len(all_sources))

        # Merge and deduplicate articles across all members (B-2)
        existing_keys = {
            (a.get("url") or a.get("title"))
            for a in cluster.articles
        }
        for art in member.articles:
            key = art.get("url") or art.get("title")
            if key not in existing_keys:
                cluster.articles.append(art)
                existing_keys.add(key)

        # Chronological sort: published_at ASC (None sorted last)
        cluster.articles.sort(
            key=lambda a: (
                a.get("published_at") is None,
                a.get("published_at") or "",
                a.get("title") or "",
                a.get("source_id") or "",  # tie-breaks: member order follows the database plan (T30)
                a.get("url") or "",
            )
        )

        if not is_supplementary:
            was_map_eligible = bool(cluster.map_eligible)
            prior_exclusion = getattr(cluster, "map_exclusion_reason", None)
            active_roles = ("occurred_at", "targeted", "affected")

            # Propagate location across event members (prefer specific active roles over None)
            if member.region:
                if not cluster.region and member.location_role not in ("mentioned", "none"):
                    cluster.region = member.region
                elif (
                    not was_map_eligible
                    and prior_exclusion == "mentioned_only"
                    and member.location_role in active_roles
                ):
                    cluster.region = member.region

            # Update representative article if member has higher comprehensive priority or same priority & newer
            best_member = max(
                cluster.members,
                key=lambda x: (
                    representative_title_priority(x.title, x.report_kind),
                    x.timestamp,
                    len(x.title),
                    x.item_id,
                ),
            )
            cluster.cluster_id = best_member.item_id
            cluster.representative_title = best_member.title
            if best_member.summary:
                cluster.summary = best_member.summary
            if best_member.article_url:
                cluster.article_url = best_member.article_url
            elif member.article_url and not cluster.article_url:
                cluster.article_url = member.article_url
            if best_member.risk_domain:
                cluster.risk_domain = best_member.risk_domain
            elif member.risk_domain and not cluster.risk_domain:
                cluster.risk_domain = member.risk_domain

            # High-water severity (B-2: fresh event members only)
            stale_reasons = ("stale_article", "published_at_missing")
            fresh_event_members = [
                m for m in cluster.members
                if getattr(m, "map_exclusion_reason", None) not in stale_reasons
            ]
            if fresh_event_members:
                max_sev_member = max(
                    fresh_event_members,
                    key=lambda x: _SEVERITY_ORDER.get(x.severity, 0),
                )
                cluster.severity = max_sev_member.severity
            else:
                if _SEVERITY_ORDER.get(member.severity, 0) > _SEVERITY_ORDER.get(cluster.severity, 0):
                    cluster.severity = member.severity

            # Verification status resolution (B-2):
            # 1. Any official source confirmed -> 'official_confirmed'
            # 2. Multiple distinct sources (source_count >= 2) -> 'multi_source_confirmed'
            # 3. Otherwise highest verification status among members
            has_official = any(
                m.verification_status == "official_confirmed"
                for m in all_members
            )
            if has_official:
                cluster.verification_status = "official_confirmed"
            elif cluster.source_count >= 2:
                cluster.verification_status = "multi_source_confirmed"
            else:
                best_ver = max(
                    all_members,
                    key=lambda x: _VERIFICATION_ORDER.get(x.verification_status, 0),
                )
                cluster.verification_status = best_ver.verification_status

            # Re-evaluate map eligibility after region propagation
            effective_role = next(
                (
                    em.location_role
                    for em in cluster.members
                    if em.location_role in ("occurred_at", "targeted", "affected")
                ),
                "occurred_at"
                if (was_map_eligible and cluster.region)
                else member.location_role,
            )
            if getattr(cluster, "map_exclusion_reason", None) in HARD_MAP_EXCLUSION_REASONS:
                if getattr(member, "map_exclusion_reason", None) not in HARD_MAP_EXCLUSION_REASONS:
                    eligible, reason = evaluate_map_eligibility(
                        incident_type=cluster.incident_type,
                        primary_region=cluster.region,
                        location_role=effective_role,
                        report_kind="event",
                        is_digest=False,
                        eligible_types=self.eligible_types,
                        check_age_gate=False,
                    )
                    cluster.map_eligible = eligible
                    cluster.map_exclusion_reason = reason
            else:
                eligible, reason = evaluate_map_eligibility(
                    incident_type=cluster.incident_type,
                    primary_region=cluster.region,
                    location_role=effective_role,
                    report_kind="event",
                    is_digest=False,
                    eligible_types=self.eligible_types,
                    check_age_gate=False,
                )
                cluster.map_eligible = eligible
                cluster.map_exclusion_reason = reason


def candidate_to_cluster_member(
    candidate: Any,
    *,
    severity: str = "caution",
    verification_status: str = "single_source",
) -> ClusterMember:
    """Convert a `NormalizedIncidentCandidate` into a `ClusterMember` (B''-1 unified clock: published_at, else observed_at)."""
    pub_dt = ensure_utc(getattr(candidate, "published_at", None))
    obs_dt = ensure_utc(getattr(candidate, "observed_at", None)) or utc_now()
    ts_utc = pub_dt or obs_dt
    title = getattr(candidate, "title", "") or ""
    summary = getattr(candidate, "summary", "") or ""
    inc_type = getattr(candidate, "incident_type", "general_alert") or "general_alert"
    region = getattr(candidate, "primary_region", None)
    dl_loc = getattr(candidate, "dateline_location", None)
    loc_role = getattr(candidate, "location_role", None)
    rep_kind = getattr(candidate, "report_kind", None) or classify_report_kind(title, summary)
    digest_flag = bool(getattr(candidate, "is_digest", False)) or is_digest_article(title)
    src_id = getattr(candidate, "source_id", "unknown") or "unknown"
    excl_reason = getattr(candidate, "map_exclusion_reason", None)

    art_item = {
        "source_id": src_id,
        "source_name": getattr(candidate, "source_name", src_id) or src_id,
        "title": title,
        "url": getattr(candidate, "url", None),
        "published_at": pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if pub_dt else None,
        "severity": severity,
        "report_kind": rep_kind,
    }

    return ClusterMember(
        item_id=int(getattr(candidate, "record_id", 0) or 0),
        title=title,
        summary=summary,
        incident_type=inc_type,
        region=region,
        dateline_location=dl_loc,
        report_kind=rep_kind,
        is_digest=digest_flag,
        timestamp=ts_utc,
        first_observed_at=obs_dt,
        last_observed_at=obs_dt,
        source_ids={src_id},
        article_count=1,
        article_url=getattr(candidate, "url", None),
        severity=severity,
        verification_status=verification_status,
        raw_obj=candidate,
        bigrams=extract_event_title_bigrams(title),
        weapons=extract_weapon_categories(title),
        map_exclusion_reason=excl_reason,
        location_role=loc_role,
        articles=[art_item],
    )
