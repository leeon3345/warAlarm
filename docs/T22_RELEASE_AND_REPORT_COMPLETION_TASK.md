# T22 Task: 최종 코드 병합 + 리포트·시나리오·제출물 완성 (배포 전 단계)

- **작성일**: 2026-11-26
- **목적**: 배포·실측을 뺀 나머지 채점 항목을 지금 채운다. 그러면 실측 당일에는 값만 넣으면 된다.
- **기준 문서**: `기말과제_안내서` §1·§4·§6. 채점은 충족(전부) / 부분(절반) / 미충족(0)의 3단계이고, **근거 없이 설명만 있으면 0점**이다.
- **현재 상태 (2026-11-26 점검)**
  - 앱 기능은 과제에 충분하다. T21 브랜치 기준 pytest(PG 제외) 747 passed, ruff 통과, Leaflet 자체 호스팅, unpkg 제거 완료.
  - `docs/REPORT.md`는 176줄 초안이다. 안내서 권장 분량은 본문 10~30쪽.
  - **빠진 것**: 아키텍처·워크플로우 도식 0개, 규모 가정, 수치 목표 표(SLO), SPOF 표, 비용 추정, 확장 위험, T20·T21 차별점 기능 설명, `scenarios/` 폴더, `REPORT.pdf`, 제출 패키징.
- **바꾸지 않는 것**: `terraform/`과 `deploy/`의 동작, 실제 `.env`, 리포트의 `[실측 대기]` 자리(실측 후 사람이 채운다)

---

## Step 1. 최종 코드 main 병합 + 배포용 태그 (1h)

> 실측 전에 UI 작업이 끝났으므로, **최종 코드로 한 번만 배포하고 측정한다.** 두 번 배포하지 않기 위해서다. `measure-freeze-2026-11-r2`는 쓰지 않는다(지우지는 않는다).

- [ ] 병합 전 정리
  - 메인 체크아웃에 추적되지 않은 `docs/T20_UX_AND_SENSOR_INSIGHT_TASK.md`, `docs/T21_BROWSER_COMPAT_AND_MARITIME_ANALYSIS_TASK.md`, `docs/T22_RELEASE_AND_REPORT_COMPLETION_TASK.md`가 있다.
  - 브랜치에 커밋된 사본과 내용을 비교한다. 같으면 스크래치로 옮기고, 다르면 브랜치 쪽에 병합해 커밋한다. 그대로 두면 merge가 "untracked working tree files would be overwritten"으로 실패한다.
- [ ] `claude/t21-browser-maritime-analysis-3e56f2`를 main 위로 rebase한다(main에는 Referrer 핫픽스가 있다). 충돌이 나면 해결하고 보고한다.
- [ ] 게이트
  - `verify_all.py` PASS
  - PostgreSQL 포함 pytest **skipped 0**
  - `WAR_ALARM_UI_CHECK=1` 교차 브라우저 점검 PASS
  - alembic `upgrade head → downgrade -1 → upgrade head` 왕복(0013 포함)
  - gitleaks(git 모드) 이상 없음
- [ ] 플래키 테스트 처리: `tests/test_map_api_and_coordinates.py::test_get_map_incidents_api_schema_and_latency`가 느린 환경에서 간헐적으로 실패한다(2026-11-26 1회 실패, 재실행 통과).
  - 지연 단언은 SQLite/로컬 측정에서 의미가 약하니, 스키마 단언과 지연 단언을 분리한다.
  - 지연은 환경변수(`WAR_ALARM_LATENCY_ASSERT=1`)일 때만 단언하거나, 기준을 p95 측정 방식으로 바꾼다. 의도를 주석으로 남긴다.
- [ ] main에 병합하고 태그 **`release-2026-12-rc1`**을 단다. **push는 하지 않는다.**
- [ ] `docs/REPORT.md` §3에 "배포 대상 커밋: `release-2026-12-rc1` (<해시>)"를 적는다.

---

## Step 1-B. 최종 UI 스크린샷 (Step 1 태그 직후, Step 2 전에, 1h)

> 리포트 ⑦ 차별점, ③ 서비스 동작 설명, README에 넣을 **로컬 최종본** 화면이다. 배포 환경 화면은 실측 당일 사람이 따로 찍는다.

- [ ] `release-2026-12-rc1` 코드로 로컬 앱을 띄운다(워커 포함 compose 권장). 화면에 실제 데이터가 보이는지 확인한 뒤 찍는다.
- [ ] Playwright Chromium, 1440×900(필요 시 전체 페이지)으로 `evidence/ui_final/`에 저장한다. 파일명은 아래 번호를 그대로 쓴다.
  1. `01_dashboard_first_screen.png`: 기본 24시간, 지도 + KPI 줄
  2. `02_dashboard_72h_full.png`: 3일 보기 전체 페이지
  3. `03_incident_group_expanded.png`: 사건 묶음("관련 보도 N건") 펼친 상태
  4. `04_correction_badges.png`: "경보 문자 정정 있음" / "정정 보도 있음" 배지가 보이는 카드
  5. `05_ai_dissent_review.png`: "AI 이견" + "검토 필요" 카드. 해당 데이터가 없으면 건너뛰고 보고한다(**가짜 데이터 금지**).
  6. `06_incident_detail_sensor_context.png`: 사건 상세의 전후 센서 맥락 카드
  7. `07_sensor_tab_gps_jamming.png`: 센서·시장 탭의 GPS 교란 지수
  8. `08_analysis_maritime.png`: 분석 탭 해상 동향 4카드("표본 부족"이면 그대로)
  9. `09_about_1440.png`, `10_about_375.png`: 소개 페이지 데스크톱/모바일
  10. `11_admin_console.png`: 관리자 콘솔(인증 후). **비밀번호, 웹훅 URL, 키가 화면에 보이면 찍지 말고 보고한다.**
  11. `12_admin_lockdown_401.txt`: `scripts/evidence_admin_lockdown.sh` 로컬 실행 출력(8010 방식)
  12. `13_crossbrowser_table.txt`: `WAR_ALARM_UI_CHECK=1` 교차 브라우저 결과 표
- [ ] `evidence/ui_final/README.md`에 파일별 설명 한 줄과 촬영 시각, 커밋 해시를 적는다.
- [ ] 기존 `evidence/ui_before_after/`, `ui_t20/`, `ui_t21/`은 지우지 않는다. 리포트에서 "개선 전/후" 근거로 쓴다.

---

## Step 2. 리포트 보강 — 배포와 무관한 부분 전부 (4~6h)

> 원칙
> - 모든 수치는 **출처가 있는 값만** 쓴다: 로컬 DB 조회, 설정 파일, 테스트·스크립트 출력, 공식 요금표. 추정값에는 "가정"이라고 명시하고 산식을 함께 적는다.
> - `[실측 대기]` 자리는 그대로 둔다. 새로 생기는 실측 자리도 같은 표기를 쓴다.
> - 도식은 Mermaid로 `docs/REPORT.md`에 넣고, PDF용으로 `docs/img/*.svg`로도 렌더한다(Step 4 스크립트에서 처리).

### 2-1. ① 기획·요구사항 (8점)
- [ ] **문제와 사용자(2점)**: 1차 고객(예: 지자체·기관 상황실 당직자, 안보·재난 담당 운영자), 2차 고객(일반 관심 사용자). 각각의 요구를 표로 정리하고, 이 요구를 기능·인프라·보안 요구사항으로 연결한다.
- [ ] **우선순위와 수치 목표(3점)**: SLI/SLO 표를 신설한다.
  - API 가용성(월), `/api/v1/incidents` p95 지연, 에러율, 수집 신선도(출처별 마지막 성공 수집 경과 시간), 경보 발송 지연(관측 지표, SLO 아님), RPO ≤ 6시간, RTO ≤ 30분(`wiki/OPERATIONS.md` §3과 일치시킬 것)
  - 각 행에 목표값, 측정 방법(k6, Prometheus, 스크립트), 결과 칸(`[실측 대기]`)을 둔다.
  - 1순위 가용성과 2순위 성능을 왜 골랐는지, 무엇을 양보했는지(기존 트레이드오프 표)를 이 목표와 연결한다.
- [ ] **규모 가정과 산정 근거(3점)**
  - 평시 동시 사용자 N명, 위기 시 10배(가정, 근거 문장 포함) → 초당 요청 수 산식(페이지당 API 호출 수 × 폴링 주기)
  - 수집량: 활성 출처 수 × 폴링 주기 → 일일 수집 건수. **로컬 DB의 실제 일별 `source_records` 건수와 비교한다.**
  - 저장량: 테이블별 실제 크기(`pg_total_relation_size`) ÷ 수집 일수 → 일일 증가량 → 30일·1년 예측
  - 위 값으로 VM 스펙(2 vCPU/4 GB × 2, 2 vCPU/8 GB × 1)과 디스크 100 GB 상한이 적정한지 결론을 낸다.
  - 산출에 쓴 SQL과 출력은 `evidence/sizing/`에 저장한다.

### 2-2. ② 인프라 설계 (20점)
- [ ] **아키텍처 구성도**: 3-VM, 서브넷(Public/Private), NACL/ACG, nginx(L7 LB + L1 캐시), api ×2, Redis, PostgreSQL, worker, orchestrator, tinyproxy egress, 백업 SFTP 경로, Prometheus/Alertmanager/Grafana. **실제 compose와 terraform에 있는 구성요소만 그린다**(도식과 구현이 어긋나면 감점).
- [ ] **워크플로우 3종**
  - 요청 처리 흐름: 브라우저 → nginx(캐시 HIT/MISS) → api → Redis(L2) → PG
  - 배포 흐름: push → CI(fmt/validate/tflint/Checkov/PaC/gitleaks/pytest) → 사람이 plan 확인 → apply → bootstrap → compose up → migrate
  - 시나리오 대응 흐름: 탐지(Prometheus 알람·헬스체크) → 판단 → 조치 → 검증 → 포스트모템
  - 수집 파이프라인 흐름(수집 → 정규화 → 룰 + AI 이중 검증 → 링커 → 아웃박스 → 발송)도 하나 추가한다(서비스 이해용).
- [ ] **SPOF 표**: 구성요소 / 이중화 여부 / 장애 시 영향 / 완화책 / 수용 이유
  - 대상: lb-mon nginx(공인 IP 1개), PostgreSQL 단일, Redis 단일(fail-open), worker·orchestrator 단일, tinyproxy, 외부 의존(OSM 타일, Gemini, RSS 출처, AISStream/GFW)
  - 워커는 단일 인스턴스지만 `SKIP LOCKED` 설계라 2대 운영이 가능하다는 점과, 이번에 2대로 하지 않은 이유(비용·LLM 쿼터)를 적는다.
- [ ] **대안 비교와 트레이드오프**: 표 3개 이상
  - Docker Compose on VM vs Kubernetes
  - 자체 PostgreSQL vs 관리형 DB
  - 3-VM vs 단일 VM vs 4-VM(DB 분리)
  - 외부 LLM 사용 vs 룰 단독
  - 각 표에 선택 이유와 포기한 것을 적는다.
- [ ] **네트워크와 접근 경로 분리**: 관리자 SSH 경로(bastion), 사용자 경로(443), 내부 경로(api↔PG/Redis), egress 경로(tinyproxy)를 한 도식이나 표로 구분한다.

### 2-3. ⑤ 보안 (10점) — 정리만
- [ ] 정적 분석 결과 표: 도구 / 통과·실패·스킵 수 / 조치한 항목 / 조치하지 않은 항목과 사유. 기존 Checkov 42/0/7 근거를 활용하고, 스킵 7건의 사유를 표로 옮긴다.
- [ ] 접근 제어 요약에 T19(관리 표면 차단, 레이트 리밋), T21(Referrer 조정, CDN 제거로 공급망 축소)을 넣는다. 증빙 스크립트 출력 위치(`evidence/`)를 링크한다.
- [ ] 시크릿 관리(SecretStr, sanitize, gitleaks CI, `.env` 제외)와 라이선스(`THIRD_PARTY.md`) 요약

### 2-4. ⑥ AI 활용 (8점)
- [ ] **사전 설계·지침(2점)**: `tasks/T04~T13`, `docs/T18~T22` 지시서가 "스펙 → 작업 규칙 → 통과 게이트"를 정해 두고 AI가 그 안에서 일한 증거라는 점을 정리한다. 지시서 1개를 예시로 구조를 보여준다.
- [ ] **결과 확인 방법(3점)**: verify_all, PG 테스트, 교차 브라우저 점검, 사람의 브라우저 확인, 탐침 스크립트
- [ ] **AI가 틀린 사례(3점)**: `ai-log.md` 14건 중 대표 3건을 요약하고 링크한다. 예: Referrer 헤더 강화가 OSM 차단을 일으킨 건, 테스트 픽스처 오진단 철회 건, Checkov 입력 키 오타 건.

### 2-5. ⑦ 창의·상용화 (7점)
- [ ] **문제 선택과 차별점(2점)**: 일반 뉴스 앱이나 재난문자와 무엇이 다른지. 아래를 각각 스크린샷과 함께 설명한다.
  - GPS 교란 지수(공개 ADS-B 정확도 저하 기반)
  - 사건 전후 센서 맥락 카드
  - 해상 동향 분석(수집 공백을 0으로 읽지 않는 커버리지 필터)
  - 정정 보도 2분류(경보 오발송 / 사건 부인)
  - AI 이견 정책
  - 한계(공개 신호만 집계)도 함께 적는다.
- [ ] **비용 구조(3점)**
  - NCP 공식 요금표 기준으로 VM 3대, 블록 스토리지, 공인 IP, Object Storage, 트래픽의 월 비용을 추정한다(단가 × 730시간). 요금표 URL과 확인 날짜를 적는다.
  - 사용자당 비용 = 월 비용 ÷ 가정 사용자 수(평시/위기 각각)
  - 실제 청구액 칸은 `[실측 대기]`로 둔다.
  - 무료로 쓰는 외부 API(Gemini 무료 등급, GFW, AISStream)의 쿼터를 넘으면 비용이 어떻게 바뀌는지도 적는다.
- [ ] **규모가 커질 때 바뀌는 점과 위험(2점)**
  - 10배 성장 시 병목 순서: PG 단일 → 워커 단일 → 외부 API 쿼터 → OSM 타일 정책(대량 사용 금지 → 자체 타일 서버나 유료 제공자 필요)
  - 법적 위험: 뉴스 본문 저작권(요약만 저장·표시), 오탐 알림 책임, 개인정보 미수집 원칙

### 2-6. 회고와 일관성
- [ ] §11 회고 뼈대: 잘한 점 / 아쉬운 점 / 다음에 바꿀 점. 내용은 사람이 채우고, 뼈대와 질문만 둔다.
- [ ] 문서 일관성 점검: REPORT·README·OPERATIONS의 숫자와 정책(RPO/RTO, 503 fail-closed, T14 수치, 출처 수 등)이 서로 같은지 확인하고 차이를 표로 보고한다.
- [ ] 제목의 "(초안/뼈대)"는 실측 후 사람이 지우므로 그대로 둔다.

---

## Step 3. `scenarios/` 폴더 — 실측 당일에 채우기만 하면 되게 (1.5~2h)

> 안내서 규칙: 2개 이상, 그중 하나는 S1 또는 S4. 실제 공격 도구·악성코드·실제 개인정보는 금지하고 더미 시크릿과 모의 로그만 쓴다.

- [ ] `scenarios/README.md`: 선택한 시나리오, 공통 측정 도구, 증거 저장 규칙(`evidence/scenarios/S?/`)
- [ ] `scenarios/S1_web01_down_under_load.md`
  - 상황: 트래픽 중 vm-web01 정지
  - 대응 목표(수치): 사용자 오류율 < N%, 무중단 전환, 안정화 ≤ M초
  - 재현 절차: `run_ncp_benchmark.sh`의 failover 명령 그대로
  - 수집할 증거 체크리스트: k6 출력, nginx upstream 로그, Prometheus 쿼리 캡처
  - 분 단위 타임라인 표, 대응 전/후 수치 비교 표, 설계 변경(Terraform/설정 diff) 칸, 포스트모템 템플릿(근본 원인 / 재발 방지 / 액션 아이템)
  - **선택 확장**: 워커가 멈춘 상황(silent stall). 현재 heartbeat가 기본 off이고 워커 정지 알람이 없다는 점을 "대응 전" 상태로 기록한다. 개선안(heartbeat on, 알람 규칙)은 "개선 설계" 칸에 초안만 둔다.
- [ ] `scenarios/S4_dummy_secret_leak_and_egress.md`
  - 상황: 더미 API 키가 커밋된 것을 탐지 + 앱 컨테이너가 비인가 도메인으로 아웃바운드 시도
  - 재현 절차
    - 별도 브랜치에 더미 키(`AIza` 형식 가짜 값) 커밋 → gitleaks 탐지
    - 컨테이너에서 allowlist 밖 도메인으로 `curl` → tinyproxy 차단 로그
    - 폐기·로테이션 절차(더미 기준)
  - 나머지 칸은 S1과 같은 구조
  - 안전 규칙을 문서 맨 위에 적는다.
- [ ] REPORT §7에 두 시나리오 문서를 링크하고, 요약표(목표 / 결과 `[실측 대기]`)를 넣는다.

---

## Step 4. 제출물 패키징과 PDF (1.5h)

- [ ] `scripts/build_report_pdf.sh`
  - Mermaid → SVG 렌더: `@mermaid-js/mermaid-cli`를 npx로 실행. 실패하면 경고만 내고 원문 코드 블록을 남긴다.
  - `docs/REPORT.md` → HTML → PDF: 설치돼 있는 Playwright Chromium의 `page.pdf` 사용. 한글 폰트는 시스템 폰트, A4, 여백 20mm, 본문 11pt.
  - 출력: `docs/REPORT.pdf`
  - 본문 쪽수(부록 제외)를 출력해서 10~30쪽 범위인지 확인한다.
- [ ] `scripts/package_submission.sh <학번> <이름>` → `dist/<학번>_<이름>_최종과제.zip`
  - **포함**: README.md, docs/(REPORT.md, REPORT.pdf, img/), terraform/(정책 포함, tfvars.example만), src/, migrations/, deploy/(.env.example만), scripts/, tests/, scenarios/, evidence/, wiki/, tasks/, ai-log.md, THIRD_PARTY.md, LICENSE, pyproject.toml, Dockerfile, docker-compose.yml, alembic.ini
  - **제외(강제)**: `.env`, `**/.env`, `*.tfstate*`, `*.tfvars`(example 제외), `.terraform/`, `*.pem`, `*.key`, `.venv/`, `.cache/`, `.claude/`(워크트리 사본 포함), `demo.db`, `backups/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `.hypothesis/`, `node_modules/`, `dist/`
  - 압축 후 zip 내부를 다시 검사한다: 제외 패턴이 하나라도 있으면 실패. 압축을 푼 임시 폴더에서 gitleaks `--no-git`을 실행한다.
  - 캡처 마스킹 경고: `evidence/` 이미지 목록을 출력하고 "IP·키·계정이 보이는지 사람이 확인"이라는 문구를 띄운다(자동 판정 금지).
- [ ] `README.md`
  - 맨 위에 "주요 수치" 표: 피크 RPS, p95, 페일오버 시간, RPO/RTO, 월 비용. 값은 `[실측 대기]`
  - 실행 방법을 3.12 기준으로 정리한다(로컬은 3.14도 동작하지만 이미지와 CI는 3.12).
  - "공개 저장소: `[공개 전환 후 기입]`" 자리를 만든다(+2점). 공개 전에 gitleaks를 다시 실행하라는 안내도 넣는다.
- [ ] 정리
  - `git worktree prune` 실행 결과를 보고한다.
  - 병합된 브랜치 목록을 보고한다. 브랜치 삭제는 사람이 결정한다.

---

## 완료 보고 (이 파일 맨 아래 `## 완료 보고`)
- Step 1-B: 저장한 스크린샷 목록, 건너뛴 항목과 사유
- Step 1: 병합 커밋, 태그, 게이트 결과(pytest N passed / 0 skipped, UI 점검 표, alembic 왕복, gitleaks)
- Step 2: 추가한 절 목록, 도식 개수, 규모 산정에 쓴 실제 수치와 출처, 일관성 점검 표
- Step 3: 시나리오 문서 경로
- Step 4: PDF 쪽수, zip 크기와 제외 검사 결과, gitleaks 결과
- **실측 당일 체크리스트**: 사람이 채워야 할 `[실측 대기]` 위치를 파일·줄 번호로 전부 나열

---

## 완료 보고

> **진행 범위 (2026-11-27 갱신)**: Step 1, 1-B, 2, 3, 4를 수행했다. 단, **배포 대상 태그는 `release-2026-12-rc2`로 바뀌었다**(아래 "rc2 재태그"). Mermaid 도식의 SVG 렌더링은 실행하지 못했다(아래 Step 4). push는 하지 않았다.

### Step 1 — 병합과 태그

| 항목 | 결과 |
| :--- | :--- |
| 작업 전 정리 | 메인 체크아웃의 추적되지 않은 `docs/T20_…`, `docs/T21_…` 사본은 브랜치 사본의 **정확한 앞부분**(브랜치 쪽에 완료 보고만 덧붙음)이어서 스크래치로 옮겼다. T22·T23 문서는 브랜치에 없어 그대로 두었다가 문서 커밋에 포함했다. |
| rebase | `claude/t21-browser-maritime-analysis-3e56f2`(17커밋)를 main `f2274cb` 위로 rebase. **충돌 없음**. 단, `git rebase`가 "로컬 변경 덮어쓰기" 오류로 두 번 중단돼 `--abort` 후 재시도·`--continue` 반복으로 완료했다(작업 트리는 매번 깨끗했고, 완료 후 이전 팁 `4264662`와의 diff는 main 쪽 변경분(9개 파일)뿐임을 확인). |
| 플래키 테스트 | `test_get_map_incidents_api_schema_and_latency`를 스키마 테스트(`..._schema`, 시간 단언 없음)와 지연 테스트(`..._latency_p95`)로 분리. 지연은 워밍업 1회 제외 20회 p95를 측정하고 `WAR_ALARM_LATENCY_ASSERT=1`일 때만 `< 50ms`를 단언한다(의도는 docstring에 기록). 커밋 `6dc8e1b`. |
| 병합 | main에 fast-forward(`3ab5df8…6dc8e1b`), 이후 문서 커밋 `fcc6cee`. |
| 태그 | `release-2026-12-rc1` (주석 태그) → 코드 커밋 **`6dc8e1b`**. push 안 함. `measure-freeze-2026-11-r2`는 지우지 않고 사용하지 않는다. |
| REPORT §3 | "배포 대상 커밋" 문구 추가(`fcc6cee`). 태그가 가리키는 코드 커밋은 문서 커밋 이전이다. |

**게이트 결과** (태그 코드, 2026-11-27)

| 게이트 | 결과 |
| :--- | :--- |
| PostgreSQL 포함 pytest (`WAR_ALARM_TEST_DATABASE_URL`, 로컬 Docker PG16) | **802 passed, skipped 0** (37.0s) |
| `scripts/verify_all.py` (`WAR_ALARM_UI_CHECK=1`) | **6/6 PASS** — ruff, mypy, secret-scan, offline pytest(748 passed·54 skipped = PG 전용 테스트가 PG 없이 건너뜀, 의도된 동작), runtime-e2e-smoke, ui-crossbrowser |
| 교차 브라우저 점검 | Chromium·WebKit × 4페이지 × 2뷰포트 **16/16 PASS**(표: `evidence/ui_final/13_crossbrowser_table.txt`) |
| alembic 왕복 (스크래치 DB `upgrade head → downgrade -1 → upgrade head`) | PASS: `0013_t21_correction_kind (head)` → `0012_t19_incident_correction` → 다시 `0013… (head)` |
| gitleaks v8.21.2 (git 모드) | `79 commits scanned, no leaks found`. **주의**: 워크트리에서 직접 돌리면 `.git`이 파일이라 git 스캔이 실패하고도 "no leaks found"가 나온다(허위 통과). 브랜치를 일반 `git clone`한 사본에서 다시 돌려 확인했다. |
| `git worktree` 관련 | 워크트리 정리·브랜치 삭제는 하지 않았다(사람이 결정). |

관찰(조치 안 함): 스크래치 복제본에서 `recheck-corrections --apply`를 돌리자 #4216(선거법 공소시효 기사)이 `alert_misfire`로 재라벨되는 대상에 포함됐다. 이 사건에 정정 보도가 연결된 이유는 확인하지 못했다. 실DB에는 apply하지 않았으므로 apply 전에 #4216의 `correction_note`를 사람이 확인하는 편이 안전하다.

### Step 1-B — 스크린샷

저장 위치 `evidence/ui_final/` (13장 + 텍스트 2개 + README). **건너뛴 항목 없음**(05 AI 이견은 글로벌 범위 7일에서 실제 사건 #4159 확인). 편차(compose 대신 태그 코드 uvicorn, 04번은 recheck apply한 DB 복제본 사용, 04b·05b 추가)는 `evidence/ui_final/README.md`에 적었다. 관리자 콘솔은 촬영 전 비밀 패턴 검사 0건. 촬영 스크립트 `scripts/capture_ui_final.py`.

### rc2 재태그 (T24, 2026-11-27)
`#4216`(선거법 기사)에 "경보 문자 정정 있음"이 붙던 오탐을 고쳐 `release-2026-12-rc2`(`803dd7a`)를 달았다. `rc1`(`6dc8e1b`)과의 차이는 정정 감지·연결 코드와 그 테스트뿐이다. **원인은 정규식의 `문자 발송`이 아니었다**(선거 기사 제목은 정정 판정에서 처음부터 `False`): 행안부 "재난문자 오발송 방지 교육" 기사 2건이 정정으로 분류됐고, 정정 대상 선택이 "같은 지역+유형"뿐이라 경북의 무관한 사건 9건에 정정 표시가 붙었다. 수정 내용·전후 dry-run 비교·남은 일은 `ai-log.md` 사례 17과 `evidence/t24/`에 있다. 게이트: PG pytest 835 passed / 0 skipped, `verify_all` + UI 점검 PASS, gitleaks(일반 clone, 85 commits) 이상 없음.

### Step 2 — 리포트 보강 (`docs/REPORT.md`, 176줄 → 약 680줄)
- **추가한 절**: §1.2 문제·사용자·요구 연결 · §1.3 SLI/SLO 표(9행) · §1.4 규모 가정과 산정 · §2.1~2.6(호스트 표, 구성도, 워크플로우 4종, 접근 경로 분리, SPOF 표 9행, 대안 비교 표 4개) · §4.3 정적 분석 결과(+Checkov 스킵 7건 사유) · §4.4 접근 제어(T19·T21) · §4.5 시크릿·라이선스 · §7 시나리오 링크·요약 · §8.1 월 비용 추정 · §11 창의·상용화(차별점 6개, 한계, 병목, 법적 위험) · §12 AI 활용(지시서 구조, 확인 방법, 오류 사례 3건) · §13 회고 뼈대 · §14 문서 일관성 점검(14행).
- **도식**: Mermaid **5개**(아키텍처 1, 워크플로우 4: 요청 처리·배포·시나리오 대응·수집 파이프라인). 실제 compose·terraform에 있는 구성요소만 그렸다.
- **규모 산정에 쓴 실제 수치와 출처**(로컬 PostgreSQL 16 읽기 전용, 쿼리·출력은 `evidence/sizing/`): 활성 출처 27/30(공식 11), 평균 폴링 302초 → 설정상 8,688회/일, 실측 `collection_runs` 220~3,502회/일, 안정 4일 평균 신규 레코드 1,186건/일, DB 47 MB(9.55일), 레코드당 약 5.4 KB → **약 8.8 MB/일, 30일 265 MB, 1년 3.2 GB**(위기 3배 가정 9.7 GB). 컨테이너 메모리 한도 합: web02 5,168 MB/8 GB, web01 1,968 MB/4 GB, lb 1,536 MB/4 GB. 요청량(50명/500명, 폴링 0.3 req/s → 15/150 req/s)은 **가정과 산식**으로 표시했고 코드의 폴링 주기(15초 3회 + 30초 3회)를 근거로 했다.
- **비용(§8.1)**: 공식 요금표 `ncloud.com/charge/region` 등이 404/도메인 오류로 **열람되지 않아 단가를 채우지 못했다.** 검색 결과 발췌 1건(`s2-g3` 115원/시, 월 82,240원)만 출처를 밝혀 적었고 나머지는 `[요금표 확인 필요]`다. 요금표 URL·확인 날짜는 사람이 직접 열람해 기입해야 한다.
- **일관성 점검 요약**(전체 표는 REPORT §14): 불일치 5건 — 출처 수(REPORT 14개 ↔ 코드·DB 30개/활성 27, 주석으로 정정), OPERATIONS 시딩 "10종"(미수정), web02 `collector` 컨테이너(REPORT 표에서 삭제), README Alembic `0001~0009`와 테스트 수 `454 passed`(README 수정), 배포 경로(`/home/ubuntu/warAlarm` → `/opt/waralarm`, T23에서 수정). `PROJECT_STATUS.md`의 `469 passed`는 날짜가 박힌 이력이라 미수정. RPO/RTO(≤6h/≤30min), T14 수치, CB1 100 GB는 일치.
- 제목의 "(초안/뼈대)"는 그대로 두었다.

### Step 3 — `scenarios/`
`scenarios/README.md`, [`S1_web01_down_under_load.md`](../scenarios/S1_web01_down_under_load.md)(워커 silent stall 확장 §8 포함), [`S4_dummy_secret_leak_and_egress.md`](../scenarios/S4_dummy_secret_leak_and_egress.md)(안전 규칙 맨 위, 더미 키는 실행 시 생성·리터럴 없음). REPORT §7에 링크와 요약표. 모든 결과 칸은 `[실측 대기]`.

### Step 4 — PDF와 패키징
- **`scripts/build_report_pdf.sh`**: Mermaid(→SVG) + pandoc + Playwright `page.pdf`(A4, 여백 20 mm, 11 pt, Apple SD Gothic Neo). **Mermaid 렌더링은 실행하지 못했다.** `npx`로 `@mermaid-js/mermaid-cli`를 내려받는 단계가 자동 모드 권한 검사에서 거부되어(npm 패키지 다운로드) `--no-mermaid`로만 검증했다. 그 결과 현재 `docs/REPORT.pdf`(18쪽, 1.0 MB, 한글 렌더링 확인)에는 도식 5개가 **코드 블록으로** 들어 있다. 사람이 `scripts/build_report_pdf.sh`를 직접 실행하면 `docs/img/diagram_NN.svg`가 만들어지고 PDF에 그림으로 들어간다(실패 시 경고 후 코드 블록 유지). 본문 쪽수: 18쪽(부록 구분 없음) → 10~30쪽 범위 안.
- **`scripts/package_submission.sh <학번> <이름>`**: 포함·제외 목록 구현(문서의 목록 + `docs/` 전체, `.github/`, `.gitignore`, `.gitleaksignore` 추가 — 리포트가 링크하는 파일이라 넣었다). 압축 후 zip 내부를 검사해 금지 패턴이 있으면 zip을 지우고 실패. **gitleaks는 일반 `git clone` 사본에서 git 모드로**, 그리고 풀어 낸 패키지를 `--no-git`으로 돌린다. "0 commits scanned", `failed to scan`, `ERR` 줄은 **실패**로 취급한다(허위 통과 차단). evidence 이미지 목록과 "IP·키·계정이 보이는지 사람이 확인" 문구를 출력한다.
  - 시험(가짜 학번·이름): zip 23 MB, 478개 항목, 금지 패턴 0, clone 스캔 88 commits no leaks. **음성 시험**: 작업 트리에 가짜 `.env`와 임의 `AIza…` 더미 키 파일을 넣고 실행 → `.env`는 제외되고 더미 키는 `--no-git` 스캔이 탐지해 zip이 삭제됨(시험 파일은 즉시 삭제, 커밋 없음).
  - `--no-git` 스캔이 처음에는 테스트 픽스처 문자열 4건(`dedupe_key="dedupe-…"` 등)을 탐지했다. 기존 선례대로 정확한 fingerprint 4개만 `.gitleaksignore`에 추가했다(줄 번호가 바뀌면 갱신 필요).
- **README**: 맨 위 "주요 수치" 표(전부 `[실측 대기]`), "공개 저장소: `[공개 전환 후 기입]`"과 공개 전 gitleaks 재실행 안내, Python 3.12 기준 명시, Alembic `0013`, 새 스크립트 안내.
- **정리**: `git worktree prune -v` 출력 없음(정리할 항목 없음). main에 **병합된 브랜치**(삭제는 사람이 결정): `claude/b-prime-stage-handoff-3e7a43`, `claude/t19-audit-followup-957bf0`, `claude/t20-ux-design-e58088`, `claude/t21-browser-maritime-analysis-3e56f2`, `claude/t22-release-report-completion-e79ad9`, `claude/t23-deploy-pipeline`, `claude/t23-state-lock-verification-c5f501`, `claude/t24-correction-fix-rc2`. Step 2~4 작업은 브랜치 `claude/t22-report-scenarios-package`에 있고 **main에 병합하지 않았다.**

### 실측 당일 체크리스트 — 사람이 채울 `[실측 대기]` 위치
| 파일 | 줄 번호 | 채울 내용 |
| :--- | :--- | :--- |
| `docs/REPORT.md` | 5(안내), 64~72(SLO 결과 열), 88, 100, 123 | SLO 결과, 클라우드 신선도·성능 지표, 규모 검증 |
| 〃 | 372 (§3.2) | `apply`→`destroy`→재`apply` 소요 시간·캡처 |
| 〃 | 394, 423 (§4.2/4.3) | Green CI 런 캡처, 경과 |
| 〃 | 445~451 (§5 표) | k6 baseline vs cache_on 지표 7행 |
| 〃 | 464~467 (§6.1), 472~473 (§6.2) | 페일오버 실측 4항목, 백업·복구 RPO/RTO·디스크 |
| 〃 | 483~485, 499~506, 517, 520 (§7, §8) | 시나리오 결과, **요금표 단가·확인 날짜·URL**, 실제 청구액, `terraform destroy` 캡처 |
| 〃 | 584, 654~658 (§11.2, §13 회고) | 비용 포인터 확인, 회고(사람이 작성) |
| `README.md` | 5(공개 저장소), 13~19(주요 수치 표) | 공개 URL, 7개 지표 |
| `scenarios/S1_web01_down_under_load.md` | 3, 4, 13~17, 41~47, 52~54, 58, 66~69, 77~80, 84~85 | 측정자·일시, 목표 결과, 타임라인, 전·후 비교, 설계 변경, 워커 정지 확인, 포스트모템 |
| `scenarios/S4_dummy_secret_leak_and_egress.md` | 9, 10, 19~22, 68~72, 77~79, 83, 86, 87, 91, 92 | 측정자·일시, 목표 결과, 타임라인, 전·후, 설계 변경, 포스트모템 |
| `evidence/` | — | `evidence/scenarios/S1`, `S4`, 배포 당일 스모크·벤치마크 산출물 (경로는 시나리오 문서 §4) |
줄 번호는 이 커밋 기준이며 문서를 고치면 달라진다(`grep -n '실측 대기\|요금표 확인 필요' <파일>`로 다시 찾는다).

