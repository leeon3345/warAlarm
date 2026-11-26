#!/usr/bin/env python3
"""Single-command automated verification runner for WarAlarm.

Runs all local quality, type, security, unit/property-based test, and runtime smoke gates:
  1. ruff check src tests scripts
  2. mypy static type check (core config, classifier, worker, metrics)
  3. Secret scan (AIza Google API key patterns & unredacted credentials)
  4. Full offline pytest suite (unit + governance + Hypothesis invariants)
  5. End-to-end offline mock smoke (`scripts/run_local_mock.py --smoke`)
  6. (optional, `WAR_ALARM_UI_CHECK=1`) Chromium + WebKit UI check against a running server
     (`scripts/ui_crossbrowser_check.py`; URL from `WAR_ALARM_UI_CHECK_URL`, default http://127.0.0.1:8020;
     interpreter from `WAR_ALARM_UI_CHECK_PYTHON` when Playwright lives in another venv)

Writes structured evidence artifacts to `scripts/output/verification_report.json` and
`scripts/output/verification_summary.md` so reviewers only need to inspect the summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = REPO_ROOT / "scripts" / "output"
MYPY_TARGETS = (
    "src/war_alarm/config.py",
    "src/war_alarm/pipeline/base.py",
    "src/war_alarm/pipeline/classifier",
    "src/war_alarm/pipeline/worker.py",
    "src/war_alarm/api/metrics.py",
)
SECRET_SCAN_DIRS = ("src", "tests", "scripts", "deploy", "docs", "wiki", ".env.example")
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{20,}")


@dataclass
class GateResult:
    name: str
    passed: bool
    duration_ms: int
    summary: str


def _resolve_tool(name: str) -> str:
    venv_candidate = Path(sys.executable).parent / name
    if venv_candidate.is_file():
        return str(venv_candidate)
    return name


def _run_subprocess_gate(
    name: str,
    cmd: list[str],
    *,
    env_override: dict[str, str] | None = None,
) -> GateResult:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    src_str = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{src_str}:{existing_pp}" if existing_pp else src_str
    if env_override:
        env.update(env_override)

    t0 = time.perf_counter()
    proc = subprocess.run(  # noqa: S603 - hardcoded internal verification commands only
        cmd,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    tail_lines = [line.strip() for line in combined.splitlines() if line.strip()][-3:]
    summary = " | ".join(tail_lines) if tail_lines else f"exit={proc.returncode}"
    if proc.returncode != 0 and len(summary) > 300:
        summary = summary[:297] + "..."
    return GateResult(
        name=name,
        passed=(proc.returncode == 0),
        duration_ms=elapsed_ms,
        summary=summary,
    )


def _run_secret_scan_gate() -> GateResult:
    t0 = time.perf_counter()
    findings: list[str] = []
    for target_rel in SECRET_SCAN_DIRS:
        target = REPO_ROOT / target_rel
        if not target.exists():
            continue
        files = [target] if target.is_file() else list(target.rglob("*"))
        for fpath in files:
            if not fpath.is_file():
                continue
            if "__pycache__" in fpath.parts or fpath.suffix in {".pyc", ".png", ".jpg", ".pdf", ".db"}:
                continue
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if _GOOGLE_KEY_RE.search(line):
                    findings.append(f"{fpath.relative_to(REPO_ROOT)}:{lineno}")

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    if findings:
        return GateResult(
            name="secret-scan",
            passed=False,
            duration_ms=elapsed_ms,
            summary=f"Found {len(findings)} potential literal Google API key match(es): {findings[:5]}",
        )
    return GateResult(
        name="secret-scan",
        passed=True,
        duration_ms=elapsed_ms,
        summary="0 hardcoded AIza key literals across tracked source/docs/deploy paths",
    )


def main() -> int:
    python_bin = sys.executable
    ruff_bin = _resolve_tool("ruff")
    mypy_bin = _resolve_tool("mypy")
    pytest_bin = _resolve_tool("pytest")

    gates: list[GateResult] = [
        _run_subprocess_gate(
            "ruff-lint",
            [ruff_bin, "check", "src", "tests", "scripts"],
        ),
        _run_subprocess_gate(
            "mypy-typecheck",
            [mypy_bin, *MYPY_TARGETS],
        ),
        _run_secret_scan_gate(),
        _run_subprocess_gate(
            "pytest-offline-and-property",
            [pytest_bin, "-q"],
        ),
        _run_subprocess_gate(
            "runtime-e2e-smoke",
            [python_bin, "scripts/run_local_mock.py", "--smoke"],
        ),
    ]

    if os.environ.get("WAR_ALARM_UI_CHECK") == "1":
        ui_cmd = [
            os.environ.get("WAR_ALARM_UI_CHECK_PYTHON") or python_bin,
            "scripts/ui_crossbrowser_check.py",
            os.environ.get("WAR_ALARM_UI_CHECK_URL", "http://127.0.0.1:8020"),
        ]
        gates.append(_run_subprocess_gate("ui-crossbrowser-optional", ui_cmd))

    all_passed = all(g.passed for g in gates)
    generated_at = datetime.now(timezone.utc).isoformat()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    report = {
        "generated_at_utc": generated_at,
        "all_passed": all_passed,
        "gates": [
            {
                "name": g.name,
                "passed": g.passed,
                "duration_ms": g.duration_ms,
                "summary": g.summary,
            }
            for g in gates
        ],
    }
    report_path = OUTPUT_DIR / "verification_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    md_lines = [
        "# WarAlarm Automated Verification Summary",
        f"- Generated (UTC): `{generated_at}`",
        f"- Overall Status: **{'PASS' if all_passed else 'FAIL'}**",
        "",
        "| Gate | Status | Duration (ms) | Summary |",
        "| :--- | :--- | ---: | :--- |",
    ]
    for g in gates:
        status = "PASS" if g.passed else "FAIL"
        safe_sum = g.summary.replace("|", "\\|")
        md_lines.append(f"| `{g.name}` | **{status}** | {g.duration_ms} | {safe_sum} |")

    summary_md = "\n".join(md_lines) + "\n"
    summary_path = OUTPUT_DIR / "verification_summary.md"
    summary_path.write_text(summary_md, encoding="utf-8")
    print(summary_md)
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
