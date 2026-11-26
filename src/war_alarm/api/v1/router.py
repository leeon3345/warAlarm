"""Consolidated REST API v1 router assembly (T07)."""

from __future__ import annotations

from fastapi import APIRouter

from war_alarm.api.routes import map_router
from war_alarm.api.v1.alerts import router as alerts_router
from war_alarm.api.v1.analysis import router as analysis_router
from war_alarm.api.v1.incidents import router as incidents_router
from war_alarm.api.v1.sources import router as sources_router
from war_alarm.api.v1.status import router as status_router

v1_router = APIRouter(prefix="/api/v1")

v1_router.include_router(status_router, tags=["status"])
v1_router.include_router(analysis_router, tags=["analysis"])
v1_router.include_router(incidents_router, prefix="/incidents", tags=["incidents"])
v1_router.include_router(map_router, prefix="/map", tags=["map"])
v1_router.include_router(sources_router, prefix="/sources", tags=["sources"])
v1_router.include_router(alerts_router, prefix="/alerts", tags=["alerts"])
