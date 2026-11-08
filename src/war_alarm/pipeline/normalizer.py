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
import logging
import re
import unicodedata
from typing import Any, Literal

from war_alarm.domain.keys import ensure_utc, normalize_url, utc_now
from war_alarm.pipeline.base import (
    BaseNormalizer,
    NormalizedIncidentCandidate,
    PermanentRecordError,
)

logger = logging.getLogger(__name__)

# Regular expressions for deterministic HTML and text cleaning
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_HORIZONTAL_WHITESPACE_RE = re.compile(r"[^\S\n\r]+")
_CONSECUTIVE_NEWLINES_RE = re.compile(r"\n{3,}")

# Crisis map marking gate: allowed security incident types (B-3)
DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES: frozenset[str] = frozenset(
    {
        "air_raid",
        "missile",
        "satellite_launch",
        "evacuation",
        "border_clash",
        "nuclear_cbrn",
        "force_protection",
        "military_exercise",
    }
)
MAP_ELIGIBLE_INCIDENT_TYPES: frozenset[str] = DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES

# Configurable civilian / non-security exclusion blacklists (B-2)
CIVILIAN_LAUNCH_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "누리호",
    "다누리",
    "나로우주센터",
    "우주항공청",
    "한국형 발사체",
    "한국형발사체",
    "차세대발사체",
    "차세대 발사체",
    "스페이스x",
    "spacex",
    "아르테미스",
    "artemis",
)

CIVILIAN_EVACUATION_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "화재",
    "불이 나",
    "산불",
    "아파트 화재",
    "공장 화재",
    "주택 화재",
    "지진",
    "태풍",
    "호우",
    "폭우",
    "홍수",
    "산사태",
    "침수",
    "폭설",
    "가스 누출",
    "싱크홀",
    "earthquake",
    "typhoon",
    "wildfire",
    "flood",
)

CIVILIAN_DRONE_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "드론쇼",
    "드론 쇼",
    "드론 배송",
    "드론배송",
    "드론 촬영",
    "드론촬영",
    "드론 축구",
    "드론 경진대회",
    "드론 축제",
    "방제 드론",
    "농업용 드론",
    "택배 드론",
    "drone show",
    "drone delivery",
    "drone photography",
    "drone festival",
    "drone race",
)

CIVILIAN_NUCLEAR_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "nuclear power",
    "nuclear plant",
    "nuclear energy",
    "nuclear reactor",
    "fukushima",
    "chernobyl",
    "원전",
    "원자력발전",
    "원자력 발전",
    "한수원",
    "한국수력원자력",
    "오염수",
    "원자로",
    "소형모듈원전",
)

_MISSILE_WEAPON_STEMS: tuple[str, ...] = (
    "탄도미사일",
    "순항미사일",
    "미사일",
    "방사포",
    "포격",
    "탄도",
    "순항",
    "극초음속",
    "단거리",
    "중거리",
    "장거리",
    "대륙간",
    "잠수함발사",
    "집속탄",
    "집속탄두",
    "로켓포",
    "일제사격",
    "화성-",
    "북극성-",
    "불화살",
    "화살-",
    "kn-",
    "slbm",
    "icbm",
    "ballistic missile",
    "cruise missile",
    "missile",
    "artillery",
    "shelling",
)

_DPRK_LAUNCH_SUBJECT_STEMS: tuple[str, ...] = (
    "북한",
    "북,",
    "북 ",
    "합참",
    "합동참모본부",
    "조선인민군",
    "미사일총국",
    "north korea",
    "dprk",
    "pyongyang",
)

# Taxonomy of crisis keywords mapped to incident categories (ordered by evaluation priority, B-2)
_CRISIS_TAXONOMY: list[tuple[str, list[str]]] = [
    (
        "air_raid",
        ["공습경보", "공습", "경계경보", "사이렌", "air raid", "siren"],
    ),
    (
        "satellite_launch",
        [
            "정찰위성 발사",
            "군사정찰위성",
            "정찰위성",
            "위성 발사 통보",
            "천리마-1",
            "만리경-1",
            "reconnaissance satellite",
            "military spy satellite",
        ],
    ),
    (
        "missile",
        [
            "탄도미사일",
            "순항미사일",
            "잠수함발사탄도미사일",
            "미사일",
            "집속탄두",
            "집속탄",
            "발사체",
            "발사",
            "방사포",
            "포격",
            "slbm",
            "ballistic missile",
            "cruise missile",
            "icbm",
            "missile",
            "artillery",
            "rocket",
            "shelling",
        ],
    ),
    (
        "evacuation",
        [
            "대피령",
            "대피",
            "방공호",
            "피난",
            "shelter in place",
            "noncombatant evacuation",
            "evacuation",
            "shelter",
        ],
    ),
    (
        "nuclear_cbrn",
        ["핵실험", "방사능", "화생방", "nuclear", "cbrn"],
    ),
    (
        # U.S. Forces Force Protection Condition (FPCON) escalations
        "force_protection",
        ["fpcon delta", "fpcon charlie"],
    ),
    (
        "military_talks",
        [
            "장성급 군사회담",
            "남북 군사회담",
            "군사회담",
            "장성급 회담",
            "군사 실무회담",
            "military talks",
        ],
    ),
    (
        "border_clash",
        [
            "오물풍선",
            "오물 풍선",
            "쓰레기 풍선",
            "쓰레기풍선",
            "대남 풍선",
            "대남풍선",
            "gps 교란",
            "전파 교란",
            "전파교란",
            "gps jamming",
            "mdl 침범",
            "군사분계선 침범",
            "월경",
            "월선",
            "nll 침범",
            "북방한계선 침범",
            "영공 침범",
            "영해 침범",
            "경고사격",
            "경고 사격",
            "해안포",
            "포문 개방",
            "포사격 구역",
            "대북 확성기",
            "대북확성기",
            "대남 확성기",
            "대남확성기",
            "확성기 가동",
            "확성기 방송",
            "대북전단",
            "대북 전단",
            "잠수함",
            "귀순",
            "탈북 병사",
            "무인기",
            "드론",
            "침투",
            "교전",
            "화력 도발",
            "무력 도발",
            "국지도발",
            "drone incursion",
            "live fire",
            "border clash",
            "drone",
        ],
    ),
    (
        "military_exercise",
        [
            "연합훈련",
            "연합군사훈련",
            "연합연습",
            "군사훈련",
            "군사연습",
            "실사격 훈련",
            "초계비행",
            "combined exercise",
            "joint exercise",
            "readiness exercise",
            "ulchi freedom shield",
            "freedom shield",
        ],
    ),
]

# Recognized geographic entities (Korean crisis regions and administrative divisions)
# 주의:
# - 강화도는 단독 "강화" 및 "인천 강화"를 배제하고 화이트리스트("강화도", "강화군", "강화읍", "인천 강화도", "인천 강화군", "인천 강화읍", "교동도")만 허용
# - 군사시설(facility)은 정식 명칭("캠프 험프리스", "오산 공군기지", "군산 공군기지", "캠프 케이시", "캠프 캐롤")으로만 매칭하며,
#   도시 이름("평택", "오산", "군산", "동두천", "왜관")은 행정구역(admin)으로 분리
# - 북한 거점(military_site)은 Tier 0으로, 북한 광역/직할시(admin_north, "평양" 포함)는 Tier 2로 두어
#   "평양 순안" 등 구체 거점과 광역 지명이 함께 나오면 구체 거점이 우선 선택됨 (B-1)
_RECOGNIZED_REGIONS: list[tuple[str, list[str]]] = [
    # 1. 남한 도서 및 전방 전략 거점 (island / facility)
    ("백령도", ["백령도", "백령면", "baengnyeong"]),
    ("연평도", ["연평도", "소연평도", "연평해전", "yeonpyeong"]),
    ("대청도", ["대청도", "소대청도"]),
    ("소청도", ["소청도"]),
    ("서해5도", ["서해5도", "서해 5도"]),
    ("강화도", ["강화도", "강화군", "강화읍", "인천 강화도", "인천 강화군", "인천 강화읍", "교동도"]),
    ("판문점", ["판문점", "공동경비구역", "panmunjom", "joint security area", "jsa"]),
    ("캠프 험프리스", ["캠프 험프리스", "캠프험프리스", "험프리스 기지", "camp humphreys", "usag humphreys"]),
    ("오산 공군기지", ["오산 공군기지", "오산공군기지", "오산기지", "오산 미군기지", "osan air base", "osan ab"]),
    ("군산 공군기지", ["군산 공군기지", "군산공군기지", "군산기지", "군산 미군기지", "kunsan air base", "kunsan ab"]),
    ("캠프 케이시", ["캠프 케이시", "캠프케이시", "캠프 호비", "camp casey", "camp hovey"]),
    ("캠프 캐롤", ["캠프 캐롤", "캠프캐롤", "camp carroll"]),
    ("울릉도", ["울릉도", "울릉"]),
    ("독도", ["독도"]),

    # 1-B. 북한 미사일 발사장·핵시설·비행장·군항·군사거점 (military_site, Tier 0) - B-1
    ("순안", ["평양 순안", "순안 일대", "순안비행장", "순안공항", "순안국제공항", "평양국제비행장", "순안", "sunan"]),
    ("동창리", ["철산군 동창리", "평북 동창리", "동창리", "서해위성발사장", "소해위성발사장", "sohae", "tongchang-ri", "dongchang-ri"]),
    ("풍계리", ["길주군 풍계리", "함북 풍계리", "풍계리 핵실험장", "풍계리", "punggye-ri", "punggyeri"]),
    ("영변", ["영변 핵시설", "녕변 핵시설", "영변", "녕변", "yongbyon"]),
    ("신포", ["신포 조선소", "신포조선소", "신포 일대", "신포시", "신포", "sinpo"]),
    ("원산", ["원산 갈마", "갈마비행장", "갈마반도", "호도반도", "원산 일대", "원산시", "원산", "wonsan", "kalma", "hodo peninsula"]),
    ("선덕", ["정평군 선덕", "함남 선덕", "선덕비행장", "선덕 일대", "sondok", "seondeok"]),
    ("연포", ["함주군 연포", "함남 연포", "연포비행장", "연포 일대", "yonpo", "yeonpo"]),
    ("온천", ["평남 온천", "평안남도 온천", "온천비행장", "온천군", "온천 일대", "onchon"]),
    ("장연", ["황남 장연", "황해남도 장연", "장연군", "장연 일대", "changyon", "jangyeon"]),
    ("삭주", ["평북 삭주", "평안북도 삭주", "삭주군", "삭주 일대", "sakju"]),
    ("구성", ["평북 구성", "평안북도 구성", "구성시", "구성 일대", "방현비행장", "방현 일대", "kusong", "guseong", "panghyon"]),
    ("태천", ["평북 태천", "평안북도 태천", "태천군", "태천 일대", "taechon"]),
    ("무수단리", ["화대군 무수단리", "동해위성발사장", "무수단리", "musudan-ri"]),
    ("강계", ["자강도 강계", "강계시", "강계 일대", "강계", "kanggye"]),
    ("무평리", ["전천군 무평리", "자강도 무평리", "무평리 일대", "무평리", "mupyong-ri"]),
    ("회창", ["평남 회창", "평안남도 회창", "회창군", "회창 일대", "hoechang"]),
    ("중강", ["자강도 중강", "중강군", "중강진", "중강 일대", "chunggang"]),
    ("삼지연", ["삼지연시", "삼지연군", "삼지연비행장", "삼지연 일대", "삼지연", "samjiyon"]),
    ("김책", ["함북 김책", "함경북도 김책", "김책시", "김책 일대", "kimchaek"]),
    ("청진", ["함북 청진", "함경북도 청진", "청진시", "청진 일대", "청진", "chongjin"]),
    ("북창", ["평남 북창", "평안남도 북창", "북창비행장", "북창군", "북창 일대", "pukchang", "bukchang"]),
    ("수안", ["황북 수안", "황해북도 수안", "수안군", "수안 일대", "suan"]),
    ("곡산", ["황북 곡산", "황해북도 곡산", "곡산군", "곡산 일대", "koksan"]),
    ("황주", ["황북 황주", "황해북도 황주", "황주비행장", "황주군", "황주 일대", "hwangju"]),
    ("중화", ["평양 중화", "황북 중화", "중화군", "중화 일대", "chunghwa"]),
    ("통천", ["북 강원도 통천", "강원도 통천", "통천군", "통천 일대", "tongchon"]),
    ("장전", ["북한 고성군 장전", "북 고성 장전", "장전항", "장전만", "장전 일대", "changjon"]),
    ("개성", ["개성특별시", "개성공단", "개성시", "개성 일대", "개성", "kaesong", "gaeseong"]),
    ("남포", ["남포특별시", "남포시", "남포항", "남포 일대", "남포", "nampo"]),
    ("해주", ["해주시", "해주항", "해주만", "해주 일대", "해주", "haeju"]),
    ("장산곶", ["룡연군 장산곶", "장산곶 일대", "장산곶", "changsangot"]),

    # 2. 접경 군 및 주요 시·군 행정구역 (admin)
    ("철원", ["철원군", "철원", "cheorwon"]),
    ("화천", ["화천군", "화천"]),
    ("양구", ["양구군", "양구"]),
    ("인제", ["인제군", "강원 인제"]),
    ("강원 고성", ["강원 고성", "강원도 고성", "고성(강원)", "강원 고성군", "고성 통일전망대", "통일전망대"]),
    ("경남 고성", ["경남 고성", "경남 고성군", "경상남도 고성", "고성(경남)"]),
    ("동해시", ["동해시", "동해시청", "동해항", "묵호항", "묵호"]),
    ("남해군", ["남해군", "남해읍", "경남 남해"]),
    ("화성시", ["화성시", "화성시청", "경기 화성", "화성 종합경기타운"]),
    ("파주", ["파주시", "파주", "paju"]),
    ("연천", ["연천군", "연천", "yeoncheon"]),
    ("김포", ["김포시", "김포", "gimpo"]),
    ("평택", ["평택시", "평택시청", "경기 평택", "평택", "pyeongtaek"]),
    ("오산", ["오산시", "오산시청", "경기 오산", "오산", "osan"]),
    ("군산", ["군산시", "군산시청", "전북 군산", "군산", "gunsan", "kunsan"]),
    ("동두천", ["동두천시", "동두천시청", "경기 동두천", "동두천", "dongducheon"]),
    ("왜관", ["왜관읍", "칠곡 왜관", "왜관", "waegwan"]),

    # 3. 해역 (sea_area)
    # 해역 별칭은 '동해상/동해안'처럼 접미가 붙은 형태만 인정한다(맨 '동해'는 '동해고속도로/동해남부선' 등
    # 비지리 복합어까지 삼키므로 제외). 대신 미사일 기사에서 실제로 쓰이는 조사·수식 형태를 명시 등록한다.
    ("동해", [
        "동해상", "동해안", "동해 해역", "동해 해상", "동해 공해상", "동해 상공",
        "동해 방향", "동해 쪽", "동해로", "동해에", "동해를",
        "east sea", "sea of japan",
    ]),
    ("서해", [
        "서해상", "서해안", "서해 해역", "서해 해상", "서해 공해상", "서해 상공",
        "서해 방향", "서해 쪽", "서해로", "서해에", "서해를",
        "서해 nll", "서해 NLL", "서해 완충구역", "서해 바다", "서해 북방한계선", "yellow sea",
    ]),
    ("남해", [
        "남해상", "남해안", "남해 해역", "남해 해상", "남해 공해상", "남해 상공",
        "남해 방향", "남해 쪽", "남해로", "남해에", "남해를",
    ]),

    # 4. 남한 광역 시·도 (admin, Tier 2)
    ("서울", ["서울", "서울특별시", "yongsan", "seoul"]),
    ("경기", ["경기", "경기도", "gyeonggi"]),
    ("인천", ["인천", "인천광역시", "incheon"]),
    ("강원", ["강원", "강원도", "강원특별자치도", "gangwon"]),
    ("부산", ["부산", "부산광역시", "busan", "pier 8"]),
    ("대구", ["대구", "대구광역시", "camp walker", "camp henry", "camp george", "daegu"]),
    ("광주", ["광주", "광주광역시"]),
    ("대전", ["대전", "대전광역시"]),
    ("울산", ["울산", "울산광역시"]),
    ("세종", ["세종", "세종특별자치시"]),
    ("충북", ["충북", "충청북도"]),
    ("충남", ["충남", "충청남도"]),
    ("전북", ["전북", "전라북도", "전북특별자치도", "jeonbuk"]),
    ("전남", ["전남", "전라남도"]),
    ("경북", ["경북", "경상북도", "gyeongbuk"]),
    ("경남", ["경남", "경상남도", "chinhae", "jinhae", "gyeongnam"]),
    ("제주", ["제주", "제주도", "제주특별자치도"]),

    # 5. 북한 도 단위·직할시·특별시 (admin_north, Tier 2) - B-1
    ("평양", ["평양직할시", "평양시", "평양", "pyongyang"]),
    ("평안남도", ["평안남도", "평남", "south pyongan"]),
    ("평안북도", ["평안북도", "평북", "north pyongan"]),
    ("황해남도", ["황해남도", "황남", "south hwanghae"]),
    ("황해북도", ["황해북도", "황북", "north hwanghae"]),
    ("강원도(북)", ["북한 강원도", "북 강원도", "강원도(북)"]),
    ("함경남도", ["함경남도", "함남", "south hamgyong"]),
    ("함경북도", ["함경북도", "함북", "north hamgyong"]),
    ("자강도", ["자강도", "chagang"]),
    ("양강도", ["양강도", "량강도", "ryanggang"]),
    ("라선", ["라선특별시", "라선시", "라선", "나선", "나진", "rason"]),
    ("군사분계선", ["군사분계선", "비무장지대", "mdl", "dmz"]),
]


def _compile_latin_variant(variant: str) -> re.Pattern[str] | None:
    """Compile a word-bounded (\\b), case-insensitive matcher for ASCII (English) region variants.

    Word boundaries (\\b) prevent false positives such as 'osan' inside unrelated words.
    Korean variants return None and continue to use direct substring matching.
    """
    if not variant.isascii():
        return None
    return re.compile(rf"\b{re.escape(variant.lower())}\b")


_REGION_MATCHERS: list[tuple[str, list[tuple[str, re.Pattern[str] | None]]]] = [
    (canonical, [(variant, _compile_latin_variant(variant)) for variant in variants])
    for canonical, variants in _RECOGNIZED_REGIONS
]

# 해역과 이름이 겹치는 지자체 (T13 보정 3)
# '동해시'(강원 지자체)와 '동해'(해역)는 canonical root가 각각 '강원'/'동해'로 갈라지므로,
# 같은 해상 발사 사건을 다룬 기사들이 서로 다른 지역으로 매핑되면 IncidentLinker의 G3
# (Root 불변식)에서 영구히 분리되고 지도에 중복 마커가 남는다. 해상 군사 사건에서는
# 해역이 1순위가 되도록 매핑 자체를 보정한다(기사 병합 규칙은 추가하지 않는다).
_SEA_AREA_HOMONYM_MUNICIPALITIES: dict[str, str] = {
    "동해시": "동해",
    "남해군": "남해",
}

# 해역 동음이의 지자체가 '항·포구' 별칭만으로 탐지된 경우: 투사체 낙하 지점은 지자체가 아니라 해역이다.
# ('동해시'/'동해시청'처럼 행정구역을 직접 지칭한 별칭은 보정 대상에서 제외한다.)
_MUNICIPAL_MARITIME_ALIASES: dict[str, frozenset[str]] = {
    "동해시": frozenset({"동해항", "묵호항", "묵호"}),
    "남해군": frozenset(),
}

# 해상으로 투사체가 날아가는 사건 유형만 보정한다.
# military_exercise/evacuation은 실제로 항만·시내에서 일어날 수 있어 제외한다.
_MARITIME_PROJECTILE_TYPES: frozenset[str] = frozenset(
    {
        "missile",
        "satellite_launch",
        "air_raid",
        "border_clash",
    }
)

_HOST_MUNICIPAL_ENTITIES: frozenset[str] = frozenset(
    {
        "평택",
        "오산",
        "군산",
        "동두천",
        "왜관",
    }
)

_BROAD_PROVINCIAL_ENTITIES: frozenset[str] = frozenset(
    {
        "경기",
        "강원",
        "인천",
        "전북",
        "경북",
        "경남",
        "충북",
        "충남",
        "전남",
        "서울",
        "부산",
        "대구",
        "대전",
        "광주",
        "울산",
        "세종",
        "제주",
        # 북한 도 단위·직할시 대표점 (Tier 2: 구체 군사거점인 순안/동창리/원산 등이 함께 나오면 구체 거점이 우선)
        "평양",
        "평안남도",
        "평안북도",
        "황해남도",
        "황해북도",
        "강원도(북)",
        "함경남도",
        "함경북도",
        "자강도",
        "양강도",
        "라선",
        "군사분계선",
    }
)

# 보조 제외 패턴 (강화도는 화이트리스트 방식이 주 수단이며, 아래 패턴은 보조 방어 수단으로 유지)
_EXCLUSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("weapon_hwaseong", re.compile(r"화성[-\s]?\d+형?")),  # 북한 미사일 무기명 (화성-17형 등) -> 화성시 오인 방지
    ("corridor_donghaeseon", re.compile(r"동해선")),       # 경의선/동해선 철도·도로 -> 동해 해역/동해시 오인 방지
    ("facility_daecheong_dam", re.compile(r"대청댐")),     # 대청댐 -> 대청도 오인 방지
    ("homonym_wonsanji", re.compile(r"원산지")),           # 원산지 표시 -> 원산 오인 방지
    ("institution_kimchaek_univ", re.compile(r"김책공(?:대|업종합대학)")),  # 평양 소재 김책공대 -> 함북 김책시 오인 방지
    (
        "homonym_ganghwa_verb",
        re.compile(r"(?:억제력|태세|방위력|경계|보안|역량|기능|협력|국방력|제재|감시)\s*강화\w*"),
    ),
)

# 줄 단위로 괄호/기호로 감싼 짧은 헤더 줄일 때만 관련기사/많이 본 뉴스 블록 시작으로 인정
_BOILERPLATE_HEADER_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:\[|【|<|＜)\s*(?:관련\s*(?:기사|뉴스)|많이\s*본\s*(?:기사|뉴스)|이\s*시각\s*주요\s*뉴스|인기\s*기사|추천\s*기사|hot\s*뉴스|주요\s*뉴스)\s*(?:\]|】|>|＞)\s*:?"
    r"|"
    r"(?:▶|▷|■|◆|●|☞|#|\*{1,3})\s*(?:관련\s*(?:기사|뉴스)|많이\s*본\s*(?:기사|뉴스)|이\s*시각\s*주요\s*뉴스|인기\s*기사|추천\s*기사|hot\s*뉴스|주요\s*뉴스)\s*:?"
    r")\s*$",
    re.IGNORECASE,
)
_MAX_BOILERPLATE_HEADER_LEN = 30

# 발신지 바이라인(dateline) 제거 정규식 (A'-1, A''-1)
# 1) 한국어: 본문 맨 앞(\A\s*)에서만 매칭. 본문 중간의 괄호는 건드리지 않음.
_KOREAN_DATELINE_RE = re.compile(
    r"\A\s*(?:\(|\[|【)\s*(?P<loc>[가-힣A-Za-z·,\s]{1,25}?)\s*=\s*[가-힣A-Za-z0-9\s]{2,20}?(?:\)|\]|】)"
    r"(?:\s*[가-힣A-Za-z·,\s]{1,25}?(?:특파원|인턴기자|선임기자|전문기자|기자|논설위원)\s*=\s*|\s*=\s*|\s+)?"
)

# "=" 앞 단어가 지명이 아닌 경우 바이라인으로 인정하지 않는 라벨 목록 (A''-1)
_NON_LOCATION_DATELINE_LABELS: frozenset[str] = frozenset(
    {
        "사진",
        "자료사진",
        "그래픽",
        "영상",
        "촬영",
        "제공",
        "사진제공",
        "영상제공",
        "일러스트",
        "캡처",
        "화면캡처",
        "화면",
        "편집",
        "재구성",
        "출처",
        "자료",
        "표",
        "도표",
        "인터뷰",
        "기고",
        "논평",
        "해설",
        "분석",
        "종합",
        "속보",
        "긴급",
        "단독",
    }
)

# "(평양 조선중앙통신=연합뉴스)" 형태에서 뒤쪽 통신사명을 제거하여 순수 지명("평양")만 남기기 위한 접미 패턴
_DATELINE_WIRE_AGENCY_SUFFIX_RE = re.compile(
    r"\s+(?:조선중앙통신|중앙통신|신화통신|교도통신|타스통신|로이터통신|AP통신|AFP통신|조선중앙TV|중앙방송|AP|AFP|로이터|신화|교도|타스)$",
    re.IGNORECASE,
)

# 2) 영어: 첫 줄(\A\s*, (?m) 제거)에서만 매칭 (A''-1)
_ENGLISH_DATELINE_RE = re.compile(
    r"\A\s*(?P<loc>[A-Z]{2,}[A-Z0-9\.\-\s]{0,33}?(?:,\s*(?!(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b)[A-Za-z\.\-\s]{2,30}?)?)"
    r"(?:"
    r"(?:,\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,\s*\d{4})?)?\s*\([A-Za-z0-9\s/\-\.]+\)\s*(?:—|–|--|-)\s*"
    r"|"
    r"\s+(?:—|–|--)\s+"
    r")"
)


def strip_dateline(text: str | None) -> tuple[str, str | None]:
    """Strip Korean and English press datelines from the start of text and return (cleaned_text, dateline_location).

    Rules (A''-1):
    - Korean datelines match ONLY at the very start of the text (`\\A\\s*`), never mid-sentence.
    - Non-location prefixes before '=' (e.g. '사진', '자료사진', '그래픽', '영상', '촬영', '제공') are ignored.
    - Wire-relayed datelines like '(평양 조선중앙통신=연합뉴스)' normalize `dateline_location` to '평양'.
    - English datelines match ONLY on the first line (`(?m)` disabled).
    """
    if not text:
        return "", None

    dateline_loc: str | None = None
    cleaned = text

    kr_match = _KOREAN_DATELINE_RE.match(cleaned)
    if kr_match is not None:
        raw_loc = kr_match.group("loc").strip()
        normalized_label = raw_loc.replace(" ", "")
        tokens = [t.strip() for t in raw_loc.split() if t.strip()]
        if (
            raw_loc not in _NON_LOCATION_DATELINE_LABELS
            and normalized_label not in _NON_LOCATION_DATELINE_LABELS
            and not any(tok in _NON_LOCATION_DATELINE_LABELS for tok in tokens)
        ):
            clean_loc = _DATELINE_WIRE_AGENCY_SUFFIX_RE.sub("", raw_loc).strip()
            dateline_loc = clean_loc or raw_loc
            cleaned = cleaned[kr_match.end() :].strip()

    first_line, sep, rest_lines = cleaned.partition("\n")
    en_match = _ENGLISH_DATELINE_RE.match(first_line)
    if en_match is not None:
        if dateline_loc is None:
            dateline_loc = en_match.group("loc").strip()
        stripped_first = first_line[en_match.end() :].strip()
        cleaned = f"{stripped_first}{sep}{rest_lines}".strip() if sep else stripped_first

    return cleaned, dateline_loc


def strip_boilerplate_sections(text: str | None) -> str:
    """Strip out-of-body boilerplate (e.g. [관련기사], [많이 본 뉴스]) from article body.

    Only treats standalone short lines wrapped in brackets/symbols as boilerplate section headers,
    preventing accidental truncation of normal body sentences mentioning '관련 기사' or '주요 뉴스'.
    Emits a warning log if more than 50% of the original body length is removed.
    """
    if not text:
        return ""

    lines = text.splitlines(keepends=True)
    cut_offset: int | None = None
    matched_header: str = ""
    current_offset = 0

    for line in lines:
        stripped_line = line.strip()
        if (
            0 < len(stripped_line) <= _MAX_BOILERPLATE_HEADER_LEN
            and _BOILERPLATE_HEADER_LINE_RE.match(stripped_line) is not None
        ):
            cut_offset = current_offset
            matched_header = stripped_line
            break
        current_offset += len(line)

    if cut_offset is None:
        return text.strip()

    cleaned = text[:cut_offset].strip()
    total_len = len(text)
    removed_len = total_len - len(cleaned)
    if total_len > 0 and (removed_len / total_len) > 0.5:
        logger.warning(
            "Boilerplate stripping removed >50%% of body text (%d/%d chars, %.1f%%) at header=%r",
            removed_len,
            total_len,
            (removed_len / total_len) * 100.0,
            matched_header,
        )
    return cleaned


SUMMARY_MAX_CHARS = 250
SUMMARY_ELLIPSIS = "..."
_ANY_WHITESPACE_RE = re.compile(r"\s+")
_SENTENCE_TERMINATORS = frozenset(".!?。")
_TRAILING_SEPARATORS = " \t,;:·-–—/(\"'"


def truncate_summary(text: str | None, max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """Cap a summary at `max_chars` (ellipsis included) on a sentence or word boundary.

    - Text within the limit is returned unchanged.
    - Otherwise whitespace is collapsed into a compact 2-3 line paragraph, then cut at the last
      sentence end, else the last word boundary, found in the latter 40% of the budget; a hard cut
      is the last resort (e.g. unbroken CJK runs). `SUMMARY_ELLIPSIS` is appended.
    """
    if not text:
        return ""
    if len(text) <= max_chars:
        return text

    flat = _ANY_WHITESPACE_RE.sub(" ", text).strip()
    if len(flat) <= max_chars:
        return flat

    budget = max(1, max_chars - len(SUMMARY_ELLIPSIS))
    min_keep = int(budget * 0.6)

    cut: str | None = None
    # 1. Sentence boundary: terminator followed by a space, fully inside the budget
    for idx in range(min(budget, len(flat) - 1) - 1, min_keep - 1, -1):
        if flat[idx] in _SENTENCE_TERMINATORS and flat[idx + 1] == " ":
            cut = flat[: idx + 1].rstrip(".。")
            break

    # 2. Word boundary: last space at or before the budget
    if cut is None:
        space_idx = flat.rfind(" ", min_keep, budget + 1)
        if space_idx != -1:
            cut = flat[:space_idx]

    # 3. Hard cut
    if cut is None:
        cut = flat[:budget]

    cut = cut.rstrip(_TRAILING_SEPARATORS) or flat[:budget]
    return f"{cut}{SUMMARY_ELLIPSIS}"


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


ReportKind = Literal["event", "reaction", "analysis"]

# 다주제 요약·헤드라인 모음 기사(digest) 감지 패턴 (B'-3)
_DIGEST_TITLE_RE = re.compile(
    r"(?:"
    r"이\s*시각\s*헤드라인"
    r"|주요\s*뉴스\s*모음"
    r"|오늘의\s*주요\s*뉴스"
    r"|이\s*시각\s*주요\s*뉴스"
    r"|모닝\s*브리핑"
    r"|석간\s*브리핑"
    r"|한눈에\s*보는\s*뉴스"
    r"|간추린\s*뉴스"
    r"|뉴스\s*브리핑"
    r")",
    re.IGNORECASE,
)

# 반응·논평(reaction) 및 분석·전망·정책설명(analysis) 분류 패턴 (B'-5)
_REACTION_TITLE_PATTERNS: tuple[str, ...] = (
    "규탄",
    "비난",
    "논평",
    "담화",
    "거론",
    "반발",
    "항의",
    "유감",
    "성명",
    "일축",
    "예의주시",
    "우려 표명",
    "강력 대응",
    "대응키로",
    "촉구",
    "경고장",
    "맞대응",
    "중단하라",
    "condemn",
    "denounce",
    "criticize",
    "slam",
)

_REACTION_FOREIGN_COMMENTARY_RE = re.compile(
    r"(?:^\s*(?:中|중국|러|러시아|日|일본|美|미국|유엔|UN|외교부|국무부|백악관|크렘린궁)[\s,·]|"
    r"(?:중국|러시아|일본|외교부|대변인)\s*(?:은|는|측은)?\s*.*?(?:거론|입장|밝혀|언급|주장|강조|평소))",
    re.IGNORECASE,
)

_ANALYSIS_TITLE_PATTERNS: tuple[str, ...] = (
    "전문가",
    "세미나",
    "토론회",
    "포럼",
    "분석",
    "전망",
    "가능성",
    "배경은",
    "의도는",
    "노림수",
    "하진 않아",
    "하지 않아",
    "공지하진",
    "공지하지",
    "확인된 바 없어",
    "예고했지만",
    "평가",
    "진단",
    "보고서",
    "싱크탱크",
    "해설",
)

# 제목 절 분리 패턴 (주절 vs 후행 반응·부연 절 구분, B''-3)
_TITLE_CLAUSE_SPLIT_RE = re.compile(r"(?:…|\.{2,}|‥|\s+[—–]\s+|\s+/\s+)")

_EVENT_OCCURRENCE_STRONG_RE = re.compile(
    r"(?:"
    r"발사(?!\s*에)(?:\s*포착|\s*탐지|했다|해|된|돼|\.\.\.|…|\s|$)"
    r"|시험발사(?!\s*에)"
    r"|타격\s*훈련(?!\s*에)"
    r"|사격\s*훈련(?!\s*에)"
    r"|연합\s*훈련\s*실시(?!\s*에)"
    r"|경고사격(?!\s*에)"
    r"|경고\s*사격(?!\s*에)"
    r"|침범(?!\s*에)"
    r"|살포(?!\s*에)"
    r"|부양(?!\s*에)"
    r"|교전(?!\s*에)"
    r"|포격(?!\s*에)"
    r"|공습경보\s*발령(?!\s*에)"
    r"|대피령\s*발령(?!\s*에)"
    r")"
)


def is_digest_article(title: str | None) -> bool:
    """Return True if the article title is a multi-topic headline roundup / digest (B'-3)."""
    if not title:
        return False
    return _DIGEST_TITLE_RE.search(title) is not None


def classify_report_kind(title: str | None, body: str | None = None) -> ReportKind:
    """Classify an article into 'event' (actual occurrence), 'reaction' (commentary/condemnation), or 'analysis' (B'-5, B''-3).

    Priority rules (B''-3):
    1. Hard analysis/policy-explanation patterns ('전문가', '세미나', '~하진 않아', '확인된 바 없어', '예고했지만') -> 'analysis'.
    2. Main/first clause occurrence priority:
       - Split headline at clause boundary ('…', '...', '‥', ' — ').
       - If the main/first clause contains a direct occurrence verb ('발사', '시험발사', '침범', '경고사격', '포격', etc.)
         that is NOT used as a '~에' modifier ('발사에', '시험에', etc.) and the main clause itself is not a reaction
         predicate, classify as 'event' — prioritizing the occurrence over trailing reaction quotes
         (e.g. '北, 동해상으로 탄도미사일 발사…정부 "강력 규탄"' -> 'event').
    3. If the event word is only a '~에' modifier or object of a reaction verb ('北 탄도미사일 발사에 日 "강력 항의"',
       '中, 北미사일시험에 韓美훈련 거론', '北, 미일 연합군사훈련 비난'), classify as 'reaction'.
    4. Lead sentence of body (first 160 chars) is checked when title is ambiguous.
    """
    clean_title = (title or "").strip()
    lower_title = clean_title.lower()

    clauses = [c.strip() for c in _TITLE_CLAUSE_SPLIT_RE.split(clean_title) if c.strip()]
    main_clause = clauses[0] if clauses else clean_title
    lower_main_clause = main_clause.lower()

    has_strong_occurrence = _EVENT_OCCURRENCE_STRONG_RE.search(clean_title) is not None
    hard_analysis_patterns = (
        "전문가",
        "세미나",
        "토론회",
        "포럼",
        "하진 않아",
        "하지 않아",
        "공지하진",
        "공지하지",
        "확인된 바 없어",
        "예고했지만",
        "보고서",
        "싱크탱크",
    )
    if any(pat in clean_title or pat in lower_title for pat in hard_analysis_patterns):
        return "analysis"
    if not has_strong_occurrence and any(pat in clean_title or pat in lower_title for pat in _ANALYSIS_TITLE_PATTERNS):
        return "analysis"

    # B''-3: Check whether the main/first clause directly reports an event occurrence without reaction framing in that clause
    main_clause_has_reaction = (
        any(pat in main_clause or pat in lower_main_clause for pat in _REACTION_TITLE_PATTERNS)
        or _REACTION_FOREIGN_COMMENTARY_RE.search(main_clause) is not None
    )
    main_clause_has_occurrence = (
        _EVENT_OCCURRENCE_STRONG_RE.search(main_clause) is not None
        and not main_clause_has_reaction
    )
    if main_clause_has_occurrence:
        return "event"

    # 2. Check full title for reaction / diplomatic commentary framing
    if any(pat in clean_title or pat in lower_title for pat in _REACTION_TITLE_PATTERNS):
        return "reaction"
    if _REACTION_FOREIGN_COMMENTARY_RE.search(clean_title):
        return "reaction"
    # Quotes in title where a speaker states a position ("입장", "주장", "강조", "언급", "불변") without occurrence verb
    if any(w in clean_title for w in ("입장", "불변", "주장", "비판", "지적", "성토", "압박")) and not has_strong_occurrence:
        return "reaction"

    # 3. If title has a direct occurrence verb in a secondary clause without reaction framing, return 'event'
    if has_strong_occurrence:
        return "event"

    # 4. Inspect lead sentence of body for unambiguous reaction/analysis markers when title has no strong occurrence verb
    lead = (body or "").strip()[:160]
    lower_lead = lead.lower()
    if lead:
        if any(pat in lead or pat in lower_lead for pat in ("세미나에서", "토론회에서", "분석했다", "전망했다", "관측이 나온다", "공지하진 않는")):
            return "analysis"
        if any(pat in lead or pat in lower_lead for pat in ("규탄했다", "비난했다", "담화를 통해", "논평을 내고", "유감을 표명")):
            return "reaction"

    return "event"


def evaluate_map_eligibility(
    *,
    incident_type: str,
    primary_region: str | None,
    dateline_location: str | None = None,
    location_role: str | None = None,
    report_kind: str = "event",
    is_digest: bool = False,
    eligible_types: frozenset[str] | set[str] | None = None,
    published_at: datetime | None = None,
    event_time: datetime | None = None,
    observed_at: datetime | None = None,
    max_article_age_hours: int | None = None,
    check_age_gate: bool = True,
) -> tuple[bool, str | None]:
    """Evaluate whether a normalized record/incident passes the crisis map marking gate (B-3, B'-3, B'-5, B'-6, T13).

    Gate conditions (ALL must hold):
    1. Not a multi-topic digest/headline roundup ('digest_article').
    2. Article age gate (T13):
       - Reference time: `published_at` if present, else extracted `event_time`.
       - If both are missing: returns (False, 'published_at_missing').
       - If reference time is older than observed_at - max_article_age_hours: returns (False, 'stale_article').
    3. `incident_type` is an allowed security event type (`MAP_ELIGIBLE_INCIDENT_TYPES`).
       Excludes `general_alert` and `military_talks` ('non_security_type').
    4. `report_kind == "event"`. Excludes 'reaction' and 'analysis' ('non_event_report').
    5. A valid `primary_region` was extracted from body/title after dateline stripping.
       When `incident_type` is an allowed security type and `report_kind == "event"` but `primary_region` is None,
       returns `(False, "location_unknown")` so the event cluster can be surfaced in `unlocated_events` (B'-6).
    6. (C단계) `location_role` is not 'mentioned' ('mentioned_only').
    """
    if is_digest:
        return False, "digest_article"

    if check_age_gate:
        reference_time = published_at if published_at is not None else event_time
        if reference_time is None:
            return False, "published_at_missing"

        if observed_at is not None and max_article_age_hours is not None:
            cutoff = observed_at - timedelta(hours=max_article_age_hours)
            if reference_time < cutoff:
                return False, "stale_article"

    allowed = eligible_types if eligible_types is not None else MAP_ELIGIBLE_INCIDENT_TYPES
    if incident_type not in allowed:
        return False, "non_security_type"

    if report_kind != "event":
        return False, "non_event_report"

    clean_region = (primary_region or "").strip()
    if not clean_region or clean_region in ("미지정", "unassigned", "__global_unassigned__"):
        return False, "location_unknown"

    if location_role == "mentioned":
        return False, "mentioned_only"

    return True, None


class RecordNormalizer(BaseNormalizer):
    """Deterministic, production-grade normalizer for crisis source records."""

    strip_boilerplate_sections = staticmethod(strip_boilerplate_sections)
    strip_dateline = staticmethod(strip_dateline)
    evaluate_map_eligibility = staticmethod(evaluate_map_eligibility)
    classify_report_kind = staticmethod(classify_report_kind)
    is_digest_article = staticmethod(is_digest_article)

    def __init__(
        self,
        *,
        fulltext_fetcher: Any | None = None,
        max_article_age_hours: int | None = None,
    ) -> None:
        self._fulltext_fetcher = fulltext_fetcher
        if max_article_age_hours is None:
            try:
                from war_alarm.config import get_settings

                self._max_article_age_hours = get_settings().max_article_age_hours
            except Exception:
                self._max_article_age_hours = 72
        else:
            self._max_article_age_hours = max_article_age_hours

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
        if cleaned_body:
            cleaned_body = strip_boilerplate_sections(cleaned_body)

        cleaned_title, title_dateline = strip_dateline(cleaned_title)
        cleaned_body, body_dateline = strip_dateline(cleaned_body)
        dateline_location = body_dateline or title_dateline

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

        # Summary shown on dashboards/alerts is capped at SUMMARY_MAX_CHARS; keyword and region
        # matching below still uses the full cleaned body so no crisis signal is lost.
        final_summary: str | None = truncate_summary(cleaned_body) if cleaned_body else None

        # Build composite content text for keyword & region matching
        if cleaned_body and cleaned_body != cleaned_title:
            content_text = f"{cleaned_title}\n\n{cleaned_body}"
        else:
            content_text = cleaned_title

        # Metadata & Source Reliability strictly grounded in Source configuration
        is_official = bool(getattr(source, "is_official", False)) if source else False
        source_reliability = self._resolve_reliability(source)

        # Keyword matching and incident classification
        digest_flag = is_digest_article(cleaned_title)
        if digest_flag:
            incident_type, matched_keywords = "general_alert", []
            primary_region, detected_regions = None, []
            report_kind: ReportKind = "event"
        else:
            incident_type, matched_keywords = self._classify_incident_and_keywords(content_text)
            primary_region, detected_regions = self._extract_regions(
                content_text, source=source, incident_type=incident_type
            )
            report_kind = classify_report_kind(cleaned_title, cleaned_body)

        source_id = getattr(record, "source_id", "unknown")
        url = getattr(record, "url", None)
        normalized_url = getattr(record, "normalized_url", None) or normalize_url(url)

        # A''-2: Selective public-domain full-text enrichment when region is unresolved
        if not digest_flag and self._fulltext_fetcher is not None and primary_region is None and url:
            from war_alarm.engine.rules import evaluate_record_severity, has_korea_theater_context

            sev, _, _ = evaluate_record_severity(content_text, base_incident_type=incident_type)
            kr_rel = has_korea_theater_context(content_text)
            if self._fulltext_fetcher.should_fetch(
                source_id=source_id,
                url=url,
                is_korea_relevant=kr_rel,
                severity=sev,
                primary_region=primary_region,
            ):
                fetched_body = self._fulltext_fetcher.fetch_fulltext(
                    source_id=source_id,
                    url=url,
                    normalized_url=normalized_url,
                    now=current_time,
                )
                if fetched_body:
                    clean_full = strip_boilerplate_sections(clean_and_normalize_text(fetched_body))
                    clean_full, full_dl = strip_dateline(clean_full)
                    if dateline_location is None and full_dl is not None:
                        dateline_location = full_dl
                    if clean_full:
                        content_text = f"{cleaned_title}\n\n{clean_full}"
                        if not final_summary:
                            final_summary = truncate_summary(clean_full)
                        incident_type, matched_keywords = self._classify_incident_and_keywords(content_text)
                        primary_region, detected_regions = self._extract_regions(
                            content_text, source=source, incident_type=incident_type
                        )
                        report_kind = classify_report_kind(cleaned_title, clean_full)

        # Timestamp validation & synchronization
        published_at = ensure_utc(getattr(record, "published_at", None), field_name="published_at")
        observed_at = ensure_utc(getattr(record, "observed_at", None), field_name="observed_at") or current_time
        raw_event_time = ensure_utc(getattr(record, "event_time", None), field_name="event_time")

        event_time = self._resolve_event_time(
            raw_event_time=raw_event_time,
            published_at=published_at,
            observed_at=observed_at,
        )

        map_eligible, map_exclusion_reason = evaluate_map_eligibility(
            incident_type=incident_type,
            primary_region=primary_region,
            dateline_location=dateline_location,
            report_kind=report_kind,
            is_digest=digest_flag,
            published_at=published_at,
            event_time=event_time,
            observed_at=observed_at,
            max_article_age_hours=self._max_article_age_hours,
        )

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
            dateline_location=dateline_location,
            report_kind=report_kind,
            is_digest=digest_flag,
            map_eligible=map_eligible,
            map_exclusion_reason=map_exclusion_reason,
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
        """Classify incident type and extract crisis keywords via deterministic matching (B-2).

        Enforces context-aware exclusions:
        - '발사' / '발사체' / 'rocket': only matched when paired with missile/artillery stems
          or DPRK subject context, and excluded for civilian/ROK space launches ('누리호', '위성 발사', '우주발사체').
        - DPRK reconnaissance satellite launches ('정찰위성 발사' etc.) classify as 'satellite_launch'.
        - '대피': excluded in civilian fire/earthquake/typhoon contexts unless military crisis context co-occurs.
        - '드론' / 'drone': excluded in drone show/delivery/filming contexts.
        - 'nuclear' / '방사능': excluded in civilian nuclear power plant ('원전', 'nuclear plant', 'fukushima') contexts.
        """
        lower_text = text.lower()
        matched_keywords: list[str] = []
        primary_incident_type = "general_alert"

        has_missile_weapon = any(stem in text or stem in lower_text for stem in _MISSILE_WEAPON_STEMS)
        has_dprk_subject = any(sub in text or sub in lower_text for sub in _DPRK_LAUNCH_SUBJECT_STEMS)
        has_recon_satellite = any(
            sat in text or sat in lower_text
            for sat in ("정찰위성", "군사정찰위성", "천리마-1", "만리경-1", "reconnaissance satellite", "spy satellite")
        )
        has_civilian_launch = (
            any(ex in text or ex in lower_text for ex in CIVILIAN_LAUNCH_EXCLUSION_KEYWORDS)
            or (
                ("위성 발사" in text or "우주발사체" in text or "satellite launch" in lower_text)
                and not has_recon_satellite
                and not has_dprk_subject
            )
        )
        has_civilian_disaster = any(ex in text or ex in lower_text for ex in CIVILIAN_EVACUATION_EXCLUSION_KEYWORDS)
        has_military_evac_context = any(
            m in text or m in lower_text
            for m in ("공습", "미사일", "포격", "도발", "경보", "방공호", "민방위", "적 ", "북한", "air raid", "missile", "shelling", "noncombatant")
        )
        has_civilian_drone = any(ex in text or ex in lower_text for ex in CIVILIAN_DRONE_EXCLUSION_KEYWORDS)
        has_civilian_nuclear = any(ex in text or ex in lower_text for ex in CIVILIAN_NUCLEAR_EXCLUSION_KEYWORDS)
        has_nuclear_weapon_context = any(
            w in text or w in lower_text
            for w in ("핵실험", "핵무기", "전술핵", "핵탄두", "풍계리", "화생방", "cbrn", "nuclear test", "nuclear weapon", "nuclear warhead")
        )

        for category, keywords in _CRISIS_TAXONOMY:
            category_matched = False
            for kw in keywords:
                if not (kw in text or kw.lower() in lower_text):
                    continue

                # Category-specific contextual gates (B-2)
                if category == "satellite_launch":
                    if has_civilian_launch and not has_recon_satellite:
                        continue
                elif category == "missile":
                    if kw in ("발사", "발사체", "rocket"):
                        if has_civilian_launch and not has_missile_weapon:
                            continue
                        if not (has_missile_weapon or (has_dprk_subject and not has_recon_satellite)):
                            # If it's a recon satellite launch, record '발사' keyword without flipping category to missile
                            if has_recon_satellite and kw not in matched_keywords:
                                matched_keywords.append(kw)
                            continue
                    else:
                        if has_civilian_launch and not has_missile_weapon:
                            continue
                elif category == "evacuation":
                    if kw in ("대피", "피난", "evacuation", "shelter") and has_civilian_disaster and not has_military_evac_context:
                        continue
                elif category == "nuclear_cbrn":
                    if kw in ("nuclear", "방사능") and has_civilian_nuclear and not has_nuclear_weapon_context:
                        continue
                elif category == "border_clash":
                    if kw in ("드론", "drone") and has_civilian_drone:
                        continue

                if kw not in matched_keywords:
                    matched_keywords.append(kw)
                category_matched = True

            if category_matched and primary_incident_type == "general_alert":
                primary_incident_type = category

        return primary_incident_type, matched_keywords

    @staticmethod
    def _extract_regions(
        text: str,
        source: Any | None = None,
        *,
        incident_type: str | None = None,
    ) -> tuple[str | None, list[str]]:
        """Extract geographic regions grounded in text content and source default region.

        Strips press datelines first (A'-1), employs Longest Match First, suppresses non-geographic
        homonyms / weapons / transport corridors, and prioritizes specific tactical localities over
        broad provincial umbrellas.

        When `incident_type` is a maritime projectile event (T13 보정 3), a sea-area homonym
        municipality ('동해시') is demoted below its sea area ('동해') so that articles about one
        offshore launch do not split across two canonical roots ('강원' vs '동해').
        """
        text, _ = strip_dateline(text)
        detected_regions: list[str] = []
        lower_text = text.lower()

        # 1. Identify character spans for non-geographic homonyms / weapons / corridors
        excluded_spans: list[tuple[int, int]] = []
        for rule_id, pat in _EXCLUSION_PATTERNS:
            for m in pat.finditer(text):
                excluded_spans.append((m.start(), m.end()))
                logger.debug(
                    "Region exclusion mask: raw=%r span=(%d, %d) rule=%r",
                    text[m.start() : m.end()],
                    m.start(),
                    m.end(),
                    f"exclusion:{rule_id}",
                )

        # 2. Collect all valid candidate matches with character spans
        # Tuple: (start, end, match_length, canonical_name, raw_text, rule_name, variant)
        raw_matches: list[tuple[int, int, int, str, str, str, str]] = []
        for canonical_name, matchers in _REGION_MATCHERS:
            for variant, latin_pattern in matchers:
                if latin_pattern is not None:
                    for m in latin_pattern.finditer(lower_text):
                        st, en = m.start(), m.end()
                        if not any(ex_st <= st and en <= ex_en for ex_st, ex_en in excluded_spans):
                            raw_matches.append(
                                (
                                    st,
                                    en,
                                    en - st,
                                    canonical_name,
                                    text[st:en],
                                    f"latin_word_boundary:{variant}",
                                    variant,
                                )
                            )
                else:
                    idx = 0
                    while True:
                        found = text.find(variant, idx)
                        if found == -1:
                            break
                        st, en = found, found + len(variant)
                        idx = st + 1
                        if not any(ex_st <= st and en <= ex_en for ex_st, ex_en in excluded_spans):
                            raw_matches.append(
                                (
                                    st,
                                    en,
                                    en - st,
                                    canonical_name,
                                    text[st:en],
                                    f"hangul_longest_match:{variant}",
                                    variant,
                                )
                            )

        # 3. Longest Match First: eliminate matches that are strict sub-spans of longer matches
        # (e.g., "동해" at [0:2] is subsumed by "동해시" at [0:3]; "오산" inside "오산 공군기지")
        filtered_matches: list[tuple[int, int, int, str, str, str, str]] = []
        for st, en, length, can_name, raw_sub, rule_name, variant in raw_matches:
            is_subsumed = any(
                other_st <= st and en <= other_en and (other_en - other_st) > length
                for other_st, other_en, _, _, _, _, _ in raw_matches
            )
            if not is_subsumed:
                filtered_matches.append((st, en, length, can_name, raw_sub, rule_name, variant))

        # 4. Specificity ordering:
        # Tier 0: tactical facilities / islands / frontier counties / sea areas
        # Tier 1: host municipal cities ('평택', '오산', '군산', '동두천', '왜관')
        # Tier 2: broad metropolitan/provincial umbrellas ('경기', '강원', etc.)
        def _tier(entity_name: str) -> int:
            if entity_name in _BROAD_PROVINCIAL_ENTITIES:
                return 2
            if entity_name in _HOST_MUNICIPAL_ENTITIES:
                return 1
            return 0

        matched_variants: dict[str, set[str]] = {}
        for st, en, _, can_name, raw_sub, rule_name, variant in sorted(
            filtered_matches,
            key=lambda m: (_tier(m[3]), m[0], -m[2]),
        ):
            matched_variants.setdefault(can_name, set()).add(variant)
            if can_name not in detected_regions:
                detected_regions.append(can_name)
                logger.info(
                    "Region match: raw=%r span=(%d, %d) rule=%r canonical=%r",
                    raw_sub,
                    st,
                    en,
                    rule_name,
                    can_name,
                )

        if detected_regions and incident_type in _MARITIME_PROJECTILE_TYPES:
            detected_regions = RecordNormalizer._apply_maritime_sea_area_priority(
                detected_regions,
                matched_variants,
                incident_type=incident_type,
            )

        default_region = getattr(source, "default_region", None) if source else None
        if detected_regions:
            primary_region = detected_regions[0]
        elif default_region:
            primary_region = default_region
            detected_regions.append(default_region)
            logger.info(
                "Region match: raw=%r span=(-1, -1) rule=%r canonical=%r",
                "",
                "source_default_region",
                default_region,
            )
        else:
            primary_region = None

        return primary_region, detected_regions

    @staticmethod
    def _apply_maritime_sea_area_priority(
        detected_regions: list[str],
        matched_variants: dict[str, set[str]],
        *,
        incident_type: str | None,
    ) -> list[str]:
        """Promote a sea area above its homonym municipality for maritime projectile events (T13 보정 3).

        Two deterministic corrections, both position-independent:

        1. Sea area and its homonym municipality both detected ('동해상' + '동해항')
           -> the sea area becomes the primary region.
        2. Only the municipality detected, and every matched alias is a harbour/port alias
           ('동해항', '묵호항', '묵호') -> the sea area is inserted as the primary region and the
           municipality is kept as corroborating evidence.

        An explicit administrative mention ('동해시', '동해시청') is deliberately NOT rewritten:
        the article genuinely names the municipality, and silently relocating it to the sea would
        be a worse error than leaving the two markers separate.
        """
        result = list(detected_regions)
        for municipality, sea_area in _SEA_AREA_HOMONYM_MUNICIPALITIES.items():
            if municipality not in result:
                continue

            if sea_area in result:
                if result.index(sea_area) > result.index(municipality):
                    result.remove(sea_area)
                    result.insert(0, sea_area)
                    logger.info(
                        "Maritime sea-area priority: incident_type=%r promoted=%r over=%r rule=%r",
                        incident_type,
                        sea_area,
                        municipality,
                        "sea_area_over_homonym_municipality",
                    )
                continue

            variants = matched_variants.get(municipality, set())
            maritime_aliases = _MUNICIPAL_MARITIME_ALIASES.get(municipality, frozenset())
            if variants and variants <= maritime_aliases:
                result.insert(0, sea_area)
                logger.info(
                    "Maritime sea-area priority: incident_type=%r promoted=%r over=%r "
                    "matched_aliases=%r rule=%r",
                    incident_type,
                    sea_area,
                    municipality,
                    sorted(variants),
                    "port_alias_only_resolves_to_sea_area",
                )

        return result

    @staticmethod
    def _resolve_event_time(
        *,
        raw_event_time: datetime | None,
        published_at: datetime | None,
        observed_at: datetime,
    ) -> datetime | None:
        """Resolve event occurrence timestamp with sanity bounds against future dates (T13).

        If both raw_event_time and published_at are missing, returns None so that
        observed_at is NOT conflated with actual event time.
        """
        if raw_event_time is not None:
            candidate = raw_event_time
        elif published_at is not None:
            candidate = published_at
        else:
            return None

        # Sanity check: if publication timestamp is more than 24h into the future, clamp to observed_at
        if candidate > observed_at + timedelta(hours=24):
            return observed_at
        return candidate
