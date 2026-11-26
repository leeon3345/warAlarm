# T21 Task: 크롬·사파리 화면 차이 해결 + 해상 데이터 분석 패널

- **작성일**: 2026-11-26
- **기반 브랜치**: `claude/t20-ux-sensor` (68905d4). 이 위에서 계속 커밋한다.
- **병합 금지**: 사람이 "실측 끝"이라고 하기 전에는 main에 병합하지 않는다. **예외는 Step 1-A 핫픽스 하나뿐이다.** 기존 `measure-freeze-2026-11` 태그는 지우지 않는다.
- **바꾸지 않는 것**: `/api/v1/incidents`, `/health/*`, `/api/v1/map/incidents`의 기존 파라미터·응답 계약, `terraform/`, `deploy/`, 실제 `.env`. 새 엔드포인트와 새 응답 필드는 허용한다.
- **게이트(Step마다)**: `verify_all.py` PASS, PostgreSQL 포함 pytest **skipped 0**, Step 2의 교차 브라우저 점검 스크립트 PASS

---

## Step 0. 정정 보도 두 종류 분리 (이미 했으면 건너뛰고 보고에 커밋만 적기, 1h)

- 울릉도 건은 사건이 없었다는 게 아니라 **경보 문자 내용이 틀렸던 것**이다(러시아기를 "북한 항공기"로 표기). 그런데 실제 KADIZ 진입 사건(#2750 등)에 "정정 보도 있음"이 붙고 추가 발송까지 막히면, 운영자가 사건 자체를 오보로 오해한다.
- [ ] 정정을 두 종류로 나눈다.
  - **경보 오발송** (`잘못 보낸|오발송|문자 혼선|경보 혼선|오인 경보|잘못 발송`): 배지 "경보 문자 정정 있음". **추가 발송은 막지 않는다.**
  - **사건 부인** (`오보|사실무근|해프닝|사실과 다르`): 배지 "정정 보도 있음". 추가 발송 억제(현행 유지).
- [ ] 로컬 DB에서 `recheck-corrections --hours 168`을 dry-run으로 돌려 두 분류 결과(ID 목록)를 보고한다. apply는 사람이 결정한다.
- [ ] 테스트: 두 분류 각각에 대해 배지 문구와 아웃박스 억제 여부.

---

## Step 1. 지도 타일 403 차단 — main 핫픽스 (최우선, 1h)

### 진단 (2026-11-26 확정)
- 크롬에서 강력 새로고침(Cmd+Shift+R)을 하자 모든 타일이 OSM의 **403 "Access blocked — App is not following the tile usage policy"** 이미지로 바뀌었다.
- 원인은 우리 앱의 보안 헤더다. `src/war_alarm/api/app.py`의 미들웨어가 모든 응답에 `Referrer-Policy: no-referrer`를 넣는다. 그래서 브라우저가 `tile.openstreetmap.org`에 Referer 없이 타일을 요청한다.
- OSM 타일 정책은 웹 앱에 Referer를 요구한다. 해법으로 `Referrer-Policy`를 `strict-origin-when-cross-origin` 등으로 바꾸라고 안내한다(https://wiki.openstreetmap.org/wiki/Blocked).
- 사파리가 정상으로 보이는 건 예전에 받은 타일 캐시 때문으로 보인다. 캐시가 만료되면 사파리도, **NCP 배포본도 똑같이 깨진다.** 동결 태그 `measure-freeze-2026-11`에 이 헤더가 들어 있으므로, 내일 배포하면 시연 화면 지도가 403으로 나온다.
- 앞서 추정한 "옛 CSS 캐시" 가설은 주원인이 아니었다. 다만 캐시 버스터 값이 오래된 건 사실이라 Step 1-B로 남긴다.

### Step 1-A. 핫픽스 (이 항목만 예외적으로 main 병합 허용)
- [ ] `main`에서 `hotfix/osm-referrer` 브랜치를 만든다.
- [ ] `Referrer-Policy`를 `no-referrer` → **`strict-origin-when-cross-origin`**으로 바꾼다.
  - 다른 사이트로는 출처(origin)만 전송하고 경로와 쿼리는 보내지 않으므로 개인정보 노출은 거의 늘지 않는다.
  - nginx 설정(`deploy/ncp/lb-mon/nginx/*.conf`)에 같은 헤더가 있으면 같은 값으로 맞춘다. 없으면 추가하지 않는다.
- [ ] Leaflet `L.tileLayer(...)` 옵션에 `referrerPolicy: "strict-origin-when-cross-origin"`을 추가한다(이중 보장).
- [ ] 타일 URL과 attribution을 설정값(`WAR_ALARM_MAP_TILE_URL`, `WAR_ALARM_MAP_TILE_ATTRIBUTION`, 기본값은 현재 OSM)으로 뺀다. OSM 정책도 URL을 하드코딩하지 말라고 권고한다. 템플릿에 주입하고, CSP `img-src`도 설정된 타일 호스트로 자동 구성한다.
- [ ] 기존에 `no-referrer`를 단언하는 테스트를 새 값으로 바꾸고, 템플릿의 tileLayer에 `referrerPolicy`가 있는지 정적 검사를 추가한다.
- [ ] 브라우저 확인: 크롬에서 강력 새로고침 후 타일이 정상인지, DevTools Network에서 타일 요청에 `Referer: http://127.0.0.1:<port>/`가 붙는지.
  - 그래도 403이면 IP 단위 일반 차단일 수 있다. 바로 다른 제공자로 바꾸지 말고, 증상과 응답 헤더를 보고서에 적고 멈춘다(사람이 판단).
- [ ] 게이트(`verify_all`, PG pytest skipped 0) 통과 후 main에 병합하고 **새 태그 `measure-freeze-2026-11-r2`**를 단다. 기존 태그는 지우지 않는다. push는 하지 않는다.
- [ ] `docs/REPORT.md` §4 보안 절에 한 줄 추가: "Referrer-Policy를 `strict-origin-when-cross-origin`으로 조정(OSM 타일 정책 준수, 외부에는 origin만 전송)". `ai-log.md`에도 "보안 헤더 강화가 외부 타일 정책 위반을 일으킨 사례"로 1건 추가한다(⑥ AI 오류 사례).
- [ ] 핫픽스 후 `claude/t20-ux-sensor`를 새 main 위로 rebase하고 나머지 Step을 진행한다.

### Step 1-B. 정적 파일 캐시 버스터 정리 (1h)
- T20에서 `dashboard.css`가 크게 바뀌었는데 템플릿의 `?v=20261125b`가 그대로다. `dashboard.js?v=20261121b`도 마찬가지다.
- [ ] Jinja 전역 함수 `static_url(path)`를 만든다. 파일 내용 sha256 앞 10자를 `?v=`로 붙이고, 시작 시 계산해 캐시한다. development 모드에서는 mtime이 바뀌면 갱신한다. 모든 템플릿의 하드코딩된 `?v=`를 교체한다.
- [ ] `/static` 응답에 `Cache-Control: no-cache`(ETag 재검증)를 붙인다.
- [ ] Leaflet 1.9.4(js, css, 마커 이미지)를 `web/static/vendor/leaflet/1.9.4/`로 자체 호스팅하고 `THIRD_PARTY.md`에 BSD-2-Clause로 등록한다. CSP에서 `https://unpkg.com`을 제거한다(남는 외부 출처는 타일 호스트뿐).
- [ ] 테스트: 템플릿에 수동 `?v=`가 없는지, 파일이 바뀌면 해시가 바뀌는지, CSP에 unpkg가 없는지.

---

## Step 2. 사파리에서 KPI 카드 글자가 잘리는 문제 + 교차 브라우저 점검 (필수, 1~1.5h)

### 진단
- `.kpi-card`가 `height: 96px; overflow: hidden`으로 고정돼 있다.
- 숫자 `.kpi-value`는 크로미움에서도 이미 넘친다(높이 48px, scrollHeight 53px).
- 사파리는 한글 시스템 폰트(Apple SD Gothic Neo)의 줄 높이가 더 커서, 숫자 아래 작은 라벨(예: "심각 0 · 경계 4")이 잘린다.

### 원칙
- **브라우저별로 따로 CSS를 만들지 않는다.** 고정 높이와 `overflow: hidden` 같은 근본 원인을 없애서 CSS 하나로 두 엔진에서 똑같이 보이게 한다. `-webkit-` 접두사 분기나 UA 감지는 금지.

### To-Do
- [ ] KPI 카드
  - `height` → `min-height: 96px`, `overflow: hidden` 제거
  - `.kpi-value { line-height: 1; font-variant-numeric: tabular-nums; }`
  - 라벨은 `line-height: 1.35`
  - 카드 내부는 `display: grid; align-content: center; gap: 4px;`로 세로 정렬
- [ ] 같은 패턴(고정 높이 + overflow hidden + 텍스트)이 대시보드, 상세, `/about`의 다른 곳에도 있는지 찾아서 같이 고친다. 고친 목록을 보고한다.
- [ ] **교차 브라우저 점검 스크립트** `scripts/ui_crossbrowser_check.py`
  - Playwright 사용: `pip install playwright` → `python -m playwright install chromium webkit`. dev 의존성에만 추가하고, 런타임 이미지에는 넣지 않는다.
  - 입력: 기본 URL(기본값 `http://127.0.0.1:8020`)
  - 대상 엔진: Chromium, WebKit(사파리 엔진)
  - 페이지와 뷰포트: `/`, `/incidents/<최근 id>`, `/about`을 1440×900과 375×812에서
  - 각 조합에서 확인할 것
    1. 지도 컨테이너 높이 300px 이상, `.leaflet-tile-loaded` 1장 이상(`/`만)
    2. 텍스트를 가진 요소 중 `scrollHeight > clientHeight + 1`이면서 `overflow`가 `hidden`/`clip`인 요소 0개
    3. 콘솔 에러 0
    4. 외부 요청이 OSM 타일 외에 0건
  - 결과 표를 출력하고, 스크린샷을 `evidence/ui_t21/<engine>_<page>_<viewport>.png`로 저장한다.
  - 하나라도 실패하면 종료 코드 1을 돌려준다.
- [ ] `verify_all.py`에 이 점검을 **선택 게이트**로 추가한다. 환경변수 `WAR_ALARM_UI_CHECK=1`일 때만 실행해서 CI를 무겁게 만들지 않는다.

---

## Step 3. 해상 데이터 분석 패널 (2.5~3.5h)

> 원칙: 숫자를 띄우는 게 아니라 **"평소 대비 얼마나 달라졌나"**를 보여준다. 수집이 끊긴 구간을 "0척"으로 읽지 않게 하는 게 가장 중요하다.

### 사용할 데이터 (이미 쌓이는 것만)
- `telemetry_snapshots`(10분 간격): `aisstream_sample_count`, `coastal_ais_count`, `tanker_count`, `korea_tanker_count`, `warship_count`, `gfw_chn_fishing_hours`, `gfw_sar_dark_detections`
- 라이브 페이로드의 GFW 30일 일별 시계열 `gfw_daily_series`. GFW는 약 4일 지연된다.
- 브렌트유와 원/달러 시계열(`fetch_market_history_30d`)

### 공통 가공 규칙 (`analysis/maritime.py`에 순수 함수로 두고 단위 테스트)
- **커버리지 필터**: `aisstream_sample_count == 0`이거나 직전 대비 90% 이상 급감한 스냅샷은 "수집 공백"으로 표시하고 집계에서 뺀다. 공백 비율을 패널 상단에 표시한다(예: "최근 7일 수집률 82%").
- **기준선**: 같은 시간대(시) 기준 최근 7일 중앙값. 변화는 `현재 ÷ 기준선` 배수와 MAD 기반 robust z로 표시한다.
- **표본 기준**: 유효 스냅샷이 24개 미만이거나 GFW 일수가 7일 미만이면 "표본 부족"으로 표시하고, 배수와 z를 숨긴다.
- **인과 표현 금지**: 화면 문구에 "때문에", "원인" 같은 인과 표현을 쓰지 않는다. "같은 기간", "함께 변함"까지만 쓴다.

### 지표 4개
- [ ] **① 서해 중국어선 조업시간 추이 (GFW, 30일)**
  - 일별 막대 + 7일 이동평균 선, 30일 중앙값 기준 배수
  - 최근 4일은 "GFW 지연 구간"으로 흐리게 표시
- [ ] **② 다크 선박 비율 (GFW SAR)**
  - 다크 비율 = SAR 탐지 중 AIS 미매칭 수 ÷ (SAR 탐지 + AIS 조업 선박 수 대용치). 정확한 분모 정의는 GFW 응답 필드를 확인해 정하고, 보고서와 툴팁에 정의를 적는다.
  - 의미: AIS를 끄고 움직이는 선박 비중. 상승은 감시 회피 증가로 해석될 수 있지만, 화면에는 "증가" 사실만 표시한다.
  - 일별 값이 7일 미만이면 "표본 부족"
- [ ] **③ 유조선 통항과 유가 (24h/7d)**
  - 한국 주변 유조선 수(`korea_tanker_count`)와 글로벌 요충지 유조선 수(`tanker_count`, global scope)를 기준선 대비 배수로 표시한다.
  - 같은 축 아래에 브렌트유 변화율을 작은 선으로 함께 보여준다. 상관계수는 계산하지 않는다(표본이 작아 오해를 부름).
- [ ] **④ 해역 선박 수 변화 + 수집률**
  - 연안 AIS 선박 수(`coastal_ais_count`) 7일 추이와 기준 배수, 수집률 막대
  - AIS 군함 수(`warship_count`)는 군함 대부분이 AIS를 끄므로 **참고용 회색 소형 표시**만 하고, 툴팁에 한계를 적는다.

### 구현
- [ ] 새 엔드포인트 `GET /api/v1/analysis/maritime?window=7d|30d&scope=korea_impact|global` (읽기 전용 세션, Redis 캐시 300초, 기존 캐시 유틸 재사용). 응답에 각 지표의 `series`, `baseline`, `ratio`, `robust_z`, `coverage`, `status`(`ok`/`insufficient`/`gap`)를 넣는다.
- [ ] 분석 탭에 "해상 동향" 섹션을 **GPS 교란 지수 바로 아래**에 추가한다. 카드 4장을 2×2로 배치하고 T20 다크 토큰을 따른다. 차트는 기존 Chart.js 사용 방식을 따른다. 새 외부 CDN은 금지.
- [ ] 각 카드 오른쪽 위에 상태 칩(`정상 범위` / `평시 대비 1.8×` / `표본 부족` / `수집 공백`)
- [ ] 사건 연결: 해당 기간에 해상 관련 사건(`border_clash`, `force_protection` 중 해역 권역)이 있으면 차트 위에 세로 점선 마커를 그리고, 클릭하면 사건 상세로 이동한다.
- [ ] 테스트
  - 커버리지 필터(0 표본과 급감 스냅샷 제외)
  - 표본 부족 처리
  - 기준선과 배수 계산(고정 픽스처)
  - 엔드포인트 스키마와 캐시
  - 인과 표현 금지어가 템플릿에 없는지 정적 검사
- [ ] 로컬 DB 기준 실제 상태(지표별 status, 유효 표본 수, 수집률)를 완료 보고에 남긴다. 데이터가 부족하면 "표본 부족" 화면 그대로 스크린샷을 찍는다. 가짜 데이터를 채우지 않는다.

---

## 완료 보고 (이 파일 맨 아래 `## 완료 보고`)
- Step별 상태, 커밋 해시, 변경 파일
- pytest `N passed, 0 skipped`, verify_all 결과, `WAR_ALARM_UI_CHECK=1` 교차 브라우저 결과 표(엔진 × 페이지 × 뷰포트)
- Step 1-A: 핫픽스 커밋·태그, 타일 요청의 Referer 헤더 확인 결과, 남은 403 여부
- Step 1-B: CSP 최종 문자열, 캐시 버스터 적용 템플릿 목록
- Step 2: 고친 고정 높이 요소 목록
- Step 3: 지표별 status, 표본 수, 다크 비율 분모 정의
- 사용자에게 안내할 것(크롬 강력 새로고침 등)
- 병합 시 주의사항(새 마이그레이션 유무, Playwright가 dev 의존성에만 있는지)

---

## 완료 보고

작성: 2026-11-26. 작업 브랜치 `claude/t21-browser-maritime-analysis-3e56f2`(리베이스된 `claude/t20-ux-sensor` 위). **main에는 Step 1-A 핫픽스만 반영했고 push는 하지 않았다.**

### Step별 상태·커밋

| Step | 상태 | 커밋 | 비고 |
| :--- | :--- | :--- | :--- |
| 1-A 핫픽스 | 완료, main 병합 + 태그 | main `da27719`, `3342b3e` / 태그 `measure-freeze-2026-11-r2` → `3342b3e` | 아래 "정정" 참조 |
| (rebase) | 완료 | `claude/t20-ux-sensor`를 main(`3342b3e`) 위로 rebase, 충돌 없음 | |
| 0 정정 두 종류 분리 | 완료 | `326aa2c` | 마이그레이션 0013 포함 |
| 1-B 캐시 버스터·Leaflet | 완료 | `f5adde0` | |
| 2 KPI + 교차 브라우저 | 완료 | `fc888fe` | |
| 3 해상 분석 패널 | 완료 | `7ae2b3e` | 마이그레이션 없음 |

**정정(투명 공개)**: 핫픽스 첫 커밋 `da27719`는 게이트를 통과시킨 두 수정(테스트 fixture의 sqlite variant 가드, `deploy/.env.example`의 타일 설정 두 줄)을 빠뜨린 채 먼저 병합됐다(미커밋 상태로 두었다가 브랜치 이동 중 잃었다). main에서 게이트 실패 상태였으므로 후속 커밋 `3342b3e`로 보완하고, push 전인 로컬 태그 `measure-freeze-2026-11-r2`를 `3342b3e`로 옮겼다. 이후 `t20-ux-sensor`와 이 브랜치를 다시 rebase했다. 기존 태그 `measure-freeze-2026-11`은 건드리지 않았다. 문서가 "deploy/ 변경 금지"라고 했지만 `deploy/.env.example`은 거버넌스 테스트(`test_env_examples_instantiate_settings`)가 모든 Settings 필드의 선언을 요구해 주석 처리된 예시 두 줄만 추가했다(동작 변화 없음).

### 게이트 결과 (이 브랜치 최종)
- pytest(PostgreSQL 포함, `WAR_ALARM_TEST_DATABASE_URL` 지정): **792 passed, 0 skipped**
- `verify_all.py`: ruff · mypy · secret-scan · pytest · runtime smoke **5/5 PASS**
- `WAR_ALARM_UI_CHECK=1` 선택 게이트(`ui-crossbrowser-optional`): **PASS**
- main(`3342b3e`) 단독으로도 PG pytest 673 passed(skipped 0) + verify_all PASS 확인.

### 교차 브라우저 점검 결과 (`scripts/ui_crossbrowser_check.py`, 12/12 PASS)

| 엔진 | 페이지 | 1440×900 | 375×812 |
| :--- | :--- | :--- | :--- |
| Chromium | 대시보드(지도 540px, 타일 15/6장) | PASS | PASS |
| Chromium | 사건 상세 | PASS | PASS |
| Chromium | /about | PASS | PASS |
| WebKit | 대시보드(지도 540px, 타일 15/6장) | PASS | PASS |
| WebKit | 사건 상세 | PASS | PASS |
| WebKit | /about | PASS | PASS |

각 조합: 잘린 요소 0, 콘솔 에러 0, OSM 타일 외 외부 요청 0. 대시보드는 센서·분석 탭도 열어 점검한다. 스크린샷은 `evidence/ui_t21/`. 수정 전(KPI CSS를 되돌린 상태) 같은 스크립트는 Chromium·WebKit 모두에서 `span.kpi-sub scrollHeight=14 clientHeight=11`을 잡아 8/12로 실패했다(스크립트가 실제 버그를 감지함을 확인).

### Step 0 — 정정 두 종류
- 분류: `경보 문자 정정`(`alert_misfire`, 추가 발송 유지) / `정정 보도`(`incident_denial`, 추가 발송 억제). 컬럼 `incidents.correction_kind`(nullable, 0013). 정정 기록은 있는데 종류가 비어 있는 기존 행은 `incident_denial`로 취급한다(T19 동작 보존).
- **문서의 정규식에 두 가지를 보강했다(판단 필요)**: ① `문자 오류`(예: 재난문자오류)를 경보 문자 정정에 추가 — 이게 없으면 실제 울릉도 경계경보 사건 #2072가 "사건 부인"으로 분류됐다. ② `오발령`은 사건 부인 쪽에 둠(기존 동작 유지, 기존 테스트가 이를 요구). 두 종류가 한 글에 섞이면 사건 부인이 이긴다. 위 두 목록에 해당하지 않는 정정 표현(예: 단순 `정정`)은 보수적으로 사건 부인이다.
- 부인 억제는 `record_assessment_and_enqueue_alerts`에서만 일어나며 `alert_misfire`는 막지 않는다. 사건 부인만 지도 마커를 흐리게 한다(`list_corrected_incident_ids`).
- **로컬 DB dry-run(`recheck-corrections --hours 168`)**: 로컬 Docker DB에 0013을 직접 적용하지 않으려고 `pg_dump`한 스크래치 복제본(`war_alarm_t21_scratch`)에서 실행했다. apply는 하지 않았다(사람이 결정). 전문: `evidence/t21/recheck_corrections_dryrun_168h.txt`.
  - 스캔 3,360건, 정정 보고 5건(#2120 #2245 #2692 #2805 #2891 → 모두 `alert_misfire`), 혼합 1건(#2072).
  - **경보 문자 정정(추가 발송 유지)**: #2072, #2379, #2596, #2750, #2855 (5건 전부 기존 "정정 보도 있음" → 라벨 교체 대상 `relabeled`)
  - **사건 부인(발송 억제)**: 없음
  - 대상 못 찾은 정정 보고: #2120, #2245 (같은 권역·48시간 안에 연결할 사건 없음)
- 테스트: `tests/test_t21_correction_kinds.py` 등(분류, 배지·상세 문구, 아웃박스 억제, 부인이 우선, recheck 두 종류 ID와 legacy 재라벨).

### Step 1-A — 핫픽스
- 변경: `Referrer-Policy: strict-origin-when-cross-origin`, Leaflet `referrerPolicy` 옵션 이중 지정, `WAR_ALARM_MAP_TILE_URL` / `WAR_ALARM_MAP_TILE_ATTRIBUTION` 설정화, CSP `img-src`가 타일 호스트로 자동 구성. nginx(`deploy/ncp/lb-mon/nginx/*.conf`)에는 해당 헤더가 없어 추가하지 않았다. `docs/REPORT.md` §4.1과 `ai-log.md` 사례 14 추가.
- 브라우저 확인(앱 내 Chromium 창, 강력 새로고침 상황 아님): 타일 `img.leaflet-tile`이 `referrerPolicy=strict-origin-when-cross-origin`, 폭 256 정상 디코딩, 403 안내 이미지가 아닌 실제 지도 렌더링, 타일 15장 로드. **DevTools Network의 `Referer` 헤더 값은 이 도구로 읽을 수 없어 직접 확인하지 못했다**(속성과 렌더링으로 간접 확인). `curl`은 Referer 유무와 무관하게 200이라 차단 조건을 재현하지 못했다. **남은 403은 관측되지 않았다.**

### Step 1-B
- **CSP 최종**: `default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://*.tile.openstreetmap.org; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'` (외부 출처는 타일 호스트뿐).
- `static_url()` 적용 템플릿: `base.html`, `dashboard.html`, `about.html`(`incident_detail.html`·`admin.html`은 `base.html`을 상속). `/static`은 `Cache-Control: no-cache`(ETag 재검증, 304 확인).
- Leaflet 1.9.4는 npm 배포본을 받아 템플릿에 고정돼 있던 SRI 해시와 **바이트 단위로 일치**함을 확인한 뒤 `web/static/vendor/leaflet/1.9.4/`에 넣었다(소스맵은 제외). `THIRD_PARTY.md`에 BSD-2-Clause로 등록.

### Step 2 — 고친 고정 높이 요소
- `.kpi-card`: `height: 96px; overflow: hidden` → `min-height: 96px`, `overflow` 제거, `display: grid; align-content: center; gap: 4px`.
- `.kpi-value`에 `font-variant-numeric: tabular-nums`, `.kpi-label`·`.kpi-sub` 줄 높이 `1.2` → `1.35`. 실제 잘림은 `.kpi-sub`(단일 줄 말줄임, `overflow: hidden`)의 낮은 줄 높이에서 났다.
- 같은 패턴 전수 점검(정적 grep + 모든 탭을 연 런타임 점검): 대시보드·상세·/about에서 추가로 잘리는 요소는 없었다. 의도된 잘림은 그대로 둠 — `-webkit-line-clamp`(요약 2줄), `.risk-bar-track`(6px 막대, 텍스트 없음), Leaflet 지도 뷰포트(점검 스크립트의 명시적 예외 두 가지).

### Step 3 — 해상 동향
- 구성: `analysis/maritime.py`(순수 함수), `analysis/maritime_report.py`(조립), `api/v1/analysis.py`(`GET /api/v1/analysis/maritime?window=7d|30d&scope=korea_impact|global`, 읽기 전용 세션, 기존 캐시 유틸로 Redis 300초, 캐시 키에 window·scope 포함), `web/static/js/maritime_panel.js`(인라인 SVG, 새 CDN 없음).
- **다크 비율 분모 정의**: 다크 비율 = SAR 탐지 중 AIS 미매칭(응답 행의 `flag` 없음) 건수 ÷ **SAR 전체 탐지 건수(AIS 매칭 + 미매칭)**. 문서가 제안한 "SAR 탐지 + AIS 조업 선박 수 대용치"는 쓰지 않았다 — SAR 전체 탐지가 이미 매칭된 선박을 포함해 더하면 이중 계산이 되고, GFW 응답에 전체 탐지 수(`sar_total_detections`)가 있다. 이를 위해 GFW 일별 시계열에 `sar_total_detections` 필드를 **추가**했다(기존 필드·계약 불변). 하루 탐지 5건 미만이면 값 없음. 정의는 카드 ⓘ 툴팁에도 있다.
- **그 밖의 정의**: 커버리지 공백 = `aisstream_sample_count == 0` 또는 직전 스냅샷 대비 90% 이상 급감. 기준선 = 같은 한국시간 시각의 최근 7일 중앙값(현재 = 최근 6시간 유효 스냅샷 중앙값, 같은 시간대 과거 표본 3개 미만이면 표본 부족). GFW는 최근 4일을 지연 구간으로 표시하고 기준선·현재값 계산에서 뺀다(현재 = 지연 제외 최근 3일 평균, 기준선 = 지연 제외 30일 중앙값). 상태 칩은 배수 1.5× 이상(또는 2/3 이하)이고 |z|≥2일 때만 "평시 대비 N×".
- 사건 연결: `border_clash`·`force_protection` 중 해역(서해·동해·남해·섬, 글로벌 범위는 요충지 포함)을 세로 점선으로 표시하고 클릭하면 사건 상세로 이동. 사건 부인으로 정정된 건은 제외, 경보 문자 정정 건은 유지. 인과 표현은 템플릿·JS·파이썬 문구에서 정적 검사로 막았다.
- **로컬 DB(2026-11-26 10:57 KST 기준 스크래치 복제본) 실제 상태** — 원본 JSON은 `evidence/t21/maritime_*.json`, 화면은 `evidence/ui_t21/maritime_*.png`. 가짜 데이터는 채우지 않았다.

| 카드 | status | 유효 표본 | 사유 |
| :--- | :--- | ---: | :--- |
| ① 서해 중국어선 조업시간 | insufficient (표본 부족) | 0 / 7일 | **(정정)** 스크래치 서버를 `.env` 없이 띄워 GFW 토큰이 로드되지 않았을 뿐, 토큰은 `.env`에 있다. `.env`를 불러 다시 측정한 결과는 아래 |
| ② 다크 선박 비율 | insufficient (표본 부족) | 0 / 7일 | 위와 동일 |
| ③ 한국 주변 유조선 | gap (수집 공백) | 83 / 24 | 최근 6시간 유효 스냅샷 없음 |
| ③ 글로벌 요충지 유조선 | gap (수집 공백) | 57 / 24 | 위와 동일 |
| ④ 연안 선박 수 | gap (수집 공백) | 66 / 24 | 위와 동일 |

  - **`.env`(GFW 토큰 포함)를 불러 재측정(2026-11-26, 30일 창)**: ① 조업시간 status `ok`, 유효 31/7일, 현재(지연 제외 최근 3일 평균) 37,792시간/일 vs 30일 중앙값 55,636 → 0.68×, z −1.03, "정상 범위". ② 다크 비율 status `ok`, 유효 25/7일, 현재 39.3% vs 중앙값 53.8% → 0.73×, z −0.82, "정상 범위"(탐지 5건 미만인 날은 값 없음). ③④는 위 표와 같다. GFW 최신 관측일은 11/22(지연 4일).
  - 수집률(한반도, 최근 7일): **86.5%**(스냅샷 96건 중 공백 13건). 글로벌 범위는 79.2%(72건 중 15건). 오늘 07:07 KST 이후 스냅샷이 모두 `aisstream_sample_count = 0`이어서 최근 구간이 전부 공백으로 걸러졌다 — 패널이 이를 "0척"으로 읽지 않게 막은 실제 사례다. AISStream 수집이 왜 0으로 떨어졌는지는 이번 범위 밖이라 확인하지 않았다.
  - 같은 기간 해역 관련 사건: 한반도 1건(#2711), 글로벌 3건.

### 사용자에게 안내할 것
- 크롬은 **강력 새로고침(Cmd+Shift+R)** 한 번이면 새 타일·정적 파일이 들어온다. 이제 정적 파일 URL이 내용 해시라 이후에는 자동으로 갱신된다.
- **8020에서 돌고 있는 개발 서버는 재시작이 필요하다.** `claude/t20-ux-sensor`를 rebase하면서 그 서버가 읽는 워크트리(`t20-ux-design-e58088`)의 코드·템플릿이 바뀌어, 점검 시점에 `/`가 HTTP 500을 냈다(메모리에 올라간 옛 라우터가 새 템플릿의 `map_tile` 변수를 넘기지 않음). (2026-11-26 마이그레이션 적용 후 이 브랜치 코드로 재시작해 `/`, `/about`, `/health/ready`, 해상 분석 API가 모두 200. 재시작 시 `--env-file ../.env`로 GFW 토큰 등 환경을 불러와야 한다.)
- 배포(NCP)로 가려면 새 이미지 + 마이그레이션 0013이 필요하다.

### 병합 시 주의사항
- **새 마이그레이션 `0013_t21_correction_kind`**(`incidents.correction_kind` nullable 추가, 메타데이터만 변경, 왕복 확인됨). 배포 전에 `alembic upgrade head`가 필요하다. 로컬 Docker `war_alarm` DB에는 2026-11-26에 사용자 요청으로 적용했다(`0013_t21_correction_kind (head)`, 컬럼 nullable 확인). 8020 개발 서버도 이 브랜치 코드로 재시작했다. `recheck-corrections --apply`는 아직 실행하지 않았다.
- Playwright는 `pyproject.toml`의 **dev 의존성에만** 있고 `Dockerfile`·런타임 의존성에는 없다(테스트가 확인). 이번 세션에서는 프로젝트 venv 설치가 권한 거부되어 스크래치 디렉터리의 별도 venv에 설치하고 `WAR_ALARM_UI_CHECK_PYTHON`으로 지정했다. 프로젝트 venv에서 직접 쓰려면 `pip install -e '.[dev]' && python -m playwright install chromium webkit`.
- `claude/t20-ux-sensor` 브랜치는 main 위로 rebase되어 커밋 해시가 바뀌었다(원격 `origin/claude/t20-ux-sensor`는 옛 해시 — push하면 force가 필요하다, 하지 않았다).
- 이 브랜치는 `main`에 병합하지 않았다(문서 지시). 변경 파일은 약 84개이며 대부분 T20 커밋이다.
- 문서의 Step 3은 "기존 Chart.js 사용 방식"이라고 했지만 이 코드베이스에는 Chart.js가 없고 캔버스·SVG를 직접 그린다. 같은 방식(인라인 SVG, 새 CDN 없음)을 따랐다.
- `.env`, `terraform/`, `/health/*`, `/api/v1/incidents`·`/api/v1/map/incidents` 기존 계약은 바꾸지 않았다(응답에 `correction_kind` 필드 추가만 있음).

### 후속 수정 (2026-11-26, 사용자 확인 후)
- 지도: 위기사건 마커가 기지 마커에 가려지던 문제 — Leaflet은 마커를 위도로 쌓으므로 위기사건 마커에 `zIndexOffset: 10000`을 주어 기지·항공기·선박·지진 마커 위로 올렸다(브라우저에서 위기사건 z-index 최대 11503 vs 그 외 최대 0 이하 확인).
- 해상 동향: 스냅샷이 3일치뿐인데 30일 축을 그려 수집 시작 전 구간이 빗금 "공백" 블록으로 보이던 문제 — 축을 수집 시작 시점의 버킷부터 그리고, 그 이전은 공백이 아니라 "아직 수집하지 않은 기간"이라는 문구를 표시한다.

### 후속 수정 2 (2026-11-26, 사용자 확인 후)
- **7일/30일 선택이 GFW 카드에도 적용**: 제목은 "(최근 7일)"/"(최근 30일)"이고, 막대는 선택한 기간만 그린다. 기준선(중앙값)은 항상 지연 구간을 뺀 전체 일수로 계산한다.
- **ⓘ 정의는 클릭하면 카드 안에 펼쳐진다**(기본 `title` 툴팁은 지연이 길고 터치에서 안 뜸). **날짜 눈금**을 모든 차트 아래에 추가했다(짧은 구간은 시각 포함).
- **끊겨 보이던 선**: 7일은 3시간, 30일은 12시간 버킷으로 키우고, 유효한 점 사이는 실선(연속)·공백을 건너뛴 구간은 점선으로 이어 그린다. 공백은 옅은 음영으로 남긴다(0으로 그리지 않음).
- **호버 정보**: `hover_tips.js`(공용, `data-tip`)로 즉시 뜨는 툴팁을 만들어 해상 동향의 모든 차트(막대·선 구간·유가·수집률·요충지 행·사건 점선)와 분석 탭의 "분야별 최근 7일 경보급 건수" 막대에 날짜와 건수를 보여준다. 마우스·키보드 포커스·터치 모두 동작.
- **글로벌 범위는 전용 구성**: 한반도 카드 복사본이 아니라 ① 요충지 해역 선박 활동량(GFW 선박 출현 시간, 5개 요충지) ② 요충지별 유조선 현황(7곳, 현재값 + 쌓이는 기록 기준 평시 대비) ③ 요충지 유조선 합계 + 유가 ④ 요충지 AIS 수신 선박 + 수집률(군함은 참고용). 서해 조업·다크 비율·연안 AIS는 한반도 전용이라 글로벌에서는 나오지 않는다.
  - 요충지별 시계열은 기존 스냅샷에 없었다. 글로벌 스냅샷의 `metrics_json`에 `chokepoint_tankers`/`chokepoint_vessels`를 **이번 업데이트부터** 저장한다(마이그레이션 없음). 기록이 24개 쌓이기 전에는 현재 수신 값만 보이고 "평시 대비"는 숨긴다("요충지별 기록 N/24개 — 쌓이는 중").
  - 검증: 교차 브라우저 점검에 글로벌 대시보드(`/?scope=global`)를 추가해 16/16 PASS, pytest 801 passed, `verify_all` + 선택 게이트 PASS. 스크린샷은 `evidence/ui_t21/maritime_*_{korea_impact,global}_{7d,30d}.png`, 툴팁 예시는 `hover_tip_*.png`.
