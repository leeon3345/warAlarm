# WarAlarm NCP 3-VM 운영 아키텍처 전환 및 보안·고가용성 검증 리포트 (초안/뼈대)

> [!NOTE]
> 본 문서는 3단계까지 구현·정적 검증이 완료된 아키텍처·IaC·앱·CI 내용을 기반으로 작성된 **리포트 초안(뼈대)** 입니다.  
> 실제 NCP 클라우드 배포(`terraform apply`), `k6` 정량 성능 측정, 장애 페일오버/백업 복구 RPO·RTO 실측, 시나리오 S1·S4 재현, 실제 과금 내역은 **4~5단계 수행 후 `[실측 대기]` 표시 영역에 실측값 및 캡처를 기입**하여 최종본(`docs/REPORT.pdf`)을 완성합니다.

---

## 1. 시스템 개요 및 전환 배경

- **시스템 목적**: 이미 보도된 한반도·동북아 및 글로벌 안보·위기 OSINT(RSS/공식 보도자료)를 주기 수집·중복 제거·규칙/AI 이중 검증·위치 좌표화하여 상황판 웹 지도(`Leaflet 1.9.4` + `OpenStreetMap`)와 알림 채널(Telegram/Discord/Slack/Heartbeat)로 전달하는 위기 정보 수집·알림 시스템 (`war-alarm`). 사건을 사전에 예측하는 조기경보 모델이 아니라 공개 사실 기반 등급 분류·정리 서비스다.
- **전환 방향**: 기존 단일 VM(`deploy/docker-compose.yml`, OCI 1-VM) 구조에서 **NCP VPC 3-VM(`g3` KVM + `CB1` 총 100 GB)** 분리 아키텍처로 확장하여 다음 목표를 달성하도록 설계함.
  1. **네트워크 격리**: Public Subnet(`10.30.1.0/24`)의 `vm-lb-mon`에만 공인 IP 1개를 부여하고, Private Subnet(`10.30.2.0/24`)의 `vm-web01`·`vm-web02-data`는 IGW/NAT 없이 직접 인터넷 아웃바운드를 차단(`tinyproxy` 도메인 Allowlist 경유).
  2. **API 가용성 및 캐싱**: `Nginx` L7 `least_conn` 로드밸런싱(`10.30.2.11:8000`, `10.30.2.12:8000`) + L1 `proxy_cache`(5초) + `Redis 7.4` L2 캐시(30초, `0.5s` 타임아웃 Fail-Open).
  3. **암호화 오프사이트 백업·복구**: PostgreSQL 16 논리 덤프 + HKDF/AES-256-GCM 암호화(`.enc`) → Paramiko SFTP Chroot 전송 → `systemd` 타이머 기반 무결성·보존 아카이브 및 격리 컨테이너 스테이징 복원.
  4. **정보 제공 전용 4대 위험 분야 확대 (`T14`)**: 종목·투자 추천을 일절 배제하고 **전쟁·지정학 / 금융·거시 / 사이버·해킹 / 질병·보건** 4대 분야의 한반도 및 글로벌 위험 신호만 구조화·시각화함.

### 1.1 서비스 타깃 정의 · 설계 우선순위(1순위 가용성, 2순위 성능·확장) 및 트레이드오프 분석

- **고객·타깃 및 제공 범위**: 한반도 지정학·공급망·사이버·보건 리스크를 실시간으로 추적해야 하는 **일반 사용자·금융/물류 실무자 및 공공기관 관제 담당자**를 타깃으로 하며, 매수/매도 의견이나 종목 추천, 전쟁·사건 발발 확률 예측 없이 **이미 보도·발표된 사실 기반 정보·출처 프로비넌스·영향 분야(섹터) 메타데이터만 제공**하는 **순수 정보 제공 전용** 서비스입니다.
- **설계 우선순위 선정 근거**: 위기·재난·안보 정보 전달 서비스는 돌발 사건 보도 시 **서비스가 멈추거나 알림·상황판이 중단되면 상황 파악 지연이 직결**되므로 **1순위로 가용성**(Availability)을, 경보 보도 직후 동시 접속 트래픽과 피드 수집량이 몰릴 때 **응답 지연을 억제하고 API·DB 병목을 차단하기 위해 2순위로 성능·확장성**(Performance & Scalability)을 결정했습니다.

| 순위 | 우선순위 축 | 설계의 중심 (구현 반영) | 주요 측정 지표 |
| :--- | :--- | :--- | :--- |
| **1순위** | **가용성 (Availability)** | `Nginx` `least_conn` 이중 업스트림(`web01`, `web02-data`) + `proxy_next_upstream` 자동 페일오버 + `proxy_cache_use_stale updating`, `Redis` L2(`0.5s` 타임아웃 Fail-Open), **Gemini AI 장애·쿼터 초과 시 결정론적 규칙 엔진으로 무중단 Fail-Open**, 일일 HKDF/AES-256-GCM 암호화 SFTP 오프사이트 백업 및 격리 복원 드릴 | 가용성(%), 단일 서버 장애 시 무중단 전환 여부(`zero_downtime_transition`) 및 안정화 RTO, 백업 복원 RPO·RTO, 워커 스테이지 Heartbeat 정상률 |
| **2순위** | **성능·확장 (Performance & Scalability)** | `Nginx` L1 5s 마이크로 캐시 + `Redis` L2 30s 지도 응답 캐시, PostgreSQL partial index·커서 페이지네이션, `worker`의 **3-Pass 비차단 AI 파이프라인**(DB 트랜잭션 외부 HTTP 배치 호출), **SHA-256 7일 AI 로컬 캐시 + 결정론적 사전 스킵**(무료 티어 일일 요청 예산 보호) | `RPS`, `/api/v1/map/incidents` `p95`·`p99` 지연, HTTP 오류율, L1/L2 캐시 히트율, AI 캐시 히트율·배치 지연 |

- **우선순위 간 트레이드오프 (무엇을 얻고 무엇을 양보했는가)**:

| 트레이드오프 항목 | 선택한 방향 (얻은 것) | 양보한 것 (제약·완화책) |
| :--- | :--- | :--- |
| **즉시 일관성 vs 가용성·성능 (L1/L2 캐시)** | Nginx L1(`5s`) + Redis L2(`30s`) + `proxy_cache_use_stale updating`으로 급격한 읽기 부하·일시 장애에서도 상황판 지도 가용성과 낮은 `p95` 지연을 확보함. | 지도 마커 갱신에 **최대 5~30초의 최종 일관성(Eventual Consistency) 지연**이 발생함. 반대로 `/api/v1/incidents`·`/health/ready`는 비캐시 경로로 유지해 최신 사건 감사·장애 감지가 마스킹되지 않도록 분리함. |
| **상용 유료 LLM·로컬 GPU vs 무료 API·규칙 하이브리드** | 노트북/소형 VM(`c2-g3`, `s2-g3`) 상시 추론 비용 없이 **Google Gemini 무료 티어(`gemini-3.5-flash-lite`) + 결정론적 규칙 엔진**만으로 0원 추가 비용과 Fail-Open 가용성을 동시에 달성함. | 프로세스·호스트 단위 무료 일일 한도(`llm_daily_max_requests`) 제약이 있어, 일일 한도 초과 시 추가 기사는 즉시 규칙 엔진으로 폴백됨(사전 하드 스킵 + 7일 디스크 캐시 + 배치 호출로 RPM/RPD 소모를 최소화). |
| **개방형 직접 아웃바운드 vs 사설망 `tinyproxy` Allowlist** | `vm-web02-data`에 공인 IP·IGW·NAT를 두지 않고 `vm-lb-mon:8888` (`FilterDefaultDeny Yes` + IMDS `169.254.0.0/16` DROP)을 경유시켜 SSRF·키 유출 아웃바운드 표면을 차단함. | 신규 피드나 외부 API(`generativelanguage.googleapis.com` 등) 추가 시 `tinyproxy/allowlist.txt`를 1:1 동기화해야 하는 운영 절차가 추가되며, `tests/test_t14_4_global_feeds_and_coordinates.py`로 불일치를 자동 차단함. |
| **네트워크·비용 제약 vs 다중 리전·클러스터 DB** | 단일 리전 3-VM(`100 GB` `CB1` 상한) 내 웹/API 이중화 + 암호화 SFTP 오프사이트 백업으로 학내·예산 범위 내에서 가용성을 극대화함. | PostgreSQL 자체는 `vm-web02-data` 단일 인스턴스이므로 DB 노드 완전 소실 시 무중단이 아닌 SFTP 백업 복원(RPO/RTO)에 의존함(`§6.2` 격리 복구 드릴로 완화). |

### 1.2 문제와 사용자 · 요구사항 연결 (① 기획·요구사항)

**문제 정의**: 국경·해상·사이버·보건 위기 신호는 여러 언론·공식 피드에 흩어져 있고, 같은 사건이 시간차를 두고 여러 번 보도되며, 재난문자·경보 자체가 오발송되기도 한다(2026-11-24 울릉도 경계경보 사례). 당직자는 "지금 확인해야 할 사건이 무엇이고, 이미 정정된 것은 무엇인지"를 빠르게 판별해야 한다. 기존 뉴스 앱은 기사 단위이고 재난문자는 발령 단위라서 **사건 단위로 묶고, 출처를 공개하며, 정정 여부까지 보여 주는 화면**이 비어 있다.

| 구분 | 사용자 | 상황 | 핵심 요구 |
| :--- | :--- | :--- | :--- |
| **1차 고객** | 지자체·기관 상황실 당직자, 안보·재난 담당 운영자 | 야간·돌발 상황에서 수 분 안에 사건의 진위와 규모를 파악 | R1 중단 없는 상황판, R2 최신성(수집 지연 가시화), R3 출처·신뢰도·정정 표시, R4 오탐 알림 억제, R5 운영자 전용 설정(알림 채널·관리 화면) |
| **2차 고객** | 일반 관심 사용자, 금융·물류 실무자 | 평시 동향 확인, 위기 시 접속 폭증 | R6 모바일 포함 즉시 로딩, R7 쉬운 한국어 용어, R8 정보 제공 전용(투자 권유 없음) |

**요구사항 → 기능·인프라·보안 연결**

| 요구 | 기능 요구사항 | 인프라 요구사항 | 보안 요구사항 | 관련 절 |
| :--- | :--- | :--- | :--- | :--- |
| R1 중단 없음 | 사건 피드·지도는 DB·캐시가 있으면 계속 응답, AI 장애 시 규칙 엔진 Fail-Open | API 2대 + nginx `least_conn`/`next_upstream`, Redis fail-open, 6시간 백업 | 단일 실패점 공개(§2.5) | §2, §6 |
| R2 최신성 | 출처별 마지막 성공 시각, 관리자 신선도 표 | 워커·오케스트레이터 + Prometheus | 관리 표면 인증(R5) | §1.3, §2.4 |
| R3 출처·정정 | 사건 묶음, 센서 맥락, 정정 2분류(경보 문자 정정/정정 보도) | PostgreSQL 단일 노드 + 마이그레이션 | 입력 정제(HTML 제거), CSP | §11 |
| R4 오탐 억제 | 룰 + AI 이중 검증, AI 이견 시 발송 보류 | 외부 LLM은 `tinyproxy` 경유 | API 키 `SecretStr`, 로그 마스킹 | §9, §12 |
| R5 운영자 전용 | `/admin`, 알림 설정 PUT | nginx 관리자 CIDR allowlist, 레이트 리밋 | HTTP Basic fail-closed(503), `/docs` 비활성 | §4.1 |
| R6~R7 접근성 | 모바일 레이아웃, 한국어 용어 | CDN 없이 자체 호스팅 정적 파일 | Leaflet 자체 호스팅(공급망 축소) | §11 |
| R8 정보 제공 전용 | 투자·종목 추천 없음 고지 | — | 개인정보 미수집 | §11.3 |

### 1.3 SLI / SLO — 우선순위의 수치 목표 (① 우선순위와 수치 목표)

1순위 가용성과 2순위 성능을 §1.1에서 골랐으므로, 두 축을 **측정 가능한 목표**로 바꾼다. 목표값은 설계 목표이고(과제 요구가 아니라 우리가 정한 값), 결과 칸은 실측 당일에 채운다. RPO/RTO는 [`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md) §3과 같은 값이다.

| # | SLI | SLO(목표) | 측정 방법 | 우선순위 축 | 결과 |
| :-: | :--- | :--- | :--- | :--- | :--- |
| 1 | API 가용성(월): `/health/ready` 200 비율 | **≥ 99.5 %**(월 약 3.6시간 이내 중단) | Prometheus `up{job="waralarm-api"}` 평균(양 인스턴스 모두 down일 때만 중단) + 외부 스모크 | 1 가용성 | `[실측 대기]` |
| 2 | `/api/v1/incidents` p95 지연 | **≤ 300 ms**(`cache_on`, 평시 부하) | k6 `http_req_duration{p(95)}` | 2 성능 | `[실측 대기]` |
| 3 | `/api/v1/map/incidents` p95 지연 | **≤ 150 ms**(L1/L2 캐시 적중 포함) | k6, Prometheus | 2 성능 | `[실측 대기]` |
| 4 | 오류율(5xx, 429 제외) | **< 1 %** | k6 `http_req_failed`, Prometheus `war_alarm_http_requests_total` | 1·2 | `[실측 대기]` |
| 5 | 수집 신선도: 출처별 마지막 성공 경과 | **≥ 90 % 출처가 ≤ 2 × `poll_interval`**(FRESH), 어떤 출처도 > 5 × 로 DOWN이 30분 넘게 지속되지 않음 | `source_state`, 관리자 신선도 표(OPERATIONS 지표 1) | 1 가용성 | 로컬: 27/27 FRESH(2026-11-27 관리자 콘솔 캡처), 클라우드 `[실측 대기]` |
| 6 | 경보 발송 지연(**관측 지표, SLO 아님**) | 정상 범위 < 5 s(OPERATIONS 지표 7) | `alert_deliveries` | — | `[실측 대기]` |
| 7 | 장애 시 무중단 전환(`vm-web01` 정지) | 장애 구간 실패 요청 **0건**, 안정화 **≤ 30 s** | `run_ncp_benchmark.sh failover` | 1 가용성 | `[실측 대기]` |
| 8 | **RPO** | **≤ 6시간**(백업 주기 6시간) | `.meta.json` 시각, 복원 드릴 | 1 가용성 | `[실측 대기]` |
| 9 | **RTO** | **≤ 30분**(VM 손실 후 복구) | 복구 드릴 소요 시간 | 1 가용성 | `[실측 대기]` |

**목표와 트레이드오프의 연결**: ①②의 가용성·지연 목표는 §1.1 표의 "L1/L2 캐시로 최종 일관성 5~30초를 양보" 선택으로 달성하고, ⑤는 "무료 LLM 한도 초과 시 규칙 엔진으로 폴백"을 양보한 대가로 수집 지연이 AI 때문에 늘지 않게 한다. ⑧⑨는 "DB를 다중 리전·클러스터로 두지 않는 대신 오프사이트 백업에 의존"한 선택의 상한이다.

### 1.4 규모 가정과 산정 근거 (① 규모 가정)

산출에 쓴 SQL과 출력은 [`evidence/sizing/sizing_queries.sql`](../evidence/sizing/sizing_queries.sql), [`evidence/sizing/sizing_output_20261127.txt`](../evidence/sizing/sizing_output_20261127.txt)에 있다(로컬 PostgreSQL 16, 2026-11-27 12:55 KST, 읽기 전용).

**(1) 요청량 — 가정 + 산식**

| 항목 | 값 | 근거 |
| :--- | :--- | :--- |
| 평시 동시 사용자 N | **50명(가정)** | 소규모 상황실·관심 사용자 수십 명이 탭을 열어 둔다고 가정 |
| 위기 시 | **500명(10배, 가정)** | 경보 직후 언론·SNS 유입으로 한 자릿수 배 ~ 10배를 상한으로 설정 |
| 열린 대시보드 1개의 폴링 | **0.3 req/s** | `dashboard.js`: 15초마다 3회(`/api/v1/status`, `/sources`, `/alerts/status`) = 0.2 req/s, 대시보드 템플릿: 30초마다 3회(신호, 신호 이력, 지도 마커) = 0.1 req/s (코드: `src/war_alarm/web/static/js/dashboard.js` 4·193행, `templates/dashboard.html` 5466~5472행) |
| 평시 / 위기 초당 요청 | 50 × 0.3 = **15 req/s** / 500 × 0.3 = **150 req/s** | 산식: 사용자 수 × 폴링 req/s. 최초 로딩(SSR + 정적 파일)은 브라우저 캐시·`/static` 재검증(ETag) 때문에 합계에서 제외 |
| 캐시 적중 후 DB 도달 | 지도 마커는 L1 5초 캐시로 대부분 DB에 닿지 않음 → 위기 시 DB 도달은 150 req/s의 절반 이하로 **가정**(실측 대기) | k6 `cache_on` vs `baseline` 비교로 검증 |

**(2) 수집량 — 설정값 vs 로컬 실측**

| 항목 | 값 | 출처 |
| :--- | :--- | :--- |
| 활성 출처 / 전체 | **27 / 30**(공식 11) | `sources` (Q1) |
| 평균 폴링 주기 | **302초** | `sources.poll_interval_seconds` (Q2) |
| 설정상 일일 수집 시도 | Σ 86,400 ÷ 주기 = **8,688회/일** | Q2 |
| 로컬 실측 일일 `collection_runs` | 220 ~ 3,502회/일 (최대 3,502 = 설정값의 40 %) | Q4 |
| 로컬 실측 일일 신규 `source_records` | 안정 4일(11-23~26) 평균 **1,186건/일**, 최대 1,342 | Q3 |

해석: 로컬 수치가 설정값보다 낮은 것은 **개발용 노트북에서 워커가 상시 가동되지 않았기 때문**이다(11-18~22는 26~402건). 클라우드 상시 가동 시 `collection_runs`는 설정값(8,688회/일)에 가까워지지만, 신규 레코드는 **출처가 새 기사를 내는 속도**가 결정하므로 1,200건/일 부근이라고 본다(`[실측 대기]`로 재확인).

**(3) 저장량 — 실제 크기에서 외삽**

| 항목 | 값 | 산식 |
| :--- | :--- | :--- |
| DB 총 크기 | 49,503,255 B (47 MB), 관측 9.55일 | Q5, Q7 |
| 레코드당 크기 | `source_records` 27.3 MB ÷ 6,194건 ≈ 4.4 KB, 평가·연결 포함 ≈ **5.4 KB/건** | Q6, Q8 |
| 사건당 / 수집 실행당 | 사건 616 B(`incidents`), 실행 223 B(`collection_runs`) | Q6, Q8 |
| 일일 증가량(정상 상태) | 1,186건 × 5.4 KB + 사건 514건 × 0.62 KB + 8,688회 × 0.22 KB + 텔레메트리 ≈ **8.8 MB/일** | 위 값의 합 |
| 30일 / 1년 추정 | **≈ 265 MB / ≈ 3.2 GB** | 8.8 MB × 30, × 365 |
| 위기 3배 가정(레코드 수 3배) | 1년 ≈ 9.7 GB | 보수적 상한 |

참고: DB 데이터를 지우는 정책은 없다(백업만 14일/최소 5개 보관). 1년 3.2 GB는 `vm-web02-data` 루트 40 GB의 **약 8% 규모**며, 위기 가정 상한 9.7 GB도 **약 24% 수준**이다.

**(4) VM 스펙 적정성 결론**

| VM | 컨테이너 메모리 한도 합 | VM 메모리 | 판단 |
| :--- | :--- | :--- | :--- |
| `vm-web02-data` (2 vCPU / **8 GB**) | PostgreSQL 2,048 + api 1,200 + worker 768 + orchestrator 1,024 + node_exporter 128 = **5,168 MB**(+ `migrate` 512 MB 일시) | 8,192 MB | 약 63 % — OS·페이지 캐시 여유 확보, **적정** |
| `vm-web01` (2 vCPU / **4 GB**) | Redis 640 + api 1,200 + node_exporter 128 = **1,968 MB** | 4,096 MB | 약 48 %, **적정**(Redis `maxmemory 512mb`) |
| `vm-lb-mon` (2 vCPU / **4 GB**) | nginx 256 + tinyproxy 128 + node_exporter 128 + Prometheus 512 + Alertmanager 128 + Grafana 384 = **1,536 MB** | 4,096 MB | 약 38 %, **적정** |

CPU는 위기 150 req/s에서 API 4 워커(인스턴스당 `--workers 2`)가 나눠 받는다. 워커당 처리량은 **측정 전 가정**이므로 k6 실측으로 확정한다(`[실측 대기]`). 디스크는 CB1 합계 100 GB 상한(루트 30+20+40, 백업 볼륨 10) 안에서 DB 1년 증가량이 문제가 되지 않는다. 결론: **현 스펙(2 vCPU/4 GB × 2, 2 vCPU/8 GB × 1, 디스크 100 GB 상한)은 평시·위기 가정 모두에서 메모리·디스크는 충분**하고, 병목 후보는 CPU와 PostgreSQL 단일 노드이다(§11.4).


---

## 2. 3-VM 네트워크 · 호스트 · 스토리지 아키텍처

### 2.1 호스트 · 스토리지 표

| 호스트 | 고정 사설 IP | 서브넷 / 공인 IP | VM 스펙 (`KVM`) | 스토리지 (`CB1` 총 100 GB) | 주요 역할 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `vm-lb-mon` | `10.30.1.10` | Public (`10.30.1.0/24`), 공인 IP 1개 | `c2-g3` (`2 vCPU / 4 GB`) | 루트 `/` `30 GB` + 추가 볼륨 `10 GB` (`/var/backups/waralarm_jail/incoming`) | Nginx(TLS 종단/L7 LB/L1 캐시), Tinyproxy(`:8888`), Prometheus/Alertmanager/Grafana(`127.0.0.1`, 대시보드 프로비저닝 `waralarm-ops`), `node_exporter`, SFTP Chroot/아카이브 |
| `vm-web01` | `10.30.2.11` | Private (`10.30.2.0/24`), 없음 | `c2-g3` (`2 vCPU / 4 GB`) | 루트 `/` `20 GB` | FastAPI `api #1`(`:8000`), Redis 7.4(`:6379`), `node_exporter`(`:9100`) |
| `vm-web02-data` | `10.30.2.12` | Private (`10.30.2.0/24`), 없음 | `s2-g3` (`2 vCPU / 8 GB`) | 루트 `/` `40 GB` | 1회성 `migrate`, PostgreSQL 16(`:5432`), FastAPI `api #2`(`:8000`), `worker`(수집·정규화·분류 모듈 포함), `orchestrator`, `node_exporter`(`:9100`) |

### 2.2 아키텍처 구성도

> 도식에는 **`deploy/ncp/*/docker-compose.yml`과 `terraform/main.tf`에 실제로 있는 구성요소만** 그렸다. 없는 것(관리형 DB, Kubernetes, 별도 collector 컨테이너 등)은 그리지 않았다.

```mermaid
flowchart TB
  user["사용자 브라우저"]
  admin["운영자 PC / k6 PC<br/>admin_ssh_cidr /32"]
  ext["외부 출처<br/>RSS·공식 피드, Gemini, AISStream, GFW, ADS-B 등"]
  osm["OSM 지도 타일<br/>(브라우저가 직접 요청)"]
  subgraph vpc["NCP VPC 10.30.0.0/16 · 단일 리전"]
    subgraph pub["Public Subnet 10.30.1.0/24 · NACL/ACG · 공인 IP 1개"]
      subgraph lb["vm-lb-mon 10.30.1.10 · c2-g3 2vCPU/4GB"]
        nginx["nginx 1.27<br/>TLS 종단 · L7 LB least_conn · L1 proxy_cache 5s<br/>limit_req 10r/s · 관리자 allowlist"]
        tiny["tinyproxy :8888<br/>도메인 Allowlist · FilterDefaultDeny"]
        mon["Prometheus · Alertmanager · Grafana<br/>127.0.0.1 바인딩 · waralarm-ops 프로비저닝<br/>Alertmanager 수신자는 placeholder (외부 전달 없음)"]
        sftp["SFTP Chroot (incoming 10GB CB1)<br/>waralarm-archive 타이머"]
      end
    end
    subgraph prv["Private Subnet 10.30.2.0/24 · IGW/NAT 없음"]
      subgraph w1["vm-web01 10.30.2.11 · c2-g3 2vCPU/4GB"]
        api1["FastAPI api #1 :8000"]
        redis["Redis 7.4 :6379<br/>L2 캐시 30s · fail-open 0.5s"]
      end
      subgraph w2["vm-web02-data 10.30.2.12 · s2-g3 2vCPU/8GB"]
        api2["FastAPI api #2 :8000"]
        pg[("PostgreSQL 16 :5432")]
        mig["migrate (일회성)"]
        wk["worker<br/>수집·정규화·분류·링커"]
        orch["orchestrator<br/>백업·드릴·알림 발송"]
      end
    end
  end
  user -- "443/80" --> nginx
  admin -- "SSH 22 (bastion)" --> lb
  admin -. "HTTPS /admin 허용" .-> nginx
  user -. "타일 요청" .-> osm
  nginx -- ":8000" --> api1
  nginx -- ":8000" --> api2
  api1 --> redis
  api2 --> redis
  api1 -- ":5432" --> pg
  api2 --> pg
  mig --> pg
  wk --> pg
  orch --> pg
  wk -- "HTTP(S)_PROXY" --> tiny
  orch -- "알림 웹훅" --> tiny
  api1 -. "HTTP(S)_PROXY" .-> tiny
  tiny -- "허용 도메인만" --> ext
  orch -- "SFTP 22" --> sftp
  mon -- ":8000/:9100 scrape (15s)" --> api1
  mon --> api2
```

> **출처(확인한 파일)**: `terraform/main.tf`(VPC·서브넷·VM·공인 IP 1개), `deploy/ncp/{lb-mon,web01,web02-data}/docker-compose.yml`(컨테이너·포트), `deploy/ncp/lb-mon/nginx/nginx.conf`(`least_conn`·`proxy_cache` 5 s·`limit_req` 10 r/s), `deploy/ncp/lb-mon/tinyproxy/tinyproxy.conf`. 이전 판의 "Prometheus → tinyproxy 알람" 화살표는 `alertmanager.yml`에 외부 수신자가 없어 제거했다(그림 8).

### 2.3 워크플로우 4종

**(1) 요청 처리 흐름 — 브라우저 → nginx(L1) → api → Redis(L2) → PostgreSQL**

```mermaid
sequenceDiagram
  autonumber
  participant B as 브라우저
  participant N as nginx (L1 5s)
  participant A as api #1/#2
  participant R as Redis (L2 30s)
  participant D as PostgreSQL
  B->>N: GET /api/v1/map/incidents
  alt L1 HIT 또는 UPDATING(stale)
    N-->>B: 200 (X-Cache-Status: HIT)
  else L1 MISS
    N->>A: least_conn 업스트림 선택
    A->>R: GET 지도 캐시 키 (타임아웃 0.5s)
    alt L2 HIT
      R-->>A: 캐시 응답
    else L2 MISS 또는 Redis 오류(fail-open)
      A->>D: SELECT (partial index)
      D-->>A: 행
      A->>R: SET (TTL 30s, 실패 무시)
    end
    A-->>N: 200 (X-Redis-Cache)
    N-->>B: 200 (X-Cache-Status: MISS)
  end
  Note over N,A: 업스트림 오류·타임아웃·502/503/504면 다른 api로 재시도 (proxy_next_upstream_tries 2, 장애 시 동작은 그림 9)<br/>/api/v1/incidents 와 /health/ready 는 캐시하지 않는다
```

> **출처**: `nginx.conf`(`proxy_cache_valid 200 5s`, `proxy_next_upstream … tries 2`, `proxy_connect_timeout 2s`), 앱의 지도 캐시 TTL 30 s·Redis 0.5 s 타임아웃(`config.py`, §1.4).

**(2) CI 파이프라인 — push/PR → `infra-ci.yml` 3개 Job → 사람이 태그**

> CI는 코드·IaC가 **들어오는 시점**의 자동 게이트이고, 배포 당일의 원커맨드 래퍼 [`scripts/deploy/go.sh`](../scripts/deploy/go.sh)(`preflight → infra → app → measure → s1/s4 → collect → down`)는 **클라우드에서 실행하는 단계**다. 후자의 단계·사람 확인 지점·증거 파일은 §3.2 그림 7에 따로 그렸다.

```mermaid
%% caption: [그림 3] CI 파이프라인 — infra-ci.yml 3개 Job(병렬) → 통과 후 사람이 태그·배포 단계로 이동
flowchart LR
  push["git push · PR → main"] --> j1 & j2 & j3
  subgraph ci["infra-ci.yml · ubuntu-latest · Job 3개 (needs 없음 = 병렬)"]
    direction TB
    j1["terraform-and-pac<br/>fmt · init/validate · tflint<br/>Checkov + 커스텀 PaC 4종 (soft_fail false)"]
    j2["secrets-scan<br/>gitleaks 8.21.2 · fetch-depth 0 (전체 이력)"]
    j3["pytest-suite · Python 3.12<br/>bash -n · compose config · ruff · mypy · pytest"]
  end
  j1 & j2 & j3 --> gate{"3개 Job 모두 통과?"}
  gate -- "예" --> tag["사람이 release-2026-12-rc4 태그<br/>→ go.sh preflight (그림 7)"]
  gate -- "아니오" --> fix["수정 후 재 push"]
  fix -.-> push
```

> **출처**: `.github/workflows/infra-ci.yml`(Job 3개: `terraform-and-pac`, `secrets-scan`, `pytest-suite`, 트리거 `main` push/PR, `needs:` 없음, gitleaks `8.21.2`·`fetch-depth: 0`, Checkov `soft_fail: false`·`external_checks_dirs: terraform/policies`).

**(3) 시나리오 대응 흐름 — 탐지 → 판단 → 조치 → 검증 → 포스트모템**

```mermaid
flowchart LR
  d["탐지<br/>Prometheus 알람 · /health · k6 프로브 · gitleaks"] --> j["판단<br/>영향 범위·SLO 위반 여부<br/>(§1.3 표 기준)"]
  j --> a["조치<br/>자동: next_upstream 전환<br/>수동: 컨테이너 복구 · 키 폐기·로테이션"]
  a --> v["검증<br/>smoke_ncp · failover 요약 JSON<br/>재스캔 no leaks"]
  v --> p["포스트모템<br/>근본 원인 · 재발 방지 · 액션 아이템<br/>(scenarios/ 양식)"]
  p -. "설계 변경" .-> d
  j -.- ex["구체 시퀀스: S1 = 그림 9 · S4 = 그림 11"]
```

> **출처**: `scenarios/README.md`·`S1_*.md`·`S4_*.md`의 공통 양식(상황 → 대응 목표 → 절차·타임라인 → 증거 → 포스트모템). 이 그림은 공통 루프만 보이고, 시나리오별 실제 호출 순서는 그림 9·11이 담당한다.

**(4) 수집 파이프라인 흐름 — 수집 → 정규화 → 룰 + AI 이중 검증 → 링커 → 아웃박스 → 발송**

```mermaid
flowchart TB
  subgraph ingest["수집 · 정규화 · 이중 판정"]
    direction LR
    src["27개 활성 출처<br/>RSS/Atom · 공식 피드"] -->|"평균 302s · SKIP LOCKED"| col["수집<br/>중복 키 · 10분 오버랩"]
    col --> rec[("source_records")]
    rec --> norm["정규화<br/>본문 정제 · 위치·정정 감지"]
    norm --> rule["룰 엔진<br/>결정론적 안전망"]
    norm --> ai["AI 분류 (Gemini 무료)<br/>3-Pass · 7일 캐시"]
  end
  subgraph verify["교차 검증 · 사건 병합 · 전파"]
    direction LR
    dual{"룰 + AI<br/>보수적 이견 정책"} -->|"CRITICAL 외 이견 시 발송 보류"| link["링커<br/>사건 병합 · 정정 연결"]
    link --> inc[("incidents · event_assessments")]
    inc --> box[("alert_outbox")]
    box --> send["orchestrator 발송<br/>Discord/Telegram/Slack (tinyproxy)"]
    inc --> ui["상황판 지도·피드<br/>(L1 5s / L2 30s 캐시)"]
  end
  rule --> dual
  ai --> dual
```

> **출처**: `src/war_alarm/collector/scheduler.py`(`SKIP LOCKED`), `pipeline/`·`worker.py`(정규화·룰·AI·링커), `db/models.py`(`source_records`·`incidents`·`alert_outbox`), `notifier/`(Discord/Telegram/Slack, tinyproxy 경유), 이견 정책은 §10.

### 2.4 네트워크와 접근 경로 분리

| 경로 | 출발 → 도착 | 포트·프로토콜 | 통제 | 증빙 |
| :--- | :--- | :--- | :--- | :--- |
| **사용자 경로** | 인터넷 → `vm-lb-mon` nginx | 443(TLS), 80(301 리다이렉트) | ACG/UFW가 80/443만 허용, nginx `limit_req` 10 r/s·burst 30(초과 429) | `evidence/ui_final/12_admin_lockdown_401.txt` |
| **관리자 SSH(bastion)** | 운영자 PC → `vm-lb-mon` → web VM(ProxyJump) | 22 | `admin_ssh_cidr` /32만, 키 전용(비밀번호·root 차단), web VM은 `10.30.1.10`에서만 22 | `scripts/deploy/harden_ssh.sh`, Checkov `CKV_NCP_WARALARM_1` |
| **관리 표면** | 운영자 → nginx `/admin`, `/docs`, 변경 메서드 | 443 | nginx `admin_allow.conf`(관리자 CIDR) + 앱 HTTP Basic, production에서 `/docs` 비활성 | T19 증빙 스크립트 `scripts/evidence_admin_lockdown.sh` |
| **내부 경로** | nginx → api(8000), api → PostgreSQL(5432), api → Redis(6379), Prometheus → api(8000)·exporter(9100) | VPC 내부 | UFW 출처 IP 제한 + `DOCKER-USER` 체인(5432는 `web01`·web02 자신만, 8000/9100은 `lb`만, 6379는 `web02`·`web01`만) | `deploy/ncp/*/scripts/bootstrap-*.sh` |
| **egress 경로** | 사설 VM·컨테이너 → `tinyproxy`(10.30.1.10:8888) → 허용 도메인 | 8888 → 80/443 | `HTTP(S)_PROXY` 강제, allowlist 외 거부, IP 리터럴·IMDS(`169.254.0.0/16`) 차단, 사설 VM에 IGW/NAT 없음 | `tinyproxy/allowlist.txt`, 시나리오 S4 |
| **백업 경로** | `orchestrator`(web02) → lb SFTP chroot | 22, 사용자 `waralarm-backup`(`10.30.2.12`에서만) | 키 인증 + chroot + `internal-sftp -u 0077`, 암호화 `.enc`(HKDF/AES-256-GCM) | `sshd/99-waralarm-sftp.conf` |

```mermaid
%% style: light
%% caption: [그림 6] 네트워크·보안 구역도 — VPC·서브넷·NACL/ACG 허용 경로 (terraform/main.tf 기준)
flowchart TB
  user["사용자 브라우저<br/>0.0.0.0/0"]
  admin["운영자 PC<br/>admin_ssh_cidr (/32 필수, 0.0.0.0/0 거부)"]
  ext["외부 출처 · 웹훅<br/>RSS · Gemini · AISStream · Discord 등"]
  subgraph vpc["VPC 10.30.0.0/16 · 단일 존 · NACL(무상태) + ACG(상태 유지) 이중 통제 · NACL 끝규칙 DROP 197~199"]
    subgraph pub["Public Subnet 10.30.1.0/24 · NACL public · 라우트 IGW"]
      lb["vm-lb-mon 10.30.1.10 · acg-lb-mon · 공인 IP 1개<br/>nginx 80/443 · tinyproxy 8888 · SFTP chroot 22 · 모니터링 127.0.0.1"]
    end
    subgraph prv["Private Subnet 10.30.2.0/24 · NACL private · 라우트 LOCAL만 (IGW·NAT 없음)"]
      w1["vm-web01 10.30.2.11 · acg-web01<br/>api #1 8000 · Redis 6379 · node_exporter 9100"]
      w2["vm-web02-data 10.30.2.12 · acg-web02-data<br/>PostgreSQL 5432 · api #2 8000 · worker · orchestrator · node_exporter 9100"]
    end
  end
  user -- "TCP 80 · 443" --> lb
  admin -- "TCP 22" --> lb
  lb -- "TCP 22 (bastion) · 8000 · 9100" --> w1
  lb -- "TCP 22 (bastion) · 8000 · 9100" --> w2
  w1 -- "TCP 5432 (DB)" --> w2
  w2 -- "TCP 6379 (Redis)" --> w1
  w1 -- "TCP 8888 (egress 프록시)" --> lb
  w2 -- "TCP 8888 (egress) · TCP 22 (SFTP 백업, 소스 w2만)" --> lb
  lb -- "TCP 80 · 443 (tinyproxy allowlist) · UDP 123 (NTP)" --> ext
```

> **출처**: `terraform/main.tf` — `ncloud_network_acl_rule.public/private`(우선순위 10~130 허용, 197/198/199 DROP), `ncloud_access_control_group_rule.lb_mon/web01/web02_data`(포트·소스 CIDR 전부), `ncloud_route_table.private`(IGW·NAT 없음), `ncloud_public_ip.lb_mon`(공인 IP 1개). 호스트 방화벽 일치 여부는 `deploy/ncp/*/scripts/bootstrap-*.sh`의 `ufw allow`·`DOCKER-USER`에서 확인했다. 그림에서 생략한 항목: DNS(UDP 53 → `169.254.169.53/54`)·IMDS(TCP 80 → `169.254.169.254`)는 세 VM 모두 허용, 컨테이너의 IMDS 접근은 `DOCKER-USER`가 `169.254.0.0/16`을 DROP.

### 2.5 SPOF 표

| 구성요소 | 이중화 | 장애 시 영향 | 완화책 | 수용 이유 |
| :--- | :--- | :--- | :--- | :--- |
| `vm-lb-mon` nginx(공인 IP 1개) | 없음 | **모든 외부 접근 중단**(백엔드는 정상). 모니터링·SFTP·tinyproxy도 같은 VM이라 수집의 외부 호출도 멈춤 | nginx는 무상태 → Terraform 재생성(`destroy`→`apply` 소요 시간을 §3.2에서 측정), 인증서·설정 스크립트화(`make_certs`, `bring_up edge`) | 과제 조건상 공인 IP 1개(`CKV_NCP_WARALARM_3`이 강제). 공인 IP 2개·DNS 페일오버는 비용·범위 초과 |
| PostgreSQL 단일(`vm-web02-data`) | 없음(복제 없음) | 조회·쓰기 중단: `/health/ready` 503, 수집·알림 정지. 캐시된 지도(L1 5s·L2 30s)만 잠시 응답 | 6시간 주기 암호화 백업 → SFTP 오프사이트, 격리 복구 드릴, **RPO ≤ 6h · RTO ≤ 30min** | 관리형 DB·복제 노드는 비용 증가(표 §2.6-2). 위기 정보는 재수집 가능(10분 오버랩)해 RPO 6시간을 수용 |
| Redis 단일(`vm-web01`) | 없음 | **가용성 영향 없음**: 0.5s 타임아웃 후 fail-open으로 DB 직접 조회 → 지연 증가 | `WarAlarmRedisCacheErrors` 알람, L1 캐시가 1차 방어 | 캐시이므로 소실해도 데이터 손실 없음 |
| `worker` 단일(`vm-web02-data`) | 없음 | 수집·정규화·분류 정지 → 데이터가 낡아짐. **API는 계속 200**이라 가용성 지표로는 안 잡힘 | 관리자 신선도 표(STALE/DOWN), (제안) 하트비트·`WarAlarmWorkerStalled` 알람(`scenarios/S1` §8) | `SKIP LOCKED` 스케줄러(`collector/scheduler.py`)라 **2대 운영이 가능**하다. 이번에 2대로 하지 않은 이유: 메모리(web02 약 63 % 사용, 워커 추가 768 MB), 무료 LLM 일일 한도 공유, VM 추가 비용 |
| `orchestrator` 단일 | 없음 | 백업·드릴·알림 발송 정지(아웃박스에 쌓임) | 아웃박스 `pending`/`dead_letter` 지표(OPERATIONS 지표 6), 백업 신선도(지표 9) | 상태가 DB 아웃박스에 있어 재기동 후 재개 |
| `tinyproxy`(lb 단일) | 없음 | 모든 외부 호출 실패(수집·AI·알림 웹훅). 이미 수집한 데이터 조회는 영향 없음 | 컨테이너 `restart: unless-stopped`, `bring_up egress`에서 프록시 동작 점검 | 사설망 egress 단일 통로가 보안 설계의 핵심 |
| 외부 의존: OSM 타일 | 설정 가능(`WAR_ALARM_MAP_TILE_URL`) | 지도 배경 사라짐, 마커 JSON은 정상 | 타일 URL 설정화 | 대량 사용 정책 위반 우려는 §11.4 |
| 외부 의존: Gemini | 규칙 엔진 폴백 | AI 판정만 빠지고 룰 판정으로 계속 | Fail-Open, 7일 캐시, 일일 예산 | 무료 티어 |
| 외부 의존: RSS·공식 피드, AISStream, GFW | 출처별 독립 | 해당 출처 데이터만 지연, 서킷 브레이커·백오프 | `source_state` 연속 실패 지표 | 출처 다수(27개)라 분산 |

### 2.6 대안 비교와 트레이드오프

**표 1. 실행 환경: Docker Compose on VM vs Kubernetes**

| 기준 | Docker Compose on VM (선택) | Kubernetes(관리형 또는 자체) |
| :--- | :--- | :--- |
| 구성 복잡도 | 파일 3개(VM별 compose), 스크립트로 재현 | 컨트롤 플레인·네트워크 플러그인·Ingress 등 구성요소 다수 |
| 자원 | 컨테이너 합계가 VM 메모리의 38~63 % | 노드당 시스템 오버헤드가 크고 4 GB VM에는 부담 |
| 자동 복구·롤링 업데이트 | `restart: unless-stopped`, 수동 롤링 | 기본 제공 |
| 보안 경계 | VM 단위 NACL/ACG + `DOCKER-USER` | 추가로 NetworkPolicy 등 학습·설정 필요 |
| **선택 이유** | 3-VM·소규모 과제 범위에서 재현 가능하고 검증(Checkov, 스모크)이 단순 | — |
| **포기한 것** | 노드 장애 시 자동 재스케줄링, 선언적 롤링 배포 | — |

**표 2. 데이터베이스: 자체 PostgreSQL vs 관리형 DB**

| 기준 | 자체 PostgreSQL 16 컨테이너(선택) | 관리형 DB |
| :--- | :--- | :--- |
| 비용 | VM 자원만 사용 | 별도 인스턴스 비용(요금 확인 필요) |
| 가용성 | 단일 노드(SPOF), 6시간 백업 | 다중 AZ·자동 백업·자동 장애 조치 |
| 통제·감사 | 설정·백업 암호화 직접 통제, 실험 재현 용이 | 공급자 의존 |
| **선택 이유** | 예산·학내 범위, 백업·복구 드릴 자체가 평가 항목 | — |
| **포기한 것** | 무중단 DB 장애 조치(RPO 0), 운영 부담 감소 | — |

**표 3. 토폴로지: 3-VM vs 단일 VM vs 4-VM(DB 분리)**

| 기준 | 단일 VM | **3-VM (선택)** | 4-VM(DB 전용 VM) |
| :--- | :--- | :--- | :--- |
| 네트워크 격리 | 공인 노출면 = 전체 | 공인 IP는 lb만, 앱·DB는 사설 | 동일 + DB 격리 |
| API 이중화 | 불가 | api 2대 + nginx | 가능 |
| DB 자원 경합 | api·worker와 경합 | web02에서 worker와 공존(메모리 한도로 제한) | 완전 분리 |
| 비용 | 최저 | 중간(과제 상한 100 GB) | 최고 |
| **선택 이유** | — | 가용성(1순위)을 위한 API 이중화와 격리를 최소 VM으로 달성 | — |
| **포기한 것** | — | DB·worker 자원 분리, DB 이중화 | — |

**표 4. 판정: 외부 LLM 사용 vs 룰 단독**

| 기준 | 룰 단독 | **룰 + 무료 LLM 하이브리드 (선택)** |
| :--- | :--- | :--- |
| 오탐률(§9.3 측정) | 지도 오노출 0/6, 전체 오경보 2/6 | 지도 오노출 0/6, 전체 오경보 **0/6** |
| 비용 | 0 | 0(무료 티어, 한도 초과 시 룰로 폴백) |
| 의존성·위험 | 없음 | 외부 API 쿼터·지연(실측 7.7 s), 외부 전송(프롬프트에 기사 요약) |
| **선택 이유** | — | 오탐 알림이 신뢰를 깨므로 이중 검증이 가치가 큼. 장애 시 Fail-Open으로 가용성 유지 |
| **포기한 것** | — | 외부 호출 없는 단순성, 완전한 결정론(AI 이견은 사람이 검토) |


---

## 3. 구축 및 재현성 (IaC · 상태 잠금 · 부트스트랩)

> **배포 대상 커밋**: 태그 `release-2026-12-rc4` (`[태그 후 기입]`). 이 태그의 코드로 한 번만 배포·실측한다. 태그 이력: `rc1`(`6dc8e1b`, T21 UI/브라우저 점검) → `rc2`(`803dd7a`, T24 정정 오탐 #4216 수정) → `rc3`(`82f2bc9`, T26 백업 SFTP 키 자동화·복구 드릴 DB·`measure.sh`) → `rc4`(T27 원커맨드 `go.sh`·Grafana 대시보드 프로비저닝 등). 이전 `rc1`~`rc3` 및 `measure-freeze-2026-11-r2`는 사용하지 않는다.

### 3.1 Terraform 구성 및 Provider 고정
- 루트 [`terraform/`](../terraform/main.tf): `required_version >= 1.11.0, < 2.0.0`, `NaverCloudPlatform/ncloud >= 4.0.7, < 5.0.0` (`.terraform.lock.hcl`에 `4.0.7` 잠금).
- 원격 상태 백엔드: NCP Object Storage `backend "s3" {}` + [`terraform/backend.hcl.example`](../terraform/backend.hcl.example) (`encrypt = true`, `use_lockfile = true`, `use_path_style = true`, `skip_s3_checksum = true`).
- 배포 전 필수 확인 절차([`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md#L228-L341) §6):
  1. **저장 데이터(At-Rest) 암호화 정책 확정 (`Task N1-a`, 2026-11-15 완료)**: 현재 서비스의 주 저장 데이터는 공개된 출처에서 수집한 스크랩 정보이며 비공개 자료·민감·개인정보를 저장 대상으로 하지 않으므로, 현 단계에서는 기존 NCP KVM `g3` + `CB1` 구성을 유지하고 VM 블록 디스크의 플랫폼 At-Rest 암호화 미적용 위험을 수용함(암호화 구성으로 표현하지 않으며 RHV 전환·OS 계층 LUKS 미진행; 백업 아카이브(`*.enc`) 암호화·접근 통제는 완화 수단으로 유지하되 VM 디스크 암호화 대체 불가; 자격 증명·암호화 키는 저장 데이터와 별도 관리·커밋 금지; 비공개·민감·개인정보 추가 또는 계약·규정상 암호화 요구 시 인프라 배포 보류 후 NCP 플랫폼 암호화 지원 여부 우선 재검토, OS 계층 LUKS는 부팅 잠금 해제·키 관리 방안 마련 후 검토).
  2. **원격 상태 잠금(`.tflock`) 실환경 검증 (`Task N1-b`, 2026-11-26 완료 — 6개 항목 모두 PASS)**: [`scripts/infra/verify_state_lock.sh`](../scripts/infra/verify_state_lock.sh)로 실제 NCP Object Storage 버킷에서 비파괴 검증을 수행했습니다(상세 로그: [`evidence/infra/state_lock_20261126_235806.log`](../evidence/infra/state_lock_20261126_235806.log), IP·키·`Who:`·로컬 경로 마스킹). 스크립트는 `expect`로 `terraform apply`를 승인 프롬프트에서 대기시켜 실제 상태 잠금을 잡은 채 조사하고 `no`로 응답해 종료하므로 자원은 생성되지 않았습니다.

     | # | 점검 항목 | 결과 | 로그 근거 |
     | :-: | :--- | :-: | :--- |
     | 1 | 조건부 쓰기 강제: 기존 키에 `If-None-Match: *` 재기록 거부 | PASS | 2회차 `PutObject` → `PreconditionFailed` (HTTP 412) |
     | 2 | 잠금 중 `.tflock` 객체 생성 | PASS | `aws s3 ls`에 `terraform.tfstate.tflock` (250 B) |
     | 3 | 잠금 중 다른 `plan` 차단 | PASS | `Error acquiring the state lock` (`StatusCode: 412`, `Operation: OperationTypeApply`) |
     | 4 | 해제 후 `.tflock` 삭제 | PASS | 해제 후 `aws s3 ls`에 `.tflock` 없음 |
     | 5 | 해제 후 `plan` 정상 수행 | PASS | `Plan: 25 to add, 0 to change, 0 to destroy.` (아직 배포 전이므로 전체 신규 생성 계획) |
     | 6 | `apply` 취소 확인 (자원 생성 없음) | PASS | `Apply cancelled.` |

     NCP Object Storage가 조건부 쓰기를 지원함이 확인되어 `use_lockfile = true`를 유지합니다(DynamoDB 등 별도 잠금 저장소 불필요). 최초 실행(`state_lock_20261126_235543.log`)은 `expect` 스크립트의 문법 오류로 `apply`가 비정상 종료되어 `.tflock`이 남았고, `force-unlock`으로 복구한 뒤 재검증해 위 결과를 얻었습니다(경위: [`ai-log.md`](../ai-log.md) 사례 16). 실행 방법과 `403`(체크섬 환경 변수 누락) 등 트러블슈팅은 [`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md) §6.3 · §6.3.1을 참조합니다.

### 3.2 배포 재현성 검증 (`apply` → `destroy` → 재`apply`) 및 원커맨드 경로
- **원커맨드 배포·실측 경로 ([`docs/DEPLOY_RUNBOOK.md`](DEPLOY_RUNBOOK.md) §0)**: 배포 당일 수동 명령 약 30개를 `scripts/deploy/go.sh <단계>` 8단계(`preflight → infra → app → measure → s1 → s4 → collect → down`)로 통합했다. 각 하위 단계의 시작·끝 시각(UTC/KST)과 소요 초는 `evidence/infra/deploy_<날짜>/timing.tsv`에, 마스킹된 로그는 `go_<단계>.log`에 자동 기록된다. (`ship_image.sh`는 실행 중 생성되는 `evidence/` 하위 untracked 파일만 깨끗함 검사에서 예외 처리한다.)
- **재현성 실측 (`go.sh infra`)**: `[실측 대기 — Stage 4 수행 후 timing.tsv 기준 최초 apply / destroy / 재apply 소요 시간, 공인 IP 재생성·재접속 캡처 및 evidence/ 경로 기입]`


```mermaid
%% caption: [그림 7] go.sh 원커맨드 배포·실측 8단계 — 사람 확인 지점(yes)과 생성 증거 파일
flowchart TB
  subgraph g1["배포 준비 → 인프라 → 앱"]
    direction LR
    s0["① preflight<br/>도구 · ncp.env 키 수 · env 파일 3개<br/>HEAD == 릴리스 태그 · 깨끗한 트리<br/>내 공인 IP ↔ admin_ssh_cidr · backend<br/><b>사람</b>: 불일치 수정 (yes 없음)<br/>증거: go_preflight.log"]
    s1["② infra<br/>init → plan → <b>yes</b> apply → <b>yes</b> 재현성<br/>destroy (terraform 자체 yes) → plan → apply<br/><b>사람</b>: yes 2회 + terraform 확인 1회<br/>증거: go_infra.log · timing.tsv"]
    s2["③ app<br/>root 비번 → ssh → 강화 → 동기화 → env → 인증서<br/>→ egress → 백업 SFTP → 이미지 → 기동 → smoke → post<br/><b>사람</b>: 대기 · 브라우저 확인 (yes 없음)<br/>증거: bring_up_*.log · compose_ps_*.txt<br/>setup_backup_sftp.log · infra/smoke_날짜.txt"]
    s0 --> s1 --> s2
  end
  subgraph g2["실측 · 시나리오"]
    direction LR
    s3["④ measure<br/>bench(k6·페일오버) → backup → drill → ratelimit<br/><b>사람</b>: 대기<br/>증거: evidence/measure/<br/>{bench,backup,drill,ratelimit}_날짜.txt"]
    s4["⑤ s1<br/>전 smoke → 페일오버 (오늘 bench 결과 재사용, --fresh로 재주입)<br/>→ nginx upstream 로그 → Prometheus → 타임라인 → 후 smoke<br/>증거: evidence/scenarios/s1_날짜/"]
    s5["⑥ s4<br/>임시 clone gitleaks → 컨테이너 curl 3줄 + tinyproxy 로그 → 타임라인<br/>증거: evidence/scenarios/s4_날짜/"]
    s3 --> s4 --> s5
  end
  subgraph g3["마무리"]
    direction LR
    s6["⑦ collect<br/>새 증거 마스킹 점검 (공인 IP · 키 · 웹훅 · 개인 키 · 홈 경로)<br/>하나라도 있으면 실패<br/><b>사람</b>: 결과 확인 후 커밋"]
    s7["⑧ down<br/>terraform destroy → 콘솔 체크리스트<br/><b>사람</b>: terraform 확인 yes · 콘솔 확인"]
    s6 --> s7
  end
  g1 --> g2 --> g3
```

> **공통**: 모든 단계 `--dry-run`, 실패 시 `go.sh <단계> --from <하위단계>`, 로그는 마스킹되어 `evidence/infra/deploy_<날짜>/go_<단계>.log`, 하위 단계 시각은 `timing.tsv`. **출처**: `scripts/deploy/go.sh`(`stage_steps`의 하위 단계 목록, `ask_yes` 2곳(apply·재현성)과 `run_interactive`로 넘기는 terraform destroy 확인, `step_*` 함수), `docs/DEPLOY_RUNBOOK.md` §0 표, `scripts/deploy/measure.sh` 머리말(결과 파일 위치).

---

## 4. 보안 아키텍처 및 DevSecOps · Policy-as-Code

### 4.1 경계 방어 및 최소 권한 통제
- **관리 표면 차단 (T19)**: ① 앱 레벨 HTTP Basic 인증이 `PUT /api/v1/alerts/preferences`·`/admin`·`signals?refresh=true`를 보호하며 production에서 `WAR_ALARM_ADMIN_PASSWORD` 미설정 시 401이 아니라 503으로 fail-closed, `/docs`·`/openapi.json`은 production에서 비활성. ② nginx가 관리 경로와 GET/HEAD 외 메서드를 관리자 CIDR로만 허용하고 `limit_req`(10r/s, burst 30, 초과 시 429)를 적용(관리자·`LOADTEST_CIDR`은 레이트 리밋 제외). ③ allowlist(`admin_allow.conf`, `rate_limit_exempt.conf`)는 `docker-compose.yml`을 바꾸지 않기 위해 이미 마운트된 certs 디렉터리(`/etc/nginx/certs/`)에 두며 `bootstrap-lb-mon.sh`가 `ADMIN_SSH_CIDR`로 생성한다(파일이 없으면 `nginx -t`가 실패하는 fail-closed). 캐시 OFF 기준선(`nginx.baseline.conf`)도 동일한 보안 블록을 갖는다.
- **NACL / ACG / 호스트 방화벽 3중 통제**: Public HTTP/HTTPS(`80/443`) 및 관리자 고정 IP(`admin_ssh_cidr`) SSH(`22`) 외 모든 인바운드 차단, Private Subnet NACL 명시적 `197/198/199` DROP 규칙 및 40개 규칙 상한 준수.
- **아웃바운드 프록시 및 IMDS 차단**: 사설 VM과 앱 컨테이너의 `HTTP_PROXY`/`HTTPS_PROXY`를 `10.30.1.10:8888`(`tinyproxy` 도메인 Allowlist + IP 리터럴 차단)으로 강제하고, `DOCKER-USER` iptables 체인에서 전 VM 공통으로 `169.254.0.0/16` DROP 적용.
- **컨테이너 최소 권한**: 앱 이미지(`Dockerfile`) 비루트 UID/GID `10001`, 사설 API 컨테이너 `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`.
- **Referrer-Policy 조정 (T21)**: Referrer-Policy를 `strict-origin-when-cross-origin`으로 조정(OSM 타일 정책 준수, 외부에는 origin만 전송). 지도 타일 URL·attribution은 `WAR_ALARM_MAP_TILE_URL`·`WAR_ALARM_MAP_TILE_ATTRIBUTION` 설정값이며 CSP `img-src`는 설정된 타일 호스트로 자동 구성된다.

### 4.2 CI 파이프라인 & Custom Policy-as-Code (`infra-ci.yml`)
- **Checkov 커스텀 정책 4종** (`terraform/policies/`):
  - `CKV_NCP_WARALARM_1`: NACL/ACG에서 `0.0.0.0/0` 또는 `::/0` 대상 SSH(`22`) 및 내부 포트(`5432/6379/8000/8888/9090/9093/9100/3000`) 개방 금지.
  - `CKV_NCP_WARALARM_2`: NACL 명시적 DROP(`197/198/199`) 존재 및 40개 규칙 한도 검증.
  - `CKV_NCP_WARALARM_3`: 서버 루트 `CB1` · `<= 40 GB` 제한 및 공인 IP의 `lb_mon` 단일 바인딩 강제.
  - `CKV2_NCP_WARALARM_1`: 추가 블록 스토리지(`ncloud_block_storage`) `KVM` 하이퍼바이저, `CB1` 타입, 용량 상한 강제.
- **CI 검증 현황**:
  - 로컬 정적 검증: `terraform validate`, `tflint`, Checkov `Passed checks: 42, Failed checks: 0, Skipped checks: 7` (예외 사유 주석 포함), `zricethezav/gitleaks:v8.21.2` `23 commits scanned, no leaks found`, `pytest` 단위·거버넌스·인프라 테스트 통과.
  - GitHub Actions Run `43413048729` 조치: 초기 Push 후 발견된 `checkov-action` `external_checks_dirs` 입력 오타 및 과거 테스트 픽스처 5건의 Gitleaks 오탐(`.gitleaksignore`)을 수정함.
  - 후속 Green CI 확인: 커밋 `064d8ad` 기준 **GitHub Actions Run `#43659237482` 전 Job 통과(Green)** 확인.
  - 실패 → 조치 → 통과: Run `45645648307`(커밋 `170e8b5`) pytest 614건 중 1건 실패(`test_get_map_incidents_api_schema_and_latency`, 공유 러너에서 응답 168.33 ms로 `<50 ms` 단언 초과) → 커밋 `6dc8e1b`에서 스키마 검증과 지연 검증을 분리하고 지연은 `WAR_ALARM_LATENCY_ASSERT=1`일 때만 p95로 단언(원인이 AI가 작성한 벽시계 단언이어서 [`ai-log.md`](../ai-log.md) 사례 18에 기록) → Run `46554948018`에서 통과.
  - **최종 Green CI(제출 기준)**: GitHub Actions Run `46554948018`, 커밋 `abeba30`(`main`), 전 Job 통과. 캡처: [`evidence/ci/green_run.png`](../evidence/ci/green_run.png).

### 4.3 정적 분석 결과 표 (⑤ 보안)

| 도구 | 통과 / 실패 / 스킵 | 조치한 항목 | 조치하지 않은 항목과 사유 | 증빙 |
| :--- | :--- | :--- | :--- | :--- |
| **Checkov** (`terraform/`, 커스텀 PaC 4종 포함) | **42 / 0 / 7** | `checkov-action` 입력 키 오타로 커스텀 정책이 무음 스킵되던 문제 수정(ai-log 사례 3) | 스킵 7건(`CKV_NCP_22/23/25/3/6`) 상세는 부록 A.1 참조 | `infra-ci.yml`, §4.2 |
| `terraform fmt -check` · `validate`(`-backend=false`) · `tflint --recursive` | 모두 통과 | — | — | `infra-ci.yml` |
| **gitleaks** v8.21.2 | 로컬: 일반 clone 기준 `85 commits scanned, no leaks found`(2026-11-27, 브랜치 `rc2` 후보) / CI: `fetch-depth: 0` 전 이력 | 과거 테스트 픽스처 5건 오탐은 정확한 fingerprint만 `.gitleaksignore`에 등록 | **워크트리에서 직접 실행하면 `.git`이 파일이라 git 스캔이 실패하고도 "no leaks found"가 나온다** → 패키징·릴리스 점검은 반드시 일반 `git clone` 사본에서 실행(`scripts/package_submission.sh`가 그렇게 한다) | ai-log 사례 3, `scripts/package_submission.sh` |
| **ruff**(보안 `S` 규칙 포함) · **mypy** | 통과 / 0 / 0 | 사례 13: 도입 중 잠재 런타임 오류 수정 | — | `scripts/verify_all.py` |
| **pytest** (PostgreSQL 포함) | **917 passed, 0 skipped**(`main` `c0de9db`, 2026-12-03 로컬 PostgreSQL 16 · rc2 시점 835) | — | 오프라인(PG 없음)에서는 PG 전용 54건이 skip(의도) | `scripts/output/verification_summary.md` |
| **시크릿 리터럴 스캔** (`verify_all.py`) | 통과(`AIza` 리터럴 0건) | — | — | `scripts/verify_all.py` |
| **교차 브라우저 점검** (Chromium + WebKit) | **16 / 16 PASS**(잘린 요소·콘솔 오류·외부 요청 0) | KPI 고정 높이 클리핑 수정(T21) | — | `evidence/ui_final/13_crossbrowser_table.txt` |

### 4.4 접근 제어 요약 (T19 · T21)

| 통제 | 내용 | 증빙 |
| :--- | :--- | :--- |
| **T19 관리 표면 차단** | `/admin`, 알림 설정 `PUT`, `signals?refresh=true`는 HTTP Basic. production에서 `WAR_ALARM_ADMIN_PASSWORD` 미설정이면 **503 fail-closed**, `/docs`·`/openapi.json` 비활성 | `evidence/ui_final/12_admin_lockdown_401.txt`(production 모드 로컬, 10개 항목 모두 기대값: 401/404/200/422), `scripts/evidence_admin_lockdown.sh`, `tests/` T19 테스트 |
| **T19 nginx 통제** | `/admin`·`/docs`·변경 메서드는 관리자 CIDR만, `limit_req` 10 r/s(burst 30, 초과 429), `admin_allow.conf`가 없으면 `nginx -t` 실패(fail-closed) | `deploy/ncp/lb-mon/nginx/nginx.conf`, `scripts/evidence_rate_limit.sh`(클라우드 실측 대기) |
| **T21 Referrer 조정** | `Referrer-Policy: strict-origin-when-cross-origin`(OSM 타일 정책 준수 + 외부에는 origin만). 사고 경위: ai-log 사례 14 | `tests/test_t21_osm_referrer_hotfix.py`, `scripts/deploy/smoke_ncp.sh`의 헤더 점검 |
| **T21 공급망 축소** | Leaflet 1.9.4 자체 호스팅(npm 배포본과 SRI 해시 바이트 일치 확인), 외부 CDN 제거, CSP `script-src 'self'`, 외부 출처는 타일 호스트뿐 | `tests/test_t21_static_assets.py`, `THIRD_PARTY.md`, 교차 브라우저 점검의 "OSM 타일 외 외부 요청 0" |
| **키 전용 SSH (T23)** | root·비밀번호 로그인 차단, 운영자 키만, 점프 호스트 경유 | `scripts/deploy/harden_ssh.sh`, 런북 §2 |
| **T27 Step 5·7 진단 분리 & 내비게이션·추적 ID** | 공개 상황판은 빈 결과("선택한 기간(N시간)에 표시할 사건이 없습니다")와 오류("일시적으로 불러오지 못했습니다. 잠시 후 다시 시도합니다", 기존 마커 유지)만 중립 표기하고 HTTP 코드·`X-Request-ID`·수집 상태는 공개 HTML에서 배제. `require_admin` 보호 관리자 콘솔(`/admin`)에만 **"데이터 상태" 패널**(지도 API 최근 실패·시각·`X-Request-ID`, 출처별 `last_success_at`+"N분 전"·15분 초과 경고색, 최근 24h 사건 수) 제공. 모든 응답에 `X-Request-ID` 부여, 상단 "관리자 콘솔" 버튼은 글자 탭+자물쇠 아이콘으로 통일해 관리자 화면에서만 활성 밑줄 표시 | `evidence/t27/admin_data_status_panel.png`, `evidence/t27/nav_{chromium,webkit}_*.png`, `tests/test_t27_data_status_screens.py` |

### 4.5 시크릿 관리와 라이선스

- **시크릿**: 설정은 `pydantic SecretStr`, 오류 메시지는 `sanitize_error_message`, 키·URL은 로그에서 마스킹(`wa_mask`). `.env`·`*.tfvars`·`*.tfstate*`는 `.gitignore`, 예시는 `.env.example`만 커밋. 레포 밖 `~/.waralarm/`에 실제 값을 두고 `push_env.sh`는 **키 이름만** 출력하며 자리표시자를 거부한다. CI `gitleaks`(전 이력)와 `verify_all.py`의 `AIza` 스캔, 패키징 스크립트의 일반 clone 사본 스캔이 이중으로 막는다.
- **라이선스**: 프로젝트 MIT. 사용하는 Python 패키지·정적 자산(Leaflet BSD-2-Clause 등)·외부 피드 약관은 [`THIRD_PARTY.md`](../THIRD_PARTY.md)에 등재했다. 런타임 신규 패키지 0개 원칙, `psycopg`(LGPL-3.0)·`paramiko`(LGPL-2.1)는 동적 링크(pip 설치)로 사용.


---

## 5. 정량 성능 검증 (`k6` 부하 테스트 · 캐시 전/후 비교)

> 측정 오케스트레이터 및 스크립트: [`scripts/deploy/measure.sh`](../scripts/deploy/measure.sh) (`bench`) · [`scripts/loadtest/run_ncp_benchmark.sh`](../scripts/loadtest/run_ncp_benchmark.sh) · [`scripts/loadtest/k6_waralarm_loadtest.js`](../scripts/loadtest/k6_waralarm_loadtest.js)  
> - **Grafana 운영 대시보드 프로비저닝 (T27 Step 6)**: `deploy/ncp/lb-mon/grafana/provisioning/dashboards/waralarm.yml`과 `dashboards/waralarm-ops.json`("warAlarm 운영")을 Compose 볼륨으로 자동 프로비저닝한다. RPS(전체/인스턴스별), 상태 코드 분포, 5xx 비율, `/api/v1/map/incidents`(150 ms SLO)·`/api/v1/incidents`(300 ms SLO) p95 지연, `up{job="waralarm-api"}`(S1 페일오버), 지도 캐시 hit/miss 지표를 즉시 조회할 수 있다. *(참고: `worker` 컨테이너에는 `/metrics` 스크레이프 엔드포인트가 없어 LLM 패널은 `"web02 워커 메트릭 미수집"` 안내 텍스트 패널로 대체했다 — 워커 메트릭 수집을 위해서는 별도 메트릭 서버 및 ACG/UFW/scrape 변경이 필요해 이번 범위에서 제외.)* 실측 화면 캡처는 `[실측 대기]`.
> - **순차 전환 후 사전 상태 검증 (시험 전 혼합 상태 차단)**: `baseline`·`cache_on` 전환 시 `run_ncp_benchmark.sh`가 `vm-web01`, `vm-web02-data`, `vm-lb-mon` 3대를 **순차 전환**한 뒤, (1) `docker inspect` 런타임 환경/마운트 점검, (2) `vm-lb-mon` → 각 사설 API(`10.30.2.11:8000`, `10.30.2.12:8000`) 직접 HTTP 헤더 확인(두 업스트림 각각의 캐시 설정 개별 검증), (3) 외부 Nginx 엔드포인트 `VERIFY_HTTP_PROBES`(기본 12회) 종단 사전 프로브를 모두 통과해야만 `k6` 부하 시험을 시작해 **시험 전 혼합 상태를 차단**합니다.
>   - **양방향 전환 실패 복구·진단 정책**: `baseline` 전환/시험 중 실패 시 운영 안전 상태(`cache_on`)로 자동 롤백합니다(롤백 실패 시 3대 VM 진단 리포트 출력 후 수동 복구 안내). 반대로 `cache_on` 전환 중 실패 시에는 운영 트래픽의 캐시 OFF 자동 강등을 막기 위해 기본적으로 `baseline`으로 되돌리지 않고 즉시 3대 VM 실상태(`evidence/cluster_state_diagnostic.json`)를 점검·출력해 혼합 상태 및 수동 복구(`verify-state cache_on` → `switch cache_on`) 필요 상황을 알립니다(유지보수 창구에서 양방향 롤백이 필요하면 `ROLLBACK_CACHE_ON_TO_BASELINE=true` 선택 가능). 전환 진행 중에는 서비스 트래픽 비수신/유지보수 창구 사용을 권장합니다.  
> - **Redis L2 적중률 및 구간 처리량 실측 기준**: Nginx `proxy_cache`는 L1 `HIT`/`UPDATING`/`STALE` 응답 시 최초 업스트림 응답의 `X-Redis-Cache` 헤더를 최대 5초간 재전송하므로, `k6` 응답 헤더 기반 L2 지표(`waralarm_redis_cache_upstream_*`)는 **Nginx 캐시 미재전송 응답(`MISS`/`EXPIRED`/`BYPASS`/`OFF`)에 한해서만** 보조 참고하고, **공식 Redis L2 Hit Rate 및 구간 처리량은 Prometheus `war_alarm_map_cache_requests_total{outcome="hit"|"miss"}` / `war_alarm_http_requests_total`의 구간 증분(`before`/`after` 차분 및 평균 RPS)·`query_range` 시계열**을 기준으로 산출합니다.

| 측정 지표 | 캐시 OFF (`baseline`) | Nginx L1 + Redis L2 ON (`cache_on`) | 개선율 / 비고 |
| :--- | :--- | :--- | :--- |
| 처리량 (`RPS`, `http_reqs`) | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/map/incidents` `p95` 지연 시간 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/map/incidents` `p99` 지연 시간 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| HTTP 오류율 (`http_req_failed`) | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| Nginx L1 `X-Cache-Status: HIT` 비율 (`k6`) | `0% (X-Cache-Status: OFF 전수 검증)` | `[실측 대기]` | `[실측 대기]` |
| Redis L2 Hit Rate (Prometheus `war_alarm_map_cache_requests_total` 증분) | `0% (X-Redis-Cache: disabled 전수 검증)` | `[실측 대기]` | `k6`는 Nginx 비캐시 통과 응답(`waralarm_redis_cache_upstream_*`)만 보조 기록 |
| `vm-web02-data` DB/CPU 사용률 피크 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |

---

## 6. 장애 페일오버 및 백업·복구 드릴 (RPO / RTO 실측)

### 6.0 관측·알림 경로 (그림 8)

```mermaid
%% caption: [그림 8] 관측·알림 흐름 — api /metrics → Prometheus → Grafana · Alertmanager(placeholder 수신), 앱 알림은 별개 경로
flowchart LR
  subgraph srcs["수집 대상"]
    direction TB
    m["api #1 (web01) · api #2 (web02-data)<br/>GET /metrics :8000"]
    ne["node_exporter :9100 × 3<br/>(lb · web01 · web02-data)"]
    wk["worker · orchestrator<br/>/metrics 없음 = 미수집 (한계)"]
  end
  subgraph lbm["vm-lb-mon · 모니터링은 127.0.0.1 바인딩"]
    direction TB
    prom["Prometheus :9090<br/>scrape · evaluation 15s"]
    rules["alerts.yml 5규칙<br/>HostFilesystemUsage Warning · Critical<br/>WarAlarmApiDown (for 1m) · ApiHigh5xxRate (3m)<br/>RedisCacheErrors (2m)"]
    am["Alertmanager :9093<br/>group_wait 30s · repeat 4h"]
    ph["수신자: placeholder 웹훅 127.0.0.1:5001<br/>수신 서비스 없음 → 외부 전달 없음"]
    gf["Grafana :3000 · waralarm-ops<br/>차트 14개 + 텍스트 2개('LLM 패널 미수집' 안내)"]
  end
  m --> prom
  ne --> prom
  prom --> rules --> am --> ph
  prom --> gf
  subgraph appn["별개 경로 · 앱의 사건 알림"]
    direction LR
    ob["alert_outbox"] --> orch["orchestrator 발송"] --> tp["tinyproxy :8888"] --> wh["Discord · Telegram · Slack 웹훅"]
  end
```

> **출처**: `deploy/ncp/lb-mon/prometheus/prometheus.yml`(스크레이프 대상 `waralarm-api` 2개·`node` 3개, 15 s), `alerts.yml`(규칙 5개와 `for`), `alertmanager/alertmanager.yml`(수신자 `ops-webhook-placeholder` → `127.0.0.1:5001`), `lb-mon/docker-compose.yml`(포트 127.0.0.1 바인딩), `grafana/dashboards/waralarm-ops.json`(stat 6 + timeseries 8 + text 2). **읽는 법**: Prometheus 쪽 알람은 **`ALERTS`로만 확인**하고(S1), 사람에게 가는 Discord 알림은 앱의 `alert_outbox` 경로(그림 5)다. Alertmanager 외부 수신자 연결은 §10 한계로 남겼다.

### 6.1 API 서버 페일오버 실측 (`vm-web01` 중단 시)
- 절차: `MODE=failover`에서는 5초 Nginx 캐시가 적용된 `/api/v1/map/incidents`를 배제하고 **비캐시 업스트림 경로(`GET /api/v1/incidents?limit=20`, `GET /health/ready`)만 호출**하여 캐시 마스킹을 차단합니다. `k6`는 양 시나리오에서 HTTP 요청당(`status !== 200` 개별 판정) `waralarm_failover_failed_requests_total`과 `[FAILOVER_HTTP_FAILURE]`(요청 시작/완료 시각)를 기록하며, `run_ncp_benchmark.sh failover`는 `docker stop waralarm_web01_api` 시작·완료 시각(`fault_start_epoch_ms`, `fault_done_epoch_ms`), 장애 유지 중 주기 폴링(`prom_failover_poll_timeline.jsonl`), 종료 후 Prometheus `query_range`(`step=5s`), 구간별 인스턴스 요청 증분(`before→during`, `during→after`)을 `evidence/failover_drill_summary.json`으로 집계합니다.
- 보고·판정 기준:
  1. **무중단 전환 여부 (`zero_downtime_transition`)와 장애 구간 실패 분리**: 전체 실행 합계가 아니라 `[FAILOVER_HTTP_FAILURE]` 요청별 시각을 기준으로 **장애 주입 시작 이후 구간의 HTTP 실패 건수**(`fault_start_epoch_ms` 이후 `fault_window_failed_requests`)가 `0건`인지로 무중단 전환 여부를 판정합니다(장애 주입 전 워밍업의 일시 오류 `pre_fault_failed_requests`는 별도 분리 보고). 장애 구간 내 실패 발생 시 `fault_window_outage_rto_ms` 및 `fault_done_to_recover_ms`를 보고합니다.
  2. **장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간 (`post_stop_stabilization`, 무중단 전환 여부와 별도 결과로 분리 보고)**: `docker stop` 완료 이후 시작된 프로브(`probe_start_epoch_ms >= fault_done_epoch_ms`)만을 대상으로 연속 `RECOVERY_STREAK`(기본 5회) 성공을 판정하되, **첫 성공까지 시간**(`fault_done_to_first_ok_ms`)과 **5회 연속 성공 확인 완료까지 시간**(`fault_done_to_stabilized_confirmed_ms`)을 구분해 보고합니다. 지연 프로브(`> 500ms`) 역시 정지 중 구간(`during_stop_degraded_probe_count`)과 정지 완료 이후(`post_stop_degraded_probe_count`)를 분리 집계합니다.
  3. **Prometheus 관측 정확도(`0~15초` 양자화 오차)**: `deploy/ncp/lb-mon/prometheus/prometheus.yml`의 `scrape_interval`과 `evaluation_interval`이 모두 **15초(`15s`) 기준**이므로, `query_range` `step=5s`나 `10s` 폴링을 사용하더라도 `up == 0`·`10.30.2.12:8000` 전이 및 `ALERTS` 시각은 **실제 사건 시각 대비 최대 `+0~15초`의 관측 오차 범위**로 해석합니다(`WarAlarmApiDown` 발화는 추가로 `for: 1m` 대기 포함).
- 실측치:
  - **무중단 전환 여부 (`zero_downtime_transition` / `fault_window_failed_requests` / `pre_fault_failed_requests`)**: `[실측 대기]`
  - **장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간 (`fault_done_to_first_ok_ms` / `fault_done_to_stabilized_confirmed_ms`)**: `[실측 대기]`
  - **지연·중단 상세 (`post_stop_degraded_probe_count` / `during_stop_degraded_probe_count` / `fault_window_outage_rto_ms`)**: `[실측 대기]`
  - **Prometheus 타임라인 (`15s` 스크레이프·평가 기준 `0~15초` 관측 오차 포함 `up == 0` 전이, 구간별 `10.30.2.11`→`10.30.2.12` 증분·RPS, `WarAlarmApiDown` `pending`/`firing`·해제)**: `[실측 대기]`

```mermaid
%% caption: [그림 9] S1 — 부하 중 vm-web01 정지 페일오버 시퀀스 (T1~T7 = 시각 기록 지점)
sequenceDiagram
  autonumber
  participant K as k6 (운영자 PC)
  participant N as nginx (lb)
  participant A1 as api #1 (web01)
  participant A2 as api #2 (web02-data)
  participant P as Prometheus (15s)
  participant M as Alertmanager
  K->>N: 부하 시작 (/api/v1/incidents?limit=20 · /health/ready)
  N->>A1: least_conn
  N->>A2: least_conn
  Note over K,A2: 워밍업 FAULT_WARMUP_SEC = 20
  K->>A1: [T1] docker stop waralarm_web01_api (SSH, fault_start_epoch_ms)
  A1--xN: 연결 거부 또는 타임아웃 (proxy_connect_timeout 2s)
  N->>A2: proxy_next_upstream → 같은 요청 재시도 (tries 2)
  A2-->>N: 200
  Note over N: max_fails=2 · fail_timeout=10s → web01 10초간 제외 (web01 : web02 = 0 : 100 기대)
  Note over K: [T2] 정지 완료 fault_done_epoch_ms · [T3] 첫 성공 fault_done_to_first_ok_ms · [T4] 연속 5회 성공 fault_done_to_stabilized_confirmed_ms
  P->>A1: 스크레이프 실패 → [T5] up 0 첫 관측 (최대 +15 s 오차)
  P->>P: WarAlarmApiDown pending → (for 1m) [T6] firing
  P->>M: 알람 전달 (수신자 placeholder, 외부 전달 없음)
  Note over K,A1: 유지 FAULT_HOLD_SEC = 75
  K->>A1: docker start waralarm_web01_api
  P->>A1: 스크레이프 성공 → [T7] up 1 · 알람 해제
  K->>K: failover_drill_summary.json 집계 (zero_downtime_transition · fault_window_failed_requests)
```

> **출처**: `scripts/loadtest/run_ncp_benchmark.sh`(`FAULT_WARMUP_SEC=20`·`FAULT_HOLD_SEC=75`·`RECOVERY_STREAK=5`), `scenarios/S1_web01_down_under_load.md` §3·§5(타임라인 필드), `nginx.conf`(`upstream waralarm_api`의 `max_fails=2 fail_timeout=10s`, `proxy_next_upstream_tries 2`, `proxy_connect_timeout 2s`), `prometheus.yml`·`alerts.yml`(15 s, `WarAlarmApiDown for 1m`). T1~T7 값은 §6.1 실측치 칸이 채워질 때 같은 필드로 기입한다(`REPORT_FILL_MAP.md`).

### 6.2 암호화 오프사이트 백업·아카이브·격리 복구 드릴 (T26 자동화 반영)
- **절차 및 구현**:
  1. **SFTP 키 자동화 ([`scripts/deploy/setup_backup_sftp.sh`](../scripts/deploy/setup_backup_sftp.sh))**: 로컬 `~/.waralarm/sftp/` ed25519 키쌍 생성/재사용 → `vm-lb-mon`의 root 소유 `AuthorizedKeysFile`(`deploy/ncp/lb-mon/sshd/99-waralarm-sftp.conf` + `restrict` 옵션)에 공개키 등록 → `vm-web02-data` `/etc/waralarm/sftp/`(컨테이너 UID 10001 읽기 전용 마운트)에 비공개키·`known_hosts` 배치 후 `/incoming` 쓰기·삭제 실검증.
  2. **백업 오프로드 (`scripts/deploy/measure.sh backup` → `measure-backup.sh`)**: `orchestrator --job backup`이 `pg_dump` → HKDF/AES-256-GCM 암호화(`.enc`) → `.meta.json` 생성 → Paramiko SFTP Chroot 전송을 수행하고, `vm-lb-mon` `waralarm-archive.sh` 타이머(15분 주기)가 SHA-256 무결성 검증 후 `/var/backups/waralarm_archive`에 보관한다(보존 14일/최소 5개).
  3. **격리 복구 드릴 (`scripts/deploy/measure.sh drill` → `measure-drill.sh` + `drill_rowcount.py`)**: `deploy/ncp/web02-data/docker-compose.yml`의 opt-in `drill` 프로파일(`db-drill`, `127.0.0.1:5433` 바인딩, `mem_limit`)을 기동한 뒤 운영/드릴 클러스터 `system_identifier`를 각각 읽어 주입하고 `orchestrator --job restore_drill` + 10개 테이블 행 수 대조를 수행한 후 `EXIT` 트랩으로 드릴 컨테이너·볼륨을 자동 삭제한다(동일 클러스터 ID나 `war_alarm` DB 존재 시 `restorer.py`가 Fail-closed 거부).
- **RPO / RTO 산정 기준 (`scripts/deploy/measure.sh` 정의)**:
  - **RTO**: `orchestrator --job restore_drill` 단독 소요 시간(`DRILL_JOB_SECONDS`: 임시 드릴 DB 생성 → 암호문/평문 SHA-256 검증 → `pg_restore` → 카탈로그·권한 감사 → 드릴 DB 삭제까지; `db-drill` 컨테이너 기동 시간 `DRILL_DB_START_SECONDS`는 별도 보고, VM 완전 손실 시 재구축 시간은 [`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md) §4 참조).
  - **RPO (data)**: 드릴 시작 시각과 최신 백업 `created_at_utc`의 차이(`RPO_DATA_SECONDS`). **RPO (bound)**: `max(백업 주기, RPO data)`(`RPO_BOUND_SECONDS`, 백업 주기 기본 6시간).
- **실측치 (`evidence/measure/backup_<날짜>.txt`, `drill_<날짜>.txt`)**:
  - 백업 작업 소요(`BACKUP_JOB_SECONDS`) / 암호문 크기(`ciphertext_bytes`) / lb 사본 확인(`LB_COPY`): `[실측 대기]`
  - 복원 **RTO**(`RTO_SECONDS`, 드릴 DB 기동 시간 별도) / **RPO(data / bound)**: `[실측 대기]`
  - 행 수 대조(`ROWCOUNT_RESULT`) / 드릴 자원 정리(`CLEANUP`): `[실측 대기]`

```mermaid
%% caption: [그림 10] 백업·오프사이트·복구 드릴 흐름 — M1~M4 = RPO·RTO 측정 지점
flowchart TB
  subgraph w2["vm-web02-data · orchestrator 컨테이너"]
    b1["backup 잡 (주기 21600 s = 6 h)  [M1 BACKUP_JOB_SECONDS]<br/>pg_dump → AES-256-GCM (.enc) + .meta.json (SHA-256)<br/>로컬 보존 14일 · 최소 5개"]
    b2["SFTP 업로드 :22<br/>사용자 waralarm-backup · 키 인증 · chroot"]
    d1["restore_drill 잡 (기본 30일, 수동 measure.sh drill)<br/>최신 로컬 백업 사용  [M3 RPO]"]
    dd[("db-drill 임시 PostgreSQL<br/>127.0.0.1:5433 · 프로파일 drill")]
    d2["① 암호문 SHA-256 → ② 복호화 스트림 → pg_restore --jobs=1<br/>③ 카탈로그·권한 감사 → ④ 행 수 대조 (10개 테이블)<br/>⑤ 드릴 DB 삭제  [M4 RTO]"]
  end
  subgraph lb["vm-lb-mon"]
    inc["incoming/ (chroot · 추가 10 GB 볼륨)  [M2 LB_COPY]"]
    arc["waralarm-archive.timer (15분)<br/>SHA-256 검증 · 원자 이동 · 중복 제거"]
    ar[("waralarm_archive/<br/>보존 14일 · 최소 5개")]
    st["waralarm-stage-restore.sh --stage<br/>→ jail/restore (root:waralarm-backup 0440)"]
  end
  rec["VM 손실 시 실제 복구 경로 (수동)<br/>backup fetch-sftp (검증) → pg_restore<br/>드릴이 자동 검증하지 않는 구간"]
  b1 --> b2 -- "SFTP 22" --> inc --> arc --> ar
  b1 -. "backup_latest.json created_at" .-> d1
  d1 --> dd --> d2
  ar -. "수동" .-> st -.-> rec
```

> **측정 지점**: M1 `BACKUP_JOB_SECONDS` · M2 `LB_COPY`(incoming 또는 archive에서 백업 ID 확인, 10 s 간격 12회 폴링) · M3 `RPO_DATA_SECONDS` = 드릴 시작 − 백업 `created_at`, `RPO_BOUND_SECONDS` = max(21600 s, RPO data) · M4 `RTO_SECONDS` = `restore_drill` 잡 소요(`DRILL_DB_START_SECONDS`는 별도). **정직한 한계**: 드릴은 web02의 **로컬 최신 백업**을 복원한다. lb 오프사이트 사본은 `LB_COPY`로 도착만 확인하고, 거기서 꺼내 복원하는 경로(점선)는 문서화된 수동 절차다. **출처**: `src/war_alarm/orchestrator/scheduler.py`(백업·드릴 잡 주기), `config.py`(`backup_schedule_interval_sec=21600`, `restore_drill_schedule_interval_sec=2592000`, 보존 14일/5개), `backup/service.py`·`restorer.py`(검증 순서), `deploy/ncp/web02-data/scripts/measure-{backup,drill}.sh`, `scripts/deploy/measure.sh`(M2 폴링·RPO/RTO 정의), `lb-mon/scripts/waralarm-archive.sh`·`waralarm-stage-restore.sh`, `lb-mon/systemd/waralarm-archive.timer`(`OnUnitActiveSec=15min`), `cli.py`(`backup fetch-sftp`).

---

## 7. 운영 장애·보안 시나리오 재현 및 포스트모템 (`scenarios/`)

안내서 규칙(시나리오 2개 이상, 그중 하나는 S1 또는 S4)에 따라 **두 시나리오를 모두** 준비했다. 각 시나리오 문서에는 안내서 3장 필수 5항목(상황 · 대응 목표 · 재현/대응 절차 및 타임라인/전후 비교 · 증거 목록 · 포스트모템/설계 변경)이 모두 갖춰져 있고, 배포 당일에는 `scripts/deploy/go.sh s1` · `scripts/deploy/go.sh s4`로 실행·타임라인 집계를 수행한다. 안전 규칙(더미 시크릿만, 전용 브랜치는 폐기)은 각 문서 맨 위에 있다.

| ID | 문서 | 상황 | 목표 | 결과 |
| :-: | :--- | :--- | :--- | :--- |
| S1 | [`scenarios/S1_web01_down_under_load.md`](../scenarios/S1_web01_down_under_load.md) | 트래픽 중 `vm-web01` 정지 | 장애 구간 오류율 < 1 %, 무중단 전환(실패 0건), 안정화 ≤ 30 s | `[실측 대기]` |
| S1 확장 | 같은 문서 §8 | 워커 조용한 정지(silent stall): 현재 하트비트 기본 off, 워커 정지 알람 없음 → "대응 전" 기록, 개선안(하트비트 on + 알람 규칙)은 초안 | 대응 전 상태 기록 | `[실측 대기]` |
| S4 | [`scenarios/S4_dummy_secret_leak_and_egress.md`](../scenarios/S4_dummy_secret_leak_and_egress.md) | 더미 API 키 커밋 탐지 + 컨테이너의 비인가 도메인 아웃바운드 | gitleaks 탐지, 비인가 도메인 통과 0건, 폐기·로테이션 ≤ 10분 | `[실측 대기]` |

공통 규칙·도구·증거 저장 위치는 [`scenarios/README.md`](../scenarios/README.md)에 있다(`evidence/scenarios/s1_<날짜>/`, `s4_<날짜>/`).


```mermaid
%% caption: [그림 11] S4 — 더미 시크릿 커밋 탐지(A)·비인가 아웃바운드 차단(B)·폐기 로테이션(C) 시퀀스
sequenceDiagram
  autonumber
  participant G as go.sh s4 (운영자 PC)
  participant C as 임시 일반 clone
  participant L as gitleaks 8.21.2 (docker)
  participant X as waralarm_web02_api (web02)
  participant T as tinyproxy (lb :8888)
  participant I as 인터넷
  Note over G,L: A. 더미 키 커밋 탐지
  G->>C: git clone --no-hardlinks (워크트리 사용 금지)
  G->>L: 대조군 detect (기대: no leaks)
  G->>C: 브랜치 scenario/s4-dummy-secret + 무작위 더미 키 파일 커밋
  G->>L: detect --redact
  L-->>G: leaks found 1 (gcp-api-key) · exit 1 · 값 REDACTED
  G->>C: clone·브랜치 삭제 (main·원격에는 남지 않음)
  Note over G,T: B. 비인가 아웃바운드
  G->>X: SSH → curl -I https://example.org (HTTP(S)_PROXY 강제)
  X->>T: CONNECT example.org:443
  T-->>X: 403 (FilterDefaultDeny · Filtered 로그)
  G->>X: curl --noproxy (프록시 우회)
  X--xI: IGW·NAT 없음 + NACL/ACG → 타임아웃 (000)
  G->>X: curl -I https://www.who.int (대조군 · allowlist)
  X->>T: CONNECT www.who.int
  T->>I: 허용 도메인 통과
  I-->>X: 2xx/3xx
  G->>T: docker logs --since 5m → Filtered 줄 추출 (tinyproxy_filtered_log.txt)
  Note over G: C. 폐기 → push_env.sh web02 → compose up -d --force-recreate worker → rotation_timeline.md
```

> **출처**: `scenarios/S4_dummy_secret_leak_and_egress.md` §3.1~3.3, `scripts/deploy/go.sh`(`step_s4_gitleaks`·`step_s4_egress`·`step_s4_timeline`: 대조군 → 더미 키 → 탐지, curl 3줄 판정 `proxy 403`·`direct 000`·`allowed 2xx/3xx`), `tinyproxy.conf`(`FilterDefaultDeny Yes`, `ConnectPort 443/80`), `allowlist.txt`(`^www\.who\.int$` 포함, IP 리터럴 불허), `terraform/main.tf`(private 라우트 테이블에 IGW·NAT 없음). 더미 값은 실행 시 무작위로 만들어 화면·문서에 남기지 않는다.

---

## 8. 비용 분석 및 자원 정리

### 8.1 월 비용 추정 (⑦ 비용 구조)

산식: NCP 상용 `KR` 리전 공시 요금 기준(조회일: **2026-12-03**, 출처: [`https://www.ncloud.com`](https://www.ncloud.com) Server/Compute · Public IP · Object Storage 요금 안내, VAT 별도). 서버·Public IP는 월 정액과 시간제(`단가 × 730시간`)를 함께 적고, 월 추정 합계는 월 정액 기준으로 산정한다(1개월 미만 사용 시 일할/시간제 과금).

| 항목 | 수량 | 공시 단가 (VAT 별도) | 월 환산 (정액 기준) | 단가 출처 및 비고 |
| :--- | :-: | :--- | :--- | :--- |
| 서버 `c2-g3` (High CPU 2 vCPU/4 GB) — `vm-lb-mon`, `vm-web01` | 2 | 92원/시 · 월 66,240원 | **132,480원** *(시간제 730h: 134,320원)* | NCP Compute g3 요금표 (월 512 GB 기본 트래픽/대 포함) |
| 서버 `s2-g3` (Standard 2 vCPU/8 GB) — `vm-web02-data` | 1 | 115원/시 · 월 82,240원 | **82,240원** *(시간제 730h: 83,950원)* | NCP Compute g3 요금표 (월 512 GB 기본 트래픽 포함) |
| 블록 스토리지 `CB1` 합계 100 GB (30+10+20+40 GB) | 100 GB | 일반 SSD 참고 115.2원/GB-월 *(10 GB당 월 1,152원)* | **11,520원(참고)** · `[실측 대기 — 요금 계산기 최종 확인]` | KVM `CB1` 전용 단가는 배포 당일 요금 계산기에서 확인 |
| 공인 IP (`vm-lb-mon` 단일) | 1 | 5.6원/시 · 월 4,032원 | **4,032원** *(730h 환산: 4,088원)* | NCP Public IP 요금표 (30일 720h 기준) |
| Object Storage (`.tfstate` + 아카이브 참고) | < 1 GB | 저장 28원/GB-월(1 PB 이하), PUT/LIST 1만 건당 45원, GET 1만 건당 4원 | **≈ 28원** | NCP Object Storage 요금표 (VPC→OS 인바운드 무료) |
| 아웃바운드 트래픽 | 평시 `15 req/s × 응답 크기` | 인바운드 무료, 서버 기본(대당 512 GB×3) + 계정당 1 TB 무료 합산 후 초과 시 100원/GB(5 TB 이하) | **0원(추정)** *(실 응답 크기 `[실측 대기]`)* | 산식: `15 req/s × 20 KB(가정) × 86,400 × 30 ÷ 1024² ≈ 742 GB/월` → 무료 제공량 내 |
| **월 추정 합계** | | | **약 230,300원/월** *(CB1 제외 218,780원, VAT 포함 약 253,330원)* | 실습 1일(8시간 운영 후 `destroy`) 예상: `(92×2 + 115 + 5.6 + 스토리지 시간분) × 8h ≈ 2,560원` |
| **실제 청구액** | | | **`[실측 대기]`** | 배포 당일 NCP 콘솔 이용 요금 캡처 |

**사용자당 비용** = 월 추정 비용(`230,300원`) ÷ 가정 사용자 수 (실제 청구액 확정 시 재계산 `[실측 대기]`):

| 시나리오 | 사용자 수(§1.4 가정) | 사용자당 월 비용 (공시 요금 추정) | 실측 보정 |
| :--- | :-: | :--- | :--- |
| 평시 | 50명 | `230,300 ÷ 50` = **약 4,606원 / 인·월** | `[실측 대기]` |
| 위기(10배) | 500명 | `230,300 ÷ 500` = **약 461원 / 인·월** *(3-VM 고정비 동일)* | `[실측 대기]` |

**무료 외부 API 쿼터를 넘을 때**: Gemini 무료 티어는 일일 한도(`llm_daily_max_requests`, 호스트 단위 예산 캡)를 넘으면 **비용이 아니라 규칙 엔진 폴백**으로 바뀐다(오탐률 0/6 → 2/6, §9.3 `t14_deterministic` 행). 유료 전환 시에는 호출 수 × 토큰 단가가 월 비용에 더해진다(배포 기본값 `WAR_ALARM_LLM_ENABLED=false`로 비용 0원 유지). GFW·AISStream은 무료 키의 한도를 넘으면 해상 분석 카드가 "표본 부족"이 되고 수집 공백을 0으로 읽지 않는 커버리지 필터가 해당 구간을 제외한다(비용 증가 없음, 정보량 감소).

### 8.2 자원 정리
- **실습 종료 자원 정리 (`go.sh down` → `terraform destroy`)**: `[실측 대기 — 공인 IP 반납 및 버킷/상태 정리 캡처 기입 예정]` — 절차는 [`docs/DEPLOY_RUNBOOK.md`](DEPLOY_RUNBOOK.md) §0 및 §4의 10)번.

---

## 9. 하이브리드 AI 오탐 제거 · 4대 분야 글로벌 확장 및 자동 검증 아키텍처 (`T14`)

### 9.1 2-Tier 하이브리드 오탐 방어 및 제로 비용 LLM 연동 (`T14-0` ~ `T14-2`)
- **사전 배경**: 기존 규칙 기반 파이프라인은 본문에 `"포격"`, `"유해"`, `"미사일"`, `"서울"` 등이 포함되면 70년 전 6·25 전사자 유해 신원 확인, 마식령스키장 시찰 등 생활·선전 보도, 학술 포럼/브리핑의 배경 지명(`location_role="mentioned"`)까지 고위험 지도 마커·경보로 오탐하는 한계가 있었습니다.
- **2단계 방어 구조**:
  1. **Tier 1 (결정론적 안전망, 지연 0ms)**: `is_historical_or_memorial_article`, `is_non_security_lifestyle_article`, `infer_location_role`(`occurred_at`/`targeted`/`affected` vs `mentioned`/`none`) 및 `link_record_to_incident()`의 연결 레코드 위치 역할 집계를 통해 후속 `mentioned` 기사로 인한 기존 적격 사건 강등을 방지함.
  2. **Tier 2 (무료 Gemini REST 직접 호출 배치 분류기)**: 별도 AI SDK 의존성 추가 없이 기존 `httpx`만으로 Google Gemini Interactions API (`POST /v1/interactions`, `gemini-3.5-flash-lite`, `x-goog-api-key` 헤더 전송, `store=false`)를 호출함. 워커는 **3-Pass 비차단 패턴**(짧은 읽기 TX → DB TX 밖 배치 HTTP → 레코드별 커밋 TX)과 SHA-256 7일 디스크 캐시(`llm_cache_dir`), 호스트 단위 일일 예산 캡(`_daily_budget.json`), Gazetteer 역검증(`overlay.py`: 미등록 AI 제안 지명은 비활성 배경 지명을 승격시키지 못하도록 차단)을 적용함.
- **라이브 호환성 실측 (`scripts/verify_gemini_live.py`)**: 2026-11-20 실제 Google Gemini 무료 티어 계정 연동 검증에서 `https://generativelanguage.googleapis.com/v1/interactions` (`gemini-3.5-flash-lite`) 응답 시간 **`7,748ms`**, HTTP `200`, 한국전쟁 70년 전사자 유해 기사를 `is_active_risk=false` (`historical_event`)·평양 순안 탄도미사일 발사를 `is_active_risk=true` (`war_geopolitics`, `occurred_at`, `평양 순안 일대`)로 정확히 판정함을 확인함. (운영 환경 기본값은 `WAR_ALARM_LLM_ENABLED=false`로 안전하게 유지되며, `scripts/verify_all.py` 시크릿 스캔으로 `AIza` 리터럴 하드코딩을 원천 차단함.)

### 9.2 4대 위험 분야 통합 · 글로벌 무료 공식 피드 및 좌표 확장 (`T14-3` ~ `T14-4`)
- **평가·API·UI 통합 (`T14-3`)**: `RuleEvaluator`에 `AI_NON_RISK_EXCLUDED` / `NON_RISK_EXCLUDED` 가드를 추가하고, `cyber_security`·`finance_macro`·`disease_health` 활성 AI 사건을 최대 `HIGH` 상한까지 하이브리드 승격함. `IncidentListItemResponse`·`IncidentDetailResponse` 모두 `risk_domain`, `theater`, `location_role`, `ai_classification` 4개 필드를 노출하며, 대시보드 상황판(`dashboard.html`)과 상세 감사 카드(`#incident-ai-audit-card`)에서 **"정보 제공 전용 · 투자/종목 추천 아님"** 고지와 AI 판정 사유(`reason_ko`), 영향 분야(`affected_sectors`)를 투명하게 제공함.
- **글로벌 4대 분야 공식 무료 피드 4종 추가 & `tinyproxy` Allowlist 동기화 (`T14-4`)**:
  - `intl-who-news-rss` (`www.who.int`, 질병·보건), `us-cisa-advisories-rss` (`www.cisa.gov`, 사이버 보안), `us-fed-press-rss` (`www.federalreserve.gov`, 금융·거시), `intl-un-peace-security-rss` (`news.un.org`, 글로벌 분쟁·안보) 총 4개 무인증 공식 피드를 추가해 `DEFAULT_OSINT_SOURCES`를 14개(활성 12개 + 폐기 2개)로 확장하고 (T14-4 시점 값이며 **현재 코드·로컬 DB는 30개(활성 27, 공식 11)**, 부록 A.2 참조), `deploy/ncp/lb-mon/tinyproxy/allowlist.txt`에 4개 정규식을 1:1 반영함.
- **2계층 글로벌 전략 좌표 가제티어 & 지도 뷰포트 전환**: 기존 `KOREA_THEATER_GAZETTEER`(한반도 WGS84 경계·Wikidata 감사 보존)와 분리된 `GLOBAL_STRATEGIC_GAZETTEER`(해상 초크포인트 6곳 + 글로벌 분쟁·정책 거점 12곳, 총 18곳)를 신설하고, `is_theater_filter_applicable()`에서 글로벌 초크포인트 단독 언급으로 한국 관련 필터가 우회되지 않도록 보호함. 대시보드 `Leaflet` 지도는 `minZoom: 2` 및 **한반도 / 글로벌** 원클릭 전환 버튼을 제공함.

### 9.3 오탐률 개선 실측 (`measure_t14_false_positive_reduction.py`) 및 자동 검증 스택 (`T14-5`)

> 측정 스크립트: [`scripts/measure_t14_false_positive_reduction.py`](../scripts/measure_t14_false_positive_reduction.py) · 결과 JSON: [`scripts/output/t14_false_positive_benchmark.json`](../scripts/output/t14_false_positive_benchmark.json) (오프라인 16건 적대적·4대 분야 벤치마크 + 실수집 `yonhap_northkorea_83.xml` 83건 대조, AI 모드는 `httpx.MockTransport` 기반 오프라인 재현)

| 비교 모드 | 오탐 트랩 지도 노출 (`map_eligible`) | 전체 오탐·오경보율 (지도 또는 비-INFO) | 실제 위기 지도 재현율 (위치 포함) | 4대 분야 비물리 지표 정확도 |
| :--- | :--- | :--- | :--- | :--- |
| **`pre_t14_baseline`** (T14 이전 기준선) | `4/6` (**`66.7%`**) | `5/6` (**`83.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_deterministic`** (T14 규칙 안전망, `LLM OFF`) | `0/6` (**`0.0%`**) | `2/6` (**`33.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_hybrid_gemini`** (T14 규칙 + Gemini AI 오버레이) | **`0/6` (`0.0%`)** | **`0/6` (`0.0%`)** | **`6/6` (`100.0%`)** | **`4/4` (`100.0%`)** |

> ※ **T19 이후 재측정**(`evidence/t14_benchmark_after_t19.txt`): 회고 기사 규칙 보강(`1952년 기록 편지 … 당시 … 상황 회고`류를 결정론적으로 제외)으로 하드스킵 2→3, LLM 호출 14→13이 되었고 `t14_deterministic`의 지도 노출이 `1/6`→`0/6`, 오경보가 `3/6`→`2/6`로 개선되었다. 기준선·결정론 행의 4대 분야 정확도는 재측정 실제값(`3/4`)으로 정정했다. 하이브리드 행은 변동이 없다.

- **오프라인 `yonhap_northkorea_83.xml`(83건 실기사) 대조**: `historical_event` 1건·`non_security_lifestyle` 2건·`digest_article` 3건·`non_event_report` 4건·`location_unknown` 7건·`non_security_type` 61건을 결정론적으로 선별하고 실제 위기 사건 5건만 지도에 유지함.
- **5-Gate 자동 검증 파이프라인 (`scripts/verify_all.py`)**: `ruff` 린트(보안 `S` 규칙 포함), `mypy` 정적 타입 검사, `AIza` 시크릿 리터럴 스캔, `pytest` 전체 비-PG 스위트(Hypothesis 속성 기반 불변량 테스트 5종 포함), `scripts/run_local_mock.py --smoke` 오프라인 E2E 스모크 테스트를 단일 명령으로 자동 실행·기록함.
- **오픈소스·외부 API 라이선스 준수 (`THIRD_PARTY.md`)**: 신규 런타임 Python 패키지 `0개` 추가 원칙을 유지했고, 개발 검증 도구(`ruff`, `mypy`, `hypothesis`) 및 신규 무료 공개 피드 4종·Gemini API 약관 출처를 [`THIRD_PARTY.md`](../THIRD_PARTY.md)에 전수 등재함.

---

## 10. 알려진 한계

- **Alertmanager 외부 수신자 없음 (도식 대조 중 발견)**: `deploy/ncp/lb-mon/alertmanager/alertmanager.yml`의 수신자는 `ops-webhook-placeholder`(`http://127.0.0.1:5001/alertmanager-placeholder`)뿐이고 이를 받는 서비스가 없다. 따라서 Prometheus 알람(`WarAlarmApiDown` 등)은 `ALERTS`와 Grafana "Alerts firing"에서만 보이고 Discord 등으로 **나가지 않는다**(사건 알림은 앱의 `alert_outbox` 경로로 별개). 수신자 연결은 시크릿(웹훅 URL)과 egress 확인이 필요해 이번 범위 밖으로 두고 사람이 결정한다(그림 8).
- **하루에 걸쳐 보도된 단일 사건의 분할**: 인제스트 링커 시간 창이 2시간이고 병합 기준(동일 제목·엔티티 서명·제목 유사도 ≥ 0.55)이 보수적이라, 하루에 걸쳐 보도된 하나의 사건(예: 울릉도 러시아 군용기 접근)이 여러 사건으로 남을 수 있다(로컬 데이터 dry-run에서 해당 사건군은 병합되지 않음). 사건 삭제를 동반하는 기준 완화는 회귀 위험이 커서 보류했다. 향후 개선: 삭제 없는 '관련 사건 묶음' 표시.
- **보수적 이견 정책 (최근 7일 이견 13건, `T27` 점검)**: 공식 출처 등의 규칙 `HIGH` 판정은 LLM이 단독으로 삭제하지 못하게 했다(미탐 방지). 대신 `CRITICAL`이 아니면 알림 발송만 보류(`dispatch_held=ai_dissent`, 검토 필요)하고 `caution` 상한으로 지도에 남긴다(`CRITICAL`만 "AI 이견" 표시와 함께 발송). 최근 7일 스캔(`evidence/t27/name_false_positive_scan.txt` B·C절)에서도 규칙이 `HIGH`이고 LLM이 `"비위협·과거·생활"`로 이견을 낸 **13건**(해킹·랜섬웨어·산불 키워드 등)이 `caution`으로 지도에 잔류했다. 이는 키워드 오류가 아니라 **미탐 방지를 우선한 '보수적 이견 정책'** 의 의도된 트레이드오프이며, 반대로 규칙 오탐이 출발점인 경우 이견 정책만으로 지도 노출을 거르지 못하므로 규칙 단계의 단어 경계 가드(`strip_figurative_crisis_metaphors`)로 원천 차단한다.
- **허브 대표점 중첩 (최근 7일 11곳)**: 최근 7일 지도 좌표 감사(`evidence/t27/map_audit_7d_after.txt`)에서 동일 ~1 km 셀에 3건 이상 마커가 겹친 지점이 **11곳** 확인됐다(호르무즈 12건, 서울 7건, 강릉 6건, 런던·워싱턴 각 5건 등). 세부 좌표가 없는 기사를 도시·초크포인트 허브 대표점으로 매핑하는 설계의 구조적 한계다(허브가 구체 지명을 대신하되 지명사전 미검증인 14건은 `needs_review=true` "좌표 미검증" 표시로 완화; 향후 마커 클러스터링 UI 검토).
- **기관 소재지 좌표 매핑 및 배경 지명 불일치**: 사이버 보안·정책 공지처럼 물리적 발생지가 없는 사건 7건(`#4555`, `#4813`, `#5036`, `#6114`, `#7980`, `#8537`, `#8947`)이 발표·관련 기관 소재지(서울·전남 등) 좌표로 표시된다. 또한 제목 지명과 마커 지명이 다른 사례 23건(대부분 배경·추정 지명)과 한반도 범위에 모스크바 마커가 매핑된 북한-러시아 보도 1건(`#4734`)이 남아 있어, 향후 비물리 사건의 비지리 목록 분리 정책을 검토해야 한다.
- **링커의 지역 편중과 무관 기사 병합 (T24 발견)**: 사건 링커 점수는 지역(0.7)·시간·유형이 크고 제목 유사도 비중이 작아, 같은 지역(예: 경북)의 무관한 기사가 한 사건에 병합될 수 있다(사건 #4216: 선거법 기사에 행안부 재난문자 교육 기사 2건이 제목 유사도 0.02~0.08로 병합). 정정 연결(대상 선택)과 정정 판정은 T24에서 고쳤지만 **병합 기준 자체는 바꾸지 않았다**(사건 삭제를 동반하는 변경은 회귀 위험이 커서 보류). 실DB에는 이전 오탐으로 붙은 정정 표시 9건이 남아 있고 정리 여부는 사람이 결정한다(`evidence/t24/stale_flags_real_db.txt`).

---

## 11. 창의·상용화 (⑦)

### 11.1 문제 선택과 차별점

일반 뉴스 앱은 **기사 단위**, 재난문자는 **발령 단위**다. WarAlarm은 **사건 단위**로 묶고, 출처 수·검증 상태·정정 여부·센서 맥락을 한 화면에 보여 준다. 아래 기능은 모두 로컬 실제 데이터로 촬영한 최종 화면(`evidence/ui_final/`, 코드 `release-2026-12-rc1`, 이후 `rc2`와 화면 구성 동일)과 함께 설명한다.

| 차별점 | 무엇이 다른가 | 화면 | 구현 위치 |
| :--- | :--- | :--- | :--- |
| **GPS 교란 지수** | 공개 ADS-B 신호의 위치 정확도 저하 비율(최근 6시간 표본)을 평시 7일 중앙값과 비교해 "×0.8" 같은 배율로 보여 줌. 교란 의심이어도 자동 알림은 보내지 않음 | KPI 줄 `01_dashboard_first_screen.png`, 분석 탭 `08_analysis_maritime.png`, 센서 탭 `07_sensor_tab_gps_jamming.png` | `web/sensor_insight.py`, `web/router.py`, `telemetry_snapshots` |
| **사건 전후 센서 맥락 카드** | 사건 상세에서 발생 전후의 센서(군용기·GPS 저정밀 등) 변화를 표로 제시 → "그때 주변에서 무슨 신호가 있었나" | `06_incident_detail_sensor_context.png` | `incident_detail.html` `#incident-sensor-context` |
| **해상 동향 분석(커버리지 필터)** | 서해 중국어선 조업시간·다크 선박 비율·유조선 통항·연안 AIS를 4카드로. **수집이 없던 구간을 0으로 읽지 않고** 커버리지(예: 7일 수집률 90 %)로 걸러 "표본 부족"으로 표시 | `08_analysis_maritime.png` | `GET /api/v1/analysis/maritime`, `maritime_panel.js` |
| **정정 보도 2분류** | `경보 문자 정정`(문자가 잘못, 사건은 실제 → 알림 유지)과 `정정 보도`(사건 부인 → 알림 억제·마커 흐림)를 구분. 정정 보도가 새 사건으로 오인돼 알림이 나가는 것을 막고, 반대로 실제 사건의 알림을 억제하지 않음 | `04_correction_badges.png`(경보 문자 정정), `04b_correction_badge_real_db.png`(정정 보도) | `pipeline/normalizer.py`, `db/repositories.py`(T24 오탐 수정 포함) |
| **AI 이견 정책** | 룰은 위험인데 AI는 비위험일 때, 공식 출처의 룰 판정은 AI가 단독 삭제하지 못하게 하고(미탐 방지) CRITICAL이 아니면 발송을 보류해 사람이 검토. CRITICAL만 "AI 이견" 표시와 함께 발송 | `05_ai_dissent_review.png`, `05b_operator_review.png` | `engine/`, `dispatch_held=ai_dissent` |
| **사건 묶음("관련 보도 N건")** | 같은 사건의 재보도를 삭제 없이 접어서 표시 | `03_incident_group_expanded.png` | `web/display.py`(`group_incident_items`) |
| **관리자 전용 데이터 진단 패널 (T27 Step 5·7)** | 공개 상황판은 중립 문구(0건/일시 오류 구분, 기존 마커 유지)만 표기하고, HTTP 실패·`X-Request-ID`·출처별 `last_success_at`(15분 초과 경고색)·24h 사건 수는 `require_admin` 보호 `/admin` 패널에만 격리 | `evidence/t27/admin_data_status_panel.png`, `evidence/t27/nav_*.png` | `web/router.py`, `dashboard.html`, `admin.html` |
| **부분 문자열 오탐 가드 & 7일 지도 감사 (T27 Step 8·9)** | "불교전통"·"학교전담"의 부분 문자열 `교전` 매치를 한글 단어 경계 가드로 차단(실제 제목 3건+정상 복합어 7건 회귀 테스트). 7일 364건 지도 감사에서 국가 허브 대리 매핑 14건→0건(`needs_review=true` "좌표 미검증" 표기) | `evidence/t27/map_7d_{korea,global}.png`, `evidence/t27/map_audit_7d_after.txt` | `pipeline/normalizer.py`, `web/router.py` |
| **한반도 긴장도 지수 v1** *(T28 반영 예정)* | 기존 뉴스+센서 6개 하위 지표를 확률·예측이 아닌 **규칙 기반 이상 신호 교차 확인** 단계로 결합하고, 부족한 지표는 제외·표시 (`docs/report_inbox/T28_tension_index.md` 대기) | `[T28 inbox 반영 대기]` | `docs/report_inbox/` 반영 예정 |

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ui_final/01_dashboard_first_screen.png" alt="WarAlarm 상황판 첫 화면" />
    <figcaption>[화면 1] 공개 상황판(24h 기본) — 지도 정밀도 마커·GPS 교란 지수·사건 목록</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t27/admin_data_status_panel.png" alt="관리자 콘솔 데이터 상태 패널" />
    <figcaption>[화면 2] 관리자 전용 데이터 상태 패널 — API 실패(X-Request-ID)·출처 신선도·24h 사건 수</figcaption>
  </figure>
</div>
<div class="fig-grid-2">
  <figure>
    <img src="../evidence/t27/map_7d_korea.png" alt="7일 한반도 지도 감사" />
    <figcaption>[화면 3] 최근 7일 한반도 범위 지도 (T27 Step 9 감사 후)</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t27/map_7d_global.png" alt="7일 글로벌 지도 감사" />
    <figcaption>[화면 4] 최근 7일 글로벌 범위 지도 (허브 미검증 14건 needs_review 표시)</figcaption>
  </figure>
</div>

> **T28 한반도 긴장도 지수 · 확장 후보 자리 (`docs/report_inbox/T28_tension_index.md` 반영 예정)**: T28 작업 완료 후 본 절에 지수 설계 원칙("확률·예측이 아닌 교차 확인"), 6개 하위 지표 규칙 표, 로컬 7일 재생 결과 요약, 실배포 수치(`[실측 대기]`), 그리고 향후 확장 후보(항행경보·NOTAM 수집기)를 반영한다.

**한계(숨기지 않는다)**: ① **공개 신호만 집계**한다 — 러시아·중국·북한 군용기는 ADS-B를 켜지 않아 GPS 지수·군용기 수에 포함되지 않으며, 지수가 낮다고 교란이 없다는 뜻이 아니다(화면 하단에도 같은 문구). ② 해상 데이터는 AIS/GFW 보고 지연이 있고 표본이 작으면 배수·z 값을 숨긴다. ③ 사건 링커가 지역 점수 중심이라 무관한 기사가 한 사건에 섞일 수 있다(§10, ai-log 사례 17). ④ 룰/AI 모두 오분류 가능하므로 알림은 "검토 필요"와 출처 링크를 함께 제공한다.

### 11.2 비용 구조

NCP 3-VM + 블록 스토리지 `CB1` + 공인 IP 1개 + Object Storage + 트래픽의 공시 요금 기반 월 비용 추정(**약 230,300원/월**, 평시 50명 기준 약 4,606원/인·월, 위기 500명 기준 약 461원/인·월)과 무료 API 쿼터 초과 시 영향은 **§8.1**에 있다(`CB1` 요금 계산기 최종 대조 및 실제 청구액은 `[실측 대기]`).

### 11.3 정보 제공 전용 · 개인정보

종목·투자 추천을 일절 하지 않고 사실·출처·영향 분야만 제공한다("정보 제공 전용 · 투자/종목 추천 아님" 고지, §9.2). 사용자 계정·위치·행동 정보를 수집하지 않는다(대시보드 필터는 브라우저 `localStorage`에만 저장). 알림 채널 주소(웹훅)는 운영자 설정이며 화면에 노출하지 않는다(`11_admin_console.png`은 촬영 전 비밀 패턴 검사 0건).

### 11.4 규모가 커질 때 바뀌는 점과 위험

**병목 순서(10배 성장 시)**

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

## 12. AI 활용 (⑥)

### 12.1 역할 분담 · 사전 지침 · 과제의 "지킬 것" 준수 ([`ai-log.md`](../ai-log.md) §0)

AI는 자유롭게 코드를 생성한 것이 아니라 **역할 분담과 지시서(작업 문서)가 정한 틀 안에서** 일했다. 전체 기준은 [`ai-log.md`](../ai-log.md) §0과 [`wiki/PROJECT_GUIDELINE.md`](../wiki/PROJECT_GUIDELINE.md)에 고정되어 있다.

1. **역할 분담 (`ai-log.md` §0.1)**:
   - **설계·리뷰 세션**: 코드 감사·과제 요건 대조, 지시서(`docs/T18~T29`) 작성, 개발 세션 완료 보고 교차 검토·병합 판단, 에러 해석(실제 키·env 열람, push·태그 금지).
   - **개발 세션**: 지시서 범위 내 구현·테스트·문서, 통과 게이트 실행, 완료 보고 작성(실제 NCP 접속, `apply/destroy`, main 병합·push 금지).
   - **사람(본인)**: 요구사항·우선순위 결정, 지시서 승인, diff·게이트 확인 후 병합·push·태그, 키 발급과 `~/.waralarm/` 작성, `terraform plan/apply/destroy`, 브라우저 실화면 확인, 배포·측정 실행.
2. **사전 지침 구조 (`tasks/T04~T13`, `docs/T18~T29`)**: 모든 지시서가 **목적·빈틈 → 절대 하지 말 것(작업 규칙) → Step별 To-Do(스펙) → 통과 게이트(완료 기준) → 완료 보고 양식** 순서로 고정되어 있고, [`wiki/SESSION_HANDOFF.md`](../wiki/SESSION_HANDOFF.md)·[`wiki/DECISIONS.md`](../wiki/DECISIONS.md)로 세션 간 맥락을 인계했다.

| 지시서 구성 | 역할 | 예시(`docs/T23_DEPLOY_PIPELINE_AND_RUNBOOK_TASK.md`) |
| :--- | :--- | :--- |
| 목적·시작 조건 | 범위와 선행 단계 | "T22 Step 1 태그 이후", "배포 스크립트와 당일 런북" |
| **현재 빈틈(점검 결과)** | 사실 기반 출발점 | 이미지 반입 경로 없음, 경로 불일치(`/opt/waralarm` vs `/home/ubuntu`), 맥 arm64 vs VM x86_64 |
| **절대 하지 말 것** | 작업 규칙 | 실제 NCP 접속·`apply/destroy` 금지, 실제 키·IP를 파일에 쓰지 않기, main 병합은 사람이 승인 |
| Step별 To-Do + 체크박스 | 스펙 | 스크립트별 입력·출력·`--dry-run`·마스킹 요구 |
| **통과 게이트** | 완료 기준 | `bash -n`/shellcheck, dry-run, 키 누락 검사 테스트, amd64 빌드, 회귀 테스트 |
| 완료 보고 양식 | 증거 제출 | 커밋 해시, 스크립트 목록, 검증 결과, 사람이 준비할 것 |

3. **과제의 "지킬 것" 준수 내역 (`ai-log.md` §0.3)**:

| 규칙 | 실제 운영 및 사실 확인 |
| :--- | :--- |
| API 키·비밀번호·tfvars 비입력 | **준수.** NCP 키·env는 저장소 밖 `~/.waralarm/`에 본인만 입력. 스크립트는 값을 출력하지 않고(`push_env.sh --check-only`는 키 이름만), 증빙은 `mask()`로 IP·`ncp_iam_`·홈 경로를 가렸다. |
| 자동 실행·자동 승인 끄기 | **부분 준수.** 개발 세션은 파일 편집과 로컬 테스트 실행을 자동 승인으로 두고, **커밋·push·중요 결정만 사람에게 확인받도록** 운영했다. 보완 통제: ① NCP 접속·`apply/destroy` 지시서 금지(사람 직접 실행), ② main 병합 전 diff·게이트·설계 세션 교차 리뷰, ③ push·태그 사람 직접 실행. |
| 결과물 직접 확인·설명 | **준수.** §12.2 검증 도구 + §12.3 오류 사례 20건으로 근거를 남겼다. |

### 12.2 결과 확인 방법

| 방법 | 무엇을 확인하나 | 증거 |
| :--- | :--- | :--- |
| `verify_all.py` | ruff·mypy·시크릿 스캔·pytest·E2E 스모크(+선택 UI 점검)를 한 명령으로 | `scripts/output/verification_summary.md` |
| PostgreSQL 포함 pytest | SQLite로는 안 보이는 PG 동작(skipped 0 강제) | 917 passed, 0 skipped |
| 교차 브라우저 점검 | Chromium·WebKit에서 잘림·콘솔 오류·외부 요청 | `evidence/ui_final/13_crossbrowser_table.txt` |
| **사람의 브라우저 확인** | 실제 화면·타일·모바일 확인(스크린샷 직접 확인) | `evidence/ui_final/` |
| 탐침 스크립트 | 동작 가설을 직접 검증: `verify_state_lock.sh`(원격 상태 잠금), `evidence_admin_lockdown.sh`, `ui_crossbrowser_check.py`(수정 전 코드에서 8/12로 실패해 점검 자체가 버그를 잡음을 확인) | `evidence/infra/`, `evidence/ui_t21/` |
| 이중 검증 | 같은 결과를 두 방법으로: 일반 clone 사본에서 gitleaks 재실행, dry-run 전후 비교(`evidence/t24/`) | ai-log 사례 3·17 |

### 12.3 AI가 틀린 사례 (대표 3건 + 배포 검증 교훈, 전체 20건은 [`ai-log.md`](../ai-log.md))

| 사례 | AI가 틀린 것 | 어떻게 발견했나 | 조치·재발 방지 |
| :--- | :--- | :--- | :--- |
| [사례 3](../ai-log.md) | CI의 Checkov 입력 키 오타(`external_checks_dirs`)로 **커스텀 보안 정책 4종이 무음 스킵**, gitleaks를 이력 전체에 사전 실행하지 않아 push 후 CI 실패 | 첫 push 후 GitHub Actions 실패(Run `43413048729`)와 정책 실행 수 확인 | 입력 키 수정, 이력 전체 사전 스캔 절차화, 오탐 5건만 fingerprint 등록 |
| [사례 14](../ai-log.md) | 보안 헤더 `Referrer-Policy: no-referrer`가 **OSM 타일 정책 위반**(403)을 일으킴. 처음엔 "브라우저별 CSS 차이"로 **오진단**했다가 철회 | 크롬 강력 새로고침에서만 재현, 사파리는 캐시 덕에 정상 | `strict-origin-when-cross-origin`으로 조정, 타일 URL 설정화, 교차 브라우저 점검 도입 |
| [사례 17](../ai-log.md) | 정정 연결이 "같은 지역 + 유형"만 보고 무관한 사건 9건에 정정 배지를 붙임. **원인도 처음엔 정규식 탓으로 오진**(실제 원인은 대상 선택·후속 보도 오분류) | `recheck-corrections` dry-run 전후 비교와 `incident_sources` 연결 로그 | 정규식·대상 연결 모두 수정, 회귀 테스트 13건, 실DB 잔여 표시는 사람이 결정 |

> 전체 **20건**(사례 1~20)에는 위 3건 외에도 `verify_state_lock.sh` Tcl 대괄호 문법 오류로 `.tflock`이 남아 `force-unlock` 복구한 건(사례 15~16), CI 공유 러너 `<50 ms` 벽시계 단언 실패(사례 18), `web02.env` DB 사용자명 `waralarm` vs 코드 하드코딩 `war_alarm` 불일치(사례 19), `deploy/` 변경 후 태그 미재발행으로 설정 누락 위험(사례 20) 등 실배포 직전에 잡아낸 사례가 포함돼 있다.

---

## 13. 회고 (뼈대 — 내용은 사람이 채운다)

| 구분 | 질문 | 작성 |
| :--- | :--- | :--- |
| **잘한 점** | 설계 우선순위 대비 가장 효과적이었던 아키텍처 결정은 무엇이며, 어떤 검증 절차가 실제 장애·오탐을 막았는가? | `[사람이 작성]` |
| **아쉬운 점** | 일정·범위·품질에서 아쉬웠던 점은 무엇이며, 실측 단계 이전에 미리 확인했어야 할 문제는 무엇인가? | `[사람이 작성]` |
| **AI와 일하며** | AI의 오류(사례 1~20)를 어떤 신호로 발견했고, 사전 지침과 통과 게이트 중 도움이 된 것과 부족했던 것은 무엇인가? | `[사람이 작성]` |
| **다음에 바꿀 점** | 같은 시스템을 처음부터 다시 구축한다면 무엇을 가장 먼저 바꾸겠는가? (예: DB 이중화, 워커 알람, 링커 기준) | `[사람이 작성]` |
| **실측 후 놀란 점** | NCP 실배포·부하(`k6`)·장애 페일오버·백업 복구 실측에서 사전 가정과 달랐던 점은 무엇인가? | `[실측 후 작성]` |

---

## 부록

### A.1 Checkov 스킵 7건 상세 사유 (소스의 `#checkov:skip` 주석)

| 규칙 | 건수 | 사유 | 수용 근거 |
| :--- | :-: | :--- | :--- |
| `CKV_NCP_22` | 1 | 사설 라우트 테이블 연결 오탐: `ncloud_route_table.private`이 IGW/NAT 경로를 의도적으로 두지 않아 직접 인터넷 아웃바운드를 막는다 | 보안 설계의 일부(오탐) |
| `CKV_NCP_23` | 1 | 공인 IP 1개는 `vm-lb-mon`(엣지 리버스 프록시)에만 의도적으로 할당. web01/web02는 공인 IP 없음 | 커스텀 정책 `CKV_NCP_WARALARM_3`이 단일 바인딩을 강제 |
| `CKV_NCP_25` | 1 | 엣지 ACG의 80/443 인바운드는 TLS 리다이렉트·HTTPS 수신용이며 SSH 22는 `admin_ssh_cidr`로 제한 | 공개 서비스에 필수 |
| `CKV_NCP_3` | 1 | lb의 아웃바운드 80/443 `0.0.0.0/0`은 tinyproxy allowlist 컨테이너가 동적 CDN IP로 나가기 위해 필요. 내부 네트워크와 호스트 apt는 tinyproxy를 우회할 수 없음 | allowlist가 실제 통제 |
| `CKV_NCP_6` | 3 | NCP `createServerInstances`는 `is_encrypted_base_block_storage_volume`을 RHV 이미지에서만 지원. KVM(g3/CB1)에서 설정하면 생성 실패 | **위험 수용**(N1-a: 공개 출처 수집 데이터만 저장, 백업 `.enc`는 별도 암호화), OPERATIONS §6.2 |

### A.2 문서 일관성 점검 및 `report_inbox` 반영 현황 (2026-12-03)

REPORT·README·`wiki/OPERATIONS.md`·`scenarios/` 간 숫자·정책을 대조했다.

| 항목 | 문서 A | 문서 B | 일치? | 조치 |
| :--- | :--- | :--- | :-: | :--- |
| RPO / RTO | REPORT §1.3·§6.2: ≤ 6h / ≤ 30min | OPERATIONS §3: ≤ 6h / ≤ 30min | 일치 | — (OPERATIONS의 RTO 단계표는 단일 VM 기준 → 3-VM은 런북 §4·§5 참조) |
| 503 fail-closed(관리 표면) | REPORT §4.1, `evidence_admin_lockdown.sh` | README 주요 구성요소·보안 요약 | **일치(해소)** | README에 503 fail-closed 명시(T29 Step 5) |
| 설계 우선순위 | REPORT §1.1: 1순위 가용성, 2순위 성능 | OPERATIONS 지표표 | 일치 | — |
| T14 오탐률 수치 | REPORT §9.3 표 | `evidence/t14_benchmark_after_t19.txt`, `scripts/output/t14_false_positive_benchmark.json` | 일치 | — |
| 출처 수 | REPORT §1.4·§9.2 주석: **30개(활성 27, 공식 11)** | 코드 `seed.py`(30)·로컬 DB(`sizing_output`): 30 / 활성 27 / 공식 11, README 30개 | **일치(해소)** | README 27·89행의 구버전 "10개"를 "30개(활성 27·폐기 3)"로 정정(T29) |
| 시딩 대상 문구 | OPERATIONS §5 cheat sheet: "대상 10종" | 코드 30종 | **미해소(이력)** | OPERATIONS 역사적 cheat sheet는 미수정 — 실제 수는 `sources` 테이블 기준 |
| web02 서비스 구성 | REPORT §2.1 표: `collector` 삭제 | `deploy/ncp/web02-data/docker-compose.yml` | 일치 | T22에서 REPORT §2 표 정리 완료 |
| Alembic 범위 | README: `0001`~`0013` | `migrations/versions/`: `0001`~`0013` | **일치(해소)** | README 전면 동기화 완료 |
| 테스트 통과 수 및 파일 수 | README: `test_*.py` 51개, PG 포함 `917 passed, 0 skipped` | `tests/test_*.py` 51개, REPORT §4.3 `917 passed, 0 skipped` (`PROJECT_STATUS.md` `469 passed`) | **일치(해소)** | README `23개`·`768/469` 정정, `PROJECT_STATUS.md`는 날짜가 박힌 이력 문서라 미수정 |
| 배포 경로 | OPERATIONS §4: `/opt/waralarm` | `run_ncp_benchmark.sh`·`go.sh`: `/opt/waralarm` | 일치 | T23에서 통일 완료 |
| 이미지 배포 대상 | REPORT §3: `release-2026-12-rc4` | 런북·README·`scenarios/S1·S4`·`go.sh`·`ship_image.sh` | 일치 | rc3 → rc4 변경 반영 (해시만 `[태그 후 기입]`) |
| CB1 총 용량 | REPORT §2 표: 30+10+20+40 = 100 GB | `terraform/outputs.tf` `total_cb1_storage_gb` | 일치 | — |
| 정정 분류 설명 | REPORT §11.1 | `normalizer.py`(T24 이후) | 일치 | — |
| Python 버전 | README: 기준 Python 3.12 명시(로컬 3.14 호환) | `Dockerfile`·`infra-ci.yml`: Python 3.12 | **일치(해소)** | README 기준 명시 완료 |
| 프론트엔드 차트 자산 | `THIRD_PARTY.md` §2: 인라인 SVG(`Chart.js` 등 미사용) | `src/war_alarm/web/static/js/maritime_panel.js` | 일치 | 실제 코드와 대조해 사실 기재 |

**`docs/report_inbox/` 반영 현황**:

| inbox 파일 | 출처 작업 | 반영 상태 | 반영 절 |
| :--- | :--- | :---: | :--- |
| `docs/report_inbox/T27.md` | T27 ②③ | **반영 완료** (`2026-12-03`) | §4.4, §5, §10, §11.1 |
| `(대기 중)` `T28_tension_index.md` | T28 | 자리 확보(미도착) | §11.1 |
