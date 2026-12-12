# T19-B: T19 결정 사항 반영 + 실측 전 코드 동결

- **작성일**: 2026-11-25
- **대상 브랜치**: `claude/t19-audit-followup-957bf0` (T19-1 ~ T19-6 커밋 이후)
- **판단 원칙**: 기말과제 채점 기준(`기말과제_안내서`)을 최우선으로 한다.
  - 미측정 항목 비중이 가장 크다: ③ 구축·재현성 12, ④ 검증·수치 15, ⑧ 시나리오 20.
  - 근거 없이 설명만 있으면 0점이다. 그러므로 **측정을 오염시키거나 측정 일정을 늦추는 변경은 하지 않는다.**
  - 리포트와 구현이 어긋나면 ② "도식과 구현의 일치"(4점)에서 감점된다. 그래서 문서 동기화도 이번 범위에 포함한다.
  - 탐지 품질과 UI는 ③ 서비스 동작(4)과 ⑦ 창의(2)에만 걸리므로, 위험한 변경은 보류한다.

---

## 결정 요약

| # | 질문 | 결정 | 근거(과제 관점) |
|---|---|---|---|
| 1 | k6 실행 위치와 레이트 리밋 | k6는 **사용자 PC**에서 실행(`run_ncp_benchmark.sh` 기존 설계 그대로). 이 PC의 공인 IP가 `ADMIN_SSH_CIDR`이므로 자동으로 예외다. `LOADTEST_CIDR`는 IP가 다를 때만 쓴다. 레이트 리밋 동작은 **별도 짧은 시험으로 429를 증빙**한다 | ④ 수치 오염 방지 + ⑤ 접근 제어 증빙을 따로 확보 |
| 2 | allowlist 파일을 certs 디렉터리에 둔 것 | **그대로 유지.** compose를 바꾸지 않아 실측 직전 위험이 작다. 대신 문서에 명시한다 | ② 구현과 문서 일치만 맞추면 감점 없음 |
| 3 | T14 벤치마크 수치 변경 | **REPORT.md 표를 새 수치로 갱신**하고 "T19 이후 재측정" 각주를 단다 | ② 문서·구현 불일치 방지, ⑥ AI 검증 근거 |
| 4 | 울릉도 사건군 미병합 | **병합 기준을 넓히지 않는다.** 리포트에 "알려진 한계"로 기록한다 | 사건을 삭제하는 동작을 실측 직전에 바꾸는 건 위험하고, 배점도 없음 |
| 5 | `consolidate` CLI 기본값 dry-run | **승인.** 단, orchestrator 잡이 apply 모드인지 명시하고 문서화한다 | 운영 안전 기본값 |
| 6 | 공식 출처 룰 오탐이 "AI 이견"으로 남는 문제 | **발송 정책을 보정한다**: AI 이견이면서 CRITICAL이 아닌 건은 자동 발송을 보류하고 "검토 필요"로 둔다. CRITICAL만 "AI 이견" 표시와 함께 발송한다 | 시연·시나리오 중 디스코드 오탐 폭주 방지. 미탐 방지(CRITICAL)는 유지 |

---

## 작업 순서

### Step A. 레이트 리밋 측정 공정성 (결정 1) — 30분

- [ ] `deploy/ncp/lb-mon/nginx/nginx.baseline.conf`에 T19에서 추가한 보안 블록을 **똑같이** 넣는다.
  - 대상: `geo`/`map`/`limit_req_zone`, `/admin|docs|openapi` location, `limit_except`, `limit_req`
  - 현재 baseline과 nginx.conf의 차이는 원래 **캐시뿐**이었다. 지금은 보안 설정까지 달라서 "캐시 전/후" 비교가 오염된다. 측정 중 baseline으로 전환한 동안 관리 경로가 열리는 문제도 같이 막는다.
  - 완료 조건: `diff`로 보면 두 파일이 캐시 관련 줄만 다르다.
- [ ] `scripts/evidence_rate_limit.sh` 추가 (k6가 이미 있으면 k6, 없으면 `curl` 루프)
  - 인자: `BASE_URL`
  - 동작: 예외가 아닌 출처 기준으로 `/api/v1/incidents`에 초당 약 30요청을 20초간 보내고, 상태코드 분포(200/429)만 출력한다.
  - 시험 절차는 스크립트 상단 주석에 적는다: lb-mon에서 `rate_limit_exempt.conf`의 본인 IP 줄을 잠시 주석 처리 → `nginx -s reload` → 실행 → 원복 → reload.
  - **절대 자동으로 원격 파일을 수정하지 않는다.** 절차만 안내한다.
- [ ] `wiki/OPERATIONS.md`의 부하 시험 절차에 한 줄 추가: "k6 출처 IP는 ADMIN_SSH_CIDR 또는 LOADTEST_CIDR에 있어야 하며, 없으면 429로 측정이 오염된다."

### Step B. 문서 동기화 (결정 2, 3) — 30분

- [ ] `docs/REPORT.md`
  - §9.3 T14 벤치마크 표: `scripts/measure_t14_false_positive_reduction.py`를 다시 실행해 **실제 출력값으로** deterministic 행과 관련 수치를 갱신한다. 각주: "T19(회고 규칙 보강) 이후 재측정, 하드스킵 2→3, LLM 호출 14→13".
  - 측정 원본 출력은 `evidence/t14_benchmark_after_t19.txt`로 저장한다.
  - §4 보안 절에 T19 관리 표면 차단을 3줄로 요약한다(앱 Basic 인증 fail-closed / nginx allowlist + 레이트 리밋 / 파일 위치는 certs 디렉터리, bootstrap이 생성). **`[실측 대기]` 자리는 건드리지 않는다.**
  - 알려진 한계 절(없으면 §10 회고 앞에 신설)에 결정 4를 기록한다: "인제스트 링커 창이 2시간이고 병합 기준이 보수적이라, 하루에 걸쳐 보도된 단일 사건이 여러 사건으로 남을 수 있다. 사건 삭제를 동반하는 기준 완화는 회귀 위험이 커서 보류했다. 향후 개선: 삭제 없는 '관련 사건 묶음' 표시."
- [ ] `deploy/ncp/web01/.env.example`, `deploy/ncp/web02-data/.env.example`에 `WAR_ALARM_ADMIN_USERNAME`과 `# WAR_ALARM_ADMIN_PASSWORD=<placeholder>`가 없으면 추가한다. production에서 미설정이면 관리 경로가 503이 된다는 주석도 단다. **실제 `.env` 파일은 열거나 수정하지 않는다.**

### Step C. CLI와 잡 모드 명시 (결정 5) — 15분

- [ ] orchestrator의 `consolidate_incidents` 잡이 apply로 실행되는지 확인하고, 코드 주석과 `wiki/OPERATIONS.md`에 "잡은 apply, CLI는 기본 dry-run(`--apply` 필요)"을 명시한다.
- [ ] 잡이 dry-run으로 돌고 있었다면 apply로 바꾸지 말고 **완료 보고에 그 사실만 적는다**(사람이 판단).

### Step D. AI 이견 발송 정책 보정 (결정 6) — 1~1.5h

- [ ] engine(`engine/service.py`의 발송 결정부) 또는 evaluator에서, 모든 fresh event 레코드가 `ai_dissent`인 사건은 다음처럼 처리한다.
  - 심각도 **CRITICAL**: 기존 매트릭스대로 발송하고, 메시지에 "AI 이견" 표시 유지(T19-5 동작 그대로).
  - 심각도 **HIGH 이하**: 매트릭스 결과가 발송이어도 **자동 발송을 보류**한다. `action`을 LOG_ONLY로 바꾸고 `matched_conditions.dispatch_held="ai_dissent"`를 기록한다. 대시보드에는 기존 "AI 이견" 배지와 함께 "검토 필요"를 표시한다.
- [ ] Prometheus 카운터 `war_alarm_ai_dissent_total{severity,dispatched}`를 추가한다(`api/metrics.py` 패턴을 따름). 리포트에서 오탐/미탐 트레이드오프 근거로 쓴다. 워커에 메트릭 엔드포인트가 없으면 이 항목은 생략하고 보고에 적는다.
- [ ] 테스트
  - 공식 + HIGH + 이견 → 아웃박스 0건, `dispatch_held` 기록
  - 공식 + CRITICAL + 이견 → 아웃박스 1건, "AI 이견" 포함
  - 이견 없는 공식 HIGH → 기존대로 발송(회귀 방지)
- [ ] `docs/REPORT.md` 알려진 한계 절에 한 줄: "공식 출처의 룰 오탐은 LLM이 단독으로 삭제하지 못하게 했다(미탐 방지). 대신 CRITICAL이 아니면 발송을 보류해 오탐 알림을 막는다."

### Step E. 게이트 통과 → main 병합 → 측정용 동결 — 30분

- [ ] `python scripts/verify_all.py` PASS
- [ ] PG 포함 전체 pytest: `WAR_ALARM_TEST_DATABASE_URL=… pytest -q` → **skipped 0**. 0이 아니면 병합하지 말고 사유를 보고한다.
- [ ] `alembic upgrade head` → `alembic downgrade -1` → `alembic upgrade head`를 로컬 PG에서 왕복 확인한다(0012 마이그레이션).
- [ ] `nginx -t` 문법 검사: `docker run --rm -v $PWD/deploy/ncp/lb-mon/nginx/nginx.conf:/etc/nginx/nginx.conf:ro -v <임시 certs 디렉터리>:/etc/nginx/certs:ro nginx:1.27-alpine nginx -t`. baseline.conf도 같은 방식으로 확인한다. 임시 디렉터리에는 더미 `admin_allow.conf`, `rate_limit_exempt.conf`와 자체서명 인증서를 생성한다.
- [ ] gitleaks 통과(`gitleaks detect --redact`).
- [ ] main으로 병합하고 태그를 단다: `measure-freeze-2026-11`. **push는 사람이 확인한 뒤에 한다.** 병합까지만 하고 보고한다.

---

## 이번 범위에서 하지 말 것

- T19 Step 7(UI 정돈)은 **이번에 하지 않는다.** k6는 `/api/v1/incidents`와 `/health/ready`만 호출하므로 UI 변경은 측정값에 영향이 없다. 실측이 끝난 뒤 별도 세션에서 진행한다. 이 동결 태그 이후에 작업한다.
- 병합 기준이나 링커 시간 창 변경(결정 4)
- `docker-compose.yml`, `terraform/` 수정
- 실제 `.env` 값 읽기·출력·수정
- 원격 서버 접속이나 배포

## 완료 보고 형식 (이 파일 맨 아래 `## 완료 보고`)

- Step별 상태와 커밋 해시
- pytest 결과(`N passed, 0 skipped`)와 alembic 왕복 결과
- baseline/nginx.conf `diff` 요약(캐시 줄만 다른지)
- T14 재측정 수치 표
- 결정 5 확인 결과(잡 모드)
- 병합 커밋과 태그 이름
- 사람이 판단해야 할 남은 사항


---

## 완료 보고

| Step | 상태 | 커밋 |
|---|---|---|
| A 레이트 리밋 공정성 | 완료 | `15f618b` |
| B 문서 동기화 | 완료 | `15f618b` |
| C 잡 모드 명시 | 완료 | `15f618b` |
| D AI 이견 발송 보정 | 완료(카운터 항목 생략) | `3cbf2f2` |
| E 게이트·병합·태그 | 아래 참조 | 병합 커밋·태그는 아래 |

- **pytest**: PG 포함 `662 passed, 0 skipped`. `verify_all.py` 5개 게이트 PASS(ruff, mypy, secret-scan, pytest, runtime smoke).
- **alembic 왕복**: `upgrade head → downgrade -1 → upgrade head` 성공, 현재 `0012_t19_incident_correction (head)`.
- **nginx -t**: `nginx.conf`, `nginx.baseline.conf` 모두 통과(더미 certs + allowlist 사용).
- **baseline vs nginx.conf diff**: 두 파일은 캐시 관련 줄(`proxy_cache_path`, `proxy_cache*`, `X-Cache-Status`, 헤더 3줄, 주석)만 다르다. 보안 블록(`geo/map/limit_req_zone`, admin location, `limit_except`, `limit_req`)은 동일. `tests/test_t19_admin_lockdown.py`가 이를 검증한다.
- **T14 재측정**(`evidence/t14_benchmark_after_t19.txt`): 하드스킵 3, LLM 호출 13.

| 모드 | 지도 오탐 | 전체 오경보 | 실제 위기 재현율 | 4대 분야 정확도 |
|---|---|---|---|---|
| pre_t14_baseline | 4/6 (66.7%) | 5/6 (83.3%) | 6/6 | 3/4 (75%) |
| t14_deterministic | 0/6 (0%) | 2/6 (33.3%) | 6/6 | 3/4 (75%) |
| t14_hybrid_gemini | 0/6 (0%) | 0/6 (0%) | 6/6 | 4/4 (100%) |

- **결정 5 확인**: orchestrator `consolidate_incidents` 잡은 **apply 모드**(트랜잭션 커밋)다. CLI는 기본 dry-run. 코드 주석과 `wiki/OPERATIONS.md`에 명시. 이미 dry-run으로 돌던 것을 바꾼 것은 아니다.
- **결정 6**: 모든 fresh event 레코드가 `ai_dissent`이고 심각도가 CRITICAL이 아니면 `action=LOG_ONLY`, `matched_conditions.dispatch_held="ai_dissent"`. CRITICAL은 발송(+"AI 이견"). `allow_single_source_high` 옵션도 이 보류를 덮어쓰지 못한다. 카드에는 "AI 이견"과 "검토 필요" 배지. 테스트: 공식+HIGH+이견→아웃박스 0, 공식+CRITICAL+이견→1(payload `ai_dissent`), 이견 없는 공식 HIGH→1(회귀 방지), 보류 코드를 끄면 실패하는 변이 검증 포함.
- **Prometheus 카운터 `war_alarm_ai_dissent_total`: 생략.** 워커/엔진에는 메트릭 엔드포인트가 없고 `MetricsCollector`는 API 앱 전용이다. 트레이드오프 근거는 `matched_conditions.dispatch_held`가 담긴 `event_assessments`를 집계해서 얻을 수 있다.
- **gitleaks**: 병합 후 메인 저장소에서 git 모드로 실행한 결과는 아래 "병합" 항목 참조.

### 병합·동결 결과
- 병합 커밋: `afa8d6c` (`main`, `--no-ff`). 병합 후 메인 트리에서 `662 passed, 0 skipped`, gitleaks(git 모드, 45 커밋) `no leaks found`. (병합 전 워크트리 `--no-git` 스캔의 4건은 기존 테스트 파일의 합성 값으로, git 모드의 `.gitleaksignore` fingerprint로 허용되는 항목이다.)
- 태그: `measure-freeze-2026-11` (이 보고 문서를 담은 `main` 커밋). **push는 하지 않았다** — 사람이 확인한 뒤 `git push origin main measure-freeze-2026-11`.
- 포함되지 않은 것: T19 Step 7(UI) — `claude/t19-step7-ui-wip` 브랜치에 보관.
- 배포 전 사람이 할 일: 실제 `deploy/ncp/*/.env`에 `WAR_ALARM_ADMIN_PASSWORD` 추가, `bootstrap-lb-mon.sh` 재실행으로 `admin_allow.conf`·`rate_limit_exempt.conf` 생성(없으면 nginx 기동 실패), k6 출발 IP가 `ADMIN_SSH_CIDR`/`LOADTEST_CIDR`에 있는지 확인.
