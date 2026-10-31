# Task 04: 영속 처리 큐 및 원본 레코드 정규화 (T04)

- **Task ID**: `T04`
- **상태**: `IMPLEMENTED` (코드 구현 및 오프라인 단위 테스트 44건 통과 완료; DB 자격증명 환경변수 분리 완료; 라이브 DB 통합 검증 21건은 WAR_ALARM_TEST_DATABASE_URL 주입 환경에서 검증 대기)
- **선행 조건**: `T01` (DB 모델 및 기본 큐 쿼리), `T02` (수집기 및 정규화 입력), `T03` (체크포인트 및 출처 상태) 완료됨
- **후속 연계**: `T05` (사건 병합 및 규칙 엔진)

---

## 1. 구현 목표

1. **DB 기반 영속 처리 큐(Persistent Queue) 워커 구현**
   - `source_records` 테이블의 `processing_status = 'pending'` 상태인 원본 레코드를 배치 단위로 안전하게 조회 및 점유.
   - 다중 워커/스레드 간 중복 점유를 방지하기 위해 PostgreSQL `FOR UPDATE SKIP LOCKED`와 리스 잠금(`locked_until = now + lock_timeout`) 적용.
   - 워커 프로세스 비정상 종료(Crash) 후 재시작 시, `locked_until`이 만료된 작업의 자동 복구 및 재개 검증.

2. **원본 레코드 텍스트 정제 및 정규화(Normalization) 파이프라인**
   - HTML 태그, 비표준 공백, 특수문자 정제.
   - 다국어/한국어 텍스트 기본 정규화.
   - 출처 메타데이터(공식성 여부, 출처 신뢰도, 카테고리) 및 시간 필드(`published_at`, `observed_at`, `event_time`) 검증 및 일관성 확보.
   - 키워드 및 지명/지역(Region) 추출 기본 휴리스틱 또는 규칙 기반 분류 인터페이스 설계.

3. **상태 전이(State Machine) 관리**
   - 성공 시: `normalization_status = 'normalized'`, `processing_status = 'processed'`, `locked_until = NULL`.
   - 재시도 가능 오류 시: `processing_status = 'pending'`, 시도 횟수 증가, 백오프 적용.
   - 영구 오류/포맷 파손 시: `normalization_status = 'failed'`, `processing_status = 'failed'`로 격리하여 큐 정체 방지.

4. **T05 연계 인터페이스 정의**
   - 정규화 완료된 데이터를 사건 병합(Incident Linking) 및 규칙 엔진(Rule Engine)이 소비할 수 있는 표준 DTO(`NormalizedIncidentCandidate`)로 변환하여 전달하는 인터페이스 구성.

---

## 2. 대상 파일 후보

- `src/war_alarm/pipeline/base.py`: 정규화 파이프라인 인터페이스 및 DTO
- `src/war_alarm/pipeline/normalizer.py`: 텍스트 정제, 지역 추출, 메타데이터 보강 로직
- `src/war_alarm/pipeline/worker.py`: DB 영속 큐 기반 배치 점유 및 처리 워커
- `src/war_alarm/pipeline/__init__.py`: 패키지 심볼 export
- `src/war_alarm/db/repositories.py`: 큐 완료 및 상태 전이 트랜잭션 함수 보강
- `tests/test_normalization_and_queue.py`: 큐 점유, 동시성, 잠금 만료 복구, 정규화 파이프라인 단위/통합 테스트

---

## 3. 테스트 및 완료 조건

1. `source_records`에 쌓인 미처리 레코드가 배치 단위로 누락 없이 점유되는가?
2. 두 개의 워커 세션이 동시에 점유를 시도할 때 `SKIP LOCKED`로 인해 서로 다른 레코드를 가져가는가?
3. 워커 크래시 후 잠금 시간(`locked_until`)이 지난 작업이 다음 실행에서 안전하게 재수집/재처리되는가?
4. 정상 레코드는 `normalized`/`processed`로 전이되고, 파손된 레코드는 `failed`로 격리되는가?
5. 기존 T01, T02, T03 테스트 스위트(46개)와 Alembic 스키마 검증이 회귀 없이 모두 통과하는가?

---

## 4. 검증 결과 기록 (2026-10-31 기준)

- **보안 조치**:
  - `src/war_alarm/config.py`, `.env.example`, `docker-compose.yml` 내 DB 기본 계정/비밀번호 하드코딩 제거 및 환경변수(`WAR_ALARM_DATABASE_URL`, `WAR_ALARM_TEST_DATABASE_URL`, `POSTGRES_USER`, `POSTGRES_PASSWORD`) 주입 체계로 전환.
  - `docker-compose.yml`에 필수 환경변수(`${POSTGRES_USER:?...}`, `${POSTGRES_PASSWORD:?...}`) 미설정 시 빈 값 진행을 원천 차단하는 검증 인터폴레이션 구문 적용.
  - `.gitignore`에 `.env` 등록 유지 확인 및 Git 추적 제외 확인.
  - 저장소 전체 시크릿 스캔 결과 하드코딩된 자격증명 0건 확인.
- **테스트 실행 결과 (환경변수 미주입 격리 상태)**:
  - 총 65개 테스트 중 **44개 통과(PASSED)**, **21개 스킵(SKIPPED)**, **0개 실패(FAILED)**.
  - 스킵된 21개 테스트는 PostgreSQL 라이브 연결이 필요한 통합 테스트이며, 비밀번호 기본값 제거에 따라 DB 자격증명 환경변수(`WAR_ALARM_TEST_DATABASE_URL`) 주입 시에만 실행되도록 격리 보호됨. 스킵 테스트는 통과로 간주하지 않음.
- **DB 스키마 정합성 (`alembic check`)**:
  - `alembic heads` 확인 결과 최신 리비전 `0003_t04_record_normalization` 정합 확인.
  - DB 연결 자격증명 미주입 상태에서는 live DB에 연결하는 `alembic check`가 검증 불가(스키마 접근 인증 차단)로 기록됨.
