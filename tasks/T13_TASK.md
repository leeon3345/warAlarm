# Task 13: 한반도 전구 실시간 인터랙티브 위기 지도 및 7일 위기 지표 (T13)
# Korean Peninsula Situation Room Crisis Map & 7-Day Geo-Spatial Intelligence

- **Task ID**: `T13`
- **상태**: `DONE` (구현 및 오프라인 통합 검증 완료)
- **선행 조건**: `T01`~`T12`, 외신 한반도 전구 필터(Korea Theater Filter), 250자 요약문 축약, 디스코드 알림 카드 고도화 완료
- **기준 문서**: `wiki/PROJECT_GUIDELINE.md`, `wiki/OPERATIONS.md`, `wiki/DECISIONS.md`
- **핵심 목표**:
  1. 뉴스 본문 및 권역(강화도, 백령도, 연평도, 파주, 평택 등) 기반 한반도 위기 사건을 지도 위에 실시간 시각화.
  2. 7일 보관 주기(`TTL = 7 days`) 기반 유효 사건 마커 표출 및 심각도별 펄스 마커(Red/Orange/Yellow).
  3. 마커 클릭 시 팝업 카드(사건 요약문, 심각도, 공식 확인 여부, 원본 기사 바로가기 링크) 인터랙션 제공.
  4. 외부 유료 지도 API(구글 맵/카카오 맵 API 키) 의존성 제로화 — 오픈소스 경량 Leaflet.js 및 다크 타일맵 활용.
  5. 기존 DB 스키마 무수정(Zero Migration) — `Incident.region`과 정적 WGS84 좌표 사전을 동적 매핑하여 무중단 배포 보장.

---

## 1. 배경 및 요구사항 분석

### 1.1 사용자 요구사항
- "war dashboard는 전세계를 타겟으로 운영하잖아. 얘네는 유료 서비스가 뭐야? 선박까지 확인하던데 정확한 건 모르겠지만.
  안전 지표를 만들어 두고 지도에 뉴스에 나온 지역(한반도만 기점으로) 예를 들어 강화도에서 지뢰가 발견됐다는 기사가 나오면 강화도 쪽에 옐로나 레드 점을 찍어두고 누르면 관련 기사가 뜨게 하는건 어떨까? 보관기간은 일주일 정도로 하고"

### 1.2 OSINT 위기 대시보드 비교 분석
| 비교 항목 | 글로벌 대시보드 (War Mapper / Liveuamap) | WAR-ALARM 한반도 위기 지도 (T13) |
| :--- | :--- | :--- |
| **운영 대상** | 전 세계 분쟁 지역 (우크라이나, 중동, 대만 등) | **한반도 및 NLL, DMZ 접경 권역 특화** |
| **수익 모델** | 고정밀 위성 사진, AIS 선박/항공기 ADS-B 추적 유료화 | **공공 안전/대국민 OSINT 무료 상황판** |
| **정밀도** | 군사 기지 위성 영상 판독 유료 구독제 | **공식 발표/신뢰 언론 기반 교차 검증 사건 매핑** |
| **인프라 비용** | 대규모 GIS 서버 (GeoServer, PostGIS) 필요 | **단일 6GB VM 내장, 경량 GeoJSON/Leaflet (Zero API Key)** |

---

## 2. 아키텍처 및 상세 설계

### 2.1 WGS84 한반도 접경/군사/행정 좌표 레지스트리 (`src/war_alarm/domain/coordinates.py`)
기존 DB 마이그레이션 없이, `CANONICAL_ROOTS` 및 정규화된 `region` 문자열을 표준 WGS84 위경도(`(latitude, longitude)`)로 매핑하는 정적 레지스트리를 구축합니다.

```python
# 한반도 30대 핵심 위기 거점 좌표 사전 (위도 Latitude, 경도 Longitude)
KOREA_THEATER_COORDINATES: dict[str, tuple[float, float]] = {
    # 서해 5도 및 NLL 최전방
    "백령도": (37.9692, 124.6304),
    "대청도": (37.8306, 124.7072),
    "소청도": (37.7656, 124.7431),
    "연평도": (37.6653, 125.6968),
    "우도": (37.5986, 125.9983),

    # DMZ 및 군사분계선(MDL) 접경지
    "강화": (37.7464, 126.4879),
    "김포": (37.6152, 126.7155),
    "파주": (37.7599, 126.7799),
    "판문점": (37.9560, 126.6769),
    "연천": (38.0964, 127.0754),
    "철원": (38.1468, 127.3134),
    "화천": (38.1062, 127.7082),
    "양구": (38.1097, 127.9897),
    "인제": (38.0697, 128.1704),
    "고성": (38.3806, 128.4678),

    # 주한미군 및 주요 군사 기지
    "평택": (36.9602, 127.0306),      # 캠프 험프리스
    "오산": (37.0911, 127.0304),      # 오산 공군기지
    "군산": (35.9261, 126.6156),      # 군산 공군기지
    "동두천": (37.9275, 127.0549),    # 캠프 케이시
    "왜관": (35.9959, 128.3986),      # 캠프 캐롤

    # 주요 도서 및 해상 전구
    "울릉도": (37.4847, 130.9056),
    "독도": (37.2425, 131.8669),
    "동해": (37.5247, 129.1143),
    "서해": (36.5000, 125.5000),

    # 광역 및 수도권 중심지
    "서울": (37.5665, 126.9780),
    "인천": (37.4563, 126.7052),
    "경기": (37.2750, 127.0094),
    "강원": (37.8854, 127.7298),
    "대전": (36.3504, 127.3845),
    "대구": (35.8714, 128.6014),
    "부산": (35.1796, 129.0756),
    "광주": (35.1595, 126.8526),
    "제주": (33.4996, 126.5312),
}
```

- 미매핑 지역 폴백(Fallback): 특정 군·면 단위나 미매핑 권역의 경우, 정규화된 상위 광역단체(예: 경기도, 강원도)의 좌표를 상속하고 마커 겹침 방지용 미세 지터(Jitter: $\pm 0.005^{\circ}$)를 부여합니다.

---

### 2.2 백엔드 지도 데이터 API 엔드포인트 (`src/war_alarm/api/routes.py`)

#### 엔드포인트 사양: `GET /api/v1/map/incidents`
- **조회 조건**:
  - `last_observed_at >= NOW() - INTERVAL '7 days'` (최근 7일간 활성 또는 관측된 사건)
  - `severity IN ('CRITICAL', 'HIGH', 'CAUTION')` (`INFO` 제외, 경보급 사건만 추출)
  - `status != 'resolved'` (이미 종결 처리된 사건 필터링 또는 옵션 플래그)
- **응답 스키마 (`GeoIncidentFeature`)**:
```json
{
  "status": "success",
  "count": 3,
  "retention_days": 7,
  "incidents": [
    {
      "incident_id": 423,
      "title": "USFK Statement on DPRK Missile Launch",
      "severity": "critical",
      "severity_label": "CRITICAL",
      "verification_status": "official_confirmed",
      "verification_label": "공식확인",
      "region": "경기",
      "latitude": 37.0911,
      "longitude": 127.0304,
      "summary": "We are aware of the DPRK's ballistic missile launch and its pursuit of long-range missile capabilities...",
      "first_observed_at": "2026-11-06T14:09:50Z",
      "last_observed_at": "2026-11-06T14:09:50Z",
      "article_count": 1,
      "article_url": "https://www.dvidshub.net/news/550826/usfk-statement..."
    }
  ]
}
```

---

### 2.3 프론트엔드 인터랙티브 지도 구현 (`src/war_alarm/web/templates/dashboard.html`)

1. **Leaflet.js 기반 경량 임베드**:
   - `leaflet.js` (1.9.4) & `leaflet.css` 적용.
   - 배경 타일: CartoDB Dark Matter (`https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png`)
     - 기존 다크 테마 대시보드(`#0f172a`, `#1e293b`)와 완벽한 일체감 유지.
     - 오픈스트리트맵 기반으로 추가 라이선스 비용 및 API 토큰 불필요.
2. **반응형 지도 패널 배치**:
   - 대시보드 상단 요약 지표 바로 아래 또는 중앙 2열 그리드로 400px~500px 높이의 지도 뷰포트 배치.
   - 기본 줌 레벨: `zoom=7`, 중심 좌표: `[38.0, 127.5]` (휴전선 및 서해 5도 중심).
3. **심각도별 펄스 마커(Pulsing Marker Dots)**:
   - 🔴 **CRITICAL**: 레드 펄스 링 애니메이션 (`animation: pulse-red 2s infinite`)
   - 🟠 **HIGH**: 오렌지 글로우 링
   - 🟡 **CAUTION**: 옐로 하이라이트 링
4. **팝업 카드(Popup Card)**:
   - 마커 클릭 시 즉시 노출되는 정보 카드:
     ```html
     <div class="map-popup-card">
       <div class="popup-badge severity-critical">CRITICAL | 공식확인</div>
       <h4 class="popup-title">강화도 미상 폭발물 발견 수색</h4>
       <p class="popup-summary">해병대 2사단은 강화도 해안가에서 유실 지뢰 추정 물체가 발견되어 출입을 통제하고 폭발물처리반을 투입...</p>
       <div class="popup-meta">관측: 2026-11-06 14:15 | 지역: 강화</div>
       <a href="..." target="_blank" class="popup-link">원문 기사 바로보기 →</a>
     </div>
     ```

---

## 3. 세부 파일별 구현 계획

| 파일 경로 | 작업 내용 | 비고 |
| :--- | :--- | :--- |
| `src/war_alarm/domain/coordinates.py` | `KOREA_THEATER_COORDINATES` 딕셔너리 및 `resolve_coordinates(region)` 함수 신설 | 신규 생성 |
| `src/war_alarm/repositories.py` | `IncidentRepository.list_active_map_incidents(since_utc, severities)` 메서드 추가 | 7일 범위 쿼리 |
| `src/war_alarm/api/routes.py` | `GET /api/v1/map/incidents` JSON 엔드포인트 라우팅 등록 | 신규 엔드포인트 |
| `src/war_alarm/web/templates/dashboard.html` | Leaflet 다크맵 컨테이너(`#situation-map`), 마커 렌더링 JS 스크립트, 펄스 CSS 추가 | 템플릿 보완 |
| `tests/test_map_api_and_coordinates.py` | 좌표 매핑, 7일 TTL 필터, API 엔드포인트 응답 스키마 테스트 스위트 작성 | 신규 테스트 |

---

## 4. 제약 사항 및 불변식 (Invariants)

1. **DB 마이그레이션 불요 (No Schema Migration)**:
   - `incidents` 테이블에 별도의 위경도 컬럼을 추가하지 않고, `region` 필드를 인메모리 좌표 레지스트리로 매핑하여 스키마 마이그레이션 리스크를 원천 차단함.
2. **완전한 오프라인 테스트 호환성**:
   - 단위 테스트 실행 시 실제 타일 서버나 외부 지도 API로 HTTP 통신을 발생시키지 않음 (`SQLite` 및 가상 요청으로 100% 검증).
3. **메모리 및 리소스 예산 준수**:
   - 단일 VM 6GB RAM 예산 내에서 동작하도록, 7일 이내 사건 데이터는 최대 수백 건 수준이므로 서버 부하 0.1% 미만 유지.
4. **`demo.db` 무단 수정 금지**:
   - 로컬 루트의 `demo.db`는 일체 건드리지 않음.

---

## 5. 완료 기준 (Definition of Done)

- [x] `KOREA_THEATER_COORDINATES`에 서해5도, DMZ 접경 10개 군, 주요 미군기지, 광역단체 포함 30개소 이상 정의 완료.
- [x] `GET /api/v1/map/incidents` 호출 시 7일 이내 경보 사건이 GeoJSON/JSON 구조로 50ms 이내 반환.
- [x] 대시보드 웹 UI에서 Leaflet 다크맵이 정상 렌더링되고, 마커 클릭 시 축약 요약문 및 원본 링크 팝업 표출.
- [x] 신규 테스트 스위트 `tests/test_map_api_and_coordinates.py` 100% 통과.
- [x] 전체 회귀 테스트 결함 0건 (246 passed, 30 skipped).
