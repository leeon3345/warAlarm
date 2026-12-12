# T28. 한반도 긴장도 지수 v1 (기존 신호 교차 확인)

- 작성: 2026-12-03 (설계 세션)
- 시작 조건: **T27 병합 이후**(같은 `dashboard.html`을 건드리므로 동시 진행 금지)
- 목적: 지금 상단 "안전 점수"는 뉴스 사건 점수만으로 계산한다(`db/repositories.py` 2508행 부근). 이미 모으고 있는 센서 신호(군용기 ADS-B, GPS 교란, 선박, 시장, 지진)를 **평소 대비 이상 여부**로 묶어 하나의 단계와 근거로 보여 주고, 단계가 오르면 알린다.
- 예상 작업 시간: 5~6시간. 우선순위: ① 계산 모듈 + 상황판 카드 + `/about` 방법론 + **Step 2-B 근거 보기·FAA 수정** → ② 디스코드 알림 → ③ 7일 추이

## 핵심 원칙
- **확률이 아니다.** "전쟁 가능성 n%" 같은 표현 금지. 정답 데이터가 없어 보정할 수 없다. 화면에 "평소 대비 이상 신호의 교차 확인이며 예측이나 확률이 아닙니다"를 명시한다.
- **설명 가능해야 한다.** 가중합 점수보다 **규칙 기반 단계**를 쓰고, 단계마다 "어떤 신호가 왜 올렸는지"를 보여 준다.
- **데이터가 없으면 없다고 말한다.** 기준선이 부족한 지표는 "기준선 축적 중"으로 표시하고 단계 계산에서 빼며, 빠진 지표 목록을 함께 보여 준다(새로 배포한 NCP는 처음 며칠 동안 센서 기준선이 비어 있다).

## 절대 하지 말 것
- 새 외부 데이터 소스, tinyproxy allowlist 도메인 추가(egress 변경 없음)
- DB 스키마 변경·마이그레이션 추가(필요한 값은 `telemetry_snapshots`·`incidents`에서 계산)
- 실제 NCP 접속, 실제 웹훅·키를 파일·테스트에 쓰기, main 병합·push·태그
- 기존 안전 점수 계산을 지우거나 의미를 바꾸기(새 지수는 별도로 추가)

## 이미 있는 것 (먼저 읽고 재사용할 것)
| 무엇 | 위치 |
| :--- | :--- |
| 센서 시계열 저장 | `db/models.py` `TelemetrySnapshot`(`military_count`, `gps_low_nacp_count`/`gps_checked_count`, `warship_count`, `coastal_ais_count`, `gfw_sar_dark_detections`, `earthquake_count`, `usd_krw`, `kospi`, `brent_crude` 등), 기록은 `worker.py` `_maybe_record_telemetry_snapshots` |
| GPS 교란 지수(중앙값 기준선, 표본 부족 처리) | `web/sensor_insight.py` `compute_gps_jamming_index`, `summarize_gps` |
| 지표별 이상 판정(normal/elevated/spike) | `db/repositories.py` `_compute_metric_summary`, `/api/v1/status/signals/history` |
| 시장 30일 이력 | `monitoring/telemetry_signals.py` `fetch_market_history_30d`(배포 직후에도 바로 사용 가능) |
| 지진 이벤트(한반도 범위, 깊이) | `telemetry_signals.py` `_fetch_usgs_seismic_signal`(`in_korea`, `depth_km`) |
| 뉴스 기반 점수와 7일 기준선 | `repositories.py` 안전 점수 계산, `web/router.py` 기준선 문구 |
| 알림 경로 | 기존 outbox·notifier(`engine/service.py` `resolve_discord_topic_channel`) — 웹훅 직접 호출 금지 |

## Step 1. 계산 모듈 `src/war_alarm/analysis/tension_index.py`
- [ ] 순수 함수 `compute_tension(inputs, *, now) -> TensionResult`(DB 접근 없음). 입력 조립은 별도 함수가 `telemetry_snapshots`·`incidents`·시장 이력에서 만든다.
- [ ] 하위 지표 6개. 각 지표는 `normal / elevated / spike / insufficient` 중 하나와 한 줄 근거를 낸다.

| 하위 지표 | 판정 (초기값, 상수로 한곳에) |
| :--- | :--- |
| 보도 | 최근 24h 심각·경계 사건 점수 vs 7일 기준선(기존 계산 재사용) |
| 군용 항공 | 최근 6h `military_count` 평균 vs 7일 중앙값(유효 스냅샷 24개 미만이면 insufficient). ADS-B에는 북·중·러 군용기가 거의 보이지 않는다는 한계를 근거 문구에 포함 |
| GPS 교란 | `compute_gps_jamming_index` 결과를 그대로 매핑 |
| 해상 | `warship_count`, `gfw_sar_dark_detections`, `coastal_ais_count` 급변 vs 기준선(`_compute_metric_summary` 규칙) |
| 시장 | 원/달러 일간 변동률·코스피 일간 변동률을 30일 표준편차로 나눈 z-score. |z|≥2 elevated, ≥3 spike(원화 약세·코스피 하락 방향만 상승으로 본다) |
| 지진 플래그 | 풍계리 핵실험장 주변(좌표·반경은 공개 자료로 확인해 상수로, 출처를 주석에) 얕은 지진(깊이 ≤ 10 km, 규모 ≥ 2.5) 발생 시 `spike` + "핵실험 의심(미확인)". 같은 시간대에 "인공지진/핵실험" 사건이 있으면 "보도 확인" 표시 |

- [ ] 종합 단계(규칙 기반, 위에서부터 처음 맞는 것):
  - **심각(4)**: 지진 플래그 + 보도 확인, 또는 보도 spike 포함 spike 3개 이상
  - **경계(3)**: 지진 플래그, 또는 보도 spike + 센서 spike 1개 이상
  - **주의(2)**: elevated 이상 2개 이상, 또는 spike 1개
  - **관심(1)**: elevated 1개
  - **정상(0)**: 그 외
  - 센서 하나만 튀는 경우가 3단계 이상으로 가지 않게 한다(지진 플래그 예외).
- [ ] 결과: `level`, `label`, `reasons`(상위 3개, 사람이 읽는 문장: "군용기 평소의 3.1배", "원/달러 +1.8%(z=2.4)"), `subindicators`(6개 상태), `data_gaps`(insufficient 목록), `computed_at`, `method_version`.

## Step 2. API와 상황판 카드
- [ ] `GET /api/v1/analysis/tension?scope=korea_impact|global` 공개 읽기 전용. 진단 정보(HTTP 오류, 내부 상태)는 넣지 않는다(T27 Step 5 원칙). 기존 캐시 방식에 맞춰 짧은 TTL.
- [ ] 상황판 상단에 카드: 단계 배지(색은 기존 심각도 CSS 변수), 근거 3줄, 6개 하위 지표 칩(정상/상승/급등/축적 중), 하단 "평소 대비 이상 신호의 교차 확인이며 예측·확률이 아닙니다 · 방법 보기(/about#tension)". 기존 안전 점수 카드와 겹치면 배치를 정리하되 기존 정보는 지우지 않는다.
- [ ] `/about`에 "긴장도 지수 방법론" 절: 지표별 데이터 출처, 판정 규칙 표, 한계(ADS-B 가시성, 시장은 비안보 요인으로도 움직임, 기준선 축적 기간, 예측 아님).

## Step 2-B. 센서·시장 신호의 "근거 보기"와 FAA 공항 폐쇄 오표시 수정
점검 결과(2026-12-03, 설계 세션): 글로벌 범위 센서 카드의 "공항폐쇄 3"은 뉴스가 아니라 **미 FAA NAS Status API**(`telemetry_signals.py` `_fetch_faa_nas_events`, 미국 공항만)에서 왔다. 그날 3건(LGA·PNS·SNA)은 모두 NOTAM의 **정기 야간 폐쇄/통행금지**였다(`AD AP CLSD EXC HEL`, `CLSD DLY 0730-1415` 등). 그런데 화면은 폐쇄가 1건이라도 있으면 노란 경고색을 쓰고, 사유는 존재하지 않는 `reason` 필드를 읽어 항상 "폐쇄"로만 나오며, 공항 이름·시간·원문·출처 링크가 없다. 다른 센서·시장 신호도 이상이 떠도 원천 데이터를 볼 방법이 없다.
- [ ] FAA: 폐쇄 항목에서 `airportLongName`, `startTime/endTime`(KST로), NOTAM `simpleText`를 보존한다. **정기 폐쇄 판별**(예: `CLSD EXC HEL`, `CLSD DLY hhmm-hhmm`, 현지 야간 시간대의 12시간 미만 폐쇄)을 넣어 "정기 폐쇄(일상)"는 회색으로 따로 세고, 경고색은 ground stop과 비정기 폐쇄에만 쓴다. 라벨은 "미국 FAA(미국 공항만)"으로 범위를 명시. 판별 규칙은 실제 NOTAM 문자열 3건(위)을 회귀 테스트로.
- [ ] **모든 센서·시장 카드에 "근거 보기"**(펼침 또는 팝오버): 출처 이름, 원천 링크, 관측 시각, 판정에 쓴 원자료.
  - 시장: 심볼(`KRW=X`, `^KS11`, `BZ=F`), 최신·전일 값, 변동률·z-score, Yahoo Finance 시세 페이지 링크
  - 군용기: 콜사인·기종·위치 상위 N개, 출처(adsb.fi / adsb.lol) 링크
  - 지진: 이벤트별 규모·깊이·시각·USGS 이벤트 페이지(`properties.url`)
  - 선박·GPS: 표본 수, 기준선 값, 출처(aisstream / GFW / KODIS)
  - FAA: 위 항목 + https://nasstatus.faa.gov 링크
- [ ] 긴장도 지수 카드의 근거 문장(Step 1 `reasons`)도 같은 "근거 보기"로 연결한다.
- [ ] FAA·우주기상처럼 한반도 안보와 무관한 신호는 **긴장도 지수 입력에서 제외**한다(표시만).
- [ ] 외부 링크는 `rel="noopener noreferrer"`, 원자료 문자열은 escape. 새 외부 요청·egress 추가 없음(이미 받는 응답에서 필드만 더 보존).

## Step 3. 디스코드 알림
- [ ] 워커 주기에서 지수를 계산하고, **단계가 주의(2) 이상으로 올라갈 때만** 기존 outbox로 `korea_security` 채널에 알림. 내용: 새 단계, 근거 3줄, 빠진 지표, 상황판 링크.
- [ ] 흔들림 방지: 내려가는 것은 연속 2회 낮게 계산될 때만 인정, 같은 단계 재알림은 60분 쿨다운. 마지막 알림 상태는 Redis 키(없으면 프로세스 메모리, fail-open)에 둔다.
- [ ] 이 알림도 기존 AI 이견·정정 정책과 충돌하지 않는지 확인(지수 알림은 사건 알림과 별개 유형으로 표시).

## Step 4. 7일 추이 (시간 남으면)
- [ ] 스냅샷을 1시간 버킷으로 다시 계산한 단계 추이를 카드에 스파크라인으로(`spark_points` 재사용). 저장하지 않고 계산.

## Step 5. 로컬 재생 점검과 문서
- [ ] 로컬 DB의 최근 7일 스냅샷·사건으로 1시간마다 지수를 다시 계산해 `evidence/t28/tension_7d_local.txt`에 단계 분포·상승 시점·근거를 남기고, 같은 시점의 실제 사건과 대조한 소견(맞은 것, 과민/둔감했던 것)을 적는다. 수치를 꾸미지 않는다.
- [ ] REPORT용 "긴장도 지수" 절 원고를 `docs/report_inbox/T28_tension_index.md`에 쓴다(⑦ 차별점): 설계 원칙, 규칙 표, 한계, 로컬 재생 결과 요약. 실배포 수치는 `[실측 대기]`. **`docs/REPORT.md`·README는 직접 고치지 않는다**(T29 보고서 세션이 반영).
- [ ] 같은 inbox 파일에 ⑦ 확장 계획 한 줄: 항행경보·NOTAM(북한 위성 발사 통보 구간)은 사건 이전에 알 수 있는 공개 신호이므로 다음 단계 후보(새 수집기·egress 필요).

## 통과 게이트
- [ ] 단위 테스트: 단계 규칙 표의 각 행, 센서 하나만 튈 때 3단계 미만, insufficient 지표 제외와 `data_gaps`, 지진 플래그(범위 안/밖, 깊이, 규모), 시장 z-score 방향, 흔들림 방지와 쿨다운
- [ ] API 스키마 테스트, 공개 HTML에 "확률이 아닙니다" 문구 존재, 알림 메시지에 웹훅·키 없음
- [ ] FAA 정기 폐쇄 판별 회귀 테스트(LGA·PNS·SNA 실제 NOTAM), 근거 보기 링크가 각 센서에 존재
- [ ] 전체 pytest(PostgreSQL 포함, skipped 0), ruff, mypy, gitleaks
- [ ] `git diff main -- migrations/ deploy/ncp/lb-mon/tinyproxy/` 비어 있음
- [ ] 로컬 화면 캡처 `evidence/t28/card_{korea,global}.png`(Chromium·WebKit)

## 배포 태그와의 관계
- T28이 **토요일까지 병합되면** rc4 태그는 T28 병합 뒤에 붙인다(배포·영상에 포함).
- 늦어지면 rc4는 T27 기준으로 태그해 배포하고, T28은 REPORT 설계 절로만 반영한다. 배포를 T28 때문에 미루지 않는다.

## 완료 보고 양식
1. 커밋 해시·브랜치, 바뀐 파일 목록
2. 단계 규칙 최종값(상수 표)과 바꾼 이유
3. 로컬 7일 재생 요약(단계별 시간 비율, 상승 시점 상위 5개와 실제 사건 대조)
4. 캡처 경로, 테스트 결과
5. 남은 한계와 사람이 결정할 것(임계값 조정 등)
