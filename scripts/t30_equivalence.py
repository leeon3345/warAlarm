#!/usr/bin/env python3
"""T30: prove the faster code paths return the same answers as the code before the change.

    # on a checkout of the old commit and on the new one, same database:
    WAR_ALARM_DATABASE_URL=... python scripts/t30_equivalence.py dump /path/to/old-checkout /tmp/out_old.json
    WAR_ALARM_DATABASE_URL=... python scripts/t30_equivalence.py dump /path/to/new-checkout /tmp/out_new.json
    python scripts/t30_equivalence.py compare /tmp/out_old.json /tmp/out_new.json

``dump`` imports ``war_alarm`` from ``<checkout>/src`` and records, read-only: the map API for several scopes/periods, the
country ranking, the tension news input, the 14-day scoped severity events (all severities and the alert-grade subset the
tension/country code now asks for) and the 7-day tension history levels.

``compare`` treats the ``articles`` list of a map incident as a set ordered by (published_at, title, source, url): the old code
listed a single incident's articles in whatever order the database returned its links, the new code fixes that order
(see ``_incident_to_cluster_member``). Everything else must be identical.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys


def dump(root: Path, out: Path) -> None:
    sys.path.insert(0, str(root / "src"))
    from datetime import timedelta

    from fastapi.testclient import TestClient

    import war_alarm
    from war_alarm.api.app import create_app
    from war_alarm.config import get_settings
    from war_alarm.domain.keys import utc_now

    assert str(root) in war_alarm.__file__, war_alarm.__file__
    app = create_app(get_settings())
    res: dict = {}
    paths = {
        "map_global": "/api/v1/map/incidents?days=7&hours=168&scope=global",
        "map_korea": "/api/v1/map/incidents?days=7&hours=168&scope=korea_impact",
        "map_global_24": "/api/v1/map/incidents?days=1&hours=24&scope=global",
        "map_all": "/api/v1/map/incidents?days=7&hours=168",
        "map_global_incl_info": "/api/v1/map/incidents?days=7&hours=168&scope=global&severity=critical,high,caution,info",
        "country_risk_168": "/api/v1/analysis/country-risk?hours=168",
        "country_risk_24": "/api/v1/analysis/country-risk?hours=24",
        "country_risk_720": "/api/v1/analysis/country-risk?hours=720",
    }
    with TestClient(app) as client:
        for name, path in paths.items():
            r = client.get(path)
            res[name] = {"status": r.status_code, "body": r.json()}
        from war_alarm.analysis.tension_inputs import build_news_input, iter_tension_history
        from war_alarm.db.repositories import list_scoped_incident_severity_events

        now = utc_now().replace(minute=0, second=0, microsecond=0)
        with client.app.state.session_factory() as session:
            for scope in ("korea_impact", "global"):
                news = build_news_input(session, scope=scope, now=now)
                res[f"news_{scope}"] = json.loads(json.dumps(news.__dict__, default=str))
                events = list_scoped_incident_severity_events(session, scope=scope, since=now - timedelta(days=14))
                events = json.loads(json.dumps(events, default=str))
                res[f"events_all_{scope}"] = events
                res[f"events_alert_grade_{scope}"] = [e for e in events if e["severity"] in ("critical", "high")]
                history = iter_tension_history(session, scope=scope, now=now, hours=168, market_history={})
                res[f"history_{scope}"] = [[t.isoformat(), r.level] for t, r in history]
    out.write_text(json.dumps(res, sort_keys=True, ensure_ascii=False, default=str), encoding="utf-8")
    print("dumped", len(res), "sections to", out)


def _article_key(a: dict) -> tuple:
    return (a.get("published_at") is None, a.get("published_at") or "", a.get("title") or "", a.get("source_id") or "", a.get("url") or "")


def _normalise(data: dict) -> dict:
    for value in data.values():
        if isinstance(value, dict) and isinstance(value.get("body"), dict) and "incidents" in value["body"]:
            for inc in value["body"]["incidents"] + value["body"]["unlocated_events"]:
                inc["articles"].sort(key=_article_key)
    return data


def compare(a_path: Path, b_path: Path) -> int:
    a = _normalise(json.loads(a_path.read_text(encoding="utf-8")))
    b = _normalise(json.loads(b_path.read_text(encoding="utf-8")))
    bad = [k for k in sorted(a) if a[k] != b.get(k)]
    for k in sorted(a):
        size = len(a[k]) if isinstance(a[k], list) else (len(a[k]["body"].get("incidents", [])) if isinstance(a[k], dict) and "body" in a[k] and "incidents" in a[k]["body"] else "")
        print(f"{k:32s} {'DIFF' if k in bad else 'same'} {size}")
    print("DIFFERENT SECTIONS:", bad or "none")
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "dump":
        dump(Path(sys.argv[2]).resolve(), Path(sys.argv[3]))
        raise SystemExit(0)
    if len(sys.argv) == 4 and sys.argv[1] == "compare":
        raise SystemExit(compare(Path(sys.argv[2]), Path(sys.argv[3])))
    print(__doc__)
    raise SystemExit(2)
