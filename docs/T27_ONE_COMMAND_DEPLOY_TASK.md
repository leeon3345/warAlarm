# T27. 원커맨드 배포·실측 래퍼 (`scripts/deploy/go.sh`)

- 작성: 2026-12-03 (설계 세션)
- 시작 조건: main `f00fc86` 이후, 배포 태그 `release-2026-12-rc3`
- 목적: 배포 당일 사람이 치는 명령을 약 30개에서 **단계별 1개(총 7~8개)**로 줄인다. 사람은 `go.sh <단계>` 실행, `yes` 확인, 녹화, 화면 캡처만 한다.
- 예상 작업 시간: 4~5시간. **우선순위**: ① Step 1·2·3·4·6(배포를 막는 것) → ② Step 5·7(화면) → ③ Step 8·9(데이터 품질). 시간이 모자라면 ①까지 끝낸 시점에 중간 보고하고 사람 판단을 받는다.

## 절대 하지 말 것
- 실제 NCP 접속, `terraform apply/destroy/plan`(실제 backend) 실행, 실제 VM에 SSH
- `~/.waralarm/*`, `~/.ssh/*`, `terraform/terraform.tfvars`, `terraform/backend.hcl`의 **내용 읽기·출력**(존재 여부와 키 이름 확인은 허용)
- 실제 IP·키·웹훅을 파일·로그·테스트에 쓰기
- `src/` 변경은 **Step 5·7(화면: `web/templates`, `web/static`)과 Step 8·9(분류·지명·좌표 판정 코드)**만 허용한다(rc4는 어차피 새 이미지). DB 스키마·마이그레이션 추가 금지, 각 수정에는 회귀 테스트 필수.
- 로컬 DB의 기존 데이터 일괄 수정(재분류·좌표 재계산)은 **dry-run 결과만** 만든다. 적용은 사람이 결정한다.
- main 병합, push, 태그(사람이 한다)

## 현재 빈틈 (런북 §4를 그대로 따를 때 사람이 막히는 곳)
1. **`ship_image.sh`가 5단계 중간에 멈춘다.** 깨끗한 작업 트리 검사(`git status --porcelain`)가 4~5단계에서 생긴 untracked 로그(`evidence/infra/deploy_<날짜>/`)까지 더럽다고 본다.
2. 이 PC 공인 IP가 `terraform.tfvars`의 `admin_ssh_cidr`, `lb.env`의 `LOADTEST_CIDR`과 같은지 사람이 확인해야 한다.
3. `terraform output`의 인스턴스 번호 3개를 사람이 `get_root_password.sh`에 복사한다.
4. `WAR_ALARM_BACKUP_SFTP_EXPECTED_UID`를 사람이 `ssh wa-lb id -u waralarm-backup`으로 읽어 web02.env에 넣는다.
5. destroy/apply 소요 시간을 사람이 잰다(REPORT §3.2).
6. 시나리오 S1/S4는 문서의 명령을 복붙하고 타임라인을 손으로 적는다.
7. 증거를 레포로 모으고 마스킹을 손으로 점검한다.

## Step 1. `ship_image.sh` 깨끗함 검사 완화
- [ ] untracked 파일 중 **`evidence/` 아래만** 무시한다. tracked 파일 변경과 `evidence/` 밖 untracked는 지금처럼 실패.
- [ ] 회귀 테스트: 임시 git 레포에서 ① evidence 아래 untracked → 통과 ② src 수정 → 실패 ③ 루트 untracked → 실패.

## Step 2. `scripts/deploy/go.sh <단계>` 작성
공통 규칙:
- 각 단계 시작 시 녹화할 클립 이름을 크게 출력한다(예: `🎥 지금 녹화 시작: 02_인프라`). 번호는 런북 🎥 [n/8]과 같게.
- 모든 출력은 기존 `lib.sh`의 마스킹 로그(`wa_init_log`)를 탄다. 각 하위 단계의 시작/끝 시각(UTC·KST)과 소요 초를 `evidence/infra/deploy_<날짜>/timing.tsv`에 남긴다.
- 실패하면 실패한 하위 단계 이름과 런북 §5의 해당 행 제목을 출력하고 멈춘다. `--from <하위단계>`로 이어서 실행할 수 있다(완료 표시는 `deploy_<날짜>/.go_state`).
- 모든 단계가 `--dry-run`을 지원한다(기존 스크립트의 `--dry-run` 재사용, NCP·SSH 호출 없음).

| 단계 | 하는 일 | 사람이 하는 것 |
| :--- | :--- | :--- |
| `preflight` | 도구 확인, `ncp.env` 키 **개수**, `push_env.sh --check-only` ×3(web02의 UID 누락만 허용), HEAD == 배포 태그·깨끗함(Step 1 기준), **공인 IP 일치 검사(값 출력 금지, OK/불일치만)**, backend 초기화 여부 | 불일치 항목 수정 |
| `infra` | init → plan(`waralarm.tfplan`) → 추가 수 요약 → `yes` 입력 시 apply → "재현성 destroy→apply 할까요?" `yes` 시 destroy(terraform 자체 확인 프롬프트 유지, `-auto-approve` 금지) → plan → apply. 두 번의 소요 시간 기록 | `yes` 2~3번 |
| `app` | `terraform output`으로 인스턴스 번호 읽기 → root 비번 ×3 → `ssh_config.sh --add-include` → harden ×3 → `ssh wa-* hostname` ×3 → sync ×3 → push_env lb → make_certs → bring_up egress → **UID 자동 기입**(web02.env의 그 키 한 줄만 값 출력 없이 교체/추가) → push_env web01·web02 → setup_backup_sftp → bring_up docker → ship_image(태그 자동) → bring_up data app edge → smoke(`--insecure` 자동 판별) → post_deploy | 대기, 브라우저 확인 |
| `measure` | bench → backup → drill → ratelimit(런북 §4-7 순서). `measure <항목>`으로 하나만도 가능 | 대기 |
| `s1` | S1 문서 §3 절차를 실행: 전 smoke → 장애 주입·복구 → 후 smoke, nginx upstream 로그·Prometheus 스냅샷 수집, **타임라인 자동 기록** → `evidence/scenarios/s1_<날짜>/`. bench의 failover 결과로 체크리스트를 이미 채울 수 있으면 재사용하고 그 사실을 출력 | Prometheus 캡처 3장 |
| `s4` | S4 §3.1(임시 일반 clone, 더미 키 생성·값 미출력, gitleaks 탐지, clone 삭제) → §3.2(web02 컨테이너 curl 3줄, tinyproxy 차단 로그 마스킹 발췌) → §3.3 단계별 시각 기록. 증거 → `evidence/scenarios/s4_<날짜>/` | 대기 |
| `collect` | 증거 마스킹 점검: 공인 IPv4(10.x·127.x·0.0.0.0 제외), `ncp_iam_`, `AIza`, `discord.com/api/webhooks`, `BEGIN .*PRIVATE KEY`, 홈 경로. 걸린 곳을 **파일:줄 + 마스킹된 값**으로만 출력, 하나라도 있으면 실패 | 결과 확인 후 커밋 |
| `down` | `terraform destroy`(terraform 자체 확인 유지) → 소요 시간 기록 → 콘솔 확인 체크리스트(서버·공인 IP·블록 스토리지·로그인 키) 출력, `~/.waralarm/root_pw/*`·`known_hosts.waralarm` 정리 안내 | `yes`, 콘솔 확인 |

## Step 3. 런북 맨 앞에 "간단 경로" 추가
`docs/DEPLOY_RUNBOOK.md` 맨 앞에 §0으로 아래 형태를 넣고, 기존 §4는 "세부 절차(막힐 때 참조)"로 둔다.
```
git checkout release-2026-12-rc4
scripts/deploy/go.sh preflight
scripts/deploy/go.sh infra
scripts/deploy/go.sh app
scripts/deploy/go.sh measure
scripts/deploy/go.sh s1 && scripts/deploy/go.sh s4
(NCP 요금 화면 캡처)
scripts/deploy/go.sh collect
scripts/deploy/go.sh down
git checkout main → evidence 커밋
```

## Step 4. 배포 태그를 rc4로 (ai-log 사례 20 재발 방지)
`scripts/deploy/`가 바뀌므로 rc3로는 이 래퍼가 배포에 들어가지 않는다.
- [ ] 배포 대상 참조를 `release-2026-12-rc4`로 바꾼다: README 7행, 런북, `scenarios/S1·S4` 머리말, `dryrun_all.sh`·`ship_image.sh` 기본값/예시, `go.sh`. 역사적 기록(T22/T25 지시서, evidence, README 21행)은 그대로.
- [ ] REPORT §3의 해시는 건드리지 않는다(사람이 태그 직후 기록).

## Step 5. (추가) 지도·사건 목록이 비었을 때 원인 구분 — **진단 정보는 관리자 콘솔에만**
점검 결과: `dashboard.html`의 `refreshMapMarkers()`는 `if (!resp.ok) return;`으로 실패를 **조용히 무시**하고, 예외는 `console.warn`만 한다(4252·4314행 부근). 그래서 "사건이 없음"과 "불러오기 실패", "수집 멈춤"을 구분할 수 없다.
- [ ] **공개 상황판**: 중립 문구 한 줄만. ① 정상 + 0건 → "선택한 기간(N시간)에 표시할 사건이 없습니다" ② 실패 → "일시적으로 불러오지 못했습니다. 잠시 후 다시 시도합니다". HTTP 코드·요청 ID·수집 상태는 공개 화면에 **보이지 않는다**(공격 표면 노출 방지). 실패 시 이전 마커는 지우지 않는다.
- [ ] **관리자 콘솔**(기존 `require_admin` 보호 영역)에 "데이터 상태" 패널: 지도 API 최근 실패(HTTP 코드·시각·`X-Request-ID`), 마지막 수집 성공 시각(출처별 `last_success_at`, "N분 전", 15분 넘으면 경고색), 최근 N시간 사건 수(한반도/글로벌). 새 API가 필요하면 관리자 보호 하에서만 추가.
- [ ] 콘솔 로그에는 상태 코드와 `X-Request-ID`를 남긴다.
- [ ] 테스트: 지도 API 503/네트워크 오류/빈 배열 세 경우의 공개 문구, 공개 HTML에 진단 문자열(HTTP 코드·`last_success_at`)이 없음, 관리자 패널은 비인증 시 401/403.

## Step 6. (추가) Grafana 대시보드 프로비저닝
점검 결과: `deploy/ncp/lb-mon/grafana/provisioning/`에는 데이터소스만 있고 **대시보드가 없다**. 런북 🎥[4/8]·S1은 "Grafana(RPS·p95)"를 띄우라고 하지만 당일에 패널을 손으로 만들어야 한다.
- [ ] `provisioning/dashboards/` + 대시보드 JSON 1개("warAlarm 운영"), 기존 메트릭만 사용:
  - RPS: `sum(rate(war_alarm_http_requests_total[1m])) by (instance)`
  - 5xx 비율, 상태 코드별 요청: `war_alarm_http_requests_total`의 상태 라벨
  - p95: `histogram_quantile(0.95, sum(rate(war_alarm_http_request_duration_seconds_bucket[1m])) by (le, instance))` (경로 라벨이 있으면 `/api/v1/map/incidents` 패널 따로)
  - `up{job="waralarm-api"}`(S1 페일오버 구간 확인), 지도 캐시 hit/miss(`war_alarm_map_cache_requests_total`), LLM 요청·폴백(`war_alarm_llm_*`)
  - 라벨 이름은 실제 코드(`src/war_alarm` 메트릭 정의)와 `prometheus/` 스크레이프 설정을 읽고 맞춘다. 추측 금지.
- [ ] compose의 grafana 볼륨에 dashboards 프로비저닝 경로 추가, 기본 홈 대시보드로 지정. 관리자 비밀번호는 기존처럼 env에서.
- [ ] 게이트: JSON 문법 검사, 로컬에서 `docker compose` 설정 검증(`config`), 가능하면 로컬 Prometheus+Grafana로 패널이 뜨는지 한 번 확인(실제 NCP 아님).

## Step 7. (추가) 상단 내비게이션의 "관리자 콘솔" 버튼
점검 결과(스크린샷): `상황판`·`소개`는 글자 탭(활성 시 보라 밑줄)인데 `관리자 콘솔`만 항상 흰색 알약 버튼이라, 다른 페이지에 있어도 선택된 것처럼 보인다.
- [ ] 기본 상태는 다른 탭과 같은 글자 스타일(필요하면 작은 자물쇠 아이콘). **관리자 콘솔 페이지에 있을 때만** 활성 표시(다른 탭과 같은 밑줄 규칙, 또는 그때만 흰 테두리).
- [ ] 모든 페이지(상황판, 소개, 관리자 콘솔, 로그인/잠금 화면)에서 활성 탭이 정확히 하나인지 확인.
- [ ] **표현 수정**: 이 서비스는 이미 보도된 뉴스·공식 발표를 모아 등급을 매기는 것이지 사건을 미리 예측하는 조기경보가 아니다. `dashboard.html` 1639행 "한반도 안보·재난 조기경보"를 "한반도 안보·재난 위기 동향" 같은 사실적 표현으로 바꾸고, 화면·README·REPORT에 '조기경보/예측/사전 경보'처럼 과장된 표현이 더 있으면 같은 기준으로 고친다(문서는 `git grep`으로 확인, 바꾼 목록을 보고에 포함). Chromium·WebKit 캡처를 `evidence/t27/nav_*.png`로.

## Step 8. (추가) 사람 이름 "이재원"을 재난으로 오분류
점검 결과: 최근 기사에서 인명 "이재원"이 포함된 기사가 재난(위기 사건)으로 올라왔다. 코드에 `이재`·`재원` 문자열 키워드는 없으므로(설계 세션 grep 확인) 원인은 아직 모른다. **가정하지 말고 추적한다.**
- [ ] 로컬 DB에서 해당 기사·사건을 찾는다(`title/summary LIKE '%이재원%'`). 판정 경로(규칙 매치 근거, LLM 판정·이견 기록, 링커 `link_reason`)를 출력해 어느 단계에서 재난이 됐는지 확정한다.
- [ ] 원인에 맞게 고친다. 예: 부분 문자열 매치라면 인명 패턴 가드(성+이름 2~3음절 뒤 `씨/기자/의원/감독/선수/대표/교수/위원장` 등, 또는 따옴표 인용 인명) / LLM이라면 프롬프트·이견 정책 / 링커라면 병합 기준.
- [ ] 같은 유형이 더 있는지 최근 7일 사건에서 인명·고유명사 오탐을 훑어 표로 남긴다(`evidence/t27/name_false_positive_scan.txt`). 한 건만 막는 하드코딩 금지, 일반화된 가드 + 실제 제목을 쓴 회귀 테스트.
- [ ] 기존 오분류 데이터는 dry-run 재판정 결과만 남긴다.

## Step 9. (추가) 최근 7일 위기 사건 지도 매핑 점검 (한반도·글로벌 둘 다)
- [ ] 점검 스크립트 `scripts/audit_map_7d.py`(로컬 DB만): 최근 7일 사건마다 id·scope·severity·제목·지명·위경도·정밀도·`needs_review`를 표로 내고, 아래를 자동 판정한다.
  1. 한반도 범위 사건인데 좌표가 한반도 경계 밖 / 글로벌 사건인데 좌표가 한반도 안
  2. 좌표 없음(미매핑) 건수와 사유
  3. 같은 좌표에 몰린 사건(국가·도시 중심점 겹침)
  4. 제목·본문의 지명과 좌표 지역 불일치(배경 지명 오승격 포함, ai-log 사례 11 참고)
  5. **DB 기준 건수와 `/api/v1/map/incidents?days=7&scope=korea_impact|global` 응답 건수 대조**(필터·심각도 기본값 때문에 빠지는 것 포함, 빠지는 이유 표시)
- [ ] 결과를 `evidence/t27/map_audit_7d_before.txt`로 남기고, 체계적 오류는 고친 뒤 `..._after.txt`(dry-run 재계산 기준)로 전후 비교. 판단이 애매한 건은 "사람 확인 필요" 목록으로.
- [ ] 로컬 서버를 띄워 7일·한반도 / 7일·글로벌 지도 화면 캡처를 `evidence/t27/map_7d_{korea,global}.png`로.

## 통과 게이트
- [ ] `bash -n`, shellcheck(있으면) 경고 0
- [ ] `go.sh <모든 단계> --dry-run` 통과, 출력에 실제 IP·키 없음
- [ ] Step 1 회귀 테스트 + 전체 pytest(PostgreSQL 포함, skipped 0)
- [ ] `src/` 변경은 Step 5·7·8·9 범위만, 마이그레이션 추가 없음, gitleaks 통과
- [ ] `git grep -n "release-2026-12-rc3"` 결과가 역사적 기록과 REPORT §3뿐

## 완료 보고 양식
1. 커밋 해시와 브랜치
2. `go.sh` 단계별 dry-run 출력 요약(각 10줄 이내)
3. 사람이 배포 당일 칠 명령 전체 목록
4. 자동화하지 못하고 사람에게 남긴 것과 이유
5. Step 8 원인(어느 단계였는지)과 수정, Step 9 점검 요약(유형별 건수 전/후, 사람 확인 필요 목록)
6. 사람이 병합 후 할 일: CI 그린 확인 → `release-2026-12-rc4` 태그·push → REPORT §3 해시 기록
