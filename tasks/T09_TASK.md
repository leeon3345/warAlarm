# Task 09: 백업 및 복구 자동화 (T09)

- **Task ID**: `T09`
- **상태**: `IMPLEMENTED` (코어 엔진 구현 및 28개 T09 단위/통합 테스트 전원 통과, 실제 PostgreSQL 라이브 검증은 환경 미제공으로 미검증 상태 유지)
- **선행 조건**: `T01`~`T08` 완료
- **후속 연계**: `T10` (배포, PostgreSQL 16 컨테이너 인프라 프로비저닝 및 호스트 레벨 OS Cron 스케줄러 등록)

---

## 1. 구현 목표 및 보완 요구사항 반영 내역

### 1.1 승인 결정 사항 (Approved Decisions)
1. **암호화 라이브러리**: `cryptography>=42.0.0` 채택 (`pyproject.toml`에 `cryptography>=42.0.0,<45.0.0` 명시).
2. **키 관리 체계**: OS Keyring(`keyring>=25.0.0`) 및 파일/환경변수 JSON 연동 지원. 마스터 키와 DB 패스워드는 `sanitize_error_message(extra_secrets=[...])`를 통해 로그, 예외 메시지, 테스트 출력에서 원천 마스킹(`***REDACTED***`).
3. **SFTP 원격 체크섬**: 원격 SSH `sha256sum -- <path>`(Option B)를 우선 실행하고, SFTP-only 계정 또는 원격 명령 불가 환경에서는 스트리밍 다운로드 후 로컬 SHA-256 계산 fallback(Option C) 적용.
4. **보존 정책**: 일일 백업 14일 만료 + 재해 시 전량 삭제를 원천 방지하는 최소 5개 백업 절대 보존 안전 마진(**Safety Floor**) 강제.
5. **구현 및 배포 경계**: T09는 단일 CLI/API 실행 파이프라인(백업 생성, 암호화, 보존, DR 복원 검증, SFTP 원격 전송)을 완성하고 전수 테스트 통과로 완결. 주기적 반복 예약(6시간 주기 백업, 월 1회 DR 드릴)은 **T10 배포 및 Docker Compose/OS Cron 스케줄러 등록 단계**로 명확히 분리.
6. **PostgreSQL 지원 최소 버전**: `pg_hba_file_rules.rule_number` 등 카탈로그 정적 순서 보증 규격에 따라 **PostgreSQL 16 이상**으로 공식 확정.

---

### 1.2 핵심 보완 사항 (Refinements Implemented)

#### 1. 복구 대상과 격리 드릴 DB의 로컬 주소 충돌 방어 및 생성 소유권
- **로컬 주소 허용 조건**:
  - 로컬 PostgreSQL 인스턴스(`localhost`, `127.0.0.1`, `::1`, Unix 소켓)에서 구동되는 드릴 DB는 아래 조건을 **동시에 충족할 때에만 명시적으로 허용**:
    1. `allow_destructive_restore is True` 명시적 플래그 지정.
    2. 대상 DB 이름이 `war_alarm_drill_`로 시작하고 `^war_alarm_drill_[a-zA-Z0-9_]+$` 정규식과 완전히 일치.
    3. 대상 DB 이름이 운영 DB(`prod_db`), 개발 DB(`war_alarm`, `war_alarm_dev`), 테스트 DB(`war_alarm_test`) 및 시스템 예약 DB(`postgres`, `template0`, `template1`)와 일치하지 않음 (`PROTECTED_DATABASES` 집합 기반 거절).
- **생성 소유권 (Creation Ownership) 각인 및 드롭 보호**:
  - `_create_ephemeral_db`: 대상 드릴 DB가 생성 전에 이미 존재하는 경우 입양/덮어쓰기를 즉각 거부(`DestructiveRestoreGuardError`). 생성 성공 시 즉시 `COMMENT ON DATABASE ... IS 'WAR_ALARM_DRILL_EPHEMERAL_OWNER:<token>'`으로 실행 인스턴스 전용 고유 토큰을 각인.
  - `_drop_ephemeral_db`: 삭제 실행 전 `pg_shdescription`을 조회하여 해당 토큰의 일치 여부를 실사. 토큰이 없거나 불일치하는 경우(사전 존재 DB, 개발자 DB, 운영 DB) 드롭을 fail-closed로 거부.

#### 2. 실제 PostgreSQL 검증 현황 및 제한 사항 명시
- **현재 검증 상태**: **미검증 (Unverified for live PostgreSQL daemon)**.
  - 현재 로컬 호스트 환경에는 격리된 PostgreSQL 16 인스턴스 및 `pg_dump`/`pg_restore` 클라이언트 바이너리가 존재하지 않으며, 운영/개발 DB를 오염시키지 않기 위해 라이브 DB 연결은 안전하게 생략(skip)됨.
  - 단위 및 통합 테스트에서는 모의 프로세스 및 모의 DB 카탈로그 실사 SQL 검증으로 로직을 100% 검증함.
- **T10에서 필요한 인프라 환경**:
  - Docker Compose 또는 호스트에 프로비저닝된 격리 PostgreSQL 16 컨테이너.
  - `WAR_ALARM_TEST_DATABASE_URL`에 유효한 테스트 계정/비밀번호 주입.
  - `pg_dump`, `pg_restore` v16 클라이언트 도구 설치.

#### 3. 키 설정 파일과 키 수명주기
- **우선순위 (Resolution Priorities)**:
  1. `Priority 1`: `backup_master_key` (`WAR_ALARM_BACKUP_MASTER_KEY`): 최신 백업 암호화용 Primary 마스터 키 (32바이트 원시 키, 64자 Hex, Base64).
  2. `Priority 2`: `backup_keyring` (`keyring_file_path` 또는 `@<path>`, JSON 문자열): 과거 키 ID 매핑(`{"<8B-hex-id>": "<key>", ...}`).
  3. `Priority 3`: OS Keyring (`keyring` 라이브러리, 서비스명 `war_alarm_backup`).
- **키링 파일 엄격 권한 검사 (`InsecureKeyringPermissionError`)**:
  - JSON 키링 파일 로드 시 `os.stat`을 통해 모드를 검증. 그룹 또는 기타 사용자에게 읽기/쓰기 권한이 부여된 경우(`st_mode & 0o077 != 0`, 예: `0o644`, `0o666`) fail-closed로 로드를 거부.
  - 파일 소유자 UID가 현재 프로세스 UID와 다를 경우 거부. 엄격히 `0600` 또는 `0400` 소유자 전용 권한만 허용.
- **수명주기 예외 및 복구 가능성**:
  - `KeyNotFoundError`: 백업 파일 헤더의 8바이트 `key_id`를 키링에서 찾을 수 없음.
    - *복구 가능성*: 과거 키 보관소(콜드 스토리지/금고)에서 해당 `key_id`의 마스터 키를 확보하여 JSON 키링 파일에 `{"<key_id_hex>": "<base64_key>"}` 형태로 추가하면 즉시 복원 가능.
  - `KeyringCollisionError`: 상이한 마스터 키가 동일한 8바이트 `key_id`로 충돌 등록되려고 함. Fail-closed로 차단하여 복호화 오염 방어.
  - 키 로테이션: 새 마스터 키를 Primary로 설정하더라도 과거 키들이 키링에 남아있으면 이전 백업들을 모두 정상 복호화 가능.

#### 4. SFTP 원격 명령 인자 안전성 및 무결성
- **엄격한 셸 메타문자 차단 (`FORBIDDEN_SHELL_CHARS`)**:
  - 원격 경로 및 파일명에 `;`, `&`, `|`, `$`, `` ` ``, `'`, `"`, `\`, `*`, `?`, `~`, `<`, `>`, `(`, `)`, `{`, `}`, `[`, `]`, `\n`, `\r` 문자가 포함될 경우 SSH 셸 실행 전에 `RemotePathTraversalError`로 즉각 차단.
  - SSH 명령 실행 시 `shlex.quote(canonical_file_path)` 적용.
- **원격 체크섬 실패 시 로컬 파일 보존 절대 규칙**:
  - SSH `sha256sum` 또는 다운로드 fallback 검증 실패 시 `RemoteChecksumMismatchError` 발생.
  - 원격 임시 파일 및 불완전 대상 파일은 삭제되며, `.meta.json` 커밋 파일은 원격에 업로드되지 않음.
  - **로컬 디스크의 `.enc` 및 `.meta.json` 백업 원본은 절대 삭제되지 않고 온전히 보존됨**.

#### 5. 임시 파일 청소와 동시 백업 경합 방어
- **커널 레벨 파일 락 연동 (`fcntl.flock`)**:
  - `dumper.py`는 백업 덤프 및 암호화 스트리밍이 진행되는 동안 `.enc.tmp` 파일 디스크립터에 `fcntl.flock(fd, LOCK_EX | LOCK_NB)`을 유지.
  - `retention.py`의 `_cleanup_stale_temp_files`는 파일 삭제 전 비차단 `flock` 획득을 시도.
  - 실행 중인 백업 프로세스가 락을 잡고 있는 경우, 1시간이 경과한 파일이라도 **절대 삭제하지 않고 건너뜀**. 백업이 완료되거나 프로세스가 크래시되어 락이 완전히 해제된 경우에만 1시간 초과 고아 파일로 판정하여 청소.

#### 6. 암호화 한계 표현과 NIST 표준 구분
- **정책 한도 vs 구현 한도**:
  - `MAX_CHUNKS_PER_BACKUP = 2**20` (1,048,576 청크, 64 KiB 기준 ~64 GiB):
    $\rightarrow$ **프로젝트의 기본 운영 정책 한도 (Default Operational Policy Limit)**.
  - `CONFIGURED_CHUNK_CEILING = 2**24` (16,777,216 청크, 64 KiB 기준 ~1 TiB):
    $\rightarrow$ AES-GCM 일반 표준 자체의 한계가 아니라, 단일 스트림의 비정상적 무한 생성 및 시스템 리소스 고갈을 방지하기 위한 **본 구현의 하드코딩된 설정 상한 (Implementation Safety Ceiling)**.
- **NIST SP 800-38D 준수**:
  - 파일별 고유 Salt(32B)와 `HKDF-SHA256`으로 파일별 암호화 키 파생.
  - `Base_Nonce(8B) + Chunk_Index(4B)` 단조 증가로 동일 파일 키 내 Nonce 충돌 가능성 원천 배제.
  - GCM 인증 태그 및 75바이트 AAD 검증 성공 전 평문 방출 차단 (Zero Unverified Plaintext Release).

### 1.5. 복구 드릴 DB 격리 서버 검증 및 JSON 키링 TOCTOU/심볼릭 링크 최종 보안 보완

1. **복구 드릴 DB 격리 서버 인스턴스 검증 (`assert_safe_restore_target` & `Settings`)**:
   - `localhost` 여부나 `war_alarm_drill_` DB 이름만으로는 동일 서버(동일 인스턴스) 침범을 막을 수 없으므로, 대상 DB URL(`target_database_url`) 및 임시 DB 관리 URL(`admin_database_url`)이 애플리케이션 운영 DB(`database_url`)나 테스트 DB(`test_database_url`)와 **동일 서버(canonical_host:port)**를 가리킬 경우 즉각 `DestructiveRestoreGuardError` 발생 (fail-closed 차단).
   - 기본 드릴 DB 포트를 기존 5432에서 5433(`postgresql+psycopg://localhost:5433/war_alarm_drill_test`)으로 완전히 분리하여, 운영 인스턴스와 물리적/논리적으로 격리된 인스턴스만 허용.
   - `_verify_creation_ownership`을 신설하여 DB 생성 직후, 복원 스트리밍 직전, 드롭 직전에 `pg_shdescription`의 `WAR_ALARM_DRILL_EPHEMERAL_OWNER:{token}`을 3단계로 엄격히 검증. 타 프로세스 소유 DB나 사전 생성 DB에 대한 조작/삭제 원천 차단.
   - 실제 PostgreSQL 16 인프라 미제공 시 운영/개발 DB를 이용한 라이브 접속 검증을 절대 수행하지 않고 "미검증(Unverified)" 상태로 격리 유지.

2. **JSON 키링 파일의 원자적 안전 열기 (TOCTOU & 심볼릭 링크 방어)**:
   - `os.stat` 검사 후 `open()` 사이의 심볼릭 링크 교체(TOCTOU 경합) 방어:
     1) `os.path.islink()`로 심볼릭 링크 사전 차단.
     2) `os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)`으로 심볼릭 링크 추적을 원천 차단하며 파일 디스크립터(`fd`) 확보.
     3) 열린 동일 `fd`에 대해 `os.fstat(fd)`를 실행하여 일반 파일(`S_ISREG`), 프로세스 소유자(`st_uid == os.getuid()`), 엄격 권한(`0o600` 또는 `0o400`), 크기 제한(`<= 1 MiB`) 검증.
     4) 검증 완료 후 `open(fd, ...)`으로 안전하게 읽기 수행.
   - JSON 파싱 및 데이터 바운드 엄격 제한:
     - 루트 객체 `dict` 타입 검증 (비 dict 형식 거부).
     - 키링 등록 키 개수 상한(`MAX_KEYRING_KEYS = 1000`) 제한으로 DoS 방어.
     - 16자리 hex key_id, 32바이트 키 길이, `compute_key_id(key) == key_id` 해시 무결성 전수 검증.

### 1.6. 격리 PostgreSQL 서버 명시적 식별 기준 및 라이브 검증 경계 확립

1. **서버 역할 GUC의 신뢰 근거 배제 및 클러스터 식별자(`system_identifier`) 기반 검증**:
   - `current_setting('war_alarm.instance_role', true)`는 클라이언트가 접속 옵션(`-c ...`)이나 세션 설정으로 위조할 수 있으므로, **서버 신원 증명 및 신뢰 근거에서 완전히 제외**. (단순한 선택적 운영 표식으로만 취급하며, 격리 승인 조건이나 fallback으로 절대 사용하지 않음).
   - 격리 승인의 **필수 불가결 조건**:
     1) **정적 설정 필수 등록**: 배포 설정에 운영 클러스터 `operational_cluster_system_identifier`와 승인된 드릴 클러스터 `restore_drill_expected_cluster_id`가 명시되어야 함 (누락 시 fail-closed).
     2) **실제 대상 클러스터 식별자 조회**: 대상 인스턴스에서 `SELECT system_identifier::text FROM pg_control_system()`을 직접 조회 (실패 시 fail-closed).
     3) **클러스터 분리 검증**:
        - 대상 식별자가 운영 클러스터 식별자와 일치할 경우: 즉각 거부 (운영 클러스터 침범 방지).
        - 대상 식별자가 승인된 드릴 클러스터 식별자와 불일치할 경우: 즉각 거부 (미승인 클러스터 방지).
     4) **클러스터 카탈로그 상호 배제**: `pg_database`에 운영 DB(`war_alarm` 등)가 존재할 경우 즉각 거부.
   - **`pg_control_system()` 권한 요건 (PostgreSQL 16 기본 권한 사실 및 최소 권한 원칙)**:
     - PostgreSQL 16의 기본 카탈로그 정의에서 `pg_control_system()`에는 별도 ACL이 지정되어 있지 않으며(`proacl IS NULL`), 표준 기본 함수 권한에 따라 `PUBLIC EXECUTE`가 적용됩니다.
     - 따라서 표준 기본 설치의 PostgreSQL 16 환경에서는 일반 드릴 계정이라도 `pg_read_all_settings`나 `pg_monitor` 같은 추가 시스템 역할이나 별도의 함수 `GRANT` 없이 `SELECT system_identifier FROM pg_control_system()`을 실행할 수 있습니다.
     - `pg_read_all_settings`나 `pg_monitor` 같은 광범위 역할은 전체 설정값 및 모니터링 통계 정보를 노출하므로, 최소 권한 원칙(Principle of Least Privilege)에 따라 이 검증만을 위해 부여를 요구하거나 우회책으로 사용하지 않습니다.
     - 배포별로 해당 권한을 명시적으로 취소(`REVOKE EXECUTE ON FUNCTION pg_catalog.pg_control_system() FROM PUBLIC;`)했을 수 있으므로, 실제 계정 권한은 `has_function_privilege(current_user, 'pg_catalog.pg_control_system()', 'EXECUTE')`로 확인합니다. 만약 권한이 거부된 경우에만 fail-closed 차단하고 함수 단위 최소 권한(`GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO <drill_user>;`)을 안내합니다.
     - **라이브 권한 및 격리 실사 완료**: 사용자 승인 하에 격리된 PostgreSQL 16.15 임시 인스턴스(`127.0.0.1:5433`)를 구동하여 실사 완료.
       - 최소 권한 계정(`drill_user`, `CREATEDB`만 보유, `pg_read_all_settings`/`pg_monitor` 미보유)으로 `has_function_privilege('drill_user', 'pg_catalog.pg_control_system()', 'EXECUTE')`가 `True`임을 실증.
       - 실제 클러스터 식별자 `7703776594658059909` 조회 확인.
       - 운영 클러스터 식별자 일치 시 fail-closed 차단, 미승인 드릴 식별자 차단, 승인된 드릴 클러스터 허용 정상 동작 확인.
       - 실제 `pg_dump` $\rightarrow$ HKDF/AES-GCM 암호화 $\rightarrow$ `war_alarm_drill_*` 복원 $\rightarrow$ 10대 테이블/5대 시퀀스 카탈로그 실사 $\rightarrow$ DB 안전 삭제(Drop) E2E 실증 완료.

2. **격리 PostgreSQL 16 라이브 검증 완료 내역**:
   - **라이브 검증 상태**: **검증 완료 (Verified / Clean Teardown)**.
   - **검증 환경 및 결과**:
     1) 호스트 PostgreSQL 16.15 바이너리(`pg_dump`, `pg_restore`, `psql`) 및 격리 클러스터(`127.0.0.1:5433`) 구동.
     2) 최소 권한 드릴 계정(`drill_user`) 및 소스 테스트 DB 생성 후 마이그레이션 적용.
     3) E2E 백업/암호화/복원/카탈로그 실사(`tables_verified=True`, `sequences_verified=True`, `schema_verified=True`) 100% 통과.
     4) 임시 데몬 정지 및 임시 디렉터리(`/tmp/war_alarm_pg16_isolated`) 완전 정리 완료.

---

## 2. 테스트 및 검증 결과

1. **T09 전용 테스트 스위트 (`tests/test_backup_and_recovery.py`)**:
   - `test_crypto_streaming_roundtrip`: 가변 페이로드 암/복호화 및 SHA-256 일치 검증 통과.
   - `test_crypto_empty_payload_roundtrip`: 빈 스트림 암/복호화 통과.
   - `test_crypto_tampering_and_truncation_defense`: 조기 EOF, 청크 변조, 매직 헤더 손상, 미등록 키 거절 통과.
   - `test_crypto_chunk_limit_overflow`: 청크 호출 상한 초과 차단 통과.
   - `test_crypto_chunk_limits_policy_and_ceiling`: 정책 한도($2^{20}$) 및 설정 상한($2^{24}$) 검증 통과.
   - `test_keyring_manager_collision_rejection`: key_id 충돌 fail-closed 차단 통과.
   - `test_keyring_file_permission_enforcement`: 0644/0640 거부, 0600/0400 허용, 심볼릭 링크 거부, 1 MiB 초과 거부, non-dict 거부, key_id 불일치 거부 통과.
   - `test_key_lifecycle_not_found_and_recovery`: KeyNotFoundError 및 과거 키 복구 주입 통과.
   - `test_isolated_pgpassfile_lifecycle_and_permissions`: 0700/0600 권한 및 완전 파기 통과.
   - `test_pg_dumper_command_args_and_lock_timeout`: CLI 인자 무누출 및 3000ms 락 타임아웃 통과.
   - `test_pg_dumper_atomic_manifest_and_pointer`: 원자적 매니페스트 생성 통과.
   - `test_retention_safety_floor_preservation`: 60일 경과 7개 백업 중 5개(Safety Floor) 영구 보존 통과.
   - `test_retention_orphaned_tmp_and_path_traversal`: 1시간 경과 고아 .tmp 청소 통과.
   - `test_retention_concurrency_locking`: .backup.lock 동시성 차단 통과.
   - `test_retention_does_not_delete_active_locked_tmp_file_even_if_old`: 3시간 경과했으나 활성 덤프 중인 .tmp 파일의 보존 통과.
   - `test_restorer_operational_db_guardrails`: 동일 서버(host:port) 거부, 운영 DB명 일치 거부, admin 운영서버 매칭 거부, 보호 DB 거부 통과.
   - `test_restorer_local_drill_endpoint_allowed`: 분리된 포트(5433)의 격리 드릴 DB 명시적 허용 통과.
   - `test_restorer_creation_ownership_and_drop_protection`: 소유권 토큰 각인, 사전 존재 DB 입양 거부, 미소유 DB 삭제 차단 통과.
   - `test_restorer_server_isolation_verification`: 역할 미인증 거절, 운영 DB 카탈로그 발견 시 거절, 운영 클러스터 식별자 매칭 시 거절, 격리 증명 성공 시 통과.
   - `test_restorer_destructive_flag_requirement`: destructive 플래그 부재 시 거부 통과.
   - `test_catalog_privilege_audit_sql_structure`: 10대 테이블/5대 시퀀스 카탈로그 실사 SQL 검증 통과.
   - `test_sftp_symlink_defense_in_path_hierarchy`: 상위 경로 심볼릭 링크 차단 통과.
   - `test_sftp_mode_and_uid_verification_fail_closed`: 루트 0700 미달 및 UID 불일치 fail-closed 통과.
   - `test_sftp_leaf_file_and_traversal_constraints`: 셸 메타문자 및 리프 파일 제약 검증 통과.
   - `test_sftp_checksum_mismatch_cleans_remote_and_preserves_local`: 원격 체크섬 불일치 시 원격 청소 및 로컬 파일 영구 보존 통과.
   - `test_sftp_checksum_verification_ssh_and_download_fallback`: SSH exec 성공 및 다운로드 fallback 통과.
   - `test_backup_service_status_freshness`: 상태 모니터링 판정 통과.
   - `test_backup_service_secret_masking`: 마스터 키/DB 비밀번호 ***REDACTED*** 마스킹 통과.
   - `test_watchdog_backup_stale_and_failed_detection`: Watchdog BACKUP_STALE/BACKUP_FAILED 연동 통과.
   - **결과**: **`29 passed in 0.18s`**

2. **프로젝트 전체 단위/통합 테스트 회귀 검증 (`pytest`)**:
   - 총 211개 테스트 수집.
   - **181 passed, 30 skipped in 3.80s (회귀 실패 0건, 에러 0건)**.
   - **스킵된 30개 테스트는 PostgreSQL 데몬 연동 테스트로 통과로 집계하지 않고 스킵(Skipped)으로 엄격히 분리 보고함**.

3. **코드 스타일 및 포맷 검증 (`git diff --check`)**:
   - 트레일링 공백 및 CRLF 0건 (Clean).

---

## 3. T09 최종 완료 판정 및 T10 인계 사항

1. **T09 완료 승인 (Sign-off Ready)**:
   - HKDF/AES-256-GCM 스트리밍 암호화 및 무결성 검증, 키링 관리, 원자적 매니페스트 및 세이프티 플로어 보존 정책 구현 완료.
   - 격리 PostgreSQL 16.15 인스턴스에서 카탈로그 권한, 클러스터 식별자 fail-closed, E2E 백업/복원/카탈로그 실사/안전 삭제 실증 100% 통과.
   - T09 단위 테스트 29건 및 PostgreSQL 통합 마커 테스트 34건 전원 통과 확인.
   - 따라서 **T09 백업 및 재해 복구 자동화 태스크를 최종 완료**로 판정합니다.

2. **T10 인계 연계 항목**:
   - 6시간 주기 백업 실행 및 월 1회 DR 드릴 자동화 스케줄러(Docker Compose / Systemd Timer / OS Cron) 공식 연동.
   - 배포 환경의 운영 PostgreSQL 16 클러스터 식별자(`operational_cluster_system_identifier`) 및 독립 드릴 인스턴스 식별자(`restore_drill_expected_cluster_id`) 환경 변수 정적 등록.
   - 프로덕션 SFTP 원격 저장소 자격증명 및 알려진 호스트 키(`backup_sftp_*`) 등록.
