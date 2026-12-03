#!/usr/bin/env python3
"""Scan the last N days of local records for crisis keywords that only match inside an unrelated word (T27 Step 8).

Read-only against the LOCAL database (``WAR_ALARM_DATABASE_URL`` / default settings). Nothing is modified: this is
the dry-run evidence for ``evidence/t27/name_false_positive_scan.txt``.

Section A  Hangul keywords found embedded in a longer word (left-embedded: ``불교전통`` contains ``교전``), grouped by
           (keyword, containing word). ``masked`` shows whether the production pipeline (``strip_figurative_crisis_
           metaphors``) already removes the hit, so the table can be re-run after a fix ("after" evidence).
Section B  Alert-grade incidents whose linked article the LLM disagreed with (``ai_dissent``) - the observed false
           positives, with the keywords that fired.

Usage:
    python scripts/scan_keyword_false_positives.py [--days 7] [--out evidence/t27/name_false_positive_scan.txt]
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from sqlalchemy import create_engine, text  # noqa: E402

from war_alarm.config import get_settings  # noqa: E402
from war_alarm.engine.rules import (  # noqa: E402
    CAUTION_KEYWORDS,
    CRITICAL_KEYWORDS,
    HIGH_KEYWORDS,
    evaluate_record_severity,
)
from war_alarm.pipeline.normalizer import (  # noqa: E402
    _CRISIS_TAXONOMY,
    normalize_for_matching,
    strip_figurative_crisis_metaphors,
)

_HANGUL_RE = re.compile(r"[가-힣]")


def _hangul_keywords() -> list[str]:
    words: set[str] = set()
    for group in (CRITICAL_KEYWORDS, HIGH_KEYWORDS, CAUTION_KEYWORDS):
        words.update(group)
    for _category, kws in _CRISIS_TAXONOMY:
        words.update(kws)
    return sorted((w for w in words if _HANGUL_RE.search(w) and " " not in w and len(w) >= 2), key=len, reverse=True)


def _containing_word(haystack: str, start: int, end: int) -> str:
    left = start
    while left > 0 and _HANGUL_RE.match(haystack[left - 1]):
        left -= 1
    right = end
    while right < len(haystack) and _HANGUL_RE.match(haystack[right]):
        right += 1
    return haystack[left:right]


def scan_embedded(rows: list[tuple[int, str, str]], keywords: list[str]) -> dict[tuple[str, str], dict]:
    found: dict[tuple[str, str], dict] = {}
    for record_id, title, body in rows:
        raw = normalize_for_matching(f"{title}\n{body or ''}")
        masked = strip_figurative_crisis_metaphors(raw)
        for kw in keywords:
            for m in re.finditer(re.escape(kw), raw):
                word = _containing_word(raw, m.start(), m.end())
                # Left-embedded = hangul directly before the keyword (the typical accidental-compound shape).
                if m.start() == 0 or not _HANGUL_RE.match(raw[m.start() - 1]):
                    continue
                key = (kw, word)
                entry = found.setdefault(key, {"count": 0, "still_matches": 0, "examples": []})
                entry["count"] += 1
                # Is this very occurrence still visible to the keyword matchers after the production mask?
                if re.search(re.escape(word), masked):
                    entry["still_matches"] += 1
                if len(entry["examples"]) < 2:
                    entry["examples"].append((record_id, title[:60]))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--min-count", type=int, default=1)
    args = parser.parse_args()

    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    with engine.connect() as conn:
        rows = [
            (int(r[0]), str(r[1]), str(r[2] or ""))
            for r in conn.execute(
                text(
                    "select id, title, body_or_summary from source_records "
                    "where coalesce(published_at, observed_at) > now() - make_interval(days => :d)"
                ),
                {"d": args.days},
            )
        ]
        dissent = conn.execute(
            text(
                """
                select i.id, i.representative_title, i.incident_type, i.severity, i.map_eligible,
                       sr.normalized_payload->>'keywords' as kws,
                       sr.normalized_payload->'ai_classification'->>'exclude_reason' as why,
                       sr.normalized_payload->>'content_text' as content_text,
                       sr.source_id
                from incidents i
                join incident_sources l on l.incident_id = i.id
                join source_records sr on sr.id = l.source_record_id
                where i.last_observed_at > now() - make_interval(days => :d)
                  and i.status in ('active', 'updated')
                  and i.severity in ('critical', 'high', 'caution')
                  and sr.normalized_payload->'ai_classification'->>'ai_dissent' = 'true'
                order by i.id desc
                """
            ),
            {"d": args.days},
        ).all()

    found = scan_embedded(rows, _hangul_keywords())
    lines: list[str] = []
    lines.append(f"# keyword-substring false-positive scan (local DB, last {args.days}d, read-only dry-run)")
    lines.append(f"# generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · records scanned: {len(rows)}")
    lines.append("")
    lines.append("## A. Hangul crisis keywords embedded in a longer word (left-embedded)")
    lines.append("# masked=Y means the production mask already removes the containing word (hit no longer visible).")
    lines.append("keyword | containing word | hits | still visible after mask | example record")
    for (kw, word), info in sorted(found.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        if info["count"] < args.min_count:
            continue
        ex = info["examples"][0]
        masked = "N" if info["still_matches"] else "Y"
        lines.append(f"{kw} | {word} | {info['count']} | masked={masked} | #{ex[0]} {ex[1]}")
    lines.append("")
    lines.append("## B. Alert-grade active incidents whose article the LLM disagreed with (ai_dissent)")
    lines.append("incident | severity | type | map | keywords | llm exclude_reason | title")
    rejudged: list[str] = []
    for inc_id, title, itype, sev, map_ok, kws, why, content_text, source_id in dissent:
        lines.append(f"#{inc_id} | {sev} | {itype} | {'Y' if map_ok else 'N'} | {kws} | {why} | {title[:70]}")
        # Dry-run re-judgment with the CURRENT rule code on the stored text; nothing is written back.
        new_sev, new_terms, _why = evaluate_record_severity(
            content_text or title, base_incident_type="general_alert", source_id=source_id
        )
        rejudged.append(f"#{inc_id} | stored {sev}/{kws} | now {new_sev.value}/{new_terms} | {title[:60]}")
    lines.append("")
    lines.append("## C. Dry-run re-judgment of section B with the current rule code (text-only; incident_type is not recomputed)")
    lines.append("# severity 'now' = rule severity of the stored article text before the LLM overlay; DB rows are NOT modified.")
    lines.extend(rejudged)
    out = "\n".join(lines) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(out, encoding="utf-8")
        print(f"wrote {args.out} ({len(found)} embedded (keyword, word) pairs, {len(dissent)} dissent incidents)")
    else:
        print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
