"""Environment-driven application configuration (T01).

All collection intervals, timeouts, buffer limits, retry policies, and database
connection parameters are managed through environment variables rather than
hardcoded constants, in accordance with Section 3.2 and 4.4 of the blueprint.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from war_alarm.domain.enums import HeartbeatOverflowPolicy, HeartbeatProvider


class Settings(BaseSettings):
    """Centralized configuration loaded from environment variables or `.env`."""

    model_config = SettingsConfigDict(
        env_prefix="WAR_ALARM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    environment: Literal["development", "testing", "production"] = Field(
        default="development",
        description="Runtime environment identifier.",
    )

    # Database connection settings
    database_url: str = Field(
        default="postgresql+psycopg://localhost:5432/war_alarm",
        description="Primary PostgreSQL connection URL (psycopg v3).",
    )
    test_database_url: str = Field(
        default="postgresql+psycopg://localhost:5432/war_alarm_test",
        description="Isolated PostgreSQL database URL strictly for automated tests.",
    )
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_pool_timeout: int = Field(default=10, ge=1, le=120)
    db_echo: bool = Field(default=False)
    db_connect_timeout_sec: int = Field(
        default=3,
        ge=1,
        le=60,
        description="Database TCP/auth connection timeout in seconds.",
    )
    db_statement_timeout_sec: int = Field(
        default=5,
        ge=1,
        le=300,
        description="Database query/statement execution timeout in seconds.",
    )

    # Collection intervals & HTTP limits (Blueprint Section 3.2)
    default_news_rss_interval_sec: int = Field(default=300, ge=30)
    default_official_interval_sec: int = Field(default=180, ge=30)
    default_reference_interval_sec: int = Field(default=1800, ge=60)
    http_connect_timeout_sec: float = Field(default=3.0, gt=0.0, le=60.0)
    http_read_timeout_sec: float = Field(default=10.0, gt=0.0, le=120.0)
    max_concurrent_per_source: int = Field(default=1, ge=1, le=10)
    max_concurrent_total: int = Field(default=3, ge=1, le=50)
    page_batch_size: int = Field(default=100, ge=1, le=1000)
    max_response_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)
    collection_run_timeout_sec: int = Field(default=30, ge=5, le=600)

    # Checkpoints & late-arriving data overlap (Blueprint Section 3.3)
    checkpoint_overlap_seconds: int = Field(default=600, ge=0, le=86400)

    # Retry & exponential backoff (Blueprint Section 4.2)
    backoff_base_delay_sec: float = Field(default=5.0, gt=0.0)
    backoff_max_delay_sec: float = Field(default=900.0, gt=0.0)

    # RAM buffer & batch insertion limits (Blueprint Section 4.4)
    ram_buffer_max_records: int = Field(default=100, ge=1, le=5000)
    ram_buffer_max_bytes: int = Field(default=1024 * 1024, ge=4096)
    db_insert_batch_size: int = Field(default=50, ge=1, le=1000)

    # Alert outbox worker settings (Blueprint Section 7.1 & T06)
    alert_lock_timeout_sec: int = Field(default=120, ge=10, le=3600)
    alert_max_attempts: int = Field(default=5, ge=1, le=50)
    alert_batch_size: int = Field(default=20, ge=1, le=500)
    alert_http_connect_timeout_sec: float = Field(default=3.0, gt=0.0, le=30.0)
    alert_http_read_timeout_sec: float = Field(default=10.0, gt=0.0, le=60.0)
    alert_http_write_timeout_sec: float = Field(default=3.0, gt=0.0, le=30.0)
    alert_safety_margin_sec: float = Field(default=2.0, ge=0.5, le=30.0)
    alert_max_retry_after_sec: int = Field(default=900, ge=1, le=3600)

    # Multi-channel notification adapter credentials (T06, SecretStr prevents plain-text log leaks)
    telegram_bot_token: SecretStr | None = Field(default=None)
    telegram_chat_id: str | None = Field(default=None)
    telegram_api_base_url: str = Field(default="https://api.telegram.org")
    discord_webhook_url: SecretStr | None = Field(default=None)
    slack_webhook_url: SecretStr | None = Field(default=None)

    # Incident Linking & Rule Engine settings (T05)
    incident_link_window_hours: int = Field(default=2, ge=1, le=24)
    incident_merge_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    alert_channels: list[str] = Field(default_factory=list)
    link_lock_timeout_sec: int = Field(default=120, ge=10, le=3600)
    link_max_attempts: int = Field(default=5, ge=1, le=20)
    link_config_error_retry_sec: int = Field(default=300, ge=10, le=3600)

    # External Heartbeat and Fault Monitoring settings (T08, Blueprint Section 8.2 & 8.3)
    heartbeat_enabled: bool = Field(default=False)
    heartbeat_provider: HeartbeatProvider = Field(default=HeartbeatProvider.DISABLED)
    heartbeat_url: SecretStr | None = Field(default=None)
    heartbeat_interval_sec: int = Field(default=60, ge=12, le=3600)
    heartbeat_timeout_sec: float = Field(default=3.0, gt=0.0, le=10.0)
    heartbeat_queue_max_size: int = Field(default=50, ge=1, le=1000)
    heartbeat_max_retries: int = Field(default=2, ge=0, le=5)
    heartbeat_retry_backoff_base_sec: float = Field(default=12.0, ge=12.0, le=60.0)
    heartbeat_queue_overflow_policy: HeartbeatOverflowPolicy = Field(
        default=HeartbeatOverflowPolicy.DROP_OLDEST
    )
    heartbeat_allow_insecure_http: bool = Field(default=False)

    @property
    def worst_case_alert_http_duration_sec(self) -> float:
        """Worst-case duration of a single HTTP notification request (connect + write + read)."""
        return (
            self.alert_http_connect_timeout_sec
            + self.alert_http_write_timeout_sec
            + self.alert_http_read_timeout_sec
        )

    @property
    def minimum_alert_lease_budget_sec(self) -> float:
        """Minimum lease budget required to safely perform an external HTTP send and post-send CAS."""
        return self.worst_case_alert_http_duration_sec + self.alert_safety_margin_sec

    @model_validator(mode="after")
    def validate_database_isolation_and_backoff(self) -> "Settings":
        if self.backoff_max_delay_sec < self.backoff_base_delay_sec:
            raise ValueError(
                "backoff_max_delay_sec must be greater than or equal to backoff_base_delay_sec"
            )

        min_budget = self.minimum_alert_lease_budget_sec
        if self.alert_lock_timeout_sec < min_budget:
            raise ValueError(
                f"alert_lock_timeout_sec ({self.alert_lock_timeout_sec}s) must be greater than or equal to "
                f"minimum lease budget ({min_budget:.1f}s = connect {self.alert_http_connect_timeout_sec}s + "
                f"write {self.alert_http_write_timeout_sec}s + read {self.alert_http_read_timeout_sec}s + "
                f"safety margin {self.alert_safety_margin_sec}s)"
            )

        if self.heartbeat_enabled:
            from war_alarm.monitoring.security import (
                BETTERSTACK_ALLOWED_HOSTS,
                HEALTHCHECKS_ALLOWED_HOSTS,
                validate_heartbeat_url,
            )
            if self.heartbeat_allow_insecure_http and self.environment != "testing":
                raise ValueError(
                    "heartbeat_allow_insecure_http can only be enabled in testing environment"
                )
            if self.heartbeat_provider == HeartbeatProvider.DISABLED:
                raise ValueError(
                    "heartbeat_provider cannot be DISABLED when heartbeat_enabled is True"
                )
            if not self.heartbeat_url or not self.heartbeat_url.get_secret_value():
                raise ValueError(
                    "heartbeat_url must be provided when heartbeat_enabled is True"
                )
            allowed_hosts: frozenset[str] | None = None
            if self.heartbeat_provider == HeartbeatProvider.HEALTHCHECKS_IO:
                allowed_hosts = HEALTHCHECKS_ALLOWED_HOSTS
                if self.heartbeat_interval_sec < 12:
                    raise ValueError(
                        "Healthchecks.io rate limit requires heartbeat_interval_sec >= 12"
                    )
                if self.heartbeat_retry_backoff_base_sec < 12.0:
                    raise ValueError(
                        "Healthchecks.io rate limit requires heartbeat_retry_backoff_base_sec >= 12.0"
                    )
            elif self.heartbeat_provider == HeartbeatProvider.BETTER_STACK:
                allowed_hosts = BETTERSTACK_ALLOWED_HOSTS

            validate_heartbeat_url(
                self.heartbeat_url.get_secret_value(),
                allowed_hosts=allowed_hosts,
                allow_insecure_http=self.heartbeat_allow_insecure_http,
                provider=self.heartbeat_provider.value,
            )

        primary_db = _extract_db_name(self.database_url)
        test_db = _extract_db_name(self.test_database_url)
        if primary_db and test_db and primary_db == test_db:
            raise ValueError(
                f"test_database_url must not point to the same database name as database_url ({primary_db!r})"
            )
        if test_db and not (
            test_db.endswith("_test") or test_db.startswith("test_") or "test" in test_db.lower()
        ):
            raise ValueError(
                f"test_database_url database name ({test_db!r}) must explicitly contain 'test' to prevent accidental data loss"
            )
        return self

    @property
    def active_database_url(self) -> str:
        """Return the database URL matching the current runtime environment."""
        if self.environment == "testing":
            return self.test_database_url
        return self.database_url


def _extract_db_name(url: str) -> str:
    parsed = urlsplit(url)
    return parsed.path.lstrip("/")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
