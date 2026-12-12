# WarAlarm NCP 3-VM 운영 아키텍처 전환 및 보안·고가용성 검증 리포트

> [!NOTE]
> 최종본. NCP 실배포·실측은 2026-12-06 21:04 ~ 12-07 01:08 KST에 `release-2026-12-rc4`(`a252f31`)로 수행했고, 종료 후 자원을 모두 `destroy`했다. 캡처의 공인 IP·계정 정보는 가렸다.

| 과목 | 학번 · 작성자 | 작성일 | 핵심 수치 |
| :--- | :--- | :--- | :--- |
| 인프라 설계 및 구축 (2026-2) | 32203345 · 이온 | 2026-12-11 | web01 정지 시 실패 0건·안정화 1.2 s · 지도 p95 191→44 ms · RPO 10 s / RTO 8.3 s · 실청구 1,380원 |

---

## 1. 시스템 개요 및 전환 배경

- **목적**: 공개 OSINT(RSS·공식 보도자료)와 텔레메트리(ADS-B/AIS)를 수집 → 중복 제거 → 규칙/AI 이중 검증 → 좌표화해 상황판 지도(`Leaflet 1.9.4`)와 Discord 토픽 채널 5개로 전달하는 **순수 정보 제공 전용(비예측·비투자)** 위기정보 관제 플랫폼.
- **전환(OCI 단일 VM → NCP VPC 3-VM)**: ① 공인 IP는 `vm-lb-mon` 1개뿐, 사설 VM 2대는 IGW/NAT 없이 `tinyproxy` allowlist로만 외부 접근 ② nginx `least_conn` + L1 캐시 5 s + Redis L2 30 s(0.5 s fail-open) ③ `pg_dump` → AES-256-GCM `.enc` → SFTP 오프사이트 + 격리 복구 드릴.

### 1.1 설계 우선순위 (1순위 가용성, 2순위 성능·확장)와 트레이드오프

상황실 당직자·실무자에게 돌발 사건 때 **상황판·알림이 끊기지 않는 것(가용성)** 이 먼저이고, 그다음이 경보 직후 **접속 폭증을 버티는 것(성능·확장)** 이다.

| 순위 | 축 | 설계 반영 | 측정 지표 |
| :--- | :--- | :--- | :--- |
| **1** | 가용성 | api 2대 + nginx `proxy_next_upstream`, `proxy_cache_use_stale`, Redis fail-open, Gemini 장애 시 규칙 엔진 폴백, 암호화 오프사이트 백업 | 무중단 전환, 안정화 시간, RPO/RTO, 수집 신선도 |
| **2** | 성능·확장 | L1 5 s + L2 30 s 지도 캐시, PG 부분 인덱스·커서 페이지네이션, 비차단 AI 파이프라인 | RPS, p95, 오류율, 캐시 적중률 |

| 선택 | 얻은 것 | 양보한 것 |
| :--- | :--- | :--- |
| L1/L2 캐시 | 부하·일시 장애에도 지도 응답 유지, 낮은 p95 | 지도 갱신 최대 5~30 s 지연. `/incidents`·`/health/ready`는 비캐시로 둬 장애 감지가 가려지지 않게 함 |
| 무료 Gemini + 규칙 하이브리드 | 추가 비용 0원, AI 장애에도 규칙으로 계속 동작 | 일일 무료 한도 초과분은 규칙 판정만 받음 |
| 사설망 `tinyproxy` allowlist | SSRF·키 유출 아웃바운드 차단 | 새 피드마다 allowlist 갱신 필요(테스트로 불일치 차단) |
| 단일 리전 3-VM | 예산 안에서 API 이중화 | DB는 단일 노드 → DB 손실 시 백업 복원(RPO/RTO)에 의존 |

**3·4순위에서 양보한 것**: 보안·규제(3순위)는 망 분리·egress 차단·관리 표면 인증까지만 하고, KVM 볼륨 기본 암호화 미지원은 위험 수용(공개 데이터만 저장, 백업은 `.enc`로 보완)했으며 접근 기록 장기 보존은 범위 밖으로 뒀다. 비용(4순위)은 VM 3대(월 약 26.8만 원)를 쓰는 대신 DB 이중화·관리형 서비스는 포기했고, 유료 LLM 대신 무료 Gemini + 규칙 폴백을 택했다.

### 1.2 문제와 사용자 · 요구사항 연결

**문제**: 위기 신호는 여러 언론·공식 피드에 흩어져 있고, 같은 사건이 여러 번 보도되며, 경보 문자 자체가 오발송되기도 한다(2026-11-24 울릉도 경계경보). 뉴스 앱은 기사 단위, 재난문자는 발령 단위라 **사건 단위로 묶고 출처·정정 여부를 보여 주는 화면**이 없다.

| 구분 | 사용자 | 핵심 요구 |
| :--- | :--- | :--- |
| 1차 | 기관 상황실 당직자, 안보·재난 운영자 | R1 중단 없는 상황판, R2 최신성, R3 출처·정정 표시, R4 오탐 알림 억제, R5 운영자 전용 설정 |
| 2차 | 일반 사용자, 금융·물류 실무자 | R6 모바일 즉시 로딩, R7 쉬운 용어, R8 정보 제공 전용 |

| 요구 | 기능 | 인프라 | 보안 | 절 |
| :--- | :--- | :--- | :--- | :--- |
| R1 중단 없음 | AI 장애 시 규칙 폴백 | api 2대 + nginx, Redis fail-open, 6 h 백업 | SPOF 공개 | §2, §6 |
| R2 최신성 | 출처별 마지막 성공 시각 | 워커 + Prometheus | 관리 표면 인증 | §1.3 |
| R3 출처·정정 | 사건 묶음, 정정 2분류 | PostgreSQL + 마이그레이션 | 입력 정제, CSP | §11 |
| R4 오탐 억제 | 룰 + AI 이중 검증, 이견 시 보류 | LLM은 `tinyproxy` 경유 | `SecretStr`, 로그 마스킹 | §9 |
| R5 운영자 전용 | `/admin`, 알림 설정 PUT | 관리자 CIDR, 레이트 리밋 | Basic 인증 fail-closed(503) | §4 |
| R6~R8 | 모바일·한국어, 투자 권유 없음 | 정적 파일 자체 호스팅 | 개인정보 미수집 | §11 |

### 1.3 SLI / SLO 와 실측 결과

목표값은 설계 단계에서 정한 값이고, 결과는 2026-12-06~07 NCP 실측이다(✅ 충족, △ 부분 충족).

| # | SLI | SLO | 측정 | 결과 |
| :-: | :--- | :--- | :--- | :--- |
| 1 | API 가용성(월) | ≥ 99.5 % | Prometheus `up` + 스모크 | △ 월 단위는 미측정(운영 3.9 h). 실측 구간 k6 3회 실패율 0 %, S1 무중단 |
| 2 | `/api/v1/incidents` p95 | ≤ 300 ms | k6 | ✅ **90.5 ms**(cache_on), 115.4 ms(baseline) |
| 3 | `/api/v1/map/incidents` p95 | ≤ 150 ms | k6 | ✅ **44.1 ms**(cache_on), 190.9 ms(baseline) |
| 4 | 오류율(5xx) | < 1 % | k6 `http_req_failed` | ✅ **0 %**(baseline·cache_on·failover) |
| 5 | 수집 신선도 | 출처 ≥ 90 % FRESH, DOWN 30분 이상 지속 없음 | 관리자 신선도 표 | △ **25/27(92.6 %) FRESH**. UN·미 국방부 피드는 원본 변경으로 DOWN 지속(캡처 11·12) |
| 6 | 경보 발송 지연(관측용) | < 5 s | `alert_deliveries` | 미측정(발송 7건은 캡처 10, 캡처 13은 형식 예시) |
| 7 | `vm-web01` 정지 시 전환 | 실패 0건, 안정화 ≤ 30 s | S1 | ✅ **실패 0건, 1.19 s** |
| 8 | RPO | ≤ 6 h | 복구 드릴 | ✅ data **10 s** / 상한 6 h |
| 9 | RTO | ≤ 30 min | 복구 드릴 | ✅ **8.3 s** = 드릴 DB 기동 6.7 s + 복원 잡 1.6 s(데이터 1,168건 기준). DB VM 자체 손실 시 `apply` 294 s + 배포·복원이 더해져도 30분 이내 |

### 1.4 규모 가정과 산정 근거

산출 SQL과 출력: [`evidence/sizing/`](../evidence/sizing/sizing_output_20261127.txt) (로컬 PostgreSQL 16, 2026-11-27).

| 항목 | 값 | 근거 |
| :--- | :--- | :--- |
| 동시 사용자 | 평시 **50명**, 위기 **500명**(가정) | 소규모 상황실·관심 사용자, 경보 직후 10배 유입 상한 |
| 대시보드 1개 폴링 | **0.3 req/s** | `dashboard.js` 15 s × 3회 + 템플릿 30 s × 3회 |
| 초당 요청 | 평시 **15 req/s**, 위기 **150 req/s** | 사용자 × 0.3 |
| 활성 출처 / 폴링 | **27 / 30**(공식 11), 평균 302 s → 8,688회/일 | `sources` |
| 신규 레코드 | 평균 **1,186건/일** | 로컬 안정 4일 |
| 저장 증가 | DB 47 MiB(49,503,255 B) ÷ 기사 6,194건 = **약 8.0 KB/건**(평가·사건·수집 이력·인덱스 포함) × 1,186건/일 = **약 9.5 MB/일, 1년 3.5 GB**(위기 3배 10.4 GB) | sizing Q5·Q7 |

| VM (모두 `s2-g3a` 2 vCPU / 8 GB) | 컨테이너 메모리 한도 합 | 비율 |
| :--- | :--- | :--- |
| `vm-web02-data` | PostgreSQL 2,048 + api 1,200 + worker 768 + orchestrator 1,024 + exporter 128 = 5,168 MB | 63 % |
| `vm-web01` | Redis 640 + api 1,200 + exporter 128 = 1,968 MB | 24 % |
| `vm-lb-mon` | nginx·tinyproxy·Prometheus·Alertmanager·Grafana·exporter = 1,536 MB | 19 % |

**결론**: 메모리·디스크는 평시·위기 모두 충분하다(DB 1년 3.5 GB는 루트 40 GB의 9 %). 실측에서 20 VU로 cache_on 131 RPS를 실패 0 %로 처리해 위기 가정(150 req/s)에 근접했고, 지도 요청의 약 99 %가 nginx L1에서 끝나 DB까지 가지 않았다. 남은 병목 후보는 CPU와 PostgreSQL 단일 노드다(§11.4). VM별 CPU 피크는 따로 수집하지 못했다.

---

## 2. 3-VM 네트워크 · 호스트 · 스토리지 아키텍처

### 2.1 호스트 · 스토리지 표

| 호스트 | 사설 IP | 서브넷 / 공인 IP | 스펙 (2 vCPU·8 GB) | 스토리지 (CB1 총 100 GB) | 주요 역할 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `vm-lb-mon` | `10.30.1.10` | Public (`10.30.1.0/24`), 공인 IP 1개 | s2‑g3a | 루트 30 GB + 추가 10 GB(SFTP 수신 볼륨) | Nginx(TLS 종단/L7 LB/L1 캐시), Tinyproxy(`:8888`), Prometheus/Alertmanager/Grafana(`127.0.0.1`, 대시보드 프로비저닝 `waralarm-ops`), `node_exporter`, SFTP Chroot/아카이브 |
| `vm-web01` | `10.30.2.11` | Private (`10.30.2.0/24`), 없음 | s2‑g3a | 루트 20 GB | FastAPI `api #1`(`:8000`), Redis 7.4(`:6379`), `node_exporter`(`:9100`) |
| `vm-web02-data` | `10.30.2.12` | Private (`10.30.2.0/24`), 없음 | s2‑g3a | 루트 40 GB | 1회성 `migrate`, PostgreSQL 16(`:5432`), FastAPI `api #2`(`:8000`), `worker`(수집·정규화·분류 모듈 포함), `orchestrator`, `node_exporter`(`:9100`) |

> 설계 때는 lb·web01을 `c2-g3`(4 GB)로 잡았으나 실제로는 세 대 모두 `s2-g3a`로 생성돼 표를 실배포 기준으로 고쳤다(비용도 §8 실측 기준). `apply` 전 plan 출력(`evidence/infra/deploy_20261206/go_infra.log`)에 이미 세 대 모두 `server_spec_code = "s2-g3a"`로 나와 있었는데 plan 검토 때 놓쳤다. 즉 Terraform이 설계와 다르게 만든 것이 아니라 입력한 스펙 값이 그대로 반영된 것이다.

![[캡처 1] NCP Server 목록 — 3대 모두 s2-g3a 운영중, 공인 IP는 vm-lb-mon에만 (공인 IP·계정명 가림)](../evidence/infra/ncp_server_list_20261206.png)

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/infra/ncp_console_lb_20261206.png" alt="[캡처 2] vm-lb-mon — Public, s2-g3a, CB1 30 GB + SFTP 수신 10 GB" />
    <figcaption>[캡처 2] vm-lb-mon — Public, s2-g3a, CB1 30 GB + SFTP 수신 10 GB</figcaption>
  </figure>
  <figure>
    <img src="../evidence/infra/ncp_console_web01_20261206.png" alt="[캡처 3] vm-web01 — Private, CB1 20 GB" />
    <figcaption>[캡처 3] vm-web01 — Private, CB1 20 GB (공인 IP 칸은 작성자가 일괄 가림. 공인 IP는 lb 1개뿐: 캡처 1, 정책 <code>CKV_NCP_WARALARM_3</code>)</figcaption>
  </figure>
</div>
<div class="fig-grid-2">
  <figure>
    <img src="../evidence/infra/ncp_console_web02_20261206.png" alt="[캡처 4] vm-web02-data — Private, 공인 IP 없음, CB1 40 GB" />
    <figcaption>[캡처 4] vm-web02-data — Private, 공인 IP 없음, CB1 40 GB</figcaption>
  </figure>
  <figure>
    <img src="../evidence/infra/ncp_dashboard_usage_20261206.png" alt="[캡처 5] 배포 직후 NCP 대시보드" />
    <figcaption>[캡처 5] 배포 직후 NCP 대시보드 — CPU 0.13 %·MEM 2.3~2.6 %·DISK 10.6~21.3 %(유휴), Server 3·Public IP 1</figcaption>
  </figure>
</div>

### 2.2 아키텍처 구성도

`terraform/main.tf`와 VM별 `docker-compose.yml`에 실제로 있는 구성요소만 그렸다. 범례: 점선 회색 = 구역 경계, 빨강 = 장애·경보 경로, 초록 = 백업·전환 경로.

![[그림 1] WarAlarm NCP 3-VM 운영 아키텍처 — Public/Private 망 분리 · L1/L2 캐시 · Tinyproxy · SFTP 백업](img/diagram_01.svg)

### 2.3 워크플로우 4종

![[그림 2] 정상 요청 처리 흐름 — 브라우저 → Nginx L1(5s) → FastAPI → Redis L2(30s Fail-Open) → PostgreSQL](img/diagram_02.svg)

![[그림 3] CI 파이프라인 — infra-ci.yml 3개 병렬 Job 통과 후 태그·go.sh 배포 이동](img/diagram_03.svg)

![[그림 4] 장애·보안 시나리오 대응 루프 — 탐지 → SLO 판단 → 격리·조치 → 검증 → 포스트모템](img/diagram_04.svg)

![[그림 5] OSINT 수집·이중 검증 파이프라인 — 27개 활성 출처 → 룰+Gemini 보수적 이견 정책 → 링커 · Outbox](img/diagram_05.svg)

### 2.4 네트워크와 접근 경로 분리

| 경로 | 출발 → 도착 | 포트·프로토콜 | 통제 | 증빙 |
| :--- | :--- | :--- | :--- | :--- |
| **사용자 경로** | 인터넷 → `vm-lb-mon` nginx | 443(TLS), 80(301 리다이렉트) | ACG/UFW가 80/443만 허용, nginx `limit_req` 10 r/s·burst 30(초과 429) | `evidence/ui_final/12_admin_lockdown_401.txt` |
| **관리자 SSH(bastion)** | 운영자 PC → `vm-lb-mon` → web VM(ProxyJump) | 22 | `admin_ssh_cidr` /32만, 키 전용(비밀번호·root 차단), web VM은 `10.30.1.10`에서만 22 | `scripts/deploy/harden_ssh.sh`, Checkov `CKV_NCP_WARALARM_1` |
| **관리 표면** | 운영자 → nginx `/admin`, `/docs`, 변경 메서드 | 443 | nginx `admin_allow.conf`(관리자 CIDR) + 앱 HTTP Basic, production에서 `/docs` 비활성 | T19 증빙 스크립트 `scripts/evidence_admin_lockdown.sh` |
| **내부 경로** | nginx → api(8000), api → PostgreSQL(5432), api → Redis(6379), Prometheus → api(8000)·exporter(9100) | VPC 내부 | UFW 출처 IP 제한 + `DOCKER-USER` 체인(5432는 `web01`·web02 자신만, 8000/9100은 `lb`만, 6379는 `web02`·`web01`만) | `deploy/ncp/*/scripts/bootstrap-*.sh` |
| **egress 경로** | 사설 VM·컨테이너 → `tinyproxy`(10.30.1.10:8888) → 허용 도메인 | 8888 → 80/443 | `HTTP(S)_PROXY` 강제, allowlist 외 거부, IP 리터럴·IMDS(`169.254.0.0/16`) 차단, 사설 VM에 IGW/NAT 없음 | `tinyproxy/allowlist.txt`, 시나리오 S4 |
| **백업 경로** | `orchestrator`(web02) → lb SFTP chroot | 22, 사용자 `waralarm-backup`(`10.30.2.12`에서만) | 키 인증 + chroot + `internal-sftp -u 0077`, 암호화 `.enc`(HKDF/AES-256-GCM) | `sshd/99-waralarm-sftp.conf` |

![[그림 6] 네트워크·보안 구역도 — VPC·서브넷·NACL/ACG/UFW·DOCKER-USER 허용 경로](img/diagram_06.svg)

> DNS(`169.254.169.53/54`)·IMDS는 VM에서만 허용하고, 컨테이너의 `169.254.0.0/16` 접근은 `DOCKER-USER`에서 DROP한다.

### 2.5 SPOF 표

| 구성요소 | 장애 시 영향 | 완화책 | 수용 이유 |
| :--- | :--- | :--- | :--- |
| `vm-lb-mon`(공인 IP 1개) | 외부 접근 전부 중단, 같은 VM의 모니터링·SFTP·프록시도 정지 | 무상태라 Terraform 재생성(재`apply` 294 s), 인증서·설정 스크립트화 | 과제 조건상 공인 IP 1개 |
| PostgreSQL 단일 | 조회·수집 중단(`/health/ready` 503), 캐시된 지도만 잠시 응답 | 6 h 암호화 백업 + 복구 드릴(RTO 8.3 s 실측) | 관리형·복제 DB는 비용 증가, 기사는 재수집 가능 |
| Redis 단일 | 지연만 증가(0.5 s 후 DB 직접 조회) | 캐시 오류 알람, L1이 1차 방어 | 캐시라 데이터 손실 없음 |
| `worker` 단일 | 수집·Discord 알림 발송 정지 → 데이터가 낡고 아웃박스에 쌓임(API는 200이라 가용성 지표에 안 잡힘) | 관리자 신선도 표·아웃박스 대기 수, 워커 정지 알람 개선안(§7) | `SKIP LOCKED`라 2대 운영 가능하나 메모리·LLM 한도 공유 |
| `orchestrator` 단일 | 6 h 백업·복구 드릴 정지 → RPO가 늘어남 | 백업 신선도 지표 | 상태가 DB에 있어 재기동 후 재개 |
| `tinyproxy` 단일 | 외부 호출 전부 실패(조회는 정상) | `restart: unless-stopped` | egress 단일 통로가 보안 설계의 핵심 |
| 외부(OSM 타일·Gemini·피드) | 배경 지도·AI 판정·해당 출처만 영향 | 타일 URL 설정화, 규칙 폴백, 출처별 서킷 브레이커 | 무료 서비스 |

### 2.6 대안 비교와 트레이드오프

| 결정 | 선택 | 대안 | 선택 이유 | 포기한 것 |
| :--- | :--- | :--- | :--- | :--- |
| 실행 환경 | Docker Compose on VM | Kubernetes | VM별 compose 3개로 재현·검증이 단순, 8 GB VM에 컨트롤 플레인 부담 없음 | 자동 재스케줄링, 선언적 롤링 배포 |
| 데이터베이스 | 자체 PostgreSQL 16 | 관리형 DB | 비용, 백업·복구 드릴을 직접 통제·평가 | 무중단 DB 장애 조치(RPO 0) |
| 토폴로지 | 3-VM | 단일 VM / 4-VM(DB 전용) | API 이중화와 망 격리를 최소 VM으로 달성 | DB·worker 자원 분리, DB 이중화 |
| 판정 | 룰 + 무료 LLM | 룰 단독 | 오경보 2/6 → **0/6**(§9.3), 장애 시 규칙 폴백 | 완전한 결정론, 외부 호출 없는 단순성 |

---

## 3. 구축 및 재현성 (IaC · 상태 잠금 · 부트스트랩)

> **배포 대상**: 태그 `release-2026-12-rc4`(`a252f31`). rc1(T21 UI 점검) → rc2(T24 정정 오탐 수정) → rc3(T26 백업 자동화) → rc4(T27 `go.sh`·Grafana, T28 긴장도 지수, T30 성능 최적화). 이 태그로 한 번만 배포·실측했다.

### 3.1 Terraform 구성 및 상태 잠금

- **구성**: Terraform `>= 1.11`, `ncloud >= 4.0.7, < 5.0.0`(lock 파일 고정). 변수·출력 분리, 실제 값 대신 `terraform.tfvars.example`만 커밋. **콘솔 수동 생성 0건(자원 25개 전부 Terraform)**.
- **원격 상태**: NCP Object Storage `backend "s3"`(`encrypt`, `use_lockfile`).
- **At-Rest 암호화**: KVM `CB1`은 기본 볼륨 암호화를 지원하지 않아 위험을 수용하고(공개 데이터만 저장), 백업 `.enc` 암호화로 보완했다(부록 A.1).
- **`.tflock` 잠금 실검증(2026-11-26, 6/6 PASS)**: `scripts/infra/verify_state_lock.sh`로 실제 버킷에서 확인(`evidence/infra/state_lock_20261126_235806.log`).

| # | 점검 | 결과 | 근거 |
| :-: | :--- | :-: | :--- |
| 1 | 조건부 쓰기(`If-None-Match: *`) | PASS | 2회차 `PutObject` → 412 |
| 2 | 잠금 중 `.tflock` 생성 | PASS | `terraform.tfstate.tflock`(250 B) |
| 3 | 잠금 중 다른 `plan` 차단 | PASS | `Error acquiring the state lock` |
| 4 | 해제 후 `.tflock` 삭제 | PASS | 목록에서 사라짐 |
| 5 | 해제 후 `plan` 정상 | PASS | `Plan: 25 to add` |
| 6 | `apply` 취소 시 자원 생성 없음 | PASS | `Apply cancelled.` |

### 3.2 배포 재현성 (`apply` → `destroy` → 재`apply`)

배포 당일 수동 명령 약 30개를 `scripts/deploy/go.sh <단계>` 8단계로 묶었다. 하위 단계 시각은 `timing.tsv`, 마스킹된 로그는 `go_<단계>.log`에 자동 기록된다.

| 단계 (`evidence/infra/deploy_20261206/timing.tsv`) | 시각 (KST) | 소요 |
| :--- | :--- | :-: |
| 최초 `apply` | 21:04:44 → 21:09:39 | **295 s** |
| 재현성 `destroy` | 21:09:47 → 21:15:40 | **353 s** |
| 재`apply` | 21:15:42 → 21:20:36 | **294 s** |

같은 코드로 다시 만들어도 5분 안에 동일한 3-VM이 생성됐다(자원 25개, 수동 작업 0건).

**재현 방법**: `terraform init -backend-config=backend.hcl` → `terraform plan` 확인 → `terraform apply`(`go.sh infra`는 apply → destroy → 재apply와 시각 기록까지 수행), 이어서 `go.sh app`으로 이미지 배포·부트스트랩, `go.sh down`으로 정리.

![[그림 7] go.sh 원커맨드 배포·실측 8단계 — 사람 확인 지점(yes)과 산출 증거 파일](img/diagram_07.svg)

![[캡처 6] go.sh preflight — 도구·env 키 존재(값은 출력하지 않음)·릴리스 태그 a252f31 clean·운영자 IP가 admin_ssh_cidr/LOADTEST_CIDR에 포함·상태 백엔드 확인](../evidence/infra/preflight_terminal_20261206.png)

---

## 4. 보안 아키텍처 및 DevSecOps · Policy-as-Code

### 4.1 경계 방어 및 최소 권한

- **관리 표면**: HTTP Basic(미설정 시 503 fail-closed), `/docs` 비활성, nginx 관리자 CIDR + `limit_req` 10 r/s(burst 30).
- **네트워크 3중 통제**: NACL(197~199 DROP) · ACG · UFW/`DOCKER-USER`(IMDS DROP), 사설 VM은 `HTTP(S)_PROXY=10.30.1.10:8888`만 사용.
- **컨테이너·헤더**: 비루트 UID 10001, `read_only`·`cap_drop: [ALL]`, `Referrer-Policy: strict-origin-when-cross-origin`, Leaflet 자체 호스팅·CSP.

![[캡처 7] vm-lb-mon UFW 규칙 — 22/tcp는 운영자 /32와 web02(SFTP)만, 80·443은 공개, 8888(tinyproxy)은 web01·web02 사설 IP만 (운영자 공인 IP 가림)](../evidence/infra/ufw_lb_20261206.png)

> 배포 당일 `ADMIN_SSH_CIDR`가 예시값으로 남아 UFW가 운영자 SSH를 막았고, NCP 콘솔에서 규칙을 추가해 복구했다. 2026-12-11에 `go.sh preflight`가 `lb.env`의 `ADMIN_SSH_CIDR`도 이 PC의 IP와 대조하도록 고쳤다(§7 개선 ③).

### 4.2 CI 파이프라인 & 커스텀 Policy-as-Code

- **Checkov 커스텀 정책 4종**(`terraform/policies/`): 0.0.0.0/0 SSH 금지, NACL DROP 규칙 강제, 루트 `CB1 ≤ 40 GB`·공인 IP 1개, 추가 스토리지 상한.
- **CI 실패 → 조치 → 통과**: 입력 키 오타로 커스텀 정책이 조용히 스킵되던 문제(사례 3), 공유 러너 벽시계 단언 실패(사례 18)를 고쳐 **최종 Run `46554948018` 전 Job 통과**([화면 1]).
- **정책이 실제로 걸러지는지 시험**: `terraform/` 복사본에 위반 3개(lb ACG SSH 0.0.0.0/0, web01 루트 100 GB, web01 공인 IP 추가)를 넣고 돌리면 커스텀 정책이 3건 모두 FAILED를 낸다([화면 2], `evidence/ci/pac_violation_test_20261211.txt`). 위반 입력 단위 테스트도 있다(`tests/test_ncp_infra_and_deploy.py`).

### 4.3 정적 분석 결과

| 도구 | 통과 / 실패 / 스킵 | 조치한 항목 | 조치하지 않은 항목과 사유 | 증빙 |
| :--- | :--- | :--- | :--- | :--- |
| **Checkov** (`terraform/`, 커스텀 PaC 4종 포함) | **42 / 0 / 7**([화면 2]) | `checkov-action` 입력 키 오타로 커스텀 정책이 무음 스킵되던 문제 수정(ai-log 사례 3) | 스킵 7건(`CKV_NCP_22/23/25/3/6`) 상세는 부록 A.1 참조 | `infra-ci.yml`, §4.2 |
| `terraform fmt -check` · `validate`(`-backend=false`) · `tflint --recursive` | 모두 통과 | — | — | `infra-ci.yml` |
| **gitleaks** v8.21.2 | 로컬: 일반 clone 기준 `85 commits scanned, no leaks found`(2026-11-27, 브랜치 `rc2` 후보) / CI: `fetch-depth: 0` 전 이력 | 과거 테스트 픽스처 5건 오탐은 정확한 fingerprint만 `.gitleaksignore`에 등록 | 워크트리에서는 이력을 못 보고도 "no leaks"가 나와 일반 clone 사본에서만 실행 | ai-log 사례 3, `scripts/package_submission.sh` |
| **ruff**(보안 `S` 규칙 포함) · **mypy** | 통과 / 0 / 0 | 사례 13: 도입 중 잠재 런타임 오류 수정 | — | `scripts/verify_all.py` |
| **pytest** (PostgreSQL 16 포함) | **1,077 passed, 26 skipped**(2026-12-11 재실행, 수정 3건 포함 · `test_t31` 추가 전 기준 · `c0de9db` 시점 917/0) | 실배포 후 수정 3건의 회귀 테스트 추가(§7) | skip 26건은 Playwright 브라우저(25)·shellcheck(1) 미설치 환경 탓. CI에는 PG가 없어 PG 테스트는 로컬에서만 실행 | `evidence/ci/pytest_pg_20261211.txt` |
| **시크릿 리터럴 스캔** (`verify_all.py`) | 통과(`AIza` 리터럴 0건) | — | — | `scripts/verify_all.py` |
| **교차 브라우저 점검** (Chromium + WebKit) | **16 / 16 PASS**(잘린 요소·콘솔 오류·외부 요청 0) | KPI 고정 높이 클리핑 수정(T21) | — | `evidence/ui_final/13_crossbrowser_table.txt` |

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ci/green_run.png" alt="[화면 1] GitHub Actions CI 전 Job 통과 (Run 46554948018 — Terraform fmt/validate/tflint·Checkov·Gitleaks·Pytest)" />
    <figcaption>[화면 1] GitHub Actions CI 전 Job 통과 (Run 46554948018 — Terraform fmt/validate/tflint·Checkov·Gitleaks·Pytest)</figcaption>
  </figure>
  <figure>
    <img src="../evidence/ci/checkov_pac_20261211.png" alt="[화면 2] Checkov 3.4.5 출력 발췌 — 42/0/7, 위반 복사본에서 커스텀 정책 3건 FAILED" />
    <figcaption>[화면 2] Checkov 3.4.5 출력 발췌 — 42/0/7, 일부러 규칙을 어긴 복사본에서 커스텀 정책 3건 FAILED (전체 출력: <code>evidence/ci/checkov_20261211.txt</code>)</figcaption>
  </figure>
</div>

### 4.4 접근 제어 검증

| 통제 | 내용 | 증빙 |
| :--- | :--- | :--- |
| 관리 표면 차단(T19) | `/admin`·알림 설정 PUT·`signals?refresh`는 Basic 인증, 비밀번호 미설정 시 503, `/docs` 비활성 | `evidence/ui_final/12_admin_lockdown_401.txt` |
| nginx 레이트 리밋 | 10 r/s·burst 30. **NCP 실측: 30 req/s × 20 s → 200 ×285, 429 ×315**, 측정 후 설정 원복 확인 | `evidence/measure/ratelimit_20261207_002307.txt` |
| 공급망 축소(T21) | Leaflet 자체 호스팅(SRI 일치), CSP `script-src 'self'`, 외부 요청은 타일뿐 | `tests/test_t21_static_assets.py` |
| SSH | 키 전용, root·비밀번호 차단, lb 경유 점프 | `scripts/deploy/harden_ssh.sh` |
| 진단 정보 분리(T27·T28B) | 공개 화면은 중립 문구만, HTTP 실패·`X-Request-ID`·신선도·수집 장애·AI 상태·평가 이력은 `/admin` 6탭에만 | `evidence/t28b/04_admin_*.png`, 캡처 10~12·20 |

**API 접근 제어 결과** (로컬 production 모드 10항목 + NCP 배포본 스모크):

| 요청 · 조건 | 기대 | 로컬 | NCP |
| :--- | :--- | :--- | :--- |
| `GET /admin` 미인증 | 401 | **401** | **401** |
| `GET /docs` · `/openapi.json` | 404 | **404 / 404** | **404** |
| `PUT /alerts/preferences` 미인증 / 오암호 | 401 | **401 / 401** | **401** |
| `PUT /alerts/preferences` 인증 · 잘못된 본문 | 422(DB 무변경) | **422** | — |
| `GET /admin` 인증 | 200 | **200** | — |
| `GET /status/signals?refresh=true` 미인증 | 200(캐시 반환, 갱신 차단) | **200** | **200** |
| `GET /map/incidents` · `/health/ready` | 200 | **200 / 200** | **200 / 200** |

### 4.5 시크릿 관리와 라이선스

- **시크릿**: `pydantic SecretStr`, 로그 마스킹, `.env`·`*.tfvars`·`*.tfstate*`는 `.gitignore`. 실제 값은 레포 밖 `~/.waralarm/`에 두고 `push_env.sh`는 키 이름만 출력한다. gitleaks(전 이력)·`AIza` 스캔·일반 clone 사본 재스캔으로 이중 차단.
- **라이선스**: 프로젝트 MIT, 의존성·정적 자산·피드 약관은 [`THIRD_PARTY.md`](../THIRD_PARTY.md). LGPL 패키지(`psycopg`, `paramiko`)는 pip 설치(동적 링크)로만 사용.

---

## 5. 정량 성능 검증 (`k6` · 캐시 전/후)

### 5.1 클라우드 부하 테스트

- **조건**: k6 20 VU, 유지 60 s(램프업 15 s·다운 10 s 포함 총 85 s), 대상 4종(지도 API `days=7`, 비캐시 사건 목록, `/health/ready`, SSR `/`). `go.sh measure bench`가 3-VM 모드 전환 → 내부·외부 헤더 12/12 확인 후에만 k6를 시작한다(혼합 상태 측정 방지).
- **L2 적중률 기준**: nginx 헤더 왜곡을 피하려고 Prometheus `war_alarm_map_cache_requests_total` 증분으로 계산. baseline은 Redis·메모리 캐시를 모두 끈 상태(`X-Redis-Cache: disabled`).

| 지표 (2026-12-06 NCP) | baseline (캐시 OFF) | cache_on (L1 + L2) | 변화 |
| :--- | :--- | :--- | :--- |
| 처리량 | 99.2 RPS (8,456건) | **131.4 RPS** (11,184건) | **+32 %** |
| 지도 API p95 / 평균 | 190.9 / 94.1 ms | **44.1 / 22.7 ms** | **−77 %** |
| 사건 목록(비캐시) p95 | 115.4 ms | 90.5 ms | −22 % |
| 전체 p95 | 247.8 ms | 177.8 ms | −28 % |
| 오류율 (`http_req_failed`) | 0 % | 0 % | — |
| nginx L1 HIT | 0 %(전수 OFF 확인) | **약 99 %**(4,821 / 4,856) | — |
| Redis L2 적중 | 0 %(disabled 확인) | k6 헤더 기준 **85.7 %**(12 hit / 2 miss) · Prometheus 증분 기준 100 %(8/8) | — |

**분석**: 지도 응답은 L1에서 거의 다 끝나 p95가 4분의 1로 줄었고(SLO 150 ms 충족), DB를 덜 쓰게 되면서 비캐시 경로도 같이 빨라졌다. Redis까지 내려온 요청은 14건뿐이라(두 기준의 차이는 §10의 멀티 worker 카운터 왜곡) 이번 부하에서 L2의 기여는 작고, L2는 L1 만료 직후 DB 쏠림을 막는 2차 방어로 본다. 재현: `k6 run -e BASE_URL=https://<LB> -e MODE=baseline|cache_on scripts/loadtest/k6_waralarm_loadtest.js`.

![[캡처 8] go.sh measure bench 종료 화면 — cache_on 전환·3-VM 검증·12/12 사전 점검 후 페일오버 드릴까지 345 s, "무중단 전환(장애 구간 HTTP 실패 0건)"](../evidence/measure/bench_terminal_20261206.png)

### 5.2 로컬 프로파일링·최적화 (`T30`)

로컬 PG(사건 9,269건)에서 지도·국가 순위·긴장도가 1.7~4.6 s 걸렸다. 원인은 요청마다 돌던 정규식 재스캔과 심각도 필터 없는 ORM 전수 적재(쿼리 21개)였고, ① 정규식 사전 컴파일 + `lru_cache` ② SQL 심각도 푸시다운 + `load_only`(쿼리 21 → 5) ③ Redis가 없을 때 60 s 메모리 캐시로 고쳤다. 출력 동등성은 `scripts/t30_equivalence.py`로 확인했다.

| 엔드포인트 (로컬 PG 9,269건) | 전 (첫 / 웜) | 후 (첫 / 웜) | 메모리 / Redis 적중 | SQL 쿼리 | 비고 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| 지도 글로벌 168h | 1,780 / 1,702 | 201 / **110** | **3 / 4 ms** | 2 → 2 | 정규식 `lru_cache` + SQL 조건 푸시다운 |
| 지도 한반도 168h | 203 / 203 | 194 / **159** | **3 / 5 ms** | 2 → 2 | SQL 심각도 필터링 |
| 국가별 위험 순위 168h | 4,637 / 4,643 | 207 / **149** | **4 / 6 ms** | **21 → 5** | 경보급 + `load_only` 열 축소 |
| 긴장도 한반도 | 5,642 / 1,766 | 3,924* / **29** | **4 / 5 ms** | **14 → 5** | *콜드 첫 요청은 외부 HTTPS(~3.7 s) |
| 긴장도 글로벌 | 4,630 / 1,722 | 3,052* / **70** | **6 / 6 ms** | **14 → 5** | 프로세스 180 s 텔레메트리 캐시 적용 |
| 긴장도 이력 한반도 | 3,704 / 3,704 | 633 / **633** | **4 / 7 ms** | **21 → 5** | 시간별 재적재 제거(한 번 적재 후 재사용) |

범위(한반도/글로벌) 재전환 시에는 `sessionStorage` 캐시를 먼저 그려 HTML 도착 후 약 40 ms 안에 카드가 표시된다(`evidence/t30/scope_switch_browser.txt`).

---

## 6. 장애 페일오버 및 백업·복구 드릴

### 6.0 관측·알림 경로

![[그림 8] 관측·알림 흐름 — api /metrics → Prometheus → Grafana · Alertmanager(placeholder 수신), 앱 알림은 별개 경로](img/diagram_08.svg)

Prometheus(15 s 스크레이프)가 api 2대·노드 3대를 수집하고 Grafana로 본다. Alertmanager 외부 수신자는 아직 없어 Prometheus 알람은 `ALERTS`로만 확인하고(§10), 사람에게 가는 Discord 알림은 앱의 `alert_outbox` 경로다.

![[캡처 9] Grafana "warAlarm 운영" 대시보드(SSH 터널) — up 2/2, 캐시 결과별 rate. 상단 SLO p95 패널의 "No data"는 경로 라벨 버그(§10, 12-11 수정)](../evidence/infra/grafana_ops_20261206.png)

앱 쪽 운영 관측은 관리자 콘솔(`/admin`, nginx 관리자 CIDR + HTTP Basic)에서 본다. 아래는 NCP 배포본에서 찍은 화면이다(2026-12-06 15:5x UTC).

![[캡처 10] 관리자 콘솔 개요 — 활성 사건 1,174건, 출처 신선도 25/27, Outbox 대기 0 · Dead-Letter 0 · 발송 7건](../evidence/infra/admin_overview_20261207.png)

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/infra/admin_freshness_20261207.png" alt="[캡처 11] 출처 신선도 — 25개 FRESH, UN News(Peace &amp; Security) DOWN(연속 실패 10)" />
    <figcaption>[캡처 11] 출처 신선도 — 25개 FRESH, UN News(Peace &amp; Security) DOWN(연속 실패 10)</figcaption>
  </figure>
  <figure>
    <img src="../evidence/infra/admin_ingest_failures_20261207.png" alt="[캡처 12] 수집 장애 로그 — 미 국방부 RSS는 리다이렉트 도메인이 allowlist 밖이라 403 Filtered, UN 피드는 원본 404" />
    <figcaption>[캡처 12] 수집 장애 로그 — 미 국방부 RSS는 리다이렉트 도메인이 allowlist 밖이라 <code>403 Filtered</code>, UN 피드는 원본 404</figcaption>
  </figure>
</div>

> **읽는 법**: 장애 2곳은 모두 출처 쪽 변경이다. 국방부 건은 egress default-deny가 설계대로 동작한 결과이며(허용 목록 갱신 필요), 분류가 `other`로 잡히던 문제는 12-11에 `proxy_denied`로 고쳤다(§7 개선 ②). URL 쿼리스트링은 저장 단계에서 `***`로 가려진다.

![[캡처 13] Discord 알림 형식 예시(11-21 사전 검증 때 받은 메시지. NCP 발송 7건은 캡처 10과 드릴 행 수 대조의 `alert_deliveries` 7로 확인) — 토픽 채널 5개(한반도-안보경보·재난-경보·사이버-보건-경제·글로벌-안보 + 기본), 심각도·사실 확인·판정 근거·원문 링크를 담은 임베드](../evidence/infra/discord_alert_channel.png)

### 6.1 API 서버 페일오버 실측 (S1, `vm-web01` 중단)

L1 캐시가 장애를 가리지 않도록 `MODE=failover`는 비캐시 경로만 호출하고, 부하 중 `docker stop waralarm_web01_api`를 실행했다.

![[그림 9] S1 — 부하 중 vm-web01 정지 페일오버 시퀀스 (T1~T7 = 시각 기록 지점)](img/diagram_09.svg)

| 지표 (2026-12-07 00:24 KST, `go.sh s1 --fresh`) | 결과 |
| :--- | :--- |
| 장애 구간 실패 요청 | **0건**(k6 6,118건, 50.9 RPS, 실패율 0 %, p95 41.1 ms) |
| 정지 완료 → 첫 성공 / 5회 연속 성공 | **154 ms / 1,193 ms** |
| 정지 후 지연(> 500 ms) 프로브 | **0 / 397** |
| 분 단위 타임라인 | §7 표 |

nginx가 web01 연결 실패를 `proxy_next_upstream`으로 web02에 재시도해 사용자 쪽 실패가 없었다. Prometheus 시각은 15 s 스크레이프 때문에 최대 15 s 늦게 보인다.

![[캡처 14] up{job="waralarm-api"} — web01(10.30.2.11)만 0으로 떨어지고 web02(10.30.2.12)는 1 유지](../evidence/scenarios/s1_20261207/prom_1_up.png)

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/scenarios/s1_20261207/prom_2_requests_by_instance.png" alt="[캡처 15] 인스턴스별 요청 증분 — web01이 끊긴 동안 web02가 계속 처리(절대값은 §10 왜곡으로 참고용)" />
    <figcaption>[캡처 15] 인스턴스별 요청 증분 — web01이 끊긴 동안 web02가 계속 처리(절대값은 §10 왜곡으로 참고용)</figcaption>
  </figure>
  <figure>
    <img src="../evidence/scenarios/s1_20261207/prom_3_alerts.png" alt="[캡처 16] ALERTS{alertname="WarAlarmApiDown"} — web01 pending → firing" />
    <figcaption>[캡처 16] <code>ALERTS{alertname="WarAlarmApiDown"}</code> — web01 pending → firing</figcaption>
  </figure>
</div>

### 6.2 암호화 오프사이트 백업 · 격리 복구 드릴

`pg_dump` → HKDF/AES-256-GCM `.enc` → lb SFTP chroot 전송(15분마다 SHA-256 검증·14일/최소 5개 보관). 드릴은 별도 `db-drill`(:5433)에 복원해 행 수를 대조하고 끝나면 자동 삭제한다.

![[그림 10] 백업·오프사이트·복구 드릴 흐름 — M1~M4 = 아래 표의 측정 지점](img/diagram_10.svg)

| 측정 지점 (2026-12-07, `evidence/measure/`) | 결과 |
| :--- | :--- |
| M1 `pg_dump` 백업 소요 / 암호문 크기 | **1.708 s** / 1,385,276 B |
| M2 lb 사본 도착·검증(`LB_COPY`) | 확인(`.enc` + `.meta.json`, 00:15) |
| M3 드릴 DB 기동 | 6.7 s |
| M4 복원(`restore_drill` 잡) | 1.6 s |
| **RTO** (M3 + M4, 순차) | **8.3 s** |
| RPO data / bound | **10 s** / 21,600 s(6 h) |
| 검증 | 13개 테이블 행 수 대조 PASS, 드릴 DB `system_identifier` 상이, alembic `0013`, 정리 OK |

**한계**: 드릴은 web02의 로컬 최신 백업을 복원한다. lb 오프사이트 사본은 도착만 확인했고, 거기서 꺼내 복원하는 경로는 문서화된 수동 절차다.

---

## 7. 운영 장애·보안 시나리오 재현 및 포스트모템 (`scenarios/`)

카드 S1(장애)·S4(보안 사고)를 골라 `go.sh s1`·`go.sh s4`로 NCP 환경에서 재현했다. 상세 기록은 [`scenarios/`](../scenarios/README.md), 증거는 `evidence/scenarios/s1_20261207/`·`s4_20261207/`. S4는 더미 시크릿만 쓰고 전용 브랜치는 폐기했다.

| 항목 | S1 — 부하 중 `vm-web01` API 정지 | S4 — 더미 키 커밋 + 비인가 외부 통신 |
| :--- | :--- | :--- |
| 대응 목표 | 장애 구간 실패 0건, 안정화 ≤ 30 s | 커밋 탐지, 비인가 도메인 통과 0건, 폐기·로테이션 ≤ 10분 |
| 결과 | ✅ 실패 0건, 안정화 1.19 s | ✅ 탐지 3 s, 통과 0건, 로테이션 47 s(더미 기준 리허설) |
| 자동 조치 | nginx `proxy_next_upstream`이 web02로 재시도 | `tinyproxy` `FilterDefaultDeny`가 403, 사설 VM은 직접 경로 없음 |
| 설계 변경 | Terraform 변경 없음(api 이중화는 사전 설계). 개선 완료: 지표 경로 라벨(§7 개선 ①). 남은 개선안: 워커 하트비트 + 정지 알람, Alertmanager 수신자 연결 | Terraform 변경 없음(private 라우트 테이블에 IGW·NAT 없음, ACG 8888은 web01·web02만). 개선 완료: 장애 유형 `proxy_denied` 분류(§7 개선 ②) |

#### 타임라인 (2026-12-07 KST)

| 카드 | 시각 | 본 것 → 한 것 |
| :-: | :--- | :--- |
| S1 | 00:23:54 | k6 failover 부하 시작(10 VU, 비캐시 경로) |
| S1 | 00:24:14 | `docker stop waralarm_web01_api` |
| S1 | 00:24:15 → 00:24:17 | 154 ms 뒤 web02가 첫 응답, 5회 연속 성공으로 안정화(1.19 s) |
| S1 | 00:24:33 | Prometheus `up` web01 = 0 |
| S1 | 00:24:43 | `WarAlarmApiDown` pending |
| S1 | 00:25:36 | web01 재기동 완료(`docker start` 후 healthy) |
| S1 | 00:25:43 | `WarAlarmApiDown` firing — 재기동 뒤에 관측됨(15 s 스크레이프 지연) |
| S1 | 00:25:48 → 00:25:53 | `up` = 1, 알람 마지막 관측 후 해제 |
| S4 | 00:45:38 | 전용 브랜치에 더미 키 커밋 |
| S4 | 00:45:41 | gitleaks 탐지(1건) → 폐기 선언, 임시 clone·브랜치 삭제(push 없음) |
| S4 | 00:46:27 | web02 api 컨테이너에서 비인가 도메인 요청 → 프록시 403 |
| S4 | 00:46:28 | tinyproxy 차단 로그 확인, 로테이션 절차 완료 기록 |

S4 원문 로그 발췌(`evidence/scenarios/s4_20261207/`, IP 가림):

```text
# gitleaks_detect_output.txt  (gitleaks v8.21.2 detect --redact, 더미 키 커밋 clone)
INF 138 commits scanned.   WRN leaks found: 1   exit=1
# gitleaks_control_clean.txt  (대조군: a252f31 clean clone)
INF 137 commits scanned.   INF no leaks found   exit=0
# egress_proxy_denied.txt  (waralarm_web02_api 컨테이너에서 curl)
curl: (56) CONNECT tunnel failed, response 403      -> proxy  (expect 403)       : PASS
curl: (28) Connection timed out after 10002 ms      -> direct (expect failure)   : PASS
allowed 200                                         -> allowed (control, 2xx)    : PASS
# tinyproxy_filtered_log.txt
NOTICE Dec 06 15:45:49.727 [1]: Proxying refused on filtered domain "example.org"
NOTICE Dec 06 15:42:51.522 [1]: Proxying refused on filtered domain "www.war.gov"   <- 미 국방부 RSS 리다이렉트(캡처 12)
```

#### 대응 전후 수치 비교

| 비교 | 전 | 후 |
| :--- | :--- | :--- |
| S1 요청 처리 | 정지 전 web01·web02 분산 | 정지 중 web02 단독, 실패 0건·p95 41.1 ms → 복구 후 24 s 동안 web01 55건 / web02 146건으로 재분산 |
| S1 사용자 영향 | 정지~복구 82 s(00:24:14 → 00:25:36). 이중화 전 구조(OCI 단일 VM)였다면 이 82 s가 그대로 중단 | 82 s 동안 실패 0건, 지연(> 500 ms) 0건 |
| S4 시크릿 스캔 | 대조군 커밋: 탐지 0건 | 더미 키 커밋: 탐지 1건(3 s) |
| S4 외부 통신 | 허용 도메인(`www.who.int`): 200 | 비인가 도메인: 프록시 403, 직접 연결 타임아웃 |

#### 개선 설계와 적용 (2026-12-11, 코드 수정 + 회귀 테스트)

시나리오에서 드러난 결함 3건을 코드로 고치고, 같은 입력으로 전후를 비교했다(`evidence/ci/scenario_fixes_20261211.txt`). NCP 자원은 이미 정리해 재배포 검증은 하지 않았고, Terraform 변경은 없다(망 분리·egress 차단은 원래 설계에 있음).

| # | 계기 | 수정 | 전 | 후 |
| :-: | :--- | :--- | :--- | :--- |
| ① | S1 관측: Grafana SLO p95 패널 "No data"(캡처 9) | `api/app.py` 지표 경로 라벨을 전체 경로 템플릿으로(`metrics_path_label`) | `/api/v1/map/incidents` → `"/incidents"`, `/api/v1/incidents` → `"unmatched"` | 각각 `"/api/v1/map/incidents"`, `"/api/v1/incidents"` → 대시보드 쿼리와 일치 |
| ② | S4 egress: 국방부 피드 차단이 `other`로 집계(캡처 12) | `monitoring/ops_log.py` UNKNOWN 오류도 프록시 힌트를 보고 분류 | `other` 22건 | `proxy_denied` 22건 |
| ③ | 배포 당일 SSH 잠김(§4.1) | `go.sh preflight`가 `lb.env` `ADMIN_SSH_CIDR`도 대조 | 예시값(`203.0.113.10/32`)이 그대로 통과 | `ADMIN_SSH_CIDR ... MISMATCH`로 배포 전 중단 |

#### 포스트모템

| 카드 | 근본 원인 · 드러난 문제 | 재발 방지 |
| :-: | :--- | :--- |
| S1 | 주입한 장애(컨테이너 정지) 자체는 이중화로 흡수했다. 다만 ① 알람이 정지 89 s 뒤에야 firing(15 s 스크레이프 + `for: 1m`) ② 알람이 외부로 나가지 않음(Alertmanager 수신자 없음) ③ 워커가 조용히 멈추면 감지 수단이 없음 ④ SLO 패널이 경로 라벨 버그로 비어 있었음 | ④는 개선 ①로 수정. 남은 일: Alertmanager → Discord 운영 채널 연결, 워커 하트비트 + 정지 알람 규칙, `for` 단축 검토 |
| S4 | 키를 코드에 넣는 실수를 가정. egress는 설계대로 막혔지만 ① 워크트리에서 gitleaks를 돌리면 이력을 못 보고도 "no leaks"가 나옴 ② 프록시 차단이 `other`로 집계돼 원인 파악이 늦어짐 | ②는 개선 ②로 수정. 스캔은 일반 clone에서만(패키징 스크립트 강제), CI gitleaks 전 이력, 실제 키는 레포 밖 `~/.waralarm/`에만 |

![[그림 11] S4 — 더미 시크릿 커밋 탐지(A)·비인가 아웃바운드 차단(B)·폐기 로테이션(C) 시퀀스](img/diagram_11.svg)

---

## 8. 비용 분석 및 자원 정리

### 8.1 월 비용 추정

NCP 공시 요금(VAT 별도)과 실제 청구 화면(캡처 17)의 시간 단가로 계산했다. 월 730시간 기준.

| 항목 | 수량 | 단가 | 월 환산 |
| :--- | :-: | :--- | :--- |
| 서버 `s2-g3a`(2 vCPU / 8 GB) | 3 | 115원/시 | **251,850원** |
| 블록 스토리지 `CB1` | 100 GB | 0.16원/GB·시 | 11,680원 |
| 공인 IP | 1 | 5.6원/시 | 4,088원 |
| Object Storage(상태 파일) | < 1 GB | 28원/GB·월 | ≈ 28원 |
| 아웃바운드 트래픽 | 평시 약 742 GB/월(응답 20 KB, 30일 기준) | 서버당 512 GB + 계정 1 TB 무료 | 0원 |
| **합계** | | | **약 267,600원/월**(VAT 포함 약 294,400원) |
| **실제 청구** | 3.9시간 운영 | | **사용 1,380원 → 크레딧 차감 후 0원** |

| 시나리오 | 사용자 | 사용자당 월 비용 |
| :--- | :-: | :--- |
| 평시 | 50명 | 약 **5,350원** |
| 위기 | 500명 | 약 **535원**(고정비라 사용자가 늘수록 낮아짐) |

**무료 API 한도를 넘으면**: Gemini는 비용이 아니라 **규칙 엔진 폴백**으로 바뀐다(오경보 0/6 → 2/6). GFW·AISStream 한도 초과 시 해상 카드가 "표본 부족"으로 바뀔 뿐 비용은 늘지 않는다.

![[캡처 17] NCP Cost Explorer 서비스별 상세 — Server 115원/시간 × 3대(s2-g3a), 기본 블록 스토리지 0.16원/GB·시간, Public IP 5.6원/시간 (공인 IP 마스킹)](../evidence/infra/billing_20261207.png)

![[캡처 18] 크레딧 사용 내역 — Server 1,350원 · 블록 스토리지 20원 · Public IP 10원](../evidence/infra/billing_credit_20261207.png)

> **읽는 법**: 과금은 분 단위로 반영됐다(VM 3대 가동 합계 약 703분 × 115원/60분 ≈ 1,347원). 21:06~21:14 행은 재현성 검증(§3.2)의 첫 `apply` 분이다.

### 8.2 자원 정리

`go.sh down`으로 2026-12-07 01:08 `Destroy complete`. 1차 시도는 lb에 마운트된 10 GB 볼륨 반납이 거부돼 실패했고, 콘솔에서 lb를 정지한 뒤 재시도했다(§10). 상태 버킷(Object Storage)은 과제 종료 후 서브 계정 키와 함께 정리한다.

![[캡처 19] destroy 후 NCP 대시보드 — 서비스 이용 현황에 Server 없음(Object Storage는 상태 버킷)](../evidence/infra/ncp_dashboard_after_down_20261207.png)

---

## 9. 하이브리드 AI 오탐 제거 · 4대 분야 확장 (`T14`)

### 9.1 2-Tier 오탐 방어

규칙 필터는 "포격"·"유해"·"미사일" 같은 단어만 보고 70년 전 전사자 유해 발굴, 생활 기사까지 고위험으로 올리는 문제가 있었다.

1. **Tier 1 규칙 안전망(지연 0 ms)**: 역사·기념·생활 보도와 복합어 부분 매치(`불교전통`의 `교전`)를 사전 배제하고, 실제 발생지와 단순 언급지를 분리한다.
2. **Tier 2 무료 Gemini 배치 검증**: SDK 없이 `httpx`로 `gemini-3.5-flash-lite` 호출. DB 트랜잭션 밖 배치 호출, SHA-256 7일 캐시, 일일 예산 상한, 지명사전 역검증. 라이브 검증(2026-11-20)에서 응답 7,748ms, 유해 기사 제외·미사일 발사 기사 위험 분류를 확인했다.

![[캡처 20] NCP 배포본 관리자 AI 상태 — gemini-3.5-flash-lite 24시간 32/0, 쿨다운 없음, 규칙 대체 0 (모델 폴백 체인 4단)](../evidence/infra/admin_ai_20261207.png)

### 9.2 4대 위험 분야 · 글로벌 확장

- 전쟁·지정학 외 **사이버·금융 거시·보건** 사건을 최대 `HIGH`로 승격하고, API·화면에 위험 분야·판정 사유와 "정보 제공 전용 · 투자 추천 아님" 고지를 표시한다.
- WHO·CISA·연준·UN 공식 피드 4종을 추가해 **30개 출처(활성 27, 공식 11)**, `tinyproxy` allowlist에 1:1 반영.
- 글로벌 전략 지명사전 18곳(해상 초크포인트 6 + 분쟁 거점 12)과 한반도/글로벌 원클릭 전환.

### 9.3 오탐률 개선 실측

오프라인 벤치마크 16건(적대적·4대 분야) + 연합뉴스 실기사 83건 대조, AI 모드는 `MockTransport`로 재현(`evidence/t14_benchmark_after_t19.txt`, T19 규칙 보강 후 재측정).

| 비교 모드 | 오탐 트랩 지도 노출 (`map_eligible`) | 전체 오탐·오경보율 (지도 또는 비-INFO) | 실제 위기 지도 재현율 (위치 포함) | 4대 분야 비물리 지표 정확도 |
| :--- | :--- | :--- | :--- | :--- |
| **`pre_t14_baseline`** (T14 이전 기준선) | `4/6` (**`66.7%`**) | `5/6` (**`83.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_deterministic`** (T14 규칙 안전망, `LLM OFF`) | `0/6` (**`0.0%`**) | `2/6` (**`33.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_hybrid_gemini`** (T14 규칙 + Gemini AI 오버레이) | **`0/6` (`0.0%`)** | **`0/6` (`0.0%`)** | **`6/6` (`100.0%`)** | **`4/4` (`100.0%`)** |

실기사 83건 중 역사·생활·요약·위치 미상·비안보 78건을 규칙으로 걸러내고 실제 위기 5건만 지도에 남겼다. 검증 게이트 `scripts/verify_all.py`가 ruff·mypy·시크릿 스캔·pytest·오프라인 E2E 스모크를 한 명령으로 돌린다.

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ui_final/05_ai_dissent_review.png" alt="AI 이견 검토 화면" />
    <figcaption>[화면 3] 보수적 이견 정책 적용 화면 — 룰 HIGH vs AI 비위협 이견 시 알림 보류·검토 표시</figcaption>
  </figure>
  <figure>
    <img src="../evidence/ui_final/04b_correction_badge_real_db.png" alt="정정 보도 2분류 실데이터 화면" />
    <figcaption>[화면 4] 정정 보도 2분류 실데이터 적용 화면 — 정정 배지·알림 억제·마커 흐림 처리</figcaption>
  </figure>
</div>

---

## 10. 알려진 한계

- **Alertmanager 외부 수신자 없음**: 수신자가 placeholder(`127.0.0.1:5001`)뿐이라 Prometheus 알람은 `ALERTS`·Grafana에서만 보인다. 웹훅 시크릿·egress 결정이 필요해 범위 밖으로 남겼다(그림 8).
- **멀티 worker 메트릭 왜곡(배포 당일 발견)**: api가 `uvicorn --workers 2`인데 prometheus_client 멀티프로세스 모드가 없어, 스크레이프마다 다른 worker 카운터를 읽고 Prometheus가 이를 리셋으로 해석해 `rate`가 부풀었다(무부하에서도 web02 `unmatched` ≈ 42 rps, 실제 접근 로그는 분당 15건 안팎). k6·S1 판정은 클라이언트 측 값이라 영향이 없고, Prometheus 요청 그래프는 형태만 참고한다. 개선: 멀티프로세스 수집 또는 컨테이너당 worker 1.
- **지표 경로 라벨 버그(배포 당일 발견, 12-11 수정)**: FastAPI 하위 라우터의 상대 경로가 라벨로 기록돼 `/api/v1/incidents`는 `unmatched`, 지도 API는 `/incidents`로 집계됐고, 그래서 Grafana SLO p95 패널(`path="/api/v1/..."`)이 "No data"였다(캡처 9). 전체 경로로 고쳤다(§7 개선 ①). 같은 캡처의 `Map cache outcomes`에서 `error`(최대 0.58 req/s)는 Redis 읽기 예외 뒤 DB로 폴백한 건수다. fail-open이라 사용자 응답에는 영향이 없었지만(k6 실패 0 %), 당일 Redis 로그를 남기지 않아 원인은 확인하지 못했다(값 자체도 위 멀티 worker 왜곡으로 부풀었을 수 있음).
- **destroy 1차 실패**: lb에 마운트된 추가 볼륨을 NCP가 반납 거부 → 서버 정지 후 재시도(§8.2). `go.sh down`에 언마운트 단계 추가 필요.
- **장기 사건 분할 · 링커 편중**: 링커(2 h 창, 유사도 ≥ 0.55)가 보수적이라 하루짜리 사건이 나뉘거나, 지역 가중치(0.7) 때문에 무관 기사가 묶일 수 있다.
- **허브 좌표 중첩**: 세부 좌표가 없는 기사는 도시·초크포인트 허브로 매핑돼 1 km 셀 중첩 11곳, 사이버·정책 사건의 기관 소재지 매핑이 남아 있다(미검증 좌표는 `needs_review` 표시).
- **긴장도 지수 데이터 한계**: 군용 항공은 미·한 위주(북·중·러는 ADS-B 미노출), 지진은 24 h 피드만 있어 재생 불가, 실배포가 4시간 미만이라 7일 기준선이 쌓이지 않아 실서버 분포는 미측정.
- **등급 과대 판정(12-11 발견, `main` 수정)**: 일상 기상특보·무기 전시 보도가 CAUTION 이상으로 떠서, 피해 단서 없는 주의보와 발사·교전 단서 없는 전시 보도는 LOW(북한 관련은 CAUTION)로 조정했다(`tests/test_t31_*`). 해외 사건 상세 배지는 저장 등급(INFO)이라 글로벌 지도 등급과 다를 수 있다.
- **수집 출처 변경**: UN 피드 404, 미 국방부 RSS 도메인 이전(allowlist 밖 → 403). 장애 유형이 `other`로 잡히던 문제는 12-11에 `proxy_denied`로 수정 완료(§7 개선 ②).

![[캡처 21] 부하 없는 구간의 topk 경로별 rate — web02 `unmatched` 42.7 rps (실제 트래픽 아님)](../evidence/infra/prom_metric_distortion_topk_20261207.png)

---

## 11. 창의·상용화

### 11.1 문제 선택과 차별점

뉴스 앱은 **기사 단위**, 재난문자는 **발령 단위**다. WarAlarm은 **사건 단위**로 묶고 출처 수·검증 상태·정정 여부·센서 맥락을 한 화면에 보여 준다.

| 차별점 | 무엇이 다른가 | 화면 |
| :--- | :--- | :--- |
| GPS 교란 지수 | 공개 ADS-B 위치 정확도 저하 비율을 평시 7일 중앙값 대비 배율로 표시(자동 알림 없음) | 화면 5·8 |
| 사건 전후 센서 맥락 | 사건 상세에 발생 전후 군용기·GPS 저정밀 변화를 표로 제시 | `ui_final/06_*.png` |
| 해상 동향(커버리지 필터) | 수집이 없던 구간을 0으로 읽지 않고 "표본 부족"으로 표시 | 화면 8 |
| 정정 보도 2분류 | `경보 문자 정정`(사건은 실제 → 알림 유지)과 `정정 보도`(사건 부인 → 알림 억제·마커 흐림) 구분 | 화면 4 |
| AI 이견 정책 | 공식 출처 규칙 판정은 AI 단독으로 지우지 못하게 하고, CRITICAL이 아니면 발송 보류 후 사람 검토 | 화면 3 |
| 관리자 전용 진단 6탭 | 공개 화면은 중립 문구만, 실패·신선도·AI 상태는 `/admin`에 격리 | 캡처 10~12·20 |
| 한반도 긴장도 지수 v1 | 보도·군용 항공·GPS·해상·시장·지진 6개 지표의 7일 기준선 이탈을 순수 규칙으로 교차 확인해 0~4단계 표시(**예측·확률 아님**) | 화면 6 |
| 국가별 위험 순위 | 글로벌 범위 상위 10개국, 클릭 시 지도 이동 | 화면 7 |

**긴장도 지수 규칙**: 물리 센서 단독 급등은 최대 "주의", "경계" 이상은 **보도 급등 + 물리 센서 급등** 또는 **풍계리 인근 지진 플래그**가 있어야 한다. 기준선이 부족한 지표는 0으로 채우지 않고 "축적 중"으로 뺀다. 로컬 7일(169 h) 재생 결과 **정상 68.6 % · 관심 23.7 % · 주의 7.7 % · 경계/심각 0 %** 였고, 11-27 김정은 핵 발언·선박 공격 보도 구간에서 "주의"가 떴다.

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ui_final/01_dashboard_first_screen.png" alt="[화면 5] 공개 상황판 — 정밀도별 지도 마커·GPS 교란 지수·사건 목록" />
    <figcaption>[화면 5] 공개 상황판 — 정밀도별 지도 마커·GPS 교란 지수·사건 목록</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t28/card_korea.png" alt="[화면 6] 한반도 긴장도 지수 v1 카드 — 6개 지표·근거 보기·축적 중 구분" />
    <figcaption>[화면 6] 한반도 긴장도 지수 v1 카드 — 6개 지표·근거 보기·축적 중 구분</figcaption>
  </figure>
</div>
<div class="fig-grid-2">
  <figure>
    <img src="../evidence/t28b/01_global_country_ranking_chromium.png" alt="[화면 7] 글로벌 국가별 위험 순위 상위 10개국" />
    <figcaption>[화면 7] 글로벌 국가별 위험 순위 상위 10개국</figcaption>
  </figure>
  <figure>
    <img src="../evidence/ui_final/08_analysis_maritime.png" alt="[화면 8] 해상 동향 분석 — 커버리지 필터로 표본 부족 구간 분리" />
    <figcaption>[화면 8] 해상 동향 분석 — 커버리지 필터로 표본 부족 구간 분리</figcaption>
  </figure>
</div>

**한계**: 러·중·북 군용기는 ADS-B를 켜지 않아 지수에 잡히지 않으며(화면에도 고지), 룰·AI 모두 오분류할 수 있어 알림에 "검토 필요"와 출처 링크를 함께 준다.

### 11.2 비용 구조

월 약 267,600원(평시 사용자당 약 5,350원, 위기 약 535원), 실습 3.9시간 실청구 1,380원(크레딧 차감 0원). 상세는 §8.1.

### 11.3 정보 제공 전용 · 개인정보

종목·투자 추천을 하지 않는다. 계정·위치·행동 정보를 수집하지 않고 대시보드 필터는 브라우저 `localStorage`에만 저장한다. 알림 웹훅 주소는 화면에 노출하지 않는다.

### 11.4 규모가 커질 때 바뀌는 점과 위험

| 순서 | 병목 | 증상 | 대응 |
| :-: | :--- | :--- | :--- |
| 1 | **PostgreSQL 단일 노드** | 조회·수집 쓰기 경합, 연결 한도 | 읽기 복제본, 지도·피드 집계의 사전 계산, 커넥션 풀 조정, 관리형 DB 검토 |
| 2 | **워커 단일** | 수집 지연(SKIP LOCKED 덕에 수평 확장은 쉬움) | 워커 2대 이상(메모리·LLM 쿼터 한도 확인 후) |
| 3 | **외부 API 쿼터** | Gemini·AISStream·GFW 무료 한도 소진 → 규칙 폴백·표본 부족 | 유료 플랜, 호출 배치·캐시 강화 |
| 4 | **OSM 타일 정책** | 공용 타일 서버는 대량 사용 금지 정책 → 차단·403 | **자체 타일 서버 또는 유료 타일 제공자**(`WAR_ALARM_MAP_TILE_URL`로 교체 가능하게 설정화 완료) |

**법적 위험과 완화**

| 위험 | 내용 | 완화 |
| :--- | :--- | :--- |
| 뉴스 저작권 | 기사 본문 재게시 | 화면에는 **제목·요약·원문 링크**만 표시. 본문 전문은 AI 분류용 디스크 캐시(SHA-256 키, 만료 TTL)이며 화면에 노출하지 않는다 |
| 오탐 알림 책임 | 잘못된 경보 전파 | 룰 + AI 이중 검증, AI 이견 시 발송 보류, 정정 감지, "정보 제공 전용" 고지, 출처 링크 |
| 개인정보 | 수집·저장 | 계정·위치 미수집 원칙(§11.3), 공개 출처 데이터만 저장(OPERATIONS §6.2 위험 수용 근거) |
| 외부 API 약관 | 무료 키·재배포 | `THIRD_PARTY.md`에 약관 출처 등재, 키는 서버 측 `SecretStr` |

---

## 12. AI 활용

### 12.1 역할 분담 · 사전 지침 · "지킬 것" 준수 ([`ai-log.md`](../ai-log.md) §0)

- **역할 분담**: 설계·리뷰 세션(지시서 `tasks/T04~T30` 작성·교차 리뷰) / 개발 세션(구현·로컬 테스트, NCP 접속·`apply` 금지) / 사람(승인·병합·push·키 입력·실배포·측정).
- **지시서 양식**: `목적 → 절대 하지 말 것 → Step → 통과 게이트 → 완료 보고`로 고정하고 [`wiki/SESSION_HANDOFF.md`](../wiki/SESSION_HANDOFF.md)로 맥락을 넘겼다.

| 규칙 | 실제 운영 및 사실 확인 |
| :--- | :--- |
| API 키·비밀번호·tfvars 비입력 | **준수.** NCP 키·env는 저장소 밖 `~/.waralarm/`에 본인만 입력. 스크립트는 값을 출력하지 않고(`push_env.sh --check-only`는 키 이름만), 증빙은 `mask()`로 IP·`ncp_iam_`·홈 경로를 가렸다. |
| 자동 실행·자동 승인 끄기 | **부분 준수.** 개발 세션은 파일 편집과 로컬 테스트 실행을 자동 승인으로 두고, **커밋·push·중요 결정만 사람에게 확인받도록** 운영했다. 보완 통제: ① NCP 접속·`apply/destroy` 지시서 금지(사람 직접 실행), ② main 병합 전 diff·게이트·설계 세션 교차 리뷰, ③ push·태그 사람 직접 실행. |
| 결과물 직접 확인·설명 | **준수.** §12.2 검증 도구 + §12.3 오류 사례 23건으로 근거를 남겼다. |

### 12.2 결과 확인 방법

| 방법 | 무엇을 확인하나 | 증거 |
| :--- | :--- | :--- |
| `verify_all.py` | ruff·mypy·시크릿 스캔·pytest·E2E 스모크(+선택 UI 점검)를 한 명령으로 | `scripts/output/verification_summary.md` |
| PostgreSQL 포함 pytest | SQLite로는 안 보이는 PG 동작(PG 연결 실패 시 skip 대신 실패) | `1,077 passed, 26 skipped`(브라우저 미설치 skip) |
| 교차 브라우저 점검 | Chromium·WebKit에서 잘림·콘솔 오류·외부 요청 | `evidence/ui_final/13_crossbrowser_table.txt` |
| **사람의 브라우저 확인** | 실제 화면·타일·모바일 확인(스크린샷 직접 확인) | `evidence/ui_final/` |
| 탐침 스크립트 | 동작 가설을 직접 검증: `verify_state_lock.sh`(원격 상태 잠금), `evidence_admin_lockdown.sh`, `ui_crossbrowser_check.py`(수정 전 코드에서 8/12로 실패해 점검 자체가 버그를 잡음을 확인) | `evidence/infra/`, `evidence/ui_t21/` |
| 이중 검증 | 같은 결과를 두 방법으로: 일반 clone 사본에서 gitleaks 재실행, dry-run 전후 비교(`evidence/t24/`) | ai-log 사례 3·17 |

AI 스크립트의 `PASS` 출력만으로는 완료로 보지 않고, 실제 HTTP 응답·dry-run 전후 비교·브라우저 스크린샷으로 교차 확인했다.

### 12.3 AI가 틀린 사례 (대표 3건, 전체 23건은 [`ai-log.md`](../ai-log.md))

| 사례 | AI가 틀린 것 | 어떻게 발견했나 | 조치·재발 방지 |
| :--- | :--- | :--- | :--- |
| [사례 3](../ai-log.md) | CI의 Checkov 입력 키 오타(`external_checks_dirs`)로 **커스텀 보안 정책 4종이 무음 스킵**, gitleaks를 이력 전체에 사전 실행하지 않아 push 후 CI 실패 | 첫 push 후 GitHub Actions 실패(Run `43413048729`)와 정책 실행 수 확인 | 입력 키 수정, 이력 전체 사전 스캔 절차화, 오탐 5건만 fingerprint 등록 |
| [사례 14](../ai-log.md) | 보안 헤더 `Referrer-Policy: no-referrer`가 **OSM 타일 정책 위반**(403)을 일으킴. 처음엔 "브라우저별 CSS 차이"로 **오진단**했다가 철회 | 크롬 강력 새로고침에서만 재현, 사파리는 캐시 덕에 정상 | `strict-origin-when-cross-origin`으로 조정, 타일 URL 설정화, 교차 브라우저 점검 도입 |
| [사례 17](../ai-log.md) | 정정 연결이 "같은 지역 + 유형"만 보고 무관한 사건 9건에 정정 배지를 붙임. **원인도 처음엔 정규식 탓으로 오진**(실제 원인은 대상 선택·후속 보도 오분류) | `recheck-corrections` dry-run 전후 비교와 `incident_sources` 연결 로그 | 정규식·대상 연결 모두 수정, 회귀 테스트 13건, 실DB 잔여 표시는 사람이 결정 |

그 밖에 `.tflock` 잔존 후 `force-unlock` 복구(사례 15~16), DB 사용자명 불일치(사례 19), 태그 미재발행으로 설정 누락 위험(사례 20) 등 실배포 직전에 잡은 사례가 있다.

---

## 13. 회고

| 구분 | 내용 |
| :--- | :--- |
| **잘한 점** | 배포 당일 명령 30여 개를 `go.sh` 8단계로 묶고 시각·로그를 자동 기록해, 배포 → 부하·페일오버·백업 측정 → S1/S4 → destroy를 약 4시간(실청구 1,380원)에 끝냈다. 페일오버를 비캐시 경로로 재도록 설계해 캐시가 장애를 가리지 않았고, egress default-deny가 미 국방부 피드의 미허가 리다이렉트를 실제로 막아 설계대로 동작함을 확인했다. |
| **아쉬운 점** | preflight가 `ADMIN_SSH_CIDR` 예시값을 못 잡아 배포 중 SSH가 잠겼고 콘솔로 복구했다(12-11 수정). VM이 설계(`c2-g3`)와 다른 `s2-g3a`로 생성된 것도 plan에 이미 나와 있었는데 배포 후 콘솔에서야 알았다. Alertmanager 수신자·워커 정지 알람은 구현하지 못했고, 운영 시간이 짧아 월 가용성은 재지 못했다. |
| **AI와 일하며** | 설계 세션(지시서·리뷰)·개발 세션(구현·테스트)·사람(승인·배포·키 입력)으로 역할을 나누고 통과 게이트를 둔 것이 효과가 컸다. 그래도 AI가 틀린 경우가 23건 있었고(CI 입력 키 오타로 정책이 조용히 스킵된 사례 등), 시연 영상 마스킹에서도 AI가 브라우저 상태 표시줄의 공인 IP를 처음에 놓쳐 OCR 재검사로 잡았다. 결과는 출력 메시지가 아니라 실제 응답·화면으로 확인해야 한다. |
| **다음에 바꿀 점** | ① 메트릭은 처음부터 멀티프로세스 수집(또는 컨테이너당 worker 1) ② preflight에 plan의 VM 스펙과 설계값 대조 추가(`ADMIN_SSH_CIDR` 대조는 반영) ③ `go.sh down`에 볼륨 언마운트 단계 ④ DB 읽기 복제본으로 DB SPOF 완화 |
| **실측 후 놀란 점** | L1 5초 캐시만으로 지도 요청의 99 %가 끝나 p95가 191 → 44 ms로 줄었고 Redis까지 간 요청은 14건뿐이었다(Prometheus 기준 8건). 페일오버 안정화는 목표 30 s보다 훨씬 짧은 1.2 s였다. 반대로 Prometheus에는 부하가 없는데도 42 rps가 찍혀, 지표도 검증 대상이라는 걸 알았다. |


---

<div style="page-break-before: always"></div>

## 부록

### A.1 Checkov 스킵 7건 상세 사유

| 규칙 | 건수 | 사유 | 수용 근거 |
| :--- | :-: | :--- | :--- |
| `CKV_NCP_22` | 1 | 사설 라우트 테이블 연결 오탐: `ncloud_route_table.private`이 IGW/NAT 경로를 의도적으로 두지 않아 직접 인터넷 아웃바운드를 막는다 | 보안 설계의 일부(오탐) |
| `CKV_NCP_23` | 1 | 공인 IP 1개는 `vm-lb-mon`(엣지 리버스 프록시)에만 의도적으로 할당. web01/web02는 공인 IP 없음 | 커스텀 정책 `CKV_NCP_WARALARM_3`이 단일 바인딩을 강제 |
| `CKV_NCP_25` | 1 | 엣지 ACG의 80/443 인바운드는 TLS 리다이렉트·HTTPS 수신용이며 SSH 22는 `admin_ssh_cidr`로 제한 | 공개 서비스에 필수 |
| `CKV_NCP_3` | 1 | lb의 아웃바운드 80/443 `0.0.0.0/0`은 tinyproxy allowlist 컨테이너가 동적 CDN IP로 나가기 위해 필요. 내부 네트워크와 호스트 apt는 tinyproxy를 우회할 수 없음 | allowlist가 실제 통제 |
| `CKV_NCP_6` | 3 | NCP `createServerInstances`는 `is_encrypted_base_block_storage_volume`을 RHV 이미지에서만 지원. KVM(g3/CB1)에서 설정하면 생성 실패 | **위험 수용**(N1-a: 공개 출처 수집 데이터만 저장, 백업 `.enc`는 별도 암호화), OPERATIONS §6.2 |

### A.2 문서 일관성 점검 (2026-12-04, 12-11 갱신)

REPORT·README·`wiki/`·`scenarios/`·코드의 숫자와 정책을 대조해, 불일치였다가 해소한 항목만 적는다.

| 항목 | 불일치 내용 | 조치 |
| :--- | :--- | :--- |
| 출처 수 | README 구버전 "10개" | "30개(활성 27)"로 정정 |
| 알람 전달 경로 | 구성도에 Prometheus → 외부 알람 화살표, 실제 수신자 없음 | 화살표 제거, 그림 8·§10에 명시 |
| 5432 허용 출발지 | "web01만" 표기, 실제는 web01·web02 자신 | §2.4 문구 정정 |
| 테스트 통과 수 | 835(rc2) → 917(`c0de9db`) → 1,077(12-11 재실행) | 표지·README·§4.3 갱신 |
| VM 스펙 | 설계 `c2-g3`, 실배포 `s2-g3a` | §1.4·§2.1·§8.1 실배포 기준으로 갱신 |
