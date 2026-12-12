# 도식 ↔ 구현·설정 대조표 (T29-B)

- 작성일: 2026-12-03 · 대상: `docs/REPORT.md` 그림 1~11 · 기준 커밋: `main` `c0de9db` + T29-B
- 방법: 도식의 노드·포트·경로를 아래 파일에서 직접 읽어 대조했다. 값은 파일에서 읽은 것만 적었고, 아직 측정하지 않은 값은 도식에 넣지 않았다.
- 결과: 불일치 2건 발견·수정(맨 아래), 나머지 일치.
- 12-11 갱신: 리뷰 반영으로 그림 1·3·10의 문구만 바뀌었다(VM 타입 `s2-g3a`, CI 3개 Job 병렬, 백업 대조 13개 테이블). 노드·포트·경로는 그대로라 위 대조 결과는 같다. 그림 12(긴장도 지수 흐름)는 T28 이후 추가된 도식이다.

## 그림 6 — 네트워크·보안 구역도

| 도식의 노드·포트·경로 | 확인한 파일과 위치 | 결과 |
| :--- | :--- | :-: |
| VPC `10.30.0.0/16`, Public `10.30.1.0/24`, Private `10.30.2.0/24`, 고정 IP `.1.10` / `.2.11` / `.2.12` | `terraform/variables.tf` `vpc_cidr`·`public_subnet_cidr`·`private_subnet_cidr`·`*_private_ip` 기본값 | 일치 |
| private 라우트 테이블에 IGW·NAT 없음(LOCAL만) | `terraform/main.tf` `ncloud_route_table.private` description + `route_table_association.private`의 checkov skip 주석 | 일치 |
| 공인 IP 1개(lb만) | `terraform/main.tf` `ncloud_public_ip.lb_mon` 1개, 다른 VM에는 없음 | 일치 |
| 사용자 → lb `TCP 80·443` (`0.0.0.0/0`) | `ncloud_access_control_group_rule.lb_mon` inbound 80·443, `ncloud_network_acl_rule.public` inbound 20·30 | 일치 |
| 운영자 → lb `TCP 22`, 출발지 `admin_ssh_cidr` /32 | `lb_mon` ACG inbound 22 `var.admin_ssh_cidr`, `variables.tf`의 `/0` 거부 validation | 일치 |
| lb → web01·web02 `TCP 22(bastion)·8000·9100` | `lb_mon` ACG outbound 22/8000/9100(web01·web02 각각), web01·web02 ACG inbound(출발지 `lb_mon_cidr`) | 일치 |
| web01 → web02 `TCP 5432` | `web01` ACG outbound 5432, `web02_data` ACG inbound 5432(출발지 web01) | 일치 |
| web02 → web01 `TCP 6379` | `web02_data` ACG outbound 6379, `web01` ACG inbound 6379(출발지 web02) | 일치 |
| web01·web02 → lb `TCP 8888` | `web01`·`web02_data` ACG outbound 8888, `lb_mon` ACG inbound 8888(web01·web02) | 일치 |
| web02 → lb `TCP 22`(SFTP, 출발지 web02만) | `web02_data` ACG outbound 22→lb, `lb_mon` ACG inbound 22(출발지 `web02_cidr`) | 일치 |
| lb → 외부 `TCP 80·443`, `UDP 123` | `lb_mon` ACG outbound 80·443·UDP 123 | 일치 |
| NACL 끝규칙 DROP 197·198·199 | `ncloud_network_acl_rule.public/private` 마지막 3개 rule(TCP·UDP·ICMP) | 일치 |
| 호스트 방화벽(UFW·`DOCKER-USER`) | `deploy/ncp/{lb-mon,web01,web02-data}/scripts/bootstrap-*.sh` `ufw allow`·`iptables -A DOCKER-USER` | 일치(아래 불일치 2 참고) |
| 컨테이너 포트(8000·6379·9100·5432·8888, 모니터링 `127.0.0.1`) | `deploy/ncp/*/docker-compose.yml` `ports:` | 일치 |

## 그림 7 — go.sh 8단계

| 도식 | 확인한 파일과 위치 | 결과 |
| :--- | :--- | :-: |
| 단계 8개와 하위 단계 목록 | `scripts/deploy/go.sh` `stage_steps()` (preflight 6, infra 8, app 16, measure 4, s1 6, s4 3, collect 1, down 2) | 일치 |
| `yes` 확인 지점 | `go.sh` `ask_yes` 호출 2곳(`step_infra_confirm_apply`, 재현성 `repro_ask`), `run_interactive`(terraform destroy 자체 확인) — `infra`·`down` | 일치 |
| 증거 파일 위치 | `go.sh` 머리말(`evidence/infra/deploy_<날짜>/go_<단계>.log`, `timing.tsv`), `measure.sh` 머리말(`evidence/measure/<항목>_<날짜>.txt`), `S1`·`S4` 문서 §4(`evidence/scenarios/s1_<날짜>/`, `s4_<날짜>/`) | 일치 |
| `collect`의 마스킹 점검 항목 | `docs/DEPLOY_RUNBOOK.md` §0 표 `collect` 행, `go.sh` `step_collect_scan` | 일치 |

## 그림 8 — 관측·알림 흐름

| 도식 | 확인한 파일과 위치 | 결과 |
| :--- | :--- | :-: |
| 스크레이프 대상: `waralarm-api` 2개(`:8000/metrics`), `node` 3개(`:9100`), 간격 15 s | `deploy/ncp/lb-mon/prometheus/prometheus.yml` | 일치 |
| 알람 규칙 5개와 `for` (WarAlarmApiDown 1m, 5xx 3m, Redis 2m, Filesystem 2개) | `deploy/ncp/lb-mon/prometheus/alerts.yml` | 일치 |
| Alertmanager `group_wait 30s`, `repeat_interval 4h`, 수신자 placeholder `127.0.0.1:5001` | `deploy/ncp/lb-mon/alertmanager/alertmanager.yml` | 일치 |
| Prometheus·Alertmanager·Grafana 포트가 `127.0.0.1` 바인딩 | `deploy/ncp/lb-mon/docker-compose.yml` | 일치 |
| Grafana 패널: 차트 14(stat 6·timeseries 8) + 텍스트 2("LLM … 미수집") | `deploy/ncp/lb-mon/grafana/dashboards/waralarm-ops.json` | 일치 |
| 워커·오케스트레이터는 스크레이프 대상 아님 | `prometheus.yml`에 해당 job 없음, T27 inbox §2(워커 `/metrics` 없음) | 일치 |
| 앱 사건 알림 경로(outbox → worker → tinyproxy → 웹훅) | `src/war_alarm/notifier/`, `tinyproxy/allowlist.txt`(`discord.com`) | 일치 |

## 그림 9 — S1 페일오버 시퀀스

| 도식 | 확인한 파일과 위치 | 결과 |
| :--- | :--- | :-: |
| 워밍업 20 s, 정지 유지 75 s, 연속 5회 성공 | `scripts/loadtest/run_ncp_benchmark.sh` `FAULT_WARMUP_SEC=20`, `FAULT_HOLD_SEC=75`, `RECOVERY_STREAK=5` | 일치 |
| `docker stop waralarm_web01_api` | `scenarios/S1_*.md` §3, 컨테이너 이름은 `deploy/ncp/web01/docker-compose.yml` `container_name` | 일치 |
| `max_fails=2 fail_timeout=10s`, `proxy_next_upstream … tries 2`, `proxy_connect_timeout 2s`, `least_conn` | `deploy/ncp/lb-mon/nginx/nginx.conf` `upstream waralarm_api`·`location` | 일치 |
| `up==0` 관측 오차 최대 +15 s, `WarAlarmApiDown for 1m` | `prometheus.yml`(15 s), `alerts.yml` | 일치 |
| T1~T7 필드명 | `scenarios/S1_*.md` §5, `docs/REPORT.md` §6.1(`fault_start_epoch_ms`, `fault_done_epoch_ms`, `fault_done_to_first_ok_ms`, `fault_done_to_stabilized_confirmed_ms`) | 일치 |

## 그림 10 — 백업·오프사이트·복구 드릴

| 도식 | 확인한 파일과 위치 | 결과 |
| :--- | :--- | :-: |
| 백업 주기 21600 s, 보존 14일·최소 5개 | `src/war_alarm/config.py` `backup_schedule_interval_sec`, `backup_retention_days`, `backup_retention_min_count` | 일치 |
| 드릴 기본 주기 30일(2592000 s) | `config.py` `restore_drill_schedule_interval_sec`, `orchestrator/scheduler.py` | 일치 |
| 드릴 입력은 web02 로컬 최신 백업 | `backup/service.py` `restore_drill()`(`backup_dir`, `latest_backup_id`) | 일치 |
| 드릴 순서: 암호문 SHA-256 → 복호화 스트림 → `pg_restore --jobs=1` → 카탈로그·권한 감사 → 행 수 → 드릴 DB 삭제 | `backup/restorer.py` 머리 docstring·`restore_and_verify`, `measure-drill.sh`, `drill_rowcount.py` | 일치 |
| `db-drill` `127.0.0.1:5433`, 프로파일 `drill` | `deploy/ncp/web02-data/docker-compose.yml` | 일치 |
| lb `archive.timer` 15분, SHA-256·원자 이동, 보존 14일·최소 5개 | `deploy/ncp/lb-mon/systemd/waralarm-archive.timer`(`OnUnitActiveSec=15min`), `deploy/ncp/lb-mon/scripts/waralarm-archive.sh` | 일치 |
| 수동 복구 경로: `stage-restore.sh` → `backup fetch-sftp` → `pg_restore` | `deploy/ncp/lb-mon/scripts/waralarm-stage-restore.sh`, `src/war_alarm/cli.py`(`fetch-sftp`), `wiki/OPERATIONS.md` §4 | 일치 |
| M1~M4 정의 | `scripts/deploy/measure.sh` 머리말, `measure-backup.sh`, `measure-drill.sh` | 일치 |

## 그림 11 — S4 시퀀스

| 도식 | 확인한 파일과 위치 | 결과 |
| :--- | :--- | :-: |
| 임시 일반 clone → 대조군 → 더미 키 → gitleaks 8.21.2 `--redact` → 삭제 | `go.sh` `step_s4_gitleaks`, `scenarios/S4_*.md` §3.1 | 일치 |
| curl 3줄(프록시 403 / 우회 000 / `www.who.int` 2xx·3xx)과 `Filtered` 로그 | `go.sh` `step_s4_egress`, `S4` §3.2 | 일치 |
| `FilterDefaultDeny Yes`, `ConnectPort 443·80`, `www.who.int`는 allowlist에 있음 | `deploy/ncp/lb-mon/tinyproxy/tinyproxy.conf`, `allowlist.txt` | 일치 |
| 우회 접속 실패 원인(IGW·NAT 없음, NACL·ACG) | `terraform/main.tf` private 라우트·NACL | 일치 |
| 폐기 → `push_env.sh web02` → worker 재생성 → `rotation_timeline.md` | `S4` §3.3, `go.sh` `step_s4_timeline` | 일치 |

## 그림 1~5(기존) 점검

| 도식 | 확인 결과 |
| :--- | :--- |
| 그림 1 구성도 | 컨테이너·포트는 `docker-compose.yml`과 일치. **Prometheus → tinyproxy "알람" 화살표는 근거 없음** → 제거(불일치 1) |
| 그림 2 요청 시퀀스 | `nginx.conf`(`proxy_cache_valid 200 5s`, `tries 2`)와 일치. 장애 동작은 그림 9로 분리 |
| 그림 3 CI | `.github/workflows/infra-ci.yml` Job 3개(`terraform-and-pac`, `secrets-scan`, `pytest-suite`), `needs:` 없음. go.sh 부분은 그림 7로 분리 |
| 그림 4 대응 루프 | 공통 루프만 남기고 S1=그림 9, S4=그림 11로 연결 |
| 그림 5 수집 파이프라인 | 변경 없음(출처 줄만 추가) |

## 발견한 불일치

| # | 내용 | 조치 |
| :-: | :--- | :--- |
| 1 | `alertmanager.yml`의 수신자는 placeholder(`127.0.0.1:5001`)뿐이라 Prometheus 알람은 외부로 나가지 않는다. 이전 구성도의 "알람 → tinyproxy" 화살표가 이를 가렸다. | 그림 1 화살표 제거, 그림 8에 명시, REPORT §10에 한계로 기록. 수신자 연결은 시크릿·egress 변경이 필요해 사람이 결정 |
| 2 | §2.4 표의 "5432는 web01만"은 호스트 규칙(`DOCKER-USER`)과 다르다. 실제로는 web01과 web02 자신(10.30.2.12)을 허용한다(ACG는 web01만). | §2.4 문구 정정 |
