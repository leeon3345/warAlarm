# WarAlarm NCP 3-VM 운영 아키텍처 전환 및 보안·고가용성 검증 리포트 (초안/뼈대)

> [!NOTE]
> 본 문서는 3단계까지 구현·정적 검증이 완료된 아키텍처·IaC·앱·CI 내용을 기반으로 작성된 **리포트 초안(뼈대)** 입니다.  
> 실제 NCP 클라우드 배포(`terraform apply`), `k6` 정량 성능 측정, 장애 페일오버/백업 복구 RPO·RTO 실측, 시나리오 S1·S4 재현, 실제 과금 내역은 **4~5단계 수행 후 `[실측 대기]` 표시 영역에 실측값 및 캡처를 기입**하여 최종본(`docs/REPORT.pdf`)을 완성합니다.

---

## 1. 시스템 개요 및 전환 배경

- **시스템 목적**: 공개 OSINT(RSS/공식 보도자료)와 텔레메트리(ADS-B/AIS)를 주기 수집·중복 제거·규칙/AI 이중 검증·위치 좌표화해 상황판 웹 지도(`Leaflet 1.9.4`)와 Discord 토픽 채널(기본·한반도 안보·재난·사이버/보건/경제·글로벌 5개)로 전달하는 **순수 정보 제공 전용(비예측·비투자)** 위기정보 관제 플랫폼(`war-alarm`).
- **아키텍처 전환(OCI 단일 VM → NCP VPC 3-VM HA)**:
  1. **망 분리**: `vm-lb-mon`(Public `10.30.1.0/24`)에만 공인 IP 1개 부여, 사설 VM 2대(`10.30.2.0/24`)는 IGW/NAT 없이 `tinyproxy` Allowlist 경유.
  2. **이중화·캐시**: Nginx `least_conn`(:8000) + L1 `proxy_cache`(5s) + Redis 7.4 L2 캐시(30s, `0.5s` Fail-Open).
  3. **암호화 백업·확장**: PostgreSQL 16 `pg_dump` → HKDF/AES-256-GCM(`.enc`) → SFTP Chroot 오프로드·격리 드릴 복구 및 4대 위험 분야(`T14`)·한반도 긴장도 지수(`T28`) 확장.

### 1.1 서비스 타깃 정의 · 설계 우선순위(1순위 가용성, 2순위 성능·확장) 및 트레이드오프 분석

- **타깃·우선순위 근거**: 상황실 당직자·금융/물류 실무자 및 일반 사용자를 대상으로, 돌발 사건 시 **중단 없는 상황판·알림 유지(1순위 가용성)** 와 경보 직후 **접속 폭증·수집 지연 억제(2순위 성능·확장)** 를 최우선 축으로 삼았다(예측·투자 추천 배제).

| 순위 | 우선순위 축 | 설계의 중심 (구현 반영) | 주요 측정 지표 |
| :--- | :--- | :--- | :--- |
| **1순위** | **가용성 (Availability)** | `Nginx` `least_conn` 이중 업스트림(`web01`, `web02-data`) + `proxy_next_upstream` 자동 페일오버 + `proxy_cache_use_stale updating`, `Redis` L2(`0.5s` Fail-Open), Gemini 장애 시 규칙 엔진 Fail-Open, HKDF/AES-256-GCM SFTP 오프사이트 백업·격리 드릴 | 가용성(%), 무중단 전환 여부(`zero_downtime_transition`)·안정화 RTO, 백업 RPO·RTO, 워커 신선도 |
| **2순위** | **성능·확장 (Performance & Scalability)** | `Nginx` L1 5s + `Redis` L2 30s 지도 캐시, PG partial index·커서 페이지네이션, `worker` 3-Pass 비차단 AI 파이프라인, SHA-256 7일 AI 로컬 캐시 + 사전 스킵 | `RPS`, `/api/v1/map/incidents` `p95`·`p99`, 오류율, L1/L2 캐시 히트율 |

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
| `vm-lb-mon` | `10.30.1.10` | Public (`10.30.1.0/24`), 공인 IP 1개 | `s2-g3a` (`2 vCPU / 8 GB`) | 루트 `/` `30 GB` + 추가 볼륨 `10 GB` (`/var/backups/waralarm_jail/incoming`) | Nginx(TLS 종단/L7 LB/L1 캐시), Tinyproxy(`:8888`), Prometheus/Alertmanager/Grafana(`127.0.0.1`, 대시보드 프로비저닝 `waralarm-ops`), `node_exporter`, SFTP Chroot/아카이브 |
| `vm-web01` | `10.30.2.11` | Private (`10.30.2.0/24`), 없음 | `s2-g3a` (`2 vCPU / 8 GB`) | 루트 `/` `20 GB` | FastAPI `api #1`(`:8000`), Redis 7.4(`:6379`), `node_exporter`(`:9100`) |
| `vm-web02-data` | `10.30.2.12` | Private (`10.30.2.0/24`), 없음 | `s2-g3a` (`2 vCPU / 8 GB`) | 루트 `/` `40 GB` | 1회성 `migrate`, PostgreSQL 16(`:5432`), FastAPI `api #2`(`:8000`), `worker`(수집·정규화·분류 모듈 포함), `orchestrator`, `node_exporter`(`:9100`) |

> **실배포 확인 (2026-12-06, NCP 콘솔)**: 세 VM 모두 콘솔 표기 `s2-g3a`(KVM G3, 2 vCPU/8 GB)로 생성됐다. 설계 단계의 `c2-g3`(lb·web01, 2 vCPU/4 GB)와 달라 위 표를 실배포 기준으로 고쳤다(비용은 §8 실측 기준). 스토리지는 계획대로 `CB1` 30+20+40 GB와 SFTP 수신용 10 GB(`/dev/vdb`)다. 캡처의 공인 IP·담당자는 가렸다.

![[캡처 1] NCP Server 목록 — 3대 모두 s2-g3a 운영중, 공인 IP는 vm-lb-mon에만 (공인 IP·계정명 가림)](../evidence/infra/ncp_server_list_20261206.png)

![[캡처 2] vm-lb-mon — Public 서브넷, s2-g3a, CB1 30 GB + waralarm-sftp-incoming 10 GB](../evidence/infra/ncp_console_lb_20261206.png)

![[캡처 3] vm-web01 — Private 서브넷, 공인 IP 없음, CB1 20 GB](../evidence/infra/ncp_console_web01_20261206.png)

![[캡처 4] vm-web02-data — Private 서브넷, 공인 IP 없음, CB1 40 GB](../evidence/infra/ncp_console_web02_20261206.png)

![[캡처 5] 배포 직후 NCP 대시보드 — VM별 CPU 0.13 % · MEM 2.3~2.6 % · DISK 10.6~21.3 %(유휴 시점), Server 3 · Public IP 1](../evidence/infra/ncp_dashboard_usage_20261206.png)

### 2.2 아키텍처 구성도

> 도식에는 **`deploy/ncp/*/docker-compose.yml`과 `terraform/main.tf`에 실제로 있는 구성요소만** 그렸다. 없는 것(관리형 DB, Kubernetes, 별도 collector 컨테이너 등)은 그리지 않았다.

![[그림 1] WarAlarm NCP 3-VM 운영 아키텍처 — Public/Private 망 분리 · L1/L2 캐시 · Tinyproxy · SFTP 백업](img/diagram_01.svg)

> **도식 범례(전체 12종 공통)**: 구역·서브넷 경계 = 점선 회색, 배포 컴포넌트·노드 = 실선, 정상 트래픽·주요 흐름 = 실선, 장애·경보 경로 = 빨강, 백업·정상 전환 경로 = 초록, 보조·제어 흐름 = 점선.  
> **출처(확인한 파일)**: `terraform/main.tf`(VPC·서브넷·VM·공인 IP 1개), `deploy/ncp/{lb-mon,web01,web02-data}/docker-compose.yml`(컨테이너·포트), `deploy/ncp/lb-mon/nginx/nginx.conf`(`least_conn`·`proxy_cache` 5 s·`limit_req` 10 r/s), `deploy/ncp/lb-mon/tinyproxy/tinyproxy.conf`. 이전 판의 "Prometheus → tinyproxy 알람" 화살표는 `alertmanager.yml`에 외부 수신자가 없어 제거했다(그림 8).

### 2.3 워크플로우 4종

**(1) 요청 처리 흐름 — 브라우저 → nginx(L1) → api → Redis(L2) → PostgreSQL**

![[그림 2] 정상 요청 처리 흐름 — 브라우저 → Nginx L1(5s) → FastAPI → Redis L2(30s Fail-Open) → PostgreSQL](img/diagram_02.svg)

> **출처**: `nginx.conf`(`proxy_cache_valid 200 5s`, `proxy_next_upstream … tries 2`, `proxy_connect_timeout 2s`), 앱 지도 캐시 TTL 30 s·Redis 0.5 s 타임아웃(`config.py`, §1.4).

**(2) CI 자동 검증 흐름 — push/PR → `.github/workflows/infra-ci.yml` 정적·보안·테스트 게이트**

> 원커맨드 배포(`scripts/deploy/go.sh` 8단계)의 사람 확인 지점과 산출 증거 파일은 **§3.2의 [그림 7] 도식**에 분리 제시하며, 아래 도식은 코드 변경이 태그(`release-2026-12-rc4`) 승인 전 거치는 CI 자동 검증 게이트를 나타낸다.

![[그림 3] CI 파이프라인 — infra-ci.yml 3개 병렬 Job 통과 후 태그·go.sh 배포 이동](img/diagram_03.svg)

> **출처**: `.github/workflows/infra-ci.yml`(Job 3개: `terraform-and-pac`, `secrets-scan`, `pytest-suite`, `needs:` 없음=병렬, gitleaks `8.21.2`·`fetch-depth: 0`, Checkov `soft_fail: false`·`external_checks_dirs: terraform/policies`), `scripts/verify_all.py`.

**(3) 시나리오 대응 루프 — 탐지 → SLO 판단 → 격리·조치 → 정량 검증 → 포스트모템**

![[그림 4] 장애·보안 시나리오 대응 루프 — 탐지 → SLO 판단 → 격리·조치 → 검증 → 포스트모템](img/diagram_04.svg)

> **출처**: `scenarios/README.md`·`S1_*.md`·`S4_*.md`의 공통 양식(상황 → 대응 목표 → 절차·타임라인 → 증거 → 포스트모템).

**(4) 수집 파이프라인 흐름 — 수집 → 정규화 → 룰 + AI 이중 검증 → 링커 → 아웃박스 → 발송**

![[그림 5] OSINT 수집·이중 검증 파이프라인 — 27개 활성 출처 → 룰+Gemini 보수적 이견 정책 → 링커 · Outbox](img/diagram_05.svg)

> **출처**: `src/war_alarm/collector/scheduler.py`(`SKIP LOCKED`), `pipeline/`·`worker.py`(정규화·룰·AI·링커), `db/models.py`(`source_records`·`incidents`·`alert_outbox`), `notifier/`(Discord 웹훅, tinyproxy 경유), 이견 정책은 §10.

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

> **배포 대상 커밋**: 태그 `release-2026-12-rc4` (`a252f31`, 전체 해시 `a252f312f15cf696ecca667c646a72fa293de358`). 이 태그의 코드로 한 번만 배포·실측한다. 태그 이력: `rc1`(`6dc8e1b`, T21 UI/브라우저 점검) → `rc2`(`803dd7a`, T24 정정 오탐 #4216 수정) → `rc3`(`82f2bc9`, T26 백업 SFTP 키 자동화·복구 드릴 DB·`measure.sh`) → `rc4`(`a252f31`, T27 원커맨드 `go.sh`·Grafana 대시보드 + T28 긴장도 지수·T28B 관측성·T30 성능 최적화/즉시 범위 전환·패키징 수정). 이전 `rc1`~`rc3` 및 `measure-freeze-2026-11-r2`는 사용하지 않는다.

### 3.1 Terraform 구성 및 Provider 고정
- **코드 구조 · 변수 분리**: 루트 [`terraform/`](../terraform/main.tf)에서 `required_version >= 1.11.0, < 2.0.0`, `NaverCloudPlatform/ncloud >= 4.0.7, < 5.0.0`(`.terraform.lock.hcl` 고정). [`variables.tf`](../terraform/variables.tf)·[`outputs.tf`](../terraform/outputs.tf)를 분리하고 실제 값 대신 [`terraform.tfvars.example`](../terraform/terraform.tfvars.example)만 커밋했으며, **콘솔 수동 생성 자원 0건(25개 자원 전량 Terraform 선언)** 으로 구성했다.
- **원격 상태 백엔드**: NCP Object Storage `backend "s3" {}` + [`terraform/backend.hcl.example`](../terraform/backend.hcl.example) (`encrypt = true`, `use_lockfile = true`, `use_path_style = true`, `skip_s3_checksum = true`).
- **배포 전 필수 확인 절차**([`wiki/OPERATIONS.md`](../wiki/OPERATIONS.md#L228-L341) §6):
  1. **At-Rest 암호화 정책(`Task N1-a`, 2026-11-15)**: 공개 OSINT 데이터 특성상 현 단계 KVM `g3`+`CB1` 미적용 위험을 수용하고(암호화 구성으로 오기 금지), 완화책으로 백업(`*.enc`) 암호화·키 분리 보관 유지(개인·민감정보 추가 시 배포 중단 후 재검토).
  2. **원격 상태 잠금(`.tflock`) 실환경 검증(`Task N1-b`, 2026-11-26 — 6/6 PASS)**: [`scripts/infra/verify_state_lock.sh`](../scripts/infra/verify_state_lock.sh)로 실제 NCP Object Storage 버킷에 `expect` 기반 비파괴 검증 완료(`evidence/infra/state_lock_20261126_235806.log`, DynamoDB 별도 저장소 불필요; 최초 문법 오류 잔여 `.tflock`은 `force-unlock` 복구 후 재검증, 사례 16).

     | # | 점검 항목 | 결과 | 로그 근거 |
     | :-: | :--- | :-: | :--- |
     | 1 | 조건부 쓰기 강제(`If-None-Match: *`) | PASS | 2회차 `PutObject` → `PreconditionFailed` (HTTP 412) |
     | 2 | 잠금 중 `.tflock` 객체 생성 | PASS | `aws s3 ls`에 `terraform.tfstate.tflock` (250 B) |
     | 3 | 잠금 중 다른 `plan` 차단 | PASS | `Error acquiring the state lock` (`StatusCode: 412`) |
     | 4 | 해제 후 `.tflock` 삭제 | PASS | 해제 후 `aws s3 ls`에 `.tflock` 없음 |
     | 5 | 해제 후 `plan` 정상 수행 | PASS | `Plan: 25 to add, 0 to change, 0 to destroy.` |
     | 6 | `apply` 취소 확인 (자원 생성 없음) | PASS | `Apply cancelled.` |

### 3.2 배포 재현성 검증 (`apply` → `destroy` → 재`apply`) 및 원커맨드 경로
- **원커맨드 배포·실측 경로 ([`docs/DEPLOY_RUNBOOK.md`](DEPLOY_RUNBOOK.md) §0)**: 배포 당일 수동 명령 약 30개를 `scripts/deploy/go.sh <단계>` 8단계(`preflight → infra → app → measure → s1 → s4 → collect → down`)로 통합했다. 각 하위 단계의 시작·끝 시각(UTC/KST)과 소요 초는 `evidence/infra/deploy_<날짜>/timing.tsv`에, 마스킹된 로그는 `go_<단계>.log`에 자동 기록된다. (`ship_image.sh`는 실행 중 생성되는 `evidence/` 하위 untracked 파일만 깨끗함 검사에서 예외 처리한다.)
- **재현성 실측 (`go.sh infra`)**: `[실측 대기 — Stage 4 수행 후 timing.tsv 기준 최초 apply / destroy / 재apply 소요 시간, 공인 IP 재생성·재접속 캡처 및 evidence/ 경로 기입]`

![[그림 7] go.sh 원커맨드 배포·실측 8단계 — 사람 확인 지점(yes)과 산출 증거 파일](img/diagram_07.svg)

> **공통**: 모든 단계 `--dry-run`, 실패 시 `go.sh <단계> --from <하위단계>`, 로그는 마스킹되어 `evidence/infra/deploy_<날짜>/go_<단계>.log`, 하위 단계 시각은 `timing.tsv`. **출처**: `scripts/deploy/go.sh`(`stage_steps`의 하위 단계 목록, `ask_yes` 2곳(apply·재현성)과 `run_interactive`로 넘기는 terraform destroy 확인, `step_*` 함수), `docs/DEPLOY_RUNBOOK.md` §0 표, `scripts/deploy/measure.sh` 머리말(결과 파일 위치).

![[캡처 6] go.sh preflight — 도구·env 키 존재(값은 출력하지 않음)·릴리스 태그 a252f31 clean·운영자 IP가 admin_ssh_cidr/LOADTEST_CIDR에 포함·상태 백엔드 확인](../evidence/infra/preflight_terminal_20261206.png)

---

## 4. 보안 아키텍처 및 DevSecOps · Policy-as-Code

### 4.1 경계 방어 및 최소 권한 통제
- **관리 표면 차단 (`T19`)**: HTTP Basic(미설정 시 `503` fail-closed), `/docs` 운영 비활성, Nginx `admin_allow.conf` CIDR 제한(`limit_req 10r/s`, burst 30) 적용(세부·실측 결과는 §4.4).
- **3중 네트워크 통제 & 프록시 Egress**: NACL(`197~199` DROP)·ACG·`UFW`/`DOCKER-USER`(`169.254.0.0/16` IMDS DROP), 사설 VM `HTTP(S)_PROXY=10.30.1.10:8888`(`tinyproxy` Allowlist 외 403 차단).
- **컨테이너·헤더 하드닝 (`T21`)**: 비루트 UID `10001`, 사설 API `read_only: true`·`cap_drop: [ALL]`, `Referrer-Policy: strict-origin-when-cross-origin`, Leaflet 자체 호스팅·CSP `img-src` 제한.

![[캡처 7] vm-lb-mon UFW 규칙 — 22/tcp는 운영자 /32와 web02(SFTP)만, 80·443은 공개, 8888(tinyproxy)은 web01·web02 사설 IP만 (운영자 공인 IP 가림)](../evidence/infra/ufw_lb_20261206.png)

> 배포 당일 lb.env의 `ADMIN_SSH_CIDR`가 예시값으로 남아 UFW가 운영자 SSH를 잠갔고, NCP 콘솔로 규칙을 추가해 복구했다(위 화면). preflight가 이 값을 검사하지 않은 것이 원인이라 후속 수정 목록에 검사 추가를 올렸다.

### 4.2 CI 파이프라인 & Custom Policy-as-Code (`infra-ci.yml`)
- **Checkov 커스텀 정책 4종 (`terraform/policies/`)**: `CKV_NCP_WARALARM_1`(0.0.0.0/0 SSH·내부 포트 금지), `_2`(NACL `197~199` DROP·40개 한도), `_3`(루트 `CB1 <= 40 GB`·공인 IP `lb_mon` 단일), `CKV2_NCP_WARALARM_1`(추가 스토리지 KVM/CB1/상한).
- **CI 실패→조치→최종 통과**: 초기 Run `43413048729`(`external_checks_dirs` 오타·픽스처 5건 `.gitleaksignore`) → `064d8ad` Green → Run `45645648307` 벽시계 단언 `<50 ms` 실패(`6dc8e1b`에서 `WAR_ALARM_LATENCY_ASSERT=1` p95 단언으로 분리, 사례 18) → **최종 Green CI Run `46554948018`** (커밋 `abeba30`, 전 Job 통과, [`evidence/ci/green_run.png`](../evidence/ci/green_run.png)).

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
| **T28B 관리자 전용 분리 & 6탭 관측성** | **3축 평가 이력**을 공개 상세 화면·공개 API(`/api/v1/incidents/{id}`)에서 제거하고 HTTP Basic 보호 `/admin/incidents/{id}`·`/api/v1/incidents/{id}/assessments`로 격리. 관리자 콘솔을 **6탭**(개요/지도 API 실패/수집 성공 시각/출처 신선도/수집 장애 로그/AI 상태, `/admin#ai` 해시 이동)으로 확장하고 관리자 응답에만 `X-War-Alarm-Instance` 헤더 표기. 수집 장애 로그는 실패 유형 분류·URL 쿼리/토큰 마스킹 후 Redis에 출처별 20건(7일 TTL·fail-open·마이그레이션 0) 저장, AI 상태(`FallbackClassifierChain`)는 모델 쿨다운·일일 사용량·규칙 대체 스냅샷을 게시하며 `WAR_ALARM_DISCORD_OPS_WEBHOOK_URL` 설정 시에만 60분 쿨다운 운영 알림 발송(공개 화면/API 미노출) | `evidence/t28b/04_admin_{1..6}_*.png`, `tests/` 관리자 분리·AI 알림 테스트 |

#### 재현·채점용 API 접근 제어 검증 결과 (`evidence/ui_final/12_admin_lockdown_401.txt`)

- **실행 명령** (production 모드, 비밀번호는 stdin `-K -` 전달로 명령행 노출 차단):  
  `ADMIN_USER=operator ADMIN_PASSWORD=*** scripts/evidence_admin_lockdown.sh http://127.0.0.1:8010`

| 요청 API · 조건 | 기대 응답 | 실측 상태 | 판정 의미 |
| :--- | :--- | :--- | :--- |
| `GET /admin` (미인증) | `401` app / `403` nginx / `503` unset | **`401`** | 관리자 UI 비인가 접근 차단 확인 |
| `GET /docs` · `GET /openapi.json` (미인증) | `404` prod | **`404` / `404`** | 운영 모드 Swagger 스키마 비활성 확인 |
| `PUT /api/v1/alerts/preferences` (미인증) | `401` app | **`401`** | 알림 설정 변경 API 미인증 차단 확인 |
| `PUT /api/v1/alerts/preferences` (운영자 · 오암호) | `401` | **`401`** | 잘못된 자격 증명 거부 확인 |
| `PUT /api/v1/alerts/preferences` (운영자 · 오입력 본문) | `422` (인증 성공 · DB 무변경) | **`422`** | 설정 변경 없이 운영자 인증 통과 검증 |
| `GET /admin` (운영자 인증) | `200` (`403` off-CIDR) | **`200`** | 허용 CIDR 내 운영자 정상 로그인 확인 |
| `GET /api/v1/status/signals?refresh=true` (미인증) | `200` (캐시 반환 · 갱신 차단) | **`200`** | 강제 갱신 파라미터 무력화 확인 |
| `GET /api/v1/map/incidents` · `GET /health/ready` | `200` | **`200` / `200`** | 공개 지도 API·헬스체크 정상 응답 확인 |

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ci/green_run.png" alt="GitHub Actions Green CI" />
    <figcaption>[화면 1] GitHub Actions CI 전 Job 통과 화면 (Run 46554948018, Terraform·Checkov·Gitleaks·Pytest)</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t27/nav_chromium_locked.png" alt="미인증 관리자 접근 잠금 화면" />
    <figcaption>[화면 2] 미인증 접근 시 관리자 콘솔 잠금(인증 차단) 화면 (`nav_chromium_locked.png`)</figcaption>
  </figure>
</div>

### 4.5 시크릿 관리와 라이선스

- **시크릿**: 설정은 `pydantic SecretStr`, 오류 메시지는 `sanitize_error_message`, 키·URL은 로그에서 마스킹(`wa_mask`). `.env`·`*.tfvars`·`*.tfstate*`는 `.gitignore`, 예시는 `.env.example`만 커밋. 레포 밖 `~/.waralarm/`에 실제 값을 두고 `push_env.sh`는 **키 이름만** 출력하며 자리표시자를 거부한다. CI `gitleaks`(전 이력)와 `verify_all.py`의 `AIza` 스캔, 패키징 스크립트의 일반 clone 사본 스캔이 이중으로 막는다.
- **라이선스**: 프로젝트 MIT. 사용하는 Python 패키지·정적 자산(Leaflet BSD-2-Clause 등)·외부 피드 약관은 [`THIRD_PARTY.md`](../THIRD_PARTY.md)에 등재했다. 런타임 신규 패키지 0개 원칙, `psycopg`(LGPL-3.0)·`paramiko`(LGPL-2.1)는 동적 링크(pip 설치)로 사용.


---

## 5. 정량 성능 검증 (`k6` 부하 테스트 · 캐시 전/후 비교)

### 5.1 클라우드 부하 테스트 (`k6` · 캐시 전/후 비교)

- **측정 스크립트**: [`scripts/deploy/measure.sh`](../scripts/deploy/measure.sh) (`bench`) · [`scripts/loadtest/run_ncp_benchmark.sh`](../scripts/loadtest/run_ncp_benchmark.sh) · [`scripts/loadtest/k6_waralarm_loadtest.js`](../scripts/loadtest/k6_waralarm_loadtest.js)
- **Grafana 대시보드 (`T27 Step 6`)**: `waralarm-ops.json`("warAlarm 운영")을 Compose 볼륨으로 자동 프로비저닝하며, `worker` `/metrics` 미노출 한계는 `"web02 워커 메트릭 미수집"` 텍스트 패널로 명시했다(실측 화면 캡처 `[실측 대기]`).
- **혼합 상태 차단 & 양방향 복구**: `baseline`·`cache_on` 3-VM 순차 전환 후 `docker inspect` → 사설 API(`10.30.2.11`/`12:8000`) 직접 헤더 → 외부 `VERIFY_HTTP_PROBES`(12회) 통과 시에만 `k6`를 시작한다(`baseline` 실패 시 `cache_on` 자동 롤백, `cache_on` 실패 시 `cluster_state_diagnostic.json` 진단 출력·자동 강등 차단).
- **공식 L2 Hit Rate 기준 & 메모리 캐시 연동 (`T30`)**: Nginx L1 재전송 헤더 왜곡을 배제하기 위해 공식 Redis L2 Hit Rate와 구간 RPS는 Prometheus `war_alarm_map_cache_requests_total` · `war_alarm_http_requests_total` 구간 증분으로 산출한다. 또한 `WAR_ALARM_REDIS_CACHE_ENABLED=false` 전환 시 프로세스 메모리 TTL 캐시도 함께 비활성화되어(`X-Redis-Cache: disabled`), `k6 baseline` 측정의 무캐시 무결성을 유지한다.

| 측정 지표 | 캐시 OFF (`baseline`) | Nginx L1 + Redis L2 ON (`cache_on`) | 개선율 / 비고 |
| :--- | :--- | :--- | :--- |
| 처리량 (`RPS`, `http_reqs`) | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/map/incidents` `p95` 지연 시간 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| `/api/v1/map/incidents` `p99` 지연 시간 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| HTTP 오류율 (`http_req_failed`) | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |
| Nginx L1 `X-Cache-Status: HIT` 비율 (`k6`) | `0% (X-Cache-Status: OFF 전수 검증)` | `[실측 대기]` | `[실측 대기]` |
| Redis L2 Hit Rate (Prometheus `war_alarm_map_cache_requests_total` 증분) | `0% (X-Redis-Cache: disabled 전수 검증)` | `[실측 대기]` | `k6`는 Nginx 비캐시 통과 응답(`waralarm_redis_cache_upstream_*`)만 보조 기록 |
| `vm-web02-data` DB/CPU 사용률 피크 | `[실측 대기]` | `[실측 대기]` | `[실측 대기]` |

![[캡처 8] go.sh measure bench 종료 화면 — cache_on 전환·3-VM 검증·12/12 사전 점검 후 페일오버 드릴까지 345 s, "무중단 전환(장애 구간 HTTP 실패 0건)"](../evidence/measure/bench_terminal_20261206.png)

#### 측정 조건·재현 명령 및 결과 분석 기준 (`scripts/loadtest/k6_waralarm_loadtest.js`)

- **부하 시나리오·대상 API**: 기본 `TARGET_VUS=20` · `DURATION=60s` (`MODE=failover`: `10 VUs / 90s`). 대상 API 4종 — ① 캐시 대상 지도 API(`GET /api/v1/map/incidents?days=7&severity=critical,high,caution`), ② 비캐시 PostgreSQL 조회(`GET /api/v1/incidents?limit=20`), ③ 헬스체크(`GET /health/ready`), ④ SSR 상황판(`GET /`).
- **재현 명령어**: `k6 run -e BASE_URL=https://<LB> -e MODE=baseline|cache_on --summary-export evidence/k6_<mode>.json scripts/loadtest/k6_waralarm_loadtest.js`
- **캐시 전/후 분석 관점 3축**: ① **지연 개선 검증** — 지도 API p95 `<= 150 ms` SLO 충족 여부와 DB 직접 조회 감소 폭 대조, ② **L1/L2 계층 기여 분리** — Nginx `5s` L1 히트율(`X-Cache-Status`)과 Prometheus 공식 Redis L2 히트율(`war_alarm_map_cache_requests_total`)을 분리 산정해 5초·30초 TTL 실효성 판별, ③ **비캐시 경로·병목 진단** — 비캐시 사건 목록 API(`<= 300 ms` SLO) 지연 변화와 `vm-web02-data` CPU·DB 피크를 비교해 API CPU와 단일 DB 노드 중 실제 병목 지점 도출.

### 5.2 로컬 프로파일링·최적화 및 범위 전환 즉시 표시 (`T30`)

- **병목 진단 및 구조 개선**: 로컬 PostgreSQL(사건 9,269건) 프로파일링에서 지도(글로벌 ~1.7 s)는 요청마다 `normalizer.extract_overseas_region` 정규식 재스캔(~1 s) 및 ~85 % `INFO` 사건의 ORM 전수 적재, 국가 위험 순위(~4.6 s)·긴장도 이력(~3.7 s)은 `list_scoped_incident_severity_events`의 전 심각도·`SourceRecord` 21개 쿼리 반복이 원인이었다(`rc3` `82f2bc9` 대비 회귀 아님 확인: `rc3` 글로벌 지도 ~1.85 s). 이를 ① 정규식 사전 처리(`_OVERSEAS_FLAT_MATCHERS`) + `lru_cache`, ② SQL 심각도 푸시다운(`Incident.severity IN …`, `_info_recovery_sql_clause`) + `load_only`(쿼리 `21 → 5`개), ③ Redis 장애/미사용 시 60 s TTL(최대 256건) 프로세스 메모리 캐시(`X-Redis-Cache: memory-hit|memory-miss`)로 개선했다. `scripts/t30_equivalence.py`로 지도 8조합·국가 순위·긴장도·14일 목록·7일 이력의 출력 동등성을 검증했다(`articles` 정렬만 결정론적으로 고정).
- **로컬 변경 전/후 실측 (`evidence/t30/before_after_table.txt`, ms, 캐시 OFF 웜 중앙값 기준)**: 목표(캐시 OFF 지도·긴장도·순위 `<= 800 ms`, 이력 `<= 1.5 s`, 캐시 적중 `<= 50 ms`)를 전 항목 충족했다.

| 엔드포인트 (로컬 PG 9,269건) | 전 (첫 / 웜) | 후 (첫 / 웜) | 메모리 / Redis 적중 | SQL 쿼리 | 비고 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| 지도 글로벌 168h | 1,780 / 1,702 | 201 / **110** | **3 / 4 ms** | 2 → 2 | 정규식 `lru_cache` + SQL 조건 푸시다운 |
| 지도 한반도 168h | 203 / 203 | 194 / **159** | **3 / 5 ms** | 2 → 2 | SQL 심각도 필터링 |
| 국가별 위험 순위 168h | 4,637 / 4,643 | 207 / **149** | **4 / 6 ms** | **21 → 5** | 경보급 + `load_only` 열 축소 |
| 긴장도 한반도 | 5,642 / 1,766 | 3,924* / **29** | **4 / 5 ms** | **14 → 5** | *콜드 첫 요청은 외부 HTTPS(~3.7 s) |
| 긴장도 글로벌 | 4,630 / 1,722 | 3,052* / **70** | **6 / 6 ms** | **14 → 5** | 프로세스 180 s 텔레메트리 캐시 적용 |
| 긴장도 이력 한반도 | 3,704 / 3,704 | 633 / **633** | **4 / 7 ms** | **21 → 5** | 시간별 재적재 제거(한 번 적재 후 재사용) |

- **화면 범위 전환 즉시 표시 (`scope_cache.js`, `evidence/t30/scope_switch_browser.txt`)**: 브라우저 `sessionStorage`(`waralarm.scopecache.v1:*`, 30분 만료·개인정보 없음) + 메모리 Map의 stale-while-revalidate(`갱신 중` 배지)·`AbortController` 취소·유휴 프리패치(DB 쓰기 유발 `/status/signals`는 제외)를 구현했다. Chromium 실측 결과 콜드 첫 그림 `1,282~6,883 ms` 대비 재전환 시 HTML 도착(`608~712 ms`) 후 **약 40 ms 내 캐시 카드를 즉시 표시**한다(한반도→글로벌 `658~755 ms`, 글로벌→한반도 `646~707 ms`, HTML 이후 `<= 100 ms` 목표 충족). 긴장도 외부 HTTPS 콜드 지연·SSR `/` ~600 ms 바닥·인스턴스별 메모리 캐시(Redis 장애 시 최대 60 s 차이)는 현행 유지로 결정했다.

---

## 6. 장애 페일오버 및 백업·복구 드릴 (RPO / RTO 실측)

### 6.0 관측·알림 경로 (그림 8)

![[그림 8] 관측·알림 흐름 — api /metrics → Prometheus → Grafana · Alertmanager(placeholder 수신), 앱 알림은 별개 경로](img/diagram_08.svg)

> **출처**: `deploy/ncp/lb-mon/prometheus/prometheus.yml`(스크레이프 대상 `waralarm-api` 2개·`node` 3개, 15 s), `alerts.yml`(규칙 5개와 `for`), `alertmanager/alertmanager.yml`(수신자 `ops-webhook-placeholder` → `127.0.0.1:5001`), `lb-mon/docker-compose.yml`(포트 127.0.0.1 바인딩), `grafana/dashboards/waralarm-ops.json`(stat 6 + timeseries 8 + text 2). **읽는 법**: Prometheus 쪽 알람은 **`ALERTS`로만 확인**하고(S1), 사람에게 가는 Discord 알림은 앱의 `alert_outbox` 경로(그림 5)다. Alertmanager 외부 수신자 연결은 §10 한계로 남겼다.

![[캡처 9] Grafana "warAlarm 운영" 대시보드(SSH 터널) — up 2/2, 캐시 결과별 rate. 상단 SLO p95 패널의 "No data"는 경로 라벨 불일치(§10)](../evidence/infra/grafana_ops_20261206.png)

앱 쪽 운영 관측은 관리자 콘솔(`/admin`, nginx 관리자 CIDR + HTTP Basic)에서 본다. 아래는 NCP 배포본에서 찍은 화면이다(2026-12-06 15:5x UTC).

![[캡처 10] 관리자 콘솔 개요 — 활성 사건 1,174건, 출처 신선도 25/27, Outbox 대기 0 · Dead-Letter 0 · 발송 7건](../evidence/infra/admin_overview_20261207.png)

![[캡처 11] 출처 신선도 — 25개 FRESH, UN News(Peace & Security) DOWN(연속 실패 10)](../evidence/infra/admin_freshness_20261207.png)

![[캡처 12] 수집 장애 로그 — 미 국방부 RSS는 www.war.gov 리다이렉트가 egress 허용 목록 밖이라 tinyproxy `403 Filtered`, UN 피드는 원본 404](../evidence/infra/admin_ingest_failures_20261207.png)

> **읽는 법**: 장애 2곳은 모두 출처 쪽 변경이다. 국방부 건은 egress default-deny가 설계대로 동작한 결과이며(허용 목록 갱신 필요), 현재 분류가 `other`로 잡히는 점(→ `proxy_denied`)과 함께 후속 수정 목록에 올렸다. URL 쿼리스트링은 저장 단계에서 `***`로 가려진다.

![[캡처 13] Discord 알림 수신 — 토픽 채널 5개(한반도-안보경보·재난-경보·사이버-보건-경제·글로벌-안보 + 기본), 심각도·사실 확인·판정 근거·원문 링크를 담은 임베드](../evidence/infra/discord_alert_channel.png)

### 6.1 API 서버 페일오버 실측 (`vm-web01` 중단 시)
- **실측 절차**: Nginx L1(5s) 마스킹을 배제하기 위해 `MODE=failover`에서는 비캐시 경로(`GET /api/v1/incidents?limit=20`, `GET /health/ready`)만 호출하며 `docker stop waralarm_web01_api` 전후 타임라인·Prometheus `query_range`(`step=5s`)·인스턴스 증분을 `evidence/failover_drill_summary.json`에 집계한다.
- **판정 기준 3가지**:
  1. **무중단 전환**: `[FAILOVER_HTTP_FAILURE]` 요청 시각 기준 장애 주입 이후 실패(`fault_window_failed_requests`) `0건` 여부 판정(사전 워밍업 오류 `pre_fault_failed_requests` 분리, 실패 시 `outage_rto_ms` 기록).
  2. **정지 후 안정화 시간**: `probe_start_epoch_ms >= fault_done_epoch_ms` 기준 첫 성공(`fault_done_to_first_ok_ms`)과 5회 연속 성공(`fault_done_to_stabilized_confirmed_ms`), 지연 프로브(`>500ms`) 건수 분리 보고.
  3. **Prometheus 관측 정확도**: `scrape_interval`·`evaluation_interval` `15s` 기준으로 `up == 0`·`ALERTS` 시각은 최대 `+0~15초` 양자화 오차 범위로 해석(`WarAlarmApiDown` `for: 1m` 포함).

![[그림 9] S1 — 부하 중 vm-web01 정지 페일오버 시퀀스 (T1~T7 = 시각 기록 지점)](img/diagram_09.svg)

> **출처**: `scripts/loadtest/run_ncp_benchmark.sh`(`FAULT_WARMUP_SEC=20`·`FAULT_HOLD_SEC=75`·`RECOVERY_STREAK=5`), `scenarios/S1_web01_down_under_load.md` §3·§5(타임라인 필드), `nginx.conf`(`upstream waralarm_api`의 `max_fails=2 fail_timeout=10s`, `proxy_next_upstream_tries 2`, `proxy_connect_timeout 2s`), `prometheus.yml`·`alerts.yml`(15 s, `WarAlarmApiDown for 1m`). T1~T7 값은 §6.1 실측치 칸이 채워질 때 같은 필드로 기입한다(`REPORT_FILL_MAP.md`).

- 실측치:
  - **무중단 전환 여부 (`zero_downtime_transition` / `fault_window_failed_requests` / `pre_fault_failed_requests`)**: `[실측 대기]`
  - **장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간 (`fault_done_to_first_ok_ms` / `fault_done_to_stabilized_confirmed_ms`)**: `[실측 대기]`
  - **지연·중단 상세 (`post_stop_degraded_probe_count` / `during_stop_degraded_probe_count` / `fault_window_outage_rto_ms`)**: `[실측 대기]`
  - **Prometheus 타임라인 (`15s` 스크레이프·평가 기준 `0~15초` 관측 오차 포함 `up == 0` 전이, 구간별 `10.30.2.11`→`10.30.2.12` 증분·RPS, `WarAlarmApiDown` `pending`/`firing`·해제)**: `[실측 대기]`

**S1 실측 캡처 (2026-12-06 15:24~15:26 UTC = 12-07 00:24~00:26 KST, `go.sh s1 --fresh`)**: `docker stop` 15:24:14 → 정지 완료 15:24:15 → 5회 연속 성공 15:24:17(`fault_done_to_stabilized_confirmed_ms=1193`), 장애 구간 실패 0건. `WarAlarmApiDown` pending 15:24:43 → firing 15:25:43(`for: 1m`) → 복구 15:25:36 후 15:25:53 마지막 관측(`evidence/scenarios/s1_20261207/timeline.md`).

![[캡처 14] up{job="waralarm-api"} — web01(10.30.2.11)만 0으로 떨어지고 web02(10.30.2.12)는 1 유지](../evidence/scenarios/s1_20261207/prom_1_up.png)

![[캡처 15] 인스턴스별 요청 증분 — web01이 끊긴 동안 web02가 계속 처리 (절대값은 §10의 2-worker 왜곡으로 참고용, 전환 형태만 근거)](../evidence/scenarios/s1_20261207/prom_2_requests_by_instance.png)

![[캡처 16] ALERTS{alertname="WarAlarmApiDown"} — web01 인스턴스 pending → firing](../evidence/scenarios/s1_20261207/prom_3_alerts.png)

### 6.2 암호화 오프사이트 백업·아카이브·격리 복구 드릴 (T26 자동화 반영)
- **절차 및 구현**: ① [`setup_backup_sftp.sh`](../scripts/deploy/setup_backup_sftp.sh)(ed25519 키 + `99-waralarm-sftp.conf` `restrict` + `known_hosts` 검증) → ② `measure-backup.sh`(`pg_dump` → HKDF/AES-256-GCM `.enc` → SFTP Chroot 전송 → 15분 주기 `waralarm-archive.sh` SHA-256 검증·14일/최소 5개 보관) → ③ `measure-drill.sh`(opt-in `db-drill` `:5433` 기동 → `system_identifier` 상이 검증·`restore_drill` → `drill_rowcount.py` 10개 테이블 대조 → `EXIT` 트랩 자동 삭제).
- **RPO / RTO 기준 (`measure.sh`)**: **RTO**는 `restore_drill` 단독 소요(`DRILL_JOB_SECONDS`; `DRILL_DB_START_SECONDS` 별도), **RPO(data)** 는 드릴 시작과 최신 백업 `created_at_utc` 차이, **RPO(bound)** 는 `max(백업 주기 6시간, RPO_DATA_SECONDS)`.

![[그림 10] 백업·오프사이트·복구 드릴 흐름 — M1~M4 = RPO·RTO 측정 지점](img/diagram_10.svg)

> **측정 지점**: M1 `BACKUP_JOB_SECONDS` · M2 `LB_COPY`(incoming 또는 archive에서 백업 ID 확인, 10 s 간격 12회 폴링) · M3 `RPO_DATA_SECONDS` = 드릴 시작 − 백업 `created_at`, `RPO_BOUND_SECONDS` = max(21600 s, RPO data) · M4 `RTO_SECONDS` = `restore_drill` 잡 소요(`DRILL_DB_START_SECONDS`는 별도). **정직한 한계**: 드릴은 web02의 **로컬 최신 백업**을 복원한다. lb 오프사이트 사본은 `LB_COPY`로 도착만 확인하고, 거기서 꺼내 복원하는 경로(점선)는 문서화된 수동 절차다. **출처**: `src/war_alarm/orchestrator/scheduler.py`(백업·드릴 잡 주기), `config.py`(`backup_schedule_interval_sec=21600`, `restore_drill_schedule_interval_sec=2592000`, 보존 14일/5개), `backup/service.py`·`restorer.py`(검증 순서), `deploy/ncp/web02-data/scripts/measure-{backup,drill}.sh`, `scripts/deploy/measure.sh`(M2 폴링·RPO/RTO 정의), `lb-mon/scripts/waralarm-archive.sh`·`waralarm-stage-restore.sh`, `lb-mon/systemd/waralarm-archive.timer`(`OnUnitActiveSec=15min`), `cli.py`(`backup fetch-sftp`).

- **실측치 (`evidence/measure/backup_<날짜>.txt`, `drill_<날짜>.txt`)**:
  - 백업 작업 소요(`BACKUP_JOB_SECONDS`) / 암호문 크기(`ciphertext_bytes`) / lb 사본 확인(`LB_COPY`): `[실측 대기]`
  - 복원 **RTO**(`RTO_SECONDS`, 드릴 DB 기동 시간 별도) / **RPO(data / bound)**: `[실측 대기]`
  - 행 수 대조(`ROWCOUNT_RESULT`) / 드릴 자원 정리(`CLEANUP`): `[실측 대기]`

---

## 7. 운영 장애·보안 시나리오 재현 및 포스트모템 (`scenarios/`)

안내서 규칙(시나리오 2개 이상, 그중 하나는 S1 또는 S4)에 따라 **두 시나리오를 모두** 준비했다. 각 시나리오 문서에는 안내서 3장 필수 5항목(상황 · 대응 목표 · 재현/대응 절차 및 타임라인/전후 비교 · 증거 목록 · 포스트모템/설계 변경)이 모두 갖춰져 있고, 배포 당일에는 `scripts/deploy/go.sh s1` · `scripts/deploy/go.sh s4`로 실행·타임라인 집계를 수행한다. 안전 규칙(더미 시크릿만, 전용 브랜치는 폐기)은 각 문서 맨 위에 있다.

| ID | 문서 | 상황 | 목표 | 결과 |
| :-: | :--- | :--- | :--- | :--- |
| S1 | [`scenarios/S1_web01_down_under_load.md`](../scenarios/S1_web01_down_under_load.md) | 트래픽 중 `vm-web01` 정지 | 장애 구간 오류율 < 1 %, 무중단 전환(실패 0건), 안정화 ≤ 30 s | `[실측 대기]` |
| S1 확장 | 같은 문서 §8 | 워커 조용한 정지(silent stall): 현재 하트비트 기본 off, 워커 정지 알람 없음 → "대응 전" 기록, 개선안(하트비트 on + 알람 규칙)은 초안 | 대응 전 상태 기록 | `[실측 대기]` |
| S4 | [`scenarios/S4_dummy_secret_leak_and_egress.md`](../scenarios/S4_dummy_secret_leak_and_egress.md) | 더미 API 키 커밋 탐지 + 컨테이너의 비인가 도메인 아웃바운드 | gitleaks 탐지, 비인가 도메인 통과 0건, 폐기·로테이션 ≤ 10분 | `[실측 대기]` |

공통 규칙·도구·증거 저장 위치는 [`scenarios/README.md`](../scenarios/README.md)에 있다(`evidence/scenarios/s1_<날짜>/`, `s4_<날짜>/`).

| 5항목 | S1 장애 (`vm-web01` 중단) | S4 보안 사고 (더미 키 + 비인가 Egress) |
| :--- | :--- | :--- |
| **상황·목표** | `k6` 부하 중 `web01` API 정지 → 실패 0건 · 안정화 `≤ 30 s` | 더미 키 커밋·컨테이너 Egress → 통과 `0건` · 로테이션 `≤ 10분` |
| **재현·증거** | `go.sh s1` → `timeline.md`, `nginx_upstream_log.txt`, `failover_drill_summary.json` | `go.sh s4`(일반 clone) → `detect_output.txt`, `egress_proxy_denied.txt`, `rotation_timeline.md` |
| **조치·설계변경** | Nginx `proxy_next_upstream`(자동) + `web01` 재기동 / 워커 `heartbeat` 초안(§8) | `tinyproxy` `FilterDefaultDeny Yes`(자동) + 임시 브랜치 폐기·`push_env.sh` 로테이션 절차 |
| **전후 비교** | 정상(`web01+web02`) vs 장애(`web02` 100%) RPS · `p95` · `up==0` 대조 | 대조군(`exit 0`, `who.int 2xx`) vs 이상(`exit 1`, `example.org 403`) 대조 |
| **포스트모템** | `15s` Prometheus 양자화 오차 식별 · `worker` 무음 정지 알람 보강안 도출 | 워크트리 `.git` 파일 스캔 누락 방지(일반 clone 강제) · IMDS `169.254.0.0/16` 차단 |

![[그림 11] S4 — 더미 시크릿 커밋 탐지(A)·비인가 아웃바운드 차단(B)·폐기 로테이션(C) 시퀀스](img/diagram_11.svg)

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
| **실제 청구액** | | | **사용금액 1,380원 → 크레딧 차감 후 청구 0원** | 2026-12-06 21:06 ~ 12-07 01:06 (약 3.9시간, VAT 별도) · 캡처 17·18 |

**사용자당 비용** = 월 추정 비용(`230,300원`) ÷ 가정 사용자 수 (실제 청구액 확정 시 재계산 `[실측 대기]`):

| 시나리오 | 사용자 수(§1.4 가정) | 사용자당 월 비용 (공시 요금 추정) | 실측 보정 |
| :--- | :-: | :--- | :--- |
| 평시 | 50명 | `230,300 ÷ 50` = **약 4,606원 / 인·월** | `[실측 대기]` |
| 위기(10배) | 500명 | `230,300 ÷ 500` = **약 461원 / 인·월** *(3-VM 고정비 동일)* | `[실측 대기]` |

**무료 외부 API 쿼터를 넘을 때**: Gemini 무료 티어는 일일 한도(`llm_daily_max_requests`, 호스트 단위 예산 캡)를 넘으면 **비용이 아니라 규칙 엔진 폴백**으로 바뀐다(오탐률 0/6 → 2/6, §9.3 `t14_deterministic` 행). 유료 전환 시에는 호출 수 × 토큰 단가가 월 비용에 더해진다(배포 기본값 `WAR_ALARM_LLM_ENABLED=false`로 비용 0원 유지). GFW·AISStream은 무료 키의 한도를 넘으면 해상 분석 카드가 "표본 부족"이 되고 수집 공백을 0으로 읽지 않는 커버리지 필터가 해당 구간을 제외한다(비용 증가 없음, 정보량 감소).

![[캡처 17] NCP Cost Explorer 서비스별 상세 — Server 115원/시간 × 3대(s2-g3a), 기본 블록 스토리지 0.16원/GB·시간, Public IP 5.6원/시간 (공인 IP 마스킹)](../evidence/infra/billing_20261207.png)

![[캡처 18] 크레딧 사용 내역 — Server 1,350원 · 블록 스토리지 20원 · Public IP 10원](../evidence/infra/billing_credit_20261207.png)

> **읽는 법**: 과금은 분 단위로 반영됐다(VM 3대 가동 합계 약 703분 × 115원/60분 ≈ 1,347원). 21:06~21:14 행은 재현성 검증(§3.2)의 첫 `apply` 분이다.

### 8.2 자원 정리
- **실습 종료 자원 정리 (`go.sh down` → `terraform destroy`)**: 2026-12-07 01:08 `Destroy complete`(1차 시도는 lb에 마운트된 10 GB 블록 스토리지 반납 거부로 실패 → 콘솔에서 lb 정지 후 재시도, §10), 이후 콘솔에서 서버 0대 확인(캡처 19). Terraform 상태 버킷(Object Storage)은 의도적으로 유지하며 과제 종료 후 서브 계정 키와 함께 정리한다 — 절차는 [`docs/DEPLOY_RUNBOOK.md`](DEPLOY_RUNBOOK.md) §0 및 §4의 10)번.

![[캡처 19] destroy 후 NCP 대시보드 — 서비스 이용 현황에 Server 없음(Object Storage는 상태 버킷)](../evidence/infra/ncp_dashboard_after_down_20261207.png)

---

## 9. 하이브리드 AI 오탐 제거 · 4대 분야 글로벌 확장 및 자동 검증 아키텍처 (`T14`)

### 9.1 2-Tier 하이브리드 오탐 방어 및 제로 비용 LLM 연동 (`T14-0` ~ `T14-2`)
- **문제 배경**: 기존 규칙 기반 필터는 `"포격"`, `"유해"`, `"미사일"`, `"서울"` 단어만 감지하면 70년 전 6·25 전사자 유해 확인, 생활·선전 보도, 단순 배경 지명까지 고위험 지도 마커·경보로 오탐하는 한계가 있었다.
- **2단계 방어 동작 구조**:
  1. **Tier 1 (결정론적 안전망, 지연 0ms)**: 역사·기념 보도, 비안보·생활 보도, 한국어 복합어 부분 매치(예: `"불교전통"`, `"학교전담"`)를 규칙 단계에서 사전 배제하고, 실제 발생지(`occurred_at`·`targeted`)와 단순 언급지(`mentioned`)를 분리 집계해 후속 보도로 기존 적격 사건이 강등되지 않도록 유지한다.
  2. **Tier 2 (무료 Gemini REST 배치 검증기)**: 별도 AI SDK 없이 `httpx`로 Google Gemini Interactions API(`POST /v1/interactions`, `gemini-3.5-flash-lite`, `x-goog-api-key` 헤더, `store=false`)를 호출한다. **3단계 비차단 처리**(짧은 읽기 → DB 트랜잭션 밖 배치 호출 → 결과 커밋)와 SHA-256 **7일 로컬 디스크 캐시**, 호스트 단위 일일 요청 예산 상한, 지명사전 역검증을 적용해 비용·지연·지명 오승격을 동시에 통제한다.
- **실제 Gemini 연동 검증 (`scripts/verify_gemini_live.py`)**: 2026-11-20 무료 티어 계정 라이브 검증에서 `https://generativelanguage.googleapis.com/v1/interactions` (`gemini-3.5-flash-lite`) 응답 시간 **`7,748ms`**, HTTP `200` 확인 — 70년 전 유해 기사는 비활성(`historical_event`)으로 제외하고 평양 순안 미사일 발사는 활성 위험(`war_geopolitics`, 발생지)으로 정확히 분류함(운영 기본값은 `WAR_ALARM_LLM_ENABLED=false` 유지, 시크릿 스캔으로 키 하드코딩 차단).

![[캡처 20] NCP 배포본 관리자 AI 상태 — gemini-3.5-flash-lite 24시간 32/0, 쿨다운 없음, 규칙 대체 0 (모델 폴백 체인 4단)](../evidence/infra/admin_ai_20261207.png)

### 9.2 4대 위험 분야 통합 · 글로벌 무료 공식 피드 및 좌표 확장 (`T14-3` ~ `T14-4`)
- **평가·API·UI 통합 (`T14-3`)**: 전쟁·지정학 외 **사이버 보안·금융 거시·질병 보건** 활성 AI 사건을 최대 `HIGH` 상한으로 승격하고, 사건 목록·상세 API에 위험 분야(`risk_domain`)·전구(`theater`)·위치 역할(`location_role`)·AI 판정(`ai_classification`)을 노출한다. 상황판과 상세 감사 카드에는 **"정보 제공 전용 · 투자/종목 추천 아님"** 고지와 판정 사유·영향 분야를 함께 표시한다.
- **글로벌 4대 분야 공식 무료 피드 4종 추가 & 프록시 동기화 (`T14-4`)**: WHO(`www.who.int`), CISA(`www.cisa.gov`), 연준(`www.federalreserve.gov`), UN 평화안보(`news.un.org`) 공식 무인증 피드 4종을 추가해 코드·로컬 DB 기준 **30개 출처(활성 27, 공식 11)** 로 확장하고, `tinyproxy` 도메인 Allowlist에 4개 정규식을 1:1 반영함.
- **2계층 전략 좌표 지명사전 & 지도 전환**: 한반도 경계·Wikidata 감사를 보존한 국내 지명사전과 분리된 **글로벌 전략 지명사전 18곳**(해상 초크포인트 6 + 분쟁·정책 거점 12)을 신설하고, 글로벌 초크포인트 단독 언급으로 한반도 필터가 우회되지 않도록 보호함. 지도 화면은 `minZoom: 2`와 **한반도 / 글로벌 원클릭 전환**을 지원함.

### 9.3 오탐률 개선 실측 (`measure_t14_false_positive_reduction.py`) 및 자동 검증 스택 (`T14-5`)

> 측정 스크립트: [`scripts/measure_t14_false_positive_reduction.py`](../scripts/measure_t14_false_positive_reduction.py) · 결과 JSON: [`scripts/output/t14_false_positive_benchmark.json`](../scripts/output/t14_false_positive_benchmark.json) (오프라인 16건 적대적·4대 분야 벤치마크 + 실수집 `yonhap_northkorea_83.xml` 83건 대조, AI 모드는 `httpx.MockTransport` 기반 오프라인 재현)

| 비교 모드 | 오탐 트랩 지도 노출 (`map_eligible`) | 전체 오탐·오경보율 (지도 또는 비-INFO) | 실제 위기 지도 재현율 (위치 포함) | 4대 분야 비물리 지표 정확도 |
| :--- | :--- | :--- | :--- | :--- |
| **`pre_t14_baseline`** (T14 이전 기준선) | `4/6` (**`66.7%`**) | `5/6` (**`83.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_deterministic`** (T14 규칙 안전망, `LLM OFF`) | `0/6` (**`0.0%`**) | `2/6` (**`33.3%`**) | `6/6` (`100.0%`) | `3/4` (`75.0%`) |
| **`t14_hybrid_gemini`** (T14 규칙 + Gemini AI 오버레이) | **`0/6` (`0.0%`)** | **`0/6` (`0.0%`)** | **`6/6` (`100.0%`)** | **`4/4` (`100.0%`)** |

> ※ **T19 이후 재측정**(`evidence/t14_benchmark_after_t19.txt`): 회고 기사 규칙 보강(`1952년 기록 편지 … 당시 … 상황 회고`류를 결정론적으로 제외)으로 하드스킵 2→3, LLM 호출 14→13이 되었고 `t14_deterministic`의 지도 노출이 `1/6`→`0/6`, 오경보가 `3/6`→`2/6`로 개선되었다. 기준선·결정론 행의 4대 분야 정확도는 재측정 실제값(`3/4`)으로 정정했다. 하이브리드 행은 변동이 없다.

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

- **오프라인 `yonhap_northkorea_83.xml`(83건 실기사) 대조**: `historical_event` 1건·`non_security_lifestyle` 2건·`digest_article` 3건·`non_event_report` 4건·`location_unknown` 7건·`non_security_type` 61건을 결정론적으로 선별하고 실제 위기 사건 5건만 지도에 유지함.
- **5-Gate 자동 검증 파이프라인 (`scripts/verify_all.py`)**: `ruff` 린트(보안 `S` 규칙 포함), `mypy` 정적 타입 검사, `AIza` 시크릿 리터럴 스캔, `pytest` 전체 비-PG 스위트(Hypothesis 속성 기반 불변량 테스트 5종 포함), `scripts/run_local_mock.py --smoke` 오프라인 E2E 스모크 테스트를 단일 명령으로 자동 실행·기록함.
- **오픈소스·외부 API 라이선스 준수 (`THIRD_PARTY.md`)**: 신규 런타임 Python 패키지 `0개` 추가 원칙을 유지했고, 개발 검증 도구(`ruff`, `mypy`, `hypothesis`) 및 신규 무료 공개 피드 4종·Gemini API 약관 출처를 [`THIRD_PARTY.md`](../THIRD_PARTY.md)에 전수 등재함.

---

## 10. 알려진 한계

- **Alertmanager 외부 수신자 없음 (도식 대조 중 발견)**: `deploy/ncp/lb-mon/alertmanager/alertmanager.yml`의 수신자는 `ops-webhook-placeholder`(`http://127.0.0.1:5001/alertmanager-placeholder`)뿐이고 이를 받는 서비스가 없다. 따라서 Prometheus 알람(`WarAlarmApiDown` 등)은 `ALERTS`와 Grafana "Alerts firing"에서만 보이고 Discord 등으로 **나가지 않는다**(사건 알림은 앱의 `alert_outbox` 경로로 별개). 수신자 연결은 시크릿(웹훅 URL)과 egress 확인이 필요해 이번 범위 밖으로 두고 사람이 결정한다(그림 8).
- **장기 보도 단일 사건 분할**: 인제스트 링커(2시간 창 · 유사도 ≥ 0.55)가 보수적이어서 하루에 걸친 사건(울릉도 러시아 군용기 등)이 분할될 수 있음(삭제 기반 병합 완화 보류, '관련 사건 묶음' 표시로 개선 예정).
- **보수적 이견 정책 (`T27` 최근 7일 13건)**: 공식 출처 규칙 `HIGH`를 LLM 단독으로 삭제하지 않고 `CRITICAL` 외 발송만 보류(`caution` 지도 잔류) — 최근 7일 스캔 13건(`evidence/t27/name_false_positive_scan.txt`)은 미탐 방지 의도이며 규칙 오탐은 단어 경계 가드로 원천 차단함.
- **허브 대표점 중첩 (`T27` 11곳) & 비물리 기관 좌표**: 세부 좌표 부재 기사의 도시·초크포인트 허브 매핑으로 ~1 km 셀 3건 이상 중첩 11곳 발생(`map_audit_7d_after.txt`, 미검증 14건 `needs_review` 표기). 사이버·정책 7건(`#4555` 등)의 기관 소재지 매핑, 제목-마커 불일치 23건, 북-러 보도 모스크바 마커 1건(`#4734`) 잔존 → 비지리 목록 분리 검토.
- **링커 지역 편중 (`T24`)**: 지역 비중(0.7)으로 무관 기사 병합 가능(`#4216`, 정정 연결은 T24 수정 완료 · 병합 기준 변경은 회귀 위험으로 보류; 실DB 구 정정 9건 사람 정리 대기).
- **한반도 긴장도 지수 데이터·가시 범위 한계 (`T28`)**: ① 보도 지표는 파이프라인 경보급 판정 건수 기반이라 수집·분류 오류가 반영됨, ② 군용 항공(ADS-B)은 미·한 군용기 중심이며 북·중·러는 거의 미노출, ③ 지진 플래그는 USGS 24h 피드만 있어 7일 재생 불가, ④ 초기·재배포 직후 기준선 부족으로 `"축적 중"` 구간이 발생하며 임계값은 로컬 7일(169h) 재생 1회로 정해 실서버 재검토 필요, ⑤ FAA 공항 통제는 미국 공항 표시 전용(정기 폐쇄는 회색 분리).
- **관리자 AI 상태 스냅샷 지연 (`T28B`)**: AI 쿨다운·일일 사용량은 워커 프로세스 메모리를 이벤트마다 Redis로 게시한 스냅샷이므로 무이벤트 구간에서는 스냅샷이 오래될 수 있음(탭에 스냅샷 시각 표기로 완화).

- **멀티 worker 메트릭 왜곡 (배포 당일 발견)**: api 컨테이너가 `uvicorn --workers 2`인데 prometheus_client 멀티프로세스 모드가 없어, 스크레이프마다 다른 worker의 카운터를 읽는다. Prometheus가 이를 카운터 리셋으로 해석해 `rate`/`increase`가 부풀려진다(부하가 없을 때도 web02 `unmatched` ≈ 42 rps로 보였으나 실제 접근 로그는 분당 15건 안팎). k6로 잰 성능·S1 판정은 클라이언트 측 값이라 영향이 없고, Prometheus 기반 요청 수·캐시 비율 그래프는 형태만 참고한다. 같은 원인으로 map 등 일부 경로가 `unmatched` 라벨로 잡혀 SLO 경로별 패널이 비었다. 개선: 멀티프로세스 수집 또는 컨테이너당 worker 1.

![[캡처 21] 부하 없는 구간의 topk 경로별 rate — web02 `unmatched` 42.7 rps (실제 트래픽 아님)](../evidence/infra/prom_metric_distortion_topk_20261207.png)

---

## 11. 창의·상용화 (⑦)

### 11.1 문제 선택과 차별점

일반 뉴스 앱은 **기사 단위**, 재난문자는 **발령 단위**다. WarAlarm은 **사건 단위**로 묶고, 출처 수·검증 상태·정정 여부·센서 맥락을 한 화면에 보여 준다. 아래 기능은 로컬 실제 데이터로 촬영한 최종 화면(`evidence/ui_final/`, `evidence/t27/`, `evidence/t28/`, `evidence/t28b/`)과 함께 설명한다.

| 차별점 | 무엇이 다른가 | 화면 | 구현 위치 |
| :--- | :--- | :--- | :--- |
| **GPS 교란 지수** | 공개 ADS-B 신호의 위치 정확도 저하 비율(최근 6시간 표본)을 평시 7일 중앙값과 비교해 "×0.8" 같은 배율로 보여 줌. 교란 의심이어도 자동 알림은 보내지 않음 | KPI 줄 `01_dashboard_first_screen.png`, 분석 탭 `08_analysis_maritime.png`, 센서 탭 `07_sensor_tab_gps_jamming.png` | `web/sensor_insight.py`, `web/router.py`, `telemetry_snapshots` |
| **사건 전후 센서 맥락 카드** | 사건 상세에서 발생 전후의 센서(군용기·GPS 저정밀 등) 변화를 표로 제시 → "그때 주변에서 무슨 신호가 있었나" | `06_incident_detail_sensor_context.png` | `incident_detail.html` `#incident-sensor-context` |
| **해상 동향 분석(커버리지 필터)** | 서해 중국어선 조업시간·다크 선박 비율·유조선 통항·연안 AIS를 4카드로. **수집이 없던 구간을 0으로 읽지 않고** 커버리지(예: 7일 수집률 90 %)로 걸러 "표본 부족"으로 표시 | `08_analysis_maritime.png` | `GET /api/v1/analysis/maritime`, `maritime_panel.js` |
| **정정 보도 2분류** | `경보 문자 정정`(문자가 잘못, 사건은 실제 → 알림 유지)과 `정정 보도`(사건 부인 → 알림 억제·마커 흐림)를 구분. 정정 보도가 새 사건으로 오인돼 알림이 나가는 것을 막고, 반대로 실제 사건의 알림을 억제하지 않음 | `04_correction_badges.png`(경보 문자 정정), `04b_correction_badge_real_db.png`(정정 보도) | `pipeline/normalizer.py`, `db/repositories.py`(T24 오탐 수정 포함) |
| **AI 이견 정책** | 룰은 위험인데 AI는 비위험일 때, 공식 출처의 룰 판정은 AI가 단독 삭제하지 못하게 하고(미탐 방지) CRITICAL이 아니면 발송을 보류해 사람이 검토. CRITICAL만 "AI 이견" 표시와 함께 발송 | `05_ai_dissent_review.png`, `05b_operator_review.png` | `engine/`, `dispatch_held=ai_dissent` |
| **사건 묶음("관련 보도 N건")** | 같은 사건의 재보도를 삭제 없이 접어서 표시 | `03_incident_group_expanded.png` | `web/display.py`(`group_incident_items`) |
| **관리자 전용 데이터 진단·6탭 (T27 · T28B)** | 공개 상황판은 중립 문구(0건/일시 오류 구분, 기존 마커 유지)만 표기하고 HTTP 실패·`X-Request-ID`·신선도·수집 장애 로그·AI 상태·3축 평가 이력은 `require_admin` `/admin` 6탭에 격리 | `evidence/t27/admin_data_status_panel.png`, `evidence/t28b/04_admin_*.png` | `web/router.py`, `dashboard.html`, `admin.html` |
| **부분 문자열 오탐 가드 & 7일 지도 감사 (T27)** | "불교전통"·"학교전담" 부분 문자열 `교전` 매치를 한글 단어 경계 가드로 차단. 7일 364건 지도 감사에서 국가 허브 대리 매핑 14건→0건(`needs_review=true` "좌표 미검증" 표기) | `evidence/t27/map_7d_{korea,global}.png`, `evidence/t27/map_audit_7d_after.txt` | `pipeline/normalizer.py`, `web/router.py` |
| **한반도 긴장도 지수 v1 (T28 · T28B)** | 보도·군용 항공·GPS 교란·해상·시장·지진 6개 지표가 7일 기준선 대비 얼마나 벗어났는지 순수 규칙(`compute_tension`)으로 교차 확인해 0~4단계(정상~심각) 제시(**예측·확률 아님**). 상수는 `TENSION_CONSTANTS` 단일 출처(`/about#tension`), 부족 지표는 `"축적 중"` 분리 | `evidence/t28/card_{korea,global}.png`, `evidence/t28/tension_7d_local_v2.txt` | `tension_index.py`, `tension_inputs.py`, `TENSION_CONSTANTS` |
| **국가별 위험 순위 · 탭 정리 · 근거 모달 (T28B)** | 글로벌 범위에서 기존 지명사전 귀속 기반 상위 10개국 경보급 점수 순위 제공(클릭 시 지도 이동·강조, 미상/요충지 분리·센서 제외). "위치 미상"·"2차 하이브리드"를 상단 탭으로 분리(`localStorage` 기억), 센서·시장·긴장도 칩 공통 접근성 모달(`role="dialog"`, Esc/Tab 트랩·포커스 복귀) 적용 | `evidence/t28b/01_global_country_ranking_chromium.png`, `03_evidence_modal_open_chromium.png` | `dashboard.html`, `maritime_panel.js`, 지명사전 |

#### 한반도 긴장도 지수 v1 (`tension-v1.0`) 설계 · 규칙 및 로컬 7일 재생 결과 (`T28` · `T28B`)

- **설계 원칙 (`T28`)**: ① DB·네트워크 없는 순수 함수(`compute_tension(inputs, now=)`)와 입력 조립(`tension_inputs.py`) 분리, ② 기준선 부족 지표는 0으로 채우지 않고 `"축적 중"`(`data_gaps`)으로 제외, ③ 물리 센서(군용·GPS·해상) 단독 급등은 최대 **주의**, 경계 이상은 **보도 급등 + 물리 센서 급등** 또는 **지진 플래그** 필수, ④ 7일 추세는 별도 마이그레이션 없이 원본 데이터에서 시간 단위 실시간 재계산, ⑤ FAA 공항·우주 기상은 표시 전용, ⑥ Discord 알림은 2단계 이상 상승 시·하강 2회 연속 확인·60분 쿨다운으로 기존 outbox anchor 사건(`action=tension_index`)을 통해 전달(`WAR_ALARM_PUBLIC_BASE_URL` 설정 시 링크 포함).

| 지표 | 상승 조건 | 급등 조건 / 상한 (`T28B`) | 최소 데이터 |
| :--- | :--- | :--- | :--- |
| **보도 (`war_military`)** | 24h 경보급 점수(심각×25+경계×8) ≥ 평소 3~7일 평균 × 2.0 & 16점 | ≥ 3.0배 & 50점 | 수집 3일 이상 |
| **군용 항공 (`ADS-B`)** | 6h 평균 ≥ 7일 중앙값(하한 1.0) × 2.0 & 3대 | ≥ 3.0배 & 5대 | 기준 스냅샷 24개 · 최근 3개 |
| **GPS 교란** | `summarize_gps` 의심 상태 | 평소의 4.0배 이상 | 기존 요약 기준 |
| **해상(군함)** | `z ≥ 1.8` & 변화 +50% 이상 & 현재 2척 이상 | **최대 상승(`T28B`, 급등 상한)** | 시간 평균 24개 |
| **시장(`USD/KRW↑·KOSPI↓`)** | `z ≥ 2.0` (스트레스 방향) | **최대 상승(`T28B`, 급등 상한)** | 일간 수익률 15개 |
| **지진 플래그 (`USGS`)** | — | 풍계리(41.28°N 129.08°E) 50km · 깊이≤10km · M≥2.5 | 실시간 피드 |

- **단계 판정 (상위 조건 우선)**: `4 심각`(지진 + 보도 6h 전~24h 후 확인, 또는 보도 급등 + 급등 3+) → `3 경계`(지진, 또는 보도 급등 + 물리 센서 급등) → `2 주의`(핵심 4지표 `CORE_KEYS`[보도·군용·GPS·지진] 중 1개 이상 상승 이상이면서 급등 1+ 또는 상승 2+) → `1 관심`(상승 1개, 또는 시장+해상만 상승) → `0 정상`.

![[그림 12] 한반도 긴장도 지수 v1 융합도 — 6개 지표 → compute_tension 규칙(CORE_KEYS) → 0~4단계 · 카드/알림](img/diagram_12.svg)

- **로컬 7일 재생 및 T28B 상수 조정 효과 (`evidence/t28/tension_7d_local_v2.txt`, 169h, 11-26 23:00~12-03 23:00 KST)**:
  - **1차 재생(T28 초기 규칙)**: 첫 재생에서 주의 47% → 해상 하한(+50%·2척)·보도 수집 일수(3~7일) 분할·`war_military` 범위 한정으로 **`정상 68.6% · 관심 18.9% · 주의 12.4% · 경계/심각 0%`** (6h 이른 구간 `tension_7d_local.txt`는 `66.3/21.3/12.4/0/0`).
  - **2차 최종(`T28B` 해상·시장 최대 상승 상한 & `CORE_KEYS` 가드 적용)**: 동일 DB·169시간 기준 **`정상 68.6%(116h) · 관심 23.7%(40h) · 주의 7.7%(13h) · 경계 0% · 심각 0%`**. (11-27 05~11시 김정은 핵 발언·선박 공격 보도 집중 구간에서 '주의' 적중.)
  - **실서버 수치**: `[실측 대기]` (배포 후 24h 단계 분포, 알림 발송 건수·오탐 수, `/analysis/tension` 응답 시간).
- **향후 확장 후보**: 북한 위성 발사 통보(NOTAM/항행경보) 수집기(새 수집기 및 `tinyproxy` allowlist 변경 필요로 T28 범위 제외, 사람 승인 후 별도 진행).

<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ui_final/01_dashboard_first_screen.png" alt="WarAlarm 상황판 첫 화면" />
    <figcaption>[화면 5] 공개 상황판(24h 기본) — 지도 정밀도 마커·GPS 교란 지수·사건 목록</figcaption>
  </figure>
  <figure>
    <img src="../evidence/ui_final/06_incident_detail_sensor_context.png" alt="사건 상세 센서 맥락 카드" />
    <figcaption>[화면 6] 사건 상세 화면 — 발생 전후 군용기·GPS 저정밀 센서 맥락 비교 카드</figcaption>
  </figure>
</div>
<div class="fig-grid-2">
  <figure>
    <img src="../evidence/t28/card_korea.png" alt="한반도 긴장도 지수 카드" />
    <figcaption>[화면 7] 한반도 긴장도 지수 v1 카드 (T28) — 6개 지표·근거 보기·축적 중 구분</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t28b/01_global_country_ranking_chromium.png" alt="글로벌 국가별 위험 순위 및 탭" />
    <figcaption>[화면 8] 글로벌 국가별 위험 순위 상위 10개국 &amp; 위치 미상/2차 하이브리드 탭 정리 (T28B)</figcaption>
  </figure>
</div>
<div class="fig-grid-2">
  <figure>
    <img src="../evidence/ui_final/08_analysis_maritime.png" alt="해상 동향 분석 탭" />
    <figcaption>[화면 9] 해상 동향 분석 탭 — 커버리지 필터 기반 표본 부족 판별·GPS 교란 지수</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t27/map_7d_korea.png" alt="7일 한반도 지도 감사" />
    <figcaption>[화면 10] 최근 7일 한반도 범위 지도 (T27 Step 9 감사 · 단어 경계 가드 반영 후)</figcaption>
  </figure>
</div>
<div class="fig-grid-2">
  <figure>
    <img src="../evidence/t28b/04_admin_5_ingest_chromium.png" alt="관리자 콘솔 수집 장애 로그 탭" />
    <figcaption>[화면 11] 관리자 콘솔 6탭 — 수집 장애 로그 (실패 유형 분류·URL 마스킹, T28B)</figcaption>
  </figure>
  <figure>
    <img src="../evidence/t28b/04_admin_6_ai_chromium.png" alt="관리자 콘솔 AI 상태 탭" />
    <figcaption>[화면 12] 관리자 콘솔 6탭 — AI 상태 (FallbackChain 쿨다운·일일 한도·규칙 대체, T28B)</figcaption>
  </figure>
</div>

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

AI는 [`ai-log.md`](../ai-log.md) §0과 [`wiki/PROJECT_GUIDELINE.md`](../wiki/PROJECT_GUIDELINE.md) 규칙 아래 **역할 분담과 지시서 체계** 안에서 작업했다.

1. **역할 분담 (`ai-log.md` §0.1)**: 설계·리뷰 세션(감사·지시서 `docs/T18~T29` 작성·교차 리뷰, 실제 키·push 금지) / 개발 세션(구현·로컬 테스트·통과 게이트, NCP 접속·`apply/destroy` 금지) / 사람(승인·병합·push·태그·`~/.waralarm/` 키 입력·실환경 배포·측정).
2. **사전 지침·인계 구조 (`tasks/T04~T13`, `docs/T18~T29`)**: 모든 작업 지시서가 `목적·빈틈 → 절대 하지 말 것(작업 규칙) → Step 스펙 → 통과 게이트 → 완료 보고`로 고정되고 [`wiki/SESSION_HANDOFF.md`](../wiki/SESSION_HANDOFF.md)·[`wiki/DECISIONS.md`](../wiki/DECISIONS.md)로 맥락을 인계했다.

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
| PostgreSQL 포함 pytest | SQLite로는 안 보이는 PG 동작(skipped 0 강제) | `917 passed, 0 skipped` |
| 교차 브라우저 점검 | Chromium·WebKit에서 잘림·콘솔 오류·외부 요청 | `evidence/ui_final/13_crossbrowser_table.txt` |
| **사람의 브라우저 확인** | 실제 화면·타일·모바일 확인(스크린샷 직접 확인) | `evidence/ui_final/` |
| 탐침 스크립트 | 동작 가설을 직접 검증: `verify_state_lock.sh`(원격 상태 잠금), `evidence_admin_lockdown.sh`, `ui_crossbrowser_check.py`(수정 전 코드에서 8/12로 실패해 점검 자체가 버그를 잡음을 확인) | `evidence/infra/`, `evidence/ui_t21/` |
| 이중 검증 | 같은 결과를 두 방법으로: 일반 clone 사본에서 gitleaks 재실행, dry-run 전후 비교(`evidence/t24/`) | ai-log 사례 3·17 |

> **교차 검증 원칙**: AI가 작성한 스크립트의 `PASS` 출력만으로는 완료 근거로 인정하지 않는다. 모든 핵심 보안·정합성·성능 주장은 **직접 HTTP 상태 응답(§4.4 실측 10건)**, **dry-run 전후 DB·JSON 대조 결과**, **실제 브라우저 스크린샷(`[화면 1]`~`[화면 12]`)** 으로 교차 확인한다.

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

### A.2 문서 일관성 점검 및 `report_inbox` 반영 현황 (2026-12-04)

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
| 이미지 배포 대상 | REPORT §3: `release-2026-12-rc4` (`a252f31`) | 런북·README·`scenarios/S1·S4`·`go.sh`·`ship_image.sh` | 일치 | rc3 → rc4 변경 및 해시 `a252f31` 확정 |
| CB1 총 용량 | REPORT §2 표: 30+10+20+40 = 100 GB | `terraform/outputs.tf` `total_cb1_storage_gb` | 일치 | — |
| 정정 분류 설명 | REPORT §11.1 | `normalizer.py`(T24 이후) | 일치 | — |
| Python 버전 | README: 기준 Python 3.12 명시(로컬 3.14 호환) | `Dockerfile`·`infra-ci.yml`: Python 3.12 | **일치(해소)** | README 기준 명시 완료 |
| 프론트엔드 차트 자산 | `THIRD_PARTY.md` §2: 인라인 SVG(`Chart.js` 등 미사용) | `src/war_alarm/web/static/js/maritime_panel.js` | 일치 | 실제 코드와 대조해 사실 기재 |
| 알람 전달 경로 (T29-B 도식 대조) | 이전 §2.2 구성도: Prometheus → tinyproxy "알람" 화살표 | `alertmanager/alertmanager.yml`: 수신자 `ops-webhook-placeholder`(`127.0.0.1:5001`)뿐 | **불일치(해소)** | 화살표 제거, 그림 8·§10에 "외부 전달 없음" 명시. 수신자 연결(웹훅 시크릿·egress)은 사람이 결정 |
| 5432 허용 출발지 (T29-B 도식 대조) | §2.4 이전 문장: "`web01`만 5432" | `bootstrap-web02-data.sh` `DOCKER-USER`: `web01`·`web02` 자신(10.30.2.12)만 RETURN, ACG는 web01만 | **일치(해소)** | §2.4 문구를 "web01·web02 자신만"으로 정정(ACG는 web01만, 호스트 규칙은 컨테이너의 호스트 IP 접근 때문에 web02 자신 포함) |
| 테스트 통과 수 (T29-B) | 표지·README·REPORT: `835 passed` (rc2, 2026-11-27) | 로컬 PostgreSQL 16 `main` `c0de9db`: `917 passed, 0 skipped` (2026-12-03) | **일치(해소)** | 표지·KPI·README·REPORT §4.3·§12.2·`GRADING_CHECKLIST.md` 갱신 |
| 표지 과목명 (T29-B) | 표지: "인프라와 설계" | 안내서: "인프라 설계 및 구축"(2026학년도 2학기) | **불일치(해소)** | `build_report_pdf.sh` 표지 수정, PDF 텍스트 추출로 확인 |
| 도식 재작업 (T29-C) | [그림 1]~[그림 12] 전체 아키텍처·흐름도 | `scripts/render_report_diagrams.py` 단일 파이프라인(공식 PNG 아이콘 인라인 · 겹침 0건 통일 디자인) | **일치(해소)** | `THIRD_PARTY.md`에 `diagrams`·Iconify 라이선스 등재, 전후 캡처 `evidence/t29c/` |

**`docs/report_inbox/` 반영 현황**:

| inbox 파일 | 출처 작업 | 반영 상태 | 반영 절 |
| :--- | :--- | :---: | :--- |
| `docs/report_inbox/T27.md` | T27 ②③ | **반영 완료** (`2026-12-03`) | §4.4, §5, §10, §11.1 |
| `docs/report_inbox/T28_tension_index.md` | T28 | **반영 완료** (`2026-12-04`) | §11.1 (그림 12 포함), §10 |
| `docs/report_inbox/T28B.md` | T28-B | **반영 완료** (`2026-12-04`) | §4.4, §10, §11.1 |
| `docs/report_inbox/T30.md` | T30 | **반영 완료** (`2026-12-04`) | §5.2, §5.1·§3 (`rc4` `a252f31`) |
