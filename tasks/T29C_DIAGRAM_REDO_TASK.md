# T29-C. 도식 재작업 (공식 아이콘 + 자동 레이아웃) 및 보고서 브랜치 통합

- 작성: 2026-12-04 (설계 세션, 사용자 피드백: "아이콘이 직관적이지 않고 선이 어수선하다")
- 시작 조건: **main(9b80ab2 이후) 기준 새 워크트리.** 레포 본체의 브랜치를 바꾸지 않는다.
- 예상 작업 시간: 3~4시간
- 규칙: T29와 같음(수치 지어내기 금지, `src/`·`deploy/`·`scripts/deploy/` 수정 금지, `[실측 대기]` 118건 보존).

## 현재 상태 (두 갈래)
- main: Mermaid 도식 1~11(`claude/dreamy-jepsen-94ef87` 병합, 표지 과목명 수정 포함).
- `claude/t29b-report-diagrams`(f60caa3, c0de9db 기준): 손으로 그린 아이콘 SVG 11종(`scripts/render_report_diagrams.py`) + REPORT 본문 보강(§4.4 관리자 잠금 대조표, §5 k6 조건·3축 분석, 화면 1~10 그리드, §12.2 교차 검증, 분량 24쪽). **도식은 버리고 본문 보강만 가져온다.**

## Step 1. 본문 보강만 가져오기
- [ ] `claude/t29b-report-diagrams`의 REPORT.md·REPORT_FILL_MAP.md 변경 중 **도식이 아닌 내용**(위 목록)을 main 위로 옮긴다. 충돌 시 main의 그림 번호·캡션·과목명을 기준으로. `render_report_diagrams.py`와 그 SVG는 가져오지 않는다.

## Step 2. 아키텍처형 도식 = 공식 아이콘 + Graphviz 자동 배치
대상: 그림 1(운영 아키텍처), 그림 6(네트워크·보안 구역).
- [ ] Python `diagrams`(mingrammer, MIT, Graphviz 기반) 사용. `graph_attr`: `splines=ortho`, `nodesep`/`ranksep` 넉넉히, `rankdir=LR` 또는 `TB` 하나로 통일. 구역(VPC·서브넷)은 `Cluster`.
- [ ] 아이콘: `diagrams` 내장(onprem: nginx·postgresql·redis·prometheus·grafana·docker, programming: fastapi 등). 내장에 없는 것(tinyproxy, k6, Gemini, gitleaks, NCP)은 **Iconify 오프라인 패키지**(`npm i @iconify-json/logos @iconify-json/simple-icons`, 둘 다 CC0/MIT 계열 — 실제 라이선스를 확인해 적기)에서 SVG를 뽑아 `Custom` 노드로. 웹에서 이미지 내려받기 금지(패키지만).
- [ ] 아이콘은 **구성 요소를 식별하는 용도로만** 쓴다(우리 서비스 로고처럼 쓰지 않음). 사용한 아이콘 세트·라이선스를 `THIRD_PARTY.md`에 추가.
- [ ] 노드·포트·IP는 terraform ACG/NACL, compose, nginx, tinyproxy 설정에서 읽어 맞춘다(T29-B 대조표 재사용).

## Step 3. 흐름형 도식 = Mermaid 유지, 선 정리
대상: 그림 2·3·4·5·7·8·9·10·11.
- [ ] 선 규칙: 한 도식에 선 **12개 이하**, 교차 최소화, 한 방향 흐름(LR 또는 TB 하나), 같은 경로는 한 선으로 묶고 라벨은 짧게(포트·동작 2~4단어). 세부는 그림 아래 번호 목록으로 뺀다.
- [ ] 단계형은 번호 배지(①②③)로 순서를 보여 주고 되돌아가는 선을 줄인다. 시퀀스(2·9·10)는 `sequenceDiagram`의 `autonumber`·`rect` 구역 사용.
- [ ] 필요하면 Mermaid 아이콘 팩(`architecture-beta` + mermaid-cli `--iconPacks @iconify-json/logos`)을 시험하되, 레이아웃이 더 나빠지면 쓰지 않는다.
- [ ] 같은 색 체계(구역=점선 회색, 컴포넌트=실선, 경보 경로=빨강, 백업 경로=초록 등)를 범례로 한 번만 설명.

## Step 4. 빌드·검수
- [ ] `build_report_pdf.sh`에 `diagrams` 렌더 단계 추가(Graphviz 필요 시 사람에게 `brew install graphviz` 요청). 생성물은 `docs/img/diagram_NN.svg`(PNG 아님, 확대해도 선명).
- [ ] 페이지 이미지로 시각 검수: 선 교차, 글자 겹침, 아이콘 크기 통일, 다크 표지와 라이트 본문 대비. 전후 비교 캡처를 `evidence/t29c/`에.
- [ ] 본문 쪽수 ≤ 30, 과목명 "인프라 설계 및 구축", `[실측 대기]` 118건·`REPORT_FILL_MAP.md` 줄 번호 동기화, 링크 깨짐 0, 공인 IP·시크릿 0.
- [ ] `scripts/package_submission.sh 00000000 DRYRUN`으로 **압축 해제본 `--no-git` gitleaks**가 `.gitleaksignore`의 작업 트리 지문(상대 경로)과 실제로 맞아 통과하는지 확인(T28-B가 확인 못 한 항목). 안 맞으면 보고.

## 완료 보고 양식
1. 커밋·브랜치, 가져온 본문 보강 목록
2. 도식별 도구(diagrams/Mermaid)·선 개수·아이콘 출처
3. 전후 캡처 경로, 쪽수, 패키지 gitleaks 결과
