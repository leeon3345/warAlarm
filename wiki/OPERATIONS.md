# WAR-ALARM 시스템 운영 및 재해 복구 지침서 (OPERATIONS)

본 문서는 `wiki/PROJECT_GUIDELINE.md` 제8장~제10장에 기반하여 WAR-ALARM OSINT 위기정보 수집·알림 시스템의 **10대 운영 지표 및 임계값, RPO/RTO 정량 산정, 그리고 VM 완전 손실 시 9단계 표준 복구 런북(Runbook)**을 규정합니다.

---

## 1. 운영 아키텍처 및 원칙

1. **단일 VM 독립 구동 및 책임 분리 (Section 8.1)**:
   - **메인 VM (1 OCPU / 6 GB RAM)**: `db`(PostgreSQL 16), `api`(FastAPI/Uvicorn), `worker`(Unified Pipeline), `orchestrator`(백업·워치독 스케줄러) 4개 컨테이너가 협력 구동됩니다.
   - **격리된 감시 영역 (External Health Monitor)**: 메인 VM 외부의 모니터링 서비스(BetterStack, Healthchecks.io, 범용 Webhook)가 HTTPS 하트비트를 수신하여 메인 VM 정지 여부를 Dead Man's Switch로 감시합니다.
   - **격리된 백업 영역 (Offsite Backup Storage)**: 암호화된 백업 아티팩트를 별도 장애 영역의 SFTP/S3 저장소에 보관하여 메인 VM 완전 파괴 시에도 데이터 복원력을 보장합니다.

2. **보안 및 비밀 격리 원칙 (Section 8.2)**:
   - PostgreSQL 포트(5432)는 외부 인터넷에 노출되지 않으며 오직 `127.0.0.1` 루프백 또는 Compose 내부 네트워크(`war_alarm_net`)로만 접근 가능합니다.
   - 로그, 하트비트 페이로드, 에러 응답에 비밀번호, 마스터 키, 토큰, 원문 PII가 절대 포함되지 않으며(`***REDACTED***` 마스킹 강제), 최소 권한 비루트 유저(`appuser`, UID 10001)로 컨테이너가 실행됩니다.

---

## 2. 10대 운영 지표 및 임계값 매트릭스 (Section 10)

시스템의 5대 핵심 기둥(Database, Collector, Normalizer, Engine, Notifier) 및 인프라 상태를 추적하는 10대 핵심 지표와 운영 조치 기준입니다.

| 번호 | 지표명 (Metric) | 수집 경로 및 주기 | 정상 범위 (Normal) | 경고 임계값 (Warning) | 고위험 임계값 (Critical) | 비정상 시 자동/수동 대응 조치 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **1** | **출처별 마지막 성공 시각** (Collector Freshness) | DB `source_state` (60초 주기 Watchdog) | $\le 2 \times \text{poll\_interval}$ | $> 2 \times \text{poll\_interval}$ (지연 발생) | **$> 5 \times \text{poll\_interval}$ 또는 30분 무성공** | Watchdog이 `SLA_BREACH` 감지, 출처 `DOWN` 처리 및 외부 장애 하트비트(`FAILURE`) 방출 |
| **2** | **출처별 연속 실패 횟수** (Consecutive Failures) | DB `source_state` (수집 완료 시) | 0회 | $3 \sim 9$회 연속 실패 | **$\ge 10$회 연속 실패** | 지수 백오프 Full Jitter(최대 900초) 자동 진입, 서킷 브레이커 격리 |
| **3** | **수집 소요 시간 및 신규 레코드 수** (Execution Latency) | DB `collection_runs` (실행 즉시) | 소요시간 $< 5\text{s}$, 건수 정상 | 소요시간 $5 \sim 25\text{s}$ | **소요시간 $> 30\text{s}$ (Timeout)** | 단일 출처 타임아웃 강제 중단, 타 출처 스케줄 기아 방지 |
| **4** | **파싱 오류 비율** (Parse Error Ratio) | DB `collection_runs` (1시간 집계) | $0\%$ | $> 5\%$ | **$> 10\%$ 또는 연속 3회 파싱 실패** | 파서 격리 및 수동 피드 스키마 점검 On-Call 호출 |
| **5** | **미처리 레코드 수 및 대기 시간** (Queue Backlog) | DB `source_records` (60초 주기) | 미처리 $< 20$건, 대기 $< 2\text{m}$ | 미처리 $20 \sim 100$건 | **미처리 $> 100$건 또는 대기 $> 10\text{m}$** | `RecordProcessingWorker` 배치 크기 확대 및 락 만료 자동 회수 |
| **6** | **아웃박스 상태별 작업 수** (`pending`/`retry_wait`/`dead_letter`) | DB `alert_outbox` (60초 주기) | `dead_letter` = 0, `retry_wait` $\le 10$ | `retry_wait` $11 \sim 100$ | **`dead_letter` $\ge 1$ 또는 `retry_wait` $> 100$** | Watchdog이 `DEAD_LETTER_LIMIT` 즉각 감지, On-Call 긴급 경보 방출 |
| **7** | **알림 전송 지연 및 성공률** (Notification Delivery) | DB `alert_deliveries` (발송 즉시) | 지연 $< 5\text{s}$, 성공률 $100\%$ | 지연 $5 \sim 60\text{s}$ | **지연 $> 120\text{s}$ 또는 연속 3회 채널 오류** | 대체 채널(Webhook $\leftrightarrow$ Telegram) 페일오버 및 백오프 재시도 |
| **8** | **DB 연결 상태 및 호스트 디스크** (DB & Disk Space) | Host OS / API `/readyz` (60초 주기) | DB 정상, 디스크 $< 70\%$ | **디스크 $\ge 70\%$ 사용** | **디스크 $\ge 85\%$ (긴급 고위험) 또는 DB 연결 실패** | 70%: 보존 만료 백업 및 원문 캐시 정리. 85%: 신규 원본 수집 임시 중단 및 긴급 용량 증설 |
| **9** | **마지막 백업 시각 및 무결성** (Backup Freshness) | DB `pipeline_stage_heartbeats` / Manifest | 주기 6시간, 무결성 Pass | 마지막 백업 $> 12\text{시간}$ | **마지막 백업 $> 24\text{시간}$ (`BACKUP_STALE`) 또는 체크섬 불일치** | Watchdog이 즉시 `BACKUP_FAILED`/`BACKUP_STALE` 외부 하트비트 방출, 즉각 수동 백업 수행 |
| **10** | **외부 Heartbeat 송신 상태** (Dead Man's Switch) | Orchestrator Pinger (60초 주기) | 60초 주기 정상 송신 | 1회 누락 (네트워크 일시 지연) | **3회 연속 미수신 (180초 초과)** | 외부 모니터링 시스템이 On-Call 팀에 메인 VM 다운 긴급 Pager 호출 |

---

## 3. RPO / RTO 정량 산정 및 보장 체계

### 3.1 RPO (Recovery Point Objective): $\le 6$시간
- **산정 근거**:
  - PostgreSQL 논리 백업이 6시간 간격(`WAR_ALARM_BACKUP_SCHEDULE_INTERVAL_SEC=21600`)으로 자동 실행되며, 백업 완료 즉시 원격 SFTP 오프사이트 저장소로 전송됩니다.
  - 최악의 재해 시나리오(차기 백업 직전 메인 VM 완전 소실) 발생 시 손실 가능한 데이터 범위는 최대 최근 6시간 분량입니다.
  - **10분 오버랩 버퍼 완충**: 신규 복구 인스턴스 기동 시 수집기가 체크포인트 기준 과거 10분(`WAR_ALARM_CHECKPOINT_OVERLAP_SECONDS=600`)부터 재수집하므로, 백업 시점 경계의 데이터 유실을 0건으로 상쇄합니다.

### 3.2 RTO (Recovery Time Objective): $\le 30$분
- **산정 근거**:
  - 단일 VM 및 컨테이너화(`Docker Compose`) 아키텍처로 설계되어 베어메탈/클라우드 VM 프로비저닝 후 서비스 구동까지의 전 과정이 표준화되어 있습니다.
  - 단계별 소요 예산 시간:
    1. 클라우드 콘솔 새 VM 프로비저닝 및 SSH 키 등록: **5분**
    2. 필수 런타임(Docker, Docker Compose, Git) 설치: **5분**
    3. Git 코드 클론 및 설정(`.env`) 주입: **3분**
    4. 원격 오프사이트 저장소에서 최신 암호화 백업(`*.enc`) 다운로드: **2분**
    5. HKDF 마스터 키 복호화, 체크섬 검증 및 DB 덤프 복원: **5분**
    6. Alembic 스키마 검증 및 Docker Compose 전체 컨테이너 기동: **5분**
    7. `/health/live`, `/health/ready` 검증 및 수집·알림 파이프라인 정상 가동 승인: **5분**
  - **총 복구 소요 시간 합계: 30분 이내 완결**.

---

## 4. VM 완전 손실 시 9단계 표준 복구 절차 (Disaster Recovery Runbook)

메인 VM이 화재, 하드웨어 파손, 클라우드 리전 장애 등으로 완전히 파괴되었을 때, 신규 VM에서 서비스를 원점 복구하는 표준 절차입니다.

### [단계 1] 새 VM 프로비저닝 및 네트워크/방화벽 격리
1. Oracle Cloud / Ubuntu 클라우드 콘솔에서 Ubuntu 22.04 LTS (1 OCPU / 6 GB RAM 이상) 인스턴스를 생성합니다.
2. 보안 그룹(Security List / Security Group) 인바운드 규칙을 구성합니다:
   - `SSH (TCP 22)`: 관리자 고정 IP만 허용
   - `API (TCP 8000)`: 공용 개방 금지 (호스트 Nginx/Caddy Reverse Proxy 또는 사내망에만 바인딩)
   - `PostgreSQL (TCP 5432)`: **절대 인바운드 규칙에 추가하지 않음 (완전 차단)**

### [단계 2] 필수 런타임 및 의존성 설치
새 VM에 접속하여 Docker 및 Compose 플러그인을 설치합니다:
```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl gnupg git
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker $USER
```

### [단계 3] 저장소 코드 및 배포 환경설정 확보
1. 애플리케이션 코드를 클론합니다:
   ```bash
   git clone <repository_url> /home/ubuntu/warAlarm
   cd /home/ubuntu/warAlarm
   ```
2. 승인된 안전한 채널(비밀번호 관리자 등)을 통해 `deploy/.env` 파일을 배포 디렉터리에 생성합니다:
   ```bash
   cp deploy/.env.example deploy/.env
   chmod 600 deploy/.env
   # .env 파일 내의 DB 패스워드, HKDF 마스터 키, 텔레그램 토큰 등을 실제 운영 비밀값으로 입력
   ```

### [단계 4] 외부 오프사이트 저장소에서 최신 암호화 백업 다운로드
외부 SFTP/S3 백업 저장소에서 가장 최근의 암호화 백업 아티팩트와 매니페스트를 다운로드합니다:
```bash
mkdir -p /home/ubuntu/warAlarm/backups
chmod 700 /home/ubuntu/warAlarm/backups

# SFTP 다운로드 예시
sftp -i /path/to/backup_key <sftp_user>@<sftp_host> <<EOF
cd /var/backups/war_alarm
get backup_latest.json /home/ubuntu/warAlarm/backups/backup_latest.json
EOF

# 최신 백업 파일 식별 및 본체 다운로드
LATEST_BACKUP=$(cat /home/ubuntu/warAlarm/backups/backup_latest.json | grep -o '"archive_filename": *"[^"]*"' | cut -d'"' -f4)
sftp -i /path/to/backup_key <sftp_user>@<sftp_host> <<EOF
cd /var/backups/war_alarm
get ${LATEST_BACKUP} /home/ubuntu/warAlarm/backups/${LATEST_BACKUP}
EOF
```

### [단계 5] 백업 복호화 및 DB 데이터 복원
1. 데이터베이스 컨테이너(`db`)만 먼저 단독 기동합니다:
   ```bash
   docker compose -f deploy/docker-compose.yml up -d db
   # DB 정상 헬스체크 대기
   docker compose -f deploy/docker-compose.yml ps db
   ```
2. HKDF 복호화 파이프라인(`KeyringManager` + `decrypt_stream`)과 `pg_restore`를 사용하여 데이터베이스를 안전하게 복원합니다:
   > [!IMPORTANT]
   > `run` 명령에 `--no-deps` 플래그를 반드시 추가하여 `orchestrator`의 의존 서비스(`migrate`, `api`)가 선행 기동되어 빈 DB에 스키마를 먼저 생성하거나 충돌하지 않도록 보장합니다.
   ```bash
   # AES-256-GCM 스트림 복호화 후 pg_restore 표준 입력으로 파이프라인 복원
   docker compose -f deploy/docker-compose.yml run --rm --no-deps orchestrator python -c "
   import sys
   from war_alarm.backup.crypto import decrypt_stream
   from war_alarm.backup.service import BackupService

   km = BackupService().keyring_manager
   with open('/app/backups/' + '${LATEST_BACKUP}', 'rb') as enc_in:
       pt_sha, ct_sha, chunks, total_bytes = decrypt_stream(
           in_stream=enc_in,
           out_stream=sys.stdout.buffer,
           keyring_manager=km,
       )
   sys.stderr.write(f'[DR] Decrypted {total_bytes} bytes ({chunks} chunks), SHA-256: {pt_sha}\n')
   " | docker compose -f deploy/docker-compose.yml exec -T db \
     pg_restore -U war_alarm -d war_alarm --clean --if-exists --no-owner --jobs=1
   ```

### [단계 6] 스키마 버전 및 데이터 정합성 실사
복원된 데이터베이스의 마이그레이션 버전과 핵심 테이블 카탈로그를 검증합니다:
```bash
docker compose -f deploy/docker-compose.yml run --rm --no-deps api alembic current
docker compose -f deploy/docker-compose.yml exec db \
  psql -U war_alarm -d war_alarm -c "SELECT count(*) FROM sources; SELECT count(*) FROM incidents; SELECT count(*) FROM alert_outbox;"
```

### [단계 7] 파이프라인 전체 컨테이너 기동
모든 서비스(`api`, `worker`, `orchestrator`)를 백그라운드로 기동합니다:
```bash
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml ps
```

### [단계 8] 10분 오버랩 수집 재개 및 중복 억제 확인
수집 파이프라인이 과거 10분 오버랩 버퍼로 수집을 안전하게 재개하며, 기존 발송된 알림에 대해 중복 긴급 알림이 발송되지 않는지 로그를 모니터링합니다:
```bash
docker compose -f deploy/docker-compose.yml logs -f worker
```

### [단계 9] 헬스체크 및 외부 감시 연동 최종 승인
1. 로컬 프로브 엔드포인트를 호출하여 상태를 확인합니다:
   ```bash
   curl -s http://127.0.0.1:8000/health/live | grep "alive"
   curl -s http://127.0.0.1:8000/health/ready | grep "ready"
   curl -s http://127.0.0.1:8000/status | grep "healthy"
   ```
2. 외부 모니터링 대시보드(BetterStack, Healthchecks.io)에서 메인 VM의 하트비트가 `SUCCESS`로 갱신되었는지 확인하고 재해 복구 완료를 선언합니다.

---

## 5. 비상 대응 및 일상 운영 명령어 (Cheat Sheet)

```bash
# 1. 컨테이너 상태 및 리소스 사용량 실시간 확인
docker stats war_alarm_db war_alarm_api war_alarm_worker war_alarm_orchestrator

# 2. 파이프라인 통합 워커 단 1회 수동 스위프 실행
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.worker --once

# 2-1. 기본 OSINT 출처 시딩만 수행 후 즉시 종료 (멱등, sources + source_state 단일 트랜잭션)
#      대상 10종: USINDOPACOM, 미 국방부, 오산 공군기지, DVIDS, 성조지, Fox News(World/Politics), BBC Asia, 정책브리핑, 연합뉴스 북한
#      재실행 시 URL/주기/공식여부/기본지역은 갱신되며, 운영자가 비활성화(is_enabled=false)한 출처는 그대로 유지됩니다.
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.worker --seed-only

# 2-2. 시딩 후 곧바로 워커 데몬 구동 (또는 --once 와 조합해 단 1회 스위프)
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.worker --seed-sources --once

# 3. 온디맨드 즉시 백업 수행
docker compose -f deploy/docker-compose.yml run --rm --no-deps orchestrator python -m war_alarm.orchestrator --once --job backup

# 4. 재해 복구 격리 드릴 즉시 수행
docker compose -f deploy/docker-compose.yml run --rm --no-deps orchestrator python -m war_alarm.orchestrator --once --job restore_drill

# 5. 데드 레터(격리) 알림 재인큐 (단일 ID 또는 전체 dead_letter 재개)
# 5-1. 특정 outbox_id 단건 재인큐:
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -c "
from war_alarm.config import Settings
from war_alarm.db.session import create_db_engine, create_session_factory
from war_alarm.db.repositories import requeue_dead_letter_alert
settings = Settings()
engine = create_db_engine(settings)
sf = create_session_factory(engine)
with sf() as session:
    requeue_dead_letter_alert(session, outbox_id=1)
    session.commit()
print('Alert 1 requeued successfully')
"

# 5-2. 또는 격리된 전체 dead_letter 건 일괄 대기열(pending) 복귀:
docker compose -f deploy/docker-compose.yml exec db psql -U war_alarm -d war_alarm -c \
  "UPDATE alert_outbox SET status = 'pending', attempt_count = 0, locked_until = NULL, next_attempt_at = NOW(), updated_at = NOW() WHERE status = 'dead_letter';"

# 6. 전체 서비스 안전 중지 (Graceful Stop)
docker compose -f deploy/docker-compose.yml stop
```
