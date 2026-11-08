"""WGS84 coordinate registry and deterministic geo-resolver for the Korean Peninsula theater (T13).

Maps canonical and tactical crisis regions (NLL islands, DMZ frontier counties,
USFK installations, and metropolitan/provincial centers) to WGS84 (latitude, longitude)
coordinates without requiring database schema migrations.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Literal

from war_alarm.engine.rules import GLOBAL_UNASSIGNED_ROOT, resolve_canonical_root

# Maximum coordinate micro-jitter (in degrees, ~500m) applied when falling back
# from an unmapped sub-locality to a parent metropolitan/provincial coordinate.
MAX_JITTER_DEG: float = 0.005

# Default fallback center (Seoul metropolitan center) when explicitly requested
DEFAULT_KOREA_COORDINATES: tuple[float, float] = (37.5665, 126.9780)

LocationType = Literal["sea_area", "admin", "admin_north", "island", "facility", "military_site"]
# TODO: 'area' 폴리곤(Polygon) 지오메트리 렌더링은 추후 구현 예정 (현재 해역은 'representative' 대표 좌표로 동작)
PrecisionType = Literal["exact", "representative", "area"]


@dataclass(frozen=True)
class GazetteerEntry:
    """Canonical gazetteer entry for the Korean Peninsula crisis theater (T13 / B-1).

    Attributes:
        name: Canonical entity name.
        latitude: WGS84 latitude.
        longitude: WGS84 longitude.
        type: Geographic category ('sea_area', 'admin', 'admin_north', 'island', 'facility', 'military_site').
        precision: 'exact' for specific point facilities/small islands/launch sites,
                   'representative' for administrative centers (시·군·도) and sea area representative points,
                   'area' for polygon regions (TODO).
        description: Brief tactical description.
        source: Coordinate provenance (e.g. 'official_gazetteer', 'wikidata/...', 'csis_missile_threat').
        needs_review: True if the launch/facility coordinate is an area approximation requiring operator review.
        approved_en_labels: Operator-approved Wikidata English label(s) for this place, recorded verbatim.
            `scripts/verify_gazetteer_wikidata.py` accepts a Q-ID whose ko label is missing ONLY when the
            queried English label is an exact member of this tuple - no case folding, no whitespace
            normalization, and never a romanization the script derived on its own.

            Operator approval is required before adding an entry here. Approved so far (B'''-1):
              - 연포 -> 'Yonpo Airfield'  (Q17055735, 0.105 km from the recorded coordinate)
              - 온천 -> 'Onchon Air Base' (Q7092029,  0.878 km from the recorded coordinate)
            Any further entry needs the same explicit approval, recorded in the commit that adds it.
    """

    name: str
    latitude: float
    longitude: float
    type: LocationType
    precision: PrecisionType
    description: str = ""
    source: str = "official_gazetteer"
    needs_review: bool = False
    approved_en_labels: tuple[str, ...] = ()


# 한반도 전구 전략 거점 가제티어 레지스트리 (WGS84)
KOREA_THEATER_GAZETTEER: dict[str, GazetteerEntry] = {
    # 1. 서해 5도 및 주요 도서 (island) - 특정 도서 지점(exact), 군집은 representative
    "백령도": GazetteerEntry("백령도", 37.9692, 124.6304, "island", "exact", "서해 최북단 백령도"),
    "대청도": GazetteerEntry("대청도", 37.8306, 124.7072, "island", "exact", "서해 5도 대청도"),
    "소청도": GazetteerEntry("소청도", 37.7656, 124.7431, "island", "exact", "서해 5도 소청도"),
    "연평도": GazetteerEntry("연평도", 37.6653, 125.6968, "island", "exact", "연평도 해병대 및 전방"),
    "우도": GazetteerEntry("우도", 37.5986, 125.9983, "island", "exact", "서해 5도 우도"),
    "서해5도": GazetteerEntry("서해5도", 37.6653, 125.6968, "island", "representative", "서해 5도 군사 전구 대표점"),
    "강화도": GazetteerEntry("강화도", 37.7464, 126.4879, "island", "exact", "인천 강화도(교동도 포함)"),
    "울릉도": GazetteerEntry("울릉도", 37.4847, 130.9056, "island", "exact", "동해 울릉도"),
    "독도": GazetteerEntry("독도", 37.2425, 131.8669, "island", "exact", "동해 독도 경비대"),

    # 2. 주요 군사 기지 및 전술 거점 (facility, precision="exact") - 정식 명칭으로만 매칭
    "판문점": GazetteerEntry("판문점", 37.9560, 126.6769, "facility", "exact", "공동경비구역(JSA) 판문점"),
    "군사분계선": GazetteerEntry(
        "군사분계선", 38.0500, 127.0000, "military_site", "area",
        "군사분계선(MDL)·비무장지대(DMZ) 선·영역 (임시 대표점, 6단계 폴리곤/라인 구현 전)",
        source="wikidata/Q331990", needs_review=True,
    ),
    "캠프 험프리스": GazetteerEntry("캠프 험프리스", 36.9602, 127.0306, "facility", "exact", "주한미군사령부(평택시 팽성읍)"),
    "오산 공군기지": GazetteerEntry("오산 공군기지", 37.0906, 127.0304, "facility", "exact", "제7공군사령부/K-55(실제 소재지: 평택시 신장동)"),
    "군산 공군기지": GazetteerEntry("군산 공군기지", 35.9038, 126.6158, "facility", "exact", "제8전투비행단(군산시 옥서면)"),
    "캠프 케이시": GazetteerEntry("캠프 케이시", 37.9275, 127.0549, "facility", "exact", "미2사단 기지(동두천시 보산동)"),
    "캠프 캐롤": GazetteerEntry("캠프 캐롤", 35.9906, 128.4192, "facility", "exact", "주한미군 군수기지(칠곡군 왜관읍)"),

    # 3. 해상 전구 (sea_area, precision="representative")
    # TODO: 추후 폴리곤(area) 지원 시 precision="area"로 전환
    "동해": GazetteerEntry("동해", 38.2000, 130.0000, "sea_area", "representative", "동해 해상 전구 대표 위치"),
    "서해": GazetteerEntry("서해", 36.5000, 125.5000, "sea_area", "representative", "서해 해상 전구 대표 위치"),
    "남해": GazetteerEntry("남해", 34.2000, 128.2000, "sea_area", "representative", "남해 해상 전구 대표 위치"),

    # 4. 시·군·읍 행정구역 중심점 (admin, precision="representative")
    "평택": GazetteerEntry("평택", 36.9921, 127.1129, "admin", "representative", "경기도 평택시청"),
    "오산": GazetteerEntry("오산", 37.1498, 127.0772, "admin", "representative", "경기도 오산시청"),
    "군산": GazetteerEntry("군산", 35.9677, 126.7366, "admin", "representative", "전북특별자치도 군산시청"),
    "동두천": GazetteerEntry("동두천", 37.9035, 127.0605, "admin", "representative", "경기도 동두천시청"),
    "왜관": GazetteerEntry("왜관", 35.9953, 128.4017, "admin", "representative", "경상북도 칠곡군청(왜관읍)"),
    "김포": GazetteerEntry("김포", 37.6152, 126.7155, "admin", "representative", "경기도 김포시청"),
    "파주": GazetteerEntry("파주", 37.7599, 126.7799, "admin", "representative", "경기도 파주시청"),
    "연천": GazetteerEntry("연천", 38.0964, 127.0754, "admin", "representative", "경기도 연천군청"),
    "철원": GazetteerEntry("철원", 38.1468, 127.3134, "admin", "representative", "강원특별자치도 철원군청"),
    "화천": GazetteerEntry("화천", 38.1062, 127.7082, "admin", "representative", "강원특별자치도 화천군청"),
    "양구": GazetteerEntry("양구", 38.1097, 127.9897, "admin", "representative", "강원특별자치도 양구군청"),
    "인제": GazetteerEntry("인제", 38.0697, 128.1704, "admin", "representative", "강원특별자치도 인제군청"),
    "강원 고성": GazetteerEntry("강원 고성", 38.3806, 128.4678, "admin", "representative", "강원특별자치도 고성군청"),
    "경남 고성": GazetteerEntry("경남 고성", 34.9754, 128.3235, "admin", "representative", "경상남도 고성군청"),
    "동해시": GazetteerEntry("동해시", 37.5247, 129.1143, "admin", "representative", "강원특별자치도 동해시청"),
    "남해군": GazetteerEntry("남해군", 34.8377, 127.8924, "admin", "representative", "경상남도 남해군청"),
    "화성시": GazetteerEntry("화성시", 37.1995, 126.8315, "admin", "representative", "경기도 화성시청"),

    # 5. 광역 자치단체 중심 (admin, precision="representative")
    "서울": GazetteerEntry("서울", 37.5665, 126.9780, "admin", "representative", "서울특별시청"),
    "인천": GazetteerEntry("인천", 37.4563, 126.7052, "admin", "representative", "인천광역시청"),
    "경기": GazetteerEntry("경기", 37.2750, 127.0094, "admin", "representative", "경기도청"),
    "강원": GazetteerEntry("강원", 37.8854, 127.7298, "admin", "representative", "강원특별자치도청"),
    "대전": GazetteerEntry("대전", 36.3504, 127.3845, "admin", "representative", "대전광역시청"),
    "대구": GazetteerEntry("대구", 35.8714, 128.6014, "admin", "representative", "대구광역시청"),
    "부산": GazetteerEntry("부산", 35.1796, 129.0756, "admin", "representative", "부산광역시청"),
    "광주": GazetteerEntry("광주", 35.1595, 126.8526, "admin", "representative", "광주광역시청"),
    "제주": GazetteerEntry("제주", 33.4996, 126.5312, "admin", "representative", "제주특별자치도청"),
    "울산": GazetteerEntry("울산", 35.5384, 129.3114, "admin", "representative", "울산광역시청"),
    "세종": GazetteerEntry("세종", 36.4800, 127.2890, "admin", "representative", "세종특별자치시청"),
    "충북": GazetteerEntry("충북", 36.6357, 127.4912, "admin", "representative", "충청북도청"),
    "충남": GazetteerEntry("충남", 36.6588, 126.6728, "admin", "representative", "충청남도청"),
    "전북": GazetteerEntry("전북", 35.8204, 127.1088, "admin", "representative", "전북특별자치도청"),
    "전남": GazetteerEntry("전남", 34.8161, 126.4629, "admin", "representative", "전라남도청"),
    "경북": GazetteerEntry("경북", 36.5760, 128.5056, "admin", "representative", "경상북도청"),
    "경남": GazetteerEntry("경남", 35.2383, 128.6922, "admin", "representative", "경상남도청"),

    # 6. 북한 도 단위·직할시·특별시 행정구역 (admin_north, precision="representative") - B-1 / B'-1 / B''-4
    "평양": GazetteerEntry(
        "평양", 39.0194, 125.7381, "admin_north", "representative",
        "평양직할시 중심", source="wikidata/Q18808", needs_review=False,
    ),
    "평안남도": GazetteerEntry(
        "평안남도", 39.2464, 125.8719, "admin_north", "representative",
        "평안남도(평성시) 대표점", source="unverified", needs_review=True,
    ),
    "평안북도": GazetteerEntry(
        "평안북도", 40.1006, 124.3981, "admin_north", "representative",
        "평안북도(신의주시) 대표점", source="wikidata/Q109348", needs_review=False,
    ),
    "황해남도": GazetteerEntry(
        "황해남도", 38.0406, 125.7147, "admin_north", "representative",
        "황해남도(해주시) 대표점", source="wikidata/Q626052", needs_review=False,
    ),
    "황해북도": GazetteerEntry(
        "황해북도", 38.5072, 125.7558, "admin_north", "representative",
        "황해북도(사리원시) 대표점", source="wikidata/Q109342", needs_review=False,
    ),
    "강원도(북)": GazetteerEntry(
        "강원도(북)", 39.1528, 127.4436, "admin_north", "representative",
        "북한 강원도(원산시) 대표점", source="unverified", needs_review=True,
    ),
    "함경남도": GazetteerEntry(
        "함경남도", 39.9183, 127.5364, "admin_north", "representative",
        "함경남도(함흥시) 대표점", source="unverified", needs_review=True,
    ),
    "함경북도": GazetteerEntry(
        "함경북도", 41.7956, 129.7758, "admin_north", "representative",
        "함경북도(청진시) 대표점", source="unverified", needs_review=True,
    ),
    "자강도": GazetteerEntry(
        "자강도", 40.9695, 126.5852, "admin_north", "representative",
        "자강도(강계시) 대표점", source="wikidata/Q272406", needs_review=False,
    ),
    "양강도": GazetteerEntry(
        "양강도", 41.4017, 128.1778, "admin_north", "representative",
        "양강도(혜산시) 대표점", source="unverified", needs_review=True,
    ),
    "라선": GazetteerEntry(
        "라선", 42.3450, 130.3844, "admin_north", "representative",
        "라선특별시(나진·선봉) 대표점", source="wikidata/Q221734", needs_review=False,
    ),

    # 7. 북한 미사일 발사장·핵시설·비행장·군항·군사거점 (military_site) - B-1 / B'-1 / B'-2 / B''-4
    "순안": GazetteerEntry(
        "순안", 39.2241, 125.6702, "military_site", "exact",
        "평양 순안국제비행장(순안 일대 미사일 발사지)", source="wikidata/Q491767", needs_review=False,
    ),
    "동창리": GazetteerEntry(
        "동창리", 39.6601, 124.7053, "military_site", "exact",
        "평북 철산군 동창리 서해위성발사장", source="wikidata/Q377158", needs_review=False,
    ),
    "풍계리": GazetteerEntry(
        "풍계리", 41.2797, 129.0869, "military_site", "exact",
        "함북 길주군 풍계리 핵실험장", source="wikidata/Q16256499", needs_review=False,
    ),
    "영변": GazetteerEntry(
        "영변", 39.7958, 125.7547, "military_site", "exact",
        "평북 영변(녕변) 원자력연구소 핵시설 단지", source="wikidata/Q499004", needs_review=False,
    ),
    "신포": GazetteerEntry(
        "신포", 40.0258, 128.1889, "military_site", "representative",
        "함남 신포시·신포 조선소 일대(SLBM·잠수함 시험기지)", source="unverified", needs_review=True,
    ),
    "원산": GazetteerEntry(
        "원산", 39.1672, 127.4856, "military_site", "representative",
        "강원도(북) 원산시·갈마비행장·호도반도 일대", source="wikidata/Q109374", needs_review=False,
    ),
    "선덕": GazetteerEntry(
        "선덕", 39.7475, 127.4739, "military_site", "exact",
        "함남 정평군 선덕비행장", source="wikidata/Q708499", needs_review=False,
    ),
    "연포": GazetteerEntry(
        "연포", 39.7897, 127.5358, "military_site", "exact",
        "함남 함주군 연포 일대(구 연포비행장)", source="wikidata/Q17055735", needs_review=False,
        approved_en_labels=("Yonpo Airfield",),
    ),
    "온천": GazetteerEntry(
        "온천", 38.9022, 125.2361, "military_site", "representative",
        "평남 온천군·온천비행장 일대", source="wikidata/Q7092029", needs_review=False,
        approved_en_labels=("Onchon Air Base",),
    ),
    "장연": GazetteerEntry(
        "장연", 38.2508, 125.0961, "military_site", "representative",
        "황남 장연군 일대 미사일 발사지(군 중심 근사)", source="unverified", needs_review=True,
    ),
    "삭주": GazetteerEntry(
        "삭주", 40.3917, 125.0489, "military_site", "representative",
        "평북 삭주군 수풍·천마 일대 미사일 기지(군 중심 대표점)", source="wikidata/Q225068", needs_review=False,
    ),
    "구성": GazetteerEntry(
        "구성", 39.9814, 125.2500, "military_site", "representative",
        "평북 구성시·방현비행장 일대 미사일 시험장", source="wikidata/Q431845", needs_review=False,
    ),
    "태천": GazetteerEntry(
        "태천", 39.9261, 125.4831, "military_site", "representative",
        "평북 태천군 일대 발사지·핵관련 시설(군 중심 대표점)", source="wikidata/Q706060", needs_review=False,
    ),
    "무수단리": GazetteerEntry(
        "무수단리", 40.8556, 129.6658, "military_site", "exact",
        "함북 화대군 무수단리 동해위성발사장", source="wikidata/Q136547814", needs_review=False,
    ),
    "강계": GazetteerEntry(
        "강계", 40.9695, 126.5852, "military_site", "representative",
        "자강도 강계시 군수공업·미사일 발사지(시 중심 대표점)", source="wikidata/Q489825", needs_review=False,
    ),
    "무평리": GazetteerEntry(
        "무평리", 40.6694, 126.3414, "military_site", "representative",
        "자강도 전천군 무평리 일대 미사일 발사지(일대 근사)", source="unverified", needs_review=True,
    ),
    "회창": GazetteerEntry(
        "회창", 39.1047, 126.3536, "military_site", "representative",
        "평남 회창군 일대 미사일 기지(군 중심 근사)", source="unverified", needs_review=True,
    ),
    "중강": GazetteerEntry(
        "중강", 41.7878, 126.8672, "military_site", "representative",
        "자강도 중강군(중강진) 일대 미사일 기지(군 중심 근사)", source="unverified", needs_review=True,
    ),
    "삼지연": GazetteerEntry(
        "삼지연", 41.8058, 128.3136, "military_site", "representative",
        "양강도 삼지연시·삼지연비행장 일대", source="wikidata/Q700618", needs_review=False,
    ),
    "김책": GazetteerEntry(
        "김책", 40.6689, 129.1897, "military_site", "representative",
        "함북 김책시(성진) 일대 미사일 발사지(시 중심 대표점)", source="wikidata/Q714873", needs_review=False,
    ),
    "청진": GazetteerEntry(
        "청진", 41.7956, 129.7758, "military_site", "representative",
        "함북 청진시 일대 군사거점(시 중심 대표점)", source="wikidata/Q109336", needs_review=False,
    ),
    "북창": GazetteerEntry(
        "북창", 39.5047, 126.0669, "military_site", "representative",
        "평남 북창군·북창비행장 일대", source="unverified", needs_review=True,
    ),
    "수안": GazetteerEntry(
        "수안", 38.7042, 126.3458, "military_site", "representative",
        "황북 수안군 일대 미사일 발사지(군 중심 근사)", source="unverified", needs_review=True,
    ),
    "곡산": GazetteerEntry(
        "곡산", 38.7819, 126.6664, "military_site", "representative",
        "황북 곡산군 일대 미사일 기지(군 중심 대표점)", source="wikidata/Q213406", needs_review=False,
    ),
    "황주": GazetteerEntry(
        "황주", 38.6542, 125.7897, "military_site", "representative",
        "황북 황주군·황주비행장 일대", source="unverified", needs_review=True,
    ),
    "중화": GazetteerEntry(
        "중화", 38.8644, 125.8031, "military_site", "representative",
        "평양(황북 접경) 중화군 일대 미사일 발사지(군 중심 대표점)", source="wikidata/Q704949", needs_review=False,
    ),
    "통천": GazetteerEntry(
        "통천", 38.9536, 127.8917, "military_site", "representative",
        "강원도(북) 통천군 일대 미사일 발사지(군 중심 대표점)", source="wikidata/Q487587", needs_review=False,
    ),
    "장전": GazetteerEntry(
        "장전", 38.7381, 128.1869, "military_site", "representative",
        "강원도(북) 고성군 장전항 해군기지 일대(근사)", source="unverified", needs_review=True,
    ),
    "개성": GazetteerEntry(
        "개성", 37.9708, 126.5519, "military_site", "representative",
        "개성특별시(개성공단·남북공동연락사무소) 중심 대표점", source="wikidata/Q109079", needs_review=False,
    ),
    "남포": GazetteerEntry(
        "남포", 38.7375, 125.4078, "military_site", "representative",
        "남포특별시 서해함대사령부·잠수함 기지(시 중심 대표점)", source="wikidata/Q109386", needs_review=False,
    ),
    "해주": GazetteerEntry(
        "해주", 38.0406, 125.7147, "military_site", "representative",
        "황남 해주시 해군기지(시 중심 대표점)", source="wikidata/Q714865", needs_review=False,
    ),
    "장산곶": GazetteerEntry(
        "장산곶", 38.1333, 124.6667, "military_site", "representative",
        "황남 룡연군 장산곶 해안포 기지(곶 대표점)", source="wikidata/Q5046800", needs_review=False,
    ),
}

# 하위 호환 좌표 사전: dict[str, tuple[float, float]]
KOREA_THEATER_COORDINATES: dict[str, tuple[float, float]] = {
    entry.name: (entry.latitude, entry.longitude)
    for entry in KOREA_THEATER_GAZETTEER.values()
}

# Direct synonyms and administrative suffixes that map 1-to-1 to a key in KOREA_THEATER_GAZETTEER
# 주의: 단독 "강화" 및 "인천 강화"는 동음이의어(强化) 오탐 방지를 위해 화이트리스트("강화도", "강화군", "강화읍", "인천 강화도", "인천 강화군", "인천 강화읍", "교동도")만 허용
DIRECT_REGION_ALIASES: dict[str, str] = {
    "백령": "백령도",
    "백령면": "백령도",
    "연평": "연평도",
    "소연평도": "연평도",
    "대청도": "대청도",
    "소대청도": "대청도",
    "소청": "소청도",
    "서해 5도": "서해5도",
    "강화도": "강화도",
    "강화군": "강화도",
    "강화읍": "강화도",
    "인천 강화도": "강화도",
    "인천 강화군": "강화도",
    "인천 강화읍": "강화도",
    "교동도": "강화도",
    "김포시": "김포",
    "파주시": "파주",
    "판문점(jsa)": "판문점",
    "공동경비구역": "판문점",
    "panmunjom": "판문점",
    "joint security area": "판문점",
    "jsa": "판문점",
    "비무장지대": "군사분계선",
    "mdl": "군사분계선",
    "dmz": "군사분계선",
    "연천군": "연천",
    "철원군": "철원",
    "화천군": "화천",
    "양구군": "양구",
    "인제군": "인제",
    "강원 고성": "강원 고성",
    "강원도 고성": "강원 고성",
    "강원 고성군": "강원 고성",
    "고성(강원)": "강원 고성",
    "경남 고성": "경남 고성",
    "경남 고성군": "경남 고성",
    "경상남도 고성군": "경남 고성",
    "고성(경남)": "경남 고성",
    "남해군": "남해군",
    "경남 남해": "남해군",
    "남해읍": "남해군",
    "화성시": "화성시",
    "화성시청": "화성시",
    "경기 화성": "화성시",
    # 도시(행정구역) 별칭
    "평택시": "평택",
    "평택시청": "평택",
    "경기 평택": "평택",
    "pyeongtaek": "평택",
    "오산시": "오산",
    "오산시청": "오산",
    "경기 오산": "오산",
    "osan": "오산",
    "군산시": "군산",
    "군산시청": "군산",
    "전북 군산": "군산",
    "kunsan": "군산",
    "gunsan": "군산",
    "동두천시": "동두천",
    "동두천시청": "동두천",
    "경기 동두천": "동두천",
    "dongducheon": "동두천",
    "왜관읍": "왜관",
    "칠곡 왜관": "왜관",
    "waegwan": "왜관",
    # 군사시설(facility) 정식 명칭 별칭
    "캠프 험프리스": "캠프 험프리스",
    "캠프험프리스": "캠프 험프리스",
    "험프리스 기지": "캠프 험프리스",
    "camp humphreys": "캠프 험프리스",
    "usag humphreys": "캠프 험프리스",
    "오산 공군기지": "오산 공군기지",
    "오산공군기지": "오산 공군기지",
    "오산기지": "오산 공군기지",
    "오산 미군기지": "오산 공군기지",
    "osan air base": "오산 공군기지",
    "osan ab": "오산 공군기지",
    "군산 공군기지": "군산 공군기지",
    "군산공군기지": "군산 공군기지",
    "군산기지": "군산 공군기지",
    "군산 미군기지": "군산 공군기지",
    "kunsan air base": "군산 공군기지",
    "kunsan ab": "군산 공군기지",
    "캠프 케이시": "캠프 케이시",
    "캠프케이시": "캠프 케이시",
    "캠프 호비": "캠프 케이시",
    "camp casey": "캠프 케이시",
    "camp hovey": "캠프 케이시",
    "캠프 캐롤": "캠프 캐롤",
    "캠프캐롤": "캠프 캐롤",
    "camp carroll": "캠프 캐롤",
    # 도서·해역·광역 별칭
    "울릉": "울릉도",
    "울릉군": "울릉도",
    "동해상": "동해",
    "동해안": "동해",
    "east sea": "동해",
    "sea of japan": "동해",
    "서해상": "서해",
    "서해안": "서해",
    "yellow sea": "서해",
    "남해상": "남해",
    "남해안": "남해",
    "동해항": "동해시",
    "묵호항": "동해시",
    "묵호": "동해시",
    "서울특별시": "서울",
    "서울/수도권": "서울",
    " 수도권": "서울",
    "수도권": "서울",
    "seoul": "서울",
    "인천광역시": "인천",
    "incheon": "인천",
    "경기도": "경기",
    "gyeonggi": "경기",
    "강원도": "강원",
    "강원특별자치도": "강원",
    "gangwon": "강원",
    "대전광역시": "대전",
    "대구광역시": "대구",
    "daegu": "대구",
    "부산광역시": "부산",
    "busan": "부산",
    "광주광역시": "광주",
    "제주도": "제주",
    "제주특별자치도": "제주",
    "울산광역시": "울산",
    "세종특별자치시": "세종",
    "충청북도": "충북",
    "충청남도": "충남",
    "전라북도": "전북",
    "전북특별자치도": "전북",
    "전라남도": "전남",
    "경상북도": "경북",
    "경상남도": "경남",
    # 북한 도 단위·직할시·특별시 별칭 (admin_north) - B-1
    "평양직할시": "평양",
    "평양시": "평양",
    "pyongyang": "평양",
    "평남": "평안남도",
    "south pyongan": "평안남도",
    "평북": "평안북도",
    "north pyongan": "평안북도",
    "황남": "황해남도",
    "south hwanghae": "황해남도",
    "황북": "황해북도",
    "north hwanghae": "황해북도",
    "북한 강원도": "강원도(북)",
    "북 강원도": "강원도(북)",
    "함남": "함경남도",
    "south hamgyong": "함경남도",
    "함북": "함경북도",
    "north hamgyong": "함경북도",
    "자강": "자강도",
    "chagang": "자강도",
    "양강": "양강도",
    "량강도": "양강도",
    "량강": "양강도",
    "ryanggang": "양강도",
    "라선특별시": "라선",
    "라선시": "라선",
    "나선": "라선",
    "나진": "라선",
    "선봉": "라선",
    "rason": "라선",
    # 북한 미사일 발사장·핵시설·비행장·군항·군사거점 별칭 (military_site) - B-1
    "평양 순안": "순안",
    "순안 일대": "순안",
    "순안비행장": "순안",
    "순안공항": "순안",
    "순안국제공항": "순안",
    "평양국제비행장": "순안",
    "sunan": "순안",
    "철산군 동창리": "동창리",
    "평북 동창리": "동창리",
    "서해위성발사장": "동창리",
    "소해위성발사장": "동창리",
    "sohae": "동창리",
    "tongchang-ri": "동창리",
    "dongchang-ri": "동창리",
    "길주군 풍계리": "풍계리",
    "함북 풍계리": "풍계리",
    "풍계리 핵실험장": "풍계리",
    "punggye-ri": "풍계리",
    "punggyeri": "풍계리",
    "녕변": "영변",
    "영변 핵시설": "영변",
    "녕변 핵시설": "영변",
    "yongbyon": "영변",
    "신포 일대": "신포",
    "신포시": "신포",
    "신포 조선소": "신포",
    "신포조선소": "신포",
    "sinpo": "신포",
    "원산시": "원산",
    "원산 일대": "원산",
    "원산 갈마": "원산",
    "갈마비행장": "원산",
    "갈마반도": "원산",
    "호도반도": "원산",
    "wonsan": "원산",
    "kalma": "원산",
    "hodo peninsula": "원산",
    "선덕 일대": "선덕",
    "선덕비행장": "선덕",
    "정평군 선덕": "선덕",
    "sondok": "선덕",
    "seondeok": "선덕",
    "연포 일대": "연포",
    "연포비행장": "연포",
    "함주군 연포": "연포",
    "yonpo": "연포",
    "yeonpo": "연포",
    "온천군": "온천",
    "온천 일대": "온천",
    "온천비행장": "온천",
    "평남 온천": "온천",
    "onchon": "온천",
    "장연군": "장연",
    "장연 일대": "장연",
    "황남 장연": "장연",
    "changyon": "장연",
    "jangyeon": "장연",
    "삭주군": "삭주",
    "삭주 일대": "삭주",
    "평북 삭주": "삭주",
    "sakju": "삭주",
    "구성시": "구성",
    "구성 일대": "구성",
    "평북 구성": "구성",
    "방현비행장": "구성",
    "방현": "구성",
    "kusong": "구성",
    "guseong": "구성",
    "panghyon": "구성",
    "태천군": "태천",
    "태천 일대": "태천",
    "평북 태천": "태천",
    "taechon": "태천",
    "화대군 무수단리": "무수단리",
    "동해위성발사장": "무수단리",
    "무수단": "무수단리",
    "musudan-ri": "무수단리",
    "tonghae satellite launching ground": "무수단리",
    "강계시": "강계",
    "강계 일대": "강계",
    "자강도 강계": "강계",
    "kanggye": "강계",
    "전천군 무평리": "무평리",
    "자강도 무평리": "무평리",
    "무평리 일대": "무평리",
    "mupyong-ri": "무평리",
    "회창군": "회창",
    "회창 일대": "회창",
    "평남 회창": "회창",
    "hoechang": "회창",
    "중강군": "중강",
    "중강진": "중강",
    "중강 일대": "중강",
    "자강도 중강": "중강",
    "chunggang": "중강",
    "삼지연시": "삼지연",
    "삼지연군": "삼지연",
    "삼지연 일대": "삼지연",
    "삼지연비행장": "삼지연",
    "samjiyon": "삼지연",
    "김책시": "김책",
    "김책 일대": "김책",
    "함북 김책": "김책",
    "kimchaek": "김책",
    "청진시": "청진",
    "청진 일대": "청진",
    "함북 청진": "청진",
    "chongjin": "청진",
    "북창군": "북창",
    "북창 일대": "북창",
    "북창비행장": "북창",
    "평남 북창": "북창",
    "pukchang": "북창",
    "bukchang": "북창",
    "수안군": "수안",
    "수안 일대": "수안",
    "황북 수안": "수안",
    "suan": "수안",
    "곡산군": "곡산",
    "곡산 일대": "곡산",
    "황북 곡산": "곡산",
    "koksan": "곡산",
    "황주군": "황주",
    "황주 일대": "황주",
    "황주비행장": "황주",
    "황북 황주": "황주",
    "hwangju": "황주",
    "중화군": "중화",
    "중화 일대": "중화",
    "평양 중화": "중화",
    "chunghwa": "중화",
    "통천군": "통천",
    "통천 일대": "통천",
    "북 강원도 통천": "통천",
    "tongchon": "통천",
    "장전항": "장전",
    "장전 일대": "장전",
    "북한 고성군 장전": "장전",
    "북 고성 장전": "장전",
    "changjon": "장전",
    "개성시": "개성",
    "개성특별시": "개성",
    "개성공단": "개성",
    "개성 일대": "개성",
    "kaesong": "개성",
    "gaeseong": "개성",
    "남포시": "남포",
    "남포특별시": "남포",
    "남포 일대": "남포",
    "남포항": "남포",
    "nampo": "남포",
    "해주시": "해주",
    "해주항": "해주",
    "해주만": "해주",
    "해주 일대": "해주",
    "haeju": "해주",
    "장산곶 일대": "장산곶",
    "룡연군 장산곶": "장산곶",
    "changsangot": "장산곶",
}

_BROAD_PROVINCIAL_REGIONS: frozenset[str] = frozenset(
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
        # 북한 광역·직할시 대표점 (구체적 군사 거점이 함께 등장하면 구체 거점으로 세분화)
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


def compute_coordinate_jitter(
    seed_key: str | int,
    *,
    max_delta: float = MAX_JITTER_DEG,
) -> tuple[float, float]:
    """Compute a deterministic, non-zero (dlat, dlon) offset bounded within [-max_delta, +max_delta].

    Uses SHA-256 so that identical seed inputs always produce identical offsets across processes.
    """
    digest = hashlib.sha256(str(seed_key).encode("utf-8")).digest()
    raw_lat = int.from_bytes(digest[:4], byteorder="big", signed=False)
    raw_lon = int.from_bytes(digest[4:8], byteorder="big", signed=False)

    # Normalize to [-1.0, 1.0]
    unit_lat = (raw_lat / 0xFFFFFFFF) * 2.0 - 1.0
    unit_lon = (raw_lon / 0xFFFFFFFF) * 2.0 - 1.0

    # Guarantee non-zero offset so fallback markers do not stack identically on parent center
    if abs(unit_lat) < 0.1:
        unit_lat = 0.25 if unit_lat >= 0 else -0.25
    if abs(unit_lon) < 0.1:
        unit_lon = -0.25 if unit_lon < 0 else 0.25

    return round(unit_lat * max_delta, 6), round(unit_lon * max_delta, 6)


def _refine_from_text_hint(text_hint: str) -> str | None:
    """Extract a specific tactical locality/facility/island/sea_area from text_hint via RecordNormalizer."""
    from war_alarm.pipeline.normalizer import RecordNormalizer

    primary, _ = RecordNormalizer._extract_regions(text_hint)
    if primary and primary not in _BROAD_PROVINCIAL_REGIONS and primary in KOREA_THEATER_COORDINATES:
        return primary
    return None


def get_gazetteer_entry(key: str | None) -> GazetteerEntry | None:
    """Retrieve the canonical GazetteerEntry for a region name or alias."""
    if not key:
        return None
    clean = key.strip()
    if clean in KOREA_THEATER_GAZETTEER:
        return KOREA_THEATER_GAZETTEER[clean]
    alias = DIRECT_REGION_ALIASES.get(clean) or DIRECT_REGION_ALIASES.get(clean.lower())
    if alias and alias in KOREA_THEATER_GAZETTEER:
        return KOREA_THEATER_GAZETTEER[alias]
    return None


def resolve_coordinate_details(
    region: str | None = None,
    *,
    text_hint: str | None = None,
    jitter_seed: str | int | None = None,
    fallback_to_default: bool = False,
) -> tuple[float, float, PrecisionType, bool, str] | None:
    """Resolve a region string to `(latitude, longitude, precision, needs_review, coord_source)` (B''-4)."""
    clean = (region or "").strip()
    if clean in ("미지정", "unassigned", GLOBAL_UNASSIGNED_ROOT):
        clean = ""

    # 1. Optional tactical refinement from text_hint when region is empty or broad province
    if text_hint and (not clean or clean in _BROAD_PROVINCIAL_REGIONS or DIRECT_REGION_ALIASES.get(clean) in _BROAD_PROVINCIAL_REGIONS):
        refined = _refine_from_text_hint(text_hint)
        if refined and refined in KOREA_THEATER_GAZETTEER:
            entry = KOREA_THEATER_GAZETTEER[refined]
            base_lat, base_lon = entry.latitude, entry.longitude
            if jitter_seed is not None:
                dlat, dlon = compute_coordinate_jitter(f"{refined}:{jitter_seed}")
                return round(base_lat + dlat, 6), round(base_lon + dlon, 6), entry.precision, entry.needs_review, entry.source
            return base_lat, base_lon, entry.precision, entry.needs_review, entry.source

    # 2. Direct coordinate registry match
    if clean in KOREA_THEATER_GAZETTEER:
        entry = KOREA_THEATER_GAZETTEER[clean]
        base_lat, base_lon = entry.latitude, entry.longitude
        if jitter_seed is not None:
            dlat, dlon = compute_coordinate_jitter(f"{clean}:{jitter_seed}")
            return round(base_lat + dlat, 6), round(base_lon + dlon, 6), entry.precision, entry.needs_review, entry.source
        return base_lat, base_lon, entry.precision, entry.needs_review, entry.source

    # 3. Direct alias match
    alias_key = DIRECT_REGION_ALIASES.get(clean) or DIRECT_REGION_ALIASES.get(clean.lower())
    if alias_key and alias_key in KOREA_THEATER_GAZETTEER:
        entry = KOREA_THEATER_GAZETTEER[alias_key]
        base_lat, base_lon = entry.latitude, entry.longitude
        if jitter_seed is not None:
            dlat, dlon = compute_coordinate_jitter(f"{alias_key}:{jitter_seed}")
            return round(base_lat + dlat, 6), round(base_lon + dlon, 6), entry.precision, entry.needs_review, entry.source
        return base_lat, base_lon, entry.precision, entry.needs_review, entry.source

    # 4. Fallback for unmapped sub-regions (e.g., "포천시", "강원도 홍천군", "옹진군")
    matched_entry: GazetteerEntry | None = None
    if clean:
        canonical_root = resolve_canonical_root(clean)
        if canonical_root != GLOBAL_UNASSIGNED_ROOT and canonical_root in KOREA_THEATER_GAZETTEER:
            matched_entry = KOREA_THEATER_GAZETTEER[canonical_root]

    if matched_entry is None and clean:
        from war_alarm.pipeline.normalizer import RecordNormalizer

        extracted_primary, _ = RecordNormalizer._extract_regions(clean)
        if extracted_primary and extracted_primary in KOREA_THEATER_GAZETTEER:
            matched_entry = KOREA_THEATER_GAZETTEER[extracted_primary]

    if matched_entry is None:
        if not fallback_to_default:
            return None
        base_coord = DEFAULT_KOREA_COORDINATES
        seed_token = f"{clean or '__unassigned__'}:{jitter_seed if jitter_seed is not None else ''}"
        dlat, dlon = compute_coordinate_jitter(seed_token, max_delta=MAX_JITTER_DEG)
        return round(base_coord[0] + dlat, 6), round(base_coord[1] + dlon, 6), "representative", False, "official_gazetteer"

    seed_token = f"{clean or '__unassigned__'}:{jitter_seed if jitter_seed is not None else ''}"
    dlat, dlon = compute_coordinate_jitter(seed_token, max_delta=MAX_JITTER_DEG)
    return (
        round(matched_entry.latitude + dlat, 6),
        round(matched_entry.longitude + dlon, 6),
        matched_entry.precision,
        matched_entry.needs_review,
        matched_entry.source,
    )


def resolve_coordinates(
    region: str | None = None,
    *,
    text_hint: str | None = None,
    jitter_seed: str | int | None = None,
    fallback_to_default: bool = False,
) -> tuple[float, float] | None:
    """Resolve a region string to WGS84 (latitude, longitude) coordinates."""
    details = resolve_coordinate_details(
        region,
        text_hint=text_hint,
        jitter_seed=jitter_seed,
        fallback_to_default=fallback_to_default,
    )
    if details is None:
        return None
    return details[0], details[1]
