# S1. 트래픽 중 `vm-web01` 정지 (페일오버)

- **상태**: 양식 완료, 실행 전. 실측 칸은 `[실측 대기]`.
- **측정자 / 일시 / 대상 커밋**: `[실측 대기]` / `[실측 대기]` / `release-2026-12-rc4`
- **관련 리포트**: [`docs/REPORT.md`](../docs/REPORT.md) §6.1, §7

## 1. 상황
상황판에 사용자가 몰리는 도중(경보 직후 트래픽) `vm-web01`의 API 컨테이너가 멈춘다. 아키텍처는 nginx `least_conn` + `proxy_next_upstream`으로 `vm-web02-data`로 자동 전환하도록 설계했다.

## 2. 대응 목표 (수치)
| 항목 | 목표 | 측정 지표 | 결과 |
| :--- | :--- | :--- | :--- |
| 장애 구간 사용자 오류율 | **< 1 %** | k6 `waralarm_failover_failed_requests_total`, `fault_window_failed_requests / 전체 요청` | `[실측 대기]` |
| 무중단 전환 | 장애 주입 이후 실패 요청 **0건**(`zero_downtime_transition = true`) | `evidence/failover_drill_summary.json` | `[실측 대기]` |
| 안정화 시간 | 장애 주입 완료 후 연속 5회 성공까지 **≤ 30 s** | `fault_done_to_stabilized_confirmed_ms` | `[실측 대기]` |
| 지연 | 정지 완료 후 지연 프로브(> 500 ms) **≤ 3건** | `post_stop_degraded_probe_count` | `[실측 대기]` |
| 알람 | `WarAlarmApiDown`이 `1m` + 평가·스크레이프 오차 내 발화 | Prometheus `ALERTS` | `[실측 대기]` |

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
- [ ] `k6_failover_output.txt`: k6 콘솔 출력(`[FAILOVER_HTTP_FAILURE]` 줄 포함)
- [ ] `failover_drill_summary.json`, `prom_failover_poll_timeline.jsonl`
- [ ] `nginx_upstream_log.txt`: `ssh wa-lb 'sudo docker logs --since <시작 시각> waralarm_lb_nginx'` (upstream 장애·재시도 줄만, IP 마스킹)
- [ ] Prometheus 캡처 3장: ① `up{job="waralarm-api"}`(0으로 떨어지는 구간) ② 인스턴스별 요청 증분 `increase(war_alarm_http_requests_total[1m])` ③ `ALERTS{alertname="WarAlarmApiDown"}`(pending → firing → 해제)
- [ ] 전·후 `smoke_ncp.sh` 결과 2개
- [ ] (선택 확장) 아래 §8의 워커 정지 증거

## 5. 타임라인 (분 단위, UTC / KST)
| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |
| :--- | :--- | :--- | :--- |
| `[실측 대기]` | | k6 시작 | k6 출력 |
| `[실측 대기]` | | `fault_start_epoch_ms`: `docker stop` 시작 | `failover_drill_summary.json` |
| `[실측 대기]` | | `fault_done_epoch_ms`: 정지 완료 | 〃 |
| `[실측 대기]` | | 첫 정상 응답 `fault_done_to_first_ok_ms` | 〃 |
| `[실측 대기]` | | 연속 5회 성공 `fault_done_to_stabilized_confirmed_ms` | 〃 |
| `[실측 대기]` | | `WarAlarmApiDown` pending / firing | Prometheus 캡처 |
| `[실측 대기]` | | 컨테이너 복구, 알람 해제 | 〃 |

## 6. 대응 전·후 수치 비교
| 지표 | 대응 전(정상 상태, `cache_on`) | 장애 구간 | 복구 후 |
| :--- | :--- | :--- | :--- |
| 오류율 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/incidents` p95 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| 처리 인스턴스 비중 web01 : web02 | 약 50 : 50 가정(`least_conn`) → `[실측 대기]` | `0 : 100` 기대 → `[실측 대기]` | `[실측 대기]` |

## 7. 설계 변경 (Terraform / 설정 diff)
- 목표 미달 시에만 작성한다. 변경 후보: `nginx.conf`의 `max_fails`/`fail_timeout`(현재 `max_fails=2 fail_timeout=10s`), `proxy_next_upstream_tries`, Prometheus 평가 주기.
- `[실측 대기: 변경이 없으면 "변경 없음"]` — diff는 `git diff`로 첨부.

## 8. 선택 확장: 워커가 조용히 멈춘 경우 (silent stall)
**대응 전 상태 기록(코드 기준, 2026-11-27)**: `WAR_ALARM_HEARTBEAT_ENABLED` 기본 `false`이고 Prometheus 규칙(`deploy/ncp/lb-mon/prometheus/alerts.yml`)은 `HostFilesystemUsage*`, `WarAlarmApiDown`, `WarAlarmApiHigh5xxRate`, `WarAlarmRedisCacheErrors` 5개뿐이라 **워커·오케스트레이터가 멈춰도 알람이 없다**(API는 계속 200이므로 가용성 SLO로도 잡히지 않는다).

재현(선택): `ssh wa-web02 'cd /opt/waralarm/deploy/ncp/web02-data && sudo docker compose stop worker'` → 30분 대기 → 아래를 기록.
| 확인 | 기대(현재) | 결과 |
| :--- | :--- | :--- |
| 상황판 마지막 수집 KPI | 시간이 지나며 "n분 전"이 증가 | `[실측 대기]` |
| `/health/ready` | 200 유지(수집 정지는 감지하지 않음) | `[실측 대기]` |
| 알람 발화 | 없음 | `[실측 대기]` |
| 관리자 `/admin` 출처 신선도 | STALE → DOWN으로 전이 | `[실측 대기]` |

**개선 설계 초안 (적용하지 않음)**
1. `WAR_ALARM_HEARTBEAT_ENABLED=true` + 외부 데드맨 스위치(`hc-ping.com`은 allowlist에 이미 있음), 60 s 주기.
2. Prometheus 규칙 후보: `time() - war_alarm_pipeline_stage_last_success_timestamp{stage="collect"} > 900` for `5m` → `WarAlarmWorkerStalled`. (지표 이름은 구현 확인 필요: `pipeline_stage_heartbeats` 테이블이 DB에 있고, 같은 정보를 `/metrics`로 노출하는지 확인 후 확정)
3. 워커는 `SKIP LOCKED` 설계라 2대 운영이 가능하나 비용·LLM 쿼터 때문에 단일로 유지한다(REPORT §2.5).

## 9. 포스트모템 (템플릿)
- **요약 (3줄)**: `[실측 대기]`
- **영향 범위**: 사용자 영향 요청 수 / 지속 시간 — `[실측 대기]`
- **근본 원인**: `[실측 대기]` (예: 의도적 장애 주입이므로 "원인 = 주입". 목표 미달이 있었다면 그 원인을 적는다)
- **잘 된 점 / 아쉬운 점**: `[실측 대기]`
- **재발 방지 / 액션 아이템**
  | # | 조치 | 담당 | 기한 | 상태 |
  | :-: | :--- | :--- | :--- | :--- |
  | 1 | 워커 정지 알람 규칙 + 하트비트 활성화(§8 개선안) | 운영자 | `[실측 대기]` | 초안 |
  | 2 | `[실측 대기]` | | | |
