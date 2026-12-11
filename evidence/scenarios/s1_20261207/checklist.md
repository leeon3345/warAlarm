# S1 증거 체크리스트 (자동)

장애 구간 실패 요청: 0건, 총 k6 실패: 0건 (오류율 %는 k6 요약에서 계산)

## 목표
- [x] 무중단 전환 (`zero_downtime_transition = true`) — fault_window_failed_requests=0
- [x] 안정화 ≤ 30 s — fault_done_to_stabilized_confirmed_ms=1193
- [x] 정지 완료 후 지연 프로브(> 500 ms) ≤ 3건 — post_stop_degraded_probe_count=0

## 파일
- [x] `k6_failover_output.txt`
- [x] `failover_drill_summary.json`
- [x] `prom_failover_poll_timeline.jsonl`
- [x] `nginx_upstream_log.txt`
- [x] `smoke_before.txt`
- [x] `timeline.md`
- [x] Prometheus 캡처 3장 (사람) — `prom_1_up.png`, `prom_2_requests_by_instance.png`, `prom_3_alerts.png`
- [x] `smoke_after.txt`
