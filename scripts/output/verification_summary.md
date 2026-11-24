# WarAlarm Automated Verification Summary
- Generated (UTC): `2026-11-24T09:53:26.024216+00:00`
- Overall Status: **PASS**

| Gate | Status | Duration (ms) | Summary |
| :--- | :--- | ---: | :--- |
| `ruff-lint` | **PASS** | 80 | All checks passed! |
| `mypy-typecheck` | **PASS** | 1037 | Success: no issues found in 10 source files |
| `secret-scan` | **PASS** | 67 | 0 hardcoded AIza key literals across tracked source/docs/deploy paths |
| `pytest-offline-and-property` | **PASS** | 22375 | tests/test_t15_scope_disaster_and_admin_split.py .....................   [ 98%] \| tests/test_t17_telemetry_timeseries_and_tankers.py ........              [100%] \| ======================= 538 passed, 30 skipped in 19.52s ======================= |
| `runtime-e2e-smoke` | **PASS** | 7495 | WARNI [war_alarm.pipeline.classifier.chain] LLM provider 'gemini:gemini-3.1-flash-lite' rejected request: Gemini API rejected request with HTTP 403: Request to POST /v1/interactions on generativelanguage.googleapis.com not allowed by policy \| WARNI [war_alarm.pipeline.classifier.chain] LLM provider 'gemini:gemini-2.5-flash' rejected request: Gemini API rejected request with HTTP 403: Request to POST /v1/interactions on generativelanguage.googleapis.com not allowed by policy \| WARNI [war_alarm.monitoring.telemetry_signals] AISStream background stream (korea) reconnecting: Unexpected WebSocket status: HTTP/1.1 403 Forbidden |
