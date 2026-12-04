# 실측 채우기 지도 (`REPORT_FILL_MAP`)

- **작성일**: 2026-12-03 (T29 Step 2)
- **목적**: NCP 배포·실측 후 `docs/REPORT.md`, `README.md`, `scenarios/S1_web01_down_under_load.md`, `scenarios/S4_dummy_secret_leak_and_egress.md`의 모든 `[실측 대기]` 및 미기입 자리표시자를 실측 `evidence/` 파일의 정확한 필드로 1:1 매핑해, 제출 직전 작업(T25 Phase C)을 기계적 채우기로 단축한다.
- **보조 스크립트**: `scripts/fill_report.py --dry-run` (파싱 가능한 `evidence/` 파일을 읽어 아래 표의 추출 값과 SLO 판정을 출력; `--apply` 시 자동 치환 가능한 슬롯만 갱신).
- **원칙**:
  - 모든 출처 파일과 필드명은 `scripts/deploy/go.sh`, `scripts/deploy/measure.sh`, `deploy/ncp/web02-data/scripts/measure-{backup,drill}.sh`, `scripts/loadtest/run_ncp_benchmark.sh`, `scripts/loadtest/k6_waralarm_loadtest.js`의 실제 출력 형식과 일치한다.
  - SLO 미달 시 숨기지 않고 `"미달 + 원인 + 개선안"`을 적는다(근거 있는 미달 > 근거 없는 달성).
  - §13 회고(`[사람이 작성]`, `[실측 후 작성]`)와 비-치환 안내 문구는 자동 채우기 대상에서 제외한다.

---

## 0. 자리표시자 총량 대조표 (`grep -c '실측 대기'` 기준)

| 파일 | `실측 대기` 총 등장 횟수 | 치환 대상 슬롯 | 비-치환 안내 문구 | 기타 자리표시자 (`[태그 후 기입]` 등) |
| :--- | :---: | :---: | :---: | :---: |
| `docs/REPORT.md` | **53** | 50 *(행 단위 36행)* | 3 *(L5, L307, L631 맥락 문구 포함)* | 5 *(회고 5 · `rc4`/`T28`/`T28B`/`T30` 반영 완료)* |
| `README.md` | **10** | 7 *(L17~L23)* | 3 *(L154, L161, L171)* | 2 *(L5 `[공개 전환 후 기입]`, L6 `[녹화·업로드 후 기입]`)* |
| `scenarios/S1_web01_down_under_load.md` | **35** | 34 | 1 *(L3 상태 설명)* | 0 |
| `scenarios/S4_dummy_secret_leak_and_egress.md` | **20** | 19 | 1 *(L9 상태 설명)* | 0 |
| **합계** | **118** | **110** | **8** | **7** |

> 참고: `docs/REPORT.md` L307 `(클라우드 실측 대기)`와 L631 `(실측 대기)`는 표/본문 슬롯이기도 하므로 아래 §1과 §5에 모두 명시했다.

---

## 1. `docs/REPORT.md` 채우기 지도

| ID | 절 · 행(키워드) | 들어갈 값 | 출처 파일 및 실제 필드 | 단위 · 반올림 | SLO / 판정 규칙 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **R-01** | §1.3 #1 (L62) API 가용성 | `/health/ready` 200 비율 | `evidence/prom_cache_on_before_up.json`·`after_up.json` 및 `failover_drill_summary.json` `prometheus.up_range_transitions` + `go.sh app` 이후 스모크 | `%`, 소수 2자리 | **≥ 99.5 %** (양 인스턴스 동시 down 시만 중단) |
| **R-02** | §1.3 #2 (L63) `/api/v1/incidents` p95 | `cache_on` 부하 p95 지연 | `evidence/k6_cache_on.json` → `metrics.waralarm_incidents_list_duration_ms.values["p(95)"]` | `ms`, 소수 1자리 | **≤ 300 ms** 달성 / 초과 미달 |
| **R-03** | §1.3 #3 (L64) `/api/v1/map/incidents` p95 | `cache_on` 부하 p95 지연 | `evidence/k6_cache_on.json` → `metrics.waralarm_map_incidents_duration_ms.values["p(95)"]` | `ms`, 소수 1자리 | **≤ 150 ms** 달성 / 초과 미달 |
| **R-04** | §1.3 #4 (L65) HTTP 오류율 | `cache_on` 5xx/실패율 | `evidence/k6_cache_on.json` → `metrics.http_req_failed.values.rate` (×100) 및 `waralarm_http_error_rate.values.rate` | `%`, 소수 2자리 | **< 1 %** (429 제외) |
| **R-05** | §1.3 #5 (L66) 수집 신선도(클라우드) | FRESH 출처 비율 (`N / 27`) | 클라우드 배포 후 `ssh wa-lb` 터널로 `/admin` 신선도 표 캡처 및 DB `source_state` 조회 | `건수 / %` | **≥ 90 % FRESH** (`≤ 2 × poll_interval`) |
| **R-06** | §1.3 #6 (L67) 경보 발송 지연 | 실측 발송 지연(관측 지표) | 클라우드 `alert_deliveries` (`sent_at - created_at`) 또는 `go.sh` 중 발송 로그 | `s`, 소수 1자리 | 참고 정상 `< 5 s` (SLO 아님) |
| **R-07** | §1.3 #7 (L68) 장애 무중단 전환 | 장애 구간 실패 건수 + 안정화 시간 | `evidence/failover_drill_summary.json` → `zero_downtime_transition`, `failure_breakdown.fault_window_failed_requests`, `post_stop_stabilization.fault_done_to_stabilized_confirmed_ms` | `건`, `s`(÷1000, 소수 1자리) | 실패 **0건** AND 안정화 **≤ 30 s** |
| **R-08** | §1.3 #8 (L69) RPO | `RPO_BOUND_SECONDS` / `RPO_DATA_SECONDS` | `evidence/measure/drill_<YYYYMMDD>.txt` → `RPO_BOUND_SECONDS`, `RPO_DATA_SECONDS` | `시간/분/초` (정수) | **≤ 6시간** (21,600초) |
| **R-09** | §1.3 #9 (L70) RTO | `RTO_SECONDS` (드릴 DB 기동 별도) | `evidence/measure/drill_<YYYYMMDD>.txt` → `RTO_SECONDS`, `DRILL_DB_START_SECONDS` | `s`, 소수 1자리 | **≤ 30분** (1,800초) |
| **R-10** | §1.4(1) L86 DB 도달률 | `baseline` vs `cache_on` 인스턴스 RPS 비교 | `evidence/prom_{baseline,cache_on}_cache_summary.json` → `http_mean_rps_by_instance`, `redis_l2_hit_rate_pct` | `req/s`, `%` | 캐시 적중 시 DB 도달 절반 이하 검증 |
| **R-11** | §1.4(2) L98 일일 수집량 | 클라우드 상시 가동 `collection_runs`·신규 레코드 | 클라우드 DB `sizing_queries.sql` 재실행(선택) 또는 `/admin` 수집 통계 | `회/일`, `건/일` | 로컬 40% 대비 상시 가동 확인 |
| **R-12** | §1.4(4) L121 워커당 처리량 | `cache_on` RPS ÷ 4 워커 + CPU 사용률 | `evidence/k6_cache_on.json` `metrics.http_reqs.values.rate` + Prometheus CPU | `req/s`, `%` | 150 req/s 위기 가정 충족 여부 |
| **R-13** | *(기입 완료)* §3 (L251) `rc4` 해시 | `a252f31` (`a252f312f15cf696ecca667c646a72fa293de358`) | `git rev-parse release-2026-12-rc4` | 해시 문자열 | 태그·HEAD 일치 (`go.sh preflight`) |
| **R-14** | §3.2 (L271) 배포 재현성 | 최초 `apply` / `destroy` / 재`apply` 초 및 IP 재접속 캡처 | `evidence/infra/deploy_<YYYYMMDD>/timing.tsv` (`infra.apply`, `infra.repro_destroy`, `infra.repro_apply`의 `seconds` 열) | `s` (정수) | 3회 모두 `status=OK`, 25 resources |
| **R-15** | §4.4 (L307) `limit_req` 429 실측 | `200`/`429` 분포, `RESTORE=OK` | `evidence/measure/ratelimit_<YYYYMMDD>.txt` → 상태 코드 분포 표, `RESULT`, `RESTORE` | `건수`, `%` | `429 > 0` AND `RESTORE=OK` |
| **R-16** | *(해소 완료)* | `docs/report_inbox/T27.md` 반영 완료 | §4.4, §5, §10, §11.1 반영됨 | — | — |
| **R-17** | §5.1 (L354) Grafana 캡처 | `waralarm-ops` 대시보드 실측 스크린샷 경로 | 수동 캡처 (`evidence/infra/deploy_<YYYYMMDD>/grafana_*.png` 등) | 이미지 링크 | IP/비밀번호 마스킹 확인 |
| **R-18a** | §5.1 (L360) 처리량 RPS (baseline) | `baseline` 초당 요청 수 | `evidence/k6_baseline.json` → `metrics.http_reqs.values.rate` (보조: `prom_baseline_cache_summary.json` `http_mean_rps_by_instance`) | `req/s`, 소수 1자리 | 참고 기준선 |
| **R-18b** | §5.1 (L360) 처리량 RPS (cache_on) | `cache_on` 초당 요청 수 | `evidence/k6_cache_on.json` → `metrics.http_reqs.values.rate` (보조: `prom_cache_on_cache_summary.json` `http_mean_rps_by_instance`) | `req/s`, 소수 1자리 | 위기 가정 **≥ 150 req/s** 확인 |
| **R-18c** | §5.1 (L360) 처리량 개선율 | `(cache_on - baseline) / baseline × 100` | R-18a, R-18b 계산값 | `%`, 소수 1자리 (`+x.x%`) | 양수(+) 개선 |
| **R-19a** | §5.1 (L361) 지도 `p95` (baseline) | `baseline` 지도 p95 | `evidence/k6_baseline.json` → `metrics.waralarm_map_incidents_duration_ms.values["p(95)"]` | `ms`, 소수 1자리 | 기준선 |
| **R-19b** | §5.1 (L361) 지도 `p95` (cache_on) | `cache_on` 지도 p95 | `evidence/k6_cache_on.json` → `metrics.waralarm_map_incidents_duration_ms.values["p(95)"]` | `ms`, 소수 1자리 | **≤ 150 ms** (SLO #3) |
| **R-19c** | §5.1 (L361) 지도 `p95` 개선율 | `(baseline - cache_on) / baseline × 100` | R-19a, R-19b 계산값 | `%`, 소수 1자리 (`-x.x%`) | 지연 단축 |
| **R-20a** | §5.1 (L362) 지도 `p99` (baseline) | `baseline` 지도 p99 | `evidence/k6_baseline.json` → `metrics.waralarm_map_incidents_duration_ms.values["p(99)"]` | `ms`, 소수 1자리 | 기준선 |
| **R-20b** | §5.1 (L362) 지도 `p99` (cache_on) | `cache_on` 지도 p99 | `evidence/k6_cache_on.json` → `metrics.waralarm_map_incidents_duration_ms.values["p(99)"]` | `ms`, 소수 1자리 | 참고 지표 |
| **R-20c** | §5.1 (L362) 지도 `p99` 개선율 | `(baseline - cache_on) / baseline × 100` | R-20a, R-20b 계산값 | `%`, 소수 1자리 | 지연 단축 |
| **R-21a** | §5.1 (L363) HTTP 오류율 (baseline) | `baseline` 실패율 | `evidence/k6_baseline.json` → `metrics.http_req_failed.values.rate` (×100) | `%`, 소수 2자리 | 참고 |
| **R-21b** | §5.1 (L363) HTTP 오류율 (cache_on) | `cache_on` 실패율 | `evidence/k6_cache_on.json` → `metrics.http_req_failed.values.rate` (×100) | `%`, 소수 2자리 | **< 1 %** (SLO #4) |
| **R-21c** | §5.1 (L363) 오류율 비고 | 차이 및 `waralarm_http_error_rate` 대조 | `evidence/k6_{baseline,cache_on}.json` | `%p` | `0.00%` 기대 |
| **R-22a** | §5.1 (L364) Nginx L1 HIT율 (cache_on) | L1 `HIT` 비율 | `evidence/k6_cache_on.json` → `waralarm_nginx_cache_hit_total.values.count ÷ Σ(hit,miss,expired,bypass,updating_or_stale,off,other)` × 100 | `%`, 소수 2자리 | L1 동작 확인 |
| **R-22b** | §5.1 (L364) L1 HIT 비고 | `UPDATING/STALE` 포함 여부 및 leak=0 | `evidence/k6_cache_on.json` → `waralarm_cache_on_disabled_leak_total.values.count == 0` | `건` | 누출 `0건` |
| **R-23** | §5.1 (L365) Redis L2 Hit Rate (cache_on) | Prometheus 기반 L2 Hit Rate | `evidence/prom_cache_on_cache_summary.json` → `redis_l2_hit_rate_pct` *(T30: `WAR_ALARM_REDIS_CACHE_ENABLED=false` 시 메모리 캐시도 동시 `disabled`)* | `%`, 소수 2자리 | L2 적중·무캐시 대조 확인 |
| **R-24a~c** | §5.1 (L366) `vm-web02-data` DB/CPU 피크 | `baseline` / `cache_on` CPU·DB 피크 및 감소율 | Prometheus `node_exporter` CPU 쿼리 또는 Grafana 캡처(수동 확인) | `%`, `%p` | `cache_on` 시 부하 감소 확인 |
| **R-25** | §6.1 (L412) 무중단 전환 여부 | `zero_downtime_transition`, `fault_window_failed_requests`, `pre_fault_failed_requests` | `evidence/failover_drill_summary.json` → `zero_downtime_transition`, `failure_breakdown.*` | `bool`, `건` | `true` AND `0건` |
| **R-26** | §6.1 (L413) 안정화 시간 | `fault_done_to_first_ok_ms`, `fault_done_to_stabilized_confirmed_ms` | `evidence/failover_drill_summary.json` → `post_stop_stabilization.*` | `ms` / `s`(소수 1자리) | **≤ 30 s** |
| **R-27** | §6.1 (L414) 지연·중단 상세 | `post_stop_degraded_probe_count`, `during_stop_degraded_probe_count`, `fault_window_outage_rto_ms` | `evidence/failover_drill_summary.json` → `post_stop_stabilization.*`, `failure_breakdown.*` | `건`, `ms` | `post_stop_degraded ≤ 3건` |
| **R-28** | §6.1 (L415) Prometheus 타임라인 | `up == 0` 전이, `before→during`/`during→after` 인스턴스 증분·RPS, `WarAlarmApiDown` 시각 | `evidence/failover_drill_summary.json` → `prometheus.{up_range_transitions,interval_deltas,alert_range_timeline}` | `epoch/ISO`, `req/s` | `10.30.2.11`→`10.30.2.12` 트래픽 전환 확인 |
| **R-29** | §6.2 (L426) 백업 소요·크기·lb 사본 | `BACKUP_JOB_SECONDS`, `ciphertext_bytes`, `LB_COPY` | `evidence/measure/backup_<YYYYMMDD>.txt` → `BACKUP_JOB_SECONDS`, `BACKUP_LATEST_JSON.ciphertext_bytes`, `LB_COPY` | `s`(소수 3자리), `bytes/MB` | `BACKUP_JOB_EXIT=0` AND `LB_COPY` 확인 |
| **R-30** | §6.2 (L427) 복원 RTO / RPO | `RTO_SECONDS`(별도 `DRILL_DB_START_SECONDS`), `RPO_DATA_SECONDS`, `RPO_BOUND_SECONDS` | `evidence/measure/drill_<YYYYMMDD>.txt` → `RTO_SECONDS`, `DRILL_DB_START_SECONDS`, `RPO_DATA_SECONDS`, `RPO_BOUND_SECONDS` | `s`(소수 1자리), `분/시간` | **RTO ≤ 30분**, **RPO ≤ 6시간** |
| **R-31** | §6.2 (L428) 행 수 대조·정리 | `ROWCOUNT_RESULT`, `CLEANUP` | `evidence/measure/drill_<YYYYMMDD>.txt` → `ROWCOUNT_RESULT`, `CLEANUP` | `PASS/FAIL`, `OK` | `PASS` AND `CLEANUP=OK` |
| **R-32** | §7 (L438) S1 요약 결과 | 오류율, 무중단 전환, 안정화 시간 | `evidence/scenarios/s1_<YYYYMMDD>/failover_drill_summary.json` (또는 `evidence/failover_drill_summary.json`) | `%`, `건`, `s` | `< 1%`, `0건`, `≤ 30 s` |
| **R-33** | §7 (L439) S1 확장 결과 | 워커 silent stall 대응 전 상태 (실행 시) | `scenarios/S1_web01_down_under_load.md` §8 기록 | 텍스트 | 선택 확장 |
| **R-34** | §7 (L440) S4 요약 결과 | gitleaks 탐지 수, 비인가 응답, 로테이션 소요 | `evidence/scenarios/s4_<YYYYMMDD>/{gitleaks_detect_output.txt,egress_proxy_denied.txt,rotation_timeline.md}` | `건`, `HTTP 코드`, `분/초` | 탐지 `≥ 1`, 통과 `0건(403)`, `≤ 10분` |
| **R-35** | §8.1 (L468) `CB1` 단가 최종 확인 | 요금 계산기 기준 `CB1` 100 GB 실단가 | 배포 당일 NCP 콘솔 요금 계산기 캡처/확인 | `원/GB-월` | 11,520원 참고치와 대조 |
| **R-36** | §8.1 (L471) 실 응답 크기 | `/api/v1/map/incidents`·`incidents` 평균 응답 바이트 | `evidence/k6_cache_on.json` (`metrics.data_received.values.count ÷ http_reqs.values.count`) | `KB`, 소수 1자리 | 아웃바운드 무료 한도 내 확인 |
| **R-37** | §8.1 (L473) 실제 청구액 | 배포·실측 당일 실제 청구 금액 + 캡처 경로 | NCP 콘솔 이용 요금 화면 캡처 (`evidence/infra/billing_*.png`) | `원` | 마스킹(계정ID 가림) 확인 |
| **R-38** | §8.1 (L475, L479, L480) 사용자당 실측 보정 | 실제 청구 기반 월 환산 ÷ 50명 / ÷ 500명 | R-37 실제 요금 기반 환산 | `원/인·월` | 산식 명시 |
| **R-39** | §8.2 (L485) 자원 정리 (`destroy`) | `go.sh down` 소요 시간 + 콘솔 반납 캡처 | `evidence/infra/deploy_<YYYYMMDD>/timing.tsv` (`down.destroy`) + 콘솔 캡처 | `s`, 이미지 | 서버 0, 공인 IP 0, 스토리지 0 |
| **R-40** | §11.1 (L583) T28 긴장도 실배포 수치 | 배포 후 24h 단계 분포, 알림 건수·오탐, `/analysis/tension` 지연 *(원고는 T28/T28B 반영 완료)* | 실배포 DB/로그(`tension_index` outbox·`/analysis/tension`) | `%`, `건`, `ms` | 로컬 재생(`68.6/23.7/7.7/0/0`)과 대조 |
| **R-41** | §11.2 (L631) 비용 구조 요약 | §8.1 실측 반영(요금 계산기·실제 청구액) | R-35, R-37과 동기화 | `원` | §8.1과 일치 |
| **R-42** | §13 (L705~709) 회고 | `[사람이 작성]` × 4 + `[실측 후 작성]` × 1 | 사람 직접 작성 | 자유 서술 | **자동 채우기 제외** |
| **R-43** | *(기입 완료)* 부록 A.2 (L741) 태그 해시 | `a252f31` (`release-2026-12-rc4`) | `git rev-parse release-2026-12-rc4` | 해시 | §3과 동일 |

---

## 2. `README.md` 채우기 지도

| ID | 위치(행) | 들어갈 값 | 출처 파일 및 실제 필드 | 단위 · 반올림 | SLO / 판정 규칙 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **M-01** | L5 공개 저장소 | GitHub Public URL (`https://github.com/...`) | 사람 Public 전환 후 기입 (`[공개 전환 후 기입]`) | URL | 전환 전 일반 clone `gitleaks` 필수 (+2점) |
| **M-02** | L6 시연 영상 | 시연 영상 URL/경로 | 사람 녹화·업로드 후 기입 (`[녹화·업로드 후 기입]`) | URL | 런북 🎥[1/8]~[8/8] |
| **M-03** | L17 피크 RPS | `cache_on` RPS | `evidence/k6_cache_on.json` → `metrics.http_reqs.values.rate` | `req/s`, 소수 1자리 | ≥ 150 req/s (`REPORT` R-18b와 일치) |
| **M-04** | L18 `/api/v1/incidents` p95 | `cache_on` p95 | `evidence/k6_cache_on.json` → `metrics.waralarm_incidents_list_duration_ms.values["p(95)"]` | `ms`, 소수 1자리 | ≤ 300 ms (R-02와 일치) |
| **M-05** | L19 `/api/v1/map/incidents` p95 | `cache_on` p95 | `evidence/k6_cache_on.json` → `metrics.waralarm_map_incidents_duration_ms.values["p(95)"]` | `ms`, 소수 1자리 | ≤ 150 ms (R-03과 일치) |
| **M-06** | L20 오류율 | `cache_on` 실패율 | `evidence/k6_cache_on.json` → `metrics.http_req_failed.values.rate` (×100) | `%`, 소수 2자리 | < 1 % (R-04와 일치) |
| **M-07** | L21 페일오버 | 안정화 시간 + 장애 구간 실패 건수 | `evidence/failover_drill_summary.json` → `post_stop_stabilization.fault_done_to_stabilized_confirmed_ms`, `failure_breakdown.fault_window_failed_requests` | `s`(소수 1자리), `건` | ≤ 30 s, 0건 (R-07과 일치) |
| **M-08** | L22 RPO / RTO | `RPO_BOUND_SECONDS` / `RTO_SECONDS` | `evidence/measure/drill_<YYYYMMDD>.txt` | `시간/분`, `s` | ≤ 6시간 / ≤ 30분 (R-08·R-09와 일치) |
| **M-09** | L23 월 추정/실청구 비용 | NCP 실청구액 및 최종 추정 보정 | NCP 콘솔 이용 요금 캡처 (`REPORT` §8.1과 일치) | `원` | R-35·R-37과 일치 |

---

## 3. `scenarios/S1_web01_down_under_load.md` 채우기 지도 (총 34슬롯)

| ID | 위치(행) | 들어갈 값 | 출처 파일 및 실제 필드 | 판정 규칙 |
| :--- | :--- | :--- | :--- | :--- |
| **S1-01** | L4 (2슬롯) 측정자 / 일시 | 측정자 이름 / 실행 일시(UTC·KST) | `evidence/scenarios/s1_<YYYYMMDD>/failover_drill_summary.json` `fault_injection.fault_start_iso` + 운영자 | 기입 |
| **S1-02** | L13 장애 구간 오류율 | `fault_window_failed_requests / total_requests` (%) | `failover_drill_summary.json` `failure_breakdown.fault_window_failed_requests` + `k6_failover.json` `metrics.http_reqs.values.count` | **< 1 %** |
| **S1-03** | L14 무중단 전환 | `zero_downtime_transition` + `fault_window_failed_requests` | `failover_drill_summary.json` | **`true` (0건)** |
| **S1-04** | L15 안정화 시간 | `fault_done_to_stabilized_confirmed_ms` (÷1000 s) | `failover_drill_summary.json` `post_stop_stabilization.fault_done_to_stabilized_confirmed_ms` | **≤ 30 s** |
| **S1-05** | L16 지연 프로브 | `post_stop_degraded_probe_count` | `failover_drill_summary.json` `post_stop_stabilization.post_stop_degraded_probe_count` | **≤ 3건** |
| **S1-06** | L17 알람 | `WarAlarmApiDown` pending/firing 시각 | `failover_drill_summary.json` `prometheus.alert_range_timeline` + Prometheus 캡처 | `1m + 0~15s` 내 발화 |
| **S1-07** | L42~L48 (7행) 타임라인 | k6 시작, `fault_start`, `fault_done`, 첫 정상, 5회 연속, `WarAlarmApiDown`, 복구·해제 시각(UTC/KST) | `evidence/scenarios/s1_<YYYYMMDD>/timeline.md` (자동 생성됨) 및 `failover_drill_summary.json` | UTC + KST 병기 |
| **S1-08** | L53 (3슬롯) 오류율 전/중/후 | 정상(`cache_on`) / 장애 구간 / 복구 후 오류율 | `k6_cache_on.json`, `failover_drill_summary.json`, `smoke_after.txt` | `%` |
| **S1-09** | L54 (3슬롯) `/api/v1/incidents` p95 전/중/후 | 정상 / 장애 구간 / 복구 후 p95 | `k6_cache_on.json`, `k6_failover.json` `waralarm_incidents_list_duration_ms.values["p(95)"]` | `ms` |
| **S1-10** | L55 (3슬롯) 인스턴스 비중 web01:web02 | `before_to_during` / `during` / `during_to_after` RPS 비중 | `failover_drill_summary.json` `prometheus.interval_deltas` | `%` (`0:100` 전환) |
| **S1-11** | L59 설계 변경 | 목표 미달 시 diff, 달성이면 `"변경 없음"` | `git diff` | 수동 판단 |
| **S1-12** | L67~L70 (4슬롯) §8 선택 확장 | 워커 정지 시험 미실시 시 `"미실시(선택 확장)"`, 실시 시 관측값 | 수동 확인(선택) | 선택 |
| **S1-13** | L78~L81, L85~L86 (6슬롯) 포스트모템 | 요약 3줄, 영향 범위, 근본 원인, 잘된/아쉬운 점, 기한·액션2 | `failover_drill_summary.json` + 운영자 정리 | 필수 작성 |

---

## 4. `scenarios/S4_dummy_secret_leak_and_egress.md` 채우기 지도 (총 19슬롯)

| ID | 위치(행) | 들어갈 값 | 출처 파일 및 실제 필드 | 판정 규칙 |
| :--- | :--- | :--- | :--- | :--- |
| **S4-01** | L10 (2슬롯) 측정자 / 일시 | 측정자 이름 / 실행 일시(UTC·KST) | `evidence/scenarios/s4_<YYYYMMDD>/rotation_timeline.md` + 운영자 | 기입 |
| **S4-02** | L19 더미 키 탐지 | `leaks found: N`, `exit=1` | `evidence/scenarios/s4_<YYYYMMDD>/gitleaks_detect_output.txt` | **≥ 1건, exit ≠ 0** |
| **S4-03** | L20 비인가 도메인 통과 | `proxy 403`, `allowed 200/3xx`, `tinyproxy Filtered` | `evidence/scenarios/s4_<YYYYMMDD>/egress_proxy_denied.txt`, `tinyproxy_filtered_log.txt` | **통과 0건 (403)** |
| **S4-04** | L21 프록시 우회 직접 접속 | `direct 000` (타임아웃/연결 실패) | `evidence/scenarios/s4_<YYYYMMDD>/egress_proxy_denied.txt` | **연결 실패** |
| **S4-05** | L22 폐기·로테이션 소요 | 총 소요 시간 (분/초) | `evidence/scenarios/s4_<YYYYMMDD>/rotation_timeline.md` | **≤ 10분** |
| **S4-06** | L70~L74 (5행) 타임라인 | 더미 커밋 / gitleaks 탐지 / 프록시 403 / 차단 로그 / 로테이션 완료(UTC·KST) | `evidence/scenarios/s4_<YYYYMMDD>/rotation_timeline.md` (자동 생성됨) | UTC + KST 병기 |
| **S4-07** | L79~L81 (3슬롯) 대응 전·후 비교 | 탐지 지연(로컬 초), 비인가 응답(`403`), 키 유효 기간(분/초) | `rotation_timeline.md`, `egress_proxy_denied.txt` | `403`, `≤ 10분` |
| **S4-08** | L85 설계 변경 | `"변경 없음"` 또는 diff | `git diff` | 수동 판단 |
| **S4-09** | L88~L89, L93~L94 (4슬롯) 포스트모템 | 요약 3줄, 근본 원인, 기한·액션2 | `rotation_timeline.md` + 운영자 정리 | 필수 작성 |

---

## 5. 비-치환 안내 문구 목록 (대조용, 총 8건)

이 행들은 본문 설명 문구 내 `"실측 대기"` 단어이므로 치환하지 않는다.

1. `docs/REPORT.md:5` — 상단 Note("`[실측 대기]` 표시 영역에 실측값 및 캡처를 기입")
2. `docs/REPORT.md:392` — `scripts/evidence_rate_limit.sh`(클라우드 실측 대기) *(실측 후 R-15 결과 파일 경로로 대체 가능)*
3. `docs/REPORT.md:800` — `(공시 요금 기반 ... 실제 청구액은 [실측 대기])` *(R-41과 동일)*
4. `README.md:154` — 제목 `## 검증 현황 (로컬 확인 완료 vs 클라우드 실측 대기)`
5. `README.md:161` — 목록 `- **클라우드 실측 대기 ...**`
6. `README.md:171` — 링크 설명 `— [실측 대기] 자리 ↔ ...`
7. `scenarios/S1_web01_down_under_load.md:3` — 상태 설명(`실측 칸은 [실측 대기].`)
8. `scenarios/S4_dummy_secret_leak_and_egress.md:9` — 상태 설명(`실측 칸은 [실측 대기].`)
