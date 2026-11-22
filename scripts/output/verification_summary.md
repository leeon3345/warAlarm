# WarAlarm Automated Verification Summary
- Generated (UTC): `2026-11-22T04:06:54.191642+00:00`
- Overall Status: **PASS**

| Gate | Status | Duration (ms) | Summary |
| :--- | :--- | ---: | :--- |
| `ruff-lint` | **PASS** | 20 | All checks passed! |
| `mypy-typecheck` | **PASS** | 243 | Success: no issues found in 10 source files |
| `secret-scan` | **PASS** | 67 | 0 hardcoded AIza key literals across tracked source/docs/deploy paths |
| `pytest-offline-and-property` | **PASS** | 18163 | tests/test_t14_5_benchmark_and_governance_docs.py ..                     [ 96%] \| tests/test_t15_scope_disaster_and_admin_split.py ....................    [100%] \| ======================= 518 passed, 30 skipped in 15.76s ======================= |
| `runtime-e2e-smoke` | **PASS** | 6878 | INFO  [alembic.runtime.migration] Running upgrade 0009_t13_incident_event_time -> 0010_t16_alert_prefs, Add notification_preferences table for outbound Discord/channel filtering. \| WARNI [war_alarm.pipeline.classifier.chain] LLM provider 'gemini' rejected request: Gemini API rejected request with HTTP 403: Request to POST /v1/interactions on generativelanguage.googleapis.com not allowed by policy \| WARNI [war_alarm.pipeline.classifier.chain] LLM provider 'gemini' rejected request: Gemini API rejected request with HTTP 403: Request to POST /v1/interactions on generativelanguage.googleapis.com not allowed by policy |
