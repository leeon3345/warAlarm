# S1. 트래픽 중 `vm-web01` 정지 (페일오버)

- **상태**: 실행 완료(NCP, 2026-12-07 00:23~00:26 KST), 목표 전부 충족. 개선 ①·③은 2026-12-11 코드 반영(재배포 검증 없음).
- **측정자 / 일시 / 대상 커밋**: 이온 / 2026-12-06 15:23:54 ~ 15:25:53 UTC (`go.sh s1 --fresh`) / `release-2026-12-rc4`(`a252f31`)
- **관련 리포트**: [`docs/REPORT.md`](../docs/REPORT.md) §6.1, §7

## 1. 상황
상황판에 사용자가 몰리는 도중(경보 직후 트래픽) `vm-web01`의 API 컨테이너가 멈춘다. 아키텍처는 nginx `least_conn` + `proxy_next_upstream`으로 `vm-web02-data`로 자동 전환하도록 설계했다.

## 2. 대응 목표 (수치)
| 항목 | 목표 | 측정 지표 | 결과 |
| :--- | :--- | :--- | :--- |
| 장애 구간 사용자 오류율 | **< 1 %** | k6 `waralarm_failover_failed_requests_total`, `fault_window_failed_requests / 전체 요청` | ✅ **0 %**(장애 구간 실패 0건 / k6 6,118건) |
| 무중단 전환 | 장애 주입 이후 실패 요청 **0건**(`zero_downtime_transition = true`) | `evidence/failover_drill_summary.json` | ✅ `true` |
| 안정화 시간 | 장애 주입 완료 후 연속 5회 성공까지 **≤ 30 s** | `fault_done_to_stabilized_confirmed_ms` | ✅ **1,193 ms**(첫 성공 154 ms) |
| 지연 | 정지 완료 후 지연 프로브(> 500 ms) **≤ 3건** | `post_stop_degraded_probe_count` | ✅ **0 / 397** |
| 알람 | `WarAlarmApiDown`이 `1m` + 평가·스크레이프 오차 내 발화 | Prometheus `ALERTS` | ✅ pending 15:24:43 → firing 15:25:43(정지 후 89 s) |

## 3. 재현 절차
- **원커맨드 경로(권장)**: `scripts/deploy/go.sh s1` (오늘 `measure bench`가 이미 `failover_drill_summary.json`을 생성했다면 장애를 다시 주입하지 않고 재사용하며 `--fresh`로 재실행 가능). 증거는 `evidence/scenarios/s1_<날짜>/`에 자동 수집되며, 아래 수동 명령과 동일하다.
- **세부 수동 명령**: 사전 `scripts/deploy/smoke_ncp.sh`가 모두 PASS, k6 PC IP가 `LOADTEST_CIDR`(레이트 리밋 예외)에 있음.
```bash
export BASE_URL="https://<lb 공인 IP 또는 도메인>"     LB_MON_SSH="ubuntu@<lb 공인 IP>"
export REMOTE_REPO_DIR=/opt/waralarm     PROXY_JUMP="$LB_MON_SSH"     INSECURE_SKIP_TLS_VERIFY=true   # 자체서명이면
scripts/loadtest/run_ncp_benchmark.sh verify-state cache_on     # 3대 상태 사전 점검(혼합 상태 차단)
scripts/loadtest/run_ncp_benchmark.sh failover                  # k6 + `docker stop waralarm_web01_api` + Prometheus 타임라인
```
`failover`는 `FAULT_WARMUP_SEC`(20 s) 뒤 `waralarm_web01_api`를 정지하고 `FAULT_HOLD_SEC`(75 s) 유지한 뒤 결과를 `evidence/failover_drill_summary.json`으로 집계한다. 끝나면 `docker start waralarm_web01_api`(스크립트가 복구하지 못했을 때)로 복구하고 `smoke_ncp.sh`를 다시 실행한다.

## 4. 수집할 증거 체크리스트
저장 위치: `evidence/scenarios/s1_<날짜>/` (`go.sh s1` 자동 저장; 원본 JSON은 `evidence/` 루트에도 생성)
- [x] `k6_failover_output.txt`: k6 콘솔 출력(`[FAILOVER_HTTP_FAILURE]` 줄 포함)
- [x] `failover_drill_summary.json`, `prom_failover_poll_timeline.jsonl`
- [x] `nginx_upstream_log.txt`: `ssh wa-lb 'sudo docker logs --since <시작 시각> waralarm_lb_nginx'` (upstream 장애·재시도 줄만, IP 마스킹)
- [x] Prometheus 캡처 3장(`prom_1_up.png`, `prom_2_requests_by_instance.png`, `prom_3_alerts.png`): ① `up{job="waralarm-api"}`(0으로 떨어지는 구간) ② 인스턴스별 요청 증분 `increase(war_alarm_http_requests_total[1m])` ③ `ALERTS{alertname="WarAlarmApiDown"}`(pending → firing → 해제)
- [x] 전·후 `smoke_ncp.sh` 결과 2개(`smoke_before.txt`, `smoke_after.txt`, 모두 PASS)
- [ ] (선택 확장) 아래 §8의 워커 정지 증거 — 미실행

## 5. 타임라인 (UTC / KST)
| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |
| :--- | :--- | :--- | :--- |
| 15:23:54 | 00:23:54 | k6 시작(`FAULT_WARMUP_SEC` 20 s 전) | `k6_failover_output.txt` |
| 15:24:14 | 00:24:14 | `docker stop waralarm_web01_api` 시작 | `failover_drill_summary.json` |
| 15:24:15 | 00:24:15 | 정지 완료, 154 ms 뒤 web02가 첫 정상 응답. nginx가 web01 연결 실패(`Connection refused/reset`)를 web02로 재시도 | 〃, `nginx_upstream_log.txt`(18줄) |
| 15:24:17 | 00:24:17 | 연속 5회 성공(안정화 1,193 ms) | 〃 |
| 15:24:33 | 00:24:33 | Prometheus `up` web01 = 0 | `prom_failover_range_up.json`, `prom_1_up.png` |
| 15:24:43 | 00:24:43 | `WarAlarmApiDown` pending | `prom_failover_range_alerts.json` |
| 15:25:36 | 00:25:36 | web01 재기동 완료(`docker start` 후 healthy) | `failover_drill_summary.json` |
| 15:25:43 | 00:25:43 | `WarAlarmApiDown` firing — 재기동 뒤에 관측(15 s 스크레이프 지연) | `prom_3_alerts.png` |
| 15:25:48 → 15:25:53 | 00:25:48 → 00:25:53 | `up` = 1, 알람 마지막 관측 후 해제 | 〃 |

## 6. 대응 전·후 수치 비교
| 지표 | 정상 상태(`cache_on` 벤치) | 장애 구간(web01 정지) | 복구 후 |
| :--- | :--- | :--- | :--- |
| 오류율 | 0 % | **0 %**(실패 0 / 6,118건) | 0 %(`smoke_after.txt` PASS) |
| `/api/v1/incidents` p95 | 90.5 ms(20 VU) | 41.3 ms(10 VU, 비캐시 경로, 장애 구간 포함 전체 실행) | 별도 측정 없음 |
| 처리 인스턴스 web01 : web02 | 2대 분산(`least_conn`) | 0 : 100(web02 단독) | 24.7 s 동안 55 : 146건으로 재분산 |
| 사용자 영향 시간 | — | 정지~복구 82 s 동안 실패 0건 | — |

> 전·후 p95는 부하 조건(VU·경로)이 달라 직접 비교용이 아니라 "장애 중에도 SLO(300 ms) 안"이라는 근거로만 쓴다. 인스턴스별 증분은 리포트 §10의 멀티 worker 카운터 왜곡이 있어 비율만 참고한다.

## 7. 설계 변경 (Terraform / 설정 diff)
- **Terraform 변경 없음**: 목표를 모두 충족했고, api 이중화(nginx `least_conn` + `proxy_next_upstream`, `max_fails=2 fail_timeout=10s`)는 원래 설계에 있었다.
- **관측 개선 ① (2026-12-11 코드 반영)**: 배포 당일 Grafana SLO p95 패널이 "No data"였던 원인은 지표 경로 라벨이 FastAPI 하위 라우터 기준 상대 경로로 기록된 것(`/api/v1/incidents` → `unmatched`, `/api/v1/map/incidents` → `/incidents`)이었다. `src/war_alarm/api/app.py`의 `metrics_path_label()`로 전체 경로 템플릿을 쓰게 고치고 `tests/test_metrics_path_label.py`를 추가했다. 전후 출력: `evidence/ci/metrics_path_label_20261211.txt`.
- **배포 절차 개선 ③ (2026-12-11)**: 배포 당일 `lb.env`의 `ADMIN_SSH_CIDR`가 예시값으로 남아 UFW가 SSH를 막았다. `go.sh preflight`가 이 값도 PC IP와 대조하도록 고치고 회귀 테스트를 추가했다(`tests/test_t27_one_command_deploy.py`).
- 개선 ①·③은 NCP 자원을 정리한 뒤라 재배포로 검증하지 않았고, 로컬 회귀 테스트로만 확인했다(`evidence/ci/scenario_fixes_20261211.txt`).

## 8. 선택 확장: 워커가 조용히 멈춘 경우 (silent stall)
**미실행**(배포 당일 시간 부족). 아래는 코드 기준 분석과 개선 설계다.

**대응 전 상태 기록(코드 기준, 2026-11-27)**: `WAR_ALARM_HEARTBEAT_ENABLED` 기본 `false`이고 Prometheus 규칙(`deploy/ncp/lb-mon/prometheus/alerts.yml`)은 `HostFilesystemUsage*`, `WarAlarmApiDown`, `WarAlarmApiHigh5xxRate`, `WarAlarmRedisCacheErrors` 5개뿐이라 **워커·오케스트레이터가 멈춰도 알람이 없다**(API는 계속 200이므로 가용성 SLO로도 잡히지 않는다).

재현(선택): `ssh wa-web02 'cd /opt/waralarm/deploy/ncp/web02-data && sudo docker compose stop worker'` → 30분 대기 → 아래를 기록.
| 확인 | 기대(현재) | 결과 |
| :--- | :--- | :--- |
| 상황판 마지막 수집 KPI | 시간이 지나며 "n분 전"이 증가 | 미실행 |
| `/health/ready` | 200 유지(수집 정지는 감지하지 않음) | 미실행 |
| 알람 발화 | 없음 | 미실행 |
| 관리자 `/admin` 출처 신선도 | STALE → DOWN으로 전이 | 미실행 |

**개선 설계 초안 (적용하지 않음)**
1. `WAR_ALARM_HEARTBEAT_ENABLED=true` + 외부 데드맨 스위치(`hc-ping.com`은 allowlist에 이미 있음), 60 s 주기.
2. Prometheus 규칙 후보: `time() - war_alarm_pipeline_stage_last_success_timestamp{stage="collect"} > 900` for `5m` → `WarAlarmWorkerStalled`. (지표 이름은 구현 확인 필요: `pipeline_stage_heartbeats` 테이블이 DB에 있고, 같은 정보를 `/metrics`로 노출하는지 확인 후 확정)
3. 워커는 `SKIP LOCKED` 설계라 2대 운영이 가능하나 비용·LLM 쿼터 때문에 단일로 유지한다(REPORT §2.5).

## 9. 포스트모템
- **요약**: 부하 중 web01 API를 멈췄지만 nginx가 web02로 재시도해 사용자 실패 0건, 1.2 s 만에 안정화했다. 알람은 정지 89 s 뒤 firing했고 외부로는 나가지 않았다.
- **영향 범위**: 사용자 영향 요청 0건 / 사용자 체감 중단 0 s(내부 정지 82 s).
- **근본 원인**: 의도적 장애 주입(컨테이너 정지). 목표 미달 항목 없음.
- **잘 된 점**: `proxy_next_upstream` 재시도로 진행 중이던 요청까지 흡수(`Connection reset` 건도 재시도 성공). 비캐시 경로로 측정해 캐시가 장애를 가리지 않았다.
- **아쉬운 점**: ① 알람이 늦음(15 s 스크레이프 + `for: 1m`) ② Alertmanager 수신자가 없어 사람에게 알림이 안 감 ③ 워커 무음 정지는 감지 수단 없음 ④ Grafana SLO 패널이 경로 라벨 버그로 비어 있었음.
- **재발 방지 / 액션 아이템**
  | # | 조치 | 담당 | 기한 | 상태 |
  | :-: | :--- | :--- | :--- | :--- |
  | 1 | 지표 경로 라벨을 전체 경로로(아쉬운 점 ④) | 운영자 | 2026-12-11 | **완료**(코드·테스트, 재배포 전) |
  | 2 | `go.sh preflight`의 `ADMIN_SSH_CIDR` 대조 | 운영자 | 2026-12-11 | **완료** |
  | 3 | Alertmanager → Discord 운영 채널 연결(웹훅 시크릿·egress 허용 필요) | 운영자 | 다음 배포 | 미착수 |
  | 4 | 워커 하트비트 활성화 + `WarAlarmWorkerStalled` 규칙(§8 개선안) | 운영자 | 다음 배포 | 초안 |
  | 5 | `WarAlarmApiDown` `for: 1m` → 30 s 검토(오탐과 균형) | 운영자 | 다음 배포 | 검토 |
