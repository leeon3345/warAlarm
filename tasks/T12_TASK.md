# Task 12: 무인 배포 완결성(Auto-Migration & Terraform IaC), 설정 동기화 및 Wiki 거버넌스 마감 (T12)

- **Task ID**: `T12`
- **상태**: `DONE` (정적 무결성 검증 기준. `migrate` 서비스·의존성 체인 추가, OCI A1 Flex 선언적 Terraform 템플릿 작성, 루트 `.env.example` `Settings` 전 필드 동기화, 표준 Wiki 문서 작성, `tests/test_deployment_and_governance.py` 5 passed, 전체 회귀 205 passed / 30 skipped)
- **선행 조건**: `T01`~`T11` 완료
- **기준 문서**: `wiki/PROJECT_GUIDELINE.md` 제2.1절, 제8.2절, 제12~14장
- **미실행(금지 범위)**: `terraform init/plan/apply`, Docker 이미지 빌드·컨테이너 기동, 외부 DB 접속, `git add/commit/push`

---

## 1. 구현 내용

### 1.1 Clean VM 무인 스키마 마이그레이션 (`deploy/docker-compose.yml`)
- `migrate` 1회성 서비스 추가: `command: ["alembic", "upgrade", "head"]`, `restart: "no"`, `mem_limit: 256m`, `depends_on: db: condition: service_healthy`, 포트 미공개, 앱 이미지·`.env` 재사용.
- `api`, `worker`, `orchestrator`의 `depends_on`에 `migrate: condition: service_completed_successfully` 추가.
- 기동 체인: `db(healthy) → migrate(completed 0) → api(healthy) → worker / orchestrator`.
- `alembic upgrade head`는 멱등이므로 재기동 시에도 안전(이미 head이면 no-op).
- 상시 실행 메모리 예산은 그대로 4096 MB (db 1536 + api 768 + worker 1024 + orchestrator 768). `migrate`는 상시 실행이 아니므로 예산에서 제외.

### 1.2 선언적 Terraform IaC (`deploy/terraform/`)
| 파일 | 내용 |
| :--- | :--- |
| `versions.tf` | Terraform ≥ 1.5, `oracle/oci` 프로바이더 제약, 프로바이더 인증을 변수로만 주입 |
| `variables.tf` | 민감 변수 7종(`tenancy_ocid`, `user_ocid`, `api_key_fingerprint`, `api_private_key_path`, `compartment_ocid`, `ssh_public_key`, `admin_ssh_cidr`) — **기본값 없음 + `sensitive = true`**. `admin_ssh_cidr`는 `0.0.0.0/0`·`::/0` 거부 검증. 사양 기본값 `VM.Standard.A1.Flex` / 1 OCPU / 6 GB(최소 6 GB 검증) |
| `main.tf` | VCN·IGW·라우트 테이블·보안 목록·퍼블릭 서브넷·Ubuntu VM 1대. Ingress는 SSH(22, `var.admin_ssh_cidr`) + 선택적 HTTPS(443, `enable_https_ingress`, 기본 비활성)만. `forbidden_ingress_ports = [5432, 5433, 8000]`와 `lifecycle.precondition`으로 금지 포트 개방을 선언적으로 차단. cloud-init으로 Docker/Compose 설치. IMDSv1 비활성, 이미지 갱신에 의한 VM 교체 방지(`ignore_changes`) |
| `outputs.tf` | 인스턴스 OCID, 퍼블릭 IP, 사양 요약, 개방 포트 목록, SSH 터널 예시만 출력(비밀·CIDR 미출력) |
| `.gitignore` | `*.tfstate*`, `*.tfvars*`, `.terraform/`, `*.tfplan` 커밋 방지 |

### 1.3 환경 설정 동기화 및 Fail-Closed 마스터 키 보호
- 루트 `.env.example`: 로컬 개발 기준 유지(운영/테스트 DB `localhost:5432`, 드릴 DB `localhost:5433/war_alarm_drill_test`), `Settings`의 모든 필드(T01~T10)를 `WAR_ALARM_*` 키로 1:1 선언.
- 프로덕션 `deploy/.env.example`: 공개 테스트 벡터(`000102...`)를 제거하고 주석 처리된 `# WAR_ALARM_BACKUP_MASTER_KEY=<64_hex_chars_master_key_placeholder>`로 변경하여, 미설정 시 공개 키 암호화 대신 Fail-Closed 되도록 보완.
- `Settings(_env_file=".env.example")` 및 `Settings(_env_file="deploy/.env.example")` 모두 `ValidationError` 없이 인스턴스화되고, 64자리 hex 마스터 키가 평문으로 하드코딩되지 않음을 단언 검증.

### 1.4 Wiki 거버넌스 문서 및 복구 런북 보완
- `wiki/HOME.md`(전면 갱신): 개요, 아키텍처 요약, 배포 토폴로지, 문서 인덱스
- `wiki/OPERATIONS.md`(보완): 5단계 백업 복호화/복원 및 치트시트 수동 실행 명령에 `--no-deps` 플래그 명시(`run --rm --no-deps orchestrator`)하여, 덤프 복원 전 `migrate`와 `api`가 선행 기동되는 것을 원천 차단
- `wiki/PROJECT_STATUS.md`(신규): T01~T12 상태, 로컬/Compose 실행 절차, 테스트 현황
- `wiki/TASKS.md`(신규): T00~T12 상태·산출물·검증 테스트·라이브 PG 검증 여부 매핑
- `wiki/DECISIONS.md`(신규): ADR-0001~0004 (제13.4절 양식)
- `wiki/SESSION_HANDOFF.md`(신규): 제13.3절 양식 최종 인계서

## 2. 검증

### 2.1 `tests/test_deployment_and_governance.py` (4개 함수, 5개 케이스)
| 테스트 | 검증 불변식 |
| :--- | :--- |
| `test_compose_migrate_chain_loopback_ports_and_memory_budget` | `migrate` 명령/restart/mem/의존성, 3개 상시 서비스의 `service_completed_successfully` 체인, 모든 포트 `127.0.0.1:` 바인딩, 상시 실행 메모리 합계 ≤ 4096 MB |
| `test_dockerfile_non_root_and_terraform_blocks_database_and_api_ingress` | 최종 `USER 10001:10001`, `.tf` 4종 존재, 인바운드 포트 집합 = {22, 443}, 5432/5433/8000 미개방, `0.0.0.0/0` 인바운드 소스 없음, 민감 변수 기본값 없음 |
| `test_env_examples_instantiate_settings[.env.example]` / `[deploy/.env.example]` | `Settings(_env_file=...)` 성공, `Settings` 필드와 키 집합 1:1 일치, 루트는 localhost:5432/5433 및 마스터 키 실제값 부재 |
| `test_wiki_governance_documents_exist_with_required_sections` | Wiki 7종 + `tasks/T12_TASK.md` 존재 및 필수 섹션 포함 |

- 컴포즈 파싱은 PyYAML 의존성 추가 없이 들여쓰기 기반 최소 파서로 수행(의존성 변경 없음).
- 테스트는 프로세스 환경의 `WAR_ALARM_*` 변수를 제거한 뒤 실행해 env 파일만 검증.

### 2.2 실행 결과 (2026-11-06)
- `pytest -v tests/test_deployment_and_governance.py` → **5 passed**
- `pytest -q` → **205 passed, 30 skipped** (T11 기준선 200 passed / 30 skipped + T12 5건)

### 2.3 미검증 항목
- `terraform fmt/validate`: 로컬에 terraform 바이너리 없음, `init`은 프로바이더 다운로드(네트워크)가 필요하여 미실행. 정규식 기반 정적 검증만 수행.
- `docker compose config` / 실제 `up -d`: Docker 데몬 기동 금지 범위로 미실행.
- 라이브 PostgreSQL 테스트 30건: 환경 미제공으로 skip.

## 3. 발견 사항 및 후속 제안
1. `deploy/.env.example` 하트비트 제공자 주석의 `generic`은 실제 enum 값 `generic_webhook`과 불일치(동작 영향 없음).
2. Ubuntu OCI 이미지의 호스트 iptables는 기본적으로 22만 허용 — cloud-init은 `enable_https_ingress=true`일 때만 443 규칙을 추가함.
3. 실배포(Terraform apply 및 VM 상 docker compose up -d)는 사용자 승인 후 진행 권장.
