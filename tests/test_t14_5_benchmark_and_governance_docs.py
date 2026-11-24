"""Offline verification tests for T14-5 false-positive reduction benchmark and final governance docs."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from measure_t14_false_positive_reduction import run_t14_benchmark  # noqa: E402


def test_t14_false_positive_reduction_benchmark_metrics() -> None:
    """Verify progressive false-positive reduction across baseline -> deterministic -> Gemini hybrid."""
    report = run_t14_benchmark(output_path=None)
    assert report["total_benchmark_cases"] == 16
    # T19 Step 5: case 5 ("1952년 기록 편지 … 당시 … 상황 회고") is now excluded by a deterministic retrospective rule
    # instead of depending on the LLM veto (an LLM "not a risk" verdict no longer overrides a rule HIGH/CRITICAL event).
    assert report["deterministic_hard_skip_count"] == 3
    assert report["llm_batch_invoked_count"] == 13

    modes = report["modes"]
    pre = modes["pre_t14_baseline"]
    det = modes["t14_deterministic"]
    hyb = modes["t14_hybrid_gemini"]

    # Map false-positive leaks decline sharply while active recall and 4-domain accuracy stay 100%
    assert pre["false_positive_map_count"] >= 4
    assert pre["false_alarm_total_count"] >= 5
    assert det["false_positive_map_count"] <= 1
    assert hyb["false_positive_map_count"] == 0
    assert hyb["false_alarm_total_count"] == 0

    assert hyb["true_positive_map_and_region_hits"] == 6
    assert hyb["true_positive_recall_pct"] == 100.0
    assert hyb["expanded_domain_hits"] == 4
    assert hyb["expanded_domain_accuracy_pct"] == 100.0

    # Real offline 83-article Yonhap fixture check runs cleanly
    y83 = report["yonhap_83_corpus"]
    assert y83["available"] is True
    assert y83["total_articles"] == 83
    assert y83["t14_exclusion_breakdown"]["historical_event"] >= 1
    assert y83["t14_exclusion_breakdown"]["non_security_lifestyle"] >= 2


def test_report_ai_log_operations_and_tasks_reflect_t14_5_governance_requirements() -> None:
    """Verify REPORT.md priorities/trade-offs, ai-log Cases 11-13, OPERATIONS.md §6.6, and TASKS.md."""
    report_md = (REPO_ROOT / "docs" / "REPORT.md").read_text(encoding="utf-8")
    for token in (
        "1순위",
        "가용성",
        "2순위",
        "성능·확장",
        "트레이드오프",
        "순수 정보 제공 전용",
        "pre_t14_baseline",
        "t14_deterministic",
        "t14_hybrid_gemini",
        "7,748ms",
        "tinyproxy/allowlist.txt",
        "scripts/verify_all.py",
    ):
        assert token in report_md, f"docs/REPORT.md missing required token: {token}"

    ai_log_md = (REPO_ROOT / "ai-log.md").read_text(encoding="utf-8")
    assert "사례 11 (예정)" not in ai_log_md
    for token in ("사례 11.", "사례 12.", "사례 13."):
        assert token in ai_log_md, f"ai-log.md missing required case: {token}"

    ops_md = (REPO_ROOT / "wiki" / "OPERATIONS.md").read_text(encoding="utf-8")
    for token in (
        "### 6.6",
        "WAR_ALARM_GEMINI_API_KEY",
        "recalculate-map --use-llm",
        "verify_all.py",
        "verify_gemini_live.py",
    ):
        assert token in ops_md, f"wiki/OPERATIONS.md missing required T14 ops guidance: {token}"

    tasks_md = (REPO_ROOT / "wiki" / "TASKS.md").read_text(encoding="utf-8")
    assert "| T14-5 |" in tasks_md
    t14_5_line = next(line for line in tasks_md.splitlines() if line.startswith("| T14-5 |"))
    assert "| DONE |" in t14_5_line
