# Session Handoff

> **갱신 (2026-11-26)**: `Task N1-b`는 2026-11-26 검증 완료(6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`, 절차 `wiki/OPERATIONS.md` §6.3)했습니다. 아래 본문은 2026-11-15 세션 기록이며, N1-b 관련 항목은 이 갱신 기준으로 읽습니다(`terraform console` 방식은 잠금을 잡지 않아 폐기, `verify_state_lock.sh` 사용).

- 날짜: 2026-11-15
- 작업한 Task: Task N1 — NCP 배포 전 선행 게이트 2건 (`N1-a` At-Rest 비암호화 위험 수용 결정 완료, `N1-b` `.tflock` 잠금 검증 환경 준비 후 첫 `apply` 전 이관) 및 세션 1 문서 마감
- 사용자 승인 범위: `wiki/OPERATIONS.md` §6.1~6.3 및 Terraform 템플릿 점검, Task N1-a 결정(대안 A 위험 수용 및 재검토 보류 조건) 문서화, Task N1-b 보류 원칙(버킷·자격 증명 준비 전 미진행, 준비 후 첫 `terraform apply` 전 완료) 반영, `wiki/PROJECT_STATUS.md`·`wiki/TASKS.md`·`wiki/SESSION_HANDOFF.md`·`docs/REPORT.md` 동기화 및 문서/템플릿 변경분 커밋. 금지: `terraform apply` 실행, `backend.hcl`/`*.tfvars`/`.env`/키 파일 커밋, 비밀 실제값 문서 기재.
- 실제 변경 파일:
  - 수정: `terraform/backend.hcl.example`, `wiki/OPERATIONS.md`, `wiki/PROJECT_STATUS.md`, `wiki/TASKS.md`, `wiki/SESSION_HANDOFF.md`, `docs/REPORT.md`
- 변경하지 않은 파일: `src/` 전체, `migrations/`, `Dockerfile`, `docker-compose.yml`, `deploy/`, `terraform/*.tf`, `terraform/terraform.tfvars.example`, `tests/`, `.github/`, `wiki/DECISIONS.md`, `wiki/HOME.md`, `wiki/PROJECT_GUIDELINE.md`, `wiki/TEST_PLAN.md`, `demo.db`
- 실행한 명령: `git status`, `git status --ignored -s`, `git diff --check`, `ls -la terraform/`, `.venv/bin/pytest -q tests/test_ncp_infra_and_deploy.py tests/test_deployment_and_governance.py`
- 테스트와 실제 결과: `tests/test_ncp_infra_and_deploy.py` + `tests/test_deployment_and_governance.py` **15 passed** (오프라인 정적·거버넌스 검증). `git diff --check` 오류 없음.
- 실패한 테스트: 없음.
- 발견한 문제:
  1. 로컬 호스트(`darwin_arm64`)에 `terraform` CLI(`>= 1.11.0`)가 미설치 상태이며(`terraform/.terraform` 기존 프로바이더 캐시는 `linux_arm64`), NCP Object Storage 상태 버킷·Sub Account 키(`AWS_*`) 및 `terraform.tfvars`가 아직 준비되지 않았음.
- 해결한 문제:
  1. `Task N1-a` 확정: 주 저장 데이터가 공개 출처 스크랩 정보이며 비공개·민감·개인정보를 저장 대상으로 하지 않음을 전제로, 현 단계에서 KVM `g3` + `CB1` 유지 및 VM 블록 디스크 At-Rest 비암호화 위험 수용(대안 A)을 공식 문서화하고 RHV/LUKS 현 단계 미진행·완화 수단 대체 불가·비밀 분리 관리·암호화 재검토 보류 조건을 명시함.
  2. `terraform/backend.hcl.example` 및 `wiki/OPERATIONS.md` §6.3에 KR 리전 Object Versioning 지원·과금 유의 및 Sub Account 최소 권한 범위(`ncp/prod/terraform.tfstate*`) 제한 가이드를 보강하고, 실환경 준비 전 `.tflock` 검증 미진행 및 첫 `apply` 전 완료 원칙을 문서화함.
- 아직 모르는 점:
  1. NCP KR 리전 Object Storage 콘솔에서 대상 버킷의 Object Versioning 지원 여부. (`.tflock` 조건부 쓰기(`If-None-Match`)·`DeleteObject` 호환성은 2026-11-26 `Task N1-b`에서 확인 완료)
  2. 실계정 기준 `terraform plan`/`apply` 재현성, 3-VM 기동, `k6` 부하·페일오버 실측 및 SFTP 백업·복구 E2E 결과(`Task N2~N3` 이후).
- 결정이 필요한 항목:
  1. 이번 세션 1 문서 마감 커밋의 `origin/main` 푸시 여부.
  2. (해결 2026-11-26) `Task N1-b` 수행 시점: 버킷·키·`terraform.tfvars`·`terraform` CLI 준비 후 검증 완료.
- 현재 Git 상태 / 커밋: 기준 커밋 `064d8ad`(GitHub Actions Run `#43659237482` 전 Job 통과) 위에서 세션 1 문서·예제 변경 6건을 커밋 완료(푸시 전); `terraform/backend.hcl`, `terraform/terraform.tfvars`, `.env`, 키 파일은 작업 트리에 미존재/미추적.
- 다음 세션의 권장 첫 작업:
  1. NCP 콘솔에서 상태 전용 프라이빗 Object Storage 버킷(`Public Access OFF`, KR 리전 버저닝 지원 여부 확인) 및 최소 권한(`ListBucket`, `GetObject`, `PutObject`, `DeleteObject` scoped to 상태 버킷/`ncp/prod/terraform.tfstate*`) Sub Account 키를 준비하고, 로컬에 `terraform/backend.hcl`·`terraform/terraform.tfvars`와 `terraform` CLI(`>= 1.11.0`)를 구성합니다.
  2. `Task N1-b` 완료(2026-11-26, 6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`): `~/.waralarm/ncp.env`(체크섬 2줄 포함) 로드 후 `scripts/infra/verify_state_lock.sh`로 `.tflock` 생성·충돌 차단·해제를 검증했습니다.
  3. `Task N1-b` 통과 확인 후 `Task N2~N3`(`terraform plan/apply` 재현성 검증 및 3-VM 기동)로 진입합니다.
- 다음 세션에서 하지 말아야 할 작업:
  1. (`Task N1-b`는 2026-11-26 완료) N1-b 같은 선행 게이트 없이 `terraform apply` 실행.
  2. `backend.hcl`, `*.tfvars`, `.env`, `*.pem`, `*.key` 등 자격 증명/상태 파일의 Git 스테이징·커밋·문서 기재.
  3. 현 KVM `g3` + `CB1` 구성을 "암호화가 적용된 구성"으로 표현하거나, 비공개·민감·개인정보 수집 또는 암호화 요구 발생 시 대안 재검토 없이 배포 강행.
  4. `use_lockfile = true` 임의 제거 또는 `admin_ssh_cidr = "0.0.0.0/0"` 허용.
