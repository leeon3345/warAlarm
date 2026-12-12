# 채점 기준 대조표 (최종)

과제 안내서 6장의 평가 항목별로 리포트 절과 근거 파일을 연결한 표입니다. 근거는 모두 2026-12-06 ~ 07 NCP 실측과 12-11 로컬 재검증 기준입니다.
상태: **충족** = 설계·구현·근거 파일 모두 있음 / **부분** = 일부 지표가 미측정이거나 범위가 제한됨(리포트에 그대로 표시).

| 항목 (배점) | 세부 기준 | 리포트 | 대표 근거 | 상태 |
| :--- | :--- | :--- | :--- | :---: |
| **① 기획·요구사항 (8)** | 문제와 사용자 | §1, §1.2 | `src/war_alarm/web/`, 시연 영상 ① | 충족 |
| | 우선순위와 수치 목표 (SLI/SLO 9행) | §1.1, §1.3 | `evidence/k6_*.json`, `evidence/measure/` | 충족 (월 가용성·경보 지연은 미측정으로 표시) |
| | 규모 가정과 산정 근거 | §1.4 | `evidence/sizing/` | 충족 |
| **② 인프라 설계 (20)** | 도식과 구현의 일치 | §2.1 ~ §2.3 | `docs/img/diagram_01~12.svg`, [`REPORT_DIAGRAM_CROSSCHECK.md`](REPORT_DIAGRAM_CROSSCHECK.md), `terraform/main.tf` | 충족 |
| | 이중화와 SPOF | §2.5, §6.1 | `deploy/ncp/lb-mon/nginx/`, `evidence/scenarios/s1_20261207/` | 충족 |
| | 부하 분산·확장·캐시 | §2.2, §5 | nginx L1 + Redis L2, `evidence/k6_cache_on.json` | 충족 |
| | 네트워크와 접근 경로 분리 | §2.4, §4.1 | NACL/ACG(`terraform/`), tinyproxy allowlist, SFTP chroot | 충족 |
| | 대안 비교와 트레이드오프 | §2.6 | `wiki/DECISIONS.md` | 충족 |
| **③ 구축·재현성 (12)** | 서비스 동작 | §3, §9, 시연 영상 | `evidence/infra/smoke_*.txt`, `evidence/ui_final/` | 충족 |
| | Terraform 배포와 destroy 후 재생성 | §3.2 | `evidence/infra/deploy_20261206/timing.tsv` (295 s → 353 s → 294 s) | 충족 |
| | fmt·validate 통과와 변수 분리 | §3.1, §4.2 | `.github/workflows/infra-ci.yml`, `terraform/*.example`, `evidence/ci/green_run.png` | 충족 |
| **④ 검증·수치 (15)** | 부하 테스트와 병목 분석 | §5 | `evidence/k6_baseline.json`, `evidence/k6_cache_on.json` | 충족 |
| | 장애 주입과 페일오버 측정 | §6.1, §7 | `evidence/failover_drill_summary.json`, `evidence/scenarios/s1_20261207/` | 충족 |
| | SLI·SLO 정의와 달성 여부 | §1.3 | 위 측정 파일 | 충족 (월 가용성·수집 신선도 2행 △, 경보 발송 지연은 미측정으로 표시) |
| | 백업·복구와 RPO·RTO | §6.2 | `evidence/measure/drill_20261207.txt` (RPO 10 s, RTO 8.3 s) | 충족 |
| **⑤ 보안 (10)** | 접근 제어·최소 권한·네트워크 분리 | §4.1, §4.4 | `/admin` 401·`/docs` 404 스모크, 레이트 리밋 429 실측 | 충족 |
| | Terraform 정적 분석과 조치 | §4.3, 부록 A.1 | `evidence/ci/checkov_20261211.txt` (42 / 0 / 7, 스킵 사유 7건) | 충족 |
| | Policy as Code · 파이프라인 | §4.2 | `terraform/policies/`, `evidence/ci/pac_violation_test_20261211.txt` | 충족 |
| | 시크릿 관리와 라이선스 | §4.5 | `scripts/package_submission.sh`(gitleaks), `THIRD_PARTY.md`, `LICENSE` | 충족 |
| **⑥ AI 활용 (8)** | 활용 범위와 사전 설계·지침 | §12.1 | `ai-log.md` §0, `tasks/T04~T30` | 충족 |
| | AI 결과 확인 방법 | §12.2 | `scripts/verify_all.py`, PG pytest, 교차 브라우저 캡처 | 충족 |
| | AI가 틀린 사례 (2건 이상) | §12.3 | `ai-log.md` 사례 23건 | 충족 |
| **⑦ 창의·상용화 (7)** | 문제 선택과 차별점 | §11.1 | 긴장도 지수, 센서 맥락, AI 이견 보류, 정정 보도 분류 | 충족 |
| | 비용 구조 (월 비용 · 사용자당 비용) | §8.1, §11.2 | `evidence/infra/billing_*.png` (실청구 1,380원) | 충족 |
| | 규모 확장 시 변화와 위험 | §11.3, §11.4 | — | 충족 |
| **⑧ 시나리오 (20)** | 상황 설정과 대응 목표 | §7 | `scenarios/S1_*.md`, `scenarios/S4_*.md` | 충족 |
| | 재현과 대응 증거 (타임라인·로그·캡처) | §7 | `evidence/scenarios/s1_20261207/`, `s4_20261207/` | 충족 |
| | 개선 설계와 전후 수치 비교 | §7 | `evidence/ci/scenario_fixes_20261211.txt` | 충족 |
| | 포스트모템 | §7 | `scenarios/` 각 문서 포스트모템 절 | 충족 |
| **가산 (+2)** | 공개 저장소 주소 | README | https://github.com/leeon3345/warAlarm | README에 주소 기재 (채점 전 공개 전환) |

## 저장소 구성 (안내서 4장 예시 대비)

| 안내서 예시 | 이 저장소 |
| :--- | :--- |
| `README.md` | `README.md` |
| `docs/` | `docs/REPORT.md`, `docs/REPORT.pdf`, `docs/img/`, `docs/DEPLOY_RUNBOOK.md` |
| `terraform/` | `terraform/` (정책 파일 `terraform/policies/`) |
| `app/` · `config/` · `tests/` | `src/war_alarm/` · `deploy/` · `tests/` |
| `scenarios/` | `scenarios/` |
| `evidence/` | `evidence/` |
| `ai-log.md` | `ai-log.md` |
| 시연 영상 (권장) | 제출 zip의 `demo/warAlarm_demo.mp4`, README의 YouTube 링크 |
