"""RFC 7807 Problem Details error models and exceptions (T07)."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.keys import utc_now


class ProblemDetail(BaseModel):
    """RFC 7807 compliant error payload schema."""

    model_config = ConfigDict(frozen=True)

    type: str = Field(default="about:blank", description="URI reference identifying the problem type.")
    title: str = Field(description="Short human-readable summary of the problem type.")
    status: int = Field(description="HTTP status code applicable to this problem.")
    detail: str = Field(description="Human-readable explanation specific to this occurrence.")
    instance: str | None = Field(default=None, description="URI reference identifying the specific occurrence.")
    code: str = Field(description="Machine-readable error classification code.")
    timestamp: str = Field(default_factory=lambda: utc_now().isoformat(), description="UTC timestamp of the error.")


class APIError(Exception):
    """Base API exception supporting RFC 7807 metadata."""

    def __init__(
        self,
        *,
        status_code: int,
        title: str,
        detail: str,
        code: str,
        error_type: str = "about:blank",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.title = title
        self.detail = detail
        self.code = code
        self.error_type = error_type
        self.headers = headers


class NotFoundError(APIError):
    """Resource not found (HTTP 404)."""

    def __init__(self, detail: str, *, code: str = "NOT_FOUND") -> None:
        super().__init__(
            status_code=404,
            title="Resource Not Found",
            detail=detail,
            code=code,
            error_type="https://war-alarm.local/errors/not-found",
        )


class BadRequestError(APIError):
    """Malformed or invalid request parameter (HTTP 400)."""

    def __init__(self, detail: str, *, code: str = "BAD_REQUEST") -> None:
        super().__init__(
            status_code=400,
            title="Bad Request",
            detail=detail,
            code=code,
            error_type="https://war-alarm.local/errors/bad-request",
        )


class ConflictError(APIError):
    """State conflict error (HTTP 409)."""

    def __init__(self, detail: str, *, code: str = "CONFLICT") -> None:
        super().__init__(
            status_code=409,
            title="Conflict",
            detail=detail,
            code=code,
            error_type="https://war-alarm.local/errors/conflict",
        )


class DatabaseUnavailableError(APIError):
    """Database connection failure or timeout (HTTP 503)."""

    def __init__(
        self,
        detail: str = "The database service is currently unavailable or timed out. Please retry later.",
        *,
        code: str = "DATABASE_UNAVAILABLE",
    ) -> None:
        super().__init__(
            status_code=503,
            title="Database Service Unavailable",
            detail=detail,
            code=code,
            error_type="https://war-alarm.local/errors/database-unavailable",
        )


class AdminAuthRequiredError(APIError):
    """Operator credentials missing or invalid (HTTP 401, Basic challenge)."""

    def __init__(self, detail: str = "Operator authentication required.") -> None:
        super().__init__(
            status_code=401,
            title="Unauthorized",
            detail=detail,
            code="ADMIN_AUTH_REQUIRED",
            error_type="https://war-alarm.local/errors/unauthorized",
            headers={"WWW-Authenticate": 'Basic realm="war-alarm-admin", charset="UTF-8"'},
        )


class AdminNotConfiguredError(APIError):
    """Production deployment without an admin password (HTTP 503, fail-closed)."""

    def __init__(self) -> None:
        super().__init__(
            status_code=503,
            title="Admin Access Not Configured",
            detail="Operator endpoints are disabled until WAR_ALARM_ADMIN_PASSWORD is configured.",
            code="ADMIN_NOT_CONFIGURED",
            error_type="https://war-alarm.local/errors/admin-not-configured",
        )
