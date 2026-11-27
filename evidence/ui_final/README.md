# 최종 UI 스크린샷 (T22 Step 1-B)

- 촬영 시각: 2026-11-27 12:28~12:31 KST (Playwright Chromium, 1440×900 · 모바일 1장은 375×812 @2x)
- 코드: 태그 `release-2026-12-rc1`(촬영 시점). 이후 `release-2026-12-rc2`는 정정 감지 오탐 수정(T24)만 다르며 화면 구성은 같다 = 커밋 `6dc8e1b` (이후 `fcc6cee`는 문서 커밋만 추가, 앱 코드 동일)
- 촬영 스크립트: [`scripts/capture_ui_final.py`](../../scripts/capture_ui_final.py) (재현 가능, 비밀번호는 환경변수로만 받고 출력하지 않음)
- 데이터: **실제 로컬 데이터**(로컬 Docker PostgreSQL 16 `war_alarm`, 수집 워커가 계속 적재 중). 가짜·합성 데이터 없음.

## 촬영 환경과 편차 (투명 공개)

| 항목 | 내용 |
| :--- | :--- |
| 앱 기동 방식 | 문서는 "워커 포함 compose 권장". 실행 중인 compose 이미지(`waralarm-api`)는 T21 이전 빌드이고 재빌드하면 사용자 컨테이너가 교체되므로, **태그 코드를 uvicorn(8031)으로 따로 띄워 같은 Docker PostgreSQL(수집 워커 포함 compose가 적재 중)에 연결**했다. 기존 8020·compose 프로세스는 건드리지 않았다. |
| 관리자 인증 | 촬영용 서버에만 일회용 랜덤 비밀번호를 환경변수로 주입했다(파일·화면에 남기지 않음, 서버 종료 시 폐기). 실제 `.env`의 키·웹훅은 사용하지 않았다. |
| 04번 | 실DB에는 0013 이전 정정 14건이 `correction_kind` 비어 있음(→ "정정 보도 있음"으로 표시). "경보 문자 정정 있음" 배지를 보이기 위해 **실DB를 `pg_dump`한 스크래치 복제본**에서 `war-alarm incidents recheck-corrections --hours 168 --apply`를 실행하고 그 복제본을 별도 서버(8032)로 띄워 촬영했다. 실DB에는 apply하지 않았다(사람이 결정). |
| 05번 | 현재 `AI 이견` 사건은 1건(#4159, 글로벌·CAUTION)이라 `scope=global` 7일 보기에서 찾았다. 카드는 상태 칩을 **하나만** 보이며 `AI 이견`이 `운영자 확인 필요`보다 우선하므로, "이견 + 검토 필요"를 한 카드에 담은 사례는 없다(`05b`는 별도 카드). |

## 파일 목록

| 파일 | 설명 |
| :--- | :--- |
| `01_dashboard_first_screen.png` | 기본 24시간 첫 화면: KPI 4칸(최고 심각도·신규 사건·GPS 교란 지수·마지막 수집) + 한반도 지도 + 센서 레이더 |
| `02_dashboard_72h_full.png` | `?window=3d` 전체 페이지: 지도, 사건 피드, 분야별 보드 |
| `03_incident_group_expanded.png` | 사건 묶음 카드(#4550)의 "관련 보도 2건"을 펼친 상태 |
| `04_correction_badges.png` | "경보 문자 정정 있음" 배지(#2379) — **스크래치 복제본(recheck apply 후)** 촬영 |
| `04b_correction_badge_real_db.png` | 실DB 레거시 정정 카드: 종류가 비어 "정정 보도 있음"으로 표시(T19 동작 보존) |
| `05_ai_dissent_review.png` | "AI 이견" 카드(#4159, 규칙은 위험·AI는 비위험) |
| `05b_operator_review.png` | "운영자 확인 필요" 카드(참고) |
| `06_incident_detail_sensor_context.png` | 사건 상세(#5066)의 전후 센서 맥락 카드 |
| `07_sensor_tab_gps_jamming.png` | 센서·시장 탭: 군용기·GPS 교란 시계열과 KPI |
| `08_analysis_maritime.png` | 분석 탭: GPS 교란 지수 + 해상 동향 4카드(서해 중국어선·다크 선박·유조선 통항·연안 AIS). 이번 촬영 시점에는 표본이 충분해 "정상 범위"로 표시됨 |
| `09_about_1440.png` · `10_about_375.png` | 소개 페이지 데스크톱 / 모바일 |
| `11_admin_console.png` | 관리자 콘솔(인증 후). 촬영 전 페이지 HTML을 비밀 패턴(웹훅 URL, 토큰, AIza 키, 관리자 비밀번호)으로 검사해 **0건**임을 확인했다. 화면에는 채널 이름·"연결됨"만 보이고 URL·키는 없다 |
| `12_admin_lockdown_401.txt` | `scripts/evidence_admin_lockdown.sh` 출력. `WAR_ALARM_ENVIRONMENT=production` 서버(8010)에서 10개 항목 모두 기대값(401/404/200/422) |
| `13_crossbrowser_table.txt` | `ui_crossbrowser_check.py` Chromium+WebKit 16/16 PASS |

기존 `evidence/ui_before_after/`, `ui_t20/`, `ui_t21/`은 그대로 둔다(개선 전/후 근거).
