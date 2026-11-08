# B''-4 Gazetteer Wikidata Q-ID Verification

- Queried at (UTC): `2026-11-08T02:40:24+00:00`
- Source of truth: `https://www.wikidata.org/w/api.php` (`wbsearchentities` + `wbgetentities`)
- Script: `scripts/verify_gazetteer_wikidata.py`
- Entries checked: 30  |  PASS: 29  |  REVIEW: 1
- Tolerance: `precision=exact` → 2.0 km, `precision=representative` → 5.0 km, `precision=area` → not distance-verifiable (REVIEW).

| 지명 | 기록된 Q-ID | 조회 라벨(ko) | 조회 라벨(en) | 승인 en라벨 | 조회 좌표 | 기록 좌표 | 거리(km) | 허용(km) | 라벨일치 | ko검색순위 | en검색순위 | 판정 | 근거 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 군사분계선 | Q331990 | 한반도 비무장 지대 | Korean Demilitarized Zone | - | 38.3200, 127.2000 | 38.0500, 127.0000 | 34.741 | - | X | 1 | 1 | **REVIEW** | area precision: a single P625 point cannot verify an area representative point |
| 평양 | Q18808 | 평양시 | Pyongyang | - | 39.0167, 125.7475 | 39.0194, 125.7381 | 0.867 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.87km <= 5.0km |
| 평안북도 | Q109348 | 평안북도 | North Pyongan Province | - | 40.1000, 124.4000 | 40.1006, 124.3981 | 0.175 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.17km <= 5.0km |
| 황해남도 | Q626052 | 황해남도 | South Hwanghae Province | - | 38.0333, 125.7167 | 38.0406, 125.7147 | 0.826 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.83km <= 5.0km |
| 황해북도 | Q109342 | 황해북도 | North Hwanghae Province | - | 38.5064, 125.7597 | 38.5072, 125.7558 | 0.353 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.35km <= 5.0km |
| 자강도 | Q272406 | 자강도 | Chagang Province | - | 40.9706, 126.5925 | 40.9695, 126.5852 | 0.624 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.62km <= 5.0km |
| 라선 | Q221734 | 라선시 | Rason | - | 42.3444, 130.3844 | 42.3450, 130.3844 | 0.062 | 5.0 | O(ko_label) | 2 | 1 | **PASS** | label match via ko_label, 0.06km <= 5.0km |
| 순안 | Q491767 | 평양 순안 국제공항 | Pyongyang International Airport | - | 39.2239, 125.6700 | 39.2241, 125.6702 | 0.029 | 2.0 | O(ko_label) | 2 | 1 | **PASS** | label match via ko_label, 0.03km <= 2.0km |
| 동창리 | Q377158 | 서해 위성 발사장 | Sohae Satellite Launching Station | - | 39.6601, 124.7053 | 39.6601, 124.7053 | 0.003 | 2.0 | O(ko_label) | - | 1 | **PASS** | label match via ko_label, 0.00km <= 2.0km |
| 풍계리 | Q16256499 | 풍계리 | Punggye-ri | - | 41.2783, 129.0870 | 41.2797, 129.0869 | 0.151 | 2.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.15km <= 2.0km |
| 영변 | Q499004 | 녕변 원자력 연구소 | Yongbyon Nuclear Scientific Research Center | - | 39.8000, 125.7500 | 39.7958, 125.7547 | 0.616 | 2.0 | O(ko_label) | - | 1 | **PASS** | label match via ko_label, 0.62km <= 2.0km |
| 원산 | Q109374 | 원산시 | Wonsan | - | 39.1475, 127.4461 | 39.1672, 127.4856 | 4.049 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 4.05km <= 5.0km |
| 선덕 | Q708499 | 선덕비행장 | Sondok Airport | - | 39.7473, 127.4746 | 39.7475, 127.4739 | 0.064 | 2.0 | O(ko_label) | 8 | 1 | **PASS** | label match via ko_label, 0.06km <= 2.0km |
| 연포 | Q17055735 | - | Yonpo Airfield | Yonpo Airfield | 39.7906, 127.5353 | 39.7897, 127.5358 | 0.105 | 2.0 | O(approved_en_label) | - | 1 | **PASS** | label match via approved_en_label, 0.11km <= 2.0km |
| 온천 | Q7092029 | - | Onchon Air Base | Onchon Air Base | 38.9095, 125.2322 | 38.9022, 125.2361 | 0.878 | 5.0 | O(approved_en_label) | - | 1 | **PASS** | label match via approved_en_label, 0.88km <= 5.0km |
| 삭주 | Q225068 | 삭주군 | Sakchu County | - | 40.3881, 125.0448 | 40.3917, 125.0489 | 0.529 | 5.0 | O(ko_label) | 2 | 1 | **PASS** | label match via ko_label, 0.53km <= 5.0km |
| 구성 | Q431845 | 구성시 | Kusong | - | 39.9792, 125.2521 | 39.9814, 125.2500 | 0.302 | 5.0 | O(ko_label) | 9 | 1 | **PASS** | label match via ko_label, 0.30km <= 5.0km |
| 태천 | Q706060 | 태천군 | Taechon County | - | 39.9210, 125.4940 | 39.9261, 125.4831 | 1.089 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 1.09km <= 5.0km |
| 무수단리 | Q136547814 | 동해위성발사장 | Tonghae Satellite Launching Ground | - | 40.8558, 129.6658 | 40.8556, 129.6658 | 0.026 | 2.0 | O(ko_label) | 2 | 2 | **PASS** | label match via ko_label, 0.03km <= 2.0km |
| 강계 | Q489825 | 강계시 | Kanggye | - | 40.9667, 126.6000 | 40.9695, 126.5852 | 1.282 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 1.28km <= 5.0km |
| 삼지연 | Q700618 | 삼지연시 | Samjiyon | - | 41.8000, 128.3167 | 41.8058, 128.3136 | 0.693 | 5.0 | O(ko_label) | 2 | 1 | **PASS** | label match via ko_label, 0.69km <= 5.0km |
| 김책 | Q714873 | 김책시 | Kimchaek | - | 40.6678, 129.1975 | 40.6689, 129.1897 | 0.670 | 5.0 | O(ko_label) | 2 | 1 | **PASS** | label match via ko_label, 0.67km <= 5.0km |
| 청진 | Q109336 | 청진시 | Chongjin | - | 41.7833, 129.7833 | 41.7956, 129.7758 | 1.500 | 5.0 | O(ko_label) | 3 | 1 | **PASS** | label match via ko_label, 1.50km <= 5.0km |
| 곡산 | Q213406 | 곡산군 | Koksan County | - | 38.7850, 126.6680 | 38.7819, 126.6664 | 0.372 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.37km <= 5.0km |
| 중화 | Q704949 | 중화군 | Chunghwa County | - | 38.8592, 125.8289 | 38.8644, 125.8031 | 2.307 | 5.0 | O(ko_label) | - | 1 | **PASS** | label match via ko_label, 2.31km <= 5.0km |
| 통천 | Q487587 | 통천군 | Tongchon County | - | 38.9540, 127.8910 | 38.9536, 127.8917 | 0.076 | 5.0 | O(ko_label) | 2 | 1 | **PASS** | label match via ko_label, 0.08km <= 5.0km |
| 개성 | Q109079 | 개성시 | Kaesong | - | 37.9717, 126.5528 | 37.9708, 126.5519 | 0.123 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.12km <= 5.0km |
| 남포 | Q109386 | 남포시 | Nampo | - | 38.7333, 125.4000 | 38.7375, 125.4078 | 0.820 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.82km <= 5.0km |
| 해주 | Q714865 | 해주시 | Haeju | - | 38.0333, 125.7167 | 38.0406, 125.7147 | 0.826 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 0.83km <= 5.0km |
| 장산곶 | Q5046800 | 장산곶 | Changsan Got | - | 38.1306, 124.6500 | 38.1333, 124.6667 | 1.492 | 5.0 | O(ko_label) | 1 | 1 | **PASS** | label match via ko_label, 1.49km <= 5.0km |

## Not verified (must be `source="unverified"`, `needs_review=True`)

- `군사분계선` (Q331990): REVIEW — area precision: a single P625 point cannot verify an area representative point
