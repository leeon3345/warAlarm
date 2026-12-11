"""Crisis rules catalog, deterministic severity dictionaries, and regional roots (T05).

Implements Blueprint Section 6.1, 6.2, 6.3 and Section 14 requirements:
- Deterministic canonical root resolution and SHA-256 advisory lock keys (no Python hash())
- Crisis keywords and contextual modifiers (drill/exercise -> CAUTION, all clear -> INFO)
- Full matrix mapping following PROJECT_GUIDELINE.md Section 6.2 (R005: LOG_ONLY)
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any

from war_alarm.domain.enums import AssessmentAction, SeverityLevel, VerificationStatus

POLICY_VERSION = "T05-matrix:v1"
ADVISORY_LOCK_NAMESPACE = "war_alarm:t05:incident_link"
GLOBAL_UNASSIGNED_ROOT = "__global_unassigned__"

# 17 Official Metropolitan/Provincial Canonical Roots of South Korea
CANONICAL_ROOTS: frozenset[str] = frozenset(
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
    }
)

# Canonical Root mapping for crisis-prone frontier islands and administrative divisions
CANONICAL_ROOT_MAP: dict[str, str] = {
    # 인천 광역 및 도서/접경 (서해5도, 강화)
    "인천": "인천",
    "인천광역시": "인천",
    "백령도": "인천",
    "백령": "인천",
    "대청도": "인천",
    "대청": "인천",
    "소청도": "인천",
    "소청": "인천",
    "연평도": "인천",
    "연평": "인천",
    "소연평도": "인천",
    "서해5도": "인천",
    "서해 5도": "인천",
    "강화도": "인천",
    "강화군": "인천",
    "강화읍": "인천",
    "인천 강화도": "인천",
    "인천 강화군": "인천",
    "인천 강화읍": "인천",
    "교동도": "인천",
    "옹진": "인천",
    "옹진군": "인천",
    # 경기 북부·남부 및 주한미군 거점
    "경기": "경기",
    "경기도": "경기",
    "김포": "경기",
    "김포시": "경기",
    "파주": "경기",
    "파주시": "경기",
    "판문점": "경기",
    "연천": "경기",
    "연천군": "경기",
    "고양": "경기",
    "고양시": "경기",
    "동두천": "경기",
    "동두천시": "경기",
    "캠프 케이시": "경기",
    "포천": "경기",
    "포천시": "경기",
    "평택": "경기",
    "평택시": "경기",
    "캠프 험프리스": "경기",
    "오산": "경기",
    "오산시": "경기",
    "오산 공군기지": "경기",
    "화성시": "경기",
    # 강원 접경 및 동해안
    "강원": "강원",
    "강원도": "강원",
    "강원특별자치도": "강원",
    "철원": "강원",
    "철원군": "강원",
    "화천": "강원",
    "화천군": "강원",
    "양구": "강원",
    "양구군": "강원",
    "인제": "강원",
    "인제군": "강원",
    "강원 고성": "강원",
    "강원도 고성": "강원",
    "고성(강원)": "강원",
    "동해시": "강원",
    "경남 고성": "경남",
    "경상남도 고성": "경남",
    "고성(경남)": "경남",
    "남해군": "경남",
    # 전북·경북 거점
    "군산": "전북",
    "군산시": "전북",
    "군산 공군기지": "전북",
    "왜관": "경북",
    "왜관읍": "경북",
    "캠프 캐롤": "경북",
    # 주요 시·군 확장 매핑 (T15-2)
    "수원": "경기",
    "수원시": "경기",
    "안양": "경기",
    "안양시": "경기",
    "성남": "경기",
    "성남시": "경기",
    "용인": "경기",
    "용인시": "경기",
    "부천": "경기",
    "부천시": "경기",
    "안산": "경기",
    "안산시": "경기",
    "남양주": "경기",
    "남양주시": "경기",
    "시흥": "경기",
    "시흥시": "경기",
    "의정부": "경기",
    "의정부시": "경기",
    "광명": "경기",
    "광명시": "경기",
    "하남": "경기",
    "하남시": "경기",
    "이천": "경기",
    "이천시": "경기",
    "군포": "경기",
    "군포시": "경기",
    "양주": "경기",
    "양주시": "경기",
    "춘천": "강원",
    "춘천시": "강원",
    "원주": "강원",
    "원주시": "강원",
    "강릉": "강원",
    "강릉시": "강원",
    "속초": "강원",
    "속초시": "강원",
    "청주": "충북",
    "청주시": "충북",
    "충주": "충북",
    "충주시": "충북",
    "천안": "충남",
    "천안시": "충남",
    "아산": "충남",
    "아산시": "충남",
    "서산": "충남",
    "서산시": "충남",
    "전주": "전북",
    "전주시": "전북",
    "익산": "전북",
    "익산시": "전북",
    "고창": "전북",
    "고창군": "전북",
    "부안": "전북",
    "부안군": "전북",
    "여수": "전남",
    "여수시": "전남",
    "순천": "전남",
    "순천시": "전남",
    "목포": "전남",
    "목포시": "전남",
    "영광": "전남",
    "영광군": "전남",
    "포항": "경북",
    "포항시": "경북",
    "경주": "경북",
    "경주시": "경북",
    "구미": "경북",
    "구미시": "경북",
    "경산": "경북",
    "경산시": "경북",
    "안동": "경북",
    "안동시": "경북",
    "의성": "경북",
    "의성군": "경북",
    "창원": "경남",
    "창원시": "경남",
    "김해": "경남",
    "김해시": "경남",
    "진주": "경남",
    "진주시": "경남",
    "거제": "경남",
    "거제시": "경남",
    "양산": "경남",
    "양산시": "경남",
    "서귀포": "제주",
    "서귀포시": "제주",
    # 기타 광역 시·도
    "서울": "서울",
    "서울특별시": "서울",
    "부산": "부산",
    "부산광역시": "부산",
    "대구": "대구",
    "대구광역시": "대구",
    "광주광역시": "광주",
    "대전": "대전",
    "대전광역시": "대전",
    "울산": "울산",
    "울산광역시": "울산",
    "세종": "세종",
    "세종특별자치시": "세종",
    "충북": "충북",
    "충청북도": "충북",
    "충남": "충남",
    "충청남도": "충남",
    "전북": "전북",
    "전라북도": "전북",
    "전북특별자치도": "전북",
    "전남": "전남",
    "전라남도": "전남",
    "경북": "경북",
    "경상북도": "경북",
    "경남": "경남",
    "경상남도": "경남",
    "제주": "제주",
    "제주도": "제주",
    "제주특별자치도": "제주",
    "독도": "경북",
    "울릉도": "경북",
    # 해역 및 군사분계선 대표 루트
    "동해": "동해",
    "서해": "서해",
    "남해": "남해",
    "군사분계선": "군사분계선",
    # 북한 도 단위·직할시·특별시 및 군사 거점 루트 매핑 (B-1)
    "평양": "평양",
    "순안": "평양",
    "중화": "평양",
    "평안남도": "평안남도",
    "온천": "평안남도",
    "북창": "평안남도",
    "회창": "평안남도",
    "남포": "평안남도",
    "평안북도": "평안북도",
    "동창리": "평안북도",
    "영변": "평안북도",
    "삭주": "평안북도",
    "구성": "평안북도",
    "태천": "평안북도",
    "황해남도": "황해남도",
    "장연": "황해남도",
    "해주": "황해남도",
    "장산곶": "황해남도",
    "황해북도": "황해북도",
    "수안": "황해북도",
    "곡산": "황해북도",
    "황주": "황해북도",
    "개성": "황해북도",
    "강원도(북)": "강원도(북)",
    "원산": "강원도(북)",
    "통천": "강원도(북)",
    "장전": "강원도(북)",
    "함경남도": "함경남도",
    "신포": "함경남도",
    "선덕": "함경남도",
    "연포": "함경남도",
    "함경북도": "함경북도",
    "풍계리": "함경북도",
    "무수단리": "함경북도",
    "김책": "함경북도",
    "청진": "함경북도",
    "자강도": "자강도",
    "강계": "자강도",
    "무평리": "자강도",
    "중강": "자강도",
    "양강도": "양강도",
    "삼지연": "양강도",
    "라선": "라선",
    # 글로벌 전략 해협·주요 분쟁·정책 거점 (T14-4)
    "대만해협": "대만해협",
    "남중국해": "남중국해",
    "호르무즈 해협": "호르무즈 해협",
    "홍해": "홍해",
    "수에즈 운하": "수에즈 운하",
    "말라카 해협": "말라카 해협",
    "키이우": "키이우",
    "모스크바": "모스크바",
    "텔아비브": "텔아비브",
    "테헤란": "테헤란",
    "타이베이": "대만해협",
    "오키나와": "오키나와",
    "괌": "괌",
    "워싱턴 D.C.": "워싱턴 D.C.",
    "베이징": "베이징",
    "도쿄": "도쿄",
    "프랑크푸르트": "프랑크푸르트",
    "제네바": "제네바",
    "사우디아라비아": "사우디아라비아",
    "런던": "런던",
    "파리": "파리",
    "브뤼셀": "브뤼셀",
    "베를린": "베를린",
    "카이로": "카이로",
    "앙카라": "앙카라",
    "베이루트": "베이루트",
    "다마스쿠스": "다마스쿠스",
    "바그다드": "바그다드",
    "뉴델리": "뉴델리",
    "캔버라": "캔버라",
    "바르샤바": "바르샤바",
    "암스테르담": "암스테르담",
    "로마": "로마",
    "마드리드": "마드리드",
    "로스앤젤레스": "로스앤젤레스",
    "하르툼": "하르툼",
}

GLOBAL_STRATEGIC_REGIONS: frozenset[str] = frozenset(
    {
        "대만해협",
        "남중국해",
        "호르무즈 해협",
        "홍해",
        "수에즈 운하",
        "말라카 해협",
        "키이우",
        "모스크바",
        "텔아비브",
        "테헤란",
        "타이베이",
        "오키나와",
        "괌",
        "워싱턴 D.C.",
        "베이징",
        "도쿄",
        "프랑크푸르트",
        "제네바",
        "사우디아라비아",
        "런던",
        "파리",
        "브뤼셀",
        "베를린",
        "카이로",
        "앙카라",
        "베이루트",
        "다마스쿠스",
        "바그다드",
        "뉴델리",
        "캔버라",
        "바르샤바",
        "암스테르담",
        "로마",
        "마드리드",
        "로스앤젤레스",
        "하르툼",
    }
)

# Incident type compatibility groups (e.g. missile launch -> air raid siren -> evacuation)
RELATED_TYPE_GROUPS: list[frozenset[str]] = [
    frozenset({"air_raid", "missile", "satellite_launch", "evacuation"}),
]

# High-precision crisis keywords
CRITICAL_KEYWORDS: tuple[str, ...] = (
    "공습경보",
    "탄도미사일",
    "미사일 발사",
    "순항미사일",
    "대피령",
    "주민 대피",
    "방사능 누출",
    "핵실험",
    "적 침투",
    "무장공비",
    "air raid",
    "missile launch",
    "evacuation order",
    # U.S. military / international wire critical terms
    "ballistic missile",
    "cruise missile",
    "icbm",
    "shelter in place",
    "noncombatant evacuation",
    "fpcon delta",
)

HIGH_KEYWORDS: tuple[str, ...] = (
    "경계경보",
    "교전",
    "포격",
    "화력 도발",
    "무인기 침범",
    "병력 증강",
    "방사포",
    "군 이동",
    "artillery",
    "shelling",
    "border clash",
    "fpcon charlie",
    "drone incursion",
    "live fire",
    "military provocation",
    "산불 대응 2단계",
    "산불 대응 3단계",
    "화재 대응 2단계",
    "화재 대응 3단계",
    "태풍경보",
    "호우경보",
    "지진해일",
    "산사태 경보",
    "홍수경보",
    "화학물질 유출",
)

CAUTION_KEYWORDS: tuple[str, ...] = (
    "주의보",
    "통신 장애",
    "이동 제한",
    "경계 강화",
    "훈련",
    "모의훈련",
    "모의 훈련",
    "모의사격",
    "모의 사격",
    "모의전",
    "모의시험",
    "연습",
    "drill",
    "exercise",
    "fpcon bravo",
    "curfew",
    "travel restriction",
    "courageous channel",  # USFK noncombatant evacuation operation (NEO) exercise
    "태풍주의보",
    "산불 대응 1단계",
    "화재 대응 1단계",
    "대형 화재",
    "대형화재",
    "산불 확산",
    "지진 발생",
    "산사태 주의보",
    "홍수주의보",
)

# 일상 건조·기상 특보(산불·태풍·호우·홍수 등 심각한 복합 재난 없는 순수 기상특보)는 경미(LOW) 등급으로 분류한다.
# (태풍·홍수·산사태 주의보와 여타 '*경보'는 CAUTION/HIGH 유지)
# 2026-12-11: 호우주의보 단독은 LOW. 침수·고립·대피·인명 피해 같은 피해 단서가 함께 있거나 호우경보면 CAUTION 이상.
ROUTINE_WEATHER_ADVISORY_KEYWORDS: tuple[str, ...] = (
    "호우주의보",
    "호우 주의보",
    "건조경보",
    "건조 경보",
    "건조주의보",
    "건조 주의보",
    "풍랑주의보",
    "풍랑 주의보",
    "대설주의보",
    "대설 주의보",
    "강풍주의보",
    "강풍 주의보",
    "한파주의보",
    "한파 주의보",
    "폭염주의보",
    "폭염 주의보",
    "안개주의보",
    "황사주의보",
    "미세먼지 주의보",
    "오존주의보",
)

_SERIOUS_WEATHER_OR_DISASTER_CUES: tuple[str, ...] = (
    "탈선",
    "단전",
    "운행 중지",
    "붕괴",
    "침수",
    "고립",
    "산불",
    "화재",
    "지진",
    "태풍",
    "호우",
    "홍수",
    "산사태",
    "대피",
    "경보",
    "사망",
    "실종",
    "인명 피해",
    "도로 통제",
)

# 2026-12-11: 에어쇼·방산 전시·열병식·무기 공개 같은 '능력 과시' 보도는 사건이 아니므로 LOW로 낮춘다.
# 단, 실제 발사·사격·교전·피해 같은 사건 단서가 함께 있으면 기존 판정을 유지한다.
_CAPABILITY_DISPLAY_RE = re.compile(
    r"(?:에어\s*쇼|airshow|air\s+show|방산\s*전시|방위산업\s*전시|무기\s*전시|국제\s*방산|"
    r"defen[cs]e\s+(?:expo|exhibition)|arms\s+(?:fair|expo)|열병식|military\s+parade|군사\s*퍼레이드|"
    r"시제기\s*공개|무기\s*공개|공개\s*시연)",
    re.IGNORECASE,
)
_REAL_EVENT_CUE_RE = re.compile(
    r"(?:발사(?:했|하였|됐|되었|한\s*것으로)|쏘아\s*올|사격|격추|교전|포격|공습|피격|폭발|사망|부상|침범|도발|추락|"
    r"\blaunched\b|\bfired\b|shot\s+down|\bstrikes?\b|\battacked\b|\bkilled\b|\bcrash(?:ed)?\b)",
    re.IGNORECASE,
)


# 북한 관련 능력 과시(열병식·신무기 공개)는 사건은 아니지만 안보상 의미가 커서 CAUTION으로 남긴다.
_NORTH_KOREA_CUE_RE = re.compile(r"(?:북한|북측|조선중앙통신|김정은|평양|\bnorth\s+korea|\bdprk\b|\bpyongyang\b|\bkim\s+jong)", re.IGNORECASE)


def is_capability_display_report(text: str | None) -> bool:
    """True for airshow / defense-expo / parade / weapon-unveiling reports without a real event cue."""
    if not text:
        return False
    return _CAPABILITY_DISPLAY_RE.search(text) is not None and _REAL_EVENT_CUE_RE.search(text) is None

# 인명 피해·대피·대형 확산 없는 소규모 농축산/외부 창고 화재(돼지우리·돈사·축사 등)는 LOW로 분류한다.
_MINOR_PROPERTY_OR_LIVESTOCK_FIRE_RE = re.compile(
    r"(?:돼지우리|돈사|축사|우사|계사|양계장|오리농장|농막|비닐하우스|폐차장|고물상|공터|야적장|잡초)"
)
_FIRE_NON_MINOR_ESCALATION_RE = re.compile(
    r"(?:"
    r"대응\s*[123]단계|대피령|주민\s*대피|주민대피|"
    r"사망|숨져|숨졌|중상|경상|부상|다쳐|실종|"
    r"산불|산림청|정전|단전|단수|통신\s*마비|"
    r"대형\s*물류|공장|아파트|빌라|주택|화학|폭발|유독"
    r")"
)


def is_minor_property_or_livestock_fire(text: str | None) -> bool:
    """Return True for contained minor livestock/agricultural/outbuilding fires without casualties or wide escalation."""
    if not text:
        return False
    return (
        _MINOR_PROPERTY_OR_LIVESTOCK_FIRE_RE.search(text) is not None
        and _FIRE_NON_MINOR_ESCALATION_RE.search(text) is None
    )

# Contextual modifiers that adjust severity downwards
MODIFIERS_DOWNGRADE_TO_CAUTION: tuple[str, ...] = (
    "훈련",
    "모의훈련",
    "모의 훈련",
    "모의사격",
    "모의 사격",
    "모의전",
    "모의시험",
    "연습",
    "시험",
    "drill",
    "exercise",
    "test",
    # Recurring ROK-U.S. combined exercises / evacuation drills
    "courageous channel",
    "ulchi freedom shield",
    "freedom shield",
)

MODIFIERS_DOWNGRADE_TO_INFO: tuple[str, ...] = (
    "해제",
    "종료",
    "상황 종료",
    "오보",
    "오경보",
    "오발령",
    "오작동",
    "재난문자오류",
    "재난문자 오류",
    "경보 오류",
    "경보오류",
    "사실무근",
    "착오",
    "완진",
    "초진",
    "진화 완료",
    "불길 잡",
    "all clear",
    "lifted",
)


AMBIGUOUS_REGIONS: frozenset[str] = frozenset({"고성", "고성군"})

# Korean peninsula security context identifiers (Korea Theater Filter).
# Foreign-wire articles must mention at least one of these for crisis keywords to raise severity.
KOREA_THEATER_ENTITIES: tuple[str, ...] = (
    "korea", "south korea", "north korea", "dprk", "rok", "pyongyang", "seoul",
    "usfk", "eighth army", "camp humphreys", "osan", "kunsan", "camp casey",
    "dmz", "panmunjom", "joint security area", "jsa", "kim jong", "east sea",
    "yellow sea", "northern limit line", "nll", "대한민국", "한국", "북한", "남북",
    "한반도", "평양", "서울", "합참", "국방부", "주한미군", "서해5도", "동해", "서해",
)

# Source id prefix designating international (foreign) wire services
INTERNATIONAL_SOURCE_PREFIX = "intl-"
# Domestic Korean-language sources that primarily report international/global news
GLOBAL_NEWS_SOURCE_IDS: frozenset[str] = frozenset({"kr-yonhap-intl-rss"})

OUT_OF_THEATER_REASON = "Out-of-theater crisis keywords without Korean peninsula context: downgraded to INFO"

# Latin entities use a left word boundary only, so inflections still match ("korean", "koreas",
# "pyongyang's") while embedded fragments do not ("broke" must not match "rok").
_KOREA_THEATER_LATIN_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(re.escape(e) for e in sorted(KOREA_THEATER_ENTITIES, key=len, reverse=True) if e.isascii())
    + r")"
)
_KOREA_THEATER_HANGUL: tuple[str, ...] = tuple(e for e in KOREA_THEATER_ENTITIES if not e.isascii())
_HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")
_KST_TIMEZONE_NOISE_RE = re.compile(r"한국\s*(?:시간|시각|표준시)")
_FOREIGN_MOD_NOISE_RE = re.compile(
    r"(?:러시아|사우디(?:아라비아)?|미국|미|중국|중|우크라이나|이스라엘|이란|영국|프랑스|독일|시리아|레바논|예멘|이라크|인도|파키스탄|대만|튀르키예|터키|벨라루스|폴란드|이집트|호주)\s*국방부"
)


def has_korea_theater_context(content_text: str) -> bool:
    """Return True if the text mentions at least one Korean peninsula security identifier."""
    sanitized_hangul_text = _FOREIGN_MOD_NOISE_RE.sub(" ", _KST_TIMEZONE_NOISE_RE.sub(" ", content_text))
    if any(e in sanitized_hangul_text for e in _KOREA_THEATER_HANGUL):
        return True
    return _KOREA_THEATER_LATIN_RE.search(content_text.lower()) is not None


def is_theater_filter_applicable(
    content_text: str,
    *,
    source_id: str | None = None,
    regions: Sequence[str] | None = None,
    is_foreign_wire: bool | None = None,
) -> bool:
    """Decide whether the Korea Theater Filter applies to a record.

    Applies to:
    1. International wire sources (`intl-*`) and Korean-language global news feeds (`GLOBAL_NEWS_SOURCE_IDS`), always.
    2. Other foreign-language articles (no Hangul) whose record carries no mapped domestic region
       (neither detected in the text nor provided by the source's `default_region`).

    Domestic Korean-language reporting and region-anchored feeds (e.g. Osan AB -> 경기) are exempt.
    """
    if is_foreign_wire is True:
        return True
    if is_foreign_wire is False:
        return False
    if not source_id:
        return False
    if source_id.startswith(INTERNATIONAL_SOURCE_PREFIX) or source_id in GLOBAL_NEWS_SOURCE_IDS:
        return True
    if regions and any(r not in GLOBAL_STRATEGIC_REGIONS for r in regions):
        return False
    return _HANGUL_RE.search(content_text) is None

SEOHAE_5_ISLANDS: frozenset[str] = frozenset(
    {
        "백령도",
        "백령",
        "대청도",
        "대청",
        "소청도",
        "소청",
        "연평도",
        "연평",
        "소연평도",
        "서해5도",
        "서해 5도",
        "옹진",
        "옹진군",
    }
)


def resolve_canonical_root(region_name: str | None) -> str:
    """Resolve a raw or normalized region string to its canonical root metropolitan area.

    Returns GLOBAL_UNASSIGNED_ROOT if region_name is None, empty, unmapped,
    or inherently ambiguous without higher-level administrative context (e.g. standalone '고성').
    """
    if not region_name or not region_name.strip():
        return GLOBAL_UNASSIGNED_ROOT
    clean = region_name.strip()
    if clean in AMBIGUOUS_REGIONS:
        return GLOBAL_UNASSIGNED_ROOT
    if clean in CANONICAL_ROOTS:
        return clean
    return CANONICAL_ROOT_MAP.get(clean, GLOBAL_UNASSIGNED_ROOT)


def compute_advisory_lock_key(
    canonical_root: str,
    *,
    namespace: str = ADVISORY_LOCK_NAMESPACE,
) -> int:
    """Compute a deterministic, cross-process signed 64-bit integer for PostgreSQL advisory lock.

    Guarantees consistent 64-bit bigint values regardless of process restart or environment.
    """
    token = f"{namespace}:{canonical_root}".encode("utf-8")
    digest = hashlib.sha256(token).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


# Active assertion indicators indicating current/new ongoing emergency
ACTIVE_ASSERTION_INDICATORS: tuple[str, ...] = (
    "발령",
    "포착",
    "발사",
    "침투",
    "도발",
    "교전 중",
    "실제 상황",
    "실제 공습",
    "실제 경보",
    "실제 발령",
    "긴급 대피",
    "공습 사이렌",
    "민방위 사이렌",
    "경보 사이렌",
)

# Explicit clearance patterns directly referencing an alert
EXPLICIT_CLEARANCE_PATTERNS: tuple[str, ...] = (
    "경보 해제",
    "공습경보 해제",
    "경계경보 해제",
    "대피령 해제",
    "상황 종료",
    "오보로 확인",
    "오보 판명",
    "오경보",
    "오발령",
    "재난문자오류",
    "재난문자 오류",
    "경보 오류",
    "경보오류",
    "사이렌 오작동",
    "사실무근",
    "all clear",
    "alert lifted",
)

_HEADLINE_FALSE_ALARM_RE = re.compile(
    r"(?:재난문자\s*오류|경보\s*오류|오경보|오발령|사이렌\s*오작동)",
    re.IGNORECASE,
)

_NON_LAUNCH_CRITICAL_HEADLINE_RE = re.compile(
    r"(?:"
    r"\b(?:claims\s+[^\n]*?\bcan\s+devastate|warns\s+[^\n]*?\bcould\s+strike|sparks\s+['’]?serious\s+concern['’]?)\b"
    r"|미사일\s*발사대['’”\"]?\s*(?:과시|공개)"
    r")",
    re.IGNORECASE,
)

_MISSILE_LAUNCH_CRITICAL_RE = re.compile(r"미사일\s*발사(?![대관장체지])")

_CLAUSE_SPLIT_RE = re.compile(
    r"[\n\r.!?；;,~]|(?:\b그러나\b|\b하지만\b|\b다만\b|\b반면\b|\b그런데\b)|\b(?:but|however|although)\b|(?<=(?:지만|으나|는데))\s*",
    re.IGNORECASE,
)

# Negated, conditional, or ongoing clearance patterns (crisis NOT cleared / alert maintained)
_NEGATED_OR_CONDITIONAL_CLEARANCE_RE = re.compile(
    r"(?:"
    r"해제\s*(?:되지\s*않|되지\s*못|하지\s*않|한\s*바\s*없|된\s*바\s*없|된\s*것은\s*아님|한\s*것은\s*아님|는\s*아님|가\s*아님|안\s*됨|못\s*함|없음|보류|미정|불가)"
    r"|미해제"
    r"|해제\s*(?:전까지|이전까지|될\s*때까지|시까지|시\b|예정|검토)"
    r"|종료\s*(?:되지\s*않|되지\s*못|한\s*바\s*없|된\s*바\s*없|된\s*것은\s*아님|는\s*아님|가\s*아님|안\s*됨|없음|보류|미정|전까지|이전까지|될\s*때까지|시까지|예정|검토)"
    r"|미종료"
    r"|오보\s*(?:가\s*아님|가\s*아니|아님|아니|아닌|로\s*보기\s*어렵|가\s*아닌)"
    r"|사실무근\s*(?:이\s*아님|이\s*아니|아님|아니)"
    r"|착오\s*(?:가\s*아님|아님|아니)"
    r"|(?:경보|대피|상황|경계|태세)\s*유지"
    r"|not\s+(?:lifted|cleared|cancelled|false\s*alarm)"
    r"|until\s+(?:lifted|cleared|all\s*clear)"
    r")",
    re.IGNORECASE,
)


def _is_clause_cleared(clause: str) -> bool:
    c_lower = clause.lower()
    # Explicitly negated, conditional, or unconfirmed clearance means the crisis is NOT cleared
    if _NEGATED_OR_CONDITIONAL_CLEARANCE_RE.search(clause) or _NEGATED_OR_CONDITIONAL_CLEARANCE_RE.search(c_lower):
        return False
    return any(p in clause or p in c_lower for p in EXPLICIT_CLEARANCE_PATTERNS) or any(
        m in clause or m in c_lower for m in MODIFIERS_DOWNGRADE_TO_INFO
    )


def _is_clause_drill(clause: str) -> bool:
    c_lower = clause.lower()
    return any(d in clause or d in c_lower for d in MODIFIERS_DOWNGRADE_TO_CAUTION)


def evaluate_record_severity(
    content_text: str,
    *,
    base_incident_type: str = "general_alert",
    source_id: str | None = None,
    regions: Sequence[str] | None = None,
    is_foreign_wire: bool | None = None,
) -> tuple[SeverityLevel, list[str], str]:
    """Determine single-record severity, then apply the Korea Theater Filter.

    When provenance (`source_id`, `regions`) indicates a foreign-wire article (see
    `is_theater_filter_applicable`) and the text carries no `KOREA_THEATER_ENTITIES` mention,
    any non-INFO keyword severity is forcibly downgraded to INFO (LOG_ONLY, no notification):
    Israeli Iron Dome, Ukrainian drone strikes, or U.S. congressional missile-aid debates must
    never page operators merely because they contain "missile".
    """
    from war_alarm.pipeline.normalizer import (
        find_missile_launch_terms,
        is_digest_article,
        is_historical_or_memorial_article,
        is_individual_accident,
        is_non_security_lifestyle_article,
        is_routine_inspection_or_admin,
        normalize_for_matching,
        strip_dateline,
    )

    # Matching-only copy: abbreviated 北/南 headlines must reach the same keyword rules as 북한/남한.
    content_text = normalize_for_matching(content_text)

    first_line, _, rest_body = content_text.partition("\n")
    clean_first, _ = strip_dateline(first_line)
    clean_rest, _ = strip_dateline(rest_body)
    if is_digest_article(clean_first):
        return (
            SeverityLevel.INFO,
            [],
            "Digest/roundup article (not a single active crisis event): downgraded to INFO",
        )
    if (
        clean_first
        and _HEADLINE_FALSE_ALARM_RE.search(clean_first) is not None
        and _NEGATED_OR_CONDITIONAL_CLEARANCE_RE.search(clean_first) is None
    ):
        return (
            SeverityLevel.INFO,
            ["오경보"],
            "Alert system error / false alarm headline: downgraded to INFO",
        )
    if is_historical_or_memorial_article(clean_first, clean_rest):
        return (
            SeverityLevel.INFO,
            [],
            "Historical/memorial/remains article (not an active security threat): downgraded to INFO",
        )
    if is_non_security_lifestyle_article(clean_first, clean_rest):
        return (
            SeverityLevel.INFO,
            [],
            "Non-security lifestyle/sports/tourism article: downgraded to INFO",
        )
    if is_individual_accident(clean_first, clean_rest):
        return (
            SeverityLevel.LOW,
            ["individual_accident"],
            "Individual accident or routine patient transfer: classified as LOW",
        )
    if is_routine_inspection_or_admin(clean_first, clean_rest):
        return (
            SeverityLevel.INFO,
            [],
            "Routine administrative inspection or briefing: downgraded to INFO",
        )

    severity, terms, reason = _evaluate_keyword_severity(content_text, base_incident_type=base_incident_type)
    if (
        severity != SeverityLevel.INFO
        and is_theater_filter_applicable(
            content_text,
            source_id=source_id,
            regions=regions,
            is_foreign_wire=is_foreign_wire,
        )
        and not has_korea_theater_context(content_text)
    ):
        return (
            SeverityLevel.INFO,
            terms,
            OUT_OF_THEATER_REASON,
        )
    return severity, terms, reason


_CYBER_MASS_BREACH_HIGH_RE = re.compile(
    r"(?:"
    r"(?:\d[\d,]*\s*(?:만|천)\s*명|[1-9]\d{2,}(?:,\d{3})*\s*명|수천\s*명|수만\s*명|수십만\s*명|수백만\s*명|대규모)"
    r".{0,45}(?:개인정보|정보|데이터|고객\s*정보|고객정보|회원\s*정보|회원정보|계정)\s*(?:유출|탈취|해킹|침해)"
    r"|"
    r"(?:개인정보|정보|데이터|고객\s*정보|고객정보|회원\s*정보|회원정보|계정)\s*(?:유출|탈취|해킹|침해)"
    r".{0,45}(?:\d[\d,]*\s*(?:만|천)\s*명|[1-9]\d{2,}(?:,\d{3})*\s*명|수천\s*명|수만\s*명|수십만\s*명|수백만\s*명|대규모)"
    r")",
    re.IGNORECASE,
)

_CYBER_CRITICAL_SECTOR_RE = re.compile(
    r"(?:"
    r"삼성증권|증권사|은행|금융기관|금융권|금융망|결제망|카드사|거래소"
    r"|한전|한국전력|한수원|원전|전력망|발전소"
    r"|통신사|통신망|kt\b|skt\b|sk텔레콤|lg유플러스"
    r"|국방부|국방망|합참|군\s*내부망|방산|방위산업|외교부|정부부처|행정전산망|행정망|정부24|공공기관"
    r"|병원|대학병원|의료기관"
    r")",
    re.IGNORECASE,
)

_CYBER_ACTIVE_INTRUSION_ACTION_RE = re.compile(
    r"(?:"
    r"해킹|뚫려|뚫렸|침해|침투|랜섬웨어|디도스|ddos|전산망?\s*마비|시스템\s*마비|서버\s*마비"
    r"|개인정보\s*유출|정보\s*유출|데이터\s*유출|계정\s*탈취|암호화폐\s*탈취|가상자산\s*탈취|악성코드"
    r"|\b(?:data\s+breach|ransomware|zero-day|cyberattack|cyber\s+attack|cyber\s+intrusion|credential\s+theft)\b"
    r")",
    re.IGNORECASE,
)

_CYBER_STATE_ACTOR_RE = re.compile(
    r"(?:라자루스|김수키|안다리엘|북한\s*해킹|북\s*해킹|北\s*해킹|북한군\s*해킹|\b(?:lazarus|kimsuky|andariel)\b)",
    re.IGNORECASE,
)

_CYBER_FORECAST_ONLY_RE = re.compile(
    r"(?:커질\s*것|늘어날\s*것|전망|가능성|우려|경고했다|주의\s*당부|보안\s*업데이트\s*권고|긴급\s*보안\s*권고|세미나|토론회|포럼)",
    re.IGNORECASE,
)

_CYBER_SYSTEM_PARALYSIS_HIGH_RE = re.compile(
    r"(?:전산망\s*마비|전산\s*마비|전산마비|시스템\s*마비|행정망\s*마비|금융망\s*마비|통신망\s*마비)",
    re.IGNORECASE,
)

_CYBER_EXPLICIT_CLEARANCE_PATTERNS: tuple[str, ...] = (
    "경보 해제",
    "위기경보 해제",
    "상황 종료",
    "오보",
    "사실무근",
    "all clear",
    "alert lifted",
)


def _evaluate_cyber_severity(
    sanitized_text: str,
    *,
    base_incident_type: str,
) -> tuple[SeverityLevel, list[str], str] | None:
    """Calibrate cyber_attack / data-breach severity (T18 Step 1).

    - HIGH: large-scale personal data breaches (hundreds/thousands/millions of records),
      active hacking/breach/outage targeting finance/telecom/power/defense/government/medical institutions,
      active state-sponsored (Lazarus/Kimsuky/Andariel/DPRK) attacks, or network/system paralysis.
    - CAUTION: general cyber attacks, DPRK cyber capability trends/warnings, or security advisories.
    """
    from war_alarm.pipeline.normalizer import (
        _CYBER_TECHNICAL_BREACH_CUE_RE,
        _NON_CYBER_LEAK_EXCLUSION_RE,
    )

    cyber_text = _NON_CYBER_LEAK_EXCLUSION_RE.sub(" ", sanitized_text)
    has_tech_cue = _CYBER_TECHNICAL_BREACH_CUE_RE.search(cyber_text) is not None
    if base_incident_type != "cyber_attack" and not has_tech_cue:
        return None
    if (
        base_incident_type != "cyber_attack"
        and _NON_CYBER_LEAK_EXCLUSION_RE.search(sanitized_text) is not None
        and not has_tech_cue
    ):
        return None

    lower_cyber = cyber_text.lower()
    for clear_pat in _CYBER_EXPLICIT_CLEARANCE_PATTERNS:
        if clear_pat in cyber_text or clear_pat in lower_cyber:
            return (
                SeverityLevel.INFO,
                [clear_pat],
                f"Cyber alert explicitly cleared/retracted: '{clear_pat}'",
            )

    if _CYBER_MASS_BREACH_HIGH_RE.search(cyber_text) is not None:
        return (
            SeverityLevel.HIGH,
            ["cyber_attack", "mass_data_breach"],
            "Large-scale personal/customer data breach detected: elevated to HIGH",
        )

    if _CYBER_SYSTEM_PARALYSIS_HIGH_RE.search(cyber_text) is not None:
        return (
            SeverityLevel.HIGH,
            ["cyber_attack", "system_paralysis"],
            "Critical network/system paralysis detected: elevated to HIGH",
        )

    if (
        _CYBER_CRITICAL_SECTOR_RE.search(cyber_text) is not None
        and _CYBER_ACTIVE_INTRUSION_ACTION_RE.search(cyber_text) is not None
        and _CYBER_FORECAST_ONLY_RE.search(cyber_text.partition("\n")[0]) is None
    ):
        return (
            SeverityLevel.HIGH,
            ["cyber_attack", "critical_sector_breach"],
            "Cyber breach/intrusion targeting critical sector (finance/power/telecom/defense/medical): elevated to HIGH",
        )

    if (
        _CYBER_STATE_ACTOR_RE.search(cyber_text) is not None
        and _CYBER_ACTIVE_INTRUSION_ACTION_RE.search(cyber_text) is not None
        and _CYBER_FORECAST_ONLY_RE.search(cyber_text.partition("\n")[0]) is None
    ):
        return (
            SeverityLevel.HIGH,
            ["cyber_attack", "state_sponsored_attack"],
            "Active state-sponsored cyber attack/breach detected: elevated to HIGH",
        )

    if base_incident_type == "cyber_attack" or has_tech_cue:
        return (
            SeverityLevel.CAUTION,
            ["cyber_attack"],
            "Cyber security threat, breach investigation, or advisory classified as CAUTION",
        )
    return None


def _evaluate_keyword_severity(
    content_text: str,
    *,
    base_incident_type: str = "general_alert",
) -> tuple[SeverityLevel, list[str], str]:
    """Determine single-record severity considering crisis vocabulary and deterministic contextual modifiers.

    Enforces Fail-Safe Rules:
    1. Distinguishes past/historical clearance from active current warnings.
       e.g., "이전 경보는 해제됐지만 새 공습경보 발령" preserves CRITICAL.
    2. Only downgrades to INFO if ALL crisis occurrences are cleared and no active assertion exists.
    3. Only downgrades to CAUTION if crisis keywords are strictly bounded to drills/exercises and no actual crisis assertion exists.
    4. Conservative default: if context is ambiguous or mixed, preserves highest crisis severity to prevent false negatives.
    """
    from war_alarm.pipeline.normalizer import strip_figurative_crisis_metaphors

    content_text = strip_figurative_crisis_metaphors(content_text)
    from war_alarm.pipeline.normalizer import find_missile_launch_terms, normalize_for_matching

    content_text = normalize_for_matching(content_text)
    lower = content_text.lower()
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(content_text) if c.strip()]
    if not clauses:
        clauses = [content_text.strip()]

    has_real_situation = (
        "실제 상황" in content_text
        or "실제상황" in content_text
        or "실제 발령" in content_text
        or "실제 공습" in content_text
        or "실제 경보" in content_text
        or "real-world" in lower
        or "real world" in lower
        or "not a drill" in lower
    )

    has_negated_clearance = bool(
        _NEGATED_OR_CONDITIONAL_CLEARANCE_RE.search(content_text)
        or _NEGATED_OR_CONDITIONAL_CLEARANCE_RE.search(lower)
    )

    # 0. Capability display (airshow, defense expo, parade, weapon unveiling) without a real event -> LOW
    if is_capability_display_report(content_text):
        m = _CAPABILITY_DISPLAY_RE.search(content_text)
        term = m.group(0) if m else "display"
        if _NORTH_KOREA_CUE_RE.search(content_text):
            return (
                SeverityLevel.CAUTION,
                [term],
                f"North Korean capability display (no real event) kept as CAUTION: '{term}'",
            )
        return (
            SeverityLevel.LOW,
            [term],
            f"Capability display report without a real event cue classified as LOW: '{term}'",
        )

    # 1. Check for CRITICAL crisis keywords
    def _matches_critical_kw(kw: str) -> bool:
        if kw == "미사일 발사":
            return _MISSILE_LAUNCH_CRITICAL_RE.search(content_text) is not None
        return kw in content_text or kw.lower() in lower

    matched_critical: list[str] = [kw for kw in CRITICAL_KEYWORDS if _matches_critical_kw(kw)]
    first_line_text = content_text.partition("\n")[0]
    if (
        matched_critical
        and _NON_LAUNCH_CRITICAL_HEADLINE_RE.search(first_line_text) is not None
        and set(matched_critical).issubset(
            {"탄도미사일", "순항미사일", "ballistic missile", "cruise missile", "icbm"}
        )
    ):
        return (
            SeverityLevel.CAUTION,
            matched_critical,
            f"Non-launch weapon capability claim or diplomatic warning headline ({matched_critical}): calibrated as CAUTION",
        )

    # 2. Check for HIGH crisis keywords
    matched_high: list[str] = [kw for kw in HIGH_KEYWORDS if kw in content_text or kw.lower() in lower]
    # T19: designators (SRBM/SLBM/KN-23/화성-n/단거리탄도탄) or missile nouns sharing a clause with a launch verb
    # (발사/쏴/쐈다/쏜 ...) are launch events even without the literal "미사일 발사". ICBM/탄도미사일 are already
    # CRITICAL keywords above; headline capability claims are excluded by _NON_LAUNCH_CRITICAL_HEADLINE_RE.
    if _NON_LAUNCH_CRITICAL_HEADLINE_RE.search(first_line_text) is None:
        for launch_term in find_missile_launch_terms(content_text):
            if launch_term not in matched_high:
                matched_high.append(launch_term)

    matched_drill = [dr for dr in MODIFIERS_DOWNGRADE_TO_CAUTION if dr in content_text or dr.lower() in lower]
    matched_cleared = [cl for cl in MODIFIERS_DOWNGRADE_TO_INFO if cl in content_text or cl.lower() in lower]

    # If critical keywords matched
    if matched_critical:
        mentioning_clauses = [
            c for c in clauses
            if any(kw in c or kw.lower() in c.lower() for kw in matched_critical)
        ]

        # Active crisis clauses: mentioning critical keyword, uncleared, and not a drill (unless real situation)
        active_critical = [
            c for c in mentioning_clauses
            if not _is_clause_cleared(c) and (not _is_clause_drill(c) or has_real_situation)
        ]

        if active_critical:
            reason_suffix = " (clearance negated/conditional, ongoing crisis asserted)" if has_negated_clearance else ""
            return (
                SeverityLevel.CRITICAL,
                matched_critical,
                f"Matched critical keyword(s) {matched_critical} with active crisis assertion{reason_suffix}: preserved as CRITICAL",
            )

        if mentioning_clauses and all(_is_clause_cleared(c) for c in mentioning_clauses):
            return (
                SeverityLevel.INFO,
                matched_critical + (matched_cleared or ["해제"]),
                "Critical alert explicitly cleared without active event: downgraded to INFO",
            )

        if mentioning_clauses and all(_is_clause_drill(c) for c in mentioning_clauses) and not has_real_situation:
            return (
                SeverityLevel.CAUTION,
                matched_critical + (matched_drill or ["훈련"]),
                "Critical alert strictly identified as drill/exercise: downgraded to CAUTION",
            )

        return (
            SeverityLevel.CRITICAL,
            matched_critical,
            f"Matched critical crisis keyword: '{matched_critical[0]}'",
        )

    # If high keywords matched
    if matched_high:
        mentioning_clauses = [
            c for c in clauses
            if any(kw in c or kw.lower() in c.lower() for kw in matched_high)
        ]

        active_high = [
            c for c in mentioning_clauses
            if not _is_clause_cleared(c) and (not _is_clause_drill(c) or has_real_situation)
        ]

        if active_high:
            reason_suffix = " (clearance negated/conditional, ongoing crisis asserted)" if has_negated_clearance else ""
            return (
                SeverityLevel.HIGH,
                matched_high,
                f"Matched high keyword(s) {matched_high} with active crisis assertion{reason_suffix}: preserved as HIGH",
            )

        if mentioning_clauses and all(_is_clause_cleared(c) for c in mentioning_clauses):
            return (
                SeverityLevel.INFO,
                matched_high + (matched_cleared or ["해제"]),
                "High-level notice explicitly cleared without active event: downgraded to INFO",
            )

        if mentioning_clauses and all(_is_clause_drill(c) for c in mentioning_clauses) and not has_real_situation:
            return (
                SeverityLevel.CAUTION,
                matched_high + (matched_drill or ["훈련"]),
                "High-level activity strictly identified as drill/exercise: downgraded to CAUTION",
            )

        return (
            SeverityLevel.HIGH,
            matched_high,
            f"Matched high crisis keyword: '{matched_high[0]}'",
        )

    # 2-B. Cyber attack & data breach severity calibration (T18 Step 1)
    if base_incident_type in ("cyber_attack", "general_alert"):
        cyber_eval = _evaluate_cyber_severity(
            content_text,
            base_incident_type=base_incident_type,
        )
        if cyber_eval is not None:
            return cyber_eval

    # Check for general clearance or retraction when no critical/high keywords exist
    for mod in MODIFIERS_DOWNGRADE_TO_INFO:
        if mod in content_text or mod in lower:
            return (
                SeverityLevel.INFO,
                [mod],
                f"Routine informational clearance/retraction notice: '{mod}'",
            )

    # Check routine weather advisories (건조경보·건조주의보·풍랑주의보·대설주의보 등 -> LOW)
    # 단, 탈선·산불·태풍·호우 등 심각한 복합 재난 키워드가 없는 순수 일상 기상특보만 LOW로 분리한다.
    matched_routine_weather = [
        kw for kw in ROUTINE_WEATHER_ADVISORY_KEYWORDS if kw in content_text
    ]
    matched_caution: list[str] = [kw for kw in CAUTION_KEYWORDS if kw in content_text or kw.lower() in lower]
    non_generic_caution = [kw for kw in matched_caution if kw != "주의보"]
    residual_cue_text = content_text
    for kw in matched_routine_weather:
        residual_cue_text = residual_cue_text.replace(kw, " ")
    if (
        matched_routine_weather
        and not non_generic_caution
        and not any(cue in residual_cue_text for cue in _SERIOUS_WEATHER_OR_DISASTER_CUES)
    ):
        return (
            SeverityLevel.LOW,
            matched_routine_weather,
            f"Routine weather advisory classified as LOW: '{matched_routine_weather[0]}'",
        )

    # Check for caution keywords or drill
    if matched_caution:
        return (
            SeverityLevel.CAUTION,
            matched_caution,
            f"Matched caution keyword: '{matched_caution[0]}'",
        )

    # Fallback based on base_incident_type (or crisis keywords detected in content)
    eff_incident_type = base_incident_type
    fallback_terms: list[str] = [eff_incident_type]
    if eff_incident_type == "general_alert":
        from war_alarm.pipeline.normalizer import CIVILIAN_DRONE_EXCLUSION_KEYWORDS

        if "missile" in lower or "미사일" in content_text:
            eff_incident_type = "missile"
            fallback_terms = ["missile"]
        elif "air raid" in lower or "공습" in content_text:
            eff_incident_type = "air_raid"
            fallback_terms = ["air raid"]
        elif ("drone" in lower or "무인기" in content_text or "드론" in content_text) and not any(
            ex in content_text or ex in lower for ex in CIVILIAN_DRONE_EXCLUSION_KEYWORDS
        ):
            eff_incident_type = "border_clash"
            fallback_terms = ["drone"]

    if eff_incident_type == "major_fire" and is_minor_property_or_livestock_fire(content_text):
        return (
            SeverityLevel.LOW,
            fallback_terms,
            f"Minor livestock/rural property fire classified as LOW: '{eff_incident_type}'",
        )
    if eff_incident_type in ("air_raid", "nuclear_cbrn"):
        return SeverityLevel.HIGH, fallback_terms, f"Fallback severity for '{eff_incident_type}'"
    if eff_incident_type in (
        "missile",
        "satellite_launch",
        "border_clash",
        "evacuation",
        "military_exercise",
        "cyber_attack",
        "disease_outbreak",
        "market_shock",
        "natural_disaster",
        "major_fire",
    ):
        return SeverityLevel.CAUTION, fallback_terms, f"Fallback severity for '{eff_incident_type}'"

    return SeverityLevel.INFO, [], "Default informational severity"


def match_rule_matrix(
    verification: VerificationStatus,
    severity: SeverityLevel,
) -> tuple[str, AssessmentAction, str]:
    """Evaluate the 3-axis matrix and return (rule_id, action, reason).

    Follows PROJECT_GUIDELINE.md Section 6.2 strictly:
    - R001: OFFICIAL_CONFIRMED + CRITICAL -> URGENT_ALERT
    - R003: OFFICIAL_CONFIRMED + (HIGH or CAUTION) -> STANDARD_ALERT
    - R004: MULTI_SOURCE_CONFIRMED + CRITICAL -> URGENT_ALERT
            MULTI_SOURCE_CONFIRMED + HIGH -> STANDARD_ALERT
    - R005: SINGLE_SOURCE / UNVERIFIED -> LOG_ONLY (단일 출처의 미확인 군사 주장은 기록 전용, 긴급 알림 금지)
    - R000: Fallback informational / low severity -> LOG_ONLY
    """
    # R001: Official critical command / air raid
    if verification == VerificationStatus.OFFICIAL_CONFIRMED and severity == SeverityLevel.CRITICAL:
        return "R001", AssessmentAction.URGENT_ALERT, "Official confirmed critical crisis: urgent alert dispatched."

    # R003: Official safety command or disaster warning
    if verification == VerificationStatus.OFFICIAL_CONFIRMED and severity in (
        SeverityLevel.HIGH,
        SeverityLevel.CAUTION,
    ):
        return (
            "R003",
            AssessmentAction.STANDARD_ALERT,
            f"Official confirmed {severity.value} crisis notice: standard alert dispatched.",
        )

    # R004: Multi-source independent corroboration
    if verification == VerificationStatus.MULTI_SOURCE_CONFIRMED:
        if severity == SeverityLevel.CRITICAL:
            return (
                "R004",
                AssessmentAction.URGENT_ALERT,
                "Multi-source verified critical crisis: urgent alert dispatched.",
            )
        if severity == SeverityLevel.HIGH:
            return (
                "R004",
                AssessmentAction.STANDARD_ALERT,
                "Multi-source verified high crisis: standard alert dispatched.",
            )

    # R005: Unconfirmed or single-source military claims (strictly LOG_ONLY per Section 6.2 & Section 14.4)
    if verification in (VerificationStatus.SINGLE_SOURCE, VerificationStatus.UNVERIFIED):
        if severity in (SeverityLevel.CRITICAL, SeverityLevel.HIGH):
            return (
                "R005",
                AssessmentAction.LOG_ONLY,
                f"Single/unverified source with {severity.value} claims: logged only, urgent alert prohibited (R005).",
            )

    # R000: Standard logging for informational items
    return (
        "R000",
        AssessmentAction.LOG_ONLY,
        f"Routine informational or caution assessment ({verification.value}, {severity.value}): logged only.",
    )
