"""FastAPI application factory, lifespan lifecycle, and global exception handlers (T07)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import time
import traceback
from typing import Any, AsyncIterator, Mapping
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from war_alarm.api.cache import build_memory_cache, close_redis_client, create_redis_client
from war_alarm.api.diagnostics import (
    MAP_INCIDENTS_PATH,
    REQUEST_ID_HEADER,
    MapApiFailureLog,
    resolve_request_id,
)
from war_alarm.api.errors import APIError, ProblemDetail
from war_alarm.api.metrics import METRICS_CONTENT_TYPE, MetricsCollector
from war_alarm.api.v1.router import v1_router
from war_alarm.api.v1.status import router as health_root_router
from war_alarm.config import Settings, get_settings
from war_alarm.db.session import create_db_engine, create_session_factory
from war_alarm.domain.keys import utc_now
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.web.router import static_url, web_router

logger = logging.getLogger(__name__)

# OSM's tile usage policy requires a Referer on tile requests; `no-referrer` made every tile a 403.
# Cross-origin requests carry only the origin (never path or query).
REFERRER_POLICY = "strict-origin-when-cross-origin"


def map_tile_csp_source(tile_url: str) -> str:
    """Return the CSP `img-src` source (scheme + host, `{s}` -> `*`) for a Leaflet tile URL template."""
    parsed = urlsplit(tile_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"WAR_ALARM_MAP_TILE_URL must be an absolute http(s) URL, got: {tile_url!r}")
    host = ".".join("*" if "{s}" in label else label for label in parsed.netloc.split("."))
    return f"{parsed.scheme}://{host}"

STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application startup/shutdown lifecycle with threadpool-delegated DB ping & dispose."""
    settings = getattr(app.state, "settings", None) or get_settings()
    engine = getattr(app.state, "engine", None)
    if engine is None:
        engine = create_db_engine(settings)
        app.state.engine = engine
    if not hasattr(app.state, "session_factory") or app.state.session_factory is None:
        app.state.session_factory = create_session_factory(engine)

    # 1. Startup: Delegate blocking database ping to worker threadpool with deadline
    # Note on Cancellation & Timeout Guarantees:
    # - `db_connect_timeout_sec` (configured in create_db_engine via psycopg connect_timeout) bounds TCP/auth handshake.
    # - `db_statement_timeout_sec` (configured in create_db_engine options) bounds server query execution globally for all connections.
    # - `asyncio.timeout(5.0)` bounds the coroutine await time. IMPORTANT: cancelling the
    #   coroutine does NOT terminate the OS thread in `asyncio.to_thread`. The worker thread
    #   continues running detached until the underlying driver timeout occurs.
    # - Upon timeout, `engine.dispose()` marks the pool for disposal so returned connections
    #   are closed immediately rather than reused.
    def _sync_ping() -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    try:
        async with asyncio.timeout(5.0):
            await asyncio.to_thread(_sync_ping)
        logger.info("FastAPI lifespan: Initial database ping succeeded via threadpool.")
    except (Exception, asyncio.CancelledError) as exc:
        sanitized = sanitize_error_message(str(exc))
        logger.critical("FastAPI lifespan: Initial database ping failed or cancelled: %s", sanitized)
        # Attempt clean dispose before re-raising
        try:
            await asyncio.to_thread(engine.dispose)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise RuntimeError(f"Database initialization failed during lifespan startup: {sanitized}") from None

    # 2. Heartbeat Monitoring Lifecycle startup (if enabled)
    monitoring_mgr = None
    if settings.heartbeat_enabled:
        from war_alarm.monitoring.lifecycle import MonitoringLifecycleManager
        monitoring_mgr = MonitoringLifecycleManager(settings, app.state.session_factory)
        monitoring_mgr.start()
        app.state.monitoring_mgr = monitoring_mgr

    yield

    # 3. Shutdown: Stop heartbeat monitoring lifecycle first
    if monitoring_mgr is not None:
        logger.info("FastAPI lifespan: Stopping heartbeat monitoring lifecycle...")
        clean = monitoring_mgr.stop(drain_timeout_sec=2.0)
        if not clean:
            logger.critical(
                "FastAPI lifespan: Monitoring lifecycle did not stop cleanly within deadline; skipping DB pool disposal to prevent active thread corruption."
            )
            raise RuntimeError("Monitoring lifecycle failed to terminate background threads cleanly within deadline")

    # 4. Shutdown: Delegate pool disposal to worker threadpool
    logger.info("FastAPI lifespan: Disposing database connection pool...")
    try:
        async with asyncio.timeout(5.0):
            await asyncio.to_thread(engine.dispose)
        logger.info("FastAPI lifespan: Database pool disposed cleanly.")
    except (Exception, asyncio.CancelledError) as exc:
        sanitized_dispose_err = sanitize_error_message(str(exc))
        logger.error("FastAPI lifespan: Error disposing database pool: %s", sanitized_dispose_err)
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        close_redis_client(getattr(app.state, "redis_client", None))


def metrics_path_label(scope: Mapping[str, Any]) -> str:
    """Return the full route *template* for the ``path`` metric label (bounded cardinality).

    FastAPI nests included routers, so ``scope["route"].path`` is relative to the router prefix
    (``/api/v1/incidents`` -> ``""``, ``/api/v1/map/incidents`` -> ``"/incidents"``). That made the Grafana SLO
    panels (``path="/api/v1/..."``) show "No data" on NCP (2026-12-06). The router prefixes are static, so the
    leading segments of the concrete path are the prefix and the trailing ones are replaced by the template.
    """
    concrete = str(scope.get("path") or "")
    route = scope.get("route")
    if route is None:
        return "/metrics" if concrete == "/metrics" else "unmatched"
    if isinstance(route, Mount):
        return getattr(route, "path", "") or "unmatched"
    template = getattr(route, "path_format", None)
    if template is None:
        template = getattr(route, "path", None)
    if template is None:
        return "unmatched"
    if ":path}" in template:
        return template or "unmatched"
    t_segs = [seg for seg in template.strip("/").split("/") if seg]
    c_segs = [seg for seg in concrete.strip("/").split("/") if seg]
    if len(t_segs) > len(c_segs):
        return template or "unmatched"
    label = "/" + "/".join(c_segs[: len(c_segs) - len(t_segs)] + t_segs)
    return label


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a production-ready FastAPI application instance (T07)."""
    cfg = settings or get_settings()

    app = FastAPI(
        title="WAR-ALARM OSINT Crisis & Alerting API",
        version="0.1.0",
        description="Read-only status, crisis incidents, source freshness, and alert telemetry API.",
        lifespan=lifespan,
        # Interactive schema is operator tooling: never expose it in production.
        docs_url=None if cfg.environment == "production" else "/docs",
        openapi_url=None if cfg.environment == "production" else "/openapi.json",
        redoc_url=None,
    )

    app.state.settings = cfg
    tile_img_src = map_tile_csp_source(cfg.map_tile_url)
    static_url.configure(watch_mtime=cfg.environment == "development")
    static_url.warm()
    app.state.engine = None
    app.state.session_factory = None
    app.state.metrics = MetricsCollector()
    app.state.map_api_failures = MapApiFailureLog()
    app.state.redis_client = create_redis_client(cfg)
    app.state.memory_cache = build_memory_cache(cfg)  # T30: Redis-off/failure fallback; None = cache-OFF baseline

    @app.middleware("http")
    async def _security_headers_middleware(request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", REFERRER_POLICY)
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=()",
        )
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if request.url.path.startswith("/static/"):
            # Always revalidate (ETag / Last-Modified -> 304): a rewritten file is never served stale, even where the
            # `?v=` hash in the page is itself cached. Unchanged files still cost only a 304.
            response.headers["Cache-Control"] = "no-cache"
        if request.url.path not in ("/docs", "/openapi.json"):
            response.headers.setdefault(
                "Content-Security-Policy",
                (
                    "default-src 'self'; "
                    "script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; "
                    f"img-src 'self' data: blob: {tile_img_src}; "
                    "connect-src 'self'; "
                    "object-src 'none'; "
                    "base-uri 'self'; "
                    "frame-ancestors 'none'; "
                    "form-action 'self'"
                ),
            )
        return response

    @app.middleware("http")
    async def _prometheus_metrics_middleware(request: Request, call_next) -> Response:
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            duration = time.perf_counter() - start
            route_path = metrics_path_label(request.scope)
            metrics: MetricsCollector | None = getattr(app.state, "metrics", None)
            if metrics is not None:
                metrics.record_http_request(
                    method=request.method,
                    path=route_path,
                    status_code=status_code,
                    duration_sec=duration,
                )

    @app.middleware("http")
    async def _request_id_middleware(request: Request, call_next) -> Response:
        """Tag every response with ``X-Request-ID`` and keep failed map API calls for the admin console (T27)."""
        request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers[REQUEST_ID_HEADER] = request_id
            return response
        finally:
            if request.url.path == MAP_INCIDENTS_PATH and status_code >= 400:
                failures: MapApiFailureLog | None = getattr(app.state, "map_api_failures", None)
                if failures is not None:
                    failures.record(
                        status_code=status_code,
                        occurred_at=utc_now(),
                        request_id=request_id,
                    )

    # Global Exception Handlers enforcing RFC 7807 & Zero Secret Leakage

    @app.exception_handler(APIError)
    def api_error_handler(request: Request, exc: APIError) -> JSONResponse:
        sanitized_detail = sanitize_error_message(exc.detail) or exc.detail
        problem = ProblemDetail(
            type=exc.error_type,
            title=exc.title,
            status=exc.status_code,
            detail=sanitized_detail,
            instance=request.url.path,
            code=exc.code,
            timestamp=utc_now().isoformat(),
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=problem.model_dump(),
            media_type="application/problem+json",
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Construct sanitized validation summary omitting raw input values to prevent credential/token reflection
        messages: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", []) if part != "body")
            msg = err.get("msg", "Invalid value")
            err_type = err.get("type", "validation_error")
            messages.append(f"{loc}: {msg} ({err_type})" if loc else f"{msg} ({err_type})")

        clean_detail = "; ".join(messages) if messages else "Request validation failed."
        sanitized_detail = sanitize_error_message(clean_detail) or clean_detail

        problem = ProblemDetail(
            type="https://war-alarm.local/errors/validation-error",
            title="Unprocessable Entity",
            status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=sanitized_detail,
            instance=request.url.path,
            code="VALIDATION_ERROR",
            timestamp=utc_now().isoformat(),
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=problem.model_dump(),
            media_type="application/problem+json",
        )

    @app.exception_handler(SQLAlchemyError)
    def database_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        # Strictly suppress raw DB exception from client response to prevent credential/schema leaks
        raw_msg = str(exc)
        sanitized_log = sanitize_error_message(raw_msg)
        logger.error("Database error on %s: %s", request.url.path, sanitized_log)

        problem = ProblemDetail(
            type="https://war-alarm.local/errors/database-unavailable",
            title="Database Service Unavailable",
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The database service is currently unavailable or timed out. Please retry later.",
            instance=request.url.path,
            code="DATABASE_UNAVAILABLE",
            timestamp=utc_now().isoformat(),
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=problem.model_dump(),
            media_type="application/problem+json",
        )

    @app.exception_handler(Exception)
    def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        raw_msg = str(exc)
        sanitized_log = sanitize_error_message(raw_msg)
        tb_str = traceback.format_exc()
        sanitized_tb = sanitize_error_message(tb_str)
        logger.error(
            "Unhandled server error on %s: %s\nTraceback:\n%s",
            request.url.path,
            sanitized_log,
            sanitized_tb,
        )

        problem = ProblemDetail(
            type="https://war-alarm.local/errors/internal-server-error",
            title="Internal Server Error",
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected internal error occurred. Please contact system operators.",
            instance=request.url.path,
            code="INTERNAL_SERVER_ERROR",
            timestamp=utc_now().isoformat(),
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=problem.model_dump(),
            media_type="application/problem+json",
        )

    # Mount static assets if directory exists
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # Include root probes (/healthz, /readyz)
    app.include_router(health_root_router, tags=["probes"])

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics(request: Request) -> Response:
        metrics: MetricsCollector = request.app.state.metrics
        return Response(
            content=metrics.export_prometheus_bytes(),
            media_type=METRICS_CONTENT_TYPE,
        )

    # Include v1 REST API (/api/v1/...)
    app.include_router(v1_router)

    # Include Web SSR Dashboard (/ and /incidents/{id})
    app.include_router(web_router)

    return app
