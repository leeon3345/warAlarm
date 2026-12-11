"""Regression: Prometheus ``path`` label must be the full route template (NCP 2026-12-06 Grafana "No data")."""

from __future__ import annotations

from types import SimpleNamespace

from starlette.routing import Mount

from war_alarm.api.app import metrics_path_label


def _scope(path: str, template: str | None) -> dict:
    route = None if template is None else SimpleNamespace(path=template, path_format=template)
    return {"path": path, "route": route}


def test_nested_router_paths_become_full_templates() -> None:
    # Before the fix these were labelled "unmatched" and "/incidents" respectively.
    assert metrics_path_label(_scope("/api/v1/incidents", "")) == "/api/v1/incidents"
    assert metrics_path_label(_scope("/api/v1/map/incidents", "/incidents")) == "/api/v1/map/incidents"
    assert metrics_path_label(_scope("/api/v1/incidents/123", "/{incident_id}")) == "/api/v1/incidents/{incident_id}"


def test_top_level_routes_and_fallbacks_keep_bounded_labels() -> None:
    assert metrics_path_label(_scope("/health/ready", "/health/ready")) == "/health/ready"
    assert metrics_path_label(_scope("/", "/")) == "/"
    assert metrics_path_label(_scope("/metrics", None)) == "/metrics"
    assert metrics_path_label(_scope("/nope", None)) == "unmatched"
    static = Mount("/static", routes=[])
    assert metrics_path_label({"path": "/static/js/app.js", "route": static}) == "/static"
