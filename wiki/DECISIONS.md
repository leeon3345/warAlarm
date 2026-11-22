# WAR-ALARM 아키텍처 결정 기록 (DECISIONS)

양식: `wiki/PROJECT_GUIDELINE.md` 제13.4절. 새 세션은 기존 결정을 임의로 변경하지 않으며, 변경이 필요하면 새 ADR을 `Proposed`로 추가하고 사용자 승인을 받습니다.

---

## ADR-0001: PostgreSQL 영속 큐와 CAS 펜싱 기반 알림 아웃박스

- 상태: Accepted
- 날짜: 2026-11-06 (기록일; T04·T06 구현 시 채택)
- 맥락: 1 OCPU / 6 GB 단일 VM에서 별도 메시지 브로커(Redis/RabbitMQ) 운영은 메모리·운영 부담이 크다. 동시에 프로세스 크래시·VM 재시작 후에도 미처리 레코드와 알림이 유실되거나 중복 발송되면 안 된다(우선순위: 무손실 → 중복 억제).
- 선택한 결정: PostgreSQL을 작업 큐로 사용한다. 미처리 레코드와 `alert_outbox`는 `FOR UPDATE SKIP LOCKED`로 선점하고, `locked_until` 리스 + `claim_generation` 세대 번호로 2단계 CAS(Compare-And-Set) 갱신을 수행한다. 사건 판정과 아웃박스 적재는 같은 트랜잭션에서 커밋한다. 상태 전이는 `pending → processing → sent / retry_wait → dead_letter`.
- 고려한 대안: Redis Streams/RabbitMQ, 인메모리 큐 + 주기적 스냅샷, 판정 직후 즉시 외부 발송.
- 선택 이유: 추가 인프라 없이 트랜잭션 원자성을 그대로 활용할 수 있고, 리스 만료 회수로 고아 작업을 자동 복구한다.
- 장점: 외부 의존성 0, 백업 하나로 큐 상태까지 복구, 재시작 후 자동 재개, stale 워커의 지연 커밋을 세대 번호로 차단.
- 단점 및 위험: 고처리량에는 부적합(폴링 비용), 외부 API 전송과 DB 커밋 사이 응답 유실 시 "최소 1회" 의미론 → 수신 측 중복 가능성이 0은 아니다(제7.2절). `alert_lock_timeout_sec`는 최악 HTTP 소요 + 안전 마진 이상이어야 한다(`Settings` 검증).
- 승인자: 프로젝트 사용자 (T04·T06 구현 승인 및 커밋 `0826537`, `d6ca711`)

## ADR-0002: SSRF 방어 하트비트 URL 검증과 Zero-PII 하트비트

- 상태: Accepted
- 날짜: 2026-11-06 (기록일; T08 구현 시 채택)
- 맥락: 하트비트 URL은 설정으로 주입되며, 잘못된 설정으로 내부망(메타데이터 엔드포인트, 루프백, 사설 대역)이나 임의 호스트에 요청이 갈 수 있다. 하트비트는 외부 장애 영역으로 나가므로 비밀·원문 데이터가 섞이면 안 된다(제8.2절).
- 선택한 결정: 하트비트 URL은 시작 시점(`Settings` 검증기)과 전송 경로에서 `monitoring/security.py: validate_heartbeat_url`로 검증한다 — HTTPS·표준 포트(443)만 허용(평문 HTTP는 `testing` 환경 예외만), `user:password@`·프래그먼트·제어 문자 거부, IP 리터럴 목적지 거부(승인된 FQDN 필수, 금지 대역 차단), 제공자별 호스트 허용 목록(Healthchecks.io / Better Stack)과 경로 형식 검증. 하트비트 페이로드는 고정 스키마(`HeartbeatStatusPayload`)의 상태 코드·카운터만 포함하고, 비밀·URL 토큰·원문·PII는 포함하지 않는다. 비밀은 `SecretStr`로 보관하고 로그는 마스킹한다.
- 고려한 대안: 무검증 httpx 호출, 외부 감시 측이 메인 VM을 폴링(인바운드 개방 필요), 상세 진단 정보를 하트비트에 포함.
- 선택 이유: 아웃바운드 단방향 통신만으로 Dead Man's Switch를 구성해 인바운드 공격면을 만들지 않는다.
- 장점: 설정 오류 기반 SSRF 차단, 외부 감시 업체 유출 시에도 민감정보 노출 없음, 레이트 리미트(최소 12초) 준수.
- 단점 및 위험: 허용 목록 외 제공자 추가 시 코드 변경 필요, 하트비트만으로는 원인 진단 정보가 제한적(내부 대시보드·로그로 보완). 본 ADR의 검증 범위는 하트비트 URL이며, 수집기(Collector) HTTP 클라이언트는 `follow_redirects=True`로 동작하므로 수집 출처 URL은 운영자가 승인한 목록으로만 관리해야 한다.
- 승인자: 프로젝트 사용자 (T08 구현 승인 및 커밋 `54fae47`)

## ADR-0003: HKDF / AES-256-GCM 백업 암호화와 `pg_control_system()` 클러스터 격리

- 상태: Accepted
- 날짜: 2026-11-06 (기록일; T09 구현 시 채택)
- 맥락: 백업은 별도 장애 영역(SFTP)에 보관되므로 저장소 유출에 대비한 암호화가 필요하다. 또한 월 1회 복구 드릴이 실수로 운영 DB를 덮어쓰면 치명적이다. DB 이름·호스트명 비교만으로는 별칭·포트포워딩·DNS로 우회될 수 있다.
- 선택한 결정: 마스터 키(32바이트)에서 HKDF로 백업별 데이터 키를 파생하고 AES-256-GCM 스트리밍 청크 암호화(인증 태그로 무결성 검증)를 적용한다. `key_id` 기반 키링으로 키 교체 후 과거 백업도 복호화한다. 복구 드릴은 접속 대상의 `pg_control_system().system_identifier`가 승인된 드릴 클러스터 ID와 일치하고 운영 클러스터 ID와 불일치할 때만 진행한다. `Settings`는 운영/테스트/드릴 URL의 동일 서버 지정을 시작 시점에 거부한다.
- 고려한 대안: GPG 대칭 암호화, 저장소 측 암호화만 사용, DB 이름 접두사 검사만으로 드릴 대상 판별, `war_alarm.instance_role` GUC 표식 신뢰.
- 선택 이유: 클러스터 시스템 식별자는 initdb 시 생성되어 위조·별칭이 어렵고, 표준 라이브러리(`cryptography`)로 감사 가능한 구현을 유지한다.
- 장점: 저장소 유출 시 기밀성·무결성 보장, 키 교체 지원, 운영 DB 오복원 원천 차단.
- 단점 및 위험: 마스터 키 분실 시 모든 백업 복구 불가 → 키를 백업과 다른 장소에 보관해야 한다(제9.2절). 드릴 전용 PostgreSQL 인스턴스(예: 5433)가 추가로 필요하다. 라이브 PostgreSQL 복원 테스트는 아직 미검증(skip).
- 승인자: 프로젝트 사용자 (T09 구현 승인 및 커밋 `5e5c88e`)

## ADR-0004: 비차단 오케스트레이터와 `next_run_at` 선행 전진

- 상태: Accepted
- 날짜: 2026-11-06 (기록일; T10 구현 시 채택)
- 맥락: 백업(수 분), 복구 드릴(수 분~수십 분), Watchdog(60초 주기)이 한 프로세스에서 스케줄링된다. 긴 작업이 Watchdog을 막으면 장애 신호가 지연되고, 작업 지연 후 밀린 실행이 한꺼번에 몰리면(catch-up storm) 단일 VM 자원을 고갈시킨다.
- 선택한 결정: `PipelineOrchestrator.tick()`은 실행 시점에 각 잡의 `next_run_at`을 **먼저** 다음 주기로 전진시킨 뒤 잡을 별도 스레드로 디스패치한다(비차단). 같은 잡은 실행 중이면 중복 디스패치하지 않으며, 백업은 파일 락으로 프로세스 간 경합을 막는다. 종료 시 `scheduler_shutdown_timeout_sec` 예산 내에서 협조적으로 드레인한다.
- 고려한 대안: 순차 실행 루프, cron + 개별 CLI, Celery beat/APScheduler 도입, 완료 시점 기준 다음 실행 계산.
- 선택 이유: 추가 의존성 없이 Watchdog 주기를 보장하고, 누락된 주기는 건너뛰어 폭주를 방지한다.
- 장점: 긴 작업이 감시를 막지 않음, 재시작·지연 시 스킵 폭주 없음, 백업 간격 ≤ 24h 검증으로 `BACKUP_STALE` 임계와 정합.
- 단점 및 위험: 단일 프로세스 내 스레드 모델이라 프로세스 크래시 시 진행 중 작업은 다음 주기에 재시도된다. 누락 주기를 소급 실행하지 않으므로 RPO는 최대 1주기(6시간) + 지연이다.
- 승인자: 프로젝트 사용자 (T10 구현 승인 및 커밋 `a1727b4`)

## ADR-0005: 이벤트 클러스터 영속화와 클러스터 단위 알림 중복 억제 (B'''-3)

- 상태: **Proposed** — 사용자 승인 대기. 구현하지 않았다.
- 날짜: 2026-11-08 (B''' 설계 세션)
- 맥락:
  - 현재 사건 단위는 두 계층으로 갈라져 있다. 저장 시점에는 `IncidentLinker`(기본 창 2h, 병합 임계 0.55)가 `incidents` 행을 만들고, 읽기 시점에는 지도 API가 호출마다 `EventClusterer`(앵커창 12h, 제목 n-gram 0.60)로 전부 재계산한다.
  - 측정(`scripts/analyze_linker_vs_cluster.py`, Yonhap 83건 fixture): source_records 83 → linker Incident 80개 → 지도 클러스터 6개. 지도 클러스터 4개가 각각 복수 Incident를 흡수하고, 지도 관련 Incident 4개(#79, #58, #39, #27)는 자기 마커를 갖지 못한다.
  - 클러스터는 호출마다 재계산되므로 ID도, 이력도, 운영자 검토 상태를 저장할 자리도 없다. 임계값을 바꾸면 과거 마커가 소급 재편되고 감사 추적이 불가능하다.
  - 알림도 Incident 단위로 나간다. 측정(`scripts/analyze_cluster_alert_suppression.py`, 출처를 공식으로 가정한 반사실 재생): 같은 사건인 #79/#77, #39/#35, #27/#24가 각각 Incident 2개로 갈라져 디스코드 알림이 2번씩 나간다(총 12회).
- 선택한 결정:
  1. **스키마**: `event_clusters` 테이블 1개와 `incidents.cluster_id`(nullable FK) 컬럼만 추가한다. `event_cluster_members` 테이블과 `reviewed_by` 컬럼은 만들지 않는다.
     - `event_clusters`: `id`(surrogate PK, 대표 기사가 바뀌어도 불변), `incident_type`, `representative_incident_id`, `representative_title`, `summary`, `region`, `anchor_timestamp`(불변), `first_observed_at`, `last_observed_at`, `weapons`(JSON), `map_eligible`, `map_exclusion_reason`, `article_count`, `source_count`, `dispatched_action`, `dispatched_severity`, `dispatched_verification`(발송 등급 high-water mark), `policy_version`, `status`(`open` / `closed`), `reviewed_at`, `created_at`, `updated_at`.
  2. **배정은 한 번 하면 고정**: Incident를 저장한 직후 같은 트랜잭션에서 `cluster_id`를 배정한다. 이미 배정된 Incident는 다른 클러스터로 옮기지 않는다(`cluster_id`는 한 번 설정되면 재계산 명령 외에는 변경 금지).
  3. **앵커 시각은 옮기지 않는다**: 늦게 도착한 기사가 기존 클러스터에 붙을 때 `anchor_timestamp`는 그대로 둔다. 표시용 `first_observed_at`/`last_observed_at`만 넓힌다. 근거: 앵커를 옮기면 12h 창이 연쇄 확장되어 B''-1이 금지한 체인 확장이 되살아난다.
  4. **재계산은 명시적 관리 명령으로만**: `policy_version`이 바뀔 때만 `war-alarm clusters recompute` 형태의 명령으로 실행한다. 기존 클러스터는 `status='closed'`로 닫고 새 `id`를 발급하며, 기존 `id`를 재사용하지 않는다. 재계산은 `incidents.cluster_id`를 새 ID로 다시 쓴다.
  5. **클러스터 단위 알림 중복 억제**: 발송 등급을 `(action_rank, severity_rank, verification_rank)` 튜플로 정의하고(`log_only`<`operator_review`<`standard_alert`<`urgent_alert`), 클러스터의 high-water mark보다 **엄격히 클 때만** 발송한다. `OPERATOR_REVIEW`도 이 규칙으로 클러스터당 1회만 나간다. 기존 Incident 단위 `compute_escalation_identifier`는 그대로 두고, 그 뒤에 클러스터 게이트를 한 단 더 둔다.
- 고려한 대안:
  - (a) 클러스터링을 linker(저장 시점)로 이전하고 `incident_link_window_hours`를 2→12로 확대: B''-1의 최고 점수 선택·순서 독립성이 깨지고, T05 전체 회귀 범위가 측정 불가.
  - `event_cluster_members` 조인 테이블 유지: 한 Incident가 한 클러스터에만 속하므로 `incidents.cluster_id` 하나로 충분하다.
  - 앵커 시각을 가장 이른 기사로 소급 이동: 체인 확장 위험(위 3번).
  - 알림 억제를 action 등급만으로 판정: `standard_alert@caution` → `standard_alert@high` 상향을 놓친다.
- 선택 이유: linker와 기존 T05 테스트를 건드리지 않으면서 클러스터에 영속 ID·검토 상태·발송 이력을 부여하고, 같은 사건의 중복 알림을 차단한다.
- 장점:
  - linker 미변경 → 기존 398개 테스트(PostgreSQL 포함) 영향 없음.
  - 클러스터가 영속 ID를 가져 알림 payload가 참조할 수 있고 `reviewed_at`을 저장할 수 있다.
  - 측정상 알림 12회 → 8회, 감시 대상 3개 사건이 각각 2회 → 1회.
  - 지도 API가 O(n²) 재계산 → 단순 조회.
  - `policy_version`으로 임계값 변경 전후를 구분하고 소급 재편을 막는다.
- 단점 및 위험:
  - **순서 의존성(가장 큰 위험)**: 측정 결과 현재 읽기 시점 배치 클러스터링은 10회 셔플에서 결과가 바뀌지 않지만(순서 독립), 본 설계의 증분 배정은 **10회 중 5회에서 결과가 달라진다**. 어느 기사가 먼저 도착하느냐가 12h 앵커를 고정하기 때문이다. 예: #73이 #79/#77보다 먼저 도착하면 `{73},{77,79}` → `{73,77,79}` 또는 `{79},{73,77}`로 바뀐다. 즉 "배정 1회 고정 + 앵커 불변"은 결정론을 포기하는 대가를 치른다.
  - linker 자체도 순서 의존적이다(10회 중 2회 변동: `{48},{49,50}` → `{48,49,50}`), 따라서 증분 배정은 그 위에 2차 순서 의존을 더한다.
  - Incident와 Cluster 두 계층을 계속 유지해야 한다(단, 이제 명시적).
  - 디제스트(헤드라인 모음) 기사는 클러스터를 갖지 않는다. 측정에서 #38 디제스트가 Incident 단위로 `urgent_alert`를 발송했고, 클러스터 게이트는 이를 억제하지 못한다. 별도 처리 필요.
  - 테이블 1개 + 컬럼 1개 마이그레이션, 그리고 배정 시점과 Incident 생성 시점 사이의 경합 처리(권고: 같은 트랜잭션 + `canonical_root` advisory lock 재사용)가 필요하다.
- 승인자: (미승인 — 사용자 승인 대기)

## ADR-0006: httpx 직접 호출 기반 Gemini Free Tier 배치 분류기 및 Fail-Open 아키텍처 (T14)

- 상태: Accepted
- 날짜: 2026-11-20 (T14-0 설계 확정 시 채택)
- 맥락:
  - 기존 규칙 기반 정규화([normalizer.py](../src/war_alarm/pipeline/normalizer.py))는 기사 본문 전체 단순 문자열 매칭 및 `report_kind` 기본값 `"event"` 처리로 인해 70년 전 6·25 전사 미군 유해 발굴 기사(`HIGH`)나 비안보 인물·생활 기사(김정은 딸 스키 등)가 위기 지도 마커로 오탐되는 한계가 있다.
  - 또한 한반도 위기 지표에 더해 4대 위험 분야(전쟁·질병·사이버·금융)와 국제 정세 맥락으로 확장하고, 로컬 노트북 상시 구동 부담 없이 무료 티어 API만으로 운영해야 하며, 최종 과제 요건상 추가 패키지·라이선스 리스크와 시크릿 유출 위험을 최소화해야 한다.
- 선택한 결정:
  1. **추가 SDK 없는 `httpx` REST 직접 호출**: `google-genai` 등 신규 패키지 설치 없이 기존 `httpx`(BSD-3-Clause)로 `https://generativelanguage.googleapis.com/v1/interactions`를 직접 호출한다.
  2. **Google Gemini Free Tier 단일 1차 적용 + 확장 가능한 체인 추상화**: `gemini-3.5-flash-lite` + `store=false` + `response_format` JSON Schema 강제를 기본 구성으로 먼저 적용하고, `BaseArticleClassifier` + `FallbackClassifierChain` 인터페이스로 추후 `Groq` 등 보조 무료 프로바이더를 코드 변경 없이 꽂을 수 있게 유지한다.
  3. **배치 묶음 + SHA-256 캐시 + DB 트랜잭션 외부 실행**: 기사 10~15건(제목 + 리드 220자)을 1회 요청으로 묶어 무료 RPD/RPM 한도 내에서 동작하고, `FOR UPDATE SKIP LOCKED` 트랜잭션 밖에서 외부 HTTP 호출을 수행한 뒤 레코드별로 커밋한다.
  4. **Fail-Open + 이중 안전망 + 시크릿 격리**: API 키 미설정(`WAR_ALARM_LLM_ENABLED=false` 기본), 429 한도 초과, 타임아웃 시 즉시 기존 규칙 엔진 안전망으로 폴백하며, API 키는 `SecretStr` + `x-goog-api-key` 헤더로만 전송(URL 쿼리 금지)하고 `sanitize_error_message()`로 로그·DB 마스킹하며 `tinyproxy` allowlist(`^generativelanguage\.googleapis\.com$`)를 통해 사설 VM 아웃바운드 통제를 유지한다.
- 고려한 대안:
  - 공식 `google-genai` SDK 추가: 스키마 바인딩은 편하나 의존성·이미지 크기·`THIRD_PARTY.md` 검증 표면이 증가함.
  - 로컬 노트북 Ollama/vLLM 상시 구동: 노트북 상시 가동 및 리소스 부담으로 사용자 환경에 부적합.
  - 복수 무료 LLM 동시 구축(Gemini + Groq): 초기 복잡도가 높아 Google 단일 경로 안정화 후 부족 시 확장으로 단계화함.
- 선택 이유: 의존성 0건 추가와 기존 NCP 사설 프록시(`tinyproxy`)·시크릿 위생 규율(`Gitleaks`/Checkov)을 유지하면서도 오탐 차단과 4대 분야·국제 정세 분류 정확도를 확보할 수 있다.
- 장점:
  - `pyproject.toml` 및 컨테이너 의존성 불변, 오프라인 단위 테스트(`WAR_ALARM_LLM_ENABLED=false`) 100% 유지.
  - 1회 배치 호출(최대 15건) + 7일 SHA-256 캐시로 무료 티어 일일 할당량(400회/일 기준 최대 6,000건/일) 여유 확보.
  - 외부 API 장애 시에도 파이프라인과 3축 검증 매트릭스(`R001~R005`)가 무중단 동작.
- 단점 및 위험:
  - 무료 티어 정책 변동 및 동적 RPM/RPD 제한 가능성 → 429 쿨다운 서킷 브레이커 + 규칙 안전망 폴백으로 완화하며, 필요 시 `llm_providers`에 `groq` 추가 예정.
  - 직접 REST 호출이므로 Gemini Interactions API 스키마 변경 시 응답 파서 단위 테스트와 연동 점검이 필요함.
- 승인자: 프로젝트 사용자 (직접 호출 및 Task 분할 진행 승인)
