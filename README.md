# warAlarm (WAR-ALARM)

공개 보도·공식 출처를 주기적으로 수집해 **규칙 엔진 + AI(Gemini) 이중 판정**으로 위기 등급을 매기고, **지도 상황판과 Discord 알림**으로 전달하는 한반도·글로벌 위기 OSINT 관제 시스템입니다.
사건을 미리 예측하거나 투자 판단을 돕는 서비스가 아니라, 이미 공개된 사실을 등급별로 분류·정리하는 정보 제공 전용 서비스입니다.

| 바로가기 | |
| :--- | :--- |
| 📄 리포트 | [`docs/REPORT.pdf`](docs/REPORT.pdf) · [`docs/REPORT.md`](docs/REPORT.md) |
| 🎬 시연 영상 (3분 25초) | [YouTube](https://youtu.be/AUuDYOiHJMM) · 제출 zip의 [`demo/warAlarm_demo.mp4`](demo/warAlarm_demo.mp4) |
| 🧪 시나리오 | [`scenarios/`](scenarios/) — S1 부하 중 `vm-web01` 정지 · S4 더미 키 유출 + 비인가 외부 통신 |
| 🤖 AI 활용 기록 | [`ai-log.md`](ai-log.md) — 역할 분담·사전 지침, AI 오류 교정 사례 23건 |
| 🚀 배포 런북 | [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md) — `go.sh` 원커맨드 배포·측정 절차 |
| ✅ 채점 기준 대조표 | [`docs/GRADING_CHECKLIST.md`](docs/GRADING_CHECKLIST.md) |
| 🔗 공개 저장소 | https://github.com/leeon3345/warAlarm |

![WarAlarm 3-VM 아키텍처 구성도](docs/img/diagram_01.svg)

**한반도 상황판** — 긴장도 지수 · 등급별 위기 지도 · 연안 AIS 선박

![한반도 상황판 메인 화면](docs/img/screen_korea.png)

**글로벌 범위** — 위험 마커 · 군용기 ADS-B · 하이브리드 위험 요약

![글로벌 범위 상황판](docs/img/screen_global.png)

---

## 주요 수치 (NCP 실측 2026-12-06 ~ 07)

| 지표 | 목표(SLO) | 결과 |
| :--- | :--- | :--- |
| 처리량 (`k6` 20 VU, 캐시 ON) | 위기 가정 150 req/s 근접 | **131.4 RPS**, 실패 0 % (캐시 OFF 99.2 RPS) |
| `/api/v1/incidents` p95 | ≤ 300 ms | ✅ **90.5 ms** |
| `/api/v1/map/incidents` p95 | ≤ 150 ms | ✅ **44.1 ms** (캐시 OFF 190.9 ms) |
| 오류율 | < 1 % | ✅ **0 %** (baseline · cache_on · failover) |
| 페일오버 (`vm-web01` 정지) | 장애 구간 실패 0건, 안정화 ≤ 30 s | ✅ **실패 0건, 안정화 1.19 s** |
| RPO / RTO | ≤ 6시간 / ≤ 30분 | ✅ **10 s / 8.3 s** (드릴 DB 기동 6.7 s + 복원 1.6 s, 13개 테이블 행 수 일치) |
| 재현성 | `apply` → `destroy` → 재`apply` | 295 s → 353 s → 294 s, 콘솔 수동 생성 0건 |
| 비용 (VAT 별도) | 월 비용 · 사용자당 비용 | 월 약 **267,600원** (s2-g3a × 3), 사용자당 평시 약 5,350원 · 실청구 **1,380원** (3.9시간) |

측정 근거와 해석은 리포트 §1.3, §3.2, §5~§8에 있습니다.

---

## 무엇을 하나

```text
공개 출처 30종 수집 → 정규화·좌표 부여 → 사건 병합 → 규칙 + AI 등급 판정 → 지도 상황판 · Discord 알림
```

| 단계 | 내용 | 코드 |
| :--- | :--- | :--- |
| 수집 | RSS/Atom·JSON 피드 30종(활성 27, 공식 11), 조건부 요청(`ETag`), 지수 백오프 | [`collector/`](src/war_alarm/collector/) |
| 정규화·병합 | `SKIP LOCKED` 영속 큐, 한반도·글로벌 가제티어 좌표, 정정 보도 감지, 사건 연결(Linker) | [`pipeline/`](src/war_alarm/pipeline/), [`engine/`](src/war_alarm/engine/) |
| 판정 | 결정론적 규칙 엔진 + Gemini 오버레이(Fail-Open, AI 이견 시 보류), 4대 분야(안보·금융·사이버·보건) | [`engine/`](src/war_alarm/engine/) |
| 알림 | 같은 트랜잭션의 Outbox → Discord 웹훅(토픽 채널 5개), 중복 방지 | [`notifier/`](src/war_alarm/notifier/) |
| 상황판 | 등급별 지도 마커, 긴장도 지수, 센서·시장 지표(ADS-B·AIS·환율·지진), 사건 상세·출처 타임라인, 관리자 콘솔 | [`api/`](src/war_alarm/api/), [`web/`](src/war_alarm/web/) |
| 운영 | 6시간 암호화 백업(AES-256-GCM → SFTP), 격리 복구 드릴, Watchdog | [`orchestrator/`](src/war_alarm/orchestrator/), [`backup/`](src/war_alarm/backup/) |

---

## 실행 방법

### 1) 대시보드 바로 보기 — 샘플 데이터 (DB·Redis·API 키 불필요)

**Python 3.12 이상**이 필요합니다(`python3 --version`으로 확인, 3.11 이하라면 `python3.12`로 실행).

```bash
git clone https://github.com/leeon3345/warAlarm.git && cd warAlarm   # 제출 zip이면 압축을 푼 폴더에서 시작
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/run_local_mock.py --serve --host 127.0.0.1 --port 8000
```

브라우저에서 **http://127.0.0.1:8000** 을 열면 상황판이 뜹니다(소개 `/about`). 오프라인 샘플 피드를 수집·판정한 결과를 `.cache/local_mock/`의 SQLite에 넣어 띄우는 방식이라, 실제 수집 데이터 대신 예시 사건이 보입니다. 지도 타일과 센서·시장 카드는 인터넷이 연결돼 있을 때만 채워집니다.

파이프라인 전체를 자동 점검만 하려면 `.venv/bin/python scripts/run_local_mock.py --smoke`를 실행합니다(수집 → 판정 → API 응답까지 확인 후 종료).

### 2) 로컬 Docker Compose 전체 스택

```bash
cp .env.example .env
docker compose up -d                 # PostgreSQL + Redis
docker compose --profile app up -d   # + 마이그레이션 · API · Worker · Orchestrator
```

### 3) NCP 3-VM 원커맨드 배포 · 실측

비밀 값(`ncp.env`, `env/*.env`, SSH 키)은 저장소 밖 `~/.waralarm/`에 둡니다. 자세한 절차는 [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md)에 있습니다.

```bash
git checkout release-2026-12-rc4
scripts/deploy/go.sh preflight   # 도구 · env 키 · 태그 · 접속 IP 확인
scripts/deploy/go.sh infra       # terraform plan → apply (재현성: destroy → 재apply)
scripts/deploy/go.sh app         # SSH 강화 · 이미지 반입 · compose 기동 · smoke
scripts/deploy/go.sh measure     # k6 부하 · 페일오버 · 백업 · 복구 드릴 · 레이트 리밋
scripts/deploy/go.sh s1 && scripts/deploy/go.sh s4   # 장애 · 보안 시나리오
scripts/deploy/go.sh collect     # 증거 마스킹 점검 (공인 IP · 키 · 웹훅 0건)
scripts/deploy/go.sh down        # terraform destroy · 자원 반납 확인
```

<details>
<summary>Python 가상환경에서 프로세스별로 직접 실행 (기준 Python 3.12)</summary>

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp .env.example .env
PYTHONPATH=src .venv/bin/alembic upgrade head
PYTHONPATH=src .venv/bin/uvicorn war_alarm.api.app:create_app --factory --host 127.0.0.1 --port 8000
PYTHONPATH=src .venv/bin/python -m war_alarm.worker --once --seed-sources
PYTHONPATH=src .venv/bin/python -m war_alarm.orchestrator --daemon
PYTHONPATH=src .venv/bin/war-alarm --help
```

컨테이너 이미지(`Dockerfile`)와 CI(`infra-ci.yml`)는 Python 3.12 기준입니다. macOS에서 editable 설치 임포트가 안 되면 `PYTHONPATH=src`를 지정하세요.
</details>

---

## 검증 현황

| 구분 | 결과 | 근거 |
| :--- | :--- | :--- |
| NCP 클라우드 실측 (12-06 21:04 ~ 12-07 01:08 KST, 이후 전부 `destroy`) | 재현성 · k6 부하/페일오버 · 백업/복구 드릴 · 레이트 리밋 429 · 시나리오 S1/S4 · 실청구 요금 | `evidence/infra/`, `evidence/k6_*.json`, `evidence/measure/`, `evidence/scenarios/` |
| pytest (PostgreSQL 16 포함, 12-11) | **1,077 passed, 26 skipped** (skip: 브라우저 · shellcheck 미설치, 등급 조정 테스트 `test_t31` 추가 전 실행) | `evidence/ci/pytest_pg_20261211.txt` |
| Terraform 정적 분석 · 정책 | Checkov 3.4.5 **42 / 0 / 7**, 커스텀 정책 위반 시험 3건 FAILED(의도대로 차단) | `evidence/ci/checkov_20261211.txt`, `pac_violation_test_20261211.txt` |
| CI (GitHub Actions `infra-ci.yml`) | 전 Job 통과 (CI에는 PostgreSQL이 없어 PG 테스트는 로컬 실행) | `evidence/ci/green_run.png` |
| 원격 상태 잠금 (`.tflock`) | 6/6 PASS | `evidence/infra/state_lock_20261126_235806.log` |

**배포 태그**: NCP 실측은 `release-2026-12-rc4`로 진행했습니다. 실측 뒤 고친 항목(지표 경로 라벨, `proxy_denied` 분류, preflight `ADMIN_SSH_CIDR` 대조, 일상 기상특보·무기 전시 보도 등급 조정)은 `main`에만 있고 재배포하지 않았습니다.

---

## 저장소 구조

```text
warAlarm/
├── src/war_alarm/   애플리케이션 (수집 · 파이프라인 · 판정 엔진 · API · 웹 · 알림 · 백업)   ← 과제 구성: app/
├── migrations/      Alembic 스키마 마이그레이션 (0001 ~ 0013)
├── terraform/       NCP 3-VM IaC + 커스텀 Checkov 정책 4종 (policies/)
├── deploy/          NCP 3-VM 서버 설정 (nginx · Prometheus · Grafana · tinyproxy · compose)   ← 과제 구성: config/
├── scripts/         원커맨드 배포(go.sh) · 측정 · k6 부하 테스트 · PDF 빌드 · 제출 패키징
├── tests/           pytest 테스트 63개 모듈 + 오프라인 피드 fixture
├── scenarios/       시나리오 S1 · S4 기록과 포스트모템
├── evidence/        캡처 · 측정 로그 · CI 결과 등 증빙
├── docs/            리포트(REPORT.md · REPORT.pdf · img/), 배포 런북, 채점 대조표, 도식-구현 대조
├── demo/            시연 영상 (제출 zip 전용, git 미추적)
├── wiki/            아키텍처 위키 · 설계 결정(ADR) · 운영 문서
├── tasks/           단계별 작업 지시서 · 보고서 (T04 ~ T30) — 개발 이력
├── ai-log.md        AI 활용 기록
├── THIRD_PARTY.md   서드파티 라이선스 · 외부 API · 공개 피드 고지
└── LICENSE          MIT
```

참고: Discord 외 알림 어댑터(Telegram) 코드는 남아 있지만 운영에서는 쓰지 않습니다. `deploy/terraform/`은 초기 OCI 단일 VM 구성으로, 실제 배포는 루트 `terraform/`(NCP)입니다.
