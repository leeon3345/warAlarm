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

LocationType = Literal[
    "sea_area",
    "admin",
    "admin_north",
    "island",
    "facility",
    "military_site",
    "global_chokepoint",
    "global_hub",
]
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
    "수원": GazetteerEntry("수원", 37.2636, 127.0286, "admin", "representative", "경기도 수원시청"),
    "안양": GazetteerEntry("안양", 37.3943, 126.9568, "admin", "representative", "경기도 안양시청"),
    "성남": GazetteerEntry("성남", 37.4201, 127.1265, "admin", "representative", "경기도 성남시청"),
    "용인": GazetteerEntry("용인", 37.2411, 127.1776, "admin", "representative", "경기도 용인시청"),
    "부천": GazetteerEntry("부천", 37.5034, 126.7660, "admin", "representative", "경기도 부천시청"),
    "안산": GazetteerEntry("안산", 37.3219, 126.8309, "admin", "representative", "경기도 안산시청"),
    "고양": GazetteerEntry("고양", 37.6584, 126.8320, "admin", "representative", "경기도 고양시청"),
    "남양주": GazetteerEntry("남양주", 37.6360, 127.2165, "admin", "representative", "경기도 남양주시청"),
    "시흥": GazetteerEntry("시흥", 37.3800, 126.8029, "admin", "representative", "경기도 시흥시청"),
    "의정부": GazetteerEntry("의정부", 37.7381, 127.0337, "admin", "representative", "경기도 의정부시청"),
    "광명": GazetteerEntry("광명", 37.4786, 126.8644, "admin", "representative", "경기도 광명시청"),
    "하남": GazetteerEntry("하남", 37.5393, 127.2149, "admin", "representative", "경기도 하남시청"),
    "이천": GazetteerEntry("이천", 37.2723, 127.4350, "admin", "representative", "경기도 이천시청"),
    "군포": GazetteerEntry("군포", 37.3617, 126.9352, "admin", "representative", "경기도 군포시청"),
    "양주": GazetteerEntry("양주", 37.7853, 127.0458, "admin", "representative", "경기도 양주시청"),
    "춘천": GazetteerEntry("춘천", 37.8813, 127.7298, "admin", "representative", "강원특별자치도 춘천시청"),
    "원주": GazetteerEntry("원주", 37.3422, 127.9202, "admin", "representative", "강원특별자치도 원주시청"),
    "강릉": GazetteerEntry("강릉", 37.7519, 128.8761, "admin", "representative", "강원특별자치도 강릉시청"),
    "속초": GazetteerEntry("속초", 38.2070, 128.5918, "admin", "representative", "강원특별자치도 속초시청"),
    "청주": GazetteerEntry("청주", 36.6424, 127.4890, "admin", "representative", "충청북도 청주시청"),
    "충주": GazetteerEntry("충주", 36.9910, 127.9259, "admin", "representative", "충청북도 충주시청"),
    "천안": GazetteerEntry("천안", 36.8151, 127.1139, "admin", "representative", "충청남도 천안시청"),
    "아산": GazetteerEntry("아산", 36.7898, 127.0018, "admin", "representative", "충청남도 아산시청"),
    "서산": GazetteerEntry("서산", 36.7845, 126.4503, "admin", "representative", "충청남도 서산시청"),
    "전주": GazetteerEntry("전주", 35.8242, 127.1480, "admin", "representative", "전북특별자치도 전주시청"),
    "익산": GazetteerEntry("익산", 35.9483, 126.9576, "admin", "representative", "전북특별자치도 익산시청"),
    "고창": GazetteerEntry("고창", 35.4358, 126.7019, "admin", "representative", "전북특별자치도 고창군청"),
    "부안": GazetteerEntry("부안", 35.7317, 126.7332, "admin", "representative", "전북특별자치도 부안군청"),
    "여수": GazetteerEntry("여수", 34.7604, 127.6622, "admin", "representative", "전라남도 여수시청"),
    "순천": GazetteerEntry("순천", 34.9507, 127.4872, "admin", "representative", "전라남도 순천시청"),
    "목포": GazetteerEntry("목포", 34.8118, 126.3922, "admin", "representative", "전라남도 목포시청"),
    "영광": GazetteerEntry("영광", 35.2772, 126.5120, "admin", "representative", "전라남도 영광군청"),
    "포항": GazetteerEntry("포항", 36.0190, 129.3435, "admin", "representative", "경상북도 포항시청"),
    "경주": GazetteerEntry("경주", 35.8562, 129.2247, "admin", "representative", "경상북도 경주시청"),
    "구미": GazetteerEntry("구미", 36.1195, 128.3446, "admin", "representative", "경상북도 구미시청"),
    "경산": GazetteerEntry("경산", 35.8251, 128.7415, "admin", "representative", "경상북도 경산시청"),
    "안동": GazetteerEntry("안동", 36.5684, 128.7294, "admin", "representative", "경상북도 안동시청"),
    "의성": GazetteerEntry("의성", 36.3527, 128.6970, "admin", "representative", "경상북도 의성군청"),
    "창원": GazetteerEntry("창원", 35.2280, 128.6811, "admin", "representative", "경상남도 창원시청"),
    "김해": GazetteerEntry("김해", 35.2285, 128.8894, "admin", "representative", "경상남도 김해시청"),
    "진주": GazetteerEntry("진주", 35.1800, 128.1076, "admin", "representative", "경상남도 진주시청"),
    "거제": GazetteerEntry("거제", 34.8806, 128.6211, "admin", "representative", "경상남도 거제시청"),
    "양산": GazetteerEntry("양산", 35.3350, 129.0372, "admin", "representative", "경상남도 양산시청"),
    "서귀포": GazetteerEntry("서귀포", 33.2541, 126.5601, "admin", "representative", "제주특별자치도 서귀포시청"),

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
    "수원시": "수원",
    "수원시청": "수원",
    "안양시": "안양",
    "안양시청": "안양",
    "경기 안양": "안양",
    "성남시": "성남",
    "용인시": "용인",
    "부천시": "부천",
    "안산시": "안산",
    "고양시": "고양",
    "남양주시": "남양주",
    "시흥시": "시흥",
    "의정부시": "의정부",
    "광명시": "광명",
    "하남시": "하남",
    "이천시": "이천",
    "군포시": "군포",
    "양주시": "양주",
    "춘천시": "춘천",
    "원주시": "원주",
    "강릉시": "강릉",
    "속초시": "속초",
    "청주시": "청주",
    "충주시": "충주",
    "천안시": "천안",
    "아산시": "아산",
    "서산시": "서산",
    "전주시": "전주",
    "익산시": "익산",
    "고창군": "고창",
    "부안군": "부안",
    "여수시": "여수",
    "순천시": "순천",
    "목포시": "목포",
    "영광군": "영광",
    "포항시": "포항",
    "경주시": "경주",
    "구미시": "구미",
    "경산시": "경산",
    "안동시": "안동",
    "의성군": "의성",
    "창원시": "창원",
    "김해시": "김해",
    "진주시": "진주",
    "거제시": "거제",
    "양산시": "양산",
    "서귀포시": "서귀포",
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

# 글로벌 전략 해협(6) 및 주요 분쟁·정책 거점(12) 가제티어 (WGS84, T14-4)
# NOTE: `KOREA_THEATER_GAZETTEER`와 분리 유지하여 기존 한반도 좌표 범위 및 Wikidata 감사 검증을 보존한다.
GLOBAL_STRATEGIC_GAZETTEER: dict[str, GazetteerEntry] = {
    # 6 Maritime Chokepoints
    "대만해협": GazetteerEntry("대만해협", 24.8000, 119.9000, "global_chokepoint", "representative", "동아시아 핵심 해상 수송로 대만해협"),
    "남중국해": GazetteerEntry("남중국해", 14.5000, 114.5000, "global_chokepoint", "representative", "남중국해 분쟁·항행 수역 대표점"),
    "호르무즈 해협": GazetteerEntry("호르무즈 해협", 26.5667, 56.2500, "global_chokepoint", "representative", "원유·에너지 수송 핵심 호르무즈 해협"),
    "홍해": GazetteerEntry("홍해", 13.0000, 43.3000, "global_chokepoint", "representative", "홍해·바브엘만데브 해협 해상 운송로"),
    "수에즈 운하": GazetteerEntry("수에즈 운하", 30.5852, 32.2654, "global_chokepoint", "representative", "이집트 수에즈 운하 해상 관문"),
    "말라카 해협": GazetteerEntry("말라카 해협", 2.5000, 101.2000, "global_chokepoint", "representative", "동북아 에너지·교역 수송로 말라카 해협"),
    # 24 Global Conflict / Crisis / Policy Hubs
    "키이우": GazetteerEntry("키이우", 50.4501, 30.5234, "global_hub", "representative", "우크라이나 수도 키이우"),
    "모스크바": GazetteerEntry("모스크바", 55.7558, 37.6173, "global_hub", "representative", "러시아 수도 모스크바"),
    "텔아비브": GazetteerEntry("텔아비브", 32.0853, 34.7818, "global_hub", "representative", "이스라엘 텔아비브 안보·경제 중심지"),
    "테헤란": GazetteerEntry("테헤란", 35.6892, 51.3890, "global_hub", "representative", "이란 수도 테헤란"),
    "타이베이": GazetteerEntry("타이베이", 25.0330, 121.5654, "global_hub", "representative", "대만 타이베이"),
    "오키나와": GazetteerEntry("오키나와", 26.2124, 127.6809, "global_hub", "representative", "일본 오키나와 주일미군·방위 거점"),
    "괌": GazetteerEntry("괌", 13.4443, 144.7937, "global_hub", "representative", "미국 괌 인도·태평양 전략 거점"),
    "워싱턴 D.C.": GazetteerEntry("워싱턴 D.C.", 38.9072, -77.0369, "global_hub", "representative", "미국 워싱턴 D.C. 안보·통화 정책 거점"),
    "베이징": GazetteerEntry("베이징", 39.9042, 116.4074, "global_hub", "representative", "중국 수도 베이징"),
    "도쿄": GazetteerEntry("도쿄", 35.6762, 139.6503, "global_hub", "representative", "일본 수도 도쿄"),
    "프랑크푸르트": GazetteerEntry("프랑크푸르트", 50.1109, 8.6821, "global_hub", "representative", "유럽중앙은행·유럽 금융 중심 프랑크푸르트"),
    "제네바": GazetteerEntry("제네바", 46.2044, 6.1432, "global_hub", "representative", "WHO 본부 소재 스위스 제네바"),
    "사우디아라비아": GazetteerEntry("사우디아라비아", 24.7136, 46.6753, "global_hub", "representative", "사우디아라비아 리야드 중동 에너지·안보 거점"),
    "런던": GazetteerEntry("런던", 51.5074, -0.1278, "global_hub", "representative", "영국 수도 런던"),
    "파리": GazetteerEntry("파리", 48.8566, 2.3522, "global_hub", "representative", "프랑스 수도 파리"),
    "브뤼셀": GazetteerEntry("브뤼셀", 50.8503, 4.3517, "global_hub", "representative", "벨기에 브뤼셀 EU·NATO 본부 거점"),
    "베를린": GazetteerEntry("베를린", 52.5200, 13.4050, "global_hub", "representative", "독일 수도 베를린"),
    "카이로": GazetteerEntry("카이로", 30.0444, 31.2357, "global_hub", "representative", "이집트 수도 카이로"),
    "앙카라": GazetteerEntry("앙카라", 39.9334, 32.8597, "global_hub", "representative", "튀르키예 수도 앙카라"),
    "베이루트": GazetteerEntry("베이루트", 33.8938, 35.5018, "global_hub", "representative", "레바논 수도 베이루트"),
    "다마스쿠스": GazetteerEntry("다마스쿠스", 33.5138, 36.2765, "global_hub", "representative", "시리아 수도 다마스쿠스"),
    "바그다드": GazetteerEntry("바그다드", 33.3152, 44.3661, "global_hub", "representative", "이라크 수도 바그다드"),
    "뉴델리": GazetteerEntry("뉴델리", 28.6139, 77.2090, "global_hub", "representative", "인도 수도 뉴델리"),
    "캔버라": GazetteerEntry("캔버라", -35.2809, 149.1300, "global_hub", "representative", "호주 수도 캔버라"),
    "바르샤바": GazetteerEntry("바르샤바", 52.2297, 21.0122, "global_hub", "representative", "폴란드 수도 바르샤바"),
    "암스테르담": GazetteerEntry("암스테르담", 52.3676, 4.9041, "global_hub", "representative", "네덜란드 암스테르담"),
    "로마": GazetteerEntry("로마", 41.9028, 12.4964, "global_hub", "representative", "이탈리아 수도 로마"),
    "마드리드": GazetteerEntry("마드리드", 40.4168, -3.7038, "global_hub", "representative", "스페인 수도 마드리드"),
    "로스앤젤레스": GazetteerEntry("로스앤젤레스", 34.0522, -118.2437, "global_hub", "representative", "미국 캘리포니아 로스앤젤레스"),
    "하르툼": GazetteerEntry("하르툼", 15.5007, 32.5599, "global_hub", "representative", "수단 수도 하르툼"),
}

GLOBAL_STRATEGIC_ALIASES: dict[str, str] = {
    "대만 해협": "대만해협",
    "taiwan strait": "대만해협",
    "formosa strait": "대만해협",
    "south china sea": "남중국해",
    "호르무즈": "호르무즈 해협",
    "호르무즈해협": "호르무즈 해협",
    "strait of hormuz": "호르무즈 해협",
    "hormuz": "호르무즈 해협",
    "게슘섬": "호르무즈 해협",
    "qeshm": "호르무즈 해협",
    "qeshm island": "호르무즈 해협",
    "바브엘만데브": "홍해",
    "바브엘만데브 해협": "홍해",
    "red sea": "홍해",
    "bab el-mandeb": "홍해",
    "예멘": "홍해",
    "후티": "홍해",
    "yemen": "홍해",
    "houthi": "홍해",
    "수에즈": "수에즈 운하",
    "수에즈운하": "수에즈 운하",
    "suez canal": "수에즈 운하",
    "suez": "수에즈 운하",
    "말라카해협": "말라카 해협",
    "strait of malacca": "말라카 해협",
    "malacca strait": "말라카 해협",
    "키예프": "키이우",
    "kyiv": "키이우",
    "kiev": "키이우",
    "하르키우": "키이우",
    "오데사": "키이우",
    "크림반도": "키이우",
    "크림대교": "키이우",
    "케르치": "키이우",
    "crimea": "키이우",
    "kerch": "키이우",
    "moscow": "모스크바",
    "쿠르스크": "모스크바",
    "크렘린": "모스크바",
    "kursk": "모스크바",
    "kremlin": "모스크바",
    "tel aviv": "텔아비브",
    "이스라엘 텔아비브": "텔아비브",
    "tehran": "테헤란",
    "taipei": "타이베이",
    "okinawa": "오키나와",
    "guam": "괌",
    "워싱턴": "워싱턴 D.C.",
    "워싱턴dc": "워싱턴 D.C.",
    "washington": "워싱턴 D.C.",
    "washington d.c.": "워싱턴 D.C.",
    "washington, d.c.": "워싱턴 D.C.",
    "washington dc": "워싱턴 D.C.",
    "beijing": "베이징",
    "tokyo": "도쿄",
    "일본": "도쿄",
    "japan": "도쿄",
    "yokota": "도쿄",
    "frankfurt": "프랑크푸르트",
    "geneva": "제네바",
    # Expanded global country/capital/forum aliases mapped to 36 strategic hubs
    "ukraine": "키이우",
    "우크라이나": "키이우",
    "russia": "모스크바",
    "러시아": "모스크바",
    "israel": "텔아비브",
    "이스라엘": "텔아비브",
    "gaza": "텔아비브",
    "가자지구": "텔아비브",
    "iran": "테헤란",
    "이란": "테헤란",
    "taiwan": "타이베이",
    "대만": "타이베이",
    "davos": "제네바",
    "다보스": "제네바",
    "스위스": "제네바",
    "wef": "제네바",
    "world economic forum": "제네바",
    "국제경제포럼": "제네바",
    "사우디": "사우디아라비아",
    "리야드": "사우디아라비아",
    "saudi arabia": "사우디아라비아",
    "saudi": "사우디아라비아",
    "riyadh": "사우디아라비아",
    "중동": "사우디아라비아",
    "middle east": "사우디아라비아",
    "영국": "런던",
    "uk": "런던",
    "united kingdom": "런던",
    "britain": "런던",
    "london": "런던",
    "프랑스": "파리",
    "france": "파리",
    "paris": "파리",
    "벨기에": "브뤼셀",
    "belgium": "브뤼셀",
    "brussels": "브뤼셀",
    "nato": "브뤼셀",
    "나토": "브뤼셀",
    "유럽연합": "브뤼셀",
    "유럽연합 집행위": "브뤼셀",
    "eu": "브뤼셀",
    "eu commission": "브뤼셀",
    "european commission": "브뤼셀",
    "european union": "브뤼셀",
    "독일": "베를린",
    "germany": "베를린",
    "berlin": "베를린",
    "이집트": "카이로",
    "egypt": "카이로",
    "cairo": "카이로",
    "리비아": "카이로",
    "벵가지": "카이로",
    "트리폴리": "카이로",
    "libya": "카이로",
    "benghazi": "카이로",
    "tripoli": "카이로",
    "튀르키예": "앙카라",
    "터키": "앙카라",
    "이스탄불": "앙카라",
    "turkey": "앙카라",
    "turkiye": "앙카라",
    "ankara": "앙카라",
    "istanbul": "앙카라",
    "레바논": "베이루트",
    "헤즈볼라": "베이루트",
    "lebanon": "베이루트",
    "beirut": "베이루트",
    "hezbollah": "베이루트",
    "시리아": "다마스쿠스",
    "syria": "다마스쿠스",
    "damascus": "다마스쿠스",
    "이라크": "바그다드",
    "iraq": "바그다드",
    "baghdad": "바그다드",
    "인도": "뉴델리",
    "india": "뉴델리",
    "new delhi": "뉴델리",
    "호주": "캔버라",
    "시드니": "캔버라",
    "australia": "캔버라",
    "canberra": "캔버라",
    "sydney": "캔버라",
    "폴란드": "바르샤바",
    "poland": "바르샤바",
    "warsaw": "바르샤바",
    "핀란드만": "바르샤바",
    "발트해": "바르샤바",
    "핀란드": "바르샤바",
    "헬싱키": "바르샤바",
    "gulf of finland": "바르샤바",
    "baltic sea": "바르샤바",
    "finland": "바르샤바",
    "helsinki": "바르샤바",
    "네덜란드": "암스테르담",
    "헤이그": "암스테르담",
    "netherlands": "암스테르담",
    "amsterdam": "암스테르담",
    "hague": "암스테르담",
    "dutch": "암스테르담",
    "이탈리아": "로마",
    "italy": "로마",
    "rome": "로마",
    "스페인": "마드리드",
    "spain": "마드리드",
    "madrid": "마드리드",
    "캘리포니아": "로스앤젤레스",
    "샌디에이고": "로스앤젤레스",
    "los angeles": "로스앤젤레스",
    "california": "로스앤젤레스",
    "san diego": "로스앤젤레스",
    "수단": "하르툼",
    "아비에이": "하르툼",
    "sudan": "하르툼",
    "khartoum": "하르툼",
    "abyei": "하르툼",
    "유럽": "프랑크푸르트",
    "europe": "프랑크푸르트",
    "pentagon": "워싱턴 D.C.",
    "펜타곤": "워싱턴 D.C.",
    "백악관": "워싱턴 D.C.",
    "white house": "워싱턴 D.C.",
    "뉴욕": "워싱턴 D.C.",
    "new york": "워싱턴 D.C.",
    "미국": "워싱턴 D.C.",
    "united states": "워싱턴 D.C.",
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


def _lookup_gazetteer(clean_key: str) -> tuple[str, GazetteerEntry] | None:
    """Resolve exact canonical name or alias across Korea theater and global strategic gazetteers."""
    if clean_key in KOREA_THEATER_GAZETTEER:
        return clean_key, KOREA_THEATER_GAZETTEER[clean_key]
    kr_alias = DIRECT_REGION_ALIASES.get(clean_key) or DIRECT_REGION_ALIASES.get(clean_key.lower())
    if kr_alias and kr_alias in KOREA_THEATER_GAZETTEER:
        return kr_alias, KOREA_THEATER_GAZETTEER[kr_alias]
    if clean_key in GLOBAL_STRATEGIC_GAZETTEER:
        return clean_key, GLOBAL_STRATEGIC_GAZETTEER[clean_key]
    gl_alias = GLOBAL_STRATEGIC_ALIASES.get(clean_key) or GLOBAL_STRATEGIC_ALIASES.get(clean_key.lower())
    if gl_alias and gl_alias in GLOBAL_STRATEGIC_GAZETTEER:
        return gl_alias, GLOBAL_STRATEGIC_GAZETTEER[gl_alias]
    return None


def _format_entry_details(
    entry: GazetteerEntry,
    *,
    jitter_key: str | None = None,
    jitter_seed: str | int | None = None,
) -> tuple[float, float, PrecisionType, bool, str]:
    base_lat, base_lon = entry.latitude, entry.longitude
    if jitter_seed is not None:
        token_prefix = jitter_key if jitter_key is not None else entry.name
        dlat, dlon = compute_coordinate_jitter(f"{token_prefix}:{jitter_seed}")
        return (
            round(base_lat + dlat, 6),
            round(base_lon + dlon, 6),
            entry.precision,
            entry.needs_review,
            entry.source,
        )
    return base_lat, base_lon, entry.precision, entry.needs_review, entry.source


def get_gazetteer_entry(key: str | None) -> GazetteerEntry | None:
    """Retrieve the canonical GazetteerEntry for a Korea-theater or global strategic region/alias."""
    if not key:
        return None
    found = _lookup_gazetteer(key.strip())
    return found[1] if found is not None else None


def resolve_coordinate_details(
    region: str | None = None,
    *,
    text_hint: str | None = None,
    jitter_seed: str | int | None = None,
    fallback_to_default: bool = False,
) -> tuple[float, float, PrecisionType, bool, str] | None:
    """Resolve a region string to `(latitude, longitude, precision, needs_review, coord_source)` (B''-4, T14-4)."""
    clean = (region or "").strip()
    if clean in ("미지정", "unassigned", GLOBAL_UNASSIGNED_ROOT):
        clean = ""

    # 1. Optional tactical refinement from text_hint when region is empty or broad province
    if text_hint and (not clean or clean in _BROAD_PROVINCIAL_REGIONS or DIRECT_REGION_ALIASES.get(clean) in _BROAD_PROVINCIAL_REGIONS):
        refined = _refine_from_text_hint(text_hint)
        if refined and refined in KOREA_THEATER_GAZETTEER:
            return _format_entry_details(
                KOREA_THEATER_GAZETTEER[refined],
                jitter_key=refined,
                jitter_seed=jitter_seed,
            )

    # 2 & 3. Direct coordinate registry & alias match (Korea first, then global strategic hubs)
    if clean:
        direct_match = _lookup_gazetteer(clean)
        if direct_match is not None:
            resolved_key, entry = direct_match
            return _format_entry_details(
                entry,
                jitter_key=resolved_key,
                jitter_seed=jitter_seed,
            )

    # 4. Fallback for unmapped sub-regions (e.g., "포천시", "강원도 홍천군", "옹진군")
    matched_entry: GazetteerEntry | None = None
    if clean:
        canonical_root = resolve_canonical_root(clean)
        if canonical_root != GLOBAL_UNASSIGNED_ROOT:
            matched_entry = (
                KOREA_THEATER_GAZETTEER.get(canonical_root)
                or GLOBAL_STRATEGIC_GAZETTEER.get(canonical_root)
            )

    if matched_entry is None and clean:
        from war_alarm.pipeline.normalizer import RecordNormalizer

        extracted_primary, _ = RecordNormalizer._extract_regions(clean)
        if extracted_primary:
            matched_entry = (
                KOREA_THEATER_GAZETTEER.get(extracted_primary)
                or GLOBAL_STRATEGIC_GAZETTEER.get(extracted_primary)
            )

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
