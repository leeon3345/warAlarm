#!/usr/bin/env python3
"""Parse NCP deployment/measurement evidence files and fill report placeholders.

Default mode is ``--dry-run`` (prints a Markdown table of extracted values,
source files, and SLO verdicts without modifying any document).
Pass ``--apply`` after human review to update ``docs/REPORT.md`` and
``README.md`` for automatically extractable slots only.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SlotResult:
    """Single measurement slot extracted from evidence."""

    slot_id: str
    target_file: str
    label: str
    value: str | None
    source: str
    verdict: str


def _latest_file(base: Path, pattern: str) -> Path | None:
    matches = sorted(base.glob(pattern))
    return matches[-1] if matches else None


def _load_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _parse_kv_text(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if m:
            val = m.group(2).strip()
            # Strip trailing parenthetical annotations printed by measure.sh summaries
            val_num = val.split()[0] if val else ""
            result[m.group(1)] = val_num if m.group(1) in {
                "RTO_SECONDS",
                "RPO_DATA_SECONDS",
                "RPO_BOUND_SECONDS",
                "DRILL_JOB_SECONDS",
                "DRILL_DB_START_SECONDS",
                "BACKUP_JOB_SECONDS",
            } else val
    return result


def _parse_timing_tsv(path: Path | None) -> dict[tuple[str, str], int]:
    if path is None or not path.is_file():
        return {}
    out: dict[tuple[str, str], int] = {}
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            if row.get("status") == "OK":
                try:
                    out[(row["stage"], row["substep"])] = int(row["seconds"])
                except (KeyError, ValueError):
                    continue
    return out


def _k6_metric(data: dict[str, Any] | None, metric: str, key: str) -> float | None:
    if not data:
        return None
    values = data.get("metrics", {}).get(metric, {}).get("values", {})
    raw = values.get(key)
    return float(raw) if isinstance(raw, (int, float)) else None


def _nginx_hit_pct(data: dict[str, Any] | None) -> float | None:
    if not data:
        return None
    metrics = data.get("metrics", {})
    names = [
        "waralarm_nginx_cache_hit_total",
        "waralarm_nginx_cache_miss_total",
        "waralarm_nginx_cache_expired_total",
        "waralarm_nginx_cache_bypass_total",
        "waralarm_nginx_cache_updating_or_stale_total",
        "waralarm_nginx_cache_off_total",
        "waralarm_nginx_cache_other_total",
    ]
    counts = [float(metrics.get(n, {}).get("values", {}).get("count") or 0.0) for n in names]
    total = sum(counts)
    return (counts[0] / total * 100.0) if total > 0 else None


def _pct_delta_label(base: float | None, after: float | None, *, lower_is_better: bool) -> str | None:
    if base is None or after is None or base == 0:
        return None
    pct = (after - base) / base * 100.0
    if lower_is_better:
        return f"{pct:+.1f}% ({'단축' if pct < 0 else '증가'})"
    return f"{pct:+.1f}% ({'증가' if pct > 0 else '감소'})"


def _fmt_duration_human(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.2f}h ({seconds:.0f}s)"
    if seconds >= 60:
        return f"{seconds / 60:.1f}m ({seconds:.0f}s)"
    return f"{seconds:.1f}s"


def collect_slots(evidence_dir: Path) -> list[SlotResult]:
    """Read available evidence files and produce evaluated SlotResult rows."""
    k6_base_path = evidence_dir / "k6_baseline.json"
    k6_cache_path = evidence_dir / "k6_cache_on.json"
    prom_base_path = evidence_dir / "prom_baseline_cache_summary.json"
    prom_cache_path = evidence_dir / "prom_cache_on_cache_summary.json"
    failover_path = evidence_dir / "failover_drill_summary.json"
    if not failover_path.is_file():
        failover_path = _latest_file(evidence_dir, "scenarios/s1_*/failover_drill_summary.json") or failover_path

    timing_path = _latest_file(evidence_dir, "infra/deploy_*/timing.tsv")
    backup_path = _latest_file(evidence_dir, "measure/backup_*.txt")
    drill_path = _latest_file(evidence_dir, "measure/drill_*.txt")
    ratelimit_path = _latest_file(evidence_dir, "measure/ratelimit_*.txt")
    s4_gitleaks = _latest_file(evidence_dir, "scenarios/s4_*/gitleaks_detect_output.txt")
    s4_egress = _latest_file(evidence_dir, "scenarios/s4_*/egress_proxy_denied.txt")
    s4_timeline = _latest_file(evidence_dir, "scenarios/s4_*/rotation_timeline.md")

    k6_base = _load_json(k6_base_path)
    k6_cache = _load_json(k6_cache_path)
    prom_base = _load_json(prom_base_path)
    prom_cache = _load_json(prom_cache_path)
    failover = _load_json(failover_path)
    timing = _parse_timing_tsv(timing_path)
    backup_kv = _parse_kv_text(backup_path)
    drill_kv = _parse_kv_text(drill_path)

    rel = lambda p: str(p.relative_to(evidence_dir.parent)) if p and p.exists() and evidence_dir.parent in p.parents else (str(p) if p else "-")  # noqa: E731

    slots: list[SlotResult] = []

    # --- Timing (deploy/down) ---
    t_apply = timing.get(("infra", "apply"))
    t_destroy = timing.get(("infra", "repro_destroy"))
    t_reapply = timing.get(("infra", "repro_apply"))
    t_down = timing.get(("down", "destroy"))
    if all(v is not None for v in (t_apply, t_destroy, t_reapply)):
        slots.append(SlotResult(
            "R-14", "REPORT §3.2", "재현성 timing (apply/destroy/reapply)",
            f"최초 apply {t_apply}s · destroy {t_destroy}s · 재apply {t_reapply}s (`{rel(timing_path)}`)",
            rel(timing_path), "달성",
        ))
    else:
        slots.append(SlotResult("R-14", "REPORT §3.2", "재현성 timing (apply/destroy/reapply)", None, "infra/deploy_*/timing.tsv", "누락"))

    slots.append(SlotResult(
        "R-39", "REPORT §8.2", "자원 정리 destroy 소요",
        f"destroy {t_down}s (`{rel(timing_path)}`)" if t_down is not None else None,
        rel(timing_path) if t_down is not None else "infra/deploy_*/timing.tsv",
        "달성" if t_down is not None else "누락",
    ))

    # --- k6 baseline vs cache_on ---
    rps_b = _k6_metric(k6_base, "http_reqs", "rate")
    rps_c = _k6_metric(k6_cache, "http_reqs", "rate")
    inc_p95_c = _k6_metric(k6_cache, "waralarm_incidents_list_duration_ms", "p(95)")
    map_p95_b = _k6_metric(k6_base, "waralarm_map_incidents_duration_ms", "p(95)")
    map_p95_c = _k6_metric(k6_cache, "waralarm_map_incidents_duration_ms", "p(95)")
    map_p99_b = _k6_metric(k6_base, "waralarm_map_incidents_duration_ms", "p(99)")
    map_p99_c = _k6_metric(k6_cache, "waralarm_map_incidents_duration_ms", "p(99)")
    err_b = _k6_metric(k6_base, "http_req_failed", "rate")
    err_c = _k6_metric(k6_cache, "http_req_failed", "rate")
    l1_c = _nginx_hit_pct(k6_cache)
    l2_c = prom_cache.get("redis_l2_hit_rate_pct") if prom_cache else None

    slots.append(SlotResult(
        "R-02", "REPORT §1.3 / README", "/api/v1/incidents p95 (cache_on)",
        f"{inc_p95_c:.1f} ms" if inc_p95_c is not None else None,
        rel(k6_cache_path),
        ("달성" if inc_p95_c <= 300.0 else "미달") if inc_p95_c is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-03", "REPORT §1.3 / README", "/api/v1/map/incidents p95 (cache_on)",
        f"{map_p95_c:.1f} ms" if map_p95_c is not None else None,
        rel(k6_cache_path),
        ("달성" if map_p95_c <= 150.0 else "미달") if map_p95_c is not None else "누락",
    ))
    err_c_pct = err_c * 100.0 if err_c is not None else None
    slots.append(SlotResult(
        "R-04", "REPORT §1.3 / README", "HTTP 오류율 (cache_on)",
        f"{err_c_pct:.2f} %" if err_c_pct is not None else None,
        rel(k6_cache_path),
        ("달성" if err_c_pct < 1.0 else "미달") if err_c_pct is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-18a", "REPORT §5", "RPS (baseline)",
        f"{rps_b:.1f} req/s" if rps_b is not None else None,
        rel(k6_base_path),
        "측정" if rps_b is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-18b", "REPORT §5 / README", "RPS (cache_on)",
        f"{rps_c:.1f} req/s" if rps_c is not None else None,
        rel(k6_cache_path),
        ("달성" if rps_c >= 150.0 else "미달") if rps_c is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-18c", "REPORT §5", "RPS 개선율",
        _pct_delta_label(rps_b, rps_c, lower_is_better=False),
        f"{rel(k6_base_path)} vs {rel(k6_cache_path)}",
        "계산" if (rps_b and rps_c) else "누락",
    ))
    slots.append(SlotResult(
        "R-19a", "REPORT §5", "지도 p95 (baseline)",
        f"{map_p95_b:.1f} ms" if map_p95_b is not None else None,
        rel(k6_base_path),
        "측정" if map_p95_b is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-19c", "REPORT §5", "지도 p95 개선율",
        _pct_delta_label(map_p95_b, map_p95_c, lower_is_better=True),
        f"{rel(k6_base_path)} vs {rel(k6_cache_path)}",
        "계산" if (map_p95_b and map_p95_c) else "누락",
    ))
    slots.append(SlotResult(
        "R-20a", "REPORT §5", "지도 p99 (baseline)",
        f"{map_p99_b:.1f} ms" if map_p99_b is not None else None,
        rel(k6_base_path),
        "측정" if map_p99_b is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-20b", "REPORT §5", "지도 p99 (cache_on)",
        f"{map_p99_c:.1f} ms" if map_p99_c is not None else None,
        rel(k6_cache_path),
        "측정" if map_p99_c is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-20c", "REPORT §5", "지도 p99 개선율",
        _pct_delta_label(map_p99_b, map_p99_c, lower_is_better=True),
        f"{rel(k6_base_path)} vs {rel(k6_cache_path)}",
        "계산" if (map_p99_b and map_p99_c) else "누락",
    ))
    err_b_pct = err_b * 100.0 if err_b is not None else None
    slots.append(SlotResult(
        "R-21a", "REPORT §5", "오류율 (baseline)",
        f"{err_b_pct:.2f} %" if err_b_pct is not None else None,
        rel(k6_base_path),
        "측정" if err_b_pct is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-22a", "REPORT §5", "Nginx L1 HIT율 (cache_on)",
        f"{l1_c:.2f} %" if l1_c is not None else None,
        rel(k6_cache_path),
        "측정" if l1_c is not None else "누락",
    ))
    slots.append(SlotResult(
        "R-23", "REPORT §5", "Redis L2 Hit Rate (cache_on)",
        f"{float(l2_c):.2f} %" if l2_c is not None else None,
        rel(prom_cache_path),
        "측정" if l2_c is not None else "누락",
    ))
    if prom_base and prom_cache:
        b_rps = prom_base.get("http_mean_rps_by_instance", {})
        c_rps = prom_cache.get("http_mean_rps_by_instance", {})
        slots.append(SlotResult(
            "R-10", "REPORT §1.4(1)", "인스턴스 RPS (baseline vs cache_on)",
            f"baseline={b_rps}, cache_on={c_rps}",
            f"{rel(prom_base_path)} vs {rel(prom_cache_path)}",
            "측정",
        ))

    # --- Failover ---
    if failover:
        zdt = failover.get("zero_downtime_transition")
        fb = failover.get("failure_breakdown", {})
        ps = failover.get("post_stop_stabilization", {})
        fw_fail = fb.get("fault_window_failed_requests")
        pre_fail = fb.get("pre_fault_failed_requests")
        stab_ms = ps.get("fault_done_to_stabilized_confirmed_ms")
        first_ok_ms = ps.get("fault_done_to_first_ok_ms")
        degraded = ps.get("post_stop_degraded_probe_count")
        during_deg = ps.get("during_stop_degraded_probe_count")
        outage_rto = fb.get("fault_window_outage_rto_ms")
        stab_sec = float(stab_ms) / 1000.0 if isinstance(stab_ms, (int, float)) else None
        slo_ok = bool(zdt) and fw_fail == 0 and (stab_sec is not None and stab_sec <= 30.0)
        slots.append(SlotResult(
            "R-07", "REPORT §1.3 / README", "페일오버 무중단·안정화",
            f"실패 {fw_fail}건, 안정화 {stab_sec:.1f}s (`zero_downtime={zdt}`)" if stab_sec is not None else f"실패 {fw_fail}건",
            rel(failover_path),
            "달성" if slo_ok else "미달",
        ))
        slots.append(SlotResult(
            "R-25", "REPORT §6.1", "무중단 전환 여부",
            f"{zdt} (fault_window={fw_fail}건, pre_fault={pre_fail}건)",
            rel(failover_path),
            "달성" if (zdt and fw_fail == 0) else "미달",
        ))
        slots.append(SlotResult(
            "R-26", "REPORT §6.1", "안정화 시간",
            f"first_ok={first_ok_ms} ms, stabilized={stab_ms} ms ({stab_sec:.1f} s)" if stab_sec is not None else None,
            rel(failover_path),
            ("달성" if stab_sec <= 30.0 else "미달") if stab_sec is not None else "누락",
        ))
        slots.append(SlotResult(
            "R-27", "REPORT §6.1", "지연·중단 상세",
            f"post_stop_degraded={degraded}건, during_stop={during_deg}건, outage_rto={outage_rto}",
            rel(failover_path),
            ("달성" if (isinstance(degraded, int) and degraded <= 3) else "미달"),
        ))
    else:
        for sid, lbl in [("R-07", "페일오버"), ("R-25", "무중단 전환"), ("R-26", "안정화 시간"), ("R-27", "지연·중단 상세")]:
            slots.append(SlotResult(sid, "REPORT §6.1", lbl, None, "failover_drill_summary.json", "누락"))

    # --- Backup & Drill ---
    b_sec = backup_kv.get("BACKUP_JOB_SECONDS")
    b_id = backup_kv.get("BACKUP_ID")
    b_latest_raw = backup_kv.get("BACKUP_LATEST_JSON")
    b_cipher = None
    if b_latest_raw:
        try:
            b_cipher = json.loads(b_latest_raw).get("ciphertext_bytes")
        except json.JSONDecodeError:
            b_cipher = None
    lb_copy = backup_kv.get("LB_COPY") or ("확인(LB_COPY 줄 존재)" if backup_path and "LB_COPY:" in backup_path.read_text(encoding="utf-8", errors="replace") else None)
    if b_sec is not None:
        slots.append(SlotResult(
            "R-29", "REPORT §6.2", "백업 소요·암호문·LB 사본",
            f"{b_sec}s, ID={b_id}, ciphertext={b_cipher}B, LB={lb_copy or '확인 필요'} (`{rel(backup_path)}`)",
            rel(backup_path), "달성" if backup_kv.get("BACKUP_JOB_EXIT") == "0" else "미달",
        ))
    else:
        slots.append(SlotResult("R-29", "REPORT §6.2", "백업 소요·암호문·LB 사본", None, "measure/backup_*.txt", "누락"))

    rto_s = drill_kv.get("RTO_SECONDS")
    rpo_data_s = drill_kv.get("RPO_DATA_SECONDS")
    rpo_bound_s = drill_kv.get("RPO_BOUND_SECONDS")
    db_start_s = drill_kv.get("DRILL_DB_START_SECONDS")
    rowcount = drill_kv.get("ROWCOUNT_RESULT")
    cleanup = drill_kv.get("CLEANUP")
    if rto_s and rpo_bound_s:
        rto_f = float(rto_s)
        rpo_b_f = float(rpo_bound_s)
        rpo_d_f = float(rpo_data_s) if rpo_data_s else rpo_b_f
        slots.append(SlotResult(
            "R-08", "REPORT §1.3 / README", "RPO (bound / data)",
            f"bound {_fmt_duration_human(rpo_b_f)}, data {_fmt_duration_human(rpo_d_f)}",
            rel(drill_path), "달성" if rpo_b_f <= 21600.0 else "미달",
        ))
        slots.append(SlotResult(
            "R-09", "REPORT §1.3 / README", "RTO (restore_drill)",
            f"{rto_f:.1f}s (드릴 DB 기동 {db_start_s or '-'}s 별도)",
            rel(drill_path), "달성" if rto_f <= 1800.0 else "미달",
        ))
        slots.append(SlotResult(
            "R-31", "REPORT §6.2", "드릴 행 수 대조·정리",
            f"ROWCOUNT={rowcount}, CLEANUP={cleanup}",
            rel(drill_path), "달성" if (rowcount == "PASS" and cleanup and cleanup.startswith("OK")) else "미달",
        ))
    else:
        for sid, lbl in [("R-08", "RPO"), ("R-09", "RTO"), ("R-31", "드릴 행 수 대조")]:
            slots.append(SlotResult(sid, "REPORT §6.2", lbl, None, "measure/drill_*.txt", "누락"))

    # --- Rate limit ---
    if ratelimit_path and ratelimit_path.is_file():
        rl_text = ratelimit_path.read_text(encoding="utf-8", errors="replace")
        has_429 = "rate limit engaged" in rl_text
        restored = "RESTORE=OK" in rl_text
        slots.append(SlotResult(
            "R-15", "REPORT §4.4", "Rate-limit 429 실측",
            f"429={'관측' if has_429 else '미관측'}, RESTORE={'OK' if restored else '확인필요'} (`{rel(ratelimit_path)}`)",
            rel(ratelimit_path), "달성" if (has_429 and restored) else "미달",
        ))
    else:
        slots.append(SlotResult("R-15", "REPORT §4.4", "Rate-limit 429 실측", None, "measure/ratelimit_*.txt", "누락"))

    # --- S4 ---
    if s4_gitleaks and s4_egress and s4_timeline:
        gl_txt = s4_gitleaks.read_text(encoding="utf-8", errors="replace")
        eg_txt = s4_egress.read_text(encoding="utf-8", errors="replace")
        has_leak = "leaks found:" in gl_txt and "exit=1" in gl_txt
        has_403 = "proxy 403" in eg_txt
        slots.append(SlotResult(
            "R-34", "REPORT §7 / S4", "S4 더미 시크릿·egress 차단",
            f"gitleaks={'탐지(exit=1)' if has_leak else '확인필요'}, egress={'403 차단' if has_403 else '확인필요'}",
            rel(s4_timeline), "달성" if (has_leak and has_403) else "미달",
        ))
    else:
        slots.append(SlotResult("R-34", "REPORT §7 / S4", "S4 더미 시크릿·egress 차단", None, "scenarios/s4_*/", "누락"))

    # --- Manual / non-auto slots reminder ---
    slots.append(SlotResult("R-37", "REPORT §8.1 / README", "NCP 실제 청구액", None, "수동 캡처(콘솔 이용 요금)", "수동"))
    slots.append(SlotResult("R-42", "REPORT §13", "회고 5문항", None, "사람 직접 작성(자동 제외)", "수동"))
    return slots


def _replace_table_cell(line: str, col_index: int, new_val: str) -> str:
    parts = line.split("|")
    if col_index < len(parts):
        parts[col_index] = f" {new_val} "
    return "|".join(parts)


def apply_updates(slots: list[SlotResult], report_path: Path, readme_path: Path) -> int:
    """Apply extracted values into report_path and readme_path. Returns replacement count."""
    by_id = {s.slot_id: s for s in slots if s.value is not None}
    changed = 0

    if report_path.is_file():
        lines = report_path.read_text(encoding="utf-8").splitlines()
        new_lines: list[str] = []
        for line in lines:
            updated = line
            if "| 2 | `/api/v1/incidents` p95 지연 |" in line and "R-02" in by_id:
                updated = _replace_table_cell(line, 6, f"{by_id['R-02'].value} ({by_id['R-02'].verdict}, `{by_id['R-02'].source}`)")
            elif "| 3 | `/api/v1/map/incidents` p95 지연 |" in line and "R-03" in by_id:
                updated = _replace_table_cell(line, 6, f"{by_id['R-03'].value} ({by_id['R-03'].verdict}, `{by_id['R-03'].source}`)")
            elif "| 4 | 오류율(5xx, 429 제외) |" in line and "R-04" in by_id:
                updated = _replace_table_cell(line, 6, f"{by_id['R-04'].value} ({by_id['R-04'].verdict}, `{by_id['R-04'].source}`)")
            elif "| 7 | 장애 시 무중단 전환(`vm-web01` 정지) |" in line and "R-07" in by_id:
                updated = _replace_table_cell(line, 6, f"{by_id['R-07'].value} ({by_id['R-07'].verdict}, `{by_id['R-07'].source}`)")
            elif "| 8 | **RPO** |" in line and "R-08" in by_id:
                updated = _replace_table_cell(line, 6, f"{by_id['R-08'].value} ({by_id['R-08'].verdict}, `{by_id['R-08'].source}`)")
            elif "| 9 | **RTO** |" in line and "R-09" in by_id:
                updated = _replace_table_cell(line, 6, f"{by_id['R-09'].value} ({by_id['R-09'].verdict}, `{by_id['R-09'].source}`)")
            elif "| 처리량 (`RPS`, `http_reqs`) |" in line and "R-18a" in by_id and "R-18b" in by_id:
                updated = _replace_table_cell(line, 2, by_id["R-18a"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 3, by_id["R-18b"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 4, by_id["R-18c"].value or "[실측 대기]")
            elif "| `/api/v1/map/incidents` `p95` 지연 시간 |" in line and "R-19a" in by_id and "R-03" in by_id:
                updated = _replace_table_cell(line, 2, by_id["R-19a"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 3, by_id["R-03"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 4, by_id["R-19c"].value or "[실측 대기]")
            elif "| `/api/v1/map/incidents` `p99` 지연 시간 |" in line and "R-20a" in by_id and "R-20b" in by_id:
                updated = _replace_table_cell(line, 2, by_id["R-20a"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 3, by_id["R-20b"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 4, by_id["R-20c"].value or "[실측 대기]")
            elif "| HTTP 오류율 (`http_req_failed`) |" in line and "R-21a" in by_id and "R-04" in by_id:
                updated = _replace_table_cell(line, 2, by_id["R-21a"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 3, by_id["R-04"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 4, f"`{by_id['R-04'].source}`")
            elif "| Nginx L1 `X-Cache-Status: HIT` 비율 (`k6`) |" in line and "R-22a" in by_id:
                updated = _replace_table_cell(line, 3, by_id["R-22a"].value or "[실측 대기]")
                updated = _replace_table_cell(updated, 4, f"`{by_id['R-22a'].source}`")
            elif "| Redis L2 Hit Rate (Prometheus `war_alarm_map_cache_requests_total` 증분) |" in line and "R-23" in by_id:
                updated = _replace_table_cell(line, 3, by_id["R-23"].value or "[실측 대기]")
            elif line.startswith("- **재현성 실측 (`go.sh infra`)**:") and "R-14" in by_id:
                updated = f"- **재현성 실측 (`go.sh infra`)**: {by_id['R-14'].value}"
            elif "무중단 전환 여부 (`zero_downtime_transition`" in line and "R-25" in by_id:
                updated = f"  - **무중단 전환 여부 (`zero_downtime_transition` / `fault_window_failed_requests` / `pre_fault_failed_requests`)**: {by_id['R-25'].value} (`{by_id['R-25'].source}`)"
            elif "장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간" in line and "R-26" in by_id:
                updated = f"  - **장애 주입 완료(`fault_done_epoch_ms`) 후 안정화 시간 (`fault_done_to_first_ok_ms` / `fault_done_to_stabilized_confirmed_ms`)**: {by_id['R-26'].value}"
            elif "지연·중단 상세 (`post_stop_degraded_probe_count`" in line and "R-27" in by_id:
                updated = f"  - **지연·중단 상세 (`post_stop_degraded_probe_count` / `during_stop_degraded_probe_count` / `fault_window_outage_rto_ms`)**: {by_id['R-27'].value}"
            elif "백업 작업 소요(`BACKUP_JOB_SECONDS`)" in line and "R-29" in by_id:
                updated = f"  - 백업 작업 소요(`BACKUP_JOB_SECONDS`) / 암호문 크기(`ciphertext_bytes`) / lb 사본 확인(`LB_COPY`): {by_id['R-29'].value}"
            elif "복원 **RTO**(`RTO_SECONDS`" in line and "R-08" in by_id and "R-09" in by_id:
                updated = f"  - 복원 **RTO**(`RTO_SECONDS`, 드릴 DB 기동 시간 별도) / **RPO(data / bound)**: {by_id['R-09'].value} / {by_id['R-08'].value} (`{by_id['R-09'].source}`)"
            elif "행 수 대조(`ROWCOUNT_RESULT`)" in line and "R-31" in by_id:
                updated = f"  - 행 수 대조(`ROWCOUNT_RESULT`) / 드릴 자원 정리(`CLEANUP`): {by_id['R-31'].value}"
            if updated != line:
                changed += 1
            new_lines.append(updated)
        report_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    if readme_path.is_file():
        r_lines = readme_path.read_text(encoding="utf-8").splitlines()
        new_r_lines: list[str] = []
        for line in r_lines:
            updated = line
            if "| 피크 RPS (`k6`, `cache_on`) |" in line and "R-18b" in by_id:
                updated = _replace_table_cell(line, 3, f"{by_id['R-18b'].value} (`{by_id['R-18b'].source}`)")
            elif "| `/api/v1/incidents` p95 |" in line and "R-02" in by_id:
                updated = _replace_table_cell(line, 3, f"{by_id['R-02'].value} ({by_id['R-02'].verdict})")
            elif "| `/api/v1/map/incidents` p95 |" in line and "R-03" in by_id:
                updated = _replace_table_cell(line, 3, f"{by_id['R-03'].value} ({by_id['R-03'].verdict})")
            elif "| 오류율 (5xx, 429 제외) |" in line and "R-04" in by_id:
                updated = _replace_table_cell(line, 3, f"{by_id['R-04'].value} ({by_id['R-04'].verdict})")
            elif "| 페일오버(`vm-web01` 정지) 안정화 시간 |" in line and "R-07" in by_id:
                updated = _replace_table_cell(line, 3, f"{by_id['R-07'].value} ({by_id['R-07'].verdict})")
            elif "| RPO / RTO |" in line and "R-08" in by_id and "R-09" in by_id:
                updated = _replace_table_cell(line, 3, f"{by_id['R-08'].value} / {by_id['R-09'].value}")
            if updated != line:
                changed += 1
            new_r_lines.append(updated)
        readme_path.write_text("\n".join(new_r_lines) + "\n", encoding="utf-8")

    return changed


def print_table(slots: list[SlotResult]) -> None:
    """Print extracted slots as a Markdown summary table."""
    print("| ID | 대상 | 항목 | 추출 값 | 출처 파일 | 판정 |")
    print("| :--- | :--- | :--- | :--- | :--- | :---: |")
    for s in slots:
        val = s.value if s.value is not None else "`[누락/대기]`"
        print(f"| {s.slot_id} | {s.target_file} | {s.label} | {val} | `{s.source}` | {s.verdict} |")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fill report placeholders from measured evidence.")
    parser.add_argument("--evidence-dir", default="evidence", help="Evidence root directory (default: evidence)")
    parser.add_argument("--report", default="docs/REPORT.md", help="Report Markdown path")
    parser.add_argument("--readme", default="README.md", help="README Markdown path")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Print extracted table only (default)")
    mode.add_argument("--apply", action="store_true", help="Apply available values to REPORT.md and README.md")
    args = parser.parse_args()

    slots = collect_slots(Path(args.evidence_dir))
    print_table(slots)
    if args.apply:
        n = apply_updates(slots, Path(args.report), Path(args.readme))
        print(f"\n[apply] updated {n} line(s) across {args.report} and {args.readme}")
    else:
        ready = sum(1 for s in slots if s.value is not None)
        print(f"\n[dry-run] {ready}/{len(slots)} slot(s) ready from {args.evidence_dir}; files unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
