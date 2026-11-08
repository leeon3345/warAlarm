"""Default OSINT source seeding (U.S. military, international wires, and core Korean feeds).

Guarantees:
- Idempotent upsert of every default `sources` row keyed by its stable `id`.
- Atomic initialization of the matching `source_state` row via `ensure_source_state`, because
  `CollectionScheduler.claim_next_due_source()` INNER JOINs `Source` with `SourceState`; a source
  without state would never be polled.
- No network access and no commit: the caller owns the transaction boundary (e.g. `session_scope`),
  so sources and their states are persisted together or not at all.
- Operator decisions are respected on re-seed: an existing source's `is_enabled` flag is never
  flipped back to enabled, so a deliberately disabled feed stays disabled.
- Retired feeds (`is_enabled: False` in the spec) are the one exception and ARE disabled on
  re-seed. The flip is strictly one-directional (enabled -> disabled, never the reverse), so an
  upstream feed that has been shut down stops being polled on existing deployments too, instead
  of only on fresh installs.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from war_alarm.db.models import Source
from war_alarm.db.repositories import ensure_source_state
from war_alarm.domain.enums import ParserType, SourceType

logger = logging.getLogger(__name__)

_RSS_DEFAULTS: dict[str, Any] = {
    "source_type": SourceType.RSS,
    "parser_type": ParserType.RSS_ATOM,
    "is_enabled": True,
}

# 상류 피드가 폐기되어 더 이상 폴링하지 않는 출처 (행은 감사용으로 남기고 비활성화만 한다).
_RETIRED_RSS_DEFAULTS: dict[str, Any] = {**_RSS_DEFAULTS, "is_enabled": False}

DEFAULT_OSINT_SOURCES: tuple[dict[str, Any], ...] = (
    {
        **_RSS_DEFAULTS,
        "id": "us-indopacom-news-rss",
        "name": "U.S. Indo-Pacific Command (USINDOPACOM) News",
        "url": "https://www.pacom.mil/DesktopModules/ArticleCS/RSS.ashx?ContentType=1&Site=639&max=20",
        "poll_interval_seconds": 180,
        "is_official": True,
        "default_region": None,
    },
    {
        **_RSS_DEFAULTS,
        "id": "us-dod-releases-rss",
        "name": "U.S. Department of Defense (Pentagon) Releases",
        "url": "https://www.defense.gov/DesktopModules/ArticleCS/RSS.ashx?ContentType=9&Site=945&max=20",
        "poll_interval_seconds": 180,
        "is_official": True,
        "default_region": None,
    },
    {
        # RETIRED 2026-11-08 (T13 보정 3): 이 URL은 404를 반환한다. www.osan.af.mil 자체는
        # 살아 있으나 RSS.ashx(DNN ArticleCS) 핸들러가 사라졌고, 페이지 HTML에도 RSS/Atom
        # 링크가 없다. 검증된 대체 피드를 찾지 못했으므로 비활성화만 한다.
        **_RETIRED_RSS_DEFAULTS,
        "id": "us-osan-ab-news-rss",
        "name": "Osan Air Base (U.S. 7th Air Force / 51st FW) [retired: upstream 404]",
        "url": "https://www.osan.af.mil/DesktopModules/ArticleCS/RSS.ashx",
        "poll_interval_seconds": 180,
        "is_official": True,
        "default_region": "경기",
    },
    {
        **_RSS_DEFAULTS,
        "id": "us-dvids-news-rss",
        "name": "DVIDS Military Newswire (USFK & 8th Army PAO)",
        "url": "https://www.dvidshub.net/rss/news",
        "poll_interval_seconds": 180,
        "is_official": True,
        "default_region": None,
    },
    {
        **_RSS_DEFAULTS,
        "id": "us-stripes-pacific-rss",
        "name": "Stars and Stripes (Asia-Pacific / USFK)",
        "url": "https://subscribe.stripes.com/rss/asia-pacific.xml",
        "poll_interval_seconds": 300,
        "is_official": False,
        "default_region": None,
    },
    {
        **_RSS_DEFAULTS,
        "id": "intl-foxnews-world-rss",
        "name": "Fox News (World)",
        "url": "https://moxie.foxnews.com/google-publisher/world.xml",
        "poll_interval_seconds": 300,
        "is_official": False,
        "default_region": None,
    },
    {
        **_RSS_DEFAULTS,
        "id": "intl-foxnews-politics-rss",
        "name": "Fox News (Politics & Defense)",
        "url": "https://moxie.foxnews.com/google-publisher/politics.xml",
        "poll_interval_seconds": 300,
        "is_official": False,
        "default_region": None,
    },
    {
        **_RSS_DEFAULTS,
        "id": "intl-bbc-asia-rss",
        "name": "BBC News (Asia)",
        "url": "https://feeds.bbci.co.uk/news/world/asia/rss.xml",
        "poll_interval_seconds": 300,
        "is_official": False,
        "default_region": None,
    },
    {
        # RETIRED 2026-11-08 (T13 보정 3): 404. korea.kr 공지사항에
        # '정책브리핑 RSS 서비스 제공 중단 안내'가 올라와 있어 상류에서 서비스가 종료됐다.
        # 대체 후보(연합뉴스 정치 RSS)는 보고서에서 제안만 하고 seed에는 넣지 않는다.
        **_RETIRED_RSS_DEFAULTS,
        "id": "kr-korea-policy-briefing-rss",
        "name": "대한민국 정책브리핑 (정부 통합 보도자료) [retired: RSS 서비스 종료]",
        "url": "https://www.korea.kr/rss/pressrelease.xml",
        "poll_interval_seconds": 180,
        "is_official": True,
        "default_region": None,
    },
    {
        **_RSS_DEFAULTS,
        "id": "kr-yonhap-nk-rss",
        "name": "연합뉴스 북한·안보",
        "url": "https://www.yna.co.kr/rss/northkorea.xml",
        "poll_interval_seconds": 300,
        "is_official": False,
        "default_region": None,
    },
)

# Fields refreshed on every re-seed for existing rows (`is_enabled` intentionally excluded)
_UPDATABLE_FIELDS: tuple[str, ...] = (
    "name",
    "url",
    "source_type",
    "parser_type",
    "poll_interval_seconds",
    "is_official",
    "default_region",
)


def seed_default_sources(session: Session) -> list[str]:
    """Upsert all default OSINT sources and guarantee their initial `source_state` rows.

    Runs entirely inside the caller's transaction (flush only, no commit). Safe to call repeatedly.

    Returns:
        The list of seeded source ids in definition order.
    """
    seeded_ids: list[str] = []
    for spec in DEFAULT_OSINT_SOURCES:
        source_id: str = spec["id"]
        source = session.get(Source, source_id)
        if source is None:
            source = Source(**spec)
            session.add(source)
            logger.info("Seeding new OSINT source: %s", source_id)
        else:
            for field in _UPDATABLE_FIELDS:
                if getattr(source, field) != spec[field]:
                    setattr(source, field, spec[field])

            # 폐기된 피드는 재시드에서 실제로 비활성화한다.
            # 단방향 규칙: 활성 -> 비활성만 적용하고, 운영자가 끈 출처를 다시 켜지는 않는다.
            if spec["is_enabled"] is False and source.is_enabled:
                source.is_enabled = False
                logger.warning(
                    "Disabling retired OSINT source on re-seed (upstream feed no longer served): %s",
                    source_id,
                )

        # Source row must exist before the FK-dependent state row is inserted
        session.flush()
        ensure_source_state(session, source_id)
        seeded_ids.append(source_id)

    session.flush()
    return seeded_ids
