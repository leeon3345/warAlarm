# WarAlarm Automated Verification Summary
- Generated (UTC): `2026-11-27T03:20:39.802050+00:00`
- Overall Status: **PASS**

| Gate | Status | Duration (ms) | Summary |
| :--- | :--- | ---: | :--- |
| `ruff-lint` | **PASS** | 36 | All checks passed! |
| `mypy-typecheck` | **PASS** | 440 | Success: no issues found in 10 source files |
| `secret-scan` | **PASS** | 48 | 0 hardcoded AIza key literals across tracked source/docs/deploy paths |
| `pytest-offline-and-property` | **PASS** | 30490 | tests/test_t21_static_assets.py ...............                          [ 99%] \| tests/test_t21_ui_check_script.py ......                                 [100%] \| ======================= 748 passed, 54 skipped in 28.29s ======================= |
| `runtime-e2e-smoke` | **PASS** | 9375 | INFO  [alembic.runtime.migration] Running upgrade 0010_t16_alert_prefs -> 0011_t17_telemetry_snapshots, Add telemetry_snapshots time-series table for 24h/48h/7d/30d trend and anomaly analysis. \| INFO  [alembic.runtime.migration] Running upgrade 0011_t17_telemetry_snapshots -> 0012_t19_incident_correction, Add correction_note / corrected_at to incidents (T19 Step 4: correction & false-alarm reports). \| INFO  [alembic.runtime.migration] Running upgrade 0012_t19_incident_correction -> 0013_t21_correction_kind, Add correction_kind to incidents (T21 Step 0: alert-text correction vs. incident denial). |
| `ui-crossbrowser-optional` | **PASS** | 94176 | webkit   about            1440x900  -                 0       0        0  PASS \| webkit   about            375x812   -                 0       0        0  PASS \| 16/16 combinations passed; screenshots in /Users/leeon/Desktop/warAlarm/.claude/worktrees/t21-browser-maritime-analysis-3e56f2/evidence/ui_t21 |
