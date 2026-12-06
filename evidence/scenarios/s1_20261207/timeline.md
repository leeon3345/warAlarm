# S1 타임라인 (자동 기록)

| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |
| :--- | :--- | :--- | :--- |
| 2026-12-06 15:23:54 | 2026-12-07 00:23:54 | k6 시작(추정 = fault_start − FAULT_WARMUP_SEC 20 s) | k6_failover_output.txt |
| 2026-12-06 15:24:14 | 2026-12-07 00:24:14 | `fault_start_epoch_ms`: `docker stop` 시작 | failover_drill_summary.json |
| 2026-12-06 15:24:15 | 2026-12-07 00:24:15 | `fault_done_epoch_ms`: 정지 완료 | 〃 |
| 2026-12-06 15:24:15 | 2026-12-07 00:24:15 | 첫 정상 응답 `fault_done_to_first_ok_ms` | 〃 |
| 2026-12-06 15:24:17 | 2026-12-07 00:24:17 | 연속 5회 성공 `fault_done_to_stabilized_confirmed_ms` | 〃 |
| 2026-12-06 15:24:43 | 2026-12-07 00:24:43 | `WarAlarmApiDown` pending | prom_failover_range_alerts.json |
| 2026-12-06 15:25:43 | 2026-12-07 00:25:43 | `WarAlarmApiDown` firing | 〃 |
| 2026-12-06 15:25:36 | 2026-12-07 00:25:36 | 컨테이너 복구 완료(`docker start` 후 healthy) | failover_drill_summary.json |
| 2026-12-06 15:25:53 | 2026-12-07 00:25:53 | `WarAlarmApiDown` 마지막 관측(이후 해제) | prom_failover_range_alerts.json |
