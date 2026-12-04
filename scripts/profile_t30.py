"""T30 profiler: cProfile + SQL query count/time for the dashboard's scope-switch endpoints.

Runs the real FastAPI app in-process (Starlette ``TestClient``) against the database in ``WAR_ALARM_DATABASE_URL`` and
reports, per endpoint: wall time of repeated requests, number of SQL statements and total time spent in SQL, and the top
functions by cumulative / own time. Read-only: it only issues GET requests.

    WAR_ALARM_DATABASE_URL=postgresql+psycopg://... python scripts/profile_t30.py --out evidence/t30/profile_after.txt

Both caches are OFF unless ``WAR_ALARM_REDIS_CACHE_ENABLED`` / ``WAR_ALARM_MEMORY_CACHE_ENABLED`` are set to true; with the
memory cache on, the first request of an endpoint is a miss and the following ones are hits.

``--no-profile`` skips cProfile (it slows Python code by ~2x) and prints only the timing/SQL table.
"""

from __future__ import annotations

import argparse
import cProfile
import io
import os
from pathlib import Path
import pstats
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

ENDPOINTS = [
    ("map/incidents global 168h", "/api/v1/map/incidents?days=7&hours=168&scope=global"),
    ("map/incidents korea_impact 168h", "/api/v1/map/incidents?days=7&hours=168&scope=korea_impact"),
    ("analysis/country-risk 168h", "/api/v1/analysis/country-risk?hours=168"),
    ("analysis/tension korea_impact", "/api/v1/analysis/tension?scope=korea_impact"),
    ("analysis/tension global", "/api/v1/analysis/tension?scope=global"),
    ("analysis/tension/history korea_impact", "/api/v1/analysis/tension/history?scope=korea_impact"),
    # /status/signals is not profiled by default: it records a telemetry snapshot row (a write) when one is due.
]


def _install_sql_counter(engine, stats: dict) -> None:
    from sqlalchemy import event

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        conn.info.setdefault("t30_t0", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        t0 = conn.info["t30_t0"].pop()
        dt = time.perf_counter() - t0
        stats["n"] += 1
        stats["sec"] += dt
        stats["slow"].append((dt, " ".join(statement.split())[:160]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--no-profile", action="store_true")
    ap.add_argument("--only", default=None, help="substring filter on endpoint label")
    args = ap.parse_args()

    from fastapi.testclient import TestClient

    from war_alarm.api.app import create_app
    from war_alarm.config import get_settings

    settings = get_settings()
    app = create_app(settings)
    lines: list[str] = []

    def emit(text: str = "") -> None:
        print(text)
        lines.append(text)

    emit(f"# T30 profile  db={settings.database_url.split('@')[-1] if '@' in str(settings.database_url) else 'sqlite'}")
    emit(
        f"# redis_cache_enabled={settings.redis_cache_enabled} memory_cache_enabled={getattr(app.state, 'memory_cache', None) is not None} "
        f"repeat={args.repeat}"
    )
    summary: list[tuple[str, list[float], int, float]] = []
    with TestClient(app) as client:
        sql = {"n": 0, "sec": 0.0, "slow": []}
        _install_sql_counter(app.state.engine, sql)
        # one throw-away request so imports / first-connection costs do not land on the first endpoint
        client.get("/api/v1/status/live")
        for label, path in ENDPOINTS:
            if args.only and args.only not in label:
                continue
            times: list[float] = []
            sql_n = 0
            sql_sec = 0.0
            for i in range(args.repeat):
                sql.update(n=0, sec=0.0, slow=[])
                t0 = time.perf_counter()
                resp = client.get(path)
                times.append((time.perf_counter() - t0) * 1000)
                if i == 0:
                    sql_n, sql_sec = sql["n"], sql["sec"]
                    status = resp.status_code
                    size = len(resp.content)
                    slow = sorted(sql["slow"], reverse=True)[:3]
            summary.append((label, times, sql_n, sql_sec * 1000))
            emit("")
            emit("=" * 110)
            emit(f"{label}  GET {path}")
            emit(f"status={status} bytes={size} times_ms={[round(t) for t in times]} sql_statements(first req)={sql_n} "
                 f"sql_time_ms={sql_sec * 1000:.0f}")
            for dt, stmt in slow:
                emit(f"  slowest sql {dt * 1000:7.1f} ms  {stmt}")
            if not args.no_profile:
                prof = cProfile.Profile()
                prof.enable()
                client.get(path)
                prof.disable()
                for sort in ("cumulative", "tottime"):
                    buf = io.StringIO()
                    pstats.Stats(prof, stream=buf).strip_dirs().sort_stats(sort).print_stats(18)
                    emit(f"--- cProfile sorted by {sort} (one extra request, profiler overhead included) ---")
                    body = buf.getvalue().splitlines()
                    emit("\n".join(line for line in body if line.strip()))
    emit("")
    emit("# SUMMARY (milliseconds)")
    emit(f"{'endpoint':42s} {'first':>8s} {'median':>8s} {'min':>8s} {'sql#':>6s} {'sql ms':>8s}")
    for label, times, n, ms in summary:
        emit(f"{label:42s} {times[0]:8.0f} {statistics.median(times):8.0f} {min(times):8.0f} {n:6d} {ms:8.0f}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("WAR_ALARM_REDIS_CACHE_ENABLED", "false")
    os.environ.setdefault("WAR_ALARM_MEMORY_CACHE_ENABLED", "false")  # cache OFF unless the caller turns it on
    raise SystemExit(main())
