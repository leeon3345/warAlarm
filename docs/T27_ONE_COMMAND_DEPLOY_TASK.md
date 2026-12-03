# T27. 원커맨드 배포·실측 래퍼 (`scripts/deploy/go.sh`)

- 작성: 2026-12-03 (설계 세션)
- 시작 조건: main `f00fc86` 이후, 배포 태그 `release-2026-12-rc3`
- 목적: 배포 당일 사람이 치는 명령을 약 30개에서 **단계별 1개(총 7~8개)**로 줄인다. 사람은 `go.sh <단계>` 실행, `yes` 확인, 녹화, 화면 캡처만 한다.
- 예상 작업 시간: 2시간 안팎

## 절대 하지 말 것
- 실제 NCP 접속, `terraform apply/destroy/plan`(실제 backend) 실행, 실제 VM에 SSH
- `~/.waralarm/*`, `~/.ssh/*`, `terraform/terraform.tfvars`, `terraform/backend.hcl`의 **내용 읽기·출력**(존재 여부와 키 이름 확인은 허용)
- 실제 IP·키·웹훅을 파일·로그·테스트에 쓰기
- `src/` 변경(이미지 내용을 rc2/rc3와 같게 유지)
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

## 통과 게이트
- [ ] `bash -n`, shellcheck(있으면) 경고 0
- [ ] `go.sh <모든 단계> --dry-run` 통과, 출력에 실제 IP·키 없음
- [ ] Step 1 회귀 테스트 + 전체 pytest(PostgreSQL 포함, skipped 0)
- [ ] `git diff main -- src/` 비어 있음, gitleaks 통과
- [ ] `git grep -n "release-2026-12-rc3"` 결과가 역사적 기록과 REPORT §3뿐

## 완료 보고 양식
1. 커밋 해시와 브랜치
2. `go.sh` 단계별 dry-run 출력 요약(각 10줄 이내)
3. 사람이 배포 당일 칠 명령 전체 목록
4. 자동화하지 못하고 사람에게 남긴 것과 이유
5. 사람이 병합 후 할 일: CI 그린 확인 → `release-2026-12-rc4` 태그·push → REPORT §3 해시 기록
