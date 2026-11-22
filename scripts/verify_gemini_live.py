#!/usr/bin/env python3
"""Opt-in live compatibility smoke check against Google Gemini Interactions API.

Never runs in automated offline CI; intended for manual pre-activation verification
using `WAR_ALARM_GEMINI_API_KEY` from the operator's environment:

    WAR_ALARM_GEMINI_API_KEY=... PYTHONPATH=src .venv/bin/python scripts/verify_gemini_live.py
    WAR_ALARM_GEMINI_API_KEY=... PYTHONPATH=src .venv/bin/python scripts/verify_gemini_live.py \\
        --base-url https://generativelanguage.googleapis.com/v1beta
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from war_alarm.notifier.base import sanitize_error_message  # noqa: E402
from war_alarm.pipeline.classifier.base import ArticleClassificationInput, ClassifierError  # noqa: E402
from war_alarm.pipeline.classifier.gemini import GeminiArticleClassifier  # noqa: E402


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a 2-article live smoke verification against Gemini Interactions REST API."
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("WAR_ALARM_GEMINI_API_BASE_URL", "https://generativelanguage.googleapis.com"),
        help="Base URL (e.g. https://generativelanguage.googleapis.com or .../v1beta).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("WAR_ALARM_GEMINI_MODEL", "gemini-3.5-flash-lite"),
        help="Gemini model name.",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=20.0,
        help="HTTP request timeout in seconds.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    api_key = os.environ.get("WAR_ALARM_GEMINI_API_KEY", "").strip()
    if not api_key:
        print(
            json.dumps(
                {
                    "status": "missing_api_key",
                    "message": "Set WAR_ALARM_GEMINI_API_KEY in environment to run live Gemini API verification.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    sample_items = [
        ArticleClassificationInput(
            id=1,
            source_id="us-dod-releases-rss",
            published_at="2026-11-20T00:00:00+00:00",
            title="Soldier Accounted For From Korean War After 70 Years",
            lead="DPAA identified the remains of a U.S. Army soldier killed near Pyongyang in 1950.",
        ),
        ArticleClassificationInput(
            id=2,
            source_id="kr-yonhap-nk-rss",
            published_at="2026-11-20T01:00:00+00:00",
            title="북한, 평양 순안 일대서 동해상으로 탄도미사일 발사",
            lead="합동참모본부는 오늘 오전 평양 순안 일대서 발사된 탄도미사일을 포착했다.",
        ),
    ]

    clf = GeminiArticleClassifier(
        api_key=api_key,
        model=args.model,
        base_url=args.base_url,
        timeout_sec=args.timeout_sec,
    )
    started = time.perf_counter()
    try:
        results = clf.classify_batch(sample_items)
    except ClassifierError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        print(
            json.dumps(
                {
                    "status": "error",
                    "endpoint": clf.endpoint_url,
                    "model": clf.model_name,
                    "latency_ms": elapsed_ms,
                    "http_status": exc.status_code,
                    "error": sanitize_error_message(exc.message, extra_secrets=[api_key]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    finally:
        clf.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    summary = {
        "status": "ok" if len(results) == len(sample_items) else "partial",
        "endpoint": clf.endpoint_url,
        "model": clf.model_name,
        "latency_ms": elapsed_ms,
        "returned_count": len(results),
        "expected_historical_excluded": (1 in results and results[1].is_active_risk is False),
        "expected_live_missile_active": (2 in results and results[2].is_active_risk is True),
        "items": {
            str(k): v.model_dump(mode="json")
            for k, v in sorted(results.items())
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
