# WarAlarm NCP 3-VM 운영 아키텍처 전환 및 보안·고가용성 검증 리포트 (초안/뼈대)

> [!NOTE]
> 본 문서는 3단계까지 구현·정적 검증이 완료된 아키텍처·IaC·앱·CI 내용을 기반으로 작성된 **리포트 초안(뼈대)** 입니다.  
> 실제 NCP 클라우드 배포(`terraform apply`), `k6` 정량 성능 측정, 장애 페일오버/백업 복구 RPO·RTO 실측, 시나리오 S1·S4 재현, 실제 과금 내역은 **4~5단계 수행 후 `[실측 대기]` 표시 영역에 실측값 및 캡처를 기입**하여 최종본(`docs/REPORT.pdf`)을 완성합니다.

---

## 1. 시스템 개요 및 전환 배경

- **시스템 목적**: 한반도 및 동북아 안보·위기 OSINT(RSS/공식 보도자료)를 주기 수집·중복 제거·위치 좌표화하여 상황판 웹 지도(`Leaflet 1.9.4` + `OpenStreetMap`)와 알림 채널(Telegram/Discord/Slack/Heartbeat)로 전달하는 위기 경보 시스템 (`war-alarm`).
- **전환 방향**: 기존 단일 VM(`deploy/docker-compose.yml`, OCI 1-VM) 구조에서 **NCP VPC 3-VM(`g3` KVM + `CB1` 총 100 GB)** 분리 아키텍처로 확장하여 다음 목표를 달성하도록 설계함.
  1. **네트워크 격리**: Public Subnet(`10.30.1.0/24`)의 `vm-lb-mon`에만 공인 IP 1개를 부여하고, Private Subnet(`10.30.2.0/24`)의 `vm-web01`·`vm-web02-data`는 IGW/NAT 없이 직접 인터넷 아웃바운드를 차단(`tinyproxy` 도메인 Allowlist 경유).
  2. **API 가용성 및 캐싱**: `Nginx` L7 `least_conn` 로드밸런싱(`10.30.2.11:8000`, `10.30.2.12:8000`) + L1 `proxy_cache`(5초) + `Redis 7.4` L2 캐시(30초, `0.5s` 타임아웃 Fail-Open).
  3. **암호화 오프사이트 백업·복구**: PostgreSQL 16 논리 덤프 + HKDF/AES-256-GCM 암호화(`.enc`) → Paramiko SFTP Chroot 전송 → `systemd` 타이머 기반 무결성·보존 아카이브 및 격리 컨테이너 스테이징 복원.

---

## 2. 3-VM 네트워크 · 호스트 · 스토리지 아키텍처

| 호스트 | 고정 사설 IP | 서브넷 / 공인 IP | VM 스펙 (`KVM`) | 스토리지 (`CB1` 총 100 GB) | 주요 역할 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `vm-lb-mon` | `10.30.1.10` | Public (`10.30.1.0/24`), 공인 IP 1개 | `c2-g3` (`2 vCPU / 4 GB`) | 루트 `/` `30 GB` + 추가 볼륨 `10 GB` (`/var/backups/waralarm_jail/incoming`) | Nginx(TLS 종단/L7 LB/L1 캐시), Tinyproxy(`:8888`), Prometheus/Alertmanager/Grafana(`127.0.0.1`), `node_exporter`, SFTP Chroot/아카이브 |
| `vm-web01` | `10.30.2.11` | Private (`10.30.2.0/24`), 없음 | `c2-g3` (`2 vCPU / 4 GB`) | 루트 `/` `20 GB` | FastAPI `api #1`(`:8000`), Redis 7.4(`:6379`), `node_exporter`(`:9100`) |
| `vm-web02-data` | `10.30.2.12` | Private (`10.30.2.0/24`), 없음 | `s2-g3` (`2 vCPU / 8 GB`) | 루트 `/` `40 GB` | 1회성 `migrate`, PostgreSQL 16(`:5432`), FastAPI `api #2`(`:8000`), `collector`, `worker`, `orchestrator`, `node_exporter`(`:9100`) |

---

## 3. 구축 및 재현성 (IaC · 상태 잠금 · 부트스트랩)

### 3.1 Terraform 구성 및 Provider 고정
- 루트 [`terraform/`](../terraform/main.tf): `required_version >= 1.11.0, < 2.0.0`, `NaverCloudPlatform/ncloud >= 4.0.7, < 5.0.0` (`.terraform.lock.hcl`에 `4.0.7` 잠금).
- 원격 상태 백엔드: NCP Object Storage `backend "s3" {}` + [`terraform/backend.hcl.example`](../terraform/backend.hcl.example) (`encrypt = true`, `use_lockfile = true`, `use_path_style = true`, `skip_s3_checksum = true`).
- 배포 전 필수 확인 절차([`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md#L227-L300) §6):
  1. **저장 데이터(At-Rest) 암호화 정책 확정 (`Task N1-a`, 2026-11-15 완료)**: 현재 서비스의 주 저장 데이터는 공개된 출처에서 수집한 스크랩 정보이며 비공개 자료·민감·개인정보를 저장 대상으로 하지 않으므로, 현 단계에서는 기존 NCP KVM `g3` + `CB1` 구성을 유지하고 VM 블록 디스크의 플랫폼 At-Rest 암호화 미적용 위험을 수용함(암호화 구성으로 표현하지 않으며 RHV 전환·OS 계층 LUKS 미진행; 백업 아카이브(`*.enc`) 암호화·접근 통제는 완화 수단으로 유지하되 VM 디스크 암호화 대체 불가; 자격 증명·암호화 키는 저장 데이터와 별도 관리·커밋 금지; 비공개·민감·개인정보 추가 또는 계약·규정상 암호화 요구 시 인프라 배포 보류 후 NCP 플랫폼 암호화 지원 여부 우선 재검토, OS 계층 LUKS는 부팅 잠금 해제·키 관리 방안 마련 후 검토).
  2. **원격 상태 잠금(`.tflock`) 실환경 검증 (`Task N1-b`, 버킷·자격 증명 준비 후 첫 `apply` 전 완료)**: NCP Object Storage 버킷과 자격 증명이 준비되기 전에는 실환경 검증을 진행하지 않으며, 해당 환경이 준비된 뒤 첫 `terraform apply` 전에 `.tflock` 획득·충돌 차단·현재 버전 삭제(`DeleteObject`) 검증을 완료함.

### 3.2 배포 재현성 검증 (`apply` → `destroy` → 재`apply`)
- `[실측 대기 — Stage 4 수행 후 Terraform 산출물, 실행 소요 시간, 공인 IP 재생성·재접속 캡처 및 evidence/ 경로 기입]`

---

## 4. 보안 아키텍처 및 DevSecOps · Policy-as-Code

### 4.1 경계 방어 및 최소 권한 통제
- **NACL / ACG / 호스트 방화벽 3중 통제**: Public HTTP/HTTPS(`80/443`) 및 관리자 고정 IP(`admin_ssh_cidr`) SSH(`22`) 외 모든 인바운드 차단, Private Subnet NACL 명시적 `197/198/199` DROP 규칙 및 40개 규칙 상한 준수.
- **아웃바운드 프록시 및 IMDS 차단**: 사설 VM과 앱 컨테이너의 `HTTP_PROXY`/`HTTPS_PROXY`를 `10.30.1.10:8888`(`tinyproxy` 도메인 Allowlist + IP 리터럴 차단)으로 강제하고, `DOCKER-USER` iptables 체인에서 전 VM 공통으로 `169.254.0.0/16` DROP 적용.
- **컨테이너 최소 권한**: 앱 이미지(`Dockerfile`) 비루트 UID/GID `10001`, 사설 API 컨테이너 `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`.

### 4.2 CI 파이프라인 & Custom Policy-as-Code (`infra-ci.yml`)
- **Checkov 커스텀 정책 4종** (`terraform/policies/`):
  - `CKV_NCP_WARALARM_1`: NACL/ACG에서 `0.0.0.0/0` 또는 `::/0` 대상 SSH(`22`) 및 내부 포트(`5432/6379/8000/8888/9090/9093/9100/3000`) 개방 금지.
  - `CKV_NCP_WARALARM_2`: NACL 명시적 DROP(`197/198/199`) 존재 및 40개 규칙 한도 검증.
  - `CKV_NCP_WARALARM_3`: 서버 루트 `CB1` · `<= 40 GB` 제한 및 공인 IP의 `lb_mon` 단일 바인딩 강제.
  - `CKV2_NCP_WARALARM_1`: 추가 블록 스토리지(`ncloud_block_storage`) `KVM` 하이퍼바이저, `CB1` 타입, 용량 상한 강제.
- **CI 검증 현황**:
  - 로컬 정적 검증: `terraform validate`, `tflint`, Checkov `Passed checks: 42, Failed checks: 0, Skipped checks: 7` (예외 사유 주석 포함), `zricethezav/gitleaks:v8.21.2` `23 commits scanned, no leaks found`, `pytest` 단위·거버넌스·인프라 테스트 통과.
  - GitHub Actions Run `43413048729` 조치: 초기 Push 후 발견된 `checkov-action` `external_checks_dirs` 입력 오타 및 과거 테스트 픽스처 5건의 Gitleaks 오탐(`.gitleaksignore`)을 수정함.
  - 후속 Green CI 확인: 커밋 `064d8ad` 기준 **GitHub Actions Run `#43659237482` 전 Job 통과(Green)** 확인 (`[최종 리포트용 Green CI 런 캡처 첨부 예정]`).

---

## 5. 정량 성능 검증 (`k6` 부하 테스트 · 캐시 전/후 비교)

> 측정 오케스트레이터 및 스크립트: [`scripts/loadtest/run_ncp_benchmark.sh`](../scripts/loadtest/run_ncp_benchmark.sh) · [`scripts/loadtest/k6_waralarm_loadtest.js`](../scripts/loadtest/k6_waralarm_loadtest.js)  
> - **순차 전환 후 사전 상태 검증 (시험 전 혼합 상태 차단)**: `baseline`·`cache_on` 전환 시 `run_ncp_benchmark.sh`가 `vm-web01`, `vm-web02-data`, `vm-lb-mon` 3대를 **순차 전환**한 뒤, (1) `docker inspect` 런타임 환경/마운트 점검, (2) `vm-lb-mon` → 각 사설 API(`10.30.2.11:8000`, `10.30.2.12:8000`) 직접 HTTP 헤더 확인(두 업스트림 각각의 캐시 설정 개별 검증), (3) 외부 Nginx 엔드포인트 `VERIFY_HTTP_PROBES`(기본 12회) 종단 사전 프로브를 모두 통과해야만 `k6` 부하 시험을 시작해 **시험 전 혼합 상태를 차단**합니다.
>   - **양방향 전환 실패 복구·진단 정책**: `baseline` 전환/시험 중 실패 시 운영 안전 상태(`cache_on`)로 자동 롤백합니다(롤백 실패 시 3대 VM 진단 리포트 출력 후 수동 복구 안내). 반대로 `cache_on` 전환 중 실패 시에는 운영 트래픽의 캐시 OFF 자동 강등을 막기 위해 기본적으로 `baseline`으로 되돌리지 않고 즉시 3대 VM 실상태(`evidence/cluster_state_diagnostic.json`)를 점검·출력해 혼합 상태 및 수동 복구(`verify-state cache_on` → `switch cache_on`) 필요 상황을 알립니다(유지보수 창구에서 양방향 롤백이 필요하면 `ROLLBACK_CACHE_ON_TO_BASELINE=true` 선택 가능). 전환 진행 중에는 서비스 트래픽 비수신/유지보수 창구 사용을 권장합니다.  
> - **Redis L2 적중률 및 구간 처리량 실측 기준**: Nginx `proxy_cache`는 L1 `HIT`/`UPDATING`/`STALE` 응답 시 최초 업스트림 응답의 `X-Redis-Cache` 헤더를 최대 5초간 재전송하므로, `k6` 응답 헤더 기반 L2 지표(`waralarm_redis_cache_upstream_*`)는 **Nginx 캐시 미재전송 응답(`MISS`/`EXPIRED`/`BYPASS`/`OFF`)에 한해서만** 보조 참고하고, **공식 Redis L2 Hit Rate 및 구간 처리량은 Prometheus `war_alarm_map_cache_requests_total{outcome="hit"|"miss"}` / `war_alarm_http_requests_total`의 구간 증분(`before`/`after` 차분 및 평균 RPS)·`query_range` 시계열**을 기준으로 산출합니다.

| 측정 지표 | 캐시 OFF (`baseline`) | Nginx L1 + Redis L2 ON (`cache_on`) | 개선율 / 비고 |
| :--- | :--- | :--- | :--- |
| 처리량 (`RPS`, `http_reqs`) | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/map/incidents` `p95` 지연 시간 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/map/incidents` `p99` 지연 시간 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| HTTP 오류율 (`http_req_failed`) | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| Nginx L1 `X-Cache-Status: HIT` 비율 (`k6`) | `0% (X-Cache-Status: OFF 전수 검증)` | `[실측 대기]` | `[실측 대기]` |
| Redis L2 Hit Rate (Prometheus `war_alarm_map_cache_requests_total` 증분) | `0% (X-Redis-Cache: disabled 전수 검증)` | `[실측 대기]` | `k6`는 Nginx 비캐시 통과 응답(`waralarm_redis_cache_upstream_*`)만 보조 기록 |
| `vm-web02-data` DB/CPU 사용률 피크 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |

---

## 6. 장애 페일오버 및 백업·복구 드릴 (RPO / RTO 실측)

### 6.1 API 서버 페일오버 실측 (`vm-web01` 중단 시)
- 절차: `MODE=failover`에서는 5초 Nginx 캐시가 적용된 `/api/v1/map/incidents`를 배제하고 **비캐시 업스트림 경로(`GET /api/v1/incidents?limit=20`, `GET /health/ready`)만 호출**하여 캐시 마스킹을 차단합니다. `k6`는 양 시나리오에서 HTTP 요청당(`status !== 200` 개별 판정) `waralarm_failover_failed_requests_total`과 `[FAILOVER_HTTP_FAILURE]`(요청 시작/완료 시각)를 기록하며, `run_ncp_benchmark.sh failover`는 `docker stop waralarm_web01_api` 시작·완료 시각(`fault_start_epoch_ms`, `fault_done_epoch_ms`), 장애 유지 중 주기 폴링(`prom_failover_poll_timeline.jsonl`), 종료 후 Prometheus `query_range`(`step=5s`), 구간별 인스턴스 요청 증분(`before→during`, `during→after`)을 `evidence/failover_drill_summary.json`으로 집계합니다.
- 보고·판정 기준:
  1. **무중단 전환 여부 (`zero_downtime_transition`)와 장애 구간 실패 분리**: 전체 실행 합계가 아니라 `[FAILOVER_HTTP_FAILURE]` 요청별 시각을 기준으로 **장애 주입 시작(`fault_start_epoch_ms`) 이후 구간의 HTTP 실패(`fault_window_failed_requests`)**가 `0건`인지로 무중단 전환 여부를 판정합니다(장애 주입 전 워밍업의 일시 오류 `pre_fault_failed_requests`는 별도 분리 보고). 장애 구간 내 실패 발생 시 `fault_window_outage_rto_ms` 및 `fault_done_to_recover_ms`를 보고합니다.
  2. **장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간 (`post_stop_stabilization`, 무중단 전환 여부와 별도 결과로 분리 보고)**: `docker stop` 완료 이후 시작된 프로브(`probe_start_epoch_ms >= fault_done_epoch_ms`)만을 대상으로 연속 `RECOVERY_STREAK`(기본 5회) 성공을 판정하되, **첫 성공까지 시간(`fault_done_to_first_ok_ms`)**과 **5회 연속 성공 확인 완료까지 시간(`fault_done_to_stabilized_confirmed_ms`)**을 구분해 보고합니다. 지연 프로브(`> 500ms`) 역시 정지 중 구간(`during_stop_degraded_probe_count`)과 정지 완료 이후(`post_stop_degraded_probe_count`)를 분리 집계합니다.
  3. **Prometheus 관측 정확도(`0~15초` 양자화 오차)**: `deploy/ncp/lb-mon/prometheus/prometheus.yml`의 `scrape_interval`과 `evaluation_interval`이 모두 **`15s`**이므로, `query_range` `step=5s`나 `10s` 폴링을 사용하더라도 `up == 0`·`10.30.2.12:8000` 전이 및 `ALERTS` 시각은 **실제 사건 시각 대비 최대 `+0~15초`의 관측 오차 범위**로 해석합니다(`WarAlarmApiDown` 발화는 추가로 `for: 1m` 대기 포함).
- 실측치:
  - **무중단 전환 여부 (`zero_downtime_transition` / `fault_window_failed_requests` / `pre_fault_failed_requests`)**: `[실측 대기]`
  - **장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간 (`fault_done_to_first_ok_ms` / `fault_done_to_stabilized_confirmed_ms`)**: `[실측 대기]`
  - **지연·중단 상세 (`post_stop_degraded_probe_count` / `during_stop_degraded_probe_count` / `fault_window_outage_rto_ms`)**: `[실측 대기]`
  - **Prometheus 타임라인 (`15s` 스크레이프·평가 기준 `0~15초` 관측 오차 포함 `up == 0` 전이, 구간별 `10.30.2.11`→`10.30.2.12` 증분·RPS, `WarAlarmApiDown` `pending`/`firing`·해제)**: `[실측 대기]`

### 6.2 암호화 오프사이트 백업·아카이브·격리 복구 드릴
- 절차: `orchestrator` SFTP 전송 → `vm-lb-mon` [`waralarm-archive.sh`](../deploy/ncp/lb-mon/scripts/waralarm-archive.sh) 아카이브/SHA-256 무결성 검증 → [`waralarm-stage-restore.sh`](../deploy/ncp/lb-mon/scripts/waralarm-stage-restore.sh) + `war-alarm backup fetch-sftp` 격리 DB 복원 검증.
- 실측치:
  - `.meta.json` `ciphertext_bytes` / 디스크(`/`, `/var/backups/waralarm_jail/incoming`) 사용률: `[실측 대기]`
  - 복원 RPO / RTO: `[실측 대기]`

---

## 7. 운영 장애·보안 시나리오 재현 및 포스트모템 (`scenarios/`)

- **시나리오 S1 (트래픽 스파이크 + `vm-web01` 다운 장애 대응)**: `[Stage 5 재현 타임라인·로그·포스트모템 기입 예정]`
- **시나리오 S4 (비인가 도메인 아웃바운드 차단 + 더미 시크릿 `gitleaks` 탐지·폐기·로테이션 훈련)**: `[Stage 5 재현 로그·포스트모템 기입 예정]`

---

## 8. 비용 분석 및 자원 정리

- **예상 vs 실측 과금 비교** (`KR` 리전 `c2-g3` × 2, `s2-g3` × 1, `CB1` 100 GB, 공인 IP × 1, Object Storage): `[Stage 4 실측 후 NCP 과금 콘솔 대조표 기입 예정]`
- **실습 종료 자원 정리 (`terraform destroy`)**: `[공인 IP 반납 및 버킷/상태 정리 캡처 기입 예정]`
