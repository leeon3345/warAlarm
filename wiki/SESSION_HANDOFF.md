# Session Handoff

- 날짜: 2026-11-06
- 작업한 Task: T12 — 무인 배포 완결성(Auto-Migration & Terraform IaC), 설정 동기화 및 Wiki 거버넌스 마감
- 사용자 승인 범위: T12 프롬프트에 명시된 범위 — `deploy/docker-compose.yml` `migrate` 서비스 및 의존성 추가, `deploy/terraform/{versions,variables,main,outputs}.tf` 작성, 루트 `.env.example` 동기화, `wiki/HOME.md`·`PROJECT_STATUS.md`·`TASKS.md`·`DECISIONS.md`·`SESSION_HANDOFF.md`, `tasks/T12_TASK.md`, `tests/test_deployment_and_governance.py` 작성. 금지: `demo.db` 접근, 비밀 실제값 기재, `git add/commit/push`, `terraform plan/apply`, Docker 데몬 기동, 외부 DB 접속.
- 실제 변경 파일:
  - 수정: `deploy/docker-compose.yml`, `.env.example`, `deploy/.env.example`, `wiki/HOME.md`, `wiki/OPERATIONS.md`
  - 신규: `deploy/terraform/versions.tf`, `deploy/terraform/variables.tf`, `deploy/terraform/main.tf`, `deploy/terraform/outputs.tf`, `deploy/terraform/.gitignore`(tfstate/tfvars 커밋 방지용 보조 파일), `wiki/PROJECT_STATUS.md`, `wiki/TASKS.md`, `wiki/DECISIONS.md`, `wiki/SESSION_HANDOFF.md`, `tasks/T12_TASK.md`, `tests/test_deployment_and_governance.py`
- 변경하지 않은 파일: `src/` 전체, `migrations/`, `Dockerfile`, 루트 `docker-compose.yml`, `wiki/PROJECT_GUIDELINE.md`, `wiki/TEST_PLAN.md`, `tasks/T04~T11_TASK.md`, 기존 테스트 파일, `pyproject.toml`, `demo.db`(열람·수정·스테이징 없음, `?? demo.db` 유지)
- 실행한 명령: `git status --short`, `git log --oneline`, `git diff --stat`, `git diff --check`, 파일 열람(`cat`/`sed`/`grep`), `Settings(_env_file=...)` 인스턴스화 확인 스크립트, `.venv/bin/python -m pytest -q`, `.venv/bin/python -m pytest -v tests/test_deployment_and_governance.py`
- 테스트와 실제 결과: `tests/test_deployment_and_governance.py` 5 passed. 전체 `pytest -q` 205 passed, 30 skipped (작업 전 기준선 200 passed, 30 skipped).
- 실패한 테스트: 없음. (skip 30건은 라이브 PostgreSQL 필요 테스트이며 통과로 간주하지 않음)
- 발견한 문제:
  1. `deploy/.env.example` 하트비트 제공자 주석 `generic` ≠ enum `generic_webhook`(동작 영향 없음, 미수정).
- 해결한 문제: 깨끗한 VM 최초 기동 시 스키마 미생성 문제(`migrate` 서비스), 루트 `.env.example`이 T07~T10 설정을 누락하던 문제, 배포 인프라 코드 부재(Terraform 템플릿), 표준 Wiki 문서 부재, `deploy/.env.example` 공개 테스트 벡터 키 제거(Fail-Closed 보장), DR 복구 런북 내 `--no-deps` 명시를 통한 의존 서비스 선행 기동 방지.
- 아직 모르는 점: Terraform 템플릿의 실제 `terraform validate`/`plan` 통과 여부(바이너리 없음·네트워크 금지로 미검증), OCI 테넌시의 A1 Flex 용량 가용성, Docker 이미지 실제 빌드 및 `migrate` 컨테이너 실행 성공 여부(미검증), 라이브 PostgreSQL 30건 결과.
- 결정이 필요한 항목: (1) `terraform plan/apply` 실행 시점·대상 테넌시, (2) HTTPS(443) 리버스 프록시 개방 여부 및 허용 CIDR, (3) T12 변경분 커밋 여부.
- 현재 Git 상태 / 커밋: HEAD `c4ed1da`(T11). T12 변경은 작업 트리에만 존재(미스테이징·미커밋). `demo.db`는 미추적(`??`) 유지.
- 다음 세션의 권장 첫 작업: `git status --short`/`git diff --stat`로 T12 변경 검토 → 사용자 승인 시 커밋 → 라이브 PostgreSQL(5432/5433) 환경에서 `pytest -q -m postgres` 실행 및 결과 기록.
- 다음 세션에서 하지 말아야 할 작업: 승인 없는 `terraform apply/destroy`, `demo.db` 접근·삭제·스테이징, `.env`/`*.tfvars`/`*.tfstate` 커밋, 비밀 실제값의 문서·로그 기재, 기존 ADR 임의 변경, skip된 테스트를 통과로 보고.
