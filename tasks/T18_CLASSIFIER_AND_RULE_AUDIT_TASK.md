# T18 Task: 규칙 기반 분류 전면 점검 및 AI 2중 검사(Dual-Check) 아키텍처 개편

- **작성일**: 2026-11-23
- **목적**: 단순 키워드 누락/과탐에 의존하던 분류 파이프라인을 **고정밀 1차 규칙 프리필터 + LLM(AI) 2중 검증 게이트 + 쿼터 보호/백필 구조**로 전면 개편하여 오탐(False Positive)과 미탐(False Negative)을 동시에 제거한다.

---

## 1. 운영 DB 실측 진단 (As-Is 문제점)

2026-11-23 운영 Docker PostgreSQL 조회 결과 확인된 구조적 결함:

1. **AI(LLM) 판독률 0.6% (`1,892건 중 11건만 AI 적용, 1,881건 규칙 폴백`)**
   - `worker`가 모든 RSS 일반 기사(연예·정치·사회 가십 포함)에 대해 `classify_batch`를 무차별 호출하면서 Gemini 일일 무료 할당량을 빠르게 소진 (`HTTP 429 quota exhausted`, 쿨다운 `62,346s` ≈ 17시간).
   - 쿨다운 진입 이후 신규 기사는 전부 규칙 기반(`normalizer.py` + `rules.py`) 단독 폴백으로만 처리됨.
2. **과탐(False Positive) 문제**
   - `ai_classification == null`인 상태에서 본문 내 모호 단어(예: 순찰차 `"사이렌"`, 비유적 `"폭탄"`/`"공습"`, 과거 사건 재판 기사 등)가 `_CRISIS_TAXONOMY` 및 `rules.py` 폴백을 타며 **수능 수험생 호송 미담(`id=1308`)이 `air_raid` / `HIGH`로 승격**됨.
3. **미탐(False Negative) 및 필터 누락 문제 (`사이버/정보유출`)**
   - `_CRISIS_TAXONOMY`의 `cyber_attack` 키워드에 `"사이버 공격"`, `"랜섬웨어"`, `"디도스 공격"` 등만 있어 실제 해킹·개인정보 유출 기사들이 누락됨:
     - `[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출` (`id=1388`) → `general_alert` / `info`로 오분류
     - `개보위, '150만명 정보 유출' 한전 현장조사 착수` (`id=1743`, `1276`) → `general_alert` / `info`로 오분류
     - `"北해킹조직 AI 활용 일상화…사이버공격 역량 커질 것"` → `general_alert`로 오분류
   - 또한 `cyber_attack`으로 잡힌 23건 중 **17건(74%)이 `severity='info'`** 로 분류되어, 대시보드 기본 필터(`include_info=false`)에서는 `7일` 검색 시에도 노출되지 않음.

---

## 2. 개편 범위 및 세부 작업 (To-Do)

### Step 1. 규칙 기반 1차 필터 & 카테고리 키워드 대대적 점검
대상 파일: `src/war_alarm/pipeline/normalizer.py`, `src/war_alarm/engine/rules.py`

- [x] **15개 전 카테고리(`_CRISIS_TAXONOMY`) 과탐 단어 전수 감사**
  - 문맥 없이 단독 매칭 시 오탐을 유발하는 일반어 제거/문맥화:
    - `air_raid`: 단독 `"사이렌"`/`"siren"` 금지 (이미 제거됨 — `"민방위 사이렌"`/`"공습 사이렌"`만 허용)
    - `missile` / `border_clash` / `nuclear_cbrn` / `market_shock` / `major_fire` 등 전 카테고리에서 정치·스포츠·연예 비유(`"핵폭탄급 발언"`, `"미사일 슈팅"`, `"물가 폭등"`, `"인기 폭발"` 등) 및 과거 판결·추모·단순 경찰/구급 이송 사례 차단 정규식 강화.
- [x] **미탐 키워드 및 심각도 기준 보강 (`cyber_attack` 중심)**
  - `cyber_attack` 키워드 보강: `"해킹"`, `"개인정보 유출"`, `"정보 유출"`, `"데이터 유출"`, `"계정 탈취"`, `"침해사고"`, `"보안 사고"`, `"전산 마비"`, `"시스템 마비"`, `"data breach"`, `"credential theft"`, `"cyber intrusion"` 등 (단, `"기밀 유출"`, `"공천 문건 유출"`, `"답안지 유출"` 등 정치/입시/스포일러 유출 제외 정규식 동반 적용).
  - `rules.py` 사이버 심각도 캘리브레이션: 단순 보안 권고는 `INFO`/`CAUTION`으로 유지하되, **실제 침해·대규모 유출(수천~수백만 명), 금융/통신/전력/국방/의료기관 해킹, 국가배후(라자루스 등) 공격**은 최소 `CAUTION` 또는 `HIGH`로 평가해 기본 화면(`include_info=false`)에서도 즉시 확인되도록 개선.
- [x] **강력한 1차 비안보 프리필터 (`should_classify_candidate`)**
  - 연예/스포츠/정치 정쟁/단순 가십/부동산·입시·미담 기사를 LLM 호출 **전 단계**에서 확실히 걸러 `llm_enabled=True`일 때 **무료 API 할당량 소모를 70% 이상 절감**.

### Step 2. AI 2중 검사(Dual-Check) & 할당량 보호 아키텍처
대상 파일: `src/war_alarm/pipeline/worker.py`, `src/war_alarm/pipeline/classifier/chain.py`, `src/war_alarm/pipeline/classifier/gemini.py`, `src/war_alarm/pipeline/classifier/overlay.py`

- [x] **우선순위 기반 LLM 호출 예산 관리 (Quota-Aware Routing)**
  - 1차 규칙이 명백히 `non_security_lifestyle` / `historical_event` / `digest`로 거른 항목은 LLM 호출 스킵.
  - **1순위(필수 2중 검사)**: `high`/`critical` 승격 후보, 지도 마킹(`map_eligible=True`) 후보, 모호한 `general_alert` 중 안보/사이버/재난 키워드 포함 기사.
  - **2순위(잔여 쿼터)**: 일반 `caution`/`info` 후보.
- [x] **AI 미검증 폴백 상한 가드 (Fail-Safe Cap)**
  - `ai_classification is None`(LLM 장애/429 쿨다운 상태)인 규칙 단독 판정만으로 `HIGH` / `CRITICAL` 경보 및 긴급 알림을 발송할 때는 **공식 소스(합참·기상청·행안부·국방부 등) 또는 복수 출처 교차 확인**이 있는 경우만 허용하고, 단일 언론사 규칙 폴백은 상한을 `CAUTION`으로 캡하거나 AI 검증 대기 플래그(`needs_ai_review`) 부여.
- [x] **쿨다운/백업 모델 개선 및 미검증 건 백필(Backfill)**
  - `chain.py`에서 일일 한도(`429`) 발생 시 모델별(예: `gemini-3.5-flash-lite` vs `gemini-3.6-flash` vs 설정된 백업 무료 API) 쿼터를 분리 관리하고 17시간 단일 락 대신 짧은 지수 백오프 + 백업 프로바이더 폴백 지원.
  - CLI 커맨드 추가 검토: `war-alarm incidents backfill-ai --hours 168` (AI 쿨다운 해제 후 `ai_classification IS NULL` 주요 후보를 소급 재판독).

### Step 3. 검증 데이터셋 구축 및 회귀 테스트
대상 파일: `tests/test_false_positive_safety_net.py`, `tests/test_t15_scope_disaster_and_admin_split.py`, `tests/test_llm_classifier_pipeline.py`

- [x] 실제 운영에서 수집된 **오탐 사례**(삼수생 순찰차 사이렌, 맥컬리 컬킨, 정치적 기밀 유출, 안전공업 화재 기소 등) + **미탐 사례**(삼성증권 해킹 8,241명 유출, 한전 150만명 개인정보 유출, 북한 라자루스 해킹 등) **30건+ 골든 벤치마크 테스트셋** 추가.
- [x] 전체 게이트 검증: `.venv/bin/python scripts/verify_all.py` + PostgreSQL 16 `pytest` 전 통과 후 운영 DB `war-alarm incidents recalculate-map --apply` 재반영.

---

## 3. 참고: 7일치 데이터 보관 여부 확인 결과
- DB(`source_records` / `incidents`)에서 7일치 데이터는 삭제되지 않고 정상 보관 중(`2026-11-17`~`2026-11-23`, 원문 1,892건 / 사건 1,796건).
- `마켓컬리` 기사가 현재 7일치에서 안 보인 이유는 (1) 현재 도커 Postgres DB에 마켓컬리 원문 자체가 없고(`컬리` 검색 시 맥컬리 컬킨 1건만 존재 — 이전 로컬 DB/테스트 환경 기록과 분리됨), (2) 유사 정보유출 기사(삼성증권·한전 등)도 위 `cyber_attack` 키워드 누락 + `severity='info'`(`include_info=false` 기본 숨김) 때문에 사이버 필터에 걸리지 않았기 때문임.
