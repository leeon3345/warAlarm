# Third-Party Open-Source & External Component Notices

본 문서는 `war-alarm` 프로젝트([LICENSE](LICENSE): **MIT License**, Copyright (c) 2026 Lee on 32203345)에서 사용하는 Python 패키지, 프론트엔드·지도 데이터, 컨테이너 이미지, `Dockerfile` OS 패키지, IaC/DevSecOps/부하테스트 도구, 외부 무료 공개 피드 및 텔레메트리 API의 버전, 라이선스 및 출처를 정리합니다.

---

## 1. Python 백엔드 · CLI 라이브러리 (`pyproject.toml` · `.venv` 기준)

| 구성 요소 | 버전 / 제약 | 라이선스 | 출처 (Upstream) | 사용 목적 |
| :--- | :--- | :--- | :--- | :--- |
| `fastapi` | `0.162.0` (`>=0.111.0,<1.0.0`) | MIT | https://github.com/fastapi/fastapi | REST API, 헬스/레디니스 프로브, 웹 SSR 라우팅 |
| `uvicorn` | `0.54.0` (`>=0.30.0,<1.0.0`) | BSD-3-Clause | https://github.com/encode/uvicorn | ASGI 애플리케이션 서버 |
| `sqlalchemy` | `2.0.55` (`>=2.0.30,<2.1.0`) | MIT | https://www.sqlalchemy.org | ORM 및 PostgreSQL/SQLite 트랜잭션 계층 |
| `psycopg` / `psycopg-binary` | `3.3.6` (`>=3.1.18,<4.0.0`) | LGPL-3.0-only | https://psycopg.org/ | PostgreSQL 16 드라이버 (pip 동적 링크) |
| `alembic` | `1.20.1` (`>=1.13.1,<2.0.0`) | MIT | https://alembic.sqlalchemy.org | DB 스키마 마이그레이션 (`migrate` 컨테이너) |
| `pydantic` | `2.14.1` (`>=2.7.0,<3.0.0`) | MIT | https://github.com/pydantic/pydantic | API 스키마 검증 및 JSON 직렬화 |
| `pydantic-settings` | `2.16.2` (`>=2.2.1,<3.0.0`) | MIT | https://github.com/pydantic/pydantic-settings | 환경 변수 기반 `Settings` 로더 |
| `httpx` | `0.28.1` (`>=0.27.0,<1.0.0`) | BSD-3-Clause | https://www.python-httpx.org | OSINT 피드 수집, Webhook 및 Gemini REST API 직접 호출 HTTP 클라이언트 |
| `feedparser` | `6.0.14` (`>=6.0.11,<7.0.0`) | BSD-2-Clause | https://github.com/kurtmckee/feedparser | RSS/Atom 뉴스 피드 파싱 |
| `trafilatura` | `2.3.1` (`>=1.8.0,<3.0.0`) | Apache-2.0 | https://github.com/adbar/trafilatura | 기사 본문 텍스트 추출 |
| `jinja2` | `3.1.6` (`>=3.1.4,<4.0.0`) | BSD-3-Clause | https://jinja.palletsprojects.com/ | 상황판 HTML 템플릿 렌더링 |
| `cryptography` | `44.0.3` (`>=42.0.0,<45.0.0`) | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography | HKDF/AES-256-GCM 오프사이트 백업 암호화 |
| `keyring` | `25.7.0` (`>=25.0.0`) | MIT | https://github.com/jaraco/keyring | 로컬 운영 시크릿 키링 연동 |
| `redis` (`redis-py`) | `5.3.1` (`>=5.0.0,<6.0.0`) | MIT | https://github.com/redis/redis-py | L2 지도 응답 캐시 클라이언트 (`cache.py`) |
| `prometheus-client` | `0.26.0` (`>=0.20.0,<1.0.0`) | Apache-2.0 | https://github.com/prometheus/client_python | `/metrics` Prometheus 메트릭 노출 (`metrics.py`) |
| `paramiko` | `3.5.1` (`>=3.4.0,<4.0.0`) | LGPL-2.1-only | https://github.com/paramiko/paramiko | 암호화 백업 아카이브 SFTP Chroot 전송/복원 (`sftp.py`, pip 동적 링크) |
| `pytest` (dev) | `8.4.2` (`>=8.2.0,<9.0.0`) | MIT | https://docs.pytest.org/ | 단위·거버넌스·인프라 정책 테스트 |
| `ruff` (dev) | `0.17.6` (`>=0.8.0,<1.0.0`) | MIT | https://github.com/astral-sh/ruff | 정적 린트 및 보안(`S`) 규칙 검사 |
| `mypy` (dev) | `1.20.2` (`>=1.13.0,<2.0.0`) | MIT | https://github.com/python/mypy | 핵심 모듈 정적 타입 검증 |
| `hypothesis` (dev) | `6.170.17` (`>=6.115.0,<7.0.0`) | MPL-2.0 | https://github.com/HypothesisWorks/hypothesis | 속성 기반 불변량 퍼징 테스트(개발 검증 전용) |
| `playwright` (dev) | `1.65.2` (`>=1.49.0,<2.0.0`) | Apache-2.0 | https://github.com/microsoft/playwright-python | 크롬·WebKit 교차 브라우저 점검·PDF 생성(개발 검증 전용, 런타임 이미지 미포함) |
| `diagrams` (문서 도식 아이콘) | `0.25.1` (공식 컴포넌트 PNG 번들) | MIT | https://diagrams.mingrammer.com | 보고서 도식(`scripts/render_report_diagrams.py`) 컴포넌트 식별 아이콘 (`docs/img/icons/`, 문서 빌드 전용) |

---

## 2. 프론트엔드 · 지리공간 데이터 (`src/war_alarm/web/`)

| 구성 요소 | 버전 / 규격 | 라이선스 | 출처 (Upstream) | 사용 목적 |
| :--- | :--- | :--- | :--- | :--- |
| `Leaflet` (JS/CSS/마커 이미지) | `1.9.4` (자체 호스팅: `src/war_alarm/web/static/vendor/leaflet/1.9.4/`, npm `leaflet@1.9.4` 배포본과 바이트 동일, 라이선스 원문 `LICENSE` 동봉) | BSD-2-Clause | https://leafletjs.com | 상황판 다크 지도 마커/팝업 렌더링 (외부 CDN 미사용) |
| `Chart.js` 등 외부 차트 라이브러리 | **미사용** | — | — | 해상 동향·시계열 차트는 외부 라이브러리/CDN 없이 자체 인라인 SVG(`src/war_alarm/web/static/js/maritime_panel.js`, `dashboard.html`)로 직접 렌더링 |
| `OpenStreetMap` 타일 데이터 | `tile.openstreetmap.org` (기본값, `WAR_ALARM_MAP_TILE_URL`로 교체 가능) | ODbL-1.0 | https://www.openstreetmap.org/copyright | 기본 지도 타일 및 저작권 표기(`© OpenStreetMap contributors`), 정책 준수용 `Referrer-Policy: strict-origin-when-cross-origin` |

---

## 3. 컨테이너 이미지 및 `Dockerfile` OS 패키지 (`Dockerfile`, `deploy/ncp/*/docker-compose.yml`)

| 이미지 / 소프트웨어 | 버전 / 태그 | 라이선스 | 출처 (Upstream) | 배치 호스트 및 역할 |
| :--- | :--- | :--- | :--- | :--- |
| `python:3.12-slim` | `3.12-slim` (Debian 기반) | PSF-2.0 / 포함된 Debian OSS | https://hub.docker.com/_/python | 앱 빌드 및 비루트 런타임 베이스 (`builder`에만 `build-essential`, `libpq-dev` 설치 후 폐기) |
| `postgresql-client-16` | PostgreSQL 16 PGDG (`Dockerfile` `runner`) | PostgreSQL License | https://www.postgresql.org/about/licence/ | 앱 컨테이너 내 `pg_dump`/`pg_restore` 16 버전 정합 (`ca-certificates`, `curl` 함께 설치) |
| `nginx` | `nginx:1.27-alpine` | BSD-2-Clause | https://nginx.org/LICENSE | `vm-lb-mon` TLS 종단, `least_conn` L7 LB, L1 `proxy_cache` |
| `tinyproxy` (`vimagick/tinyproxy`) | `1.11.0` (`@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c`, `linux/amd64`) | GPL-2.0-or-later | https://tinyproxy.github.io/ | `vm-lb-mon` 사설 아웃바운드 프록시 및 도메인 Allowlist (미수정 별도 컨테이너 프로세스) |
| `redis` | `redis:7.4-alpine` | RSALv2 / SSPLv1 (이중 라이선스) | https://redis.io/legal/licenses/ | `vm-web01` L2 API 응답 캐시 (미수정 내부 캐시) |
| `postgres` (PostgreSQL) | `postgres:16-alpine` | PostgreSQL License | https://www.postgresql.org/about/licence/ | `vm-web02-data` 운영 DB 및 격리 복구 드릴(`db-drill`) |
| `prometheus` | `prom/prometheus:v2.55.1` | Apache-2.0 | https://github.com/prometheus/prometheus | `vm-lb-mon` 메트릭 수집 및 경보 규칙 평가 |
| `alertmanager` | `prom/alertmanager:v0.27.0` | Apache-2.0 | https://github.com/prometheus/alertmanager | `vm-lb-mon` 경보 라우팅 |
| `node-exporter` | `prom/node-exporter:v1.8.2` | Apache-2.0 | https://github.com/prometheus/node_exporter | 3대 VM CPU/메모리/디스크 사용률 수집 |
| `grafana` | `grafana/grafana:11.3.1` | AGPL-3.0-only | https://github.com/grafana/grafana | `vm-lb-mon` `127.0.0.1:3000` 운영 대시보드 시각화 (미수정 내부 모니터링, 외부 공개·재배포 없음) |

---

## 4. IaC, DevSecOps CI 및 부하테스트 도구

| 도구 / 액션 | 버전 / 태그 | 라이선스 | 출처 (Upstream) | 사용 목적 |
| :--- | :--- | :--- | :--- | :--- |
| `Terraform` | `1.11.4` (`>=1.11.0,<2.0.0`) | BSL-1.1 (Source-Available) | https://github.com/hashicorp/terraform | NCP 3-VM IaC 프로비저닝 및 S3 `.tflock` 상태 관리 |
| `terraform-provider-ncloud` | `4.0.7` (`>=4.0.7,<5.0.0`) | MPL-2.0 | https://github.com/NaverCloudPlatform/terraform-provider-ncloud | NCP VPC/Subnet/NACL/ACG/Server/Block Storage 리소스 |
| `TFLint` | `v0.54.0` | MPL-2.0 | https://github.com/terraform-linters/tflint | Terraform HCL 정적 린트 |
| `Checkov` | `3.4.5` | Apache-2.0 | https://github.com/bridgecrewio/checkov | Terraform 기본 보안 스캔 + 커스텀 PaC (`terraform/policies/`) |
| `Gitleaks` | `v8.21.2` | MIT | https://github.com/gitleaks/gitleaks | Git 전체 이력 시크릿/API 키 누출 스캔 |
| `Grafana k6` | `v2.4.0` | AGPL-3.0-only | https://github.com/grafana/k6/releases/tag/v2.4.0 | 캐시 전/후 성능 비교 및 장애 페일오버 부하 측정 (별도 CLI 측정 도구) |
| `actions/checkout` | `@v4` | MIT | https://github.com/actions/checkout | GitHub Actions 저장소 체크아웃 |
| `actions/setup-python` | `@v5` | MIT | https://github.com/actions/setup-python | CI Python 3.12 환경 구성 |
| `hashicorp/setup-terraform` | `@v3` | MPL-2.0 | https://github.com/hashicorp/setup-terraform | CI Terraform CLI 설치 |
| `terraform-linters/setup-tflint` | `@v4` | MIT | https://github.com/terraform-linters/setup-tflint | CI TFLint 설치 |
| `bridgecrewio/checkov-action` | `@v12` | Apache-2.0 | https://github.com/bridgecrewio/checkov-action | CI Checkov PaC 실행 |
| `Graphviz` (`dot`, 참고) | `16.1.2` (Homebrew) | EPL-1.0 | https://graphviz.org | 도식 실험 단계 레이아웃 검토용(최종 도식은 `scripts/render_report_diagrams.py` 단일 생성) |
| `@iconify-json/logos` | `1.2.21` | CC0-1.0 | https://github.com/iconify/icon-sets | Gemini·Discord·Telegram·Slack·Docker·Terraform·GitHub·GitHub Actions·Python 공식 컴포넌트 식별 아이콘(오프라인 추출·SVG base64 내장) |
| `@iconify-json/simple-icons` | `1.2.105` | CC0-1.0 | https://github.com/simple-icons/simple-icons | k6·OpenStreetMap 식별 아이콘(오프라인 패키지 추출, 웹 직접 내려받기 미사용) |

---

## 5. 외부 무료 API · 공식 공개 피드 · 정량 텔레메트리 출처 (`seed.py` 30종 + `telemetry_signals.py`)

### 5.1 AI 분류 API 및 글로벌·국내 OSINT RSS 피드 (`src/war_alarm/collector/seed.py`, 총 30종: 활성 27 · 폐기 3)

| 서비스 / 출처 | 도메인 / 엔드포인트 | 출처 및 약관 | 사용 범위 및 데이터 정책 |
| :--- | :--- | :--- | :--- |
| `Google Gemini API` (`gemini-3.5-flash-lite`) | `generativelanguage.googleapis.com` (`POST /v1/interactions`) | https://ai.google.dev/gemini-api/terms | 공개 기사 제목·요약 배치 분류 전용 (`store=false`, 기본 비활성 `WAR_ALARM_LLM_ENABLED=false`) |
| 미 국방·안보 공식 피드 (4종: 활성 3 · 폐기 1) | `www.pacom.mil` (USINDOPACOM), `www.defense.gov` (DoD), `www.dvidshub.net` (DVIDS), `www.osan.af.mil` *(retired)* | 각 미 연방·국방 공개 포털 이용약관 (퍼블릭 도메인) | 미 인도태평양사령부·국방부·주한미군 공식 보도자료 (무인증 공개 RSS) |
| 국제기구·미 연방 공식 피드 (5종) | `www.who.int` (WHO), `www.cisa.gov` (CISA), `www.federalreserve.gov` (Fed), `news.un.org` (UN), `www.ecb.europa.eu` (ECB) | 각 기관 저작권·면책 조항 (`who.int`, `cisa.gov`, `federalreserve.gov`, `un.org`, `ecb.europa.eu`) | 질병·보건, 사이버 경보, 거시금융, UN 안보, 유럽 중앙은행 공식 공지 |
| 한국 정부·공공 공식 피드 (4종: 활성 3 · 폐기 1) | `www.kdca.go.kr` (질병관리청), `knvd.krcert.or.kr` (KISA 보호나라), `www.mois.go.kr` (행정안전부), `www.korea.kr` *(retired)* | 공공누리 / 각 기관 이용 안내 (`boho.or.kr`, `kdca.go.kr`, `mois.go.kr`) | 국내 감염병·사이버 보안·재난안전 공식 보도자료 |
| 국내외 언론·기타 피드 (17종: 활성 16 · 폐기 1) | `www.yna.co.kr` (연합뉴스 북한·국제·사회 3), `news.sbs.co.kr` (SBS), `rss.donga.com` (동아일보), `news.google.com` (채널A 검색 RSS), `feeds.bbci.co.uk` (BBC Asia/Europe/World 3), `subscribe.stripes.com` (Stars and Stripes), `moxie.foxnews.com` (Fox News 2), `rss.dw.com` (DW), `rss.cnn.com` (CNN), `www.france24.com`, `www.euronews.com`, `www.weforum.org` *(retired)* | 각 언론사·RSS 제공자 저작권 약관 | 제목·요약·원문 링크만 대시보드에 표시(기사 본문 전문 재게시 금지) |

### 5.2 정량 텔레메트리·해상·항공·지진 API (`src/war_alarm/monitoring/telemetry_signals.py`, `tinyproxy/allowlist.txt`)

| 서비스 | 엔드포인트 / 호스트 | 출처 및 약관 | 사용 목적 및 제한 |
| :--- | :--- | :--- | :--- |
| `USGS Earthquake Hazards` | `earthquake.usgs.gov` (`/earthquakes/feed/v1.0/summary/2.5_day.geojson`) | https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits (미 연방 퍼블릭 도메인) | 한반도 주변 지진 규모·깊이 모니터링 |
| `NOAA Space Weather (SWPC)` | `services.swpc.noaa.gov` (`/products/alerts.json`) | https://www.weather.gov/disclaimer (미 연방 퍼블릭 도메인) | 태양풍·지자기 경보(통신·GPS 교란 참고) |
| `FAA NAS Status` | `nasstatus.faa.gov` (`/api/airport-events`) | https://www.faa.gov/web_policies (미 연방 퍼블릭 도메인) | 미국 주요 공항 운항 지연·폐쇄 이벤트 |
| `adsb.fi` / `adsb.lol` / `OpenSky Network` | `opendata.adsb.fi`, `api.adsb.lol`, `opensky-network.org` | 각 공개 ADS-B 커뮤니티·연구 API 이용조건 (`opensky-network.org`) | 군용기 표본 수 및 위치 정확도(`NACp`) 기반 GPS 교란 지수 산출 |
| `Yahoo Finance` | `query1.finance.yahoo.com` (`/v8/finance/chart/{symbol}`) | https://legal.yahoo.com | 원/달러·코스피·브렌트유 등 거시 지표 참고(투자 권유 아님) |
| `AISStream.io` | `stream.aisstream.io` (WebSocket) | https://aisstream.io | 한반도·글로벌 해상 요충지 실시간 선박 표본 (선택적 무료 키, `web01` 단독 연결) |
| `Global Fishing Watch (GFW) v3` | `gateway.api.globalfishingwatch.org` (`/v3/4wings/report`) | https://globalfishingwatch.org/terms-of-use/ | 서해 조업시간·다크 선박 비율 분석 (선택적 무료 토큰) |
| `해양수산부 GICOMS / 국립해양조사원` | `www.gicoms.go.kr`, `www.khoa.go.kr` | https://www.gicoms.go.kr / https://www.khoa.go.kr | 국내 연안 선박·해양 관측 보조 지표 |

---

## 6. 라이선스 준수 및 재배포 유의사항

1. **Source-Available / Copyleft 구성 요소 사용 방식**:
   - `Terraform`(BSL-1.1), `Grafana k6`(AGPL-3.0-only), `Checkov`·`TFLint`는 **개발·배포·측정용 독립 CLI 도구**로만 실행한다.
   - `Tinyproxy`(GPL-2.0-or-later), `Grafana 11.3.1`(AGPL-3.0-only, `127.0.0.1` 관리자 루프백 바인딩 전용), `Redis 7.4`(RSALv2/SSPLv1)는 모두 **소스 코드를 수정하지 않은 공식 컨테이너 이미지의 별도 프로세스**로 내부 운영에만 사용하며, 수정 바이너리 배포나 상용 호스팅 SaaS 형태로 제공하지 않는다.
   - `psycopg`(LGPL-3.0-only), `paramiko`(LGPL-2.1-only)는 **미수정 PyPI 배포본을 `pip`로 설치해 동적 import** 방식으로만 사용한다.
2. **지도 데이터 및 언론 저작권**: `src/war_alarm/web/templates/dashboard.html` 등에서 OpenStreetMap 타일 사용 시 필수 귀속 문구(`© OpenStreetMap contributors`)를 UI에 유지한다. RSS/언론 기사는 제목·요약·원문 링크만 표시하고 본문 전문은 재게시하지 않는다.
3. **최종 제출 패키징 시**: 본 파일(`THIRD_PARTY.md`)과 [LICENSE](LICENSE)를 루트에 포함해 제출한다(`scripts/package_submission.sh`).
