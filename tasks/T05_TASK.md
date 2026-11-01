# Task 05: 사건 병합(Incident Linking) 및 3축 평가 규칙 엔진(Rule Engine)

- **Task ID**: `T05`
- **상태**: `DONE` (구현 및 PostgreSQL 통합 검증 완료)
- **선행 조건**: `T01` (DB 모델 및 기본 큐 쿼리), `T02` (수집기 및 정규화 입력), `T03` (체크포인트 및 출처 상태), `T04` (영속 처리 큐 및 원본 레코드 정규화) 완료됨
- **후속 연계**: `T06` (알림 발송 아웃박스 워커 및 다채널 전송 연동)

---

## 1. 구현 목표

1. **사건 병합 및 연계 파이프라인 (Incident Linking Pipeline)**
   - T04에서 정규화된 `source_records.normalized_payload`(`NormalizedIncidentCandidate`)를 읽어 사건과의 연관성 판정.
   - 시간 윈도우(Time Window: `observed_at`/`event_time` 기준 ±2~6시간), 지리적 지역(`region`/`primary_region`), 사건 유형/키워드 유사도에 기반한 결정적 병합 휴리스틱 적용.
   - 매칭 성공 시: 기존 활성 사건(`Incident.status = ACTIVE`)에 `IncidentSource` 다대다 링크 추가(`link_reason` 명시), `last_observed_at`, `representative_title`, `summary` 등 최신화.
   - 매칭 실패 시: 신규 `Incident` 생성(`ACTIVE` 상태) 및 최초 `IncidentSource` 링크 원자적 생성.

2. **3축 평가 규칙 엔진 (3-Axis Rule Engine)**
   - 입력: `Incident` 정보 및 연결된 모든 `SourceRecord`/`Source` 메타데이터.
   - **축 1: 사실 확인 상태 (`VerificationStatus`)**
     * `OFFICIAL_CONFIRMED`: 지정된 공식 출처(`is_official=True`)의 레코드가 1개 이상 연결된 경우.
     * `MULTI_SOURCE_CONFIRMED`: 서로 다른 복수 출처(`source_id` 2개 이상)의 레코드가 교차 연결된 경우.
     * `SINGLE_SOURCE`: 단일 비공식 출처에서만 보고된 경우.
     * `UNVERIFIED`: 출처 신뢰도가 낮거나 교차 검증되지 않은 초기 정보.
   - **축 2: 위기 심각도 (`SeverityLevel`)**
     * `CRITICAL`: 공습경보, 미사일 발사, 주민 대피령, 방사능 누출, 적 침투 등 즉각적 생명 위험.
     * `HIGH`: 군사 충돌 징후, 경계경보, 화력 도발, 군 이동 등 고조된 위기.
     * `CAUTION`: 훈련, 통신 장애, 이동 제한 권고, 주의보.
     * `INFO`: 단순 상황 보고, 평시 공지, 일반 뉴스.
   - **축 3: 조치 액션 (`AssessmentAction`)**
     * `URGENT_ALERT`: 긴급 즉시 경보 (OFFICIAL_CONFIRMED + CRITICAL, 또는 MULTI_SOURCE + CRITICAL 등).
     * `STANDARD_ALERT`: 일반 알림 (HIGH 심각도 또는 단일 공식 출처 경보 등).
     * `OPERATOR_REVIEW`: 사실 확인 모호 또는 중요도 대비 출처 신뢰도 미달 시 수동 검토 대기.
     * `LOG_ONLY`: 기록 보관 (INFO 또는 단순 상황 보고).

3. **평가 이력(`EventAssessment`) 및 아웃박스(`AlertOutbox`) 원자적 영속화**
   - 규칙 평가 결과는 `EventAssessment` 테이블에 버전 정보(`rule_id`, `rule_version`), 판정 사유(`decision_reason`), 일치 조건(`matched_conditions`), 평가 시각과 함께 영속화.
   - 조치 액션이 `STANDARD_ALERT` 또는 `URGENT_ALERT`인 경우 동일 DB 트랜잭션 내에서 `AlertOutbox` 레코드 생성 (Blueprint Section 6.3 & 7.1).
   - `compute_alert_idempotency_key`를 사용해 동일 사건·채널·액션·정책버전·상태변경(`initial` 또는 `escalation:from->to`)에 대해 중복 알림 방지 멱등키 보장.

4. **사건 라이프사이클 및 에스컬레이션 관리**
   - 신규 출처 레코드 추가로 인해 심각도가 격상(`CAUTION` -> `CRITICAL`)되거나 확인 상태가 승격(`SINGLE_SOURCE` -> `OFFICIAL_CONFIRMED`)될 때 에스컬레이션 감지 및 신규 경보 큐잉.
   - 사건 상태 전이(`ACTIVE`, `RESOLVED`, `SUPERSEDED`) 라이프사이클 관리.

---

## 2. 대상 파일 후보

- `src/war_alarm/engine/base.py`: 규칙 정의 모델, 규칙 엔진 인터페이스 및 평가 DTO
- `src/war_alarm/engine/rules.py`: 결정론적 3축 평가 규칙 카탈로그 (공식/다중출처/위기 키워드 매핑)
- `src/war_alarm/engine/evaluator.py`: 규칙 조건 매칭 및 `AssessmentDecision` 도출 평가기
- `src/war_alarm/engine/linker.py`: 시간·지역·키워드 기반 사건 병합/신규 생성기
- `src/war_alarm/engine/service.py`: T04 정규화 데이터 소비 -> 병합 -> 평가 -> 아웃박스 적재 오케스트레이션 서비스
- `src/war_alarm/engine/__init__.py`: 패키지 심볼 export
- `src/war_alarm/db/repositories.py`: 사건 병합, `EventAssessment` 저장, `AlertOutbox` 멱등 생성 트랜잭션 함수 보강
- `tests/test_engine_and_linking.py`: 사건 병합, 3축 규칙 평가, 에스컬레이션 멱등성 단위 및 통합 테스트

---

## 3. 테스트 및 완료 조건

1. 동일 지역 및 시간 윈도우(±2시간) 내의 정규화 레코드가 기존 활성 사건(`Incident`)에 정확히 병합되는가?
2. 시간 윈도우를 벗어나거나 지역/유형이 상이한 경우 신규 사건으로 분리 생성되는가?
3. 공식 출처 레코드 유입 시 `VerificationStatus`가 `OFFICIAL_CONFIRMED`로 정확히 판정되는가?
4. 서로 다른 출처 2개 이상 유입 시 `MULTI_SOURCE_CONFIRMED`로 승격되는가?
5. `CRITICAL` 키워드 감지 시 심각도 및 조치 액션(`URGENT_ALERT`)이 매트릭스에 따라 올바르게 결정되는가?
6. 평가 결과(`EventAssessment`)와 알림(`AlertOutbox`)이 동일 DB 트랜잭션에서 원자적으로 커밋되는가?
7. 동일 사건에 대해 중복 평가가 발생하더라도 `idempotency_key`에 의해 중복 알림 적재가 차단되는가?
8. 심각도 격상(에스컬레이션) 시 고유한 `change_identifier`를 통해 후속 상위 알림이 정상 발행되는가?
9. 기존 T01~T04 오프라인 단위 테스트(44개) 및 전체 테스트 스위트가 회귀 없이 모두 통과하는가?

---

## 4. 제약사항 및 작업 규칙

1. 외부 네트워크(인터넷)나 비결정론적 외부 LLM API에 의존하지 않고, 완전히 결정적인(Deterministic) 규칙과 알고리즘으로 구현한다.
2. 사용자 승인 전에는 코드를 생성하거나 수정하지 않는다.
3. 테스트는 실제 외부 인프라에 의존하지 않는 독립적인 단위 테스트 및 mock/fixture를 우선 사용한다.
4. DB 스키마 변경이 필요한 경우 사전에 구체적인 제안을 제시하고 승인을 득한 후 진행한다.
