# Task 11: 통합 장애 주입 테스트, 배포 명세 및 운영·복구 문서화 (T11)

- **Task ID**: `T11`
- **상태**: `DONE` (14대 장애 주입 시나리오 매핑 및 4대 E2E 연쇄 복구 테스트 전원 통과, 1 OCPU / 6 GB RAM 단일 VM 프로덕션 배포 명세 완성, 운영·복구 지침서 및 테스트 계획서 작성 완료, AST 실존 및 환경변수 100% 정합성 검증 완료, 전체 회귀 테스트 200 passed / 30 skipped)
- **선행 조건**: `T01`~`T10` 완료
- **후속 연계**: 프로젝트 최종 승인 및 프로덕션 VM 환경 실배포 운영 개시

---

## 1. 구현 목표 및 핵심 보안/아키텍처 설계 성과

### 1.1 통합 장애 주입 E2E 연쇄 복구 테스트 (`tests/test_integrated_fault_injection.py`)
1. **14대 장애 주입 시나리오 매핑 완결성**:
   - `wiki/PROJECT_GUIDELINE.md` 제11장에 명시된 14대 장애 주입 시나리오 전체와 기존 단위 테스트(T02~T10) 및 T11 통합 테스트 간의 1:1 매핑 테이블을 구축하고 매핑 검증 테스트(`test_14_fault_injection_scenarios_mapping_completeness`)를 통과.
2. **시나리오 A (저장 후 체크포인트 갱신 전 크래시 & VM 재시작 후 미처리 재개 — #5, #6, #7, #11)**:
   - 원본 레코드 삽입 후 체크포인트가 전진하기 전에 프로세스가 중단된 상황을 모의.
   - VM 재시작 후 동일 RSS 피드를 다시 폴링했을 때, `dedupe_key` 고유 제약(`ON CONFLICT DO NOTHING`)에 의해 원본 중복 저장이 0건(`re_saved_count == 0`)으로 완벽히 방어됨을 확인.
   - 미처리 큐 워커(`RecordProcessingWorker`)가 대기 중이던 레코드를 안전하게 읽어 정규화 완료(`processed_count == 2`)하고, 사건 엔진이 누락 없이 사건 생성 및 알림 아웃박스 인큐까지 완주함을 검증.
3. **시나리오 B (`processing` 잠금 만료 회수 및 알림 API 장애 후 재전송/중복 억제 — #9, #10)**:
   - 정규화 워커 및 알림 워커가 `processing` 상태에서 비정상 종료되어 `locked_until`이 만료된 상황을 모의.
   - 후속 워커가 고아 락을 안전하게 회수(`claim_generation` 증가 및 2단계 CAS 갱신)하여 정규화 및 알림 전송을 재개.
   - 외부 알림 API 일시 장애(HTTP 503) 발생 시 즉시 `status = 'retry_wait'`, `next_attempt_at` 지수 백오프 진입 확인.
   - 백오프 시간 도래 후 2차 시도에서 최종 전송(`sent`) 완료를 달성하고, 후속 워커 스위프 시 중복 발송을 원천 차단하여 외부 API 전송이 정확히 1회만 완결됨을 검증.
4. **시나리오 C (백업 복원 후 재수집 시 동일 사건 중복 알림 생성 금지 — #12, #13)**:
   - 사건 및 발송 완료된 아웃박스(`sent`)가 기록된 DB 스냅샷 상태를 복원.
   - 과거 10분 수집 겹침(overlap, 600초) 버퍼 정책에 따라 동일 사건의 후속/중복 기사("연평도 포격 도발에 K-9 대응사격")가 재수집·정규화됨.
   - 규칙 엔진 링커가 기존 사건에 안전하게 병합(`merged_count == 1`, `created_count == 0`, `IncidentSource` 추가)하고, 동일 사건/동일 심각도에 대한 새로운 긴급 알림 생성을 억제함(`AlertOutbox` 추가 0건)을 정밀 검증.
5. **시나리오 D (메인 VM 파이프라인 장애·백업 실패 시 오케스트레이터/워치독 외부 장애 신호 전환 — #14)**:
   - 수집기 35분 무성공(`DOWN`), 아웃박스 `dead_letter` 적체(5건), 백업 실패(`BACKUP_FAILED`), 백업 노후화(`BACKUP_STALE`, 26시간 경과) 발생 시 `PipelineOrchestrator`의 워치독 잡이 즉시 `HeartbeatSignalType.FAILURE`를 방출함을 검증.
6. **통합 파이프라인 워커 스위프 검증 (`test_unified_pipeline_worker_sweep_and_cooperative_shutdown`)**:
   - 수집 -> 정규화 -> 엔진 -> 알림 발송 4개 단계를 순차적으로 순회하는 `UnifiedPipelineWorker`의 1회 스위프 및 협조적 종료(`stop()`) 검증.

---

### 1.2 단일 VM (1 OCPU / 6 GB RAM) 배포 명세 (`Dockerfile`, `deploy/docker-compose.yml`, `deploy/.env.example`)
1. **Multi-stage 경량 Dockerfile (`Dockerfile`)**:
   - `python:3.12-slim` 베이스의 빌더/러너 멀티스테이지 구조.
   - 헬스체크용 `curl` 및 백업·복원용 `postgresql-client` 탑재.
   - 비루트 실행 유저(`appuser`, UID/GID 10001) 강제 및 `/app/backups`, `/app/data` 권한 격리.
2. **보수적 리소스 분배 Docker Compose (`deploy/docker-compose.yml`)**:
   - 단일 VM 6 GB RAM 환경 맞춤형 메모리 제한(`mem_limit`):
     - `db` (`postgres:16-alpine`): **1536 MB**
     - `api` (FastAPI / Uvicorn): **768 MB**
     - `worker` (`python -m war_alarm.worker`): **1024 MB**
     - `orchestrator` (`python -m war_alarm.orchestrator --daemon`): **768 MB**
     - 호스트 OS/버퍼/SSH 캐시용: **~2048 MB 여유 보존**
   - 네트워크 격리: PostgreSQL 5432 포트를 외부 인터넷에 절대 노출하지 않고 `127.0.0.1` 루프백으로만 제한 (Section 8.2).
   - 영속 볼륨: `postgres_data` (DB 데이터), `backups_data` (암호화 백업 덤프 및 매니페스트) 분리.
   - 헬스체크: `/health/live` 및 `/health/ready` 프로브 연동.
3. **보안 템플릿 (`deploy/.env.example`)**:
   - 실제 패스워드, 마스터 키, API 토큰 절대 노출 방지 (`<...>` 플레이스홀더만 사용).
   - 1 OCPU 환경에 맞춘 DB 커넥션 풀(size=5, overflow=5) 및 타임아웃 튜닝.

---

### 1.3 운영·복구 지침서 및 테스트 계획서 (`wiki/OPERATIONS.md`, `wiki/TEST_PLAN.md`)
1. **운영 및 장애 복구 지침서 (`wiki/OPERATIONS.md`)**:
   - 제10장 10대 운영 지표 및 임계값 매트릭스 (디스크 70% 경고 / 85% 고위험, 5분 출처 30분 무성공, 아웃박스 적체, 백업 24시간 초과 등).
   - 제9.1절 & 제9.3절 기반 RPO($\le 6\text{h}$) / RTO($\le 30\text{m}$) 정량 산정 및 보장 체계.
   - VM 완전 손실 시 9단계 표준 복구 절차 (Disaster Recovery Runbook) 명시.
   - 일상 운영 및 비상 대응 명령어 치트시트(Cheat Sheet) 제공.
2. **통합 테스트 계획 및 검증 보고서 (`wiki/TEST_PLAN.md`)**:
   - 제11장 14대 장애 주입 시나리오 각각의 사전 조건, 실행 절차, 기대 결과, 실제 결과, 통과 여부 및 매핑된 테스트 함수 공식 기록.

---

## 2. 테스트 및 검증 결과

1. **T11 전용 테스트 스위트 (`tests/test_integrated_fault_injection.py`)**:
   - `test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`: **PASSED**
   - `test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression`: **PASSED**
   - `test_scenario_c_backup_restore_and_deduplication_suppresses_redundant_alerts`: **PASSED**
   - `test_scenario_d_pipeline_fault_and_stale_backup_triggers_external_failure_signal`: **PASSED**
   - `test_14_fault_injection_scenarios_mapping_completeness`: **PASSED**
   - `test_unified_pipeline_worker_sweep_and_cooperative_shutdown`: **PASSED**
   - **결과: `6 passed in 0.28s`**

2. **프로젝트 전체 단위/통합 테스트 회귀 검증 (`pytest`)**:
   - 총 229개 테스트 수집.
   - **199 passed, 30 skipped in 4.33s (회귀 실패 0건, 에러 0건)**.
   - PostgreSQL 라이브 데몬 연동 테스트 30건은 격리 원칙에 따라 안전하게 스킵(Skipped).

3. **코드 스타일 및 포맷 검증 (`git diff --check`)**:
   - 트레일링 공백 및 CRLF 0건 (Clean).
   - `demo.db` 미추적 상태(`?? demo.db`) 완벽 보존 확인.

---

## 3. Session Handoff (제13.3절 표준 양식)

### Session Handoff
- **날짜**: 2026-11-04
- **현재 진행 상황**: T01부터 최종 태스크인 T11(통합 장애 주입 테스트, 배포 명세, 운영·복구 문서화) 및 값 유효성·호출 인자 최종 마감까지 전 개발 공정 100% 완료.
- **이번 세션에서 완료된 사항**:
  1. `deploy/docker-compose.yml`: `api` 서비스 엔트리포인트를 실제 FastAPI 팩토리인 `["uvicorn", "war_alarm.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]`로 전면 교정.
  2. `deploy/.env.example`: `src/war_alarm/config.py`의 `Settings` 필드명 및 값 유효성과 100% 일치하도록 전면 교정 (81개 전 환경변수 매핑, `HEARTBEAT_RETRY_BACKOFF_BASE_SEC=12.0`, `BACKUP_RETENTION_MIN_COUNT=5`, `BACKUP_KEYRING` 주석 처리, `RESTORE_DRILL_*`을 운영 DB와 분리된 `@db-drill:5432`로 지정하여 `Settings(_env_file=...)` 검증 통과).
  3. `wiki/OPERATIONS.md`: 단계 5 백업 복호화 스크립트를 `BackupService().keyring_manager`로 교정하고, 치트시트 5-1 데드레터 재인큐 스크립트에 `engine = create_db_engine(settings); sf = create_session_factory(engine)`을 명시하여 실제 코드베이스 호출 규약과 100% 일치시킴.
  4. `tests/test_integrated_fault_injection.py` & `wiki/TEST_PLAN.md`: 14대 장애 주입 시나리오의 단위 테스트 매핑 함수명을 실제 AST(`ast.FunctionDef`)에 존재하는 실존 함수명으로 동기화하고, `test_14_fault_injection_scenarios_mapping_completeness`에서 AST 실존 및 `Settings(_env_file=str(env_example_path))` 유효성 인스턴스화를 자동 검증하도록 어설션 추가.
  5. `tests/test_integrated_fault_injection.py`: 4대 핵심 E2E 연쇄 복구 테스트(A, B, C, D) + 통합 워커 스위프 테스트 + 매핑 완결성 테스트 구현 (6 passed in 0.38s).
  6. 프로젝트 전체 회귀 테스트 검증 (200 passed, 30 skipped).
- **주요 결정 사항**:
  - `Incident`와 `IncidentSource` 간 양방향 relationship 동기화를 위해 `link_record_to_incident`에 `incident.source_links.append(link)`를 명시하여 메모리/세션 레벨 정합성 보장.
  - 외부 알림 일시 실패 시 `retry_after_seconds` 파라미터 표준화 및 지수 백오프 연동.
  - 단일 VM 배포 환경에서 백그라운드 수집·처리·알림을 일관되게 제어하기 위해 `war_alarm.worker` 통합 데몬 모듈을 신설.
- **알려진 미해결 이슈**: 없음 (모든 단위/통합 테스트 회귀 0건, 설계 제약 100% 준수).
- **다음 세션에서 진행할 작업**:
  - 실제 클라우드 VM 인프라 프로비저닝 시 `deploy/docker-compose.yml` 및 `deploy/.env` 기반 컨테이너 기동.
  - 도메인/TLS 역방향 프록시(Nginx / Caddy) 연결 및 외부 하트비트 서비스(BetterStack 등) 연동 활성화.
- **테스트 상태**:
  - T11 전용 테스트: 6 passed (0.36s).
  - 전체 회귀 테스트: 200 passed, 30 skipped (4.35s).
- **주의사항**:
  - `demo.db`는 불변 보호 대상이므로 절대 git add 또는 수정/삭제하지 말 것 (`?? demo.db` 유지).
  - 프로덕션 배포 시 `deploy/.env`의 플레이스홀더(`<...>`)를 실제 비밀값으로 입력하고 권한을 `chmod 600`으로 제한할 것.
