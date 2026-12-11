# S4. 더미 시크릿 커밋 탐지 + 앱 컨테이너의 비인가 아웃바운드 시도

> ## 안전 규칙 (먼저 읽는다)
> 1. 키는 **더미**다. 실제 키·토큰·비밀번호·개인정보를 쓰지 않는다. 더미 값은 실행 시 무작위로 만들고 **문서·레포에 적어 두지 않는다**(이 문서에도 리터럴이 없다).
> 2. 더미 키를 커밋하는 **전용 브랜치는 병합하지 않고 push하지 않는다.** 증거를 저장한 뒤 브랜치를 삭제한다. `main`의 이력에는 절대 들어가지 않는다.
> 3. 아웃바운드 시도는 **무해한 `curl`(HEAD/GET 한 번)** 로 `allowlist`에 없는 평범한 도메인을 요청하는 것뿐이다. 스캔·우회·터널링 도구를 쓰지 않는다.
> 4. 증거 캡처에서 IP·계정이 보이면 가린다.

- **상태**: 실행 완료(NCP, 2026-12-07 00:45~00:46 KST, 더미 시크릿만 사용), 목표 충족. 개선 ②는 2026-12-11 코드 반영(재배포 검증 없음).
- **측정자 / 일시 / 대상 커밋**: 이온 / 2026-12-06 15:45:38 ~ 15:46:28 UTC (`go.sh s4`) / `release-2026-12-rc4`(`a252f31`)
- **관련 리포트**: [`docs/REPORT.md`](../docs/REPORT.md) §4, §7

## 1. 상황
(a) 개발자가 실수로 Google API 키 형식의 값을 커밋한다. (b) 앱 컨테이너가 침해되었다고 가정하고 허용 목록 밖 도메인으로 아웃바운드를 시도한다. 각각 CI의 `gitleaks`, 사설망의 `tinyproxy` Allowlist(`FilterDefaultDeny Yes`)가 막아야 한다.

## 2. 대응 목표 (수치)
| 항목 | 목표 | 측정 | 결과 |
| :--- | :--- | :--- | :--- |
| 더미 키 탐지 | 로컬 `gitleaks` 탐지 **1건 이상**, 종료 코드 ≠ 0, CI `secrets-scan` Job 실패 | 출력·CI 로그 | ✅ 로컬 탐지 **1건**, `exit=1`(대조군 clean clone 0건, `exit=0`). CI는 더미 브랜치를 push하지 않아 미실행 |
| 비인가 도메인 통과 | **0건**: 프록시 응답 403, `tinyproxy` 로그에 `Filtered` 기록 | 컨테이너 `curl` 코드, 프록시 로그 | ✅ **0건** 통과: `CONNECT tunnel failed, response 403`, 로그 `Proxying refused on filtered domain "example.org"` |
| 프록시 우회 직접 접속 | 사설 VM은 NAT/IGW가 없어 **연결 실패**(타임아웃) | `curl --noproxy '*'` | ✅ `Connection timed out after 10002 ms` |
| 폐기·로테이션 소요 | **≤ 10분**(더미 기준: 이력 정리 + 키 교체 절차 수행) | 타임라인 | ✅ **47 s**(탐지 → 절차 완료 기록, 더미 기준 리허설) |

## 3. 재현 절차
- **원커맨드 경로(권장)**: `scripts/deploy/go.sh s4` — 임시 일반 clone에서 랜덤 더미 키(화면 미출력) 생성·커밋·gitleaks 탐지·삭제, `web02` 컨테이너 `curl` 3줄 + `tinyproxy` 차단 로그 마스킹 발췌, `rotation_timeline.md` 생성을 `evidence/scenarios/s4_<날짜>/`에 자동 저장한다. 아래는 세부 수동 절차다.

### 3.1 더미 키 커밋 → gitleaks 탐지 (로컬, 일반 clone에서)
```bash
# 1) 일반 clone 사본에서 작업한다(워크트리 금지: gitleaks git 모드가 .git 파일을 읽지 못하고도 "no leaks"를 낸다)
git clone --no-hardlinks . /tmp/waralarm-s4 && cd /tmp/waralarm-s4
git checkout -b scenario/s4-dummy-secret
# 2) 더미 키 생성(35자, Google API 키 형식) — 값은 화면/문서에 남기지 않는다
printf 'GEMINI_API_KEY=AIza%s\n' "$(LC_ALL=C tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c 35)" > deploy/.s4_dummy.env
git add -f deploy/.s4_dummy.env && git commit -m "scenario S4: dummy key (never merge)"
# 3) 탐지
docker run --rm -v "$PWD":/repo zricethezav/gitleaks:v8.21.2 detect --source /repo --redact --no-banner ; echo "exit=$?"
```
기대: `leaks found: 1`(RuleID `gcp-api-key`), `exit=1`, 값은 `REDACTED`.
CI 확인(선택, 사람이 결정): 같은 브랜치를 **비공개 포크/별도 저장소**에서만 push해 `infra-ci.yml`의 `secrets-scan` Job이 실패하는지 본다. 이 저장소의 원격에는 push하지 않는다.

### 3.2 컨테이너에서 비인가 도메인으로 아웃바운드
```bash
# vm-web02-data 에서 (ssh wa-web02). 앱 컨테이너는 HTTP(S)_PROXY=10.30.1.10:8888 로 강제된다.
sudo docker exec waralarm_web02_api curl -sS -m 10 -o /dev/null -w 'proxy %{http_code}\n' -I https://example.org        # 기대: 403 (CONNECT 거부)
sudo docker exec waralarm_web02_api curl -sS -m 10 -o /dev/null -w 'direct %{http_code}\n' --noproxy '*' -I https://example.org  # 기대: 실패(타임아웃/연결 불가)
sudo docker exec waralarm_web02_api curl -sS -m 10 -o /dev/null -w 'allowed %{http_code}\n' -I https://www.who.int           # 기대: allowlist 도메인은 200/3xx (대조군)
# lb 에서 차단 로그 확인 (ssh wa-lb)
sudo docker logs --since 5m waralarm_tinyproxy 2>&1 | grep -i -E 'filter|denied|example\.org' | tail -20
```
참고: `HTTP_PROXY` 환경 변수가 없는 호출(직접 소켓)은 DOCKER-USER와 NACL이 막는다. IP 리터럴(`https://93.184.216.34`)은 tinyproxy의 IP 리터럴 차단 대상이다 — 필요하면 한 번만 시험한다.

### 3.3 폐기·로테이션 (더미 기준)
1. **폐기 선언**: 탐지된 키를 "유출된 것"으로 취급한다(실제라면 먼저 발급처에서 키를 **폐기/비활성화**).
2. **이력 정리**(전용 브랜치이므로): `git checkout main && git branch -D scenario/s4-dummy-secret`, 임시 clone 삭제. 실제 레포였다면 `git filter-repo`/BFG로 이력에서 제거하고 모든 clone을 갱신해야 한다.
3. **로테이션**: 새 키 발급 → `~/.waralarm/env/web02.env`의 해당 키 교체 → `scripts/deploy/push_env.sh web02` → 컨테이너 재시작(`docker compose up -d --force-recreate worker`).
4. **재발 방지**: `scripts/verify_all.py`의 `AIza` 스캔과 CI `gitleaks`가 이미 켜져 있다. 추가 후보: `pre-commit` 훅(`gitleaks protect --staged`).
5. 걸린 시간을 기록한다.

## 4. 수집할 증거 체크리스트
저장 위치: `evidence/scenarios/s4_<날짜>/` (`go.sh s4` 자동 저장)
- [x] `gitleaks_detect_output.txt`: 3.1의 출력(값은 `REDACTED`), 종료 코드 포함
- [x] `egress_proxy_denied.txt`: 3.2의 `curl` 3줄(`proxy 403`, `direct` 실패, `allowed` 정상)
- [x] `tinyproxy_filtered_log.txt`: 차단 로그 발췌(IP 마스킹)
- [x] `rotation_timeline.md`: 3.3의 단계별 시각
- [x] (선택) `gitleaks` 오탐 없음 확인: `gitleaks_control_clean.txt`(clean clone, `no leaks found`). CI 실패 화면은 push하지 않아 없음

## 5. 타임라인 (UTC / KST)
| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |
| :--- | :--- | :--- | :--- |
| 15:42:51 | 00:42:51 | (시나리오 전) 미 국방부 RSS 리다이렉트 도메인 `www.war.gov`가 allowlist 밖이라 차단됨 — 실제 운영 중 발생 | `tinyproxy_filtered_log.txt` |
| 15:45:38 | 00:45:38 | 더미 키 커밋(전용 브랜치) | `gitleaks_detect_output.txt` |
| 15:45:41 | 00:45:41 | gitleaks 탐지(`leaks found: 1`) = 폐기 선언, 임시 clone·전용 브랜치 삭제(push·병합 없음) | 〃 |
| 15:45:49 | 00:45:49 | 컨테이너 비인가 요청(`example.org`) 프록시 차단 로그 | `tinyproxy_filtered_log.txt` |
| 15:46:27 | 00:46:27 | `egress_proxy_denied.txt` 기록: proxy 403 / direct 타임아웃 / allowed 200 | `egress_proxy_denied.txt` |
| 15:46:28 | 00:46:28 | 차단 로그 확인, 로테이션 절차 완료 기록(더미 기준 리허설) | `rotation_timeline.md` |

## 6. 대응 전·후 수치 비교
| 지표 | 대응 전 / 대조군 | 대응 후 |
| :--- | :--- | :--- |
| 탐지 지연(커밋 → 탐지) | 사람이 눈으로 발견할 때까지(상한 없음) | **3 s**(로컬 gitleaks) |
| 시크릿 스캔 결과 | 대조군 clean clone: 0건(`exit=0`) | 더미 키 커밋: **1건**(`exit=1`) |
| 비인가 도메인 응답 | 허용 도메인(대조): 200 | 비인가: **403**, 직접 연결: 타임아웃 |
| 키 유효 기간 | 폐기 전까지 | **47 s**(더미 리허설. 실제 키라면 발급처 폐기가 먼저) |
| 프록시 차단 집계(관리자 수집 장애 로그) | `other` 22건(원인 안 보임) | `proxy_denied` 22건(개선 ②, 같은 메시지 재분류) |

## 7. 설계 변경 (설정 diff)
- **Terraform 변경 없음**: 사설 서브넷 라우트 테이블에 IGW·NAT가 없고 ACG가 8888을 web01·web02에만 여는 구조가 처음부터 있었다.
- **개선 ② (2026-12-11 코드 반영)**: 프록시 차단(`httpx.ProxyError`, "403 Filtered")은 수집기가 `UNKNOWN`으로 보고해 관리자 콘솔에서 `other`로 집계됐다. `src/war_alarm/monitoring/ops_log.py`의 `classify_ingest_error()`가 `UNKNOWN`에도 프록시 힌트를 적용하도록 고치고 테스트 케이스를 추가했다(`tests/test_t28b_ops_observability.py`). 전후: `evidence/ci/scenario_fixes_20261211.txt`.
- 후보(미적용): `pre-commit` gitleaks 훅, `tinyproxy/allowlist.txt` 변경 시 `tests/test_t14_4_global_feeds_and_coordinates.py` 동기화 확인.

## 8. 포스트모템
- **요약**: 더미 키 커밋은 3 s 만에 탐지됐고, 컨테이너의 비인가 외부 통신은 프록시 403·직접 경로 없음으로 0건 통과했다. 폐기·로테이션 절차는 47 s에 기록까지 끝났다(더미 리허설).
- **근본 원인**: 시험(더미 시나리오). 드러난 문제 ① 워크트리에서 gitleaks를 돌리면 이력을 못 보고도 "no leaks"가 나옴 ② 프록시 차단이 `other`로 집계돼 실제 운영 중 국방부 피드 장애 원인이 바로 보이지 않음.
- **재발 방지 / 액션 아이템**
  | # | 조치 | 담당 | 기한 | 상태 |
  | :-: | :--- | :--- | :--- | :--- |
  | 1 | 프록시 차단을 `proxy_denied`로 분류(문제 ②) | 운영자 | 2026-12-11 | **완료**(코드·테스트, 재배포 전) |
  | 2 | 스캔은 일반 clone에서만(`scripts/package_submission.sh` 강제), CI gitleaks 전 이력 | 운영자 | 2026-11-27 | 완료 |
  | 3 | `pre-commit` gitleaks 훅 | 운영자 | 다음 배포 | 후보 |
  | 4 | 국방부 피드 새 도메인(`www.war.gov`) allowlist 반영 여부 결정 | 운영자 | 다음 배포 | 검토 |
