# AI Collaboration & Error Analysis Log (`ai-log.md`)

본 문서는 WarAlarm 3단계(IaC · 앱 확장 · 호스트 배포 · CI/PaC) 및 후속 검증 과정에서 **AI 생성 산출물이나 초기 설계에서 실제로 오류/누락이 발생했던 사례**와, 교차 검증·공식 문서 대조·CI 로그 점검을 통해 이를 바로잡은 내역을 기록합니다.

---

## 0. AI 활용 범위와 작업 규칙

### 0.1 역할 분담

| 주체 | 맡은 일 | 맡기지 않은 일 |
| :--- | :--- | :--- |
| **설계·리뷰 세션** (Claude, claude.ai 프로젝트) | 코드 감사와 과제 요건 대조, 지시서(`docs/T18~T26`) 작성, 개발 세션 완료 보고 검토와 병합 판단, NCP 설정 단계 안내, 상태 잠금 검증 스크립트(`scripts/infra/verify_state_lock.sh`) 작성, 에러 메시지 해석 | 실제 키·env 값 열람, push·태그 |
| **개발 세션** (Claude Code) | 지시서 범위 안의 구현·테스트·문서, 통과 게이트 실행, 완료 보고 작성 | 실제 NCP 접속, `terraform apply/destroy`, main 병합·push |
| **사람(본인)** | 요구사항·우선순위 결정, 지시서 승인, diff·게이트 결과 확인 후 병합·push·태그, 키 발급과 env 작성, `terraform plan/apply/destroy`, 브라우저 실화면 확인, 측정 실행 | — |

서비스 안에서 기사 등급을 이중 판정하는 LLM(Gemini)은 제품 기능이므로 이 문서가 아니라 REPORT §9에서 다룬다.

### 0.2 사전 지침 (스펙 → 작업 규칙 → 통과 게이트)

- `wiki/PROJECT_GUIDELINE.md`: 프로젝트 기준 문서. 핵심 원칙은 "사용자의 명시적 승인 없이 기존 코드를 수정·삭제·이동하거나 명령을 실행하지 않는다".
- `wiki/SESSION_HANDOFF.md`, `wiki/DECISIONS.md`: 세션 간 인계와 결정 기록.
- 지시서(`tasks/T04~T13`, `docs/T18~T26`)는 모두 **목적 → 현재 빈틈 → 절대 하지 말 것 → Step별 To-Do → 통과 게이트 → 완료 보고 양식** 순서로 쓴다(REPORT §12.1).

### 0.3 과제의 "지킬 것" 준수 내역

| 규칙 | 실제 운영 |
| :--- | :--- |
| API 키·비밀번호·tfvars를 AI 대화에 입력하지 않기 | NCP 키는 저장소 밖 `~/.waralarm/ncp.env`에 본인이 직접 입력했다. AI가 제시한 스크립트는 값을 화면에 출력하지 않게 작성했다(비밀번호는 `openssl rand`로 만들어 파일에만 기록, `push_env.sh --check-only`는 키 이름만 출력). AI에 보낸 로그는 IP·키를 지운 일부만 보냈고, 증빙 로그는 `mask()`로 IP·`ncp_iam_`·홈 경로·계정을 가렸다. |
| 에이전트형 도구의 자동 실행·자동 승인 끄기 | **부분 준수.** 개발 세션(Claude Code)은 파일 편집과 로컬 명령(테스트 등)을 자동 승인으로 두고, **커밋·push와 중요한 결정만 매번 사람에게 확인받도록** 운영했다. 보완 통제: ① 실제 클라우드에 영향을 주는 명령(NCP 접속, apply/destroy)은 지시서에서 금지하고 사람이 직접 실행 ② main 병합 전에 사람이 diff·게이트 결과·완료 보고를 확인(설계 세션 교차 리뷰 포함) ③ push와 태그는 사람이 직접 실행. |
| 결과물을 본인이 확인하고 설명 | §1 각 사례의 "발견 근거", REPORT §12.2 |

---

## 1. AI 오류 및 교정 사례 (검증 완료 23건)

### 사례 1. KVM `g3` 인스턴스에 RHV 전용 블록 디스크 암호화 플래그 오적용
- **발생 단계**: NCP 3-VM Terraform IaC 작성 (`terraform/main.tf`)
- **AI 오류 내용**:
  - `Checkov` 기본 정책(`CKV_NCP_6: Ensure Server instance is encrypted.`) 경고를 해결하기 위해 KVM(`g3` 스펙 `c2-g3`/`s2-g3`) 기반 `ncloud_server` 3대에 `is_encrypted_base_block_storage_volume = true`를 설정하고 `terraform validate` 통과만을 근거로 정상 구성으로 보고함.
- **발견 근거 및 원인**:
  - NCP `createServerInstances` API 명세 재검토 결과, `is_encrypted_base_block_storage_volume`은 **RHV(Red Hat Virtualization) 서버 이미지 전용**이며 KVM 서버 이미지에 설정할 경우 구문 검증(`terraform validate`)은 통과해도 실제 프로비저닝 API 호출 단계에서 실패할 수 있음.
  - 또한 `ncloud_block_storage` 역시 KVM 볼륨 생성 시 플랫폼 암호화 입력 인자를 지원하지 않음(`encrypted_volume`은 읽기 전용 속성).
- **조치 및 재발 방지**:
  - [terraform/main.tf](terraform/main.tf)의 KVM 서버 3대(`lb_mon`, `web01`, `web02_data`)에서 RHV 전용 옵션을 제거하고 Checkov 예외 사유(`#checkov:skip=CKV_NCP_6`)를 API 제약에 맞게 명시함.
  - [wiki/OPERATIONS.md](wiki/OPERATIONS.md#L231-L250) §6.1~§6.2에 플랫폼 비암호화 제한, 백업 암호화(`*.enc`)와의 책임 구분(대체 불가), 그리고 **저장 데이터(At-Rest) 암호화 필수 여부 결정 전 `terraform apply` 보류** 기준을 명문화함.

### 사례 2. `terraform-provider-ncloud` 최소 버전 하한과 실제 사용 속성 불일치
- **발생 단계**: Terraform Provider 버전 제약 정의 (`terraform/versions.tf`)
- **AI 오류 내용**:
  - [terraform/main.tf](terraform/main.tf)에서 `ncloud_server`의 `base_block_storage_size`와 `base_block_storage_volume_type`을 사용하면서 [terraform/versions.tf](terraform/versions.tf) 최소 버전을 `>= 3.2.0`으로 넓게 허용하고 프로바이더 잠금 파일을 남기지 않음.
- **발견 근거 및 원인**:
  - `terraform-provider-ncloud` 릴리스 노트 대조 결과, `base_block_storage_size`는 `v4.0.6`, `base_block_storage_volume_type`은 `v4.0.7`에서 추가되었음. 따라서 허용 하한(`3.2.x`) 환경에서는 해당 속성이 지원되지 않아 실행 환경 간 드리프트나 초기화 오류가 발생할 수 있음.
- **조치 및 재발 방지**:
  - [terraform/versions.tf](terraform/versions.tf#L11-L15)의 버전을 `>= 4.0.7, < 5.0.0`으로 상향하고, [terraform/.terraform.lock.hcl](terraform/.terraform.lock.hcl)에 `4.0.7` 체크섬을 고정함.

### 사례 3. GitHub Actions CI에서 Checkov 입력 키 오타로 커스텀 PaC 4종 무음 스킵 & Gitleaks 이력 오탐
- **발생 단계**: CI 워크플로우 Push 검증 (`2a700b5`, GitHub Actions Run `43413048729`)
- **AI 오류 내용**:
  1. [.github/workflows/infra-ci.yml](.github/workflows/infra-ci.yml)에서 `bridgecrewio/checkov-action@v12`에 유효한 입력명 `external_checks_dirs`(복수형) 대신 `external_checks_dir`(단수형)를 지정함.
  2. `Gitleaks` 워크플로우(`fetch-depth: 0`)를 추가하기 전 전체 커밋 이력에 대해 Docker `gitleaks detect`를 사전 실행해 보지 않아 Push 직후 CI가 실패함.
- **발견 근거 및 원인**:
  - GitHub Actions Run `43413048729` 실제 로그 확인 결과:
    - `Terraform Validate, TFLint & Checkov PaC` 잡이 `Unexpected input(s) 'external_checks_dir', valid inputs are [..., 'external_checks_dirs', ...]` 경고를 내고 `--external-checks-dir`를 누락한 채 실행되어, 로컬(`Passed checks: 42`)과 달리 **커스텀 정책 4종(`CKV_NCP_WARALARM_1~3`, `CKV2_NCP_WARALARM_1`, 12건)이 전혀 평가되지 않고 `Passed checks: 30`으로 통과 처리**됨.
    - `Gitleaks Secret Detection` 잡이 과거 테스트 커밋의 합성 픽스처 5건(`tests/test_map_api_and_coordinates.py:227,423`의 `dedupe_key` 합성 ID 4건, `tests/test_backup_and_recovery.py:1144`의 로그 마스킹 검증용 64자리 더미 16진수 1건)을 `generic-api-key`로 탐지해 `exit code 1`로 실패함.
- **조치 및 재발 방지**:
  - [.github/workflows/infra-ci.yml](.github/workflows/infra-ci.yml#L48-L53)을 `external_checks_dirs: terraform/policies`로 수정하고, [tests/test_ncp_infra_and_deploy.py](tests/test_ncp_infra_and_deploy.py#L417-L433)에 해당 토큰 회귀 검증을 추가함.
  - 과거 커밋 내용(`git show`)을 대조해 5건 모두 비시크릿 테스트 픽스처임을 확인한 뒤, 정확한 5개 fingerprint만 [.gitleaksignore](.gitleaksignore)에 등록하고 `zricethezav/gitleaks:v8.21.2`로 전체 23개 커밋 스캔 `no leaks found`(exit 0)를 로컬에서 재검증함.

### 사례 4. 사설 VM 컨테이너의 IMDS(`169.254.0.0/16`) 접근 통제 불일치
- **발생 단계**: 호스트 부트스트랩 방화벽 설계 (`deploy/ncp/*/scripts/bootstrap-*.sh`)
- **AI 오류 내용**:
  - 초기 부트스트랩 구성에서 `vm-lb-mon`만 `169.254.0.0/16` 링크-로컬 대역을 차단하고, 사설 VM(`vm-web01`, `vm-web02-data`) 컨테이너에 대해서는 `169.254.169.254:80` 메타데이터 접근을 허용함.
- **발견 근거 및 원인**:
  - 외부 피드 URL 수집/파싱 기능이 있는 앱 컨테이너가 SSRF 등 취약점에 노출될 경우 사설 VM에서 인스턴스 메타데이터(IMDS) 접근 표면이 열려 3대 VM 간 최소 권한 원칙이 일관되지 않음.
- **조치 및 재발 방지**:
  - [bootstrap-web01.sh](deploy/ncp/web01/scripts/bootstrap-web01.sh#L24-L30) 및 `web02-data`/`lb-mon` 부트스트랩 스크립트 모두 `DOCKER-USER` 체인 선두에서 `-d 169.254.0.0/16 -j DROP`을 강제해 컨테이너의 IMDS 직접 접근을 차단함.

### 사례 5. 부하·페일오버 시험 스크립트의 캐시 OFF 기준선 미구현, 캐시 마스킹 및 비재현 태그
- **발생 단계**: Stage 4 대비 `k6` 측정 스크립트 및 `THIRD_PARTY.md` 초안 작성
- **AI 오류 내용**:
  1. `k6_waralarm_loadtest.js`에서 `MODE=baseline`과 `MODE=cache_on`의 요청 경로와 대상 구성이 동일하고 Nginx L1(`nginx.conf`)·Redis L2(`WAR_ALARM_REDIS_CACHE_ENABLED: "true"`)가 모두 켜진 채로 임계치만 다르게 설정함.
  2. `MODE=failover`에서도 5초 Nginx 캐시가 적용된 `/api/v1/map/incidents`를 호출하고 실패 카운터만 집계해 실제 장애 전파·복구 RTO 계산이 불가능했음.
  3. `INSECURE_SKIP_TLS_VERIFY` 기본값을 `true`로 두었고, `THIRD_PARTY.md` 및 Compose에서 `vimagick/tinyproxy:latest`, `k6 (권장 최신 안정판)` 등 비고정 버전을 사용함.
- **발견 근거 및 원인**:
  - 설계 검토를 통해 Nginx L1과 Compose 환경 변수 하드코딩이 그대로인 상태에서 `baseline`·`failover` 측정 시 캐시 히트가 실제 DB 부하와 업스트림 장애를 가린다는 점을 확인함.
- **조치 및 재발 방지**:
  - [nginx.baseline.conf](deploy/ncp/lb-mon/nginx/nginx.baseline.conf)(`proxy_cache off;`, `X-Cache-Status: OFF`) + [lb-mon/docker-compose.yml](deploy/ncp/lb-mon/docker-compose.yml) `NGINX_CONF_PATH` + [web01](deploy/ncp/web01/docker-compose.yml)·[web02-data](deploy/ncp/web02-data/docker-compose.yml) `${WAR_ALARM_REDIS_CACHE_ENABLED:-true}` 토글 + [routes.py](src/war_alarm/api/routes.py) `X-Redis-Cache` 헤더를 추가하고, `MODE=baseline`에서 캐시 누출 시 즉시 실패(`waralarm_baseline_cache_leak_total == 0`)하도록 강제함.
  - `MODE=failover`는 비캐시 엔드포인트(`/api/v1/incidents`, `/health/ready`)만 호출하고 전용 `rto_probe` 시나리오가 장애 감지·복구 안정화 시각과 `waralarm_failover_rto_ms`를 산출하도록 재작성함.
  - TLS 검증 기본값을 활성화(`false`)로 전환하고, `vimagick/tinyproxy@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c`(`tinyproxy 1.11.0`)와 `Grafana k6 v2.4.0`으로 버전을 고정함.

### 사례 6. Nginx L1 응답 재전송에 의한 `X-Redis-Cache` 왜곡, 단일 장애 RTO 0표본 위험, 3-VM 혼합 상태 전환 미흡
- **발생 단계**: Stage 4 부하·페일오버 측정 스크립트(`k6_waralarm_loadtest.js`) 및 실행 절차 설계 검토
- **AI 오류 내용**:
  1. `k6_waralarm_loadtest.js`에서 모든 `/api/v1/map/incidents` 응답의 `X-Redis-Cache` 헤더를 무조건 `waralarm_redis_cache_hit_total`/`miss_total`로 집계해, Nginx L1(`proxy_cache_valid 200 5s`)이 재전송한 오래된 헤더까지 live Redis 히트로 과대 계상할 수 있었음.
  2. `MODE=failover`가 `vm-web01` 1대만 중지할 때 Nginx `proxy_next_upstream`이 `10.30.2.12:8000`으로 무중단 전환해 HTTP 실패가 0건이면 `rtoState.inOutage`가 활성화되지 않아 `waralarm_failover_rto_ms` 표본이 0개가 되고, `FAULT_INJECTED_EPOCH_MS` 자동 캡처·무중단 전환 판정·Prometheus cutover 수집이 빠져 있었음.
  3. 3대 호스트(`vm-lb-mon`, `vm-web01`, `vm-web02-data`)의 `baseline` ↔ `cache_on` 전환이 주석상 개별 명령으로 분리돼 있어 일부 호스트만 전환된 혼합 상태 실행 및 테스트 후 미복구 위험이 있었음.
- **조치 및 재발 방지**:
  - [k6_waralarm_loadtest.js](scripts/loadtest/k6_waralarm_loadtest.js): Nginx L1 재전송(`HIT`/`UPDATING`/`STALE`/`REVALIDATED`)을 `waralarm_nginx_replayed_response_total`로 분리하고 업스트림 직접 도달 응답(`MISS`/`EXPIRED`/`BYPASS`/`OFF`)만 `waralarm_redis_cache_upstream_*`에 집계하도록 수정함. 또한 [docs/REPORT.md](docs/REPORT.md)에서 Redis L2 공식 실측치를 Prometheus `war_alarm_map_cache_requests_total` 기준으로 명시함.
  - `probeFailoverRto()`에 `waralarm_failover_degraded_probes_total` 및 `waralarm_failover_fault_to_stabilize_ms`를 추가하고, [run_ncp_benchmark.sh](scripts/loadtest/run_ncp_benchmark.sh)가 `fault_start_epoch_ms`·`fault_done_epoch_ms`, Prometheus `up{job="waralarm-api"}`·`war_alarm_http_requests_total`·`WarAlarmApiDown` 경보 스냅샷을 `evidence/failover_drill_summary.json`으로 수집하도록 구현함.
  - [run_ncp_benchmark.sh](scripts/loadtest/run_ncp_benchmark.sh)에서 3대 VM 순차 재기동, `docker inspect` 검증, 12회 HTTP 사전 프로브 차단, 및 `EXIT` 트랩 기반 `cache_on` 자동 복원을 일원화하고 [wiki/OPERATIONS.md](wiki/OPERATIONS.md) §6.5에 운영 절차를 문서화함.

### 사례 7. 페일오버 안정화 시각 기준 미전달·혼입 위험, `switch baseline` 롤백 누락, 프로브/Prometheus 스냅샷 범위 불일치
- **발생 단계**: Stage 4 벤치마크 오케스트레이터([run_ncp_benchmark.sh](scripts/loadtest/run_ncp_benchmark.sh)) 및 보고서 정합성 검토
- **AI 오류 내용**:
  1. `k6`가 `FAULT_INJECTED_EPOCH_MS` 인자를 전달받지 못하는 구조인데도 보고서는 `zero_downtime_stabilized`/`fault_to_stabilize_ms` 생성을 전제했고, 정지 명령 완료(`fault_done_epoch_ms`) 전에 시작된 프로브가 안정화 판정에 혼입될 여지가 있었음.
  2. `switch baseline` 명령에는 실패 시 롤백 플래그가 빠져 있어 중간 호스트 전환 실패 시 혼합 상태가 남을 수 있었음.
  3. 외부 단일 URL 12회 프로브만으로 `least_conn` 양쪽 업스트림 검증을 주장했고, 문서에 “동시 재기동”/“원자적 전환” 같은 과장 표현이 포함됐으며, Prometheus 단발 스냅샷(`query`)만 수집해 경보 발화·해제 시각과 구간별 인스턴스 요청 증가량·RPS를 산출하지 못했음.
- **조치 및 재발 방지**:
  - [k6_waralarm_loadtest.js](scripts/loadtest/k6_waralarm_loadtest.js)가 매 프로브 시작 시각(`probe_start_epoch_ms`)을 포함해 `[FAILOVER_PROBE]`를 기록하도록 바꾸고(`FAULT_STOPPED_EPOCH_MS` 수동 전달 시에도 `probeStartMs >= FAULT_STOPPED_EPOCH_MS`만 허용), [run_ncp_benchmark.sh](scripts/loadtest/run_ncp_benchmark.sh)가 `docker stop` 완료 직후 `fault_done_epoch_ms` 이후에 시작된 프로브만으로 `zero_downtime_stabilized`·`fault_done_to_stabilize_ms`를 계산하도록 정합성을 맞춤.
  - `switch baseline`에 `ROLLBACK_CACHE_ON_FAIL`을 적용해 실패 시 `cache_on`으로 자동 롤백하도록 수정함(`KEEP_BASELINE=true`라도 비정상 종료 시 롤백).
  - `verify_container_state()`에 `vm-lb-mon` → `10.30.2.11:8000` / `10.30.2.12:8000` 직접 HTTP `X-Redis-Cache` 검사를 추가하고, [docs/REPORT.md](docs/REPORT.md)·[wiki/OPERATIONS.md](wiki/OPERATIONS.md) 표현을 “순차 전환 후 시험 전 혼합 상태 차단” 및 “종단 Nginx 응답 검증”으로 수정함.
  - Prometheus 수집에 장애 유지 중 주기 폴링(`prom_failover_poll_timeline.jsonl`), `query_range`(`step=5s`: `up`, `rate(war_alarm_http_requests_total[30s])`, `ALERTS`), 및 구간별(`before→during`, `during→after`) 인스턴스 요청 증분·평균 RPS 계산을 추가함.

### 사례 8. 페일오버 실패 요청 구간·건수 불일치, 안정화 완료 시각 미저장, Prom 5초 정밀도 오인, `switch cache_on` 실패 처리 누락
- **발생 단계**: Stage 4 벤치마크(`k6_waralarm_loadtest.js`, `run_ncp_benchmark.sh`) 2차 설계 정밀 검토
- **AI 오류 내용**:
  1. `run_ncp_benchmark.sh`의 페일오버 판정이 장애 구간만이 아닌 전체 `k6` 실행 총 실패 수(`waralarm_failover_failed_requests_total`)를 사용해 장애 주입 전 일시 오류까지 장애 중단으로 분류할 수 있었고, `probeFailoverRto()`는 2개 HTTP 요청이 모두 실패해도 카운터를 `1`만 증가시켰음.
  2. `fault_done_to_stabilize_ms`가 5회 연속 성공 완료 시각이 아닌 첫 성공 프로브 시작 시각을 저장했고, `post_stop_degraded` 필터는 `fault_done`이 아닌 `fault_start` 이후를 사용해 정지 중 지연 프로브까지 포함했음.
  3. Prometheus `query_range` `step=5s` 결과를 근거로 5초 단위 시각 정확도를 전제했으나 실제 [prometheus.yml](deploy/ncp/lb-mon/prometheus/prometheus.yml#L1-L3)의 `scrape_interval`·`evaluation_interval`은 `15s`였음.
  4. `apply_cache_mode` 자동 롤백/실패 처리가 `baseline` 전환에만 적용되어 `switch cache_on` 중간 실패 시 혼합 상태 진단이나 복구 안내 없이 종료됐음.
- **조치 및 재발 방지**:
  - [k6_waralarm_loadtest.js](scripts/loadtest/k6_waralarm_loadtest.js): 양 시나리오에서 HTTP 요청(`status !== 200`)마다 개별 실패 카운트 및 `[FAILOVER_HTTP_FAILURE]` 로그를 남기고, `waralarm_failover_fault_to_first_ok_ms`와 `waralarm_failover_fault_to_stabilized_confirmed_ms`를 분리함.
  - [run_ncp_benchmark.sh](scripts/loadtest/run_ncp_benchmark.sh): (1) 장애 주입 시작(`fault_start_epoch_ms`) 전·후 HTTP 실패를 분리해 `zero_downtime_transition` 판정과 `post_stop_stabilization`을 별도 결과로 분리, (2) `fault_done_to_first_ok_ms`와 `fault_done_to_stabilized_confirmed_ms`를 모두 산출하고 `post_stop_degraded_probe_count`는 엄격히 `>= fault_done_epoch_ms`만 집계(`during_stop` 분리), (3) `prometheus.measurement_resolution` 및 [docs/REPORT.md](docs/REPORT.md)·[wiki/OPERATIONS.md](wiki/OPERATIONS.md)에 `15s` 스크레이프·평가 기준 `0~15초` 오차 범위를 명시, (4) `switch cache_on` 실패 시 `report_cluster_state_diagnostic()`으로 3대 VM 실상태 점검(`cluster_state_diagnostic.json`)·수동 복구 명령을 즉시 안내(opt-in `ROLLBACK_CACHE_ON_TO_BASELINE=true` 양방향 롤백도 지원)하도록 보완함.

### 사례 9. Compose 백업 `PGSSLMODE=require` 강제, `pg_restore` `proc.stdin` 닫힘 `ValueError`, 드릴 DB명 접두사 불일치
- **발생 단계**: 로컬 독립 2-PG16(`15432`/`15433`) 교차 백업·복구 실드릴 실행 및 미커밋 최종 점검
- **AI 오류 내용**:
  1. [dumper.py](src/war_alarm/backup/dumper.py)와 [restorer.py](src/war_alarm/backup/restorer.py)가 루프백 외 모든 호스트에 `PGSSLMODE=require`를 강제하고 URL `?sslmode=` 쿼리를 무시해 SSL 미사용 Compose 서비스명(`db`, `postgres`, `waralarm_drill_pg_primary`) 대상 `pg_dump`/`pg_restore`가 실패했음.
  2. `restorer.py`가 `proc.stdin.close()` 직후 `proc.communicate()`를 호출해 파이프 표준입력 스트리밍 복원 시 `ValueError: flush of closed file`가 발생했음(단위 테스트는 `custom_executor`로 우회되어 미탐지).
  3. [docker-compose.yml](docker-compose.yml)과 [deploy/.env.example](deploy/.env.example)의 드릴 DB명이 `/war_alarm_drill`로 남아 있어 `assert_safe_restore_target()`의 `war_alarm_drill_` 접두사 강제 규칙과 어긋났음.
  4. 문서 점검 시 `ai-log.md`의 합성 키 리터럴 예시가 working-tree `gitleaks dir`에서 탐지될 수 있었고, `wiki/TASKS.md`의 `F-04`가 이미 수정된 `deploy/.env.example`을 반영하지 못해 `PROPOSED`로 남아 있었음.
- **조치 및 재발 방지**:
  - `resolve_pg_sslmode()` 공용 헬퍼를 도입해 명시 `?sslmode=` 우선·루프백/단일 라벨 Compose 호스트는 `"prefer"`·점(`.`) 포함 외부 호스트/IP는 `"require"`를 기본 적용하고, `proc.stdin.close()` 직후 `proc.stdin = None` 설정 및 실제 `Popen` 파이프 회귀 테스트([test_local_runtime_completeness.py](tests/test_local_runtime_completeness.py))를 추가함.
  - Compose/예시 env의 드릴 DB명을 `war_alarm_drill_test`로 통일하고 `wiki/TASKS.md` `F-04`를 `DONE`으로 동기화했으며, `ai-log.md` 합성 키 문자열을 설명 문장으로 치환해 working-tree Gitleaks 위반을 제거함.

### 사례 10. `pg_restore` 비정상 종료 경고 무분별 통과, PG 17↔16 클라이언트 불일치, 단문자 비밀번호 조기 마스킹으로 인한 stderr 파싱 훼손
- **발생 단계**: 푸시 전 코드 검토 및 `validate_pg_restore_exit()` 단위/실드릴 재검증
- **AI 오류 내용**:
  1. [restorer.py](src/war_alarm/backup/restorer.py)가 `pg_restore`의 `proc.returncode != 0`을 모두 `logger.warning`으로 넘기고 계속 진행해, 실제 복원 오류(권한 거부·테이블 누락·아카이브 손상·비정상 종료 코드 2 등)까지 카탈로그 상태에 따라 성공으로 오인할 수 있었음.
  2. [Dockerfile](Dockerfile)이 Debian `trixie` 기본 `postgresql-client`(PG 17.12)를 설치해 `postgres:16-alpine` 서버 대비 매 복원마다 `SET transaction_timeout = 0;` `exit code 1`을 유발했음.
  3. `validate_pg_restore_exit()` 초안에서 `stderr`를 먼저 `sanitize_error_message(..., extra_secrets=[password])`로 치환한 뒤 파싱해, 한 글자 테스트 비밀번호가 `pg_restore:`의 첫 글자를 마스킹하며 오류 분류를 훼손하는 버그가 단위 테스트에서 포착됨.
- **조치 및 재발 방지**:
  - [Dockerfile](Dockerfile)에 서명된 PGDG `postgresql-client-16`(`16.16`)을 고정해 `postgres:16-alpine`과 메이저 버전을 일치시켜 정상 복원 시 `exit code 0`(경고 0건)을 달성함.
  - [restorer.py](src/war_alarm/backup/restorer.py)에 `validate_pg_restore_exit()`를 추가해 **원시 stderr 기준으로 줄 단위 파싱**한 뒤 허용 목록(`pg17_transaction_timeout_guc` 단일 GUC 경고 및 정확한 `errors ignored on restore` 건수 일치) 외 모든 비정상 종료·혼합 오류·누락 요약을 `DrillVerificationFailedError`로 Fail-closed 차단(예외·로그 출력 시에만 비밀번호 마스킹 적용)하고 [test_local_runtime_completeness.py](tests/test_local_runtime_completeness.py)에 회귀 테스트 2건을 추가함.

### 사례 11. 후속 `mentioned` 기사 연결 시 기존 지도 적격 사건 강등 및 AI 미검증 위치의 배경 지명 오승격
- **발생 단계**: `T14-1` 위치 역할(`location_role`) 게이트 구현 및 `T14-2` Gemini 오버레이 코드 검토
- **AI 오류 내용**:
  1. [repositories.py](src/war_alarm/db/repositories.py) `link_record_to_incident()`가 이미 `map_eligible=True`인 기존 사건에 후속 `location_role="mentioned"` 기사(예: 외신 서울 발신 반응 기사)가 연결될 때, 기존 연결 레코드들의 위치 근거를 합산하지 않고 새 후보의 `mentioned` 역할로 `evaluate_map_eligibility()`를 재계산해 기존 적격 사건을 지도에서 탈락시킬 수 있었음.
  2. [overlay.py](src/war_alarm/pipeline/classifier/overlay.py) `apply_ai_classification()`가 AI가 `location_role="occurred_at"`과 함께 미등록 지명(`event_location`)을 제안해 Gazetteer 검증에 실패한 경우에도 후보의 기존 지역(예: 배경 언급 `서울`)을 비우지 않고 유지해 그대로 지도 적격성 게이트를 통과할 수 있었음.
- **발견 근거 및 원인**:
  - 클러스터링([clustering.py](src/war_alarm/pipeline/clustering.py))은 멤버 전체의 `location_role`을 집계하고 있었으나 DB 연결 경로는 단일 후보만 평가했고, 오버레이 경로는 후보 자체의 `location_role`이 활성 역할(`occurred_at`/`targeted`/`affected`)인지 확인하지 않고 `candidate.primary_region`을 폴백으로 보존했음.
- **조치 및 재발 방지**:
  - `link_record_to_incident()`가 연결된 `SourceRecord.normalized_payload`들의 `location_role`을 집계하고 기존 `map_eligible` 사건이 후행 `mentioned`/`none` 후보 때문에 강등되지 않도록 보완함.
  - `apply_ai_classification()`에서 `candidate` 자체가 활성 위치 역할을 갖지 않을 때 AI `event_location`이 Gazetteer 검증에 실패하면 `primary_region=None`, `location_role="none"`으로 초기화하도록 강제하고, [tests/test_false_positive_safety_net.py](tests/test_false_positive_safety_net.py) 및 [tests/test_property_based_invariants.py](tests/test_property_based_invariants.py)에 Hypothesis 속성 기반 회귀 테스트를 추가함.

### 사례 12. `recalculate-map --use-llm` 단일 판정 일괄 덮어쓰기 및 목록 응답 스키마 필드 누락
- **발생 단계**: `T14-3` 4대 분야 통합·CLI 백필 구현 검토
- **AI 오류 내용**:
  1. [repositories.py](src/war_alarm/db/repositories.py) `recalculate_map_eligibility(classifier_chain=...)`가 사건 대표 제목으로 만든 단일 `final_cand`의 `ai_classification`, `risk_domain`, `location_role`, `map_eligible` 값을 연결된 모든 `SourceRecord.normalized_payload`에 동일하게 덮어써 원문별 분류·위치 근거를 소실시킬 수 있었음([engine/service.py](src/war_alarm/engine/service.py)는 평가 시 각 레코드 payload를 개별 참조함).
  2. [api/schemas/incidents.py](src/war_alarm/api/schemas/incidents.py) `IncidentListItemResponse`에 `risk_domain`, `theater`만 정의되어 저장소가 반환한 `location_role`, `ai_classification`이 목록 API JSON 직렬화에서 누락되었고, CLI `--use-llm` 기본 드라이런이 DB 롤백에도 불구하고 외부 Gemini 호출·로컬 캐시 기록은 수행함을 안내하지 않았음.
- **발견 근거 및 원인**:
  - 사건 단위 대표 판정과 원문 기사 단위 증거 모델(`Incident` 1:N `SourceRecord`)의 경계 미분리 및 상세·목록 Pydantic 스키마 비대칭 확인.
- **조치 및 재발 방지**:
  - `recalculate_map_eligibility()`가 연결된 각 `SourceRecord`를 개별 ID 기준으로 분류·갱신한 뒤 활성 위치 역할을 우선해 사건 적격성을 집계하고(연결 레코드가 없는 고아 사건만 별도 ID 공간으로 분류), `IncidentListItemResponse`에 `location_role`·`ai_classification`을 추가했으며, [cli.py](src/war_alarm/cli.py) 도움말·드라이런 출력에 외부 호출/캐시 유지 안내를 명시하고 [tests/test_t14_3_domain_evaluator_and_ui.py](tests/test_t14_3_domain_evaluator_and_ui.py)에 다중 레코드 회귀 테스트를 추가함.

### 사례 13. 정적 검증(`ruff`·`mypy`) 도입 중 잠재 런타임 오류 발견 및 글로벌 거점 지명 오탐 차단
- **발생 단계**: `T14-2` 자동 검증 스택 구축 및 `T14-4` 글로벌 4대 분야 피드·좌표 확장
- **AI 오류 내용**:
  1. 기존 코드베이스에 정적 린트·타입 검사가 없어 [engine/linker.py](src/war_alarm/engine/linker.py#L171)의 미정의 지역변수 `inc_last` 참조, [watchdog.py](src/war_alarm/monitoring/watchdog.py)·[notifier/worker.py](src/war_alarm/notifier/worker.py)의 `Any` 임포트 누락, [session.py](src/war_alarm/db/session.py) `create_session_factory(str)` 시그니처 불일치가 잠복해 있었음.
  2. 글로벌 전략 거점 18곳(`베이징`, `도쿄`, `워싱턴 D.C.`, `프랑크푸르트`, `제네바` 등)을 결정론적 텍스트 매처 `_RECOGNIZED_REGIONS`와 `KOREA_THEATER_GAZETTEER`에 직접 추가할 경우 한국어 외교 기사(`(베이징=연합뉴스)`)·ECB 회의 기사 등에서 대량 지역 오탐과 기존 한반도 Wikidata 감사 범위 훼손이 발생할 위험이 있었음.
- **발견 근거 및 원인**:
  - `ruff==0.17.6`·`mypy==1.20.2` 도입 실행 결과 `F821`/`mypy` 오류로 잠재 버그가 즉시 탐지되었고, `tests/test_gazetteer_normalization.py`의 한반도 좌표 경계·Wikidata `PASS` 불변량 점검으로 글로벌 지명 분리의 필요성을 사전에 확인함.
- **조치 및 재발 방지**:
  - 잠복 런타임·타입 버그 4건을 즉시 교정하고 [scripts/verify_all.py](scripts/verify_all.py) 및 [.github/workflows/infra-ci.yml](.github/workflows/infra-ci.yml)에 `ruff` + `mypy` + `pytest`/`Hypothesis` + `secret-scan` 5단계 자동 게이트를 상시 통합함.
  - [coordinates.py](src/war_alarm/domain/coordinates.py)에 `GLOBAL_STRATEGIC_GAZETTEER`를 별도 분리하고, 결정론적 텍스트 추출([normalizer.py](src/war_alarm/pipeline/normalizer.py))은 모호성 없는 해상 초크포인트 6곳(Tier 2)만 매칭하며 12개 글로벌 수도·허브는 AI `event_location` 역검증 전용으로 제한하고 [engine/rules.py](src/war_alarm/engine/rules.py)에서 글로벌 지명이 한국 전구 필터를 우회하지 못하도록 차단함.

### 사례 14. 보안 헤더 강화(`Referrer-Policy: no-referrer`)가 외부 지도 타일 정책 위반을 일으킨 사례
- **발생 단계**: 보안 헤더 미들웨어 도입 후 `T21` 크로스 브라우저 점검 (측정 동결 태그 `measure-freeze-2026-11` 이후)
- **AI 오류 내용**: [app.py](src/war_alarm/api/app.py) 보안 헤더 미들웨어가 모든 응답에 `Referrer-Policy: no-referrer`를 넣어 브라우저가 `tile.openstreetmap.org`에 Referer 없이 타일을 요청했고, OSM 타일 사용 정책(웹 앱은 Referer 필수) 위반으로 강력 새로고침 직후 모든 타일이 403 "Access blocked" 이미지로 바뀜. 같은 헤더가 들어 있는 동결 태그를 배포하면 시연 화면의 지도가 깨질 상태였음.
- **발견 근거 및 원인**:
  - 크롬 강력 새로고침(Cmd+Shift+R)에서만 재현되고 사파리는 오래된 타일 캐시 덕에 정상으로 보여 "브라우저별 CSS 차이"로 오진했음(캐시 버스터가 낡은 점도 겹쳐 "옛 CSS 캐시" 가설이 먼저 제기됨). 개인정보 최소화 헤더라는 일반 원칙이 외부 서비스의 이용 정책 요구와 충돌하는지 검토하지 않았음.
- **조치 및 재발 방지**:
  - `Referrer-Policy`를 `strict-origin-when-cross-origin`으로 조정(외부에는 origin만 전송)하고 Leaflet `tileLayer`에 `referrerPolicy` 옵션을 이중 지정했으며, 타일 URL·attribution을 설정값으로 분리하고 CSP `img-src`를 설정된 타일 호스트로 자동 구성함. [tests/test_t21_osm_referrer_hotfix.py](tests/test_t21_osm_referrer_hotfix.py)가 헤더 값, 템플릿 정적 검사, CSP 구성을 고정함. 교훈: 보안 헤더를 바꿀 때는 외부 의존 자원(타일·CDN)의 이용 조건을 함께 점검해야 함.

### 사례 15. `terraform console` 세션이 상태 잠금을 유지한다는 가정 — 실제로는 `.tflock`을 잡지 않음
- **발생 단계**: `T23` Step 1 (`Task N1-b` NCP Object Storage 원격 상태 잠금 실환경 검증)
- **AI 오류 내용**: `wiki/OPERATIONS.md` §6.3 초안이 "터미널 1에서 `terraform console`을 띄워 둔 채 터미널 2에서 `terraform plan`을 실행하면 `Error acquiring the state lock`으로 차단된다"는 절차를 제시했음. 버킷·자격 증명이 준비되기 전에 문서만으로 작성한 절차였고, `console`이 세션 동안 상태 잠금을 유지한다는 점을 실행으로 확인하지 않았음.
- **발견 근거 및 원인**:
  - 실제 버킷에서 검증을 진행하자 `console` 방식은 잠금을 잡지 않아 `.tflock` 생성도, 동시 `plan` 차단도 확인할 수 없었음. 읽기 위주의 세션 명령이 잠금을 오래 쥔다는 추측을 공식 동작으로 검증하지 않은 것이 원인이며, "충돌 차단 확인" 절차가 잘못된 대상(잠금을 잡지 않는 명령)에 의존한 셈이어서 이대로 두면 잠금 미동작을 "정상"으로 오인할 수 있었음.
- **조치 및 재발 방지**:
  - 잠금을 확실히 쥐는 `terraform apply`를 승인 프롬프트(`Enter a value:`)에서 대기시키는 방식으로 교체하고, 조건부 쓰기(412) → `.tflock` 생성 → 동시 `plan` 차단 → 해제 후 삭제·`plan` 복구까지 6개 항목을 [`scripts/infra/verify_state_lock.sh`](scripts/infra/verify_state_lock.sh)로 자동 판정·로그화함(2026-11-26, 6개 항목 PASS, [`evidence/infra/state_lock_20261126_235806.log`](evidence/infra/state_lock_20261126_235806.log)). OPERATIONS §6.3에는 `console`이 검증 수단이 아님을 경고로 명시함. 교훈: 실환경에서 돌려 보지 않은 "차단 확인" 절차는, 양성 결과(잠금 확인)와 음성 결과(차단 확인)를 모두 로그로 남기는 검증으로 대체해야 함.

### 사례 16. `expect` 스크립트의 대괄호 문법 오류로 `apply`가 비정상 종료되어 `.tflock`이 남음 → `force-unlock` 복구 후 재검증
- **발생 단계**: `T23` Step 1 (사례 15 이후 `verify_state_lock.sh` 첫 실행, `evidence/infra/state_lock_20261126_235543.log`)
- **AI 오류 내용**: AI가 작성한 검증 스크립트의 `expect`(Tcl) 블록에서 `puts "\n== [2] LOCK_LIST_WHILE_HELD_BEGIN..."`처럼 구분용 라벨에 대괄호를 사용했음. Tcl은 큰따옴표 문자열 안의 `[2]`를 명령 치환으로 해석하므로 `invalid command name "2"` 오류로 스크립트가 중단되었고, `apply` 프롬프트에 `no`를 보내기 전에 `expect`가 종료되어 `terraform apply`가 정상 해제 없이 끝나며 `.tflock`이 버킷에 남음.
- **발견 근거 및 원인**:
  - 로그에 `Enter a value: invalid command name "2"`가 찍혔고, 해제 후 점검에서 `terraform.tfstate.tflock`(249 B)이 남아 있었으며 이어진 `terraform plan`이 `Error acquiring the state lock`(412, `OperationTypeApply`)과 함께 로그에 표시된 `Lock ID`를 출력함. 쉘 `echo`의 `[1]`·`[4]` 라벨은 대괄호가 그대로 출력되어 문제가 없었으나 Tcl에서는 명령 치환이 되는 차이가 있었고, 잠금을 쥔 채 실행되는 스크립트에 "어떤 오류에도 프롬프트에는 `no`로 응답"하는 경로가 없었음.
- **조치 및 재발 방지**:
  - 로그의 `Lock Info`(`ID`, `Who`, `Created`)가 직전 시험의 것임을 확인한 뒤 `terraform -chdir=terraform force-unlock <LOCK_ID>`로 고아 잠금을 해제하고 `.tflock` 삭제를 확인했음.
  - 스크립트의 라벨을 `(2)`·`(3)` 형태로 바꾸고, 잠금 중 점검(`aws s3 ls`, `plan`)을 `catch`로 감싸 점검이 실패해도 항상 `no`를 응답하도록 수정한 뒤 재실행해 6개 항목 PASS를 확인함(`state_lock_20261126_235806.log`). 스크립트는 `.tflock`이 남으면 `force-unlock` 안내를 출력하며, 절차는 OPERATIONS §6.3 6단계·§6.3.1에 기록함. 교훈: 잠금이나 자원을 점유하는 자동화 스크립트는 해제 경로를 최우선으로 설계·시험하고, `force-unlock`은 잠금 출처를 확인한 뒤에만 사용해야 함.

### 사례 17. 정정 보도 연결이 "같은 지역 + 같은 유형"만 보고 무관한 사건 9건에 정정 배지를 붙임 (#4216 오탐)
- **발생 단계**: `T19` Step 4(정정 연결) 설계 → `T24`(2026-11-27) 재점검. 증상은 선거법 기사 #4216이 "경보 문자 정정 있음"으로 표시된 것.
- **AI 오류 내용**: ① `find_correction_target_incidents`가 정정 보도의 대상을 "같은 정규 지역 + 관련 유형 + 48시간 이내"로만 고르고 **내용 연관을 보지 않았다**. ② 행안부의 "재난문자 오발송 **방지** 교육" 기사 2건(정정이 아니라 후속 조치)이 `오발송` + `재난문자`만으로 정정으로 분류됐다. 두 가지가 겹쳐 같은 지역(경북)의 무관한 사건 9건(도로 터널 화재, 사망 사고, 여행 소식 등)이 "정정 보도 있음"이 되었고, 종류가 비어 있는 레거시 값은 `incident_denial`(알림 억제·마커 흐림)로 취급된다.
- **발견 근거 및 원인**:
  - T22 리뷰 중 `recheck-corrections` dry-run에서 #4216이 `alert_misfire`로 재라벨되는 것을 보고, 처음에는 정규식의 일반 표현 `문자 발송`이 선거 문자를 경보로 오인한 것으로 가정했다. **가정이 틀렸다**: 선거 기사 제목은 정정 판정에서 `False`였고, 실제 원인은 `incident_sources`의 `correction_of_incident` 행(2건)과 link_reason JSON(제목 유사도 0.02~0.08, 지역 점수만 0.7)이었다. 같은 날 07:33 일괄 처리로 9건이 한꺼번에 표시된 것도 같은 원인이다.
  - 근거 파일: `evidence/t24/recheck_before.txt`, `recheck_after.txt`, `stale_flags_real_db.txt`.
- **조치 및 재발 방지**:
  - 정정 판정: 일반 표현 `문자 발송`을 경보 문맥에서 제거, 선거·광고 등 비경보 문맥과 "방지·교육" 후속 조치 헤드라인을 제외(`tests/test_t24_correction_false_positives.py`).
  - 대상 연결: 경보 문자 정정은 헤드라인·요약이 경보 채널을 언급하는 사건에만 연결.
  - **남은 일(사람이 결정)**: 실DB에 이미 붙은 9건의 정정 표시는 이 수정으로 지워지지 않는다(정리 SQL 제안은 `stale_flags_real_db.txt`). 인제스트 링커가 제목 유사도 0.02인 기사를 지역 점수만으로 병합한 것(#4216에 무관한 기사가 섞임)은 별도 결함으로 남아 있다.

### 사례 18. 지도 API 테스트의 `<50 ms` 벽시계 단언이 공유 CI 러너에서 간헐 실패
- **발생 단계**: `T19-b` 병합 직후 첫 원격 CI (GitHub Actions Run `45645648307`, 커밋 `170e8b5`, 2026-11-25).
- **AI 오류 내용**: 2026-11-08 `B''` 단계(커밋 `98297e1`, `Co-Authored-By: Claude Opus 5`)에서 AI가 `test_get_map_incidents_api_schema_and_latency`에 응답 시간 `< 50 ms`를 **단언문**으로 넣었다. 지연 목표는 전용 장비의 반복 측정 지표이지 공유 러너·SQLite·콜드 첫 요청에서 1회 잰 값으로 판정할 수 없는데, 스키마 검증과 시간 검증이 한 테스트에 묶여 있어 시간이 늦으면 스키마 회귀도 함께 가려졌다.
- **발견 근거 및 원인**:
  - `gh run view 45645648307 --log-failed`: `1 failed, 613 passed, 48 skipped`, `AssertionError: Expected <50ms response time, got 168.33ms`(`tests/test_map_api_and_coordinates.py:469`). 나머지 613건은 통과했고, 같은 테스트는 직전 CI Run `45377930371`에서 통과했다. 원인은 코드 결함이 아니라 **환경에 따라 달라지는 값을 단언한 테스트 설계**이다.
- **조치 및 재발 방지**:
  - 커밋 `6dc8e1b`: 스키마 테스트(`..._schema`, 시간 단언 없음)와 지연 테스트(`..._latency_p95`)로 분리. 지연은 워밍업 1회를 제외한 20회의 p95를 측정하고 `WAR_ALARM_LATENCY_ASSERT=1`일 때만 `< 50 ms`를 단언한다(의도는 docstring에 기록). 이후 Run `46554948018`(`abeba30`) 전 Job 통과.
  - 교훈: 지연·처리량 목표는 단위 테스트의 단언이 아니라 k6 같은 별도 측정(REPORT §5)으로 검증하고, CI에는 시간 의존 단언을 넣지 않는다.

### 사례 19. 배포용 env 생성 스크립트가 DB 사용자를 `waralarm`으로 지정 — 코드는 `war_alarm`을 하드코딩
- **발생 단계**: `T25` 배포 전 env 준비 → `T26` 병합 리뷰(2026-12-01)에서 발견.
- **AI 오류 내용**: 설계 세션이 `~/.waralarm/env/web01.env`·`web02.env` 생성 스크립트를 제시하면서 DB 사용자를 `waralarm`으로 정했다(`POSTGRES_USER`와 `DATABASE_URL` 2개). 그러나 복구 드릴의 권한 검사(`src/war_alarm/backup/restorer.py` 184~206행)는 `has_table_privilege('war_alarm', ...)`로 역할 이름을 하드코딩하고 있다. 그대로 배포했다면 복구 드릴이 권한 검사에서 실패해 RTO 측정이 막혔을 것이다. `push_env.sh --check-only`는 키가 있는지만 보므로 이 불일치를 잡지 못했다.
- **발견 근거 및 원인**: T26 완료 보고의 "드릴 사용자는 `war_alarm`이어야 한다"는 문장을 보고 restorer.py를 직접 열어 확인한 뒤, 앞서 제시한 env 생성 스크립트와 대조했다. 원인은 스크립트를 쓸 때 코드의 역할 이름을 확인하지 않고 서비스 이름에서 사용자명을 지어낸 것이다.
- **조치 및 재발 방지**:
  - DB 인스턴스를 만들기 전이어서 env의 사용자명을 `war_alarm`으로 일괄 치환(값을 출력하지 않는 `sed`)하고, 드릴 키 3종(`DRILL_POSTGRES_PASSWORD`, `WAR_ALARM_RESTORE_DRILL_DATABASE_URL`, `WAR_ALARM_RESTORE_DRILL_ADMIN_URL`)을 추가한 뒤 `push_env.sh --check-only`로 다시 확인했다.
  - **남은 일**: 하드코딩된 역할 이름을 설정값으로 빼거나, env 검증에 DB 사용자명 검사를 추가한다(미구현).

### 사례 20. T26 배포 설정이 배포 태그 `release-2026-12-rc2`에 포함되지 않음
- **발생 단계**: `T26`(백업 SFTP 키 자동화·복구 드릴 DB·`measure.sh`) 병합 리뷰, 2026-12-01.
- **AI 오류 내용**: 설계 세션의 1차 검토는 "`src/` 변경 없음 → 배포 태그 rc2 유지"로 판단했다. 그러나 런북 §4는 `git checkout release-2026-12-rc2`부터 시작하고, `ship_image.sh`는 HEAD가 태그와 정확히 같아야 실행된다. 따라서 T26이 바꾼 `deploy/` 설정(lb sshd `AuthorizedKeysFile`, bootstrap 키 디렉터리, web02 `db-drill` 서비스)과 `measure.sh`·`setup_backup_sftp.sh`가 배포에 반영되지 않는다. 그대로 갔다면 배포 당일 백업 SFTP와 복구 드릴이 실패했을 것이다.
- **발견 근거 및 원인**: 병합 직전 `git diff --stat 803dd7a <branch> -- deploy/ scripts/deploy/`(10 files, +716)와 런북·`ship_image.sh`의 태그 조건(`git describe --exact-match`)을 대조해 발견했다. 원인은 "배포 대상 = 애플리케이션 코드"로만 보고, 태그에 함께 묶이는 배포 설정과 스크립트를 놓친 것이다.
- **조치 및 재발 방지**:
  - main 병합(`a662414`) 후 참조를 rc3로 바꾼 커밋 `82f2bc9`에 `release-2026-12-rc3` 태그를 붙이고, 태그 직후 REPORT §3에 해시를 기록했다(`43c463e`). `src/` 변경은 없어 이미지 내용은 rc2와 같다.
  - 교훈: `deploy/`·`scripts/deploy/`를 바꾸는 지시서에는 통과 게이트로 "배포 태그 재발행 필요 여부"를 넣는다.

---

### 사례 21. `go.sh preflight`가 `lb.env`의 `ADMIN_SSH_CIDR`를 검사하지 않음
- **발생 단계**: NCP 실배포 당일(2026-12-06), `go.sh app` 중 lb 부트스트랩 직후.
- **AI 오류 내용**: 설계 세션이 만든 `go.sh preflight`의 IP 단계는 `terraform.tfvars`의 `admin_ssh_cidr`와 `lb.env`의 `LOADTEST_CIDR`만 이 PC의 IP와 대조했다. 그런데 UFW 22번 규칙과 `admin_allow.conf`를 만드는 값은 `lb.env`의 `ADMIN_SSH_CIDR`이다. 이 값이 `.env.example`의 예시값(`203.0.113.10/32`)으로 남아 있었고, preflight는 통과했다.
- **발견 근거 및 원인**: 부트스트랩 직후 lb SSH가 끊겨 NCP 콘솔로 UFW를 확인하고 발견했다(리포트 캡처 7). 원인은 "Terraform 변수 = 운영자 CIDR"로만 보고, 같은 의미의 값이 env 파일에 한 번 더 있는 것을 놓친 것이다.
- **조치 및 재발 방지**: 당일은 콘솔에서 규칙을 추가해 복구했다. 2026-12-11에 preflight가 `lb.env` `ADMIN_SSH_CIDR`도 대조하도록 고치고 회귀 테스트(`test_preflight_ip_check_catches_example_admin_ssh_cidr_in_lb_env`)를 추가했다. 전후: `evidence/ci/scenario_fixes_20261211.txt` (3).

### 사례 22. 지표 경로 라벨이 하위 라우터 기준 상대 경로로 기록됨
- **발생 단계**: T27 Grafana 대시보드 프로비저닝 → NCP 실배포 당일 확인(2026-12-06).
- **AI 오류 내용**: Prometheus 미들웨어가 `scope["route"].path`를 라벨로 썼는데, FastAPI가 하위 라우터를 중첩 포함해 이 값이 접두사 없는 상대 경로였다(`/api/v1/incidents` → `""` → `unmatched`, `/api/v1/map/incidents` → `/incidents`). AI가 만든 Grafana SLO 패널은 `path="/api/v1/..."`로 조회해 배포 당일 "No data"였다(리포트 캡처 9). 로컬 테스트는 라벨 값 자체를 검사하지 않아 통과했다.
- **발견 근거 및 원인**: 배포 당일 Grafana 화면과 `prom_*_http_requests.json`의 `path` 라벨 목록을 대조해 발견, 2026-12-11 로컬 PG에서 `/metrics` 출력으로 재현했다. 원인은 프레임워크 동작을 확인하지 않고 "route.path = 전체 경로"로 가정한 것이다.
- **조치 및 재발 방지**: `metrics_path_label()`로 전체 경로 템플릿을 쓰게 고치고 `tests/test_metrics_path_label.py`를 추가했다. 전후: `evidence/ci/metrics_path_label_20261211.txt`. 대시보드 쿼리를 만들면 실제 `/metrics` 출력과 대조하는 단계를 통과 게이트에 넣는다.

### 사례 23. 시연 영상 마스킹에서 브라우저 상태 표시줄의 공인 IP 누락
- **발생 단계**: 시연 영상 편집(2026-12-09).
- **AI 오류 내용**: AI가 녹화본의 개인정보를 가리면서 상황판 소개 클립을 "로컬 화면"으로 가정해 하단 상태 표시줄(링크 hover 시 lb 공인 IP 노출)을 마스킹 대상에서 뺐다.
- **발견 근거 및 원인**: 완성본을 OCR로 다시 훑는 과정에서 IP 형태 문자열을 발견했다. 원인은 화면 내용을 확인하지 않고 클립 성격을 추정한 것이다.
- **조치 및 재발 방지**: 해당 구간에 영역 블러를 넣어 모든 길이의 영상을 다시 만들고 OCR로 읽히는 문자가 없는지 재확인했다. 마스킹 결과는 사람 눈 검토와 함께 OCR 자동 재검사를 거친다.

---

## 2. Stage 4 ~ Stage 5 클라우드 실배포 기록

- 2026-12-06 21:04 ~ 12-07 01:08 KST NCP 실배포·측정·S1/S4·`destroy`를 수행했고, 이 과정에서 드러난 AI 오류는 §1 사례 21~23으로 옮겼다.
- 실배포 중 AI 사용 방식: 설계 세션은 NCP에 접속하지 않고 명령만 안내했고(로그는 `| wamask`로 마스킹한 출력만 공유), `apply`/`destroy`·키 입력은 사람이 실행했다. 실측 수치는 사람이 `evidence/`에 남긴 파일을 AI가 읽어 리포트에 옮기고, 사람이 원본과 대조했다.
