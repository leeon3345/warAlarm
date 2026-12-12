# T30. 응답 속도 개선 + 범위 전환 즉시 표시 (배포 전 필수)

- 작성: 2026-12-04 (설계 세션, 로컬 8020에서 직접 측정)
- 시작 조건: main(6c56ccd 이후) 기준 새 워크트리. 레포 본체 브랜치 변경 금지.
- 예상 작업 시간: 3~4시간. **이 작업이 병합되면 rc4를 다시 태그한다(src 변경).**

## 측정 결과 (로컬, Redis 꺼짐, 같은 요청 2회 연속)
| 엔드포인트 | 1회 | 2회 |
| :--- | ---: | ---: |
| `/api/v1/map/incidents?days=7&hours=168&scope=global` | 3,365 ms | 5,826 ms |
| `/api/v1/analysis/country-risk?hours=168` | 4,713 ms | 4,860 ms |
| `/api/v1/analysis/tension/history?scope=korea_impact` | 3,760 ms | 3,757 ms |
| `/api/v1/analysis/tension?scope=korea_impact` | 3,627 ms | 2,681 ms |
| `/api/v1/analysis/tension?scope=global` | 1,763 ms | 1,797 ms |
| `/api/v1/status/signals?scope=*` | 12~20 ms | 13~18 ms (프로세스 메모리 캐시) |

두 번째 요청도 빨라지지 않는다 → Redis가 없으면 캐시가 전혀 없다. 더 큰 문제는 **캐시가 없을 때의 계산 자체가 느리다**는 것: k6 `baseline`(캐시 OFF) 측정과 캐시 미스 경로가 이 값을 그대로 맞는다. 사용자 체감: 한반도↔글로벌 전환 때마다 군용기·선박 수, 긴장도, 국가 순위가 3~4초 걸린다.

## Step 1. 원인 측정 (고치기 전에)
- [ ] 위 5개 엔드포인트를 cProfile + SQL 쿼리 수·시간(SQLAlchemy 이벤트)으로 측정해 `evidence/t30/profile_before.txt`에. 상위 병목을 함수 단위로.
- [ ] **회귀 여부**: 같은 로컬 DB로 `release-2026-12-rc3`(82f2bc9)와 main의 지도 API 시간을 비교한다. T27 Step 9의 `_hub_standin_needs_review`(사건×링크마다 `overseas_hub_standin_conflict` → gazetteer 조회·지역 목록 순회)가 의심 1순위. 추측으로 고치지 말고 수치로 확인.

## Step 2. 계산 경로 최적화
- [ ] 순수 함수의 반복 계산은 메모이즈(`overseas_hub_standin_conflict`·gazetteer 조회 `lru_cache` 등), 루프 안 정규식·목록 생성을 모듈 상수로.
- [ ] 국가 순위·긴장도 입력은 Python 루프 대신 SQL 집계(GROUP BY, 기간 필터 인덱스 사용 확인 — `EXPLAIN`을 증거로). 긴장도 history는 스냅샷을 한 번만 읽어 모든 버킷 계산(이미 일부 공유 → 실제로 1회인지 확인).
- [ ] 같은 요청에서 같은 데이터를 두 번 읽는 곳 제거(긴장도 카드와 history가 각각 사건을 다시 읽는지 등).
- [ ] 목표(로컬, 캐시 OFF, 같은 데이터): 지도 API ≤ 800 ms, 긴장도 ≤ 800 ms, 국가 순위 ≤ 800 ms, history ≤ 1.5 s. 못 맞추면 이유와 남은 병목을 보고.

## Step 3. 캐시가 없을 때도 두 번째부터 빠르게
- [ ] Redis가 꺼져 있거나 장애일 때 쓰는 **프로세스 메모리 TTL 캐시**(키는 Redis와 같게, TTL 60초, 최대 항목 수 제한)를 공통 계층에 둔다(`status/signals`의 180초 메모리 캐시 방식 참고). Redis가 켜져 있으면 Redis 우선.
- [ ] 단, k6 `baseline`(캐시 OFF) 모드에서는 이 메모리 캐시도 꺼져야 측정이 공정하다. 기존 캐시 OFF 스위치(`run_ncp_benchmark.sh`의 `switch baseline`)가 무엇을 끄는지 읽고 새 캐시도 함께 꺼지게 한다. 테스트로 고정.
- [ ] 캐시 적중 시 목표 ≤ 50 ms.

## Step 4. 범위 전환 즉시 표시 (프론트)
- [ ] 한반도/글로벌별로 마지막으로 받은 응답(센서 카드, 긴장도·국가 순위, 지도 마커)을 메모리에 보관하고, 전환하면 **즉시 그려 놓고** 뒤에서 새로 받아 갱신(stale-while-revalidate). 갱신 중에는 작은 "갱신 중" 표시.
- [ ] 전환 시 요청들을 순차가 아니라 병렬(`Promise.all` 또는 독립 호출)로. 같은 범위의 중복 요청은 하나로 합치고, 이전 범위 요청은 `AbortController`로 취소.
- [ ] **실패 표시 공통화**: T28·T28-B에서 새로 만든 카드(국가 순위, 긴장도, 추이)가 `if (!resp.ok) return;`으로 실패를 숨겨 "계산 중…"에 멈추는 문제(실제로 404에서 재현됨). T27 Step 5의 중립 문구("일시적으로 불러오지 못했습니다…")를 쓰는 공통 함수로 묶는다.
- [ ] 목표: 두 번째 전환부터 화면 갱신 ≤ 100 ms(캐시된 값 표시 기준).

## 통과 게이트
- [ ] `evidence/t30/profile_{before,after}.txt`, 엔드포인트별 전후 표(캐시 OFF/ON 각각)
- [ ] Playwright: 범위 전환 2회차 표시 시간 측정, 실패 시 중립 문구(404·503 흉내)
- [ ] 캐시 OFF 스위치가 새 메모리 캐시도 끄는지 테스트
- [ ] 전체 pytest(PostgreSQL, skipped 0), ruff, gitleaks, `bash -n`

## 완료 보고 양식
1. 커밋·브랜치
2. 병목 원인(함수·쿼리)과 회귀 여부(rc3 대비)
3. 전후 수치 표(캐시 OFF / 메모리 캐시 / Redis)
4. 남은 병목, 사람이 결정할 것
