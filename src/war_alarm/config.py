"""Environment-driven application configuration (T01).

All collection intervals, timeouts, buffer limits, retry policies, and database
connection parameters are managed through environment variables rather than
hardcoded constants, in accordance with Section 3.2 and 4.4 of the blueprint.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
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

    # Operator (admin) access: HTTP Basic guarding preference writes, /admin and forced signal refresh (T19)
    admin_username: str = Field(
        default="operator",
        min_length=1,
        description="HTTP Basic username for operator-only endpoints.",
    )
    admin_password: SecretStr | None = Field(
        default=None,
        description="HTTP Basic password for operator-only endpoints. Required when environment=production.",
    )

    # Multi-channel notification adapter credentials (T06, SecretStr prevents plain-text log leaks)
    telegram_bot_token: SecretStr | None = Field(default=None)
    telegram_chat_id: str | None = Field(default=None)
    telegram_api_base_url: str = Field(default="https://api.telegram.org")
    discord_webhook_url: SecretStr | None = Field(default=None)
    discord_korea_security_webhook_url: SecretStr | None = Field(default=None)
    discord_disaster_webhook_url: SecretStr | None = Field(default=None)
    discord_hybrid_webhook_url: SecretStr | None = Field(default=None)
    discord_global_webhook_url: SecretStr | None = Field(default=None)
    # T28B: operator-only ops channel (AI status transitions). Never used for incident alerts.
    discord_ops_webhook_url: SecretStr | None = Field(default=None)
    slack_webhook_url: SecretStr | None = Field(default=None)
    public_base_url: str | None = Field(
        default=None,
        description="Public https URL of the dashboard, used only for the link in tension-index alerts (WAR_ALARM_PUBLIC_BASE_URL).",
    )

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

    # Automated Backup & Recovery settings (T09, Blueprint Section 9)
    backup_dir: Path = Field(default=Path("./backups"))
    backup_master_key: SecretStr | None = Field(default=None)
    backup_keyring: SecretStr | None = Field(default=None)
    backup_retention_days: int = Field(default=14, ge=1, le=365)
    backup_retention_min_count: int = Field(default=5, ge=1, le=100)
    backup_lock_wait_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    backup_timeout_sec: int = Field(default=300, ge=10, le=3600)
    backup_max_chunks: int = Field(default=1048576, ge=1, le=16777216)
    backup_sftp_enabled: bool = Field(default=False)
    backup_sftp_host: str | None = Field(default=None)
    backup_sftp_port: int = Field(default=22, ge=1, le=65535)
    backup_sftp_username: str | None = Field(default=None)
    backup_sftp_password: SecretStr | None = Field(default=None)
    backup_sftp_key_path: Path | None = Field(default=None)
    backup_sftp_remote_root: str = Field(default="/backups/war_alarm")
    backup_sftp_expected_uid: int | None = Field(default=None)
    backup_sftp_known_hosts_path: Path | None = Field(default=None)
    backup_sftp_max_disk_usage_pct: float = Field(
        default=80.0,
        gt=0.0,
        le=95.0,
        description="Maximum allowed remote /incoming volume utilization (%) before SFTP upload.",
    )
    backup_sftp_min_free_margin_bytes: int = Field(
        default=256 * 1024 * 1024,
        ge=0,
        description="Minimum extra free bytes beyond the backup set size required on remote SFTP storage.",
    )
    backup_sftp_max_set_bytes: int = Field(
        default=int(1.5 * 1024 * 1024 * 1024),
        ge=1024,
        description="Maximum total bytes permitted for a single SFTP backup set upload (default 1.5 GiB).",
    )
    restore_drill_database_url: str = Field(
        default="postgresql+psycopg://localhost:5433/war_alarm_drill_test",
        description="Isolated database URL strictly for disaster recovery drill verification (T09).",
    )
    restore_drill_admin_url: str | None = Field(
        default=None,
        description="Optional administrative database URL for ephemeral drill DB lifecycle.",
    )
    restore_drill_required_role: str | None = Field(
        default="isolated_drill",
        description="Optional informational GUC marker ('war_alarm.instance_role'). Not used as security ground of trust.",
    )
    restore_drill_expected_cluster_id: str | None = Field(
        default=None,
        description="Mandatory approved cluster system identifier of isolated drill PostgreSQL instance (pg_control_system).",
    )
    operational_cluster_system_identifier: str | None = Field(
        default=None,
        description="Mandatory static known system identifier of operational cluster (pg_control_system) to prevent targeting production.",
    )

    # Pipeline Orchestrator & Scheduling settings (T10)
    backup_schedule_interval_sec: int = Field(
        default=21600,
        gt=0,
        le=86400,
        description="Interval between automatic logical backups (default 6 hours = 21600s, max 24 hours = 86400s).",
    )
    restore_drill_schedule_interval_sec: int = Field(
        default=2592000,
        gt=0,
        le=86400 * 365,
        description="Interval between automatic disaster recovery drills (default 30 days = 2592000s).",
    )
    watchdog_schedule_interval_sec: int = Field(
        default=60,
        gt=0,
        le=3600,
        description="Interval between periodic watchdog health evaluations (default 60s).",
    )
    incident_consolidation_interval_sec: int = Field(
        default=600,
        ge=0,
        le=86400,
        description="Interval of the duplicate-incident consolidation job (default 600s; 0 disables the job) (T19).",
    )
    incident_consolidation_since_hours: int = Field(
        default=72,
        ge=1,
        le=720,
        description="Only incidents observed within this many hours are considered for consolidation (T19).",
    )
    incident_consolidation_max_incidents: int = Field(
        default=500,
        ge=10,
        le=5000,
        description="Upper bound of incidents examined per consolidation pass (T19).",
    )
    scheduler_tick_interval_sec: float = Field(
        default=1.0,
        gt=0.0,
        le=60.0,
        description="Main loop tick resolution in seconds for background scheduling thread.",
    )
    scheduler_shutdown_timeout_sec: float = Field(
        default=30.0,
        gt=0.0,
        le=300.0,
        description="Maximum graceful shutdown drain budget in seconds.",
    )

    # Public-domain full-text enrichment settings (A''-2)
    fulltext_fetch_enabled: bool = Field(
        default=True,
        description="Enable selective full-text fetching for allowed public-domain sources when region/role is unresolved.",
    )
    fulltext_allowed_source_ids: list[str] = Field(
        default_factory=lambda: [
            "us-indopacom-news-rss",
            "us-dod-releases-rss",
            "us-dvids-news-rss",
        ],
        description="Whitelisted source IDs eligible for full-text HTML extraction (public-domain sources only).",
    )
    fulltext_min_domain_interval_sec: float = Field(
        default=2.5,
        ge=0.0,
        le=60.0,
        description="Minimum delay in seconds between HTTP requests to the same domain (2~3s).",
    )
    fulltext_timeout_sec: float = Field(
        default=5.0,
        gt=0.0,
        le=30.0,
        description="HTTP timeout in seconds for full-text article fetching.",
    )
    fulltext_cache_ttl_days: int = Field(
        default=7,
        ge=1,
        le=90,
        description="Cache retention TTL in days for fetched full-text articles keyed by SHA-256(normalized_url).",
    )
    fulltext_cache_dir: Path = Field(
        default=Path("./.cache/fulltext"),
        description="Directory for SHA-256 URL-keyed full-text cache.",
    )
    fulltext_user_agent: str = Field(
        default="WarAlarm/0.1 (crisis-monitor)",
        min_length=3,
        description="Honest project User-Agent header for full-text and robots.txt requests.",
    )
    user_agent_contact: str | None = Field(
        default=None,
        description="Optional contact URL or email appended to User-Agent when configured (WAR_ALARM_USER_AGENT_CONTACT).",
    )

    # Crisis map eligibility gate settings (B-3, T13)
    max_article_age_hours: int = Field(
        default=72,
        ge=1,
        le=8760,
        description="Maximum age of articles in hours from observation time; older articles or missing publication dates are excluded from map/alerts (WAR_ALARM_MAX_ARTICLE_AGE_HOURS).",
    )
    map_eligible_incident_types: list[str] = Field(
        default_factory=lambda: [
            "air_raid",
            "missile",
            "satellite_launch",
            "evacuation",
            "border_clash",
            "nuclear_cbrn",
            "force_protection",
            "military_exercise",
            "natural_disaster",
            "major_fire",
            "cyber_attack",
            "disease_outbreak",
            "market_shock",
        ],
        description="Incident types eligible for crisis map marking (WAR_ALARM_MAP_ELIGIBLE_INCIDENT_TYPES).",
    )

    # Event clustering settings for crisis map deduplication (B'-3, B''-1)
    cluster_anchor_window_hours: int = Field(
        default=12,
        ge=1,
        le=168,
        description="Maximum time window in hours from the cluster's first event anchor timestamp (WAR_ALARM_CLUSTER_ANCHOR_WINDOW_HOURS).",
    )
    cluster_title_window_hours: int = Field(
        default=48,
        ge=1,
        le=168,
        description="Maximum candidate comparison window in hours for threshold measurement and follow-up scan (WAR_ALARM_CLUSTER_TITLE_WINDOW_HOURS).",
    )
    cluster_region_window_hours: int = Field(
        default=6,
        ge=1,
        le=72,
        description="Maximum time window in hours to merge same-region, same-incident_type reports (WAR_ALARM_CLUSTER_REGION_WINDOW_HOURS).",
    )
    cluster_cross_source_window_hours: int = Field(
        default=3,
        ge=1,
        le=24,
        description="Maximum time difference in hours to merge cross-source same-event reports with matching region and incident_type (WAR_ALARM_CLUSTER_CROSS_SOURCE_WINDOW_HOURS).",
    )
    cluster_title_ngram_threshold: float = Field(
        default=0.60,
        ge=0.0,
        le=1.0,
        description="Normalized title bigram Jaccard threshold for follow-up clustering (WAR_ALARM_CLUSTER_TITLE_NGRAM_THRESHOLD).",
    )
    cluster_near_miss_threshold: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description="Lower bound for logging near-miss title similarity without merging (WAR_ALARM_CLUSTER_NEAR_MISS_THRESHOLD).",
    )
    redis_url: SecretStr | None = Field(
        default=None,
        description="Redis connection URL for fail-open L2 cache-aside (WAR_ALARM_REDIS_URL).",
    )
    map_tile_url: str = Field(
        default="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
        description=(
            "Leaflet raster tile URL template used by the dashboard map; the tile host is added to the CSP img-src "
            "automatically (WAR_ALARM_MAP_TILE_URL)."
        ),
    )
    map_tile_attribution: str = Field(
        default='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        description="Attribution HTML shown on the map for the configured tile provider (WAR_ALARM_MAP_TILE_ATTRIBUTION).",
    )
    redis_cache_enabled: bool = Field(
        default=False,
        description="Enable Redis L2 cache-aside on GET /api/v1/map/incidents (WAR_ALARM_REDIS_CACHE_ENABLED).",
    )
    memory_cache_enabled: bool | None = Field(
        default=None,
        description=(
            "Process-memory TTL cache for the dashboard's heavy read endpoints, used when Redis is off or failing "
            "(WAR_ALARM_MEMORY_CACHE_ENABLED). Unset follows the Redis switch: on when WAR_ALARM_REDIS_CACHE_ENABLED=true "
            "or environment=development, off otherwise - so the production cache-OFF benchmark baseline (Redis flag false) "
            "turns it off too. Set it explicitly to override."
        ),
    )
    memory_cache_ttl_sec: int = Field(
        default=60,
        ge=1,
        le=300,
        description="Upper bound of a process-memory cache entry's lifetime in seconds (WAR_ALARM_MEMORY_CACHE_TTL_SEC).",
    )
    memory_cache_max_entries: int = Field(
        default=256,
        ge=8,
        le=4096,
        description="Maximum number of cached responses kept in process memory (WAR_ALARM_MEMORY_CACHE_MAX_ENTRIES).",
    )
    map_cache_ttl_sec: int = Field(
        default=30,
        ge=1,
        le=300,
        description="Redis L2 cache TTL in seconds for GET /api/v1/map/incidents (WAR_ALARM_MAP_CACHE_TTL_SEC).",
    )
    redis_socket_connect_timeout_sec: float = Field(
        default=0.5,
        gt=0.0,
        le=5.0,
        description="Redis TCP connect timeout in seconds (WAR_ALARM_REDIS_SOCKET_CONNECT_TIMEOUT_SEC).",
    )
    redis_socket_timeout_sec: float = Field(
        default=0.5,
        gt=0.0,
        le=5.0,
        description="Redis socket read/write timeout in seconds (WAR_ALARM_REDIS_SOCKET_TIMEOUT_SEC).",
    )

    # Batch LLM article classification settings (Gemini REST Direct Call, T14)
    llm_enabled: bool = Field(
        default=False,
        description="Enable batch LLM article classification gate during normalization (WAR_ALARM_LLM_ENABLED).",
    )
    llm_providers: list[str] = Field(
        default_factory=lambda: ["gemini"],
        description="Ordered LLM provider fallback chain (WAR_ALARM_LLM_PROVIDERS).",
    )
    gemini_api_key: SecretStr | None = Field(
        default=None,
        description="Google AI Studio Gemini API key sent via x-goog-api-key header only (WAR_ALARM_GEMINI_API_KEY).",
    )
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        min_length=1,
        description="Gemini model identifier for Interactions API v1 (WAR_ALARM_GEMINI_MODEL).",
    )
    gemini_api_base_url: str = Field(
        default="https://generativelanguage.googleapis.com",
        description="Base URL for Gemini Interactions REST API v1 (WAR_ALARM_GEMINI_API_BASE_URL).",
    )
    llm_batch_size: int = Field(
        default=15,
        ge=1,
        le=30,
        description="Maximum number of articles grouped per LLM API request (WAR_ALARM_LLM_BATCH_SIZE).",
    )
    llm_timeout_sec: float = Field(
        default=15.0,
        gt=0.0,
        le=60.0,
        description="Wall-clock HTTP timeout in seconds per LLM batch request (WAR_ALARM_LLM_TIMEOUT_SEC).",
    )
    llm_min_interval_sec: float = Field(
        default=5.0,
        ge=0.0,
        le=60.0,
        description="Minimum interval in seconds between outbound LLM API requests (WAR_ALARM_LLM_MIN_INTERVAL_SEC).",
    )
    llm_max_daily_requests: int = Field(
        default=400,
        ge=1,
        le=10000,
        description=(
            "Per-host/per-cache-dir soft daily outbound request budget per provider persisted across restarts "
            "(WAR_ALARM_LLM_MAX_DAILY_REQUESTS)."
        ),
    )
    llm_cooldown_sec: int = Field(
        default=300,
        ge=10,
        le=86400,
        description="Cooldown duration in seconds after HTTP 429 rate-limit before retrying a provider (WAR_ALARM_LLM_COOLDOWN_SEC).",
    )
    llm_cache_dir: Path = Field(
        default=Path("./.cache/llm_classifier"),
        description="Directory for SHA-256 content-keyed LLM classification cache (WAR_ALARM_LLM_CACHE_DIR).",
    )
    llm_cache_ttl_days: int = Field(
        default=7,
        ge=1,
        le=90,
        description="TTL in days for cached LLM article classifications (WAR_ALARM_LLM_CACHE_TTL_DAYS).",
    )
    # Optional GICOMS KODIS Open-API coastal AIS vessel statistics telemetry
    kodis_api_key: SecretStr | None = Field(
        default=None,
        description="GICOMS KODIS Open-API key for Korean coastal AIS vessel telemetry (WAR_ALARM_KODIS_API_KEY).",
    )
    kodis_domain: str = Field(
        default="http://localhost:8001",
        min_length=1,
        description="Registered application URL/domain submitted when requesting the KODIS Open-API key (WAR_ALARM_KODIS_DOMAIN).",
    )
    kodis_obs_code: str = Field(
        default="DT_0001",
        min_length=1,
        description="Optional station/layer code override for KODIS telemetry (WAR_ALARM_KODIS_OBS_CODE).",
    )
    # Optional AISStream.io WebSocket MMSI vessel nationality telemetry (free GitHub signup key)
    aisstream_api_key: SecretStr | None = Field(
        default=None,
        description="AISStream.io WebSocket API key for live MMSI vessel flag/nationality telemetry (WAR_ALARM_AISSTREAM_API_KEY).",
    )
    aisstream_sample_seconds: float = Field(
        default=3.0,
        ge=0.5,
        le=10.0,
        description="Snapshot sampling window in seconds for AISStream.io bursts (WAR_ALARM_AISSTREAM_SAMPLE_SECONDS).",
    )
    # Optional Global Fishing Watch (GFW) v3 REST API Bearer token (free signup, Chinese fishing & SAR dark vessels)
    gfw_api_token: SecretStr | None = Field(
        default=None,
        description="Global Fishing Watch v3 API access token for fishing effort & SAR vessel detection (WAR_ALARM_GFW_API_TOKEN).",
    )
    # Periodic DB persistence of quantitative telemetry snapshots for 24h/48h/7d/30d trend charts
    telemetry_snapshot_enabled: bool = Field(
        default=True,
        description="Persist periodic telemetry snapshots in DB for 24h/48h/7d/30d trend & anomaly charts.",
    )
    telemetry_snapshot_interval_sec: int = Field(
        default=600,
        ge=60,
        le=3600,
        description="Minimum interval in seconds between persisted telemetry snapshots per scope.",
    )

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
        if self.backup_schedule_interval_sec <= 0:
            raise ValueError("backup_schedule_interval_sec must be positive")
        if self.backup_schedule_interval_sec > 86400:
            raise ValueError(
                f"backup_schedule_interval_sec ({self.backup_schedule_interval_sec}s) must not exceed "
                f"watchdog stale threshold (86400s / 24 hours)"
            )
        if self.restore_drill_schedule_interval_sec <= 0:
            raise ValueError("restore_drill_schedule_interval_sec must be positive")
        if self.watchdog_schedule_interval_sec <= 0:
            raise ValueError("watchdog_schedule_interval_sec must be positive")
        if self.scheduler_tick_interval_sec <= 0:
            raise ValueError("scheduler_tick_interval_sec must be positive")
        if self.scheduler_shutdown_timeout_sec <= 0:
            raise ValueError("scheduler_shutdown_timeout_sec must be positive")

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

        primary_host, primary_port, primary_db = _canonicalize_server(self.database_url)
        test_host, test_port, test_db = _canonicalize_server(self.test_database_url)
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

        drill_host, drill_port, drill_db = _canonicalize_server(self.restore_drill_database_url)
        if primary_host == drill_host and primary_port == drill_port:
            raise ValueError(
                f"restore_drill_database_url server ({drill_host}:{drill_port}) must not point to the same "
                f"PostgreSQL server instance as database_url ({primary_host}:{primary_port}). "
                f"Disaster recovery drill requires a strictly isolated PostgreSQL instance (e.g. port 5433)."
            )
        if test_host == drill_host and test_port == drill_port:
            raise ValueError(
                f"restore_drill_database_url server ({drill_host}:{drill_port}) must not point to the same "
                f"PostgreSQL server instance as test_database_url ({test_host}:{test_port}). "
                f"Disaster recovery drill requires a strictly isolated PostgreSQL instance (e.g. port 5433)."
            )
        if primary_db and drill_db and primary_db == drill_db:
            raise ValueError(
                f"restore_drill_database_url must not point to the same database name as database_url ({primary_db!r})"
            )
        if drill_db and not (
            drill_db.startswith("war_alarm_drill_") or drill_db.endswith("_drill") or "_drill_" in drill_db or "drill" in drill_db.lower()
        ):
            raise ValueError(
                f"restore_drill_database_url database name ({drill_db!r}) must explicitly contain 'drill' to prevent accidental data loss"
            )

        if self.restore_drill_admin_url:
            admin_host, admin_port, _ = _canonicalize_server(self.restore_drill_admin_url)
            if admin_host == primary_host and admin_port == primary_port:
                raise ValueError(
                    f"restore_drill_admin_url server ({admin_host}:{admin_port}) must not point to operational database server ({primary_host}:{primary_port})"
                )
            if admin_host == test_host and admin_port == test_port:
                raise ValueError(
                    f"restore_drill_admin_url server ({admin_host}:{admin_port}) must not point to test database server ({test_host}:{test_port})"
                )

        return self

    @model_validator(mode="after")
    def validate_llm_settings(self) -> "Settings":
        if not self.gemini_model.strip():
            raise ValueError("gemini_model must not be empty or whitespace")

        base_url = self.gemini_api_base_url.strip()
        parsed = urlsplit(base_url)
        allowed_schemes = {"https", "http"} if self.environment == "testing" else {"https"}
        if parsed.scheme.lower() not in allowed_schemes:
            raise ValueError(
                f"gemini_api_base_url must use HTTPS (got scheme {parsed.scheme!r}); "
                "plain HTTP is only permitted in testing environment"
            )
        if not parsed.hostname:
            raise ValueError("gemini_api_base_url must include a valid hostname")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("gemini_api_base_url must not contain embedded user credentials")
        if parsed.query or parsed.fragment:
            raise ValueError(
                "gemini_api_base_url must not include query parameters or fragments "
                "(API keys must be sent via x-goog-api-key header, never URL query)"
            )

        allowed_providers = {"gemini", "groq"}
        normalized_providers: list[str] = []
        for raw_provider in self.llm_providers:
            clean_provider = raw_provider.strip().lower()
            if not clean_provider or clean_provider not in allowed_providers:
                raise ValueError(
                    f"Unsupported LLM provider {raw_provider!r}. Allowed providers: {sorted(allowed_providers)}"
                )
            normalized_providers.append(clean_provider)

        if self.llm_enabled:
            if not normalized_providers:
                raise ValueError("llm_providers must contain at least one provider when llm_enabled is True")
            if "gemini" in normalized_providers:
                if not self.gemini_api_key or not self.gemini_api_key.get_secret_value().strip():
                    raise ValueError(
                        "gemini_api_key must be provided when llm_enabled is True and 'gemini' is configured"
                    )

        return self

    @property
    def active_database_url(self) -> str:
        """Return the database URL matching the current runtime environment."""
        if self.environment == "testing":
            return self.test_database_url
        return self.database_url


def _canonicalize_server(url: str) -> tuple[str, int, str]:
    from urllib.parse import parse_qs, urlsplit
    parsed = urlsplit(url)
    db_name = parsed.path.lstrip("/").strip()
    query_params = parse_qs(parsed.query)

    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host and "host" in query_params:
        raw_host = query_params["host"][0].strip().lower()

    if raw_host in ("", "localhost", "127.0.0.1", "::1") or raw_host.startswith("/"):
        canonical_host = "__LOCAL_PG__"
    else:
        canonical_host = raw_host

    raw_port = parsed.port
    if raw_port is None and "port" in query_params:
        try:
            raw_port = int(query_params["port"][0])
        except (ValueError, TypeError):
            raw_port = None

    port = raw_port or 5432
    return canonical_host, port, db_name


def _extract_db_name(url: str) -> str:
    return _canonicalize_server(url)[2]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
