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

> **경로 표준**: 모든 운영 경로는 `/opt/waralarm`입니다(`scripts/loadtest/run_ncp_benchmark.sh`의 `REMOTE_REPO_DIR`, `scripts/deploy/*.sh`와 동일). NCP 3-VM의 **최초 배포 순서**(SSH 접속, 이미지 반입, 환경 파일, 인증서, 기동, 스모크)는 [`docs/DEPLOY_RUNBOOK.md`](../docs/DEPLOY_RUNBOOK.md)를 따릅니다. 아래 9단계는 단일 VM/`deploy/docker-compose.yml` 기준 재해 복구 절차이며, 3-VM 구성에서 막히는 지점은 같은 런북의 §5 장애 대응 표를 먼저 봅니다.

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
   sudo mkdir -p /opt/waralarm && sudo chown "$USER": /opt/waralarm
   git clone <repository_url> /opt/waralarm
   cd /opt/waralarm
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
mkdir -p /opt/waralarm/backups
chmod 700 /opt/waralarm/backups

# SFTP 다운로드 예시
sftp -i /path/to/backup_key <sftp_user>@<sftp_host> <<EOF
cd /var/backups/war_alarm
get backup_latest.json /opt/waralarm/backups/backup_latest.json
EOF

# 최신 백업 파일 식별 및 본체 다운로드
LATEST_BACKUP=$(cat /opt/waralarm/backups/backup_latest.json | grep -o '"archive_filename": *"[^"]*"' | cut -d'"' -f4)
sftp -i /path/to/backup_key <sftp_user>@<sftp_host> <<EOF
cd /var/backups/war_alarm
get ${LATEST_BACKUP} /opt/waralarm/backups/${LATEST_BACKUP}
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

# 4-1. 기존 사건 지도 적격성 및 지역 추출 일괄 재계산 (기본 Dry-Run, 실제 반영 시 --apply 추가)
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.cli incidents recalculate-map
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.cli incidents recalculate-map --apply

# 5. 데드 레터(격리) 알림 재인큐 (단일 ID 또는 전체 dead_letter 재개)
#    [주의] requeue-dead-letter(특히 --all)는 대상 알림을 즉시 pending 상태로 되돌리고
#           attempt_count=0, next_attempt_at=NOW()로 초기화합니다.
#           알림 워커(war_alarm_worker)가 동작 중이면 즉시 외부 발송을 재개하므로
#           사전에 GET /api/v1/alerts/status의 dead_letter 건수와 수신처 복구 여부를 확인하세요.
# 5-1. 특정 outbox_id 단건 재인큐:
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.cli alerts requeue-dead-letter --id 1

# 5-2. 격리된 전체 dead_letter 건 일괄 대기열(pending) 복귀 (attempt_count=0 초기화 후 즉시 재발송):
docker compose -f deploy/docker-compose.yml run --rm --no-deps worker python -m war_alarm.cli alerts requeue-dead-letter --all

# 6. 전체 서비스 안전 중지 (Graceful Stop)
docker compose -f deploy/docker-compose.yml stop
```

> [!WARNING]
> **데드 레터 알림 재인큐(`alerts requeue-dead-letter --all`) 주의사항**
> - `war-alarm alerts requeue-dead-letter --all` 명령은 격리된(`dead_letter`) 모든 알림을 즉시 `pending` 상태로 되돌리고 재시도 횟수(`attempt_count`)를 `0`, `next_attempt_at`을 현재 시각(`NOW()`)으로 초기화합니다.
> - 실행 중인 `war_alarm_worker`가 다음 폴링 주기부터 즉시 외부 채널(Discord, Telegram, Email, Webhook 등)로 알림을 재전송하기 시작하므로, 외부 채널 장애 복구 확인 및 `GET /api/v1/alerts/status`로 대상 건수를 먼저 점검한 뒤 실행하세요.

---

## 6. NCP 3-VM (Stage 3) 인프라 운영 제한, 결정 대기 항목 및 원격 상태 잠금 검증

본 절은 [`terraform/`](../terraform/main.tf) 및 [`deploy/ncp/`](../deploy/ncp/) 기반 NCP 3-VM(`vm-lb-mon`, `vm-web01`, `vm-web02-data`) 배포 전 반드시 확인해야 하는 플랫폼 제약, 결정 대기 항목, 그리고 실제 버킷 상태 잠금 호환성 검증 절차를 정의합니다.

### 6.1 KVM `g3` + `CB1` 스토리지 비암호화 제한

1. **플랫폼 디스크 암호화 미적용 범위**:
   - 현재 확정된 KVM(`g3` 스펙 `c2-g3`/`s2-g3`) + `CB1` 총 100 GB 구성에서는 **VM 루트 디스크 3개(`vm-lb-mon` 30 GB, `vm-web01` 20 GB, `vm-web02-data` 40 GB)**와 **추가 블록 볼륨 1개(`vm-lb-mon` `/var/backups/waralarm_jail/incoming` 10 GB `ncloud_block_storage`) 모두에 NCP 플랫폼 계층 암호화가 적용되지 않습니다.**
   - `ncloud_server`의 `is_encrypted_base_block_storage_volume` 옵션은 **RHV(Red Hat Virtualization) 서버 이미지 전용**이므로 KVM 구성에 설정하면 서버 생성 API(`createServerInstances`)가 실패합니다. 따라서 `terraform/main.tf`에서는 해당 옵션을 의도적으로 사용하지 않습니다.
   - `ncloud_block_storage` 리소스 역시 KVM 볼륨 생성 시 플랫폼 암호화 입력 인자를 제공하지 않습니다(`encrypted_volume`은 조회 전용 속성).
2. **백업 암호화와의 책임 구분 (대체 불가 명시)**:
   - `orchestrator`가 생성하는 오프사이트 백업 아카이브(`*.enc`)의 애플리케이션 계층 암호화(HKDF/AES-256-GCM)와 TLS/SFTP 전송 구간 암호화는 **VM 블록 디스크의 저장 데이터(At-Rest) 암호화를 대신하지 않습니다.**
   - 서비스 기동 중 VM 내부의 PostgreSQL 데이터 파일, Redis 영속화/스냅샷, Nginx 캐시, OS/컨테이너 로그 및 백업 스테이징 파일은 모두 비암호화 블록 볼륨에 저장됩니다.

### 6.2 저장 데이터(At-Rest) 암호화 정책 확정 (Task N1-a: 대안 A 위험 수용)

> [!IMPORTANT]
> **결정 상태 (2026-11-15 확정 — 대안 A 위험 수용)**:
> - **수용 판단 근거**: 현재 서비스의 주 저장 데이터는 공개된 출처에서 수집한 스크랩 정보이며, 비공개 자료나 민감·개인정보를 저장 대상으로 하지 않습니다. 이에 현 단계에서는 기존 NCP KVM `g3` + `CB1` 총 100 GB 구성을 유지하고, VM 루트 디스크 3개(`vm-lb-mon` 30 GB, `vm-web01` 20 GB, `vm-web02-data` 40 GB `CB1`) 및 추가 블록 볼륨 1개(`vm-lb-mon` `/var/backups/waralarm_jail/incoming` 10 GB `CB1`)에 플랫폼 At-Rest 암호화가 적용되지 않는 위험을 수용합니다.
> - **현 단계 범위 제한**: 본 구성을 암호화된 구성으로 표현하지 않으며, RHV 전환이나 OS 계층 LUKS 도입은 현 단계에서 진행하지 않습니다. (호스트 부트스트랩 스크립트에도 `cryptsetup`/LUKS를 도입하지 않았습니다.)
> - **완화 수단 및 비밀 분리 관리**: 백업 아카이브(`*.enc`)의 HKDF/AES-256-GCM 암호화와 접근 통제(SFTP Chroot 격리, `nodev,nosuid,noexec` 마운트, 보존/아카이브 타이머 정리)는 위험 완화 수단으로 유지하되, **VM 디스크 암호화를 대체한다고 간주하지 않습니다.** 서비스 자격 증명과 암호화 키는 저장 데이터와 별도로 관리하고 저장소에 커밋하지 않습니다.
> - **재검토 및 배포 보류 조건**: 수집 범위에 비공개 자료, 민감정보 또는 개인정보가 추가되거나 계약·규정상 At-Rest 암호화가 요구되면 **인프라 배포(`terraform apply`)를 보류**하고 암호화 지원 구성을 다시 검토합니다. 이 경우 NCP 플랫폼 암호화 지원 여부(대안 B: RHV 기반 `is_encrypted_base_block_storage_volume = true` 등)를 우선 확인하고, OS 계층 LUKS(대안 C)는 부팅 잠금 해제와 키 관리 방안까지 마련한 뒤 검토합니다.

| 대상 볼륨 | 현행 구성 | 확정 대안 및 비교 대안 | 비고 및 제약 |
| :--- | :--- | :--- | :--- |
| **VM 루트 디스크**<br>(`vm-lb-mon` 30 GB,<br>`vm-web01` 20 GB,<br>`vm-web02-data` 40 GB `CB1`) | KVM `g3` + `CB1`<br>(NCP 플랫폼 암호화 미적용) | **대안 A (2026-11-15 채택 — 비암호화 위험 수용)**: 공개 스크랩 데이터 전제로 KVM `g3` + `CB1` 유지 및 비암호화 위험 공식 수용 (암호화된 구성으로 표현 금지)<br>**대안 B (재검토 시 우선 대안 — 하이퍼바이저/스펙 재선정)**: NCP 플랫폼 암호화(`is_encrypted_base_block_storage_volume = true` 등 RHV 기반) 지원 여부 우선 확인 후 아키텍처 재설계<br>**대안 C (부팅 잠금 해제·키 관리 마련 후 검토 — OS 계층 LUKS)**: 사전 LUKS 암호화 커스텀 서버 이미지 제작 + 부팅 시 initramfs/콘솔/원격 잠금 해제 및 키 관리 방안 마련 후 검토 | 퍼블릭 기본 이미지(`ubuntu-24.04-base`)에 cloud-init만으로 루트 파티션을 사후 LUKS 암호화하는 방식은 부팅 불능 위험이 높아 표준 지원하지 않음. 현 단계에서는 RHV 전환(대안 B) 및 OS 계층 LUKS(대안 C) 모두 진행하지 않음. |
| **추가 블록 볼륨**<br>(`vm-lb-mon` 10 GB `CB1`,<br>`/var/backups/waralarm_jail/incoming`) | KVM `ncloud_block_storage`<br>(플랫폼 암호화 미적용,<br>`nodev,nosuid,noexec` 마운트) | **대안 A (2026-11-15 채택 — 비암호화 위험 수용)**: `nodev,nosuid,noexec` 마운트 + SFTP Chroot 권한 격리 + 보존/아카이브 타이머 정리로 위험 완화 (`*.enc` 아카이브 자체는 AES-256-GCM 암호화; VM 디스크 암호화 대체 불가)<br>**대안 B (재검토 시 별도 승인 후 호스트 dm-crypt/LUKS 적용)**: 비부팅 데이터 볼륨이므로 OS 부팅 차단 없이 호스트 부트스트랩 단계에서 LUKS 포맷·마운트 구성 가능 | 대안 B는 현 단계에서 미적용하며, 향후 암호화 요구 시 재부팅 잠금 해제 방식 및 키 관리 방안을 먼저 확정한 뒤 검토. |

### 6.3 NCP Object Storage 원격 상태 잠금(`.tflock`) 검증 절차 (`verify_state_lock.sh`)

[`terraform/backend.hcl.example`](../terraform/backend.hcl.example)은 NCP 공식 `terraform-provider-ncloud` 가이드에 따라 S3 네이티브 조건부 쓰기(`If-None-Match`) 기반 `.tflock` 상태 잠금(`use_lockfile = true`)을 유지합니다. (CI [`infra-ci.yml`](../.github/workflows/infra-ci.yml)의 `concurrency` 제어는 보조 직렬화 수단이며 `use_lockfile = true`를 대체하지 않습니다.)

로컬/CI 정적 검증(`terraform init -backend=false` + `validate`)만으로는 실제 버킷의 `.tflock` 생성·삭제를 확인할 수 없으므로 실제 버킷과 자격 증명으로 비파괴 검증을 수행합니다.

> [!NOTE]
> **검증 완료 (2026-11-26, `Task N1-b`)**: [`scripts/infra/verify_state_lock.sh`](../scripts/infra/verify_state_lock.sh)로 6개 항목 모두 PASS를 확인했습니다 (로그: [`evidence/infra/state_lock_20261126_235806.log`](../evidence/infra/state_lock_20261126_235806.log)). NCP Object Storage가 조건부 쓰기(`If-None-Match`)를 지원하므로 `use_lockfile = true`를 유지합니다. 다른 버킷·계정·엔드포인트로 상태 백엔드를 옮기는 등 새 환경을 구성한 경우에는 해당 환경의 첫 `terraform apply` 전에 아래 절차를 다시 실행하십시오.

> [!WARNING]
> **`terraform console`은 잠금 검증 수단으로 쓰지 않습니다.** 이전 초안(`terraform console` + 별도 터미널 `plan`)은 실제로는 `.tflock`을 잡지 않아 "충돌 차단" 확인이 성립하지 않았습니다. 잠금은 `terraform apply`를 승인 프롬프트에서 대기시키는 방식으로만 안정적으로 유지·확인됩니다. 스크립트는 이 방식을 자동화합니다.

1. **버킷 및 Sub Account 권한 준비**:
   - NCP 콘솔에서 상태 전용 프라이빗 Object Storage 버킷 생성(`Public Access OFF`).
   - **버킷 버전 관리(Object Versioning) 확인 및 비용 유의**: NCP Object Storage는 제품·리전별로 버저닝 제공 범위가 다를 수 있으므로 KR 리전 콘솔에서 실제 활성화 가능 여부를 확인하십시오. 버저닝이 가능하면 상태 파일의 실수 덮어쓰기·삭제 복구를 위해 `Object Versioning ON`을 권장하나, **이전 버전도 저장 용량 비용을 발생시키므로** 수명주기(Lifecycle) 정책 또는 보관 비용을 함께 점검합니다.
   - **Sub Account 최소 권한 범위 제한**: Terraform 실행용 Sub Account에 부여하는 S3 권한(`ListBucket`, `GetObject`, `PutObject`, `DeleteObject` — `.tflock` 생성 및 해제에 필수)은 전체 Object Storage가 아니라 **실제 상태 버킷 및 상태/잠금 오브젝트(`ncp/prod/terraform.tfstate*`) 범위로 최소한으로 제한**합니다. 스크립트의 조건부 쓰기 시험은 같은 prefix(`ncp/prod/`)에 임시 오브젝트(`_lock_probe_<timestamp>.txt`)를 만들고 삭제하므로 이 prefix에 대한 `PutObject`/`DeleteObject`도 필요합니다.
2. **로컬 `backend.hcl` 구성 (`use_lockfile = true` 유지)**:
   ```bash
   cp terraform/backend.hcl.example terraform/backend.hcl
   # bucket, key, region, endpoints.s3 값을 실제 생성한 버킷 환경에 맞게 검토하고 use_lockfile = true 유지
   ```
   `terraform/terraform.tfvars`도 준비합니다(스크립트가 내부에서 `terraform apply`/`plan`을 실행). 두 파일 모두 git-ignore 대상이며 커밋하지 않습니다.
3. **자격 증명·체크섬 환경 변수 파일 준비 (`~/.waralarm/ncp.env`, 저장소 밖 · 권한 `600` · 커밋/채팅 기록 금지)**:
   ```bash
   # ~/.waralarm/ncp.env
   export NCP_ACCESS_KEY="<NCP_SUBACCOUNT_ACCESS_KEY>"
   export NCP_SECRET_KEY="<NCP_SUBACCOUNT_SECRET_KEY>"
   export TF_VAR_ncloud_access_key="$NCP_ACCESS_KEY"
   export TF_VAR_ncloud_secret_key="$NCP_SECRET_KEY"
   export AWS_ACCESS_KEY_ID="$NCP_ACCESS_KEY"
   export AWS_SECRET_ACCESS_KEY="$NCP_SECRET_KEY"
   export AWS_ENDPOINT_URL_S3="https://kr.object.ncloudstorage.com"
   # 필수: 최신 AWS SDK/CLI의 기본 체크섬 동작을 끕니다 (없으면 PutObject 403, 아래 트러블슈팅 참조)
   export AWS_REQUEST_CHECKSUM_CALCULATION=when_required
   export AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
   ```
   - **실행 전에 마지막 두 줄(`AWS_REQUEST_CHECKSUM_CALCULATION`, `AWS_RESPONSE_CHECKSUM_VALIDATION`)이 반드시 있어야 합니다.** 스크립트는 위 9개 변수 중 하나라도 비어 있으면 누락 목록을 출력하고 즉시 종료합니다.
   - 필요 명령: `aws`(CLI v2), `terraform`(`>= 1.11.0`), `expect`.
4. **원격 백엔드 초기화**:
   ```bash
   source ~/.waralarm/ncp.env
   terraform -chdir=terraform init -backend-config=backend.hcl
   ```
5. **잠금 검증 스크립트 실행** (같은 상태 키를 쓰는 다른 `terraform` 실행이 없을 때만):
   ```bash
   source ~/.waralarm/ncp.env
   scripts/infra/verify_state_lock.sh
   ```
   스크립트는 다음을 순서대로 수행합니다(자원은 생성하지 않으며 `apply` 프롬프트에는 `no`만 응답).

   | # | 점검 항목 | 방법 | 통과 조건 |
   | :-: | :--- | :--- | :--- |
   | 1 | 조건부 쓰기 강제 | 같은 키에 `put-object --if-none-match '*'` 2회 | 2회차가 `PreconditionFailed`(412) |
   | 2 | 잠금 중 `.tflock` 생성 | `expect`로 `terraform apply`를 승인 프롬프트(`Enter a value:`)에서 대기시킨 채 `aws s3 ls` | `terraform.tfstate.tflock` 존재 |
   | 3 | 잠금 중 동시 실행 차단 | 같은 상태에서 `terraform plan -lock-timeout=0s` | `Error acquiring the state lock` |
   | 4 | 해제 후 `.tflock` 삭제 | 프롬프트에 `no` 응답 후 `aws s3 ls` | `.tflock` 없음 |
   | 5 | 해제 후 `plan` 정상 | `terraform plan` | `Plan: …` 또는 `No changes` |
   | 6 | `apply` 취소 확인 | 출력에서 `Apply cancelled` 검색 | 문자열 존재 (`CHECK_LOG`면 로그 확인) |

   - 화면에 항목별 PASS/FAIL 요약 표가 출력되고, IP·`ncp_iam_` 키·`Who:` 줄·로컬 홈 경로가 마스킹된 상세 로그가 `evidence/infra/state_lock_<타임스탬프>.log`에 저장됩니다. 버킷 이름은 비밀이 아니므로 마스킹하지 않습니다. 마스킹 패턴 밖의 값이 섞였을 수 있으니 로그를 저장소에 커밋하기 전에 한 번 확인하십시오.
6. **고아 잠금 복구**: 스크립트가 도중에 중단되면(Ctrl+C, `expect` 스크립트 오류, 네트워크 끊김 등) `apply` 프로세스가 비정상 종료되어 `.tflock`이 남을 수 있습니다. 스크립트는 4번 항목이 FAIL이면 "`.tflock`가 남아 있습니다"라고 알립니다. 이때는 로그(또는 `terraform plan`의 `Error acquiring the state lock` 메시지)의 `Lock Info`에서 **`ID`와 `Who`/`Created`가 직전 시험의 것인지 확인**한 뒤에만 해제합니다.
   ```bash
   terraform -chdir=terraform force-unlock <LOCK_ID>
   aws s3 ls "s3://<BUCKET>/ncp/prod/"      # .tflock 사라짐 확인
   scripts/infra/verify_state_lock.sh        # 6개 항목 재검증
   ```
   다른 사람이나 CI의 실행이 잠금을 잡고 있을 수 있으므로, 출처를 확인하지 않은 잠금은 `force-unlock`하지 않습니다.
7. **실패 시 조치**: 실패한 항목에 따라 아래 트러블슈팅을 확인하십시오. `use_lockfile = true`를 임의 제거하지 말고, 해결 전까지 `terraform apply`를 보류합니다.

#### 6.3.1 트러블슈팅

| 증상 | 원인 | 조치 |
| :--- | :--- | :--- |
| 스크립트 시작 시 `환경변수 없음: AWS_REQUEST_CHECKSUM_CALCULATION AWS_RESPONSE_CHECKSUM_VALIDATION …` | `~/.waralarm/ncp.env`에 체크섬 설정이 없거나 `source`하지 않음 | `ncp.env`에 위 두 줄을 추가하고 `source ~/.waralarm/ncp.env` 후 재실행 |
| **`PutObject`가 `403`으로 실패** (예: 조건부 쓰기 시험 1회차). Sub Account 권한이 맞는데도 발생하며, 체크섬 환경 변수를 설정하지 않았을 때 나타남 | **확인된 사실**: 위 두 환경 변수를 추가하자 `PutObject`와 잠금 검증이 정상 동작함(2026-11-26, 6/6 PASS).<br>**추정(미확정)**: 최신 AWS SDK/CLI는 요청 체크섬 기본값이 `when_supported`라 `PutObject`에 체크섬을 자동 첨부하는데, NCP Object Storage가 이를 처리하지 못해 거부하는 것으로 보임. NCP FAQ의 [최신 AWS CLI/SDK(Terraform 포함) 업로드 시 Access Denied 항목](https://www.ncloud.com/support/faq/all/3406)과 같은 원인으로 추정함. 해당 FAQ 페이지에는 질문 제목만 있고 답변 본문은 확인되지 않아 원인은 공식 확인이 아님 | `AWS_REQUEST_CHECKSUM_CALCULATION=when_required`, `AWS_RESPONSE_CHECKSUM_VALIDATION=when_required`를 환경에 설정(`ncp.env`). 백엔드의 `skip_s3_checksum = true`만으로는 환경 변수 설정을 대체하지 않으므로 둘 다 유지 |
| 4번 FAIL / 이후 `plan`이 `Error acquiring the state lock` (`StatusCode: 412`, `PreconditionFailed`) — 실행 중인 `terraform`이 없는데도 발생 | 직전 시험이 중단되어 `.tflock` 잔존(고아 잠금) | 6단계의 `Lock Info` 확인 → `terraform force-unlock <LOCK_ID>` → `.tflock` 삭제 확인 → 스크립트 재실행 |
| 조건부 쓰기 시험의 2회차가 성공함 (`PreconditionFailed` 없음) | 버킷/엔드포인트가 `If-None-Match`를 강제하지 않음 | `use_lockfile = true`로는 잠금이 보장되지 않으므로 `apply`를 보류하고 NCP 지원 범위를 확인 |
| `InvalidArgument`, `AccessDenied` 등 S3 오류 | Sub Account 권한(`ListBucket`, `GetObject`, `PutObject`, `DeleteObject`) 부족, 엔드포인트·요청 설정 오류 | 권한 범위, `endpoints.s3`/`use_path_style = true`/`skip_s3_checksum = true`, 실제 S3 API 응답(HTTP 상태·오류 코드·버킷 정책/ACL)을 점검 |

### 6.4 검증 완료 범위와 실환경 미검증 항목

| 구분 | 검증 완료 (로컬 / CI 정적 검증 / 정책 결정) | 미검증 (실제 NCP 계정 · 대상 VM 필요) |
| :--- | :--- | :--- |
| **운영 정책 · 결정** | **Task N1-a 완료(2026-11-15)**: 공개 스크랩 데이터 전제로 KVM `g3` + `CB1` 비암호화 위험 공식 수용(대안 A, 암호화 구성 표현 금지, RHV/LUKS 현 단계 미진행; 비공개·민감·개인정보 추가 또는 암호화 요구 시 배포 보류 후 대안 B 우선 검토) | — |
| **IaC · PaC** | `terraform fmt -check`, `terraform validate` (`-backend=false`), `tflint --recursive`, `checkov` (커스텀 정책 4종 포함), **`Task N1-b` 완료(2026-11-26)**: `verify_state_lock.sh` 6개 항목 PASS(조건부 쓰기 412, `.tflock` 생성·동시 실행 차단·해제·`plan` 복구; `evidence/infra/state_lock_20261126_235806.log`) | 실계정 자격 증명 기반 `terraform plan`/`apply` (`Task N1-b` 원격 상태 잠금 검증은 2026-11-26 완료 — §6.3 참조) |
| **호스트 · 앱** | 3대 호스트 `docker compose config -q`(예제 `.env` 기반 문법·보간), `bash -n`, `pytest` 단위·정책 테스트 | Docker 이미지 실빌드, 3대 VM 기동, PostgreSQL/Redis/Nginx/Tinyproxy/Prometheus/SFTP E2E 연동 |

### 6.5 Stage 4 부하·페일오버 시험의 3대 VM 순차 전환 및 혼합 상태 차단 절차

캐시 전·후(`baseline` vs `cache_on`) 및 페일오버(`failover`) 측정 시 호스트별 수동 조작으로 인한 **시험 전 혼합 상태**, **Nginx 5초 캐시에 의한 `X-Redis-Cache` 재전송 왜곡**, 및 **단일 장애 무중단 전환 시 안정화·타임라인 근거 누락**을 막기 위해 [`scripts/loadtest/run_ncp_benchmark.sh`](../scripts/loadtest/run_ncp_benchmark.sh) 단일 오케스트레이터를 사용합니다.

1. **통합 실행 예시 (트래픽 비수신/유지보수 창구에서 수행 권장)**:
   ```bash
   BASE_URL="https://<DOMAIN_OR_LB>" LB_MON_SSH="ubuntu@<LB_PUBLIC_IP>" \
     ./scripts/loadtest/run_ncp_benchmark.sh all
   ```
   (단일 단계만 실행할 경우 `baseline`, `cache_on`, `failover`, `switch <baseline|cache_on>`, `verify-state <baseline|cache_on>` 사용 가능)
2. **순차 전환·양방향 실패 복구 기준 및 시험 전 혼합 상태 차단 (`apply_cache_mode` + `verify_container_state` + `verify_http_probes`)**:
   - `vm-web01` → `vm-web02-data` → `vm-lb-mon` 순으로 컨테이너를 재기동한 뒤, (1) `docker inspect`로 `NGINX_CONF_PATH` 바인드 마운트와 양쪽 API 컨테이너 `WAR_ALARM_REDIS_CACHE_ENABLED` 값을 확인하고, (2) `vm-lb-mon`에서 각 사설 백엔드(`10.30.2.11:8000`, `10.30.2.12:8000`)로 직접 HTTP 요청을 보내 `X-Redis-Cache` 응답 헤더가 두 업스트림 모두 목표 모드와 일치하는지 개별 검증하며, (3) 외부 엔드포인트(`BASE_URL`)로 12회 사전 프로브를 수행해 불일치 시 `k6` 실행을 차단합니다.
   - 주의: 동일 URL을 호출하는 외부 사전 프로브(`verify_http_probes`)는 `cache_on`에서 Nginx L1 `HIT`가 반복될 수 있으므로 `least_conn` 분산 증명이 아닌 **종단 Nginx 응답 일관성 확인** 용도이며, 두 API 백엔드의 개별 검증은 (2) 단계의 직접 요청이 담당합니다.
   - **실패 복구·진단 정책**:
     - `switch baseline` 또는 `baseline` 실행 중 실패하면 `EXIT` 트랩이 운영 안전 상태(`cache_on`)로 자동 롤백하며, 롤백까지 실패하면 3대 VM 상태 진단(`evidence/cluster_state_diagnostic.json`)을 출력하고 수동 복구 명령을 안내합니다.
     - `switch cache_on` 중 실패 시에는 운영 중 캐시 OFF 자동 강등으로 DB 부하가 급증하지 않도록 기본적으로 `baseline` 롤백을 수행하지 않는 대신 **즉시 `report_cluster_state_diagnostic`으로 3대 VM 실상태(`evidence/cluster_state_diagnostic.json`)를 점검해 혼합 상태 여부를 판별하고 `verify-state cache_on` → `switch cache_on` 수동 복구 절차를 명시적으로 경고**합니다. (유지보수 창구에서 양방향 자동 롤백이 필요한 경우에만 `ROLLBACK_CACHE_ON_TO_BASELINE=true` 설정)
3. **Redis L2 적중률 및 페일오버 타임라인·정밀도 해석**:
   - `k6`의 `waralarm_redis_cache_upstream_*` 카운터는 Nginx 캐시 재전송(`HIT`/`UPDATING`/`STALE`/`REVALIDATED`)을 제외한 업스트림 직접 통과 응답만 집계하며, 공식 Redis L2 적중률·구간 처리량은 Prometheus `war_alarm_map_cache_requests_total` / `war_alarm_http_requests_total`의 구간 증분(`evidence/prom_<mode>_cache_summary.json`) 및 `query_range` 시계열을 사용합니다.
   - `failover` 드릴은 HTTP 요청별 실패(`[FAILOVER_HTTP_FAILURE]`)를 `pre_fault` / `during_stop` / `post_stop`으로 분리해 **무중단 전환 여부(`zero_downtime_transition`)**를 장애 주입 시작(`fault_start_epoch_ms`) 이후 실패 건수로만 판정하고, 이와 별개로 `docker stop waralarm_web01_api` 완료 직후(`fault_done_epoch_ms`) 이후 시작된 `[FAILOVER_PROBE]`만으로 **첫 성공 시간(`fault_done_to_first_ok_ms`)**과 **연속 `RECOVERY_STREAK`(5회) 성공 확인 완료 시간(`fault_done_to_stabilized_confirmed_ms`)** 및 `post_stop_degraded_probe_count`(정지 중 지연 `during_stop_degraded_probe_count` 분리)를 기록합니다.
   - **Prometheus 시간축 오차**: `prometheus.yml`의 `scrape_interval: 15s`·`evaluation_interval: 15s`로 인해 `query_range`(`step=5s`)·주기 폴링(`10s`) 기반 `up`/`ALERTS` 시각은 실제 이벤트 대비 **최대 `+0~15초`의 관측 지연 오차**를 가집니다(`WarAlarmApiDown`은 `for: 1m` 규칙 대기 포함).

4. **k6 출처 IP와 레이트 리밋 (T19)**: k6 출처 IP는 `ADMIN_SSH_CIDR` 또는 `LOADTEST_CIDR`에 있어야 한다. 없으면 nginx 레이트 리밋(10r/s, burst 30)에 걸려 429로 측정이 오염된다. 두 CIDR은 `bootstrap-lb-mon.sh`가 certs 디렉터리(`/etc/waralarm/certs/rate_limit_exempt.conf`, `admin_allow.conf`)에 생성한다. 레이트 리밋 자체의 동작 증빙은 별도로 [`scripts/evidence_rate_limit.sh`](../scripts/evidence_rate_limit.sh) 상단 절차(본인 IP 줄을 잠시 주석 처리 → reload → 실행 → **원복 → reload**)로 수행한다.

### 6.5-b 중복 사건 병합(`consolidate_incidents`) 실행 모드 (T19)

- **orchestrator 잡 `consolidate_incidents`는 apply 모드**로 실행된다(`WAR_ALARM_INCIDENT_CONSOLIDATION_INTERVAL_SEC`, 기본 600초, `0`이면 비활성). 1회 1트랜잭션이며 실패하면 롤백 후 다음 주기에 재시도한다. 대상은 최근 72시간·최대 500건이고, `PROCESSING` 아웃박스가 있는 사건은 건너뛴다.
- **CLI `war-alarm incidents consolidate`는 기본 dry-run**(병합 계획 출력 후 롤백)이다. 실제 반영은 `--apply`가 있어야 한다.

### 6.6 `T14` Gemini 무료 API 키 관리 · `--use-llm` 백필 및 자동 검증

1. **API 키 저장 및 시크릿 보호 원칙**:
   - **커밋 금지**: API 키(`WAR_ALARM_GEMINI_API_KEY`)는 Git 추적 파일이나 `.env.example`에 절대 기입하지 않으며, 로컬 개발 시 루트 `.env`(gitignored), NCP 배포 시 `vm-web02-data`의 `/opt/waralarm/deploy/ncp/web02-data/.env`(`chmod 600`) 또는 환경 변수로만 주입합니다.
   - **전송·마스킹 규약**: Gemini REST 호출은 HTTPS `x-goog-api-key` 헤더로만 전송하며 쿼리스트링(`?key=...`)은 사용하지 않습니다. 예외·로그 기록 전 `sanitize_error_message()`를 거치고 `llm_cache_dir`에는 기사 분류 결과 JSON만 저장하며 원문 인증 헤더/키는 저장하지 않습니다.
   - **아키텍처 경계**: `vm-web02-data` 워커는 `HTTP_PROXY`/`HTTPS_PROXY=http://10.30.1.10:8888` 경유로만 `generativelanguage.googleapis.com` 및 12개 활성 OSINT 피드(`tinyproxy/allowlist.txt`)에 접근합니다. 기본값은 `WAR_ALARM_LLM_ENABLED=false`이며, 일일 한도(`WAR_ALARM_LLM_DAILY_MAX_REQUESTS`, 프로세스·호스트 단위 디스크 소프트 상한 `_daily_budget.json`) 초과 또는 오류 시 결정론적 규칙 엔진으로 무중단 폴백(Fail-Open)합니다.
2. **기존 DB 사건 재계산 CLI (`war-alarm incidents recalculate-map`)**:
   - 결정론적 규칙만 재계산(드라이런 기본값, `--apply`로 확정):
     `war-alarm incidents recalculate-map --apply`
   - LLM 시맨틱 재분류 병행 시(`WAR_ALARM_GEMINI_API_KEY` 필요):
     `war-alarm incidents recalculate-map --use-llm --apply`
   - **주의**: `--apply` 없이 `--use-llm`만 실행하는 드라이런 모드에서도 DB 변경 사항만 롤백될 뿐 **외부 Gemini API 요청과 로컬 LLM 디스크 캐시(`llm_cache_dir`) 쓰기는 실제로 수행되므로** 사전 테스트 시 건수 및 잔여 일일 한도를 확인하십시오.
3. **자동 검증 및 사전 호환성 점검**:
   - **5-Gate 전체 자동 검증 (오프라인)**: `PYTHONPATH=src .venv/bin/python scripts/verify_all.py` (`ruff` 린트 · `mypy` 타입 검사 · `AIza` 시크릿 스캔 · `pytest`+`Hypothesis` · `run_local_mock.py --smoke` 일괄 실행 후 `scripts/output/verification_summary.md` 생성).
   - **오탐률 전/후 비교 측정**: `PYTHONPATH=src .venv/bin/python scripts/measure_t14_false_positive_reduction.py`.
   - **수동 실연동 스모크 (2건, `WAR_ALARM_LLM_ENABLED=true` 전환 전 1회 점검 권장)**: `WAR_ALARM_GEMINI_API_KEY=... PYTHONPATH=src .venv/bin/python scripts/verify_gemini_live.py` (`--base-url https://generativelanguage.googleapis.com/v1beta` 오버라이드 지원).
