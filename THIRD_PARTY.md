# Third-Party Open-Source & External Component Notices

본 문서는 `war-alarm` 프로젝트([LICENSE](LICENSE): **MIT License**, Copyright (c) 2026 Lee on 32203345)에서 사용하는 Python 패키지, 프론트엔드·지도 데이터, 컨테이너 이미지, IaC/DevSecOps/부하테스트 도구의 버전, 라이선스 및 출처를 정리합니다.

---

## 1. Python 백엔드 · CLI 라이브러리 (`pyproject.toml` 기준)

> `.venv`에 설치된 패키지는 실제 설치 버전을 함께 표기했으며, 운영 이미지 빌드 시 설치되는 신규 Stage 3 패키지(`redis`, `prometheus-client`, `paramiko`)는 `pyproject.toml` 버전 제약을 기준으로 표기했습니다.

| 구성 요소 | 버전 / 제약 | 라이선스 | 출처 (Upstream) | 사용 목적 |
| :--- | :--- | :--- | :--- | :--- |
| `fastapi` | `0.162.0` (`>=0.111.0,<1.0.0`) | MIT | https://github.com/fastapi/fastapi | REST API, 헬스/레디니스 프로브, 웹 SSR 라우팅 |
| `uvicorn` | `0.54.0` (`>=0.30.0,<1.0.0`) | BSD-3-Clause | https://github.com/encode/uvicorn | ASGI 애플리케이션 서버 |
| `sqlalchemy` | `2.0.55` (`>=2.0.30,<2.1.0`) | MIT | https://www.sqlalchemy.org | ORM 및 PostgreSQL/SQLite 트랜잭션 계층 |
| `psycopg` / `psycopg-binary` | `3.3.6` (`>=3.1.18,<4.0.0`) | LGPL-3.0-only | https://psycopg.org/ | PostgreSQL 16 드라이버 |
| `alembic` | `1.20.1` (`>=1.13.1,<2.0.0`) | MIT | https://alembic.sqlalchemy.org | DB 스키마 마이그레이션 (`migrate` 컨테이너) |
| `pydantic` | `2.14.1` (`>=2.7.0,<3.0.0`) | MIT | https://github.com/pydantic/pydantic | API 스키마 검증 및 JSON 직렬화 |
| `pydantic-settings` | `2.16.2` (`>=2.2.1,<3.0.0`) | MIT | https://github.com/pydantic/pydantic-settings | 환경 변수 기반 `Settings` 로더 |
| `httpx` | `0.28.1` (`>=0.27.0,<1.0.0`) | BSD-3-Clause | https://www.python-httpx.org | OSINT 피드 수집, Webhook 및 Gemini REST API 직접 호출 HTTP 클라이언트 |
| `feedparser` | `6.0.14` (`>=6.0.11,<7.0.0`) | BSD-2-Clause | https://github.com/kurtmckee/feedparser | RSS/Atom 뉴스 피드 파싱 |
| `trafilatura` | `2.3.1` (`>=1.8.0,<3.0.0`) | Apache-2.0 | https://github.com/adbar/trafilatura | 기사 본문 텍스트 추출 |
| `jinja2` | `3.1.6` (`>=3.1.4,<4.0.0`) | BSD-3-Clause | https://jinja.palletsprojects.com/ | 상황판 HTML 템플릿 렌더링 |
| `cryptography` | `44.0.3` (`>=42.0.0,<45.0.0`) | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography | HKDF/AES-256-GCM 오프사이트 백업 암호화 |
| `keyring` | `25.7.0` (`>=25.0.0`) | MIT | https://github.com/jaraco/keyring | 로컬 운영 시크릿 키링 연동 |
| `redis` (`redis-py`) | `>=5.0.0,<6.0.0` (pyproject) | MIT | https://github.com/redis/redis-py | L2 지도 응답 캐시 클라이언트 (`cache.py`) |
| `prometheus-client` | `>=0.20.0,<1.0.0` (pyproject) | Apache-2.0 | https://github.com/prometheus/client_python | `/metrics` Prometheus 메트릭 노출 (`metrics.py`) |
| `paramiko` | `>=3.4.0,<4.0.0` (pyproject) | LGPL-2.1-only | https://github.com/paramiko/paramiko | 암호화 백업 아카이브 SFTP Chroot 전송/복원 (`sftp.py`) |
| `pytest` (dev) | `8.4.2` (`>=8.2.0,<9.0.0`) | MIT | https://docs.pytest.org/ | 단위·거버넌스·인프라 정책 테스트 |
| `ruff` (dev) | `0.17.6` (`>=0.8.0,<1.0.0`) | MIT | https://github.com/astral-sh/ruff | 정적 린트 및 보안(`S`) 규칙 검사 |
| `mypy` (dev) | `1.20.2` (`>=1.13.0,<2.0.0`) | MIT | https://github.com/python/mypy | 핵심 모듈 정적 타입 검증 |
| `hypothesis` (dev) | `6.170.17` (`>=6.115.0,<7.0.0`) | MPL-2.0 | https://github.com/HypothesisWorks/hypothesis | 속성 기반 불변량 퍼징 테스트(개발 검증 전용) |
| `playwright` (dev) | `1.65.2` (`>=1.49.0,<2.0.0`) | Apache-2.0 | https://github.com/microsoft/playwright-python | 크롬·사파리(WebKit) 교차 브라우저 점검 `scripts/ui_crossbrowser_check.py` (개발 검증 전용, 런타임 이미지 미포함) |

---

## 2. 프론트엔드 · 지리공간 데이터 (`src/war_alarm/web/templates/dashboard.html`)

| 구성 요소 | 버전 / 규격 | 라이선스 | 출처 (Upstream) | 사용 목적 |
| :--- | :--- | :--- | :--- | :--- |
| `Leaflet` (JS/CSS/마커 이미지) | `1.9.4` (자체 호스팅: `src/war_alarm/web/static/vendor/leaflet/1.9.4/`, npm `leaflet@1.9.4` 배포본과 바이트 동일, 라이선스 원문 `LICENSE` 동봉) | BSD-2-Clause | https://leafletjs.com | 상황판 다크 지도 마커/팝업 렌더링 (외부 CDN 미사용) |
| `OpenStreetMap` 타일 데이터 | `tile.openstreetmap.org` (기본값, `WAR_ALARM_MAP_TILE_URL`로 교체 가능) | ODbL-1.0 | https://www.openstreetmap.org/copyright | 기본 지도 타일 및 저작권 표기 |

---

## 3. 컨테이너 이미지 및 호스트 미들웨어 (`Dockerfile`, `deploy/ncp/*/docker-compose.yml`)

| 이미지 / 소프트웨어 | 버전 / 태그 | 라이선스 | 출처 (Upstream) | 배치 호스트 및 역할 |
| :--- | :--- | :--- | :--- | :--- |
| `python:3.12-slim` | `3.12-slim` (Debian 기반) | PSF-2.0 / 포함된 Debian OSS | https://hub.docker.com/_/python | 앱 빌드 및 비루트 런타임 베이스 |
| `nginx` | `nginx:1.27-alpine` | BSD-2-Clause | https://nginx.org/LICENSE | `vm-lb-mon` TLS 종단, `least_conn` L7 LB, L1 `proxy_cache` |
| `tinyproxy` (`vimagick/tinyproxy`) | `1.11.0` (`@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c`, `linux/amd64`) | GPL-2.0-or-later | https://tinyproxy.github.io/ | `vm-lb-mon` 사설 아웃바운드 프록시 및 도메인 Allowlist |
| `redis` | `redis:7.4-alpine` | RSALv2 / SSPLv1 (이중 라이선스) | https://redis.io/legal/licenses/ | `vm-web01` L2 API 응답 캐시 |
| `postgres` (PostgreSQL) | `postgres:16-alpine` | PostgreSQL License | https://www.postgresql.org/about/licence/ | `vm-web02-data` 운영 DB 및 격리 복구 대상 |
| `prometheus` | `prom/prometheus:v2.55.1` | Apache-2.0 | https://github.com/prometheus/prometheus | `vm-lb-mon` 메트릭 수집 및 경보 규칙 평가 |
| `alertmanager` | `prom/alertmanager:v0.27.0` | Apache-2.0 | https://github.com/prometheus/alertmanager | `vm-lb-mon` 경보 라우팅 |
| `node-exporter` | `prom/node-exporter:v1.8.2` | Apache-2.0 | https://github.com/prometheus/node_exporter | 3대 VM CPU/메모리/디스크 사용률 수집 |
| `grafana` | `grafana/grafana:11.3.1` | AGPL-3.0-only | https://github.com/grafana/grafana | `vm-lb-mon` `127.0.0.1:3000` 대시보드 시각화 |

---

## 4. IaC, DevSecOps CI 및 부하테스트 도구

| 도구 / 액션 | 버전 / 태그 | 라이선스 | 출처 (Upstream) | 사용 목적 |
| :--- | :--- | :--- | :--- | :--- |
| `Terraform` | `1.11.4` (`>=1.11.0,<2.0.0`) | BSL-1.1 (Source-Available) | https://github.com/hashicorp/terraform | NCP 3-VM IaC 프로비저닝 및 S3 `.tflock` 상태 관리 |
| `terraform-provider-ncloud` | `4.0.7` (`>=4.0.7,<5.0.0`) | MPL-2.0 | https://github.com/NaverCloudPlatform/terraform-provider-ncloud | NCP VPC/Subnet/NACL/ACG/Server/Block Storage 리소스 |
| `TFLint` | `v0.54.0` | MPL-2.0 | https://github.com/terraform-linters/tflint | Terraform HCL 정적 린트 |
| `Checkov` | `3.4.5` | Apache-2.0 | https://github.com/bridgecrewio/checkov | Terraform 기본 보안 스캔 + 커스텀 PaC (`terraform/policies/`) |
| `Gitleaks` | `v8.21.2` | MIT | https://github.com/gitleaks/gitleaks | Git 전체 이력 시크릿/API 키 누출 스캔 |
| `Grafana k6` | `v2.4.0` | AGPL-3.0-only | https://github.com/grafana/k6/releases/tag/v2.4.0 | 캐시 전/후 성능 비교 및 장애 페일오버 부하 측정 |
| `actions/checkout` | `@v4` | MIT | https://github.com/actions/checkout | GitHub Actions 저장소 체크아웃 |
| `actions/setup-python` | `@v5` | MIT | https://github.com/actions/setup-python | CI Python 3.12 환경 구성 |
| `hashicorp/setup-terraform` | `@v3` | MPL-2.0 | https://github.com/hashicorp/setup-terraform | CI Terraform CLI 설치 |
| `terraform-linters/setup-tflint` | `@v4` | MIT | https://github.com/terraform-linters/setup-tflint | CI TFLint 설치 |
| `bridgecrewio/checkov-action` | `@v12` | Apache-2.0 | https://github.com/bridgecrewio/checkov-action | CI Checkov PaC 실행 |

---

## 5. 외부 무료 API 및 공식 공개 피드 연동 (`T14`)

| 서비스 | 이용 티어 / 엔드포인트 | 추가 Python 패키지 | 출처 및 약관 | 사용 범위 및 데이터 정책 |
| :--- | :--- | :--- | :--- | :--- |
| `Google Gemini API` (`gemini-3.5-flash-lite`) | Google AI Studio 무료 티어 (`Interactions API v1`, `POST /v1/interactions`; `WAR_ALARM_GEMINI_API_BASE_URL`로 `/v1beta` 오버라이드 가능) | 없음 (`httpx` 직접 호출) | https://ai.google.dev/gemini-api/terms | 공개 OSINT 기사 제목·리드 배치 분류 전용 (비공개·개인정보 미전송, `store=false`, 기본 비활성 `WAR_ALARM_LLM_ENABLED=false`, 사전 실연동 검증은 `scripts/verify_gemini_live.py` 수동 실행) |
| `WHO Health News & Emergencies` | 공식 무료 공개 RSS (`www.who.int`) | 없음 (`feedparser` + `httpx`) | https://www.who.int/about/policies/publishing/copyright | 글로벌 질병·보건·검역 위기 출처 메타데이터·링크 수집 (무인증 공개 피드) |
| `U.S. CISA Cybersecurity Advisories` | 공식 무료 공개 XML/RSS (`www.cisa.gov`, 미 연방 퍼블릭 도메인) | 없음 (`feedparser` + `httpx`) | https://www.cisa.gov/website-policies | 글로벌 사이버 보안·인프라 취약점·랜섬웨어 경보 수집 (무인증 공개 피드) |
| `U.S. Federal Reserve Press Releases` | 공식 무료 공개 RSS (`www.federalreserve.gov`, 미 연방 공식 보도) | 없음 (`feedparser` + `httpx`) | https://www.federalreserve.gov/disclaimer.htm | 글로벌 거시금융·긴급 유동성 스왑 정책 공지 수집 (무인증 공개 피드) |
| `UN News (Peace & Security)` | 공식 무료 공개 RSS (`news.un.org`) | 없음 (`feedparser` + `httpx`) | https://www.un.org/en/about-us/terms-of-use | 글로벌 분쟁·안보·해상 초크포인트 공식 브리핑 수집 (무인증 공개 피드) |
| `질병관리청 (KDCA) 보도자료 RSS` | 공식 무료 공개 RSS (`www.kdca.go.kr`, 공공누리 공개 보도자료) | 없음 (`feedparser` + `httpx`) | https://www.kdca.go.kr | 국내 감염병·콜레라·검역·공중보건 위기 보도자료 수집 (무인증 공개 피드) |
| `KISA 보호나라 (KrCERT) 보안공지 RSS` | 공식 무료 공개 RSS (`knvd.krcert.or.kr`) | 없음 (`feedparser` + `httpx`) | https://www.boho.or.kr | 국내 사이버 침해·취약점·보안 업데이트 권고 수집 (무인증 공개 피드) |
| `행정안전부 (MOIS) 보도자료 RSS` | 공식 무료 공개 RSS (`www.mois.go.kr`, 공공누리 공개 보도자료) | 없음 (`feedparser` + `httpx`) | https://www.mois.go.kr | 국내 재난안전·산불·대피·복구 공식 보도자료 수집 (무인증 공개 피드) |
| `연합뉴스 사회·재난 RSS` | 공식 공개 RSS (`www.yna.co.kr`) | 없음 (`feedparser` + `httpx`) | https://www.yna.co.kr | 국내 기상특보(대설·호우·태풍)·지진·대형 화재·재난 속보 수집 (무인증 공개 피드) |

---

## 6. 라이선스 준수 및 재배포 유의사항

1. **Source-Available / Copyleft 구성 요소 범위**: `Terraform`(BSL-1.1), `Redis 7.4`(RSALv2/SSPLv1), `Grafana`/`k6`(AGPL-3.0), `Tinyproxy`(GPL-2.0), `Paramiko`(LGPL-2.1), `psycopg`(LGPL-3.0)는 모두 내부 운영 인프라, CI 파이프라인 또는 비수정 런타임 컨테이너/패키지 형태로만 사용되며, 수정 바이너리나 호스팅 SaaS 형태로 재배포하지 않습니다.
2. **지도 데이터 출처 표기**: [dashboard.html](src/war_alarm/web/templates/dashboard.html)에서 OpenStreetMap 타일 사용 시 필수 귀속 문구(`© OpenStreetMap contributors`)를 UI에 그대로 유지합니다.
3. **최종 제출 패키징 시**: 본 파일(`THIRD_PARTY.md`)과 [LICENSE](LICENSE)를 루트에 포함해 제출합니다.
