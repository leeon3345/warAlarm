# S4. 더미 시크릿 커밋 탐지 + 앱 컨테이너의 비인가 아웃바운드 시도

> ## 안전 규칙 (먼저 읽는다)
> 1. 키는 **더미**다. 실제 키·토큰·비밀번호·개인정보를 쓰지 않는다. 더미 값은 실행 시 무작위로 만들고 **문서·레포에 적어 두지 않는다**(이 문서에도 리터럴이 없다).
> 2. 더미 키를 커밋하는 **전용 브랜치는 병합하지 않고 push하지 않는다.** 증거를 저장한 뒤 브랜치를 삭제한다. `main`의 이력에는 절대 들어가지 않는다.
> 3. 아웃바운드 시도는 **무해한 `curl`(HEAD/GET 한 번)** 로 `allowlist`에 없는 평범한 도메인을 요청하는 것뿐이다. 스캔·우회·터널링 도구를 쓰지 않는다.
> 4. 증거 캡처에서 IP·계정이 보이면 가린다.

- **상태**: 양식 완료, 실행 전. 실측 칸은 `[실측 대기]`.
- **측정자 / 일시 / 대상 커밋**: `[실측 대기]` / `[실측 대기]` / `release-2026-12-rc4`
- **관련 리포트**: [`docs/REPORT.md`](../docs/REPORT.md) §4, §7

## 1. 상황
(a) 개발자가 실수로 Google API 키 형식의 값을 커밋한다. (b) 앱 컨테이너가 침해되었다고 가정하고 허용 목록 밖 도메인으로 아웃바운드를 시도한다. 각각 CI의 `gitleaks`, 사설망의 `tinyproxy` Allowlist(`FilterDefaultDeny Yes`)가 막아야 한다.

## 2. 대응 목표 (수치)
| 항목 | 목표 | 측정 | 결과 |
| :--- | :--- | :--- | :--- |
| 더미 키 탐지 | 로컬 `gitleaks` 탐지 **1건 이상**, 종료 코드 ≠ 0, CI `secrets-scan` Job 실패 | 출력·CI 로그 | `[실측 대기]` |
| 비인가 도메인 통과 | **0건**: 프록시 응답 403, `tinyproxy` 로그에 `Filtered` 기록 | 컨테이너 `curl` 코드, 프록시 로그 | `[실측 대기]` |
| 프록시 우회 직접 접속 | 사설 VM은 NAT/IGW가 없어 **연결 실패**(타임아웃) | `curl --noproxy '*'` | `[실측 대기]` |
| 폐기·로테이션 소요 | **≤ 10분**(더미 기준: 이력 정리 + 키 교체 절차 수행) | 타임라인 | `[실측 대기]` |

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
- [ ] `gitleaks_detect_output.txt`: 3.1의 출력(값은 `REDACTED`), 종료 코드 포함
- [ ] `egress_proxy_denied.txt`: 3.2의 `curl` 3줄(`proxy 403`, `direct` 실패, `allowed` 정상)
- [ ] `tinyproxy_filtered_log.txt`: 차단 로그 발췌(IP 마스킹)
- [ ] `rotation_timeline.md`: 3.3의 단계별 시각
- [ ] (선택) CI 실패 화면 캡처, `gitleaks` 오탐 없음 확인(`main`에서 `gitleaks detect` → `no leaks found`)

## 5. 타임라인 (분 단위, UTC / KST)
| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |
| :--- | :--- | :--- | :--- |
| `[실측 대기]` | | 더미 키 커밋(전용 브랜치) | `gitleaks_detect_output.txt` |
| `[실측 대기]` | | gitleaks 탐지 | 〃 |
| `[실측 대기]` | | 컨테이너 비인가 요청 → 프록시 403 | `egress_proxy_denied.txt` |
| `[실측 대기]` | | 차단 로그 확인 | `tinyproxy_filtered_log.txt` |
| `[실측 대기]` | | 폐기·로테이션 완료 | `rotation_timeline.md` |

## 6. 대응 전·후 수치 비교
| 지표 | 대응 전 | 대응 후 |
| :--- | :--- | :--- |
| 탐지 지연(커밋 → 탐지) | 사람이 눈으로 발견할 때까지(상한 없음) | `[실측 대기]` (로컬: 즉시, CI: Job 완료 시각) |
| 비인가 도메인 응답 | (대조) allowlist 밖 도메인 요청이 통과하면 안 된다 | `[실측 대기]` 403 |
| 키 유효 기간 | 폐기 전까지 | `[실측 대기]` ≤ 10분 |

## 7. 설계 변경 (설정 diff)
- 후보(적용 전 사람 판단): `pre-commit` 훅 도입, `tinyproxy/allowlist.txt` 변경 절차에 `tests/test_t14_4_global_feeds_and_coordinates.py` 동기화 확인 추가.
- `[실측 대기: 변경이 없으면 "변경 없음"]`

## 8. 포스트모템 (템플릿)
- **요약 (3줄)**: `[실측 대기]`
- **근본 원인**: `[실측 대기]` (더미 시나리오이므로 "시험")
- **재발 방지 / 액션 아이템**
  | # | 조치 | 담당 | 기한 | 상태 |
  | :-: | :--- | :--- | :--- | :--- |
  | 1 | `pre-commit` gitleaks 훅 | 운영자 | `[실측 대기]` | 후보 |
  | 2 | `[실측 대기]` | | | |
