# 과제 안내서 채점 기준 · 리포트 목차 · 저장소 구성 대조표

- **작성일**: 2026-12-03 (T29 Step 1, 실측 전 최종 점검 기준)
- **판정 원칙**: 과제 안내서 §1·§4·§6 기준 — **측정값·캡처·코드 같은 근거 없이 설명만 있는 항목은 미충족(0점)** 으로 분류한다.
- **상태 구분**:
  - `충족`: 설계·구현·근거 파일(코드/테스트/캡처/로그)까지 모두 갖춰짐
  - `부분`: 일부 근거는 있으나 본문·증거·인박스 반영 등 실측 전 보완이 필요하거나 일부만 완료
  - `실측 대기`: 절차·스크립트·양식·자리표시자는 준비됐고 NCP 배포·측정 당일 실행 결과만 채우면 됨
  - `없음`: 근거와 본문이 모두 비어 있음
- **참고**: 저장소 내 과제 문서(`docs/T19B_*`, `T22_*`, `T26_*`)에 세부 배점이 명시된 항목은 해당 점수를 적고, 소항목 세부 배점이 저장소 기록에 없는 경우는 `(총 N점 내 세부 배점 원문 대조)`로 표기했다.

---

## 1. 채점 기준 8개 항목 및 세부 기준 대조표 (안내서 6장, 총 100점 + 가산 2점)

| 대분류 (배점) | 세부 기준 (소배점) | REPORT 절 | 근거 파일 (evidence · 코드 · 캡처) | 상태 | 보완 분류 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **① 기획·요구사항 (8점)** | 문제 정의와 1차·2차 고객, 기능·인프라·보안 요구 연결 (2점) | §1, §1.1, §1.2 | `src/war_alarm/web/templates/dashboard.html`, `src/war_alarm/engine/`, `docs/REPORT.md` §1.2 | **충족** | 완료 (과장 표현만 Step 3에서 정리) |
| 〃 | 우선순위(1 가용성, 2 성능) 및 수치 목표 SLI/SLO 9행 + 트레이드오프 (3점) | §1.1, §1.3 | `wiki/OPERATIONS.md` §3, `scripts/loadtest/k6_waralarm_loadtest.js`, `evidence/ui_final/` | **실측 대기** | 목표·산식·측정법 충족, 결과 열만 **실측 필요** |
| 〃 | 규모 가정과 산정 근거(요청량 산식, 수집량, DB 크기 외삽, VM 스펙 결론) (3점) | §1.4 | `evidence/sizing/sizing_queries.sql`, `evidence/sizing/sizing_output_20261127.txt`, `src/war_alarm/web/static/js/dashboard.js` | **충족** | 클라우드 실측 재확인은 `[실측 대기]` 표시 |
| **② 인프라 설계 (20점)** | 3-VM 아키텍처 구성도(Public/Private, NACL/ACG, nginx, api×2, Redis, PG, worker, orch, tinyproxy, SFTP, Prom/Grafana) | §2.1, §2.2 | `docs/img/diagram_01.mmd` (`diagram_01.svg`), `terraform/main.tf`, `deploy/ncp/*/docker-compose.yml` | **충족** | Mermaid SVG 렌더(Step 4) |
| 〃 | 도식과 구현의 일치 (4점) | §2.2, 부록 A.2 | `terraform/main.tf`, `deploy/ncp/{lb-mon,web01,web02-data}/docker-compose.yml`, `tests/test_ncp_infra_and_deploy.py` | **충족** | `README.md`·`REPORT.md` 수치 일치화(Step 3·5) |
| 〃 | 워크플로우 3종(+1종): 요청 처리, 배포(`go.sh`), 시나리오 대응, 수집 파이프라인 | §2.3 | `docs/img/diagram_02..05.mmd`, `scripts/deploy/go.sh`, `src/war_alarm/worker.py` | **충족** | `go.sh`/rc4 배포 흐름 반영 완료 |
| 〃 | 설계 근거 및 대안 비교·트레이드오프 표 4개(Compose vs K8s, 자체 PG vs 관리형, 3-VM vs 1/4-VM, 하이브리드 vs 룰 단독) | §2.6 | `wiki/DECISIONS.md`, `docs/REPORT.md` §2.6, §9.3 | **충족** | 완료 |
| 〃 | SPOF 표 9항목 + 완화책 + 수용 이유(워커 `SKIP LOCKED` 포함) | §2.5 | `src/war_alarm/collector/scheduler.py`, `deploy/ncp/lb-mon/nginx/nginx.conf`, `scenarios/S1_*` §8 | **충족** | 완료 |
| 〃 | 네트워크와 접근 경로 분리 6경로(사용자 443, SSH bastion, `/admin`, 내부 VPC, egress `tinyproxy`, SFTP) | §2.4 | `deploy/ncp/*/scripts/bootstrap-*.sh`, `deploy/ncp/lb-mon/tinyproxy/allowlist.txt`, `deploy/ncp/lb-mon/sshd/99-waralarm-sftp.conf` | **충족** | 완료 |
| **③ 구축·재현성 (12점)** | Terraform IaC·Provider 고정(`>=4.0.7`)·원격 상태 잠금(`.tflock` 6/6 PASS)·At-Rest 위험 수용(`N1-a`) | §3.1 | `terraform/versions.tf`, `terraform/.terraform.lock.hcl`, `scripts/infra/verify_state_lock.sh`, `evidence/infra/state_lock_20261126_235806.log` | **충족** | 완료 |
| 〃 | 재현성 실측(`terraform apply → destroy → 재apply` 소요 시간·공인 IP 재할당 캡처) | §3.2 | `scripts/deploy/go.sh` (`infra`), `evidence/infra/deploy_<날짜>/timing.tsv` | **실측 대기** | **실측 필요** (배포 당일 녹화·타이밍) |
| 〃 | 서비스 동작 증빙 및 배포 태그 일치 (4점) | §3, §9, §11 | `evidence/ui_final/*.png`, `scripts/deploy/go.sh`, `scripts/deploy/smoke_ncp.sh` | **부분** | 로컬 최종 화면은 충족, 태그 `rc4` 해시·클라우드 화면·스모크는 **실측 필요** |
| **④ 검증·수치 (15점)** | 정량 성능 검증(`k6` `baseline` vs `cache_on`: RPS, p95, p99, 오류율, L1/L2 히트율, DB/CPU 피크) | §5 | `scripts/loadtest/run_ncp_benchmark.sh`, `scripts/loadtest/k6_waralarm_loadtest.js`, `scripts/deploy/measure.sh` | **실측 대기** | **실측 필요** (`measure.sh bench`) |
| 〃 | 장애 페일오버(`vm-web01` 정지 시 무중단 전환·안정화 RTO·Prometheus 타임라인) | §6.1 | `scripts/loadtest/run_ncp_benchmark.sh` (`failover`), `evidence/failover_drill_summary.json` (생성 예정) | **실측 대기** | **실측 필요** (`measure.sh bench` / `go.sh s1`) |
| 〃 | 백업·복구와 RPO·RTO 측정 (3점) | §6.2 | `src/war_alarm/backup/`, `scripts/deploy/setup_backup_sftp.sh`, `scripts/deploy/measure.sh` (`backup`, `drill`), `deploy/ncp/web02-data/scripts/measure-{backup,drill}.sh` | **부분** | T26 SFTP 키 자동화·`db-drill`·`measure.sh` 본문 보강(**문서로 가능**), 실배포 RPO/RTO는 **실측 필요** |
| 〃 | 모니터링·관측성(Prometheus 규칙 5종, Alertmanager, Grafana 대시보드 프로비저닝) | §2.2, §5, §6.1 | `deploy/ncp/lb-mon/prometheus/{prometheus,alerts}.yml`, `deploy/ncp/lb-mon/grafana/provisioning/dashboards/waralarm.yml`, `deploy/ncp/lb-mon/grafana/dashboards/waralarm-ops.json` | **부분** | T27 Step 6 Grafana 대시보드 프로비저닝 본문 반영(**문서로 가능**), 실행 화면 캡처는 **실측 필요** |
| **⑤ 보안 (10점)** | 정적 분석(Checkov 42/0/7 + 커스텀 PaC 4종, 스킵 7건 사유, `tflint`, `ruff`, `mypy`) | §4.2, §4.3 | `.github/workflows/infra-ci.yml`, `terraform/policies/*.py`, `evidence/ci/green_run.png`, `scripts/verify_all.py` | **충족** | 완료 |
| 〃 | 접근 제어(T19 503 fail-closed·nginx allowlist·`limit_req` 429, T21 Referrer/CSP/자체 호스팅, T27 진단 분리·`X-Request-ID`, 키 전용 SSH) | §4.1, §4.4 | `evidence/ui_final/12_admin_lockdown_401.txt`, `evidence/t27/{admin_data_status_panel,nav_*}.png`, `tests/test_t27_data_status_screens.py`, `scripts/evidence_{admin_lockdown,rate_limit}.sh`, `scripts/deploy/harden_ssh.sh` | **부분** | 로컬 `/admin` 401/422·헤더·T27 Step 5·7 반영 완료, `rate_limit` 429 클라우드 실측만 **실측 필요** |
| 〃 | 시크릿 관리(`SecretStr`, 로그 마스킹 `wa_mask`, `gitleaks` CI+일반 clone, `.env.example` 분리) | §4.5 | `.gitleaksignore`, `scripts/package_submission.sh`, `scripts/deploy/lib.sh`, `src/war_alarm/monitoring/security.py` | **충족** | 완료 |
| 〃 | 라이선스 준수(`MIT`, `THIRD_PARTY.md`, GPL/AGPL/LGPL 사용 방식 명시) | §4.5 | `LICENSE`, `THIRD_PARTY.md` | **충족** | `Dockerfile`·피드 30종·텔레메트리 API·Chart.js 미사용 반영 완료 |
| **⑥ AI 활용 (8점)** | 사전 설계·지침(2점: 스펙 → 작업 규칙 → 통과 게이트, `ai-log.md` §0 역할 분담·"지킬 것" 준수) | §12.1 | `ai-log.md` §0, `wiki/PROJECT_GUIDELINE.md`, `tasks/T04~T13`, `docs/T18~T29` | **충족** | `ai-log.md` §0(역할 분담·자동 승인 **부분 준수** 포함) 반영 완료 |
| 〃 | 결과 확인 방법(3점: `verify_all.py`, PG pytest 917/0, 교차 브라우저, 사람 확인, 탐침 스크립트, 이중 검증) | §12.2 | `scripts/verify_all.py`, `evidence/ui_final/13_crossbrowser_table.txt`, `evidence/infra/state_lock_*.log`, `evidence/t24/` | **충족** | 완료 |
| 〃 | AI가 틀린 사례(3점: `ai-log.md` 20건 중 대표 3건 + 발견·교정 근거) | §12.3 | `ai-log.md` 사례 1~20, `evidence/t24/`, `tests/test_t21_osm_referrer_hotfix.py`, `tests/test_t24_correction_false_positives.py` | **충족** | 20건 기준·사례 18~20 요약 보강(**문서로 가능**) |
| **⑦ 창의·상용화 (7점)** | 문제 선택과 차별점(2점: GPS 교란, 센서 맥락 카드, 해상 커버리지 필터, 정정 2분류, AI 이견, 사건 묶음, T27 진단·품질 감사 + T28 긴장도 지수 예정) | §11.1 | `evidence/ui_final/01..08*.png`, `evidence/t27/{admin_data_status_panel,map_7d_*}.png`, `src/war_alarm/web/`, `docs/report_inbox/` (T28 대기) | **부분** | T27 Step 5·7·8·9 반영 완료, T28 긴장도 지수 원고 반영만 대기(**사람/후속 동기화 필요**) |
| 〃 | 비용 구조(3점: NCP KR 공시 요금표 기반 월 비용·사용자당 비용·무료 API 쿼터 한계·실제 청구액) | §8.1, §11.2 | `terraform/main.tf`, `docs/REPORT.md` §8.1 (요금표 조회일·URL) | **부분** | NCP 상용 공시 요금(`c2-g3`·`s2-g3`·Public IP·Object Storage·트래픽) 계산식 완성(**문서로 가능**), CB1 최종 요금 계산기 대조·실제 청구 캡처는 **실측 필요** |
| 〃 | 규모가 커질 때 바뀌는 점(병목 4단계)과 법적 위험·완화(저작권·오탐·개인정보·약관) (2점) | §11.3, §11.4 | `src/war_alarm/config.py`, `src/war_alarm/web/templates/dashboard.html`, `THIRD_PARTY.md` | **충족** | 완료 |
| **⑧ 시나리오 (20점)** | 시나리오 2개 이상(S1 + S4 둘 다 선택): 상황·목표·절차·증거 체크리스트·타임라인·전후 비교·설계 변경·포스트모템 | §7 | `scenarios/README.md`, `scenarios/S1_web01_down_under_load.md`, `scenarios/S4_dummy_secret_leak_and_egress.md`, `scripts/deploy/go.sh` (`s1`, `s4`) | **실측 대기** | 5항목 양식·`go.sh s1/s4` 경로 완비(**문서로 가능**), 실제 실행·캡처·타임라인·포스트모템 작성은 **실측 필요** |
| **기타(회고·문서)** | §13 회고 작성 (본인 직접 작성) | §13 | `docs/REPORT.md` §13 | **사람 결정** | 질문만 다듬고 `[사람이 작성]` 칸 유지(**사람 결정/작성 필요**) |
| **가산점 (+2점)** | 공개 저장소 전환(+2점) 및 공개 전 gitleaks 전체 이력 재검사 | `README.md` | `README.md` 상단, `scripts/package_submission.sh` | **사람 결정** | 자리·체크리스트 완료, GitHub Public 전환·URL 기입은 **사람 결정/실행 필요** |

---

## 2. 리포트 필수 목차 대조 (과제 안내서 4장)

| 안내서 4장 필수 목차 | 대응 REPORT 절 | 상태 | 비고 |
| :--- | :--- | :---: | :--- |
| 서비스 소개 · 우선순위 · 요구사항 · 규모 | §1, §1.1, §1.2, §1.3, §1.4 | **충족** | 결과 수치만 실측 대기 |
| 구성도 · 설계 근거 · 대안 · SPOF | §2.1 ~ §2.6 | **충족** | Mermaid 5개 SVG 포함 |
| 워크플로우 3종 (+수집 파이프라인) | §2.3 (1)~(4) | **충족** | 요청 처리 · 배포(`go.sh`) · 시나리오 대응 · 수집 파이프라인 |
| Terraform · 재현 · 정적 분석 · 정책 | §3.1, §3.2, §4.1 ~ §4.5 | **충족/대기** | N1-b 6/6·Checkov 42/0/7 충족, `apply→destroy→재apply` 실측 대기 |
| 측정 (성능 · 페일오버 · 백업/복구 · 접근제어) | §5, §6.1, §6.2, §4.4 | **실측 대기** | 측정 스크립트(`go.sh measure`)·채우기 지도(`REPORT_FILL_MAP.md`) 완비 |
| 시나리오 · AI 활용 | §7 (`scenarios/`), §12 (`ai-log.md`) | **충족/대기** | AI 활용 충족, S1·S4 실측 대기 |
| 비용 · 상용화 · 회고 | §8.1, §8.2, §11.1 ~ §11.4, §13 | **부분/대기** | 공시 요금 기반 추정 완성, 실제 청구·회고는 실측/사람 작성 |

---

## 3. 저장소 필수 구성 대조 (과제 안내서 기준)

| 안내서 요구 구성 | 실제 경로 | 상태 | 패키지 포함(`package_submission.sh`) |
| :--- | :--- | :---: | :---: |
| `README.md` | `README.md` | **충족** | 포함 |
| `docs/` (리포트·PDF·도식·런북) | `docs/REPORT.md`, `docs/REPORT.pdf`, `docs/img/`, `docs/DEPLOY_RUNBOOK.md`, `docs/GRADING_CHECKLIST.md`, `docs/REPORT_FILL_MAP.md` | **충족** | 포함 (`.REPORT_build*` 임시물 제외) |
| `terraform/` | `terraform/*.tf`, `terraform/policies/*.py`, `terraform/*.example`, `terraform/.terraform.lock.hcl` | **충족** | 포함 (`.terraform/`, `*.tfstate*`, `*.tfvars`, `*.tfplan` 제외) |
| `app/` (애플리케이션 코드) | `src/war_alarm/`, `migrations/`, `Dockerfile`, `pyproject.toml`, `alembic.ini` | **충족** | 포함 |
| `config/` (배포·모니터링·프록시 설정) | `deploy/` (`deploy/ncp/{lb-mon,web01,web02-data}/`, `deploy/docker-compose.yml`), `docker-compose.yml` | **충족** | 포함 (`.env`, `.env.*` 제외, `.env.example`만 포함) |
| `tests/` | `tests/test_*.py` (51개 모듈), `tests/fixtures/` | **충족** | 포함 |
| `scenarios/` | `scenarios/README.md`, `scenarios/S1_web01_down_under_load.md`, `scenarios/S4_dummy_secret_leak_and_egress.md` | **충족** | 포함 |
| `evidence/` | `evidence/{ci,infra,sizing,t21,t24,t27,ui_before_after,ui_final,ui_t20,ui_t21}/`, `evidence/t14_benchmark_after_t19.txt` (실측 당일 `measure/`, `scenarios/` 추가) | **부분** | 포함 (실측 당일 파일 추가 예정) |
| `ai-log.md` | `ai-log.md` (§0 + 사례 1~20) | **충족** | 포함 |
| 라이선스 고지 | `LICENSE`, `THIRD_PARTY.md` | **충족** | 포함 |

---

## 4. 상태 요약 및 보완 분류

| 상태 | 세부 기준 행 수 | 해당 항목 요약 |
| :--- | :---: | :--- |
| **충족** | **16** | 문제·사용자, 규모 산정, 아키텍처 도식, 도식-구현 일치, 워크플로우 3종(+1), 대안 4종, SPOF, 경로 분리, Terraform/N1-b, 정적 분석(Checkov/PaC/ruff/mypy), 시크릿 관리, 라이선스(`THIRD_PARTY.md`), AI 사전지침(`ai-log` §0), AI 확인 방법, AI 오류 사례, 규모 병목·법적 위험 |
| **부분** | **6** | 서비스 동작(`rc4` 해시·클라우드 화면), 백업/복구(T26 본문 반영·실측 대기), Grafana 프로비저닝(본문 반영·실측 대기), 접근제어(`rate_limit` 429 실측·T27 Step 5 자리), 차별점(T28 자리 확보), 비용(공시 요금 계산 완성·CB1/실제 청구 대기) |
| **실측 대기** | **5** | SLI/SLO 결과, 재현성(`apply→destroy→재apply`), k6 성능, 페일오버, 시나리오 S1·S4 실행 |
| **사람 결정** | **2** | §13 회고 직접 작성, 공개 저장소 전환(+2점) 및 시연 영상 링크 기입 |
| **없음** | **0** | 없음 |

- **이 세션(문서 작업)으로 메운 항목**: 워크플로우(`go.sh`) 반영, T26 백업·드릴·Grafana 프로비저닝 반영, T27 Step 5·7·8·9(`docs/report_inbox/T27.md`, 보수적 이견 13건·허브 중첩·기관 소재지 한계 포함) 반영, `ai-log.md` §0(자동 승인 부분 준수 포함) 반영, NCP 공시 요금표 기반 월/사용자당 비용 계산, 과장 표현 정리, `THIRD_PARTY.md` 30개 피드·텔레메트리·`Dockerfile` OS 패키지·Chart.js 미사용 정정, `README.md` 수치·구성도·실행 경로 정리, T28 자리 확보, `REPORT_FILL_MAP.md` 및 `fill_report.py` 작성.
- **실측이 필요한 항목 (배포 당일)**: `go.sh infra` 재현성 타이밍(`timing.tsv`), `go.sh app` 스모크·관리자 `/admin` 신선도 화면·Grafana 화면·`rc4` 태그 해시, `go.sh measure` (`bench`, `backup`, `drill`, `ratelimit`), `go.sh s1`/`s4` 타임라인·Prometheus 캡처 3장·포스트모템, `go.sh down` `destroy` 캡처, NCP 콘솔 이용 요금 캡처 및 CB1 최종 단가 확인.
- **사람 결정이 필요한 항목**:
  1. `docs/REPORT.md` §13 회고 5개 질문 직접 작성.
  2. GitHub 공개 저장소 전환 여부(+2점, 전환 전 일반 clone `gitleaks` 재실행 필수) 및 `README.md` URL·시연 영상 링크 기입.
  3. 실DB 잔여 정정 표시 9건(`evidence/t24/stale_flags_real_db.txt`) 정리 SQL 실행 여부 및 T27 데이터 정책 판단(이견 13건·비물리 사건 기관 소재지 마커·`#4734` 모스크바 마커·허브 중첩).
  4. `docs/report_inbox/T28_tension_index.md` 도착 시 `REPORT.md` 본문 이관 및 `release-2026-12-rc4` 태그 해시 기입.
