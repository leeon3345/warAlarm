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
from functools import lru_cache
import html
import logging
import re
import unicodedata
from typing import Any, Literal

from war_alarm.domain.corrections import CORRECTION_KIND_ALERT_MISFIRE, CORRECTION_KIND_INCIDENT_DENIAL
from war_alarm.domain.keys import ensure_utc, normalize_url, utc_now
from war_alarm.pipeline.base import (
    BaseNormalizer,
    LocationRole,
    NormalizedIncidentCandidate,
    PermanentRecordError,
    RiskDomain,
    TheaterScope,
)

logger = logging.getLogger(__name__)

# Regular expressions for deterministic HTML and text cleaning
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HWP_DOC_DUMP_RE = re.compile(r'"documentPr"\s*:\s*\{.*?(?:-->|\Z)', re.DOTALL)
_INLINE_ALLCAPS_PROMO_RE = re.compile(
    r"(?<=[.!?\"'”’\s])\s*(?:['’‘\"“”\(\[]?[A-Z0-9][A-Z0-9'’‘\"“”\-\$\.%/]*['’‘\"“”\)\]]?[,;:]?\s+){5,}['’‘\"“”\(\[]?[A-Z0-9][A-Z0-9'’‘\"“”\-\$\.%/]*['’‘\"“”\)\]]?(?=\s+[A-Z][a-z]|\s*[\"“‘']?[A-Z][a-z]|\s*$)"
)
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
        "natural_disaster",
        "major_fire",
        "cyber_attack",
        "disease_outbreak",
        "market_shock",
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

# ---------------------------------------------------------------------------
# Abbreviated-headline support (T19 Step 3)
# ---------------------------------------------------------------------------
# Matching-only normalisation: Korean wire headlines abbreviate 北/南. The ORIGINAL text is never altered;
# only the copy handed to keyword matching is rewritten. Neighbouring ideographs (北京, 南京, 越南, ...) are protected.
_HANJA_NORTH_RE = re.compile(r"(?<![一-鿿])北(?![一-鿿])")
_HANJA_SOUTH_RE = re.compile(r"(?<![一-鿿])南(?![一-鿿])")


def normalize_for_matching(text: str | None) -> str:
    """Return a matching-only copy of ``text`` with standalone 北/南 expanded to 북한/남한."""
    if not text:
        return ""
    return _HANJA_SOUTH_RE.sub("남한", _HANJA_NORTH_RE.sub("북한", text))


# Ballistic-missile designators that headlines use instead of the generic word "미사일".
_MISSILE_DESIGNATOR_RE = re.compile(
    r"\b(?:srbm|mrbm|irbm|icbm|slbm|kn-\d{1,3})\b"
    r"|화성(?:-\d{1,2}|\d{1,2}(?:형|호))"
    r"|단거리\s*탄도탄|중거리\s*탄도탄|장거리\s*탄도탄|탄도탄"
    r"|(?<![가-힣])순항\s*미사일",
    re.IGNORECASE,
)
_MISSILE_NOUN_RE = re.compile(r"미사일|탄도|순항|방사포|\bmissile\b", re.IGNORECASE)
# 발사 + colloquial/inflected launch verbs (발사대·발사관·발사장·발사체·발사지 are NOT a launch)
_LAUNCH_VERB_RE = re.compile(r"발사(?![대관장체지])|쏴|쏘[아았]|쐈|쏜")
_LAUNCH_CLAUSE_SPLIT_RE = re.compile(r"[\n\r.!?；;,~]")
_MISSILE_LAUNCH_NON_ACTUAL_RE = re.compile(
    r"(?:\b(?:claims|claimed|warns|could|may|threatens?)\b|발사\s*(?:가능성|능력|준비|계획|임박)|(?:가능성|우려|위협)\s*(?:이|은|을)?\s*)",
    re.IGNORECASE,
)


def find_missile_launch_terms(text: str | None) -> list[str]:
    """Return missile designators/nouns that share a clause with a launch verb (matching copy is built internally).

    Used for severity calibration: ``SRBM``/``SLBM``/``단거리탄도탄``/``화성-n`` + 발사·쏴·쐈다 etc. are launch events
    even when the headline never says the literal "미사일 발사".
    """
    norm = normalize_for_matching(text)
    if not norm:
        return []
    terms: list[str] = []
    for clause in _LAUNCH_CLAUSE_SPLIT_RE.split(norm):
        if _LAUNCH_VERB_RE.search(clause) is None:
            continue
        if _MISSILE_LAUNCH_NON_ACTUAL_RE.search(clause) is not None:
            continue
        designators = [m.group(0) for m in _MISSILE_DESIGNATOR_RE.finditer(clause)]
        nouns = [m.group(0) for m in _MISSILE_NOUN_RE.finditer(clause)]
        for term in designators + nouns:
            if term not in terms:
                terms.append(term)
    # drop terms that are substrings of a longer matched term ("탄도탄" within "단거리탄도탄")
    return [t for t in terms if not any(t != other and t.lower() in other.lower() for other in terms)]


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
    "srbm",
    "mrbm",
    "irbm",
    "탄도탄",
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
        [
            "공습경보",
            "공습",
            "경계경보",
            "공습 사이렌",
            "민방위 사이렌",
            "대피 사이렌",
            "경보 사이렌",
            "air raid siren",
            "civil defense siren",
            "air raid",
        ],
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
            "srbm",
            "mrbm",
            "irbm",
            "단거리탄도탄",
            "탄도탄",
            "kn-",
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
    (
        "cyber_attack",
        [
            "랜섬웨어",
            "제로데이",
            "전산망 마비",
            "전산 마비",
            "전산마비",
            "전산망 장애",
            "시스템 마비",
            "서버 마비",
            "디도스 공격",
            "디도스",
            "사이버 공격",
            "사이버공격",
            "사이버 침해",
            "사이버침해",
            "침해사고",
            "침해 사고",
            "보안 사고",
            "보안사고",
            "해킹",
            "개인정보 유출",
            "개인정보유출",
            "정보 유출",
            "정보유출",
            "데이터 유출",
            "데이터유출",
            "고객정보 유출",
            "고객 정보 유출",
            "회원정보 유출",
            "계정 탈취",
            "암호화폐 탈취",
            "가상자산 탈취",
            "악성코드 유포",
            "악성코드 감염",
            "악성코드",
            "라자루스",
            "김수키",
            "안다리엘",
            "보안 업데이트 권고",
            "긴급 보안 권고",
            "원격 코드 실행",
            "ransomware",
            "zero-day",
            "cyberattack",
            "cyber attack",
            "cyber intrusion",
            "cybersecurity advisory",
            "bgp hijacking",
            "critical vulnerability",
            "data breach",
            "credential theft",
            "ddos",
            "lazarus",
            "kimsuky",
            "andariel",
        ],
    ),
    (
        "disease_outbreak",
        [
            "공중보건 비상",
            "신종 감염병",
            "고병원성 조류인플루엔자",
            "감염병 경보",
            "전염병 경보",
            "팬데믹 경보",
            "출입국 검역 강화",
            "콜레라 환자",
            "법정감염병",
            "감염병 유행",
            "검역 관리지역",
            "disease outbreak",
            "public health emergency",
            "pandemic alert",
            "avian influenza",
            "cholera outbreak",
            "mpox outbreak",
            "ebola outbreak",
            "pathogen threat",
        ],
    ),
    (
        "market_shock",
        [
            "긴급 유동성 스왑",
            "금융위기 경보",
            "금융시장 충격",
            "서킷브레이커 발동",
            "유가 급등",
            "호르무즈 봉쇄",
            "긴급 금리 인상",
            "긴급 통화 스왑",
            "emergency liquidity swap",
            "emergency liquidity facility",
            "market shock",
            "circuit breaker",
            "oil supply shock",
            "sovereign debt crisis",
            "systemic financial risk",
            "dollar funding squeeze",
        ],
    ),
    (
        "natural_disaster",
        [
            "대설주의보",
            "대설 주의보",
            "대설경보",
            "호우주의보",
            "호우경보",
            "태풍주의보",
            "태풍경보",
            "강풍주의보",
            "강풍 주의보",
            "강풍경보",
            "한파주의보",
            "한파 주의보",
            "한파경보",
            "건조주의보",
            "건조 주의보",
            "건조경보",
            "풍랑주의보",
            "풍랑 주의보",
            "폭염주의보",
            "폭염경보",
            "안개주의보",
            "지진 발생",
            "지진해일",
            "쓰나미",
            "산사태 경보",
            "산사태 주의보",
            "홍수경보",
            "홍수주의보",
            "긴급재난문자",
        ],
    ),
    (
        "major_fire",
        [
            "대형 화재",
            "대형화재",
            "산불 대응 1단계",
            "산불 대응 2단계",
            "산불 대응 3단계",
            "화재 대응 1단계",
            "화재 대응 2단계",
            "화재 대응 3단계",
            "산불 확산",
            "가스 폭발",
            "화학물질 유출",
            "공장 대형 화재",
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
    ("영변", ["영변 핵시설", "녕변 핵시설", "영변", "녕변", "yongbyon", "main nuclear complex"]),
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
    ("수원", ["수원시", "수원시청", "경기 수원", "수원특례시", "수원 영통", "수원 팔달", "수원 권선", "수원 장안", "suwon"]),
    ("안양", ["안양시", "안양시청", "경기 안양", "안양 만안", "안양 동안", "anyang"]),
    ("성남", ["성남시", "성남시청", "경기 성남", "성남 분당", "성남 수정", "성남 중원"]),
    ("용인", ["용인시", "용인시청", "경기 용인", "용인특례시", "용인 수지", "용인 기흥", "용인 처인"]),
    ("부천", ["부천시", "부천시청", "경기 부천", "bucheon"]),
    ("안산", ["안산시", "안산시청", "경기 안산", "안산 단원", "안산 상록"]),
    ("고양", ["고양시", "고양시청", "경기 고양", "고양특례시", "고양 일산"]),
    ("남양주", ["남양주시", "남양주시청", "경기 남양주", "남양주"]),
    ("시흥", ["시흥시", "시흥시청", "경기 시흥"]),
    ("의정부", ["의정부시", "의정부시청", "경기 의정부", "의정부"]),
    ("광명", ["광명시", "광명시청", "경기 광명"]),
    ("하남", ["하남시", "하남시청", "경기 하남"]),
    ("이천", ["이천시", "이천시청", "경기 이천"]),
    ("군포", ["군포시", "군포시청", "경기 군포"]),
    ("양주", ["양주시", "양주시청", "경기 양주"]),
    ("춘천", ["춘천시", "춘천시청", "강원 춘천", "춘천"]),
    ("원주", ["원주시", "원주시청", "강원 원주"]),
    ("강릉", ["강릉시", "강릉시청", "강원 강릉", "강릉"]),
    ("속초", ["속초시", "속초시청", "강원 속초", "속초"]),
    ("청주", ["청주시", "청주시청", "충북 청주", "청주"]),
    ("충주", ["충주시", "충주시청", "충북 충주", "충주"]),
    ("천안", ["천안시", "천안시청", "충남 천안", "천안"]),
    ("아산", ["아산시", "아산시청", "충남 아산"]),
    ("서산", ["서산시", "서산시청", "충남 서산"]),
    ("전주", ["전주시", "전주시청", "전북 전주"]),
    ("익산", ["익산시", "익산시청", "전북 익산", "익산"]),
    ("고창", ["고창군", "고창군청", "전북 고창", "고창·부안", "고창읍"]),
    ("부안", ["부안군", "부안군청", "전북 부안", "부안해경", "부안읍"]),
    ("여수", ["여수시", "여수시청", "전남 여수", "여수산단"]),
    ("순천", ["순천시", "순천시청", "전남 순천"]),
    ("목포", ["목포시", "목포시청", "전남 목포", "목포항"]),
    ("영광", ["영광군", "영광군청", "전남 영광", "한빛원전"]),
    ("포항", ["포항시", "포항시청", "경북 포항", "포항"]),
    ("경주", ["경주시", "경주시청", "경북 경주"]),
    ("구미", ["구미시", "구미시청", "경북 구미"]),
    ("경산", ["경산시", "경산시청", "경북 경산"]),
    ("안동", ["안동시", "안동시청", "경북 안동"]),
    ("의성", ["의성군", "의성군청", "경북 의성"]),
    ("창원", ["창원시", "창원시청", "경남 창원", "창원특례시", "창원"]),
    ("김해", ["김해시", "김해시청", "경남 김해", "김해공항"]),
    ("진주", ["진주시", "진주시청", "경남 진주"]),
    ("거제", ["거제시", "거제시청", "경남 거제", "거제도"]),
    ("양산", ["양산시", "양산시청", "경남 양산"]),
    ("서귀포", ["서귀포시", "서귀포시청", "제주 서귀포", "서귀포"]),

    # 3. 해역 (sea_area)
    # 해역 별칭은 '동해상/동해안'처럼 접미가 붙은 형태만 인정한다(맨 '동해'는 '동해고속도로/동해남부선' 등
    # 비지리 복합어까지 삼키므로 제외). 대신 미사일 기사에서 실제로 쓰이는 조사·수식 형태를 명시 등록한다.
    ("동해", [
        "동해상", "동해안", "동해 해역", "동해 해상", "동해 공해상", "동해 상공",
        "동해 방향", "동해 쪽", "동해로", "동해에", "동해를",
        "east sea", "sea of japan", "off its eastern coast", "off the east coast",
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
    ("경기", ["경기도", "경기 광주", "광주시청", "구리시", "안성시", "의왕시", "양평군", "여주시", "가평군", "과천시", "경기", "gyeonggi"]),
    ("인천", ["인천", "인천광역시", "incheon"]),
    ("강원", ["강원특별자치도", "강원도", "태백시", "삼척시", "홍천군", "횡성군", "영월군", "평창군", "정선군", "강원", "gangwon"]),
    ("부산", ["부산", "부산광역시", "busan", "pier 8"]),
    ("대구", ["대구", "대구광역시", "camp walker", "camp henry", "camp george", "daegu"]),
    ("광주", ["광주", "광주광역시"]),
    ("대전", ["대전", "대전광역시"]),
    ("울산", ["울산", "울산광역시"]),
    ("세종", ["세종특별자치시", "세종시", "소정리역", "소정면", "조치원", "세종"]),
    ("충북", ["충청북도", "제천시", "보은군", "옥천군", "영동군", "진천군", "괴산군", "음성군", "단양군", "충북"]),
    ("충남", ["충청남도", "보령시", "서천군", "공주시", "논산시", "당진시", "홍성군", "예산군", "태안군", "부여군", "청양군", "금산군", "충남 보령", "충남 서천", "보령", "서천", "충남"]),
    ("전북", ["전북특별자치도", "전라북도", "정읍시", "남원시", "김제시", "김제", "완주군", "무주군", "임실군", "순창군", "전북", "jeonbuk"]),
    ("전남", ["전라남도", "전남광주", "구례군", "장성군", "장성읍", "전남 장성", "나주시", "광양시", "담양군", "고흥군", "해남군", "무안군", "완도군", "진도군", "신안군", "구례", "전남"]),
    ("경북", ["경상북도", "김천시", "영주시", "영천시", "상주시", "문경시", "청송군", "영양군", "영덕군", "청도군", "고령군", "성주군", "예천군", "봉화군", "울진군", "경북", "gyeongbuk"]),
    ("경남", ["경상남도", "통영시", "사천시", "밀양시", "함안군", "창녕군", "하동군", "산청군", "함양군", "거창군", "합천군", "경남", "chinhae", "jinhae", "gyeongnam"]),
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
    # 6. 글로벌 핵심 해상 요충지·초크포인트 (Tier 2, T14-4)
    # 한반도 전술 거점이 함께 등장하면 항상 한반도 거점이 우선되며, 외교 수도 오탐을 막기 위해 해상 초크포인트만 등록한다.
    ("대만해협", ["대만해협", "대만 해협", "taiwan strait", "formosa strait"]),
    ("남중국해", ["남중국해", "south china sea"]),
    ("호르무즈 해협", ["호르무즈 해협", "호르무즈해협", "게슘섬", "strait of hormuz", "hormuz", "qeshm island", "qeshm"]),
    ("홍해", ["홍해상", "홍해 해역", "바브엘만데브", "바브엘만데브 해협", "red sea", "bab el-mandeb"]),
    ("수에즈 운하", ["수에즈 운하", "수에즈운하", "suez canal"]),
    ("말라카 해협", ["말라카 해협", "말라카해협", "strait of malacca", "malacca strait"]),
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
_CANONICAL_REGION_MATCHERS: dict[str, list[tuple[str, re.Pattern[str] | None]]] = dict(
    _REGION_MATCHERS
)

# 7. 해외 주요 국가·수도·분쟁 거점 폴백 (한반도 지역 미검출 + DPRK 주체 아님 + MAP_ELIGIBLE_INCIDENT_TYPES 전용)
_OVERSEAS_CRISIS_REGIONS: list[tuple[str, list[str]]] = [
    ("키이우", ["키이우", "키예프", "하르키우", "오데사", "크림반도", "크림대교", "우크라이나", "kyiv", "kiev", "kharkiv", "odessa", "crimea", "ukraine", "ukrainian"]),
    ("모스크바", ["모스크바", "쿠르스크", "크렘린", "러시아", "러 드론", "러 미사일", "러군", "푸틴", "moscow", "kursk", "kremlin", "russia", "russian"]),
    ("텔아비브", ["텔아비브", "가자지구", "이스라엘", "tel aviv", "gaza", "israel"]),
    ("테헤란", ["테헤란", "이란", "tehran", "iran"]),
    ("사우디아라비아", ["사우디아라비아", "사우디", "리야드", "saudi arabia", "saudi", "riyadh"]),
    ("베이루트", ["베이루트", "레바논", "헤즈볼라", "beirut", "lebanon", "hezbollah"]),
    ("다마스쿠스", ["다마스쿠스", "시리아", "damascus", "syria"]),
    ("바그다드", ["바그다드", "이라크", "baghdad", "iraq"]),
    ("카이로", ["카이로", "벵가지", "트리폴리", "리비아", "이집트", "cairo", "benghazi", "tripoli", "libya", "egypt"]),
    ("앙카라", ["앙카라", "이스탄불", "튀르키예", "터키", "ankara", "istanbul", "turkey", "turkiye"]),
    ("바르샤바", ["바르샤바", "핀란드만", "발트해", "헬싱키", "핀란드", "폴란드", "warsaw", "gulf of finland", "baltic sea", "helsinki", "finland", "poland"]),
    ("암스테르담", ["암스테르담", "헤이그", "네덜란드", "amsterdam", "hague", "netherlands", "dutch"]),
    ("로마", ["로마", "이탈리아", "rome", "italy"]),
    ("마드리드", ["마드리드", "스페인", "madrid", "spain"]),
    ("하르툼", ["하르툼", "아비에이", "수단", "khartoum", "abyei", "sudan"]),
    ("로스앤젤레스", ["로스앤젤레스", "캘리포니아", "샌디에이고", "美 la", "미국 la", "los angeles", "california", "san diego"]),
    ("홍해", ["예멘", "후티", "yemen", "houthi"]),
    ("타이베이", ["타이베이", "대만", "taipei", "taiwan"]),
    ("오키나와", ["오키나와", "okinawa"]),
    ("괌", ["괌", "guam"]),
    ("도쿄", ["도쿄", "일본", "tokyo", "japanese airspace", "yokota"]),
    ("베이징", ["베이징", "중국", "beijing", "china"]),
    (
        "워싱턴 D.C.",
        [
            "워싱턴 D.C.",
            "워싱턴dc",
            "워싱턴",
            "펜타곤",
            "백악관",
            "뉴욕",
            "미국",
            "미니트맨",
            "美 icbm",
            "美icbm",
            "washington d.c.",
            "washington, d.c.",
            "washington dc",
            "washington",
            "pentagon",
            "white house",
            "new york",
            "united states",
            "minuteman",
        ],
    ),
    ("런던", ["런던", "영국", "london", "united kingdom", "britain", "uk"]),
    ("파리", ["파리", "프랑스", "paris", "france"]),
    ("브뤼셀", ["브뤼셀", "유럽연합 집행위", "유럽연합", "벨기에", "나토", "brussels", "eu commission", "european commission", "european union", "eu", "belgium", "nato"]),
    ("베를린", ["베를린", "독일", "berlin", "germany"]),
    ("프랑크푸르트", ["프랑크푸르트", "유럽중앙은행", "유럽", "frankfurt", "ecb", "european central bank", "europe"]),
    ("제네바", ["제네바", "다보스", "스위스", "국제경제포럼", "geneva", "davos", "wef", "world economic forum"]),
    ("뉴델리", ["뉴델리", "인도", "new delhi", "india"]),
    ("캔버라", ["캔버라", "시드니", "호주", "canberra", "sydney", "australia"]),
]

_OVERSEAS_HANGUL_PATTERNS: dict[str, re.Pattern[str]] = {
    "이란": re.compile(r"(?<![\uac00-\ud7a3])이란"),
    "인도": re.compile(r"(?<![\uac00-\ud7a3])인도(?!(?:적|네시아|하|되|받|한|해))"),
    "파리": re.compile(r"(?<![\uac00-\ud7a3])파리(?=(?:$|[\s,·•]|시|정부|당국|주재|외교|에|에서|의|은|는|이|가|을|를|로|발))"),
    "일본": re.compile(r"(?<![\uac00-\ud7a3])일본(?!(?:뇌염))"),
}

_OVERSEAS_BROAD_COUNTRY_VARIANTS: frozenset[str] = frozenset(
    {
        "우크라이나",
        "ukraine",
        "ukrainian",
        "러시아",
        "russia",
        "russian",
        "러 드론",
        "러 미사일",
        "러군",
        "푸틴",
        "이스라엘",
        "israel",
        "이란",
        "iran",
        "사우디아라비아",
        "사우디",
        "saudi arabia",
        "saudi",
        "레바논",
        "lebanon",
        "시리아",
        "syria",
        "이라크",
        "iraq",
        "이집트",
        "egypt",
        "리비아",
        "libya",
        "튀르키예",
        "터키",
        "turkey",
        "turkiye",
        "폴란드",
        "poland",
        "핀란드",
        "finland",
        "네덜란드",
        "netherlands",
        "dutch",
        "이탈리아",
        "italy",
        "스페인",
        "spain",
        "수단",
        "sudan",
        "예멘",
        "yemen",
        "대만",
        "taiwan",
        "중국",
        "china",
        "미국",
        "united states",
        "미니트맨",
        "美 icbm",
        "美icbm",
        "minuteman",
        "일본",
        "영국",
        "united kingdom",
        "britain",
        "uk",
        "프랑스",
        "france",
        "벨기에",
        "belgium",
        "독일",
        "germany",
        "유럽연합",
        "eu",
        "유럽",
        "europe",
        "스위스",
        "인도",
        "india",
        "호주",
        "australia",
    }
)

# 7-B. 국내 핵심 공공·에너지·금융·통신·의료 기관 본사/거점 폴백 (지명 미기재 국내 사이버·화재·재난·감염병 기사 전용, P1-1)
_DOMESTIC_INSTITUTION_FALLBACK_REGIONS: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    # Tier 0: 지방 소재 핵심 국가기반시설·에너지·공기업·IT 데이터센터
    (0, "전남", ("한국전력공사", "한국전력", "한전kdn", "한전kps", "한전")),
    (0, "경주", ("한국수력원자력", "한수원", "월성원전")),
    (0, "성남", ("판교 데이터센터", "판교데이터센터", "네이버", "카카오")),
    (0, "대전", ("한국철도공사", "코레일", "국방과학연구소", "카이스트", "한국원자력연구원", "국가정보자원관리원")),
    (0, "청주", ("질병관리청",)),
    (0, "세종", ("정부세종청사", "기획재정부", "산업통상자원부", "국토교통부", "보건복지부", "환경부")),
    # Tier 1: 서울 소재 주요 금융·증권·통신·대학병원·규제기관 본사
    (
        1,
        "서울",
        (
            "삼성증권",
            "미래에셋증권",
            "한국투자증권",
            "nh투자증권",
            "kb증권",
            "키움증권",
            "신한은행",
            "국민은행",
            "우리은행",
            "하나은행",
            "농협은행",
            "기업은행",
            "한국은행",
            "금융감독원",
            "금감원",
            "금융위원회",
            "개인정보보호위원회",
            "개보위",
            "한국인터넷진흥원",
            "sk텔레콤",
            "lg유플러스",
            "정부서울청사",
            "서울대병원",
            "세브란스병원",
            "삼성서울병원",
            "서울아산병원",
        ),
    ),
)


# Extra bare country names that mean "the whole country" for a hub (kept out of the matchers on purpose).
_HUB_BARE_COUNTRY_ALIASES: dict[str, set[str]] = {
    "워싱턴 D.C.": {"usa", "u.s.", "u.s.a.", "us", "america", "미합중국"},
    "런던": {"great britain", "england", "잉글랜드"},
}


_HUB_STANDIN_BROAD_LOWER: frozenset[str] = frozenset(v.lower() for v in _OVERSEAS_BROAD_COUNTRY_VARIANTS)


@lru_cache(maxsize=1024)
def _hub_standin_variants(hub: str) -> frozenset[str]:
    """Lower-cased names that mean "the hub's own country/city" (pure function of the static tables)."""
    variants = {hub.lower()} | _HUB_BARE_COUNTRY_ALIASES.get(hub, set())
    for canonical, names in _OVERSEAS_CRISIS_REGIONS:
        if canonical == hub:
            variants.update(v.lower() for v in names)
    return frozenset(variants)


def overseas_hub_standin_conflict(region: str | None, event_location: str | None) -> bool:
    """True when a global hub marker is only a country-level stand-in for a place the AI named more specifically.

    The global gazetteer pins countries to one hub ("러시아" -> 모스크바, "미국" -> 워싱턴 D.C.). When the LLM reports
    the event at e.g. "러시아 캄차카반도 옐리조보", "플로리다주" or "알래스카 애투섬 인근" - places the gazetteer cannot
    ground - the hub is thousands of km off. Such a marker is kept but must be shown as unverified (T27 Step 9).
    A bare country/hub reference ("미국", "United States") or one naming the hub's own city/site is consistent.

    Memoized (T30): the answer depends only on the two strings and the static tables, and the map/country-risk paths ask
    it once per incident x source link on every request.
    """
    return _hub_standin_conflict_cached((region or "").strip(), " ".join(str(event_location or "").split()).strip().lower())


@lru_cache(maxsize=16384)
def _hub_standin_conflict_cached(hub: str, loc: str) -> bool:
    from war_alarm.domain.coordinates import GLOBAL_STRATEGIC_GAZETTEER, get_gazetteer_entry

    if not hub or not loc or hub not in GLOBAL_STRATEGIC_GAZETTEER:
        return False
    if get_gazetteer_entry(loc) is not None:
        return False
    variants = _hub_standin_variants(hub)
    if loc in variants:
        return False
    if any(v in loc for v in variants if v not in _HUB_STANDIN_BROAD_LOWER):
        return False
    return True


def _compile_overseas_matcher(variant: str) -> re.Pattern[str] | None:
    if variant in _OVERSEAS_HANGUL_PATTERNS:
        return _OVERSEAS_HANGUL_PATTERNS[variant]
    return _compile_latin_variant(variant)


_OVERSEAS_REGION_MATCHERS: list[tuple[str, list[tuple[str, re.Pattern[str] | None]]]] = [
    (canonical, [(variant, _compile_overseas_matcher(variant)) for variant in variants])
    for canonical, variants in _OVERSEAS_CRISIS_REGIONS
]
for _ov_can, _ov_matchers in _OVERSEAS_REGION_MATCHERS:
    _CANONICAL_REGION_MATCHERS.setdefault(_ov_can, []).extend(_ov_matchers)

# T30: flattened once at import so extract_overseas_region does no per-call tier/ascii bookkeeping.
# (tier, canonical, variant, compiled pattern or None, variant is ASCII)
_OVERSEAS_FLAT_MATCHERS: tuple[tuple[int, str, str, re.Pattern[str] | None, bool], ...] = tuple(
    (1 if variant in _OVERSEAS_BROAD_COUNTRY_VARIANTS else 0, canonical, variant, pat, variant.isascii())
    for canonical, matchers in _OVERSEAS_REGION_MATCHERS
    for variant, pat in matchers
)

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
        # 글로벌 핵심 해상 요충지 (Tier 2: 한반도 거점보다 항상 후순위)
        "대만해협",
        "남중국해",
        "호르무즈 해협",
        "홍해",
        "수에즈 운하",
        "말라카 해협",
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
    (
        "homonym_daejeon_compound",
        re.compile(r"휴대전화\w*|대전(?:환|제|략|투|쟁|차|료|격)|(?:세계|1차|2차|제1차|제2차)\s*대전"),
    ),
    (
        "homonym_haeju_verb",
        re.compile(
            r"[가-힣]+해주(?:고|며|면|기|시|길|는|니|던|라|세|소|자|지|네|요|다|ㅂ니다|었|였|겠|ㄴ|ㄹ|ㅁ)?"
            r"|해주(?:고|며|면|기|시|길|는|니|던|라|세|소|자|지|네|요|다|었|였|겠|선|셔서|신|실|십|주)"
        ),
    ),
    (
        "homonym_gaeseong_noun",
        re.compile(r"개성\s*(?:있|넘치|만점|있는|을\s*살|이\s*넘)"),
    ),
    (
        "homonym_icheon_number",
        re.compile(r"이천\s*(?:만|억|조|년|원|명|개|여|척|대|건)"),
    ),
    (
        "homonym_yeonggwang_honor",
        re.compile(r"영광(?:스럽|스러|스러운|을\s*안|을\s*차지|이다|입니다)|가문의\s*영광"),
    ),
    (
        "homonym_gyeongju_effort",
        re.compile(r"(?:노력|심혈|총력|전력)을\s*경주"),
    ),
    (
        "homonym_jinju_pearl_harbor",
        re.compile(r"진주만"),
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


# ---------------------------------------------------------------------------
# Display-noise scrubbing (T19 Step 2): RSS copyright/redistribution notices, app-download promos,
# escaped-markdown residue and KISA-style bullet markers.
#
# SINGLE SOURCE OF TRUTH: these rules are applied at ingest (strip_boilerplate_sections), at render time
# for rows stored before this fix (Jinja filter) and in the dashboard JavaScript (the rules are injected
# as JSON). Therefore every pattern must be valid in BOTH Python `re` and JavaScript `RegExp` (no inline
# flags, no named groups, no variable-width lookbehind) and every replacement must be a literal string.
# Each rule is (pattern, replacement, required_literal_or_empty); a rule with a non-empty third element
# only runs when that literal occurs in the ORIGINAL text.
# ---------------------------------------------------------------------------
DISPLAY_NOISE_RULES: tuple[tuple[str, str, str], ...] = (
    # "ⓒ SBS & SBS i / RSS 피드는 개인 리더 이용 목적으로 허용 되어 있습니다. 피드를 이용한 ... 금지 되어 있습니다."
    (
        r"(?:[©ⓒ]\s*[^/\n.]{1,30}/\s*)?RSS\s*피드는\s*개인\s*리더[^.。\n]*[.。](?:\s*피드를\s*이용한[^.。\n]*[.。])?",
        "",
        "",
    ),
    # "▶ SBS 뉴스 앱 다운로드", "▶ 뉴스에 지식을 담다 - 스브스프리미엄 앱 다운로드"
    (r"[▶▷]\s*[^▶▷\n]{0,40}앱\s*다운로드", "", ""),
    # "ⓒ SBS & SBS i : 무단복제 및 재배포 금지", "ⓒ 동아일보 무단 전재 및 재배포 금지"
    (r"[©ⓒ]\s*[^:：\n]{1,40}?[:：]?\s*무단\s*(?:전재|복제)\s*(?:및|,|·)?\s*(?:재?배포\s*)?금지\s*(?:되어\s*있습니다)?\.?", "", ""),
    (r"무단\s*(?:전재|복제)\s*(?:및|,|·)?\s*(?:재?배포\s*)?금지", "", ""),
    # "'SBS '를 정확히 밝혀주시기 바랍니다.", "저작권은 SBS에 있습니다."
    (r"(?:['‘][^'’\n]{0,20})?['’]?\s*를\s*정확히\s*밝혀주시기\s*바랍니다\.?", "", ""),
    (r"저작권은\s*[가-힣A-Za-z&\s]{1,20}에\s*있습니다\.?", "", ""),
    # Escaped markdown punctuation -> literal characters
    (r"\\\[", "[", ""),
    (r"\\\]", "]", ""),
    (r"\\\(", "(", ""),
    (r"\\\)", ")", ""),
    # Footnote markers such as [1], [2](3)
    (r"\[\d{1,2}\](?:\(\d{1,2}\))?", "", ""),
    # KISA security-notice outline: "□ 개요 o 항목 o 항목 □ 설명 o ..."
    (r"□\s*", "", "□"),
    (r"(?:^|(?<=\s))[oO○ㅇ]\s+(?=[가-힣A-Za-z0-9\[(])", "· ", "□"),
    # Leftover runs of blanks
    (r"[ \t]{2,}", " ", ""),
)
_DISPLAY_NOISE_COMPILED: tuple[tuple[re.Pattern[str], str, str], ...] = tuple(
    (re.compile(pattern), repl, required) for pattern, repl, required in DISPLAY_NOISE_RULES
)


def scrub_display_noise(text: str | None) -> str:
    """Remove copyright/redistribution notices, app promos and markdown/bullet residue from article text.

    Idempotent and conservative: only fixed, source-specific phrases and escaped punctuation are touched.
    """
    if not text:
        return ""
    cleaned = text
    for pattern, replacement, required in _DISPLAY_NOISE_COMPILED:
        # `required` is evaluated against the ORIGINAL text so an earlier rule (which may delete the
        # marker itself) cannot disable the later rules that depend on it.
        if required and required not in text:
            continue
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned.strip()


def strip_boilerplate_sections(text: str | None) -> str:
    """Strip out-of-body boilerplate (e.g. [관련기사], [많이 본 뉴스]) from article body.

    Only treats standalone short lines wrapped in brackets/symbols as boilerplate section headers,
    preventing accidental truncation of normal body sentences mentioning '관련 기사' or '주요 뉴스'.
    Emits a warning log if more than 50% of the original body length is removed.
    """
    if not text:
        return ""

    text = scrub_display_noise(text)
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

    # 2. Strip HTML comments, HWP document JSON dumps, and remaining tags
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _HWP_DOC_DUMP_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)

    # 3. Unescape HTML entities
    text = html.unescape(text)
    text = _HWP_DOC_DUMP_RE.sub(" ", text)
    text = _INLINE_ALLCAPS_PROMO_RE.sub(" ", text)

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


ReportKind = Literal["event", "reaction", "analysis", "other", "correction"]

HARD_MAP_EXCLUSION_REASONS: frozenset[str] = frozenset(
    {
        "stale_article",
        "published_at_missing",
        "historical_event",
        "non_security_lifestyle",
        "mentioned_only",
        "ai_excluded_historical",
        "ai_excluded_non_risk",
    }
)

_HISTORICAL_PHRASES_KO: tuple[str, ...] = (
    "유해 발굴",
    "유해발굴",
    "유해 송환",
    "유해 봉환",
    "전사자 유해",
    "전사자 신원",
    "미군 유해",
    "국군 유해",
    "유해 발견",
    "유해가 발견",
    "납북 인정",
    "전후 납북",
    "참전용사",
    "참전 용사",
    "추모식",
    "추모제",
    "추도식",
    "위령제",
    "합동분향소",
    "현충일",
)

_HISTORICAL_PHRASES_EN: tuple[str, ...] = (
    "accounted for from korean war",
    "accounted for from the korean war",
    "accounted for from world war",
    "soldier accounted for",
    "airman accounted for",
    "marine accounted for",
    "sailor accounted for",
    "defense pow/mia",
    "pow/mia",
    "dpaa",
    "human remains",
    "remains identified",
    "remains recovered",
    "remains exhumed",
    "exhumed in project",
    "missing from the korean war",
    "killed during the korean war",
    "killed in the korean war",
    "korean war vet",
    "korean war veteran",
    "world war ii veteran",
    "wwii veteran",
    "repatriation of remains",
    "buried with full military honors",
    "memorial ceremony",
    "memorial service",
    "uss arizona",
)

_HISTORICAL_YEARS_AGO_KO_RE = re.compile(
    r"(?:[2-9]\d|1\d\d)\s*여?\s*년\s*(?:전|만에)[^\n]{0,60}(?:전사|숨진|죽은|사망|실종|유해|발견|납북|신원)"
)
_HISTORICAL_YEARS_AGO_EN_RE = re.compile(
    r"(?:"
    r"\b(?:[2-9]\d|1\d\d)\s+years?\s+(?:ago|later|after)[^\n]{0,80}(?:killed|died|missing|remains|korean war|world war|veteran|vet)\b"
    r"|"
    r"\b(?:remains|killed|died|missing|accounted\s+for)[^\n]{0,80}\b(?:[2-9]\d|1\d\d)\s+years?\s+(?:ago|later)\b"
    r")",
    re.IGNORECASE,
)
_HISTORICAL_WAR_REMAINS_RE = re.compile(
    r"(?:"
    r"(?:6[·\.]25|한국\s*전쟁|195[0-3]년?|194[0-5]년?|\bkorean\s+war\b|\bworld\s+war\b|\bwwii\b)"
    r".{0,250}"
    r"(?:유해|발굴|송환|봉환|전사자|참전|추모|신원\s*확인|신원이\s*확인|\bremains\b|\baccounted\s+for\b|\bexhumed\b|\bveteran\b|\bmemorial\b|\bburial\b)"
    r"|"
    r"(?:유해|발굴|송환|봉환|전사자|참전|추모|신원\s*확인|신원이\s*확인|\bremains\b|\baccounted\s+for\b|\bexhumed\b|\bveteran\b|\bmemorial\b|\bburial\b)"
    r".{0,250}"
    r"(?:6[·\.]25|한국\s*전쟁|195[0-3]년?|194[0-5]년?|\bkorean\s+war\b|\bworld\s+war\b|\bwwii\b)"
    r")",
    re.IGNORECASE | re.DOTALL,
)

_LIVE_TITLE_BREAK_GUARD_RE = re.compile(
    r"(?:"
    r"(?:탄도미사일|순항미사일|미사일|발사체)\s*(?:을|를)?\s*발사(?!\s*에)"
    r"|시험발사(?!\s*에)"
    r"|공습경보\s*발령(?!\s*에)"
    r"|대피령\s*발령(?!\s*에)"
    r"|경고사격(?!\s*에)"
    r"|경고\s*사격(?!\s*에)"
    r"|(?:mdl|군사분계선|nll|북방한계선|영공|영해)\s*침범(?!\s*에)"
    r"|\b(?:ballistic\s+missile\s+launch|fires?\s+(?:ballistic|cruise)?\s*missile|launches?\s+(?:ballistic|cruise)?\s*missile|fpcon\s+(?:charlie|delta)|air\s+raid\s+siren)\b"
    r")",
    re.IGNORECASE,
)

_LIVE_ACTIVE_DISASTER_TITLE_GUARD_RE = re.compile(
    r"(?:"
    r"(?:화재|산불)\s*대응\s*[123]단계"
    r"|대응\s*[123]단계\s*(?:발령|격상)"
    r"|진화\s*(?:작업|중\b)"
    r"|불길\s*(?:번져|확산|치솟)"
    r"|긴급\s*대피|주민\s*대피"
    r"|(?:2차|추가)\s*폭발"
    r"|지진\s*발생"
    r"|(?:태풍|호우|대설|폭염|한파|강풍|산사태|지진해일|쓰나미)\s*경보"
    r")",
    re.IGNORECASE,
)

_POST_INCIDENT_LEGAL_TITLE_KO_RE = re.compile(
    r"(?:"
    r"(?:^|[^가-힣])(?:불구속|구속|무더기|일괄|추가|약식|집단)?\s*기소(?:\s|했|하|되|된|돼|로|까지|에|…|\.|,|·|\"|'|$)"
    r"|재판(?:에\s*넘겨|행)|첫\s*공판|결심\s*공판|선고\s*공판|항소심|상고심|파기환송|대법원\s*확정"
    r"|(?:19|20)\d{2}\s*년[^\n]{0,60}?(?:[1-3]심|항소심|상고심|선고|판결)"
    r"|[1-3]심\s*(?:선고|판결|재판|에서|서)"
    r"|(?:징역\s*\d+|금고\s*\d+|벌금\s*\d+|실형|집행유예|무죄|유죄)[^\n]{0,16}(?:선고|확정|구형|판결)"
    r"|검찰[^\n]{0,16}(?:징역|벌금|금고|법정\s*최고형)[^\n]{0,8}구형"
    r"|구속영장\s*(?:청구|신청|발부|기각|심사)|영장\s*실질심사"
    r"|(?:검찰|불구속|구속)\s*송치|혐의로\s*(?:입건|송치|기소|구속)"
    r"|(?:숨지게\s*한|살해한|폭행한|사기\s*친|도주한|체포된)\s*(?:\d+\s*대|[가-힣]+)\s*구속(?:\s|$)"
    r"|(?:합동\s*감식|현장\s*감식)\s*(?:착수|실시|완료|결과)"
    r"|(?:수사|사고\s*조사)\s*결과\s*(?:발표|브리핑)"
    r"|원인\s*규명\s*청문회|국정조사|(?:손해배상|몰수|추징|환수|구상권)\s*(?:소송|청구|판결)"
    r")"
)

_POST_INCIDENT_LEGAL_LEAD_KO_RE = re.compile(
    r"(?:"
    r"재판에\s*넘겨|불구속\s*기소|구속\s*기소|기소됐다|기소했다"
    r"|(?:징역|금고|실형|집행유예)\s*(?:\d+\s*년|\d+\s*개월)?[^\n]{0,12}(?:을|를)?\s*선고(?:받|했)"
    r"|구속영장을\s*(?:청구|신청|발부)|검찰에\s*(?:구속\s*|불구속\s*)?송치"
    r"|(?:합동\s*감식|수사\s*결과)\s*(?:를|을)?\s*(?:발표|진행|마쳤)"
    r"|(?:일당은|피의자는|범인은)\s*(?:지난달|지난해|작년|최근)\s*(?:이렇게\s*)?(?:붙잡혔다|검거됐다|체포됐다)"
    r")"
)

_POST_INCIDENT_LEGAL_EN_RE = re.compile(
    r"\b(?:"
    r"indicted|indictment|arraigned|sentenced\s+to|stands?\s+trial|on\s+trial"
    r"|pleads?\s+(?:guilty|not\s+guilty)|convicted\s+of|acquitted\s+of"
    r"|lawsuit\s+over|sued\s+over|investigation\s+findings|probe\s+concludes"
    r")\b",
    re.IGNORECASE,
)

_POST_INCIDENT_MEMORIAL_ANNIVERSARY_KO_RE = re.compile(
    r"(?:^|[^가-힣\d])(?:\d+|첫)\s*주기(?:\s|추모|맞아|행|$)"
    r"|(?:지난|작년|올해|지난해)\s*\d*월[^\n]{0,20}(?:발생한|일어난|터진)[^\n]{0,36}(?:참사|화재|폭발|붕괴|사고)[^\n]{0,36}(?:기소|재판|선고|수사|감식|조사|유족|보상|추모|대책)"
)

_TITLE_ACTIVE_CRISIS_RE = re.compile(
    r"(?:미사일|발사체|탄도|순항|방사포|포격|교전|공습|경계경보|대피령|핵실험|정찰위성|오물풍선|쓰레기풍선|침범|경고사격|드론|무인기|화생방|잠수함|사이버|해킹|전염병)"
    r"|\b(?:missile|artillery|shelling|air\s*raid|evacuation|nuclear\s*test|fpcon|drone|border\s*clash|live\s*fire|ballistic|icbm|slbm|cyber|hacking)\b",
    re.IGNORECASE,
)

_LIFESTYLE_KEYWORDS_KO: tuple[str, ...] = (
    "스키장",
    "스키",
    "마식령",
    "관광지구",
    "리조트",
    "해수욕장",
    "워터파크",
    "역도",
    "세계신기록",
    "금메달",
    "은메달",
    "동메달",
    "올림픽",
    "아시안게임",
    "선수권",
    "콘서트",
    "결혼",
    "출산",
    "패션",
    "옷차림",
    "명품",
    "기념사진",
    "살림집",
    "온실농장",
    "양식장",
    "휴양",
    "맥컬리 컬킨",
    "할리우드",
    "나 홀로 집에",
    "박스오피스",
    "음원 차트",
    "빌보드",
    "팬미팅",
    "레드카펫",
    "화보",
    "프로야구",
    "프로축구",
    "프로농구",
    "프로배구",
    "프리미어리그",
    "챔피언스리그",
    "견본주택",
    "모델하우스",
    "아파트 분양",
    "청약 경쟁률",
)

_LIFESTYLE_EN_RE = re.compile(
    r"\b(?:skiing|ski\s+resort|ski|holiday\s+meal|comedian|weightlifting|gold\s+medal|olympic|theme\s+park|water\s+park|fashion|wedding|macaulay\s+culkin|hollywood|box\s+office|red\s+carpet|billboard)\b",
    re.IGNORECASE,
)

# 정치·스포츠·연예·유통·일상 비유적 표현 마스킹 정규식 (T18 Step 1)
_FIGURATIVE_CRISIS_METAPHOR_RE = re.compile(
    r"(?:"
    r"(?:저가|할인|물량|중국산|알리|테무|쉬인|c커머스|이커머스|유통가|쇼핑|초저가|보따리|한파|폭염|황사|미세먼지|꽃가루|모기|러브버그|해충|벌레)\s*공습"
    r"|공습(?:에\s*나선\s*(?:중국|유통|이커머스)|하는\s*(?:중국산|알리|테무))"
    r"|미사일\s*(?:슈팅|슛|타구|강속구|서브|패스|홈런)"
    r"|로켓\s*(?:배송|출발|성장|펀치)"
    r"|(?:인기|웃음|시청률|감성|매력|케미|반응|분노|눈물|환호|관심)\s*폭발"
    r"|(?:핵폭탄급|폭탄)\s*(?:발언|선언|세일|할인|폭탄주|선물)"
    r"|(?:세금|요금|난방비|전기료|건보료|관세|과징금|정치권|여야)\s*(?:폭탄|포격)"
    r"|(?:물가|집값|전셋값|밥상\s*물가|장바구니\s*물가|사과값|채소값)\s*(?:폭등|급등)"
    r"|(?:조세|세금)\s*피난처|\btax\s+shelter\b|\banimal\s+shelter\b|\bhomeless\s+shelter\b|(?:무더위|한파)\s*쉼터"
    r"|(?:잠수함\s*투수|언더핸드\s*잠수함|관광\s*잠수함|잠수함\s*특허)"
    r"|(?:[0-9일이삼사오육칠팔구십~∼\-/·,\s]+|몇|매|이|내|다음|지난|금|명|작|금년|내년|올해|작년|초|중|말)\s*월\s*경"
    r"|월경(?:통|주기|불순|전\s*증후군|컵|용품|빈곤|휴가)"
    r"|(?:시장|점유율|자본|빗물|수분|누수)\s*침투"
    r"|(?:라이프\s*해킹|뇌\s*해킹)"
    r"|(?:순찰차|구급차|소방차|싸이카|경찰\s*오토바이)\s*사이렌"
    r"|\b(?:"
    r"nuclear\s+option"
    r"|nuclear\s+family"
    r"|nuclear\s+medicine"
    r"|nuclear\s+arms\s+(?:reductions?|control|negotiations?)"
    r"|nuclear\s+harm\s+reduction"
    r"|reducing\s+nuclear\s+proliferation"
    r"|nuclear\s+(?:non-?)?proliferation"
    r"|nuclear-(?:weapon\s+states?|armed\s+(?:nations?|states?|countr(?:y|ies)))"
    r"|rival\s+nuclear\s+powers?"
    r"|(?:reduction\s+of|surrender\s+their|obtaining|cannot\s+have\s+a|have\s+the|dismantle\s+(?:its|north\s+korea['’]s))\s+nuclear\s+weapons?"
    r"|a\s+nuclear\s+war\s+cannot\s+be\s+won"
    r"|(?:ballistic|cruise)\s+missile\s+programs?"
    r"|air\s+defense\s+artillery\s+(?:regiment|brigade|battalion|command|battery)"
    r"|(?:air\s+and\s+)?missile\s+defense\s+(?:battle\s+command\s+system|system|systems|agency|command|element)"
    r")\b"
    r")",
    re.IGNORECASE,
)

# 정치·군사기밀·입시·연예 유출 제외 정규식 (사이버 침해/개인정보 유출과 구분, T18 Step 1)
_NON_CYBER_LEAK_EXCLUSION_RE = re.compile(
    r"(?:"
    r"(?:군사\s*기밀|군사기밀|국가\s*기밀|국가기밀|외교\s*기밀|기밀|영업\s*비밀|영업비밀|핵심\s*기술|산업\s*기술"
    r"|공천\s*문건|당원\s*명부|문건|명단|녹취록?|내부\s*문건|수사\s*기밀|수사\s*정보|압수수색\s*정보"
    r"|출제\s*문제|시험\s*문제|시험문제|시험지|답안지|모의고사|수능\s*문제|내신\s*문제"
    r"|스포일러|대본|신곡|음원|화보)\s*(?:유출|누출)"
    r")",
    re.IGNORECASE,
)

_CYBER_TECHNICAL_BREACH_CUE_RE = re.compile(
    r"(?:"
    r"해킹|해커|사이버|랜섬웨어|악성코드|디도스|ddos|전산망|전산\s*마비|시스템\s*마비|서버|내부망|네트워크"
    r"|계정\s*탈취|암호화폐\s*탈취|가상자산\s*탈취|개인정보|개보위|개인정보보호위|고객\s*정보|고객정보|회원\s*정보|회원정보"
    r"|침해\s*사고|침해사고|보안\s*사고|보안사고|제로데이|다크웹|라자루스|김수키|안다리엘|kisa|인터넷진흥원"
    r"|\b(?:cyber|cyberattack|hack|hacked|hacker|ransomware|malware|data\s+breach|zero-day|lazarus|kimsuky|andariel|phishing|credential\s+theft)\b"
    r")",
    re.IGNORECASE,
)


# Hangul word-boundary guard (T27 Step 8). Crisis keywords are matched as substrings, so a keyword can appear
# *across* a word boundary of two unrelated words: "불교|전통" and "학교|전담" both contain "교전" (engagement), and
# "개발|사업" contains "발사" (launch). Only compounds whose first word is a closed, unambiguous noun ending are listed:
# religion/school/diplomacy nouns ending in "교" followed by "전", and "개발" followed by "사". Genuine military
# compounds ("남북교전", "국지교전", "상호교전", "군사교전", "시험발사") never start with these nouns.
# A space is inserted at the boundary instead of deleting text, so other keywords in the same word ("종교|전쟁") still match.
_ACCIDENTAL_COMPOUND_BOUNDARIES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(불교|기독교|천주교|가톨릭교|개신교|유교|힌두교|이슬람교|종교|학교|외교|포교|수교)(전)"),
        r"\1 \2",
    ),
    (re.compile(r"(개발)(사)"), r"\1 \2"),
)


def split_accidental_compounds(text: str | None) -> str:
    """Insert a space where a crisis keyword would otherwise match across two unrelated Hangul words."""
    if not text:
        return ""
    for pattern, replacement in _ACCIDENTAL_COMPOUND_BOUNDARIES:
        text = pattern.sub(replacement, text)
    return text


def strip_figurative_crisis_metaphors(text: str | None) -> str:
    """Mask figurative metaphors and split accidental keyword substrings so they do not trigger security rules."""
    if not text:
        return ""
    return split_accidental_compounds(_FIGURATIVE_CRISIS_METAPHOR_RE.sub(" ", text))

_SENTENCE_SPLIT_RE = re.compile(r"[.\n!?。]+")
_NON_EVENT_BACKGROUND_SENTENCE_RE = re.compile(
    r"(?:"
    r"(?:올여름|지난여름|지난해|작년|지난달|과거|당시|예년|\d+\s*년\s*전|\d+\s*개월\s*전)[^.\n]{0,120}(?:사례|지원한|붙잡혔다|검거됐다|적발됐다|공유했다|일당은)"
    r"|(?:직무\s*교육|역량\s*강화\s*교육|교육\s*과정\s*운영|특별성과\s*포상|포상금을?\s*수여|체납자\s*명단|대책회의를?\s*개최|대응태세를?\s*(?:최종\s*|면밀히\s*)?점검|부정행위를?\s*예방|\(TEST\s+ALERT\))"
    r"|(?:주민대피\s*지원|주민대피지원단)[^.\n]{0,80}(?:조직이다|확대)"
    r")",
    re.IGNORECASE,
)

_SENTENCE_EVAC_PREDICATE_RE = re.compile(
    r"(?:"
    r"대피령|긴급\s*대피|주민\s*대피|대피\s*(?:명령|발령|지시|안내|방송|권고|중|소로)|대피하라고|대피할\s*것을|대피가\s*진행|대피시켰|대피했|방공호"
    r"|공습|미사일|포격|화재|산불|지진|쓰나미|홍수|태풍|폭발|유출"
    r"|\b(?:evacuation\s+order|ordered\s+to\s+evacuate|mandatory\s+evacuation|evacuated|evacuating|shelter\s+in\s+place|took\s+shelter|air\s+raid|missile|fire|earthquake|flood|chemical|training|drill|readiness)\b"
    r")",
    re.IGNORECASE,
)

_SENTENCE_DRONE_SUB_MIL_PREDICATE_RE = re.compile(
    r"(?:"
    r"침범|침투|피격|공격|타격|격추|포착|출몰|도발|발견|추락|폭발|교전|탐지|비행|살포|위협|사격|요격|공습|전투|군함|초계함|유조선|화물선|선박|기지|영공|군사|북한|북\b|러시아|러\b|우크라|이란|후티|해군|공군|합참|핵잠|핵추진|잠수정|투입"
    r"|\b(?:strike|strikes|struck|attack|attacks|attacked|hit|hits|shot\s+down|intercepted|incursion|launched|sank|targeted|warship|ship|vessel|vessels|military|airspace|naval|combat|weapon|armed|threat|kill|killed|deadly|destroy|destroyed|deployment|crucible|border|marines|army|navy|air\s+force)\b"
    r")",
    re.IGNORECASE,
)

_SENTENCE_BORDER_CROSSING_CUE_RE = re.compile(
    r"(?:북한|북한군|어선|중국\s*어선|경비정|순시선|귀순|탈북|군사분계선|mdl|nll|북방한계선|국경|침범|무단|불법|도발|영공|영해)",
    re.IGNORECASE,
)


def _filter_active_crisis_sentences(sanitized_text: str) -> tuple[str, list[str], str]:
    """Split text into (title_line, active_sentences, filtered_active_text) discarding background/admin body sentences."""
    first_line, _, rest_body = sanitized_text.partition("\n")
    title_line = first_line.strip()
    raw_body_sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(rest_body) if s.strip()]
    active_body_sents = [
        s for s in raw_body_sents if _NON_EVENT_BACKGROUND_SENTENCE_RE.search(s) is None
    ]
    all_active_sents = ([title_line] if title_line else []) + active_body_sents
    filtered_text = "\n".join(all_active_sents) if all_active_sents else sanitized_text
    return title_line, all_active_sents, filtered_text


def _sentence_supports_polysemous_keyword(
    kw: str,
    category: str,
    title_line: str,
    active_sentences: list[str],
) -> bool:
    """Verify intra-sentence [keyword + crisis predicate] co-occurrence for polysemous words."""
    kw_lower = kw.lower()

    def _in_sent(s: str) -> bool:
        if kw.isascii():
            return re.search(rf"\b{re.escape(kw_lower)}\b", s.lower()) is not None
        return kw in s or kw_lower in s.lower()

    matching_sents = [s for s in active_sentences if _in_sent(s)]
    if not matching_sents:
        return False

    if category == "evacuation" and kw in ("대피", "피난", "evacuation", "shelter"):
        if title_line and _in_sent(title_line):
            return True
        return any(_SENTENCE_EVAC_PREDICATE_RE.search(s) is not None for s in matching_sents)

    if category == "border_clash" and kw in ("드론", "무인기", "잠수함", "drone"):
        return any(_SENTENCE_DRONE_SUB_MIL_PREDICATE_RE.search(s) is not None for s in matching_sents)

    if category == "border_clash" and kw in ("월경", "월선"):
        return any(_SENTENCE_BORDER_CROSSING_CUE_RE.search(s) is not None for s in matching_sents)

    return True
_TARGET_DIRECTION_RE = re.compile(
    r"(?:방향|향해|상으로|쪽으로|\btoward\b|\btowards\b|\btargeting\b)",
    re.IGNORECASE,
)
_ACTIVE_LOCATION_OCCURRENCE_RE = re.compile(
    r"(?:발사|시험발사|포격|침범|교전|경고사격|경고\s*사격|공습|대피|낙하|발령|훈련|연습|부양|살포|교란|탐지|포착|폭발물|지뢰|수색)"
    r"|\b(?:launch|launched|fires?|fired|firing|shelling|artillery|incursion|clash|evacuation|air\s*raid|exercise|drill|strike|jamming|fpcon|order\s+issued)\b",
    re.IGNORECASE,
)
_BACKGROUND_MENTION_RE = re.compile(
    r"(?:앞서|과거|지난해|지난달|작년|당시|세미나|토론회|포럼|회담|기자회견|브리핑|방문|관광|전시|기념)"
    r"|\b(?:previously|earlier\s+this\s+year|last\s+year|last\s+month|during\s+a\s+visit|press\s+conference|briefing|summit|seminar|forum)\b",
    re.IGNORECASE,
)
_VENUE_CONFERENCE_NOUN_RE = re.compile(
    r"(?:세미나|토론회|포럼|회담|기자회견|브리핑|전시|기념식|행사|seminar|forum|summit|briefing|press\s+conference)",
    re.IGNORECASE,
)
_PAST_FRAME_RE = re.compile(
    r"(?:앞서|과거|지난해|지난달|작년|당시|\bpreviously\b|\bearlier\s+this\s+year\b|\blast\s+year\b|\blast\s+month\b|\bduring\s+a\s+visit\b)",
    re.IGNORECASE,
)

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
    "warns putin could",
    "could strike before",
    "sparks 'serious concern'",
    "sparks serious concern",
)

_HEADLINE_CLEARANCE_OR_DISPLAY_OTHER_RE = re.compile(
    r"(?:"
    r"재난문자\s*오류|경보\s*오류|오경보|오발령|사이렌\s*오작동"
    r"|(?:주의보|경보|특보|대피령)\s*(?:전면\s*|모두\s*)?해제(?!\s*(?:됐지만|되었으나|됐으나|전까지|이전까지|여부|미정|보류))"
    r"|미사일\s*발사대['’”\"]?\s*(?:과시|공개)"
    r")",
    re.IGNORECASE,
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


# ---------------------------------------------------------------------------
# Correction / false-alarm reports (T19 Step 4)
# ---------------------------------------------------------------------------
# A report whose headline/lead says the earlier alert was wrong ("오발령", "재난문자 오류", "정정", "오보", ...)
# AND that talks about an alert channel (경보/재난문자/사이렌/대피/공습 ...) is a CORRECTION of an earlier event,
# not a new event. Negations ("오류가 아니라 실제 상황") are never corrections.
_CORRECTION_CUE_RE = re.compile(
    r"(?:오발령|오류로\s*발송|잘못\s*발송|잘못\s*발령|잘못\s*보낸|잘못\s*보내|오발송|정정|오보|사실무근|해프닝|사실과\s*다르|오인\s*경보"
    r"|(?:재난\s*)?문자\s*(?:오류|혼선|오발송)|경보\s*(?:오류|오작동|혼선)|사이렌\s*(?:오류|오작동)|시스템\s*오류"
    r"|['‘\"]오류['’\"])"
)
# Alert-channel context (T24): wording that points at the alert channel itself. The generic "문자 발송" (any text message sent)
# was removed: election/advertising/notice texts are "문자 발송" too and must not read as an alert context.
_CORRECTION_ALERT_CONTEXT_RE = re.compile(
    r"(?:경보|재난\s*문자|긴급\s*재난|긴급\s*문자|위급\s*문자|사이렌|대피|공습|민방위|안전\s*안내\s*문자"
    r"|문자\s*(?:오류|혼선|오발송))"
)
# Context words that name the alert channel unambiguously. "문자 오류/혼선/오발송" alone is NOT in this set: it is
# generic and also describes election, advertising or bank texts.
_CORRECTION_STRONG_ALERT_RE = re.compile(
    r"(?:경보|재난\s*문자|긴급\s*재난|긴급\s*문자|위급\s*문자|사이렌|대피|공습|민방위|안전\s*안내\s*문자)"
)
# Non-alert text messages (election, advertising, spam, party business). With no strong alert word they are never an
# alert correction, whatever "오류/오발송" says.
_CORRECTION_NON_ALERT_RE = re.compile(
    r"(?:선거|후보|공소시효|공천|당선|투표|정당|경선|광고|스팸|홍보|마케팅|프로모션|이벤트\s*문자|청첩|택배|결제\s*문자|은행)"
)
# A headline about PREVENTING misfires / training staff is a policy follow-up, not a statement that an alert was wrong
# ("민방위 재난문자 오발송 막는다", "…오발송에 담당자 특별교육").
_CORRECTION_PREVENTION_RE = re.compile(
    r"(?:(?:오발송|오발령|오작동|문자\s*오류)[^\n.]{0,15}(?:방지|막는다|막겠|막기|막으|예방)"
    r"|(?:방지|예방)[^\n.]{0,15}(?:오발송|오발령|오작동)"
    r"|(?:특별|담당자|직원|관계자)\s*교육|교육\s*[·ㆍ・]\s*훈련\s*강화)"
)
_CORRECTION_NEGATION_RE = re.compile(
    r"(?:오류가\s*아(?:니|닌)|오발령이\s*아(?:니|닌)|오보가\s*아(?:니|닌)|오발령은\s*아(?:니|닌)|실제\s*상황|사실로\s*확인|정정\s*(?:요구|요청|보도\s*요청)\s*(?:을\s*)?거부)"
)


def mentions_alert_channel(text: str | None) -> bool:
    """True when `text` names the alert channel itself (경보, 재난문자, 사이렌, 대피, 공습, 민방위 ...)."""
    return bool(text) and _CORRECTION_STRONG_ALERT_RE.search(text or "") is not None


def is_correction_report(title: str | None, body: str | None = None) -> bool:
    """True when the headline or lead reports that an earlier alert/notice was erroneous (false alarm / correction)."""
    clean_title = (title or "").strip()
    lead = (body or "").strip()[:240]
    probe = f"{clean_title}\n{lead}" if lead else clean_title
    if not probe:
        return False
    if _CORRECTION_NEGATION_RE.search(probe) is not None:
        return False
    # T24: prevention/training headlines and non-alert (election, advertising ...) texts are not alert corrections.
    if _CORRECTION_PREVENTION_RE.search(clean_title) is not None:
        return False
    if _CORRECTION_NON_ALERT_RE.search(probe) is not None and _CORRECTION_STRONG_ALERT_RE.search(probe) is None:
        return False
    # The cue must be in the headline, or in the lead when the headline itself already names an alert channel.
    cue_in_title = _CORRECTION_CUE_RE.search(clean_title) is not None
    cue_in_lead = bool(lead) and _CORRECTION_CUE_RE.search(lead) is not None
    if not (cue_in_title or cue_in_lead):
        return False
    if not cue_in_title and _CORRECTION_ALERT_CONTEXT_RE.search(clean_title) is None:
        return False
    return _CORRECTION_ALERT_CONTEXT_RE.search(probe) is not None


# T21 Step 0: two kinds of correction. The alert TEXT was wrong (event real) vs. the event itself was denied.
# "문자 오류" (재난문자오류 ...) is the alert text being wrong, not the event: kept beside the task's own wordings.
_ALERT_MISFIRE_RE = re.compile(r"(?:잘못\s*보낸|오발송|문자\s*혼선|경보\s*혼선|오인\s*경보|잘못\s*발송|문자\s*오류)")
# "오발령" (an alert issued in error, no event behind it) stays on the denial side, as it did before T21.
_INCIDENT_DENIAL_RE = re.compile(r"(?:오보|사실무근|해프닝|사실과\s*다르|오발령)")


def classify_correction_kind(title: str | None, body: str | None = None) -> str | None:
    """Return the correction kind of a correction report, or None when the text is not a correction at all.

    A denial cue (오보, 사실무근, 해프닝, 사실과 다르, 오발령) always wins: if the report both says the alert was misfired and the event
    was a false report, the event is treated as denied. A correction that carries neither cue set (e.g. plain "정정",
    "오발령") keeps the conservative T19 behaviour and is treated as a denial.
    """
    if not is_correction_report(title, body):
        return None
    lead = (body or "").strip()[:240]
    probe = f"{(title or '').strip()}\n{lead}" if lead else (title or "").strip()
    if _INCIDENT_DENIAL_RE.search(probe):
        return CORRECTION_KIND_INCIDENT_DENIAL
    if _ALERT_MISFIRE_RE.search(probe):
        return CORRECTION_KIND_ALERT_MISFIRE
    return CORRECTION_KIND_INCIDENT_DENIAL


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

    if is_correction_report(clean_title, body):
        return "correction"

    if clean_title and _HEADLINE_CLEARANCE_OR_DISPLAY_OTHER_RE.search(clean_title) is not None:
        return "other"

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


# Retrospective phrasing the keyword list above cannot express: "1952년 기록 편지 묶음 공개…당시 … 상황 회고",
# "옛 편지가 박물관에 기증돼 당시 포격전 증언이 공개" (T19 Step 5: previously only the LLM caught these).
_HISTORICAL_RETROSPECTIVE_KO_RE = re.compile(
    r"(?:당시[^\n]{0,30}?(?:상황|사건|전투|포격전?|참상)[^\n]{0,10}?(?:회고|재조명|돌아보|되짚)"
    r"|(?:옛|오래된)\s*(?:편지|기록|사진|일기)[^\n]{0,30}?(?:기증|공개|발견)"
    r"|(?:19\d{2}|20[01]\d)\s*년[^\n]{0,20}?(?:기록(?!적)|편지|일기)\s*(?:묶음|문서)?[^\n]{0,20}?(?:공개|기증|발굴))"
)


def is_historical_or_memorial_article(
    title: str | None,
    body: str | None = None,
) -> bool:
    """Return True if the article reports historical casualties, memorials, or post-incident legal/investigative follow-ups."""
    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    if not clean_title and not clean_body:
        return False

    title_has_hist_marker = bool(
        clean_title
        and (
            any(p in clean_title for p in ("유해", "전사자", "참전", "추모", "납북 인정", "전후 납북"))
            or re.search(
                r"(?:\d+\s*여?\s*년\s*(?:전|만에)|\b(?:remains|accounted\s+for|exhumed|korean\s+war\s+vet|veteran|memorial|pow/mia|dpaa)\b)",
                clean_title,
                re.IGNORECASE,
            )
            is not None
        )
    )
    if (
        not title_has_hist_marker and _LIVE_TITLE_BREAK_GUARD_RE.search(clean_title)
    ) or _LIVE_ACTIVE_DISASTER_TITLE_GUARD_RE.search(clean_title):
        return False

    combined = f"{clean_title}\n{clean_body}".strip() if clean_body else clean_title
    lower = combined.lower()
    if any(p in combined for p in _HISTORICAL_PHRASES_KO):
        return True
    if any(p in lower for p in _HISTORICAL_PHRASES_EN):
        return True
    if _HISTORICAL_YEARS_AGO_KO_RE.search(combined) or _HISTORICAL_YEARS_AGO_EN_RE.search(combined):
        return True
    if _HISTORICAL_WAR_REMAINS_RE.search(combined):
        return True
    if _HISTORICAL_RETROSPECTIVE_KO_RE.search(combined):
        return True

    if clean_title and (
        _POST_INCIDENT_LEGAL_TITLE_KO_RE.search(clean_title)
        or _POST_INCIDENT_LEGAL_EN_RE.search(clean_title)
        or _POST_INCIDENT_MEMORIAL_ANNIVERSARY_KO_RE.search(clean_title)
    ):
        return True

    lead = clean_body[:240]
    if lead and (
        _POST_INCIDENT_LEGAL_LEAD_KO_RE.search(lead)
        or _POST_INCIDENT_LEGAL_EN_RE.search(lead)
        or _POST_INCIDENT_MEMORIAL_ANNIVERSARY_KO_RE.search(lead)
    ):
        return True

    return False


_ENTERTAINMENT_HUMAN_INTEREST_CONTEXT_RE = re.compile(
    r"(?:배우|가수|아이돌|걸그룹|보이그룹|개그맨|탤런트|방송인|영화배우|할리우드|맥컬리\s*컬킨|넷플릭스|드라마|시리즈|예능|영화|뮤지컬|촬영\s*(?:간|중|후|을\s*마치고)|촬영장)"
)
_HEROIC_ANECDOTE_OR_MEDIA_RE = re.compile(
    r"(?:막았다|막아낸|진화한|진화했|몸\s*던져|투혼|선행|미담|시청률|흥행|개봉|첫\s*방|예고편|제작발표회|근황|화보|열애|결별|컴백|빌보드|박스오피스)"
)
_CIVIC_HUMAN_INTEREST_ANECDOTE_RE = re.compile(
    r"(?:(?:수험생|수능|시험장|삼수생|재수생|수험표|입실\s*시간|지각\s*위기).{0,140}(?:경찰|순찰차|지구대|파출소|싸이카|119|구급차|은인|손편지|선행|감사의\s*뜻|감사|호송|수송|에스코트|태우고|사이렌))"
    r"|(?:(?:경찰관?|지구대|파출소|순찰차|싸이카).{0,120}(?:수험생|수능|시험장|삼수생|재수생|손편지|은인|감사\s*편지|감사의\s*뜻|미담|선행|호송|에스코트|길\s*터주기))"
    r"|(?:(?:순찰차|구급차|소방차|싸이카|경찰\s*오토바이).{0,60}사이렌.{0,80}(?:호송|이송|수송|수험생|삼수생|재수생|응급|임산부|출산|미담|선행))"
)
_SPORTS_OR_GOSSIP_CONTEXT_RE = re.compile(
    r"(?:프로야구|프로축구|프로농구|프로배구|kbo|k리그|프리미어리그|챔피언스리그|월드컵|평가전|결승골|멀티골|해트트릭|미사일\s*슈팅|대포알\s*슈팅|홈런|완봉승|잠수함\s*투수"
    r"|공천\s*문건\s*유출|당원\s*명부\s*유출|답안지\s*유출|시험문제\s*유출|시험지\s*유출|모의고사\s*유출|스포일러\s*유출|대본\s*유출|신곡\s*유출"
    r"|핵폭탄급\s*발언|폭탄\s*발언|인기\s*폭발|시청률\s*폭발|웃음\s*폭발|매력\s*폭발|케미\s*폭발|저가\s*공습|할인\s*공습|물량\s*공습|중국산\s*공습|로켓\s*배송)",
    re.IGNORECASE,
)


_GAME_PROMO_CUE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"신작"),
    re.compile(r"\b(?:fps|rpg|mmorpg|e스포츠|esports)\b", re.IGNORECASE),
    re.compile(r"게임"),
    re.compile(r"이벤트"),
    re.compile(r"업데이트"),
    re.compile(r"이용자"),
)
# Real-world security subjects: when present the article is NOT a game promotion, whatever else it says.
_GAME_PROMO_REAL_SECURITY_SUBJECT_RE = re.compile(
    r"(?:북한|합참|합동참모본부|국방부|주한미군|인민군|군\s*당국|우리\s*군|영공|영해|\bnll\b|\bdmz\b|\bmdl\b|경계경보|공습경보|대피령)"
    r"|(?:해킹|랜섬웨어|디도스|악성코드|개인정보|정보\s*유출|침해\s*사고|계정\s*탈취|서버\s*마비)",
    re.IGNORECASE,
)


def is_game_or_event_promotion(title: str | None, body: str | None = None) -> bool:
    """True for game/promotional-event copy that merely borrows crisis vocabulary (e.g. FPS '탄도미사일 발사' event).

    Requires at least two distinct game/promotion cues and NO real-world security or cyber-incident subject,
    so a genuine game-company breach ("게임 이용자 정보 유출") or a DPRK launch is never suppressed.
    """
    combined = " ".join(part for part in ((title or "").strip(), (body or "").strip()[:500]) if part)
    if not combined:
        return False
    if _GAME_PROMO_REAL_SECURITY_SUBJECT_RE.search(combined) is not None:
        return False
    return sum(1 for cue in _GAME_PROMO_CUE_RES if cue.search(combined) is not None) >= 2


def is_non_security_lifestyle_article(
    title: str | None,
    body: str | None = None,
) -> bool:
    """Return True if the article is clearly human-interest/entertainment/lifestyle rather than an active crisis."""
    clean_title = (title or "").strip()
    if not clean_title:
        return False
    combined = " ".join(part for part in (clean_title, (body or "").strip()[:500]) if part)
    sanitized_title = strip_figurative_crisis_metaphors(clean_title)
    sanitized_combined = strip_figurative_crisis_metaphors(combined)

    if is_game_or_event_promotion(clean_title, body):
        return True

    if (
        _CIVIC_HUMAN_INTEREST_ANECDOTE_RE.search(combined) is not None
        and _AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE.search(sanitized_combined) is None
    ):
        return True

    if (
        _TITLE_ACTIVE_CRISIS_RE.search(sanitized_title) is None
        and _AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE.search(sanitized_combined) is None
        and (
            (
                _ENTERTAINMENT_HUMAN_INTEREST_CONTEXT_RE.search(combined) is not None
                and _HEROIC_ANECDOTE_OR_MEDIA_RE.search(combined) is not None
            )
            or _SPORTS_OR_GOSSIP_CONTEXT_RE.search(combined) is not None
        )
    ):
        return True
    if _TITLE_ACTIVE_CRISIS_RE.search(sanitized_title) is not None:
        return False
    if any(kw in clean_title for kw in _LIFESTYLE_KEYWORDS_KO):
        return True
    if _LIFESTYLE_EN_RE.search(clean_title) is not None:
        return True
    if (
        _AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE.search(sanitized_combined) is None
        and (
            any(kw in combined for kw in ("맥컬리 컬킨", "할리우드", "나 홀로 집에", "박스오피스", "빌보드"))
            or _LIFESTYLE_EN_RE.search(combined) is not None
        )
    ):
        return True
    return False


_AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE = re.compile(
    r"(?:"
    r"대피령|주민\s*대피|산불\s*대응\s*[123]단계|화재\s*대응\s*[123]단계|"
    r"태풍경보|호우경보|대설주의보|대설경보|호우주의보|지진\s*발생|지진해일|"
    r"화학물질\s*유출|가스\s*폭발|탄도미사일|공습경보|핵실험"
    r")"
)
_INDIVIDUAL_ACCIDENT_RE = re.compile(
    r"(?:"
    r"추락사|추락한|추락해|깔려\s*숨|감전사|돌연사|"
    r"작업\s*근로자|공사\s*현장서|공사현장서|근로자\s*사망|노동자\s*사망|하루\s*만에\s*숨져|"
    r"응급환자.{0,12}이송"
    r")"
)
_ROUTINE_INSPECTION_OR_ADMIN_RE = re.compile(
    r"(?:"
    r"안전점검|안전\s*점검|실태\s*점검|"
    r"재난특교세|특교세|업무협약|기념행사|성과공유회|공청회|참여기관\s*공모|"
    r"체납자\s*명단\s*공개|고액[·‧\s]*상습\s*체납|지방세입\s*체납|지방행정제재[·‧\s]*부과금|"
    r"특별성과\s*포상|포상금\s*(?:을\s*)?수여|정부\s*포상|표창\s*수여|"
    r"역량\s*강화\s*교육|직무\s*교육\s*(?:을\s*)?실시|지역자율방재단.{0,30}교육|"
    r"관계기관\s*대책회의|대응체계\s*(?:총력\s*)?가동|대응태세\s*(?:최종\s*|면밀히\s*)?점검|"
    r"수능시험일\s*위급재난문자|부정행위를?\s*예방[·‧\s]*적발하기\s*위해.{0,30}위급재난문자|\(TEST\s+ALERT\)|"
    r"재해보험.{0,20}대비하세요|안전사용\s*하세요|중앙지방정책협의회|우수사례\s*설명회|발전\s*포럼\s*개최|"
    r"법원.{0,25}폭력\s*사태.{0,15}재발\s*방지\s*훈련|"
    r"\bmakes\s+army\s+history\s+with\s+first\b[^\n]{0,80}\bcertification\b|"
    r"\b(?:un\s+public\s+service\s+day|world\s+humanitarian\s+day|statue\s+commemorates|listings\s+of\s+who[’']?s\s+response)\b"
    r")",
    re.IGNORECASE,
)


def is_individual_accident(
    title: str | None,
    body: str | None = None,
) -> bool:
    """Return True for individual workplace accidents or routine patient transfers (LOW tier)."""
    combined = " ".join(part for part in ((title or "").strip(), (body or "").strip()[:300]) if part)
    if not combined:
        return False
    if _AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE.search(combined) is not None:
        return False
    return _INDIVIDUAL_ACCIDENT_RE.search(combined) is not None


def is_routine_inspection_or_admin(
    title: str | None,
    body: str | None = None,
) -> bool:
    """Return True for routine administrative safety inspections or public briefings (INFO tier)."""
    clean_title = (title or "").strip()
    combined = " ".join(part for part in (clean_title, (body or "").strip()[:300]) if part)
    if not combined:
        return False
    if (
        clean_title
        and _ROUTINE_INSPECTION_OR_ADMIN_RE.search(clean_title) is not None
        and _AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE.search(clean_title) is None
    ):
        return True
    if _AREA_WIDE_DISASTER_CRISIS_OVERRIDE_RE.search(combined) is not None:
        return False
    return _ROUTINE_INSPECTION_OR_ADMIN_RE.search(combined) is not None


def is_individual_accident_or_routine_inspection(
    title: str | None,
    body: str | None = None,
) -> bool:
    """Return True for individual workplace accidents, routine patient transfers, or administrative inspections."""
    return is_individual_accident(title, body) or is_routine_inspection_or_admin(title, body)


_ALLOWED_KOREAN_REGION_LEFT_PREFIXES: frozenset[str] = frozenset(
    {
        "서울",
        "부산",
        "대구",
        "인천",
        "광주",
        "대전",
        "울산",
        "세종",
        "경기",
        "강원",
        "충북",
        "충남",
        "전북",
        "전남",
        "경북",
        "경남",
        "제주",
        "평남",
        "평북",
        "함남",
        "함북",
        "황남",
        "황북",
        "북한",
        "남한",
        "동북",
        "서남",
    }
)

_REJECTED_KOREAN_2CHAR_REGION_RIGHT_SUFFIX_RE = re.compile(
    r"^(?:"
    r"환|제|략|투|쟁|차|료|격|"  # 대전환, 대전제, 대전략, 대전차 등
    r"고|며|면|기|시(?:죠|길|고|며|면|어|었|다|ㅂ니다)|길|는|니|던|라|세|소|자|지|네|요|다|었|였|겠|선|셔서|신|실|십|주|"  # ~해주고, ~전해주시죠 등
    r"스럽|스러|스러운|"  # 영광스러운
    r"능|방가|"  # 고성능, 고성방가
    r"대학교|대\s*백병원"  # 인제대학교
    r")"
)


def _is_valid_korean_region_span(segment: str, st: int, en: int, variant: str) -> bool:
    """Enforce Korean morphological word boundaries around a Hangul region alias match."""
    if st > 0 and "\uac00" <= segment[st - 1] <= "\ud7a3":
        left_two = segment[max(0, st - 2) : st]
        if left_two not in _ALLOWED_KOREAN_REGION_LEFT_PREFIXES:
            return False
    if len(variant) == 2 and en < len(segment) and "\uac00" <= segment[en] <= "\ud7a3":
        right_tail = segment[en : min(len(segment), en + 5)]
        if _REJECTED_KOREAN_2CHAR_REGION_RIGHT_SUFFIX_RE.match(right_tail) is not None:
            return False
    return True


def _find_region_alias_spans(
    segment: str,
    matchers: list[tuple[str, re.Pattern[str] | None]],
) -> list[tuple[int, int]]:
    if not segment:
        return []
    excluded_spans: list[tuple[int, int]] = []
    for _, pat in _EXCLUSION_PATTERNS:
        for m in pat.finditer(segment):
            excluded_spans.append((m.start(), m.end()))

    lower_seg = segment.lower()
    spans: list[tuple[int, int]] = []
    for variant, latin_pattern in matchers:
        if latin_pattern is not None:
            for m in latin_pattern.finditer(lower_seg):
                st, en = m.start(), m.end()
                if not any(ex_st <= st and en <= ex_en for ex_st, ex_en in excluded_spans):
                    spans.append((st, en))
        else:
            idx = 0
            while True:
                found = segment.find(variant, idx)
                if found == -1:
                    break
                st, en = found, found + len(variant)
                idx = st + 1
                if (
                    _is_valid_korean_region_span(segment, st, en, variant)
                    and not any(ex_st <= st and en <= ex_en for ex_st, ex_en in excluded_spans)
                ):
                    spans.append((st, en))
    return spans


def _is_alias_background_framed(sentence: str, st: int, en: int) -> bool:
    prefix = sentence[max(0, st - 32) : st]
    suffix = sentence[en : min(len(sentence), en + 32)]
    if re.search(
        r"(?:^\s*|[\s,])(?:에서\s*(?:열린|개최된|진행된)|[에서]?\s*(?:세미나|토론회|포럼|회담|기자회견|브리핑|방문|관광|전시|기념식|직무교육|인재개발원)|경찰청\s*사이버프로파일링팀)",
        suffix,
        re.IGNORECASE,
    ):
        return True
    if re.search(
        r"(?:앞서|과거|지난해|지난달|작년|올여름|지난여름|당시)\s*(?:\S+\s+){0,3}$",
        prefix,
        re.IGNORECASE,
    ):
        return True
    if re.search(
        r"(?:\b(?:seminar|forum|summit|briefing|press\s+conference|visit)\s+(?:in|at)\s+$"
        r"|\b(?:previously|last\s+year|last\s+month|earlier\s+this\s+year)\b[^.;]{0,30}$)",
        prefix,
        re.IGNORECASE,
    ):
        return True
    return False


def infer_location_role(
    title: str,
    body: str,
    primary_region: str | None,
    *,
    incident_type: str,
    is_historical: bool = False,
    is_lifestyle: bool = False,
    from_source_default: bool = False,
) -> LocationRole:
    """Infer whether `primary_region` is an occurrence/target site vs. merely mentioned in background text."""
    if not primary_region or is_historical or is_lifestyle:
        return "none"
    if incident_type not in MAP_ELIGIBLE_INCIDENT_TYPES:
        return "mentioned"
    if from_source_default:
        return "occurred_at"

    matchers = _CANONICAL_REGION_MATCHERS.get(primary_region) or [
        (primary_region, _compile_latin_variant(primary_region))
    ]

    clean_title, _ = strip_dateline(title or "")
    title_spans = _find_region_alias_spans(clean_title, matchers)
    if title_spans:
        for st, en in title_spans:
            if _TARGET_DIRECTION_RE.search(clean_title[st : min(len(clean_title), en + 15)]):
                return "targeted"
        return "occurred_at"

    clean_body, _ = strip_dateline(body or "")
    if not clean_body:
        return "occurred_at"

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean_body) if s.strip()]
    mentioning: list[tuple[str, list[tuple[int, int]]]] = []
    for sent in sentences:
        spans = _find_region_alias_spans(sent, matchers)
        if spans:
            mentioning.append((sent, spans))

    if not mentioning:
        return "occurred_at"

    saw_background_only = False
    for sent, spans in mentioning:
        has_active = _ACTIVE_LOCATION_OCCURRENCE_RE.search(sent) is not None
        has_background = _BACKGROUND_MENTION_RE.search(sent) is not None
        non_framed_spans = [
            (st, en) for st, en in spans if not _is_alias_background_framed(sent, st, en)
        ]

        if non_framed_spans and has_active:
            for st, en in non_framed_spans:
                if _TARGET_DIRECTION_RE.search(sent[st : min(len(sent), en + 15)]):
                    return "targeted"
            return "occurred_at"

        if not non_framed_spans or (has_background and not has_active):
            saw_background_only = True
        else:
            # Normal body sentence without background framing (preserves short-body test behavior)
            for st, en in non_framed_spans:
                if _TARGET_DIRECTION_RE.search(sent[st : min(len(sent), en + 15)]):
                    return "targeted"
            return "occurred_at"

    if saw_background_only:
        return "mentioned"
    return "occurred_at"


def evaluate_map_eligibility(
    *,
    incident_type: str,
    primary_region: str | None,
    dateline_location: str | None = None,
    location_role: str | None = None,
    report_kind: str = "event",
    is_digest: bool = False,
    is_historical: bool = False,
    is_lifestyle: bool = False,
    is_individual_accident: bool = False,
    ai_exclude_reason: str | None = None,
    eligible_types: frozenset[str] | set[str] | None = None,
    published_at: datetime | None = None,
    event_time: datetime | None = None,
    observed_at: datetime | None = None,
    max_article_age_hours: int | None = None,
    check_age_gate: bool = True,
) -> tuple[bool, str | None]:
    """Evaluate whether a normalized record/incident passes the crisis map marking gate (B-3, B'-3, B'-5, B'-6, T13, T14).

    Gate conditions (ALL must hold):
    1. Not a multi-topic digest/headline roundup ('digest_article').
    2. Article age gate (T13):
       - Reference time: `published_at` if present, else extracted `event_time`.
       - If both are missing: returns (False, 'published_at_missing').
       - If reference time is older than observed_at - max_article_age_hours: returns (False, 'stale_article').
    3. Not excluded by structured AI classifier ('ai_excluded_historical' / 'ai_excluded_non_risk').
    4. Not a historical casualty/remains/memorial retrospection ('historical_event').
    5. Not a non-security lifestyle/sports/tourism article ('non_security_lifestyle').
    6. `incident_type` is an allowed security event type (`MAP_ELIGIBLE_INCIDENT_TYPES`).
       Excludes `general_alert` and `military_talks` ('non_security_type').
    7. `report_kind == "event"`. Excludes 'reaction', 'analysis', and 'other' ('non_event_report').
    8. A valid `primary_region` was extracted from body/title after dateline stripping.
       When `incident_type` is an allowed security type and `report_kind == "event"` but `primary_region` is None,
       returns `(False, "location_unknown")` so the event cluster can be surfaced in `unlocated_events` (B'-6).
    9. (C단계 / T14-1) `location_role` is not 'mentioned' or 'none' ('mentioned_only').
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

    if ai_exclude_reason and ai_exclude_reason != "none":
        if ai_exclude_reason == "historical_event":
            return False, "ai_excluded_historical"
        return False, "ai_excluded_non_risk"

    if is_historical:
        return False, "historical_event"

    if is_lifestyle:
        return False, "non_security_lifestyle"

    if is_individual_accident:
        return False, "individual_accident"

    allowed = eligible_types if eligible_types is not None else MAP_ELIGIBLE_INCIDENT_TYPES
    if incident_type not in allowed:
        return False, "non_security_type"

    if report_kind != "event":
        return False, "non_event_report"

    clean_region = (primary_region or "").strip()
    if not clean_region or clean_region in ("미지정", "unassigned", "__global_unassigned__"):
        return False, "location_unknown"

    if location_role in ("mentioned", "none"):
        return False, "mentioned_only"

    return True, None


@lru_cache(maxsize=16384)
def _extract_overseas_region_cached(text: str) -> str | None:
    clean_text, _ = strip_dateline(text)
    if not clean_text.strip():
        return None
    lower_text = clean_text.lower()
    if any(stem in lower_text for stem in _DPRK_LAUNCH_SUBJECT_STEMS) or "北" in clean_text:
        return None

    from war_alarm.engine.rules import has_korea_theater_context

    if has_korea_theater_context(clean_text):
        return None

    title_end = len(clean_text.partition("\n")[0])
    matches: list[tuple[int, int, int, int, str]] = []
    for tier, canonical_name, variant, pat, ascii_variant in _OVERSEAS_FLAT_MATCHERS:
        if pat is not None:
            search_target = lower_text if ascii_variant else clean_text
            for m in pat.finditer(search_target):
                st, en = m.start(), m.end()
                in_title = 0 if st <= title_end else 1
                matches.append((tier, in_title, st, -(en - st), canonical_name))
        else:
            idx = 0
            while True:
                found = clean_text.find(variant, idx)
                if found == -1:
                    break
                in_title = 0 if found <= title_end else 1
                matches.append((tier, in_title, found, -len(variant), canonical_name))
                idx = found + 1

    if not matches:
        return None
    return min(matches)[4]


class RecordNormalizer(BaseNormalizer):
    """Deterministic, production-grade normalizer for crisis source records."""

    strip_boilerplate_sections = staticmethod(strip_boilerplate_sections)
    strip_dateline = staticmethod(strip_dateline)
    evaluate_map_eligibility = staticmethod(evaluate_map_eligibility)
    classify_report_kind = staticmethod(classify_report_kind)
    is_digest_article = staticmethod(is_digest_article)
    is_historical_or_memorial_article = staticmethod(is_historical_or_memorial_article)
    is_non_security_lifestyle_article = staticmethod(is_non_security_lifestyle_article)
    infer_location_role = staticmethod(infer_location_role)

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
        historical_flag = (not digest_flag) and is_historical_or_memorial_article(cleaned_title, cleaned_body)
        lifestyle_flag = (
            (not digest_flag)
            and (not historical_flag)
            and is_non_security_lifestyle_article(cleaned_title, cleaned_body)
        )
        individual_accident_flag = (
            (not digest_flag)
            and (not historical_flag)
            and (not lifestyle_flag)
            and is_individual_accident_or_routine_inspection(cleaned_title, cleaned_body)
        )

        if digest_flag:
            incident_type, matched_keywords = "general_alert", []
            primary_region, detected_regions, from_source_default = None, [], False
            report_kind: ReportKind = "event"
            location_role: LocationRole = "none"
        elif historical_flag or lifestyle_flag or individual_accident_flag:
            incident_type, matched_keywords = "general_alert", []
            primary_region, detected_regions, from_source_default = None, [], False
            report_kind = "other"
            location_role = "none"
        else:
            incident_type, matched_keywords = self._classify_incident_and_keywords(content_text)
            primary_region, detected_regions, from_source_default = self._extract_regions_detailed(
                content_text, source=source, incident_type=incident_type
            )
            report_kind = classify_report_kind(cleaned_title, cleaned_body)
            location_role = infer_location_role(
                cleaned_title,
                cleaned_body,
                primary_region,
                incident_type=incident_type,
                is_historical=False,
                is_lifestyle=False,
                from_source_default=from_source_default,
            )

        source_id = getattr(record, "source_id", "unknown")
        url = getattr(record, "url", None)
        normalized_url = getattr(record, "normalized_url", None) or normalize_url(url)

        # A''-2: Selective public-domain full-text enrichment when region is unresolved
        if (
            not digest_flag
            and not historical_flag
            and not lifestyle_flag
            and not individual_accident_flag
            and self._fulltext_fetcher is not None
            and primary_region is None
            and url
        ):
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
                        historical_flag = is_historical_or_memorial_article(cleaned_title, clean_full)
                        if historical_flag:
                            incident_type, matched_keywords = "general_alert", []
                            primary_region, detected_regions, from_source_default = None, [], False
                            report_kind = "other"
                            location_role = "none"
                        else:
                            incident_type, matched_keywords = self._classify_incident_and_keywords(content_text)
                            primary_region, detected_regions, from_source_default = self._extract_regions_detailed(
                                content_text, source=source, incident_type=incident_type
                            )
                            report_kind = classify_report_kind(cleaned_title, clean_full)
                            location_role = infer_location_role(
                                cleaned_title,
                                clean_full,
                                primary_region,
                                incident_type=incident_type,
                                is_historical=False,
                                is_lifestyle=False,
                                from_source_default=from_source_default,
                            )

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
            location_role=location_role,
            report_kind=report_kind,
            is_digest=digest_flag,
            is_historical=historical_flag,
            is_lifestyle=lifestyle_flag,
            is_individual_accident=individual_accident_flag,
            published_at=published_at,
            event_time=event_time,
            observed_at=observed_at,
            max_article_age_hours=self._max_article_age_hours,
        )

        risk_domain, theater = self._derive_deterministic_domain_and_theater(
            incident_type=incident_type,
            content_text=content_text,
            source_id=source_id,
            source=source,
            detected_regions=detected_regions,
            is_historical=historical_flag,
            is_lifestyle=lifestyle_flag,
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
            location_role=location_role,
            report_kind=report_kind,
            is_digest=digest_flag,
            risk_domain=risk_domain,
            theater=theater,
            map_eligible=map_eligible,
            map_exclusion_reason=map_exclusion_reason,
            keywords=matched_keywords,
            normalized_at=current_time,
        )

    @staticmethod
    def _derive_deterministic_domain_and_theater(
        *,
        incident_type: str,
        content_text: str,
        source_id: str,
        source: Any | None,
        detected_regions: list[str],
        is_historical: bool,
        is_lifestyle: bool,
    ) -> tuple[RiskDomain | None, TheaterScope | None]:
        """Derive deterministic 4-domain & theater defaults from incident_type, source config, and regions."""
        cfg = getattr(source, "config_json", None) if source is not None else None
        cfg_domain = cfg.get("risk_domain") if isinstance(cfg, dict) else None
        cfg_theater = cfg.get("theater") if isinstance(cfg, dict) else None

        valid_active_domains: dict[str, RiskDomain] = {
            "war_geopolitics": "war_geopolitics",
            "finance_macro": "finance_macro",
            "cyber_security": "cyber_security",
            "disease_health": "disease_health",
            "disaster_safety": "disaster_safety",
        }

        risk_domain: RiskDomain | None = None
        if is_historical or is_lifestyle:
            risk_domain = "irrelevant"
        elif incident_type == "cyber_attack":
            risk_domain = "cyber_security"
        elif incident_type == "disease_outbreak":
            risk_domain = "disease_health"
        elif incident_type == "market_shock":
            risk_domain = "finance_macro"
        elif incident_type in ("natural_disaster", "major_fire"):
            risk_domain = "disaster_safety"
        elif incident_type != "general_alert":
            risk_domain = "war_geopolitics"
        elif isinstance(cfg_domain, str) and cfg_domain in valid_active_domains:
            risk_domain = valid_active_domains[cfg_domain]

        from war_alarm.engine.rules import (
            GLOBAL_NEWS_SOURCE_IDS,
            GLOBAL_STRATEGIC_REGIONS,
            has_korea_theater_context,
        )

        has_korea_region = any(r not in GLOBAL_STRATEGIC_REGIONS for r in detected_regions)
        has_global_region = any(r in GLOBAL_STRATEGIC_REGIONS for r in detected_regions)
        has_korea = has_korea_region or has_korea_theater_context(content_text)
        has_global = (
            has_global_region
            or cfg_theater == "global"
            or source_id.startswith("intl-")
            or source_id in GLOBAL_NEWS_SOURCE_IDS
        )

        theater: TheaterScope | None = None
        if has_korea and has_global:
            theater = "both"
        elif has_korea:
            theater = "korea_peninsula"
        elif has_global:
            theater = "global"

        return risk_domain, theater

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
        """Classify incident type and extract crisis keywords via deterministic matching (B-2, T18).

        Enforces context-aware exclusions:
        - Strips figurative political/sports/entertainment/commerce crisis metaphors first.
        - '발사' / '발사체' / 'rocket': only matched when paired with missile/artillery stems
          or DPRK subject context, and excluded for civilian/ROK space launches ('누리호', '위성 발사', '우주발사체').
        - DPRK reconnaissance satellite launches ('정찰위성 발사' etc.) classify as 'satellite_launch'.
        - '대피': excluded in civilian fire/earthquake/typhoon contexts unless military crisis context co-occurs.
        - '드론' / 'drone': excluded in drone show/delivery/filming contexts.
        - 'nuclear' / '방사능': excluded in civilian nuclear power plant ('원전', 'nuclear plant', 'fukushima') contexts.
        - '정보 유출' / '데이터 유출': excluded for non-cyber political/secret/exam/spoiler leaks unless technical cyber cues exist.
        - '침투' in border_clash: excluded when context is cyber/network intrusion rather than physical border infiltration.
        """
        raw_sanitized_text = strip_figurative_crisis_metaphors(normalize_for_matching(text))
        title_line, active_sentences, sanitized_text = _filter_active_crisis_sentences(raw_sanitized_text)
        lower_text = sanitized_text.lower()
        matched_keywords: list[str] = []
        primary_incident_type = "general_alert"

        has_missile_weapon = any(stem in sanitized_text or stem in lower_text for stem in _MISSILE_WEAPON_STEMS) or (
            _MISSILE_DESIGNATOR_RE.search(sanitized_text) is not None
        )
        has_dprk_subject = any(sub in sanitized_text or sub in lower_text for sub in _DPRK_LAUNCH_SUBJECT_STEMS)
        has_recon_satellite = any(
            sat in sanitized_text or sat in lower_text
            for sat in ("정찰위성", "군사정찰위성", "천리마-1", "만리경-1", "reconnaissance satellite", "spy satellite")
        )
        has_civilian_launch = (
            any(ex in sanitized_text or ex in lower_text for ex in CIVILIAN_LAUNCH_EXCLUSION_KEYWORDS)
            or (
                ("위성 발사" in sanitized_text or "우주발사체" in sanitized_text or "satellite launch" in lower_text)
                and not has_recon_satellite
                and not has_dprk_subject
            )
        )
        has_civilian_disaster = any(ex in sanitized_text or ex in lower_text for ex in CIVILIAN_EVACUATION_EXCLUSION_KEYWORDS)
        has_military_evac_context = any(
            m in sanitized_text or m in lower_text
            for m in ("공습", "공습경보", "경계경보", "미사일", "포격", "도발", "방공호", "민방위", "적 ", "북한", "air raid", "missile", "shelling", "noncombatant")
        )
        has_civilian_drone = any(ex in sanitized_text or ex in lower_text for ex in CIVILIAN_DRONE_EXCLUSION_KEYWORDS)
        has_civilian_nuclear = any(ex in sanitized_text or ex in lower_text for ex in CIVILIAN_NUCLEAR_EXCLUSION_KEYWORDS)
        has_nuclear_weapon_context = any(
            w in sanitized_text or w in lower_text
            for w in (
                "핵실험",
                "핵무기",
                "전술핵",
                "핵탄두",
                "풍계리",
                "영변",
                "우라늄 농축",
                "화생방",
                "cbrn",
                "nuclear test",
                "nuclear weapon",
                "nuclear warhead",
                "nuclear strike",
                "nuclear attack",
                "nuclear buildup",
                "uranium enrichment",
                "enriched uranium",
                "plutonium",
                "centrifuge",
                "yongbyon",
                "punggye-ri",
                "dirty bomb",
                "radiation leak",
                "radioactive leak",
            )
        )
        has_diplomatic_or_non_cbrn_nuclear = any(
            d in lower_text
            for d in (
                "nuclear talks",
                "nuclear negotiations",
                "nuclear deal",
                "nuclear diplomacy",
                "nuclear summit",
                "nuclear ambitions",
                "nuclear deterrence",
                "nuclear umbrella",
                "nuclear submarine",
                "nuclear-powered",
                "denuclearization",
                "nuclear inspections",
                "nuclear program",
            )
        )
        cyber_cleaned_text = _NON_CYBER_LEAK_EXCLUSION_RE.sub(" ", sanitized_text)
        has_non_cyber_leak = _NON_CYBER_LEAK_EXCLUSION_RE.search(sanitized_text) is not None
        has_cyber_technical_cue = _CYBER_TECHNICAL_BREACH_CUE_RE.search(cyber_cleaned_text) is not None
        has_physical_border_infiltration_cue = any(
            b in sanitized_text or b in lower_text
            for b in ("무장공비", "군사분계선", "철책", "해안", "특수부대", "간첩", "영공", "영해", "mdl", "nll", "dmz", "북방한계선", "초소", "전방")
        )
        has_border_crossing_cue = has_physical_border_infiltration_cue or any(
            b in sanitized_text or b in lower_text
            for b in ("북한", "북한군", "귀순", "탈북", "중국어선", "중국 어선", "어선", "경비정", "순시선", "국경", "침범", "도발")
        )

        for category, keywords in _CRISIS_TAXONOMY:
            category_matched = False
            target_text = cyber_cleaned_text if category == "cyber_attack" else sanitized_text
            target_lower = target_text.lower()
            for kw in keywords:
                if kw.isascii():
                    if re.search(rf"\b{re.escape(kw.lower())}\b", target_lower) is None:
                        continue
                else:
                    if not (kw in target_text or kw.lower() in target_lower):
                        continue

                # Category-specific contextual gates (B-2, T18)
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
                    if kw in ("대피령", "대피", "피난", "evacuation", "shelter") and has_civilian_disaster and not has_military_evac_context:
                        continue
                elif category == "nuclear_cbrn":
                    if kw in ("nuclear", "방사능") and has_civilian_nuclear and not has_nuclear_weapon_context:
                        continue
                    if kw == "nuclear" and has_diplomatic_or_non_cbrn_nuclear and not has_nuclear_weapon_context:
                        continue
                elif category == "border_clash":
                    if kw in ("드론", "drone") and has_civilian_drone:
                        continue
                    if kw == "침투" and has_cyber_technical_cue and not has_physical_border_infiltration_cue:
                        continue
                    if kw in ("월경", "월선") and not has_border_crossing_cue:
                        continue
                elif category == "cyber_attack":
                    if kw in ("정보 유출", "정보유출", "데이터 유출", "데이터유출") and has_non_cyber_leak and not has_cyber_technical_cue:
                        continue

                if not _sentence_supports_polysemous_keyword(kw, category, title_line, active_sentences):
                    continue

                if kw not in matched_keywords:
                    matched_keywords.append(kw)
                category_matched = True

            if category_matched and primary_incident_type == "general_alert":
                primary_incident_type = category

        # Designators the keyword table cannot express as plain words (화성-18형, KN-23, 화성18호 ...)
        if primary_incident_type == "general_alert" and not has_civilian_launch:
            designator = _MISSILE_DESIGNATOR_RE.search(sanitized_text)
            if designator is not None and _sentence_supports_polysemous_keyword(
                designator.group(0).lower(), "missile", title_line, active_sentences
            ):
                primary_incident_type = "missile"
                if designator.group(0).lower() not in matched_keywords:
                    matched_keywords.append(designator.group(0).lower())

        return primary_incident_type, matched_keywords

    @staticmethod
    def _extract_regions(
        text: str,
        source: Any | None = None,
        *,
        incident_type: str | None = None,
    ) -> tuple[str | None, list[str]]:
        """Extract geographic regions grounded in text content and source default region."""
        primary_region, detected_regions, _ = RecordNormalizer._extract_regions_detailed(
            text, source=source, incident_type=incident_type
        )
        return primary_region, detected_regions

    @staticmethod
    def extract_domestic_institution_region(
        text: str,
        *,
        incident_type: str | None = None,
    ) -> str | None:
        """Infer a representative domestic region from major Korean infrastructure/financial/agency HQs when no city is named."""
        if incident_type not in ("cyber_attack", "major_fire", "market_shock", "disease_outbreak"):
            return None
        clean_text, _ = strip_dateline(text or "")
        if not clean_text.strip():
            return None
        title_line = clean_text.partition("\n")[0]
        lower_text = clean_text.lower()
        lower_title = title_line.lower()
        matches: list[tuple[int, int, int, int, str]] = []
        for tier, canonical_region, aliases in _DOMESTIC_INSTITUTION_FALLBACK_REGIONS:
            for alias in aliases:
                alias_low = alias.lower()
                in_title_pos = lower_title.find(alias_low)
                if in_title_pos != -1:
                    matches.append((tier, 0, in_title_pos, -len(alias), canonical_region))
                    continue
                in_body_pos = lower_text.find(alias_low)
                if in_body_pos != -1:
                    matches.append((tier, 1, in_body_pos, -len(alias), canonical_region))
        if not matches:
            return None
        matches.sort()
        return matches[0][4]

    @staticmethod
    def extract_overseas_region(text: str) -> str | None:
        """Extract an overseas conflict hub or country for non-DPRK map-eligible crisis text.

        Guards against Korean peninsula DPRK-launch reporting (e.g. '北, 美본토 겨냥 ICBM 발사')
        and Hangul false positives, and prefers specific city/hub mentions over broad countries.

        Pure function of ``text`` and the static region tables, so the result is memoized (T30): the dashboard
        endpoints resolve the same few thousand incident texts on every request.
        """
        return _extract_overseas_region_cached(text or "")

    @staticmethod
    def _extract_regions_detailed(
        text: str,
        source: Any | None = None,
        *,
        incident_type: str | None = None,
    ) -> tuple[str | None, list[str], bool]:
        """Extract geographic regions and flag whether primary_region fell back to source.default_region.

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
                        if (
                            _is_valid_korean_region_span(text, st, en, variant)
                            and not any(ex_st <= st and en <= ex_en for ex_st, ex_en in excluded_spans)
                        ):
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
        from_source_default = False
        if detected_regions:
            primary_region = detected_regions[0]
        elif default_region:
            primary_region = default_region
            detected_regions.append(default_region)
            from_source_default = True
            logger.info(
                "Region match: raw=%r span=(-1, -1) rule=%r canonical=%r",
                "",
                "source_default_region",
                default_region,
            )
        elif incident_type in MAP_ELIGIBLE_INCIDENT_TYPES:
            inst_region = RecordNormalizer.extract_domestic_institution_region(
                text, incident_type=incident_type
            )
            overseas_region = RecordNormalizer.extract_overseas_region(text)
            if inst_region and overseas_region is None:
                primary_region = inst_region
                detected_regions.append(inst_region)
                logger.info(
                    "Region match: raw=%r span=(-1, -1) rule=%r canonical=%r",
                    inst_region,
                    "domestic_institution_fallback",
                    inst_region,
                )
            elif overseas_region:
                primary_region = overseas_region
                detected_regions.append(overseas_region)
                logger.info(
                    "Region match: raw=%r span=(-1, -1) rule=%r canonical=%r",
                    overseas_region,
                    "overseas_crisis_region",
                    overseas_region,
                )
            else:
                primary_region = None
        else:
            primary_region = None

        return primary_region, detected_regions, from_source_default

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
