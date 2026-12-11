# 운영 시나리오 (`scenarios/`)

안내서 규칙: 시나리오 **2개 이상**, 그중 하나는 **S1 또는 S4**. 이 폴더는 **둘 다** 선택했다. 두 시나리오 모두 2026-12-07 NCP에서 실행했고, 드러난 결함은 2026-12-11에 코드로 고쳤다(요약은 리포트 §7).

| ID | 문서 | 상황 | 대응 목표(수치) | 상태 |
| :-: | :--- | :--- | :--- | :--- |
| S1 | [`S1_web01_down_under_load.md`](S1_web01_down_under_load.md) | 트래픽 중 `vm-web01` 정지 | 장애 구간 사용자 오류율 < 1 %, 무중단 전환, 안정화 ≤ 30 s | ✅ 실패 0건, 안정화 1.19 s · 개선 ①③ 반영 |
| S4 | [`S4_dummy_secret_leak_and_egress.md`](S4_dummy_secret_leak_and_egress.md) | 더미 API 키 커밋 탐지 + 비인가 도메인 아웃바운드 시도 | 탐지 100 %(CI·로컬), 비인가 도메인 요청 0건 통과, 폐기·로테이션 절차 ≤ 10분 | ✅ 탐지 3 s(로컬), 통과 0건, 로테이션 47 s · 개선 ② 반영 |

## 공통 규칙
- **안전**: 실제 공격 도구, 악성코드, 실제 개인정보를 쓰지 않는다. 비밀은 **더미 값**(실행 시 무작위 생성)과 모의 로그만 쓴다. 더미 키를 커밋한 브랜치는 **병합·push하지 않고 폐기**한다.
- **증거 저장**: `evidence/scenarios/s1_<날짜>/`, `evidence/scenarios/s4_<날짜>/` (`scripts/deploy/go.sh s1`, `go.sh s4`가 자동 생성). 파일명은 각 문서의 증거 체크리스트를 따른다. IP·계정·키가 보이는 캡처는 마스킹하고, 마스킹이 불가능하면 찍지 않고 사유를 적는다(자동 판정에 맡기지 않는다).
- **공통 측정 도구**

  | 도구 | 용도 | 위치 |
  | :--- | :--- | :--- |
  | `k6` | 부하·실패 요청·페일오버 프로브 | `scripts/loadtest/k6_waralarm_loadtest.js` |
  | `run_ncp_benchmark.sh` | 3-VM 전환·장애 주입·타임라인 집계 | `scripts/loadtest/run_ncp_benchmark.sh` (`failover` 명령) |
  | Prometheus | `up`, 인스턴스별 요청 증분, `ALERTS` | lb `127.0.0.1:9090` (SSH 터널) |
  | nginx 로그 | 업스트림 장애·재시도 | `docker logs waralarm_lb_nginx` |
  | `gitleaks` | 시크릿 탐지(로컬 `zricethezav/gitleaks:v8.21.2`, CI `infra-ci.yml`) | **일반 `git clone` 사본에서 실행**(워크트리에서는 스캔이 실패하고도 "no leaks found"가 나온다) |
  | `go.sh` (`s1`, `s4`) | 시나리오 전·후 스모크, 장애 주입/S4 검증, 타임라인 자동 기록 | `scripts/deploy/go.sh` |
  | `scripts/deploy/smoke_ncp.sh` | 시나리오 전·후 건강 확인 | `evidence/infra/smoke_<날짜>.txt` |
- **시각 기준**: 모든 타임라인은 UTC와 KST를 함께 적고, 분 단위로 쓴다(k6·`run_ncp_benchmark.sh`는 epoch ms).
- 배포 당일 순서는 [`docs/DEPLOY_RUNBOOK.md`](../docs/DEPLOY_RUNBOOK.md) §0(`go.sh`) 및 §4의 8)번이다.
