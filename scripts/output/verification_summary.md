# WarAlarm Automated Verification Summary
- Generated (UTC): `2026-11-25T16:29:28.360486+00:00`
- Overall Status: **PASS**

| Gate | Status | Duration (ms) | Summary |
| :--- | :--- | ---: | :--- |
| `ruff-lint` | **PASS** | 15 | All checks passed! |
| `mypy-typecheck` | **PASS** | 818 | Success: no issues found in 10 source files |
| `secret-scan` | **PASS** | 64 | 0 hardcoded AIza key literals across tracked source/docs/deploy paths |
| `pytest-offline-and-property` | **PASS** | 33933 | tests/test_t20_step5_sensor_insight.py .........                         [ 99%] \| tests/test_t20_step6_about.py .....                                      [100%] \| ============================= 707 passed in 31.71s ============================= |
| `runtime-e2e-smoke` | **PASS** | 8050 | INFO  [alembic.runtime.migration] Running upgrade 0009_t13_incident_event_time -> 0010_t16_alert_prefs, Add notification_preferences table for outbound Discord/channel filtering. \| INFO  [alembic.runtime.migration] Running upgrade 0010_t16_alert_prefs -> 0011_t17_telemetry_snapshots, Add telemetry_snapshots time-series table for 24h/48h/7d/30d trend and anomaly analysis. \| INFO  [alembic.runtime.migration] Running upgrade 0011_t17_telemetry_snapshots -> 0012_t19_incident_correction, Add correction_note / corrected_at to incidents (T19 Step 4: correction & false-alarm reports). |
