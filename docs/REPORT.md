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
  4. **정보 제공 전용 4대 위험 분야 확대 (`T14`)**: 종목·투자 추천을 일절 배제하고 **전쟁·지정학 / 금융·거시 / 사이버·해킹 / 질병·보건** 4대 분야의 한반도 및 글로벌 위험 신호만 구조화·시각화함.

### 1.1 서비스 타깃 정의 · 설계 우선순위(1순위 가용성, 2순위 성능·확장) 및 트레이드오프 분석

- **고객·타깃 및 제공 범위**: 한반도 지정학·공급망·사이버·보건 리스크를 실시간으로 추적해야 하는 **일반 사용자·금융/물류 실무자 및 공공기관 관제 담당자**를 타깃으로 하며, 매수/매도 의견이나 종목 추천 없이 **사실 기반 경보·출처 프로비넌스·영향 분야(섹터) 메타데이터만 제공**하는 **순수 정보 제공 전용** 서비스입니다.
- **설계 우선순위 선정 근거**: 위기·재난·안보 경보 서비스는 돌발 사건 발생 시 **서비스가 멈추거나 알림·상황판이 중단되면 피해가 직결**되므로 **1순위를 가용성(Availability)**으로, 경보 직후 동시 접속 트래픽과 피드 수집량이 몰릴 때 **응답 지연을 억제하고 API·DB 병목을 차단하기 위해 2순위를 성능·확장(Performance & Scalability)**으로 결정했습니다.

| 순위 | 우선순위 축 | 설계의 중심 (구현 반영) | 주요 측정 지표 |
| :--- | :--- | :--- | :--- |
| **1순위** | **가용성 (Availability)** | `Nginx` `least_conn` 이중 업스트림(`web01`, `web02-data`) + `proxy_next_upstream` 자동 페일오버 + `proxy_cache_use_stale updating`, `Redis` L2(`0.5s` 타임아웃 Fail-Open), **Gemini AI 장애·쿼터 초과 시 결정론적 규칙 엔진으로 무중단 Fail-Open**, 일일 HKDF/AES-256-GCM 암호화 SFTP 오프사이트 백업 및 격리 복원 드릴 | 가용성(%), 단일 서버 장애 시 무중단 전환 여부(`zero_downtime_transition`) 및 안정화 RTO, 백업 복원 RPO·RTO, 워커 스테이지 Heartbeat 정상률 |
| **2순위** | **성능·확장 (Performance & Scalability)** | `Nginx` L1 5s 마이크로 캐시 + `Redis` L2 30s 지도 응답 캐시, PostgreSQL partial index·커서 페이지네이션, `worker`의 **3-Pass 비차단 AI 파이프라인**(DB 트랜잭션 외부 HTTP 배치 호출), **SHA-256 7일 AI 로컬 캐시 + 결정론적 사전 스킵**(무료 티어 일일 요청 예산 보호) | `RPS`, `/api/v1/map/incidents` `p95`·`p99` 지연, HTTP 오류율, L1/L2 캐시 히트율, AI 캐시 히트율·배치 지연 |

- **우선순위 간 트레이드오프 (무엇을 얻고 무엇을 양보했는가)**:

| 트레이드오프 항목 | 선택한 방향 (얻은 것) | 양보한 것 (제약·완화책) |
| :--- | :--- | :--- |
| **즉시 일관성 vs 가용성·성능 (L1/L2 캐시)** | Nginx L1(`5s`) + Redis L2(`30s`) + `proxy_cache_use_stale updating`으로 급격한 읽기 부하·일시 장애에서도 상황판 지도 가용성과 낮은 `p95` 지연을 확보함. | 지도 마커 갱신에 **최대 5~30초의 최종 일관성(Eventual Consistency) 지연**이 발생함. 반대로 `/api/v1/incidents`·`/health/ready`는 비캐시 경로로 유지해 최신 사건 감사·장애 감지가 마스킹되지 않도록 분리함. |
| **상용 유료 LLM·로컬 GPU vs 무료 API·규칙 하이브리드** | 노트북/소형 VM(`c2-g3`, `s2-g3`) 상시 추론 비용 없이 **Google Gemini 무료 티어(`gemini-3.5-flash-lite`) + 결정론적 규칙 엔진**만으로 0원 추가 비용과 Fail-Open 가용성을 동시에 달성함. | 프로세스·호스트 단위 무료 일일 한도(`llm_daily_max_requests`) 제약이 있어, 일일 한도 초과 시 추가 기사는 즉시 규칙 엔진으로 폴백됨(사전 하드 스킵 + 7일 디스크 캐시 + 배치 호출로 RPM/RPD 소모를 최소화). |
| **개방형 직접 아웃바운드 vs 사설망 `tinyproxy` Allowlist** | `vm-web02-data`에 공인 IP·IGW·NAT를 두지 않고 `vm-lb-mon:8888` (`FilterDefaultDeny Yes` + IMDS `169.254.0.0/16` DROP)을 경유시켜 SSRF·키 유출 아웃바운드 표면을 차단함. | 신규 피드나 외부 API(`generativelanguage.googleapis.com` 등) 추가 시 `tinyproxy/allowlist.txt`를 1:1 동기화해야 하는 운영 절차가 추가되며, `tests/test_t14_4_global_feeds_and_coordinates.py`로 불일치를 자동 차단함. |
| **네트워크·비용 제약 vs 다중 리전·클러스터 DB** | 단일 리전 3-VM(`100 GB` `CB1` 상한) 내 웹/API 이중화 + 암호화 SFTP 오프사이트 백업으로 학내·예산 범위 내에서 가용성을 극대화함. | PostgreSQL 자체는 `vm-web02-data` 단일 인스턴스이므로 DB 노드 완전 소실 시 무중단이 아닌 SFTP 백업 복원(RPO/RTO)에 의존함(`§6.2` 격리 복구 드릴로 완화). |

---

## 2. 3-VM 네트워크 · 호스트 · 스토리지 아키텍처

| 호스트 | 고정 사설 IP | 서브넷 / 공인 IP | VM 스펙 (`KVM`) | 스토리지 (`CB1` 총 100 GB) | 주요 역할 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `vm-lb-mon` | `10.30.1.10` | Public (`10.30.1.0/24`), 공인 IP 1개 | `c2-g3` (`2 vCPU / 4 GB`) | 루트 `/` `30 GB` + 추가 볼륨 `10 GB` (`/var/backups/waralarm_jail/incoming`) | Nginx(TLS 종단/L7 LB/L1 캐시), Tinyproxy(`:8888`), Prometheus/Alertmanager/Grafana(`127.0.0.1`), `node_exporter`, SFTP Chroot/아카이브 |
| `vm-web01` | `10.30.2.11` | Private (`10.30.2.0/24`), 없음 | `c2-g3` (`2 vCPU / 4 GB`) | 루트 `/` `20 GB` | FastAPI `api #1`(`:8000`), Redis 7.4(`:6379`), `node_exporter`(`:9100`) |
| `vm-web02-data` | `10.30.2.12` | Private (`10.30.2.0/24`), 없음 | `s2-g3` (`2 vCPU / 8 GB`) | 루트 `/` `40 GB` | 1회성 `migrate`, PostgreSQL 16(`:5432`), FastAPI `api #2`(`:8000`), `collector`, `worker`, `orchestrator`, `node_exporter`(`:9100`) |

---

## 3. 구축 및 재현성 (IaC · 상태 잠금 · 부트스트랩)

> **배포 대상 커밋**: 태그 `release-2026-12-rc2` (`803dd7a`, 전체 `803dd7a0493535c1d9d9067c34fa187faca21b15`). 이 태그의 코드로 한 번만 배포·실측한다(태그 직후의 문서 커밋은 배포 코드에 영향이 없다). `rc2`는 `rc1`(`6dc8e1b`)에서 **정정 감지 오탐(#4216)만 수정**한 것이며(`ai-log.md` 사례 17), `rc1`과 `measure-freeze-2026-11-r2`는 사용하지 않는다.

### 3.1 Terraform 구성 및 Provider 고정
- 루트 [`terraform/`](../terraform/main.tf): `required_version >= 1.11.0, < 2.0.0`, `NaverCloudPlatform/ncloud >= 4.0.7, < 5.0.0` (`.terraform.lock.hcl`에 `4.0.7` 잠금).
- 원격 상태 백엔드: NCP Object Storage `backend "s3" {}` + [`terraform/backend.hcl.example`](../terraform/backend.hcl.example) (`encrypt = true`, `use_lockfile = true`, `use_path_style = true`, `skip_s3_checksum = true`).
- 배포 전 필수 확인 절차([`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md#L228-L341) §6):
  1. **저장 데이터(At-Rest) 암호화 정책 확정 (`Task N1-a`, 2026-11-15 완료)**: 현재 서비스의 주 저장 데이터는 공개된 출처에서 수집한 스크랩 정보이며 비공개 자료·민감·개인정보를 저장 대상으로 하지 않으므로, 현 단계에서는 기존 NCP KVM `g3` + `CB1` 구성을 유지하고 VM 블록 디스크의 플랫폼 At-Rest 암호화 미적용 위험을 수용함(암호화 구성으로 표현하지 않으며 RHV 전환·OS 계층 LUKS 미진행; 백업 아카이브(`*.enc`) 암호화·접근 통제는 완화 수단으로 유지하되 VM 디스크 암호화 대체 불가; 자격 증명·암호화 키는 저장 데이터와 별도 관리·커밋 금지; 비공개·민감·개인정보 추가 또는 계약·규정상 암호화 요구 시 인프라 배포 보류 후 NCP 플랫폼 암호화 지원 여부 우선 재검토, OS 계층 LUKS는 부팅 잠금 해제·키 관리 방안 마련 후 검토).
  2. **원격 상태 잠금(`.tflock`) 실환경 검증 (`Task N1-b`, 2026-11-26 완료 — 6개 항목 모두 PASS)**: [`scripts/infra/verify_state_lock.sh`](../scripts/infra/verify_state_lock.sh)로 실제 NCP Object Storage 버킷에서 비파괴 검증을 수행했습니다(상세 로그: [`evidence/infra/state_lock_20261126_235806.log`](../evidence/infra/state_lock_20261126_235806.log), IP·키·`Who:`·로컬 경로 마스킹). 스크립트는 `expect`로 `terraform apply`를 승인 프롬프트에서 대기시켜 실제 상태 잠금을 잡은 채 조사하고 `no`로 응답해 종료하므로 자원은 생성되지 않았습니다.

     | # | 점검 항목 | 결과 | 로그 근거 |
     | :-: | :--- | :-: | :--- |
     | 1 | 조건부 쓰기 강제: 기존 키에 `If-None-Match: *` 재기록 거부 | PASS | 2회차 `PutObject` → `PreconditionFailed` (HTTP 412) |
     | 2 | 잠금 중 `.tflock` 객체 생성 | PASS | `aws s3 ls`에 `terraform.tfstate.tflock` (250 B) |
     | 3 | 잠금 중 다른 `plan` 차단 | PASS | `Error acquiring the state lock` (`StatusCode: 412`, `Operation: OperationTypeApply`) |
     | 4 | 해제 후 `.tflock` 삭제 | PASS | 해제 후 `aws s3 ls`에 `.tflock` 없음 |
     | 5 | 해제 후 `plan` 정상 수행 | PASS | `Plan: 25 to add, 0 to change, 0 to destroy.` (아직 배포 전이므로 전체 신규 생성 계획) |
     | 6 | `apply` 취소 확인 (자원 생성 없음) | PASS | `Apply cancelled.` |

     NCP Object Storage가 조건부 쓰기를 지원함이 확인되어 `use_lockfile = true`를 유지합니다(DynamoDB 등 별도 잠금 저장소 불필요). 최초 실행(`state_lock_20261126_235543.log`)은 `expect` 스크립트의 문법 오류로 `apply`가 비정상 종료되어 `.tflock`이 남았고, `force-unlock`으로 복구한 뒤 재검증해 위 결과를 얻었습니다(경위: [`ai-log.md`](../ai-log.md) 사례 16). 실행 방법과 `403`(체크섬 환경 변수 누락) 등 트러블슈팅은 [`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md) §6.3 · §6.3.1을 참조합니다.

### 3.2 배포 재현성 검증 (`apply` → `destroy` → 재`apply`)
- `[실측 대기 — Stage 4 수행 후 Terraform 산출물, 실행 소요 시간, 공인 IP 재생성·재접속 캡처 및 evidence/ 경로 기입]`

---

## 4. 보안 아키텍처 및 DevSecOps · Policy-as-Code

### 4.1 경계 방어 및 최소 권한 통제
- **관리 표면 차단 (T19)**: ① 앱 레벨 HTTP Basic 인증이 `PUT /api/v1/alerts/preferences`·`/admin`·`signals?refresh=true`를 보호하며 production에서 `WAR_ALARM_ADMIN_PASSWORD` 미설정 시 401이 아니라 503으로 fail-closed, `/docs`·`/openapi.json`은 production에서 비활성. ② nginx가 관리 경로와 GET/HEAD 외 메서드를 관리자 CIDR로만 허용하고 `limit_req`(10r/s, burst 30, 초과 시 429)를 적용(관리자·`LOADTEST_CIDR`은 레이트 리밋 제외). ③ allowlist(`admin_allow.conf`, `rate_limit_exempt.conf`)는 `docker-compose.yml`을 바꾸지 않기 위해 이미 마운트된 certs 디렉터리(`/etc/nginx/certs/`)에 두며 `bootstrap-lb-mon.sh`가 `ADMIN_SSH_CIDR`로 생성한다(파일이 없으면 `nginx -t`가 실패하는 fail-closed). 캐시 OFF 기준선(`nginx.baseline.conf`)도 동일한 보안 블록을 갖는다.
- **NACL / ACG / 호스트 방화벽 3중 통제**: Public HTTP/HTTPS(`80/443`) 및 관리자 고정 IP(`admin_ssh_cidr`) SSH(`22`) 외 모든 인바운드 차단, Private Subnet NACL 명시적 `197/198/199` DROP 규칙 및 40개 규칙 상한 준수.
- **아웃바운드 프록시 및 IMDS 차단**: 사설 VM과 앱 컨테이너의 `HTTP_PROXY`/`HTTPS_PROXY`를 `10.30.1.10:8888`(`tinyproxy` 도메인 Allowlist + IP 리터럴 차단)으로 강제하고, `DOCKER-USER` iptables 체인에서 전 VM 공통으로 `169.254.0.0/16` DROP 적용.
- **컨테이너 최소 권한**: 앱 이미지(`Dockerfile`) 비루트 UID/GID `10001`, 사설 API 컨테이너 `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`.
- **Referrer-Policy 조정 (T21)**: Referrer-Policy를 `strict-origin-when-cross-origin`으로 조정(OSM 타일 정책 준수, 외부에는 origin만 전송). 지도 타일 URL·attribution은 `WAR_ALARM_MAP_TILE_URL`·`WAR_ALARM_MAP_TILE_ATTRIBUTION` 설정값이며 CSP `img-src`는 설정된 타일 호스트로 자동 구성된다.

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

---

## 9. 하이브리드 AI 오탐 제거 · 4대 분야 글로벌 확장 및 자동 검증 아키텍처 (`T14`)

### 9.1 2-Tier 하이브리드 오탐 방어 및 제로 비용 LLM 연동 (`T14-0` ~ `T14-2`)
- **사전 배경**: 기존 규칙 기반 파이프라인은 본문에 `"포격"`, `"유해"`, `"미사일"`, `"서울"` 등이 포함되면 70년 전 6·25 전사자 유해 신원 확인, 마식령스키장 시찰 등 생활·선전 보도, 학술 포럼/브리핑의 배경 지명(`location_role="mentioned"`)까지 고위험 지도 마커·경보로 오탐하는 한계가 있었습니다.
- **2단계 방어 구조**:
  1. **Tier 1 (결정론적 안전망, 지연 0ms)**: `is_historical_or_memorial_article`, `is_non_security_lifestyle_article`, `infer_location_role`(`occurred_at`/`targeted`/`affected` vs `mentioned`/`none`) 및 `link_record_to_incident()`의 연결 레코드 위치 역할 집계를 통해 후속 `mentioned` 기사로 인한 기존 적격 사건 강등을 방지함.
  2. **Tier 2 (무료 Gemini REST 직접 호출 배치 분류기)**: 별도 AI SDK 의존성 추가 없이 기존 `httpx`만으로 Google Gemini Interactions API (`POST /v1/interactions`, `gemini-3.5-flash-lite`, `x-goog-api-key` 헤더 전송, `store=false`)를 호출함. 워커는 **3-Pass 비차단 패턴**(짧은 읽기 TX → DB TX 밖 배치 HTTP → 레코드별 커밋 TX)과 SHA-256 7일 디스크 캐시(`llm_cache_dir`), 호스트 단위 일일 예산 캡(`_daily_budget.json`), Gazetteer 역검증(`overlay.py`: 미등록 AI 제안 지명은 비활성 배경 지명을 승격시키지 못하도록 차단)을 적용함.
- **라이브 호환성 실측 (`scripts/verify_gemini_live.py`)**: 2026-11-20 실제 Google Gemini 무료 티어 계정 연동 검증에서 `https://generativelanguage.googleapis.com/v1/interactions` (`gemini-3.5-flash-lite`) 응답 시간 **`7,748ms`**, HTTP `200`, 한국전쟁 70년 전사자 유해 기사를 `is_active_risk=false` (`historical_event`)·평양 순안 탄도미사일 발사를 `is_active_risk=true` (`war_geopolitics`, `occurred_at`, `평양 순안 일대`)로 정확히 판정함을 확인함. (운영 환경 기본값은 `WAR_ALARM_LLM_ENABLED=false`로 안전하게 유지되며, `scripts/verify_all.py` 시크릿 스캔으로 `AIza` 리터럴 하드코딩을 원천 차단함.)

### 9.2 4대 위험 분야 통합 · 글로벌 무료 공식 피드 및 좌표 확장 (`T14-3` ~ `T14-4`)
- **평가·API·UI 통합 (`T14-3`)**: `RuleEvaluator`에 `AI_NON_RISK_EXCLUDED` / `NON_RISK_EXCLUDED` 가드를 추가하고, `cyber_security`·`finance_macro`·`disease_health` 활성 AI 사건을 최대 `HIGH` 상한까지 하이브리드 승격함. `IncidentListItemResponse`·`IncidentDetailResponse` 모두 `risk_domain`, `theater`, `location_role`, `ai_classification` 4개 필드를 노출하며, 대시보드 상황판(`dashboard.html`)과 상세 감사 카드(`#incident-ai-audit-card`)에서 **"정보 제공 전용 · 투자/종목 추천 아님"** 고지와 AI 판정 사유(`reason_ko`), 영향 분야(`affected_sectors`)를 투명하게 제공함.
- **글로벌 4대 분야 공식 무료 피드 4종 추가 & `tinyproxy` Allowlist 동기화 (`T14-4`)**:
  - `intl-who-news-rss` (`www.who.int`, 질병·보건), `us-cisa-advisories-rss` (`www.cisa.gov`, 사이버 보안), `us-fed-press-rss` (`www.federalreserve.gov`, 금융·거시), `intl-un-peace-security-rss` (`news.un.org`, 글로벌 분쟁·안보) 총 4개 무인증 공식 피드를 추가해 `DEFAULT_OSINT_SOURCES`를 14개(활성 12개 + 폐기 2개)로 확장하고, `deploy/ncp/lb-mon/tinyproxy/allowlist.txt`에 4개 정규식을 1:1 반영함.
- **2계층 글로벌 전략 좌표 가제티어 & 지도 뷰포트 전환**: 기존 `KOREA_THEATER_GAZETTEER`(한반도 WGS84 경계·Wikidata 감사 보존)와 분리된 `GLOBAL_STRATEGIC_GAZETTEER`(해상 초크포인트 6곳 + 글로벌 분쟁·정책 거점 12곳, 총 18곳)를 신설하고, `is_theater_filter_applicable()`에서 글로벌 초크포인트 단독 언급으로 한국 관련 필터가 우회되지 않도록 보호함. 대시보드 `Leaflet` 지도는 `minZoom: 2` 및 **한반도 / 글로벌** 원클릭 전환 버튼을 제공함.

### 9.3 오탐률 개선 실측 (`measure_t14_false_positive_reduction.py`) 및 자동 검증 스택 (`T14-5`)

> 측정 스크립트: [`scripts/measure_t14_false_positive_reduction.py`](../scripts/measure_t14_false_positive_reduction.py) · 결과 JSON: [`scripts/output/t14_false_positive_benchmark.json`](../scripts/output/t14_false_positive_benchmark.json) (오프라인 16건 적대적·4대 분야 벤치마크 + 실수집 `yonhap_northkorea_83.xml` 83건 대조, AI 모드는 `httpx.MockTransport` 기반 오프라인 재현)

| 비교 모드 | 오탐 트랩 지도 노출 (`map_eligible`) | 전체 오탐·오경보율 (지도 또는 비-INFO) | 실제 위기 지도 재현율 (위치 포함) | 4대 분야 비물리 지표 정확도 |
| :--- | :--- | :--- | :--- | :--- |
| **`pre_t14_baseline`** (T14 이전 기준선) | `4/6` (**`66.7%`**) | `5/6` (**`83.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_deterministic`** (T14 규칙 안전망, `LLM OFF`) | `0/6` (**`0.0%`**) | `2/6` (**`33.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_hybrid_gemini`** (T14 규칙 + Gemini AI 오버레이) | **`0/6` (`0.0%`)** | **`0/6` (`0.0%`)** | **`6/6` (`100.0%`)** | **`4/4` (`100.0%`)** |

> ※ **T19 이후 재측정**(`evidence/t14_benchmark_after_t19.txt`): 회고 기사 규칙 보강(`1952년 기록 편지 … 당시 … 상황 회고`류를 결정론적으로 제외)으로 하드스킵 2→3, LLM 호출 14→13이 되었고 `t14_deterministic`의 지도 노출이 `1/6`→`0/6`, 오경보가 `3/6`→`2/6`로 개선되었다. 기준선·결정론 행의 4대 분야 정확도는 재측정 실제값(`3/4`)으로 정정했다. 하이브리드 행은 변동이 없다.

- **오프라인 `yonhap_northkorea_83.xml`(83건 실기사) 대조**: `historical_event` 1건·`non_security_lifestyle` 2건·`digest_article` 3건·`non_event_report` 4건·`location_unknown` 7건·`non_security_type` 61건을 결정론적으로 선별하고 실제 위기 사건 5건만 지도에 유지함.
- **5-Gate 자동 검증 파이프라인 (`scripts/verify_all.py`)**: `ruff` 린트(보안 `S` 규칙 포함), `mypy` 정적 타입 검사, `AIza` 시크릿 리터럴 스캔, `pytest` 전체 비-PG 스위트(Hypothesis 속성 기반 불변량 테스트 5종 포함), `scripts/run_local_mock.py --smoke` 오프라인 E2E 스모크 테스트를 단일 명령으로 자동 실행·기록함.
- **오픈소스·외부 API 라이선스 준수 (`THIRD_PARTY.md`)**: 신규 런타임 Python 패키지 `0개` 추가 원칙을 유지했고, 개발 검증 도구(`ruff`, `mypy`, `hypothesis`) 및 신규 무료 공개 피드 4종·Gemini API 약관 출처를 [`THIRD_PARTY.md`](../THIRD_PARTY.md)에 전수 등재함.

---

## 10. 알려진 한계

- **하루에 걸쳐 보도된 단일 사건의 분할**: 인제스트 링커 시간 창이 2시간이고 병합 기준(동일 제목·엔티티 서명·제목 유사도 ≥ 0.55)이 보수적이라, 하루에 걸쳐 보도된 하나의 사건(예: 울릉도 러시아 군용기 접근)이 여러 사건으로 남을 수 있다(로컬 데이터 dry-run에서 해당 사건군은 병합되지 않음). 사건 삭제를 동반하는 기준 완화는 회귀 위험이 커서 보류했다. 향후 개선: 삭제 없는 '관련 사건 묶음' 표시.
- **AI 이견 트레이드오프**: 공식 출처의 룰 오탐은 LLM이 단독으로 삭제하지 못하게 했다(미탐 방지). 대신 CRITICAL이 아니면 발송을 보류(`dispatch_held=ai_dissent`, 검토 필요)해 오탐 알림을 막는다. CRITICAL만 "AI 이견" 표시와 함께 발송된다.
