"""Pydantic v2 schemas for health, readiness, and monitoring telemetry (T07)."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class DatabaseHealthStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str = Field(description="Database connectivity status (connected/disconnected).")
    latency_ms: float | None = Field(default=None, description="Ping round-trip latency in milliseconds.")


class CollectorHealthSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_sources: int = Field(ge=0)
    active_sources: int = Field(ge=0)
    healthy_sources: int = Field(ge=0)
    degraded_sources: int = Field(ge=0)
    down_sources: int = Field(ge=0)


class AlertPipelineSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    pending_count: int = Field(ge=0)
    processing_count: int = Field(ge=0)
    retry_wait_count: int = Field(ge=0)
    dead_letter_count: int = Field(ge=0)
    sent_24h_count: int = Field(ge=0)
    stale_locks_count: int = Field(default=0, ge=0)


class SystemStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["healthy", "degraded", "unhealthy"] = Field(
        description="Unified 3-tier health status."
    )
    timestamp: str = Field(description="ISO 8601 UTC timestamp of evaluation.")
    database: DatabaseHealthStatus
    collectors: CollectorHealthSummary
    alert_pipeline: AlertPipelineSummary


class HealthProbeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["alive"] = "alive"
    timestamp: str


class ReadyProbeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["ready"] = "ready"
    database: str = "connected"
    timestamp: str


class TelemetrySignalItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    category: str
    value_text: str
    delta_text: str | None = None
    status: Literal["normal", "caution", "high", "unavailable"]
    source_name: str
    detail: str
    numeric_value: float | None = None
    evidence: dict[str, Any] | None = Field(
        default=None,
        description='"근거 보기" payload: source_name, source_url, observed_at, facts[], records[] (T28 Step 2-B).',
    )


class CountryCountItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    country: str
    count: int = Field(ge=0)


class TankerCountryCountItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    country: str
    flag_code: str = "OTHER"
    count: int = Field(ge=0)


class ShipTypeCountItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    ship_type: str
    count: int = Field(ge=0)


class MilitaryAircraftTelemetryItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    hex: str
    callsign: str
    aircraft_type: str
    description: str
    registration: str | None = None
    altitude_ft: int | None = None
    on_ground: bool = False
    speed_kts: float | None = None
    track_deg: float | None = None
    nac_p: int | None = None
    lat: float
    lon: float


class VesselGridTelemetryItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    grid_id: str
    ais_count: int = Field(ge=0)
    lat: float
    lon: float
    bounds: list[float] = Field(default_factory=list)


class VesselLiveItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    mmsi: str
    flag_country: str
    flag_code: str = "OTHER"
    ship_name: str | None = None
    ship_type: str | None = None
    lat: float
    lon: float
    sog_kts: float | None = None
    cog_deg: float | None = None
    is_chinese: bool = False


class GfwHotspotItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    lat: float
    lon: float
    flag: str
    flag_country: str
    vessel_count: int = Field(ge=0)
    fishing_hours: float | None = None
    sar_detections: int | None = None
    kind: str = "fishing_effort"
    bounds: list[float] = Field(default_factory=list)


class GfwDailySeriesItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: str
    chn_fishing_hours: float | None = None
    chn_cell_count: int | None = None
    sar_dark_detections: int | None = None
    presence_hours: float | None = None
    presence_cell_count: int | None = None


class VesselTelemetrySummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    coastal_ais_count: int | None = None
    warship_carrier_note: str
    coastal_note: str
    record_time: str | None = None
    vessel_grids: list[VesselGridTelemetryItem] = Field(default_factory=list)
    aisstream_configured: bool = False
    aisstream_area: str = "korea"
    aisstream_sample_count: int = 0
    tanker_count: int = 0
    korea_tanker_count: int = 0
    warship_count: int = 0
    tanker_flag_breakdown: list[TankerCountryCountItem] = Field(default_factory=list)
    flag_breakdown: list[CountryCountItem] = Field(default_factory=list)
    ship_type_breakdown: list[ShipTypeCountItem] = Field(default_factory=list)
    live_vessels: list[VesselLiveItem] = Field(default_factory=list)
    aisstream_note: str | None = None
    gfw_configured: bool = False
    gfw_presence_mode: str = "korea_fishing_sar"
    gfw_window_label: str = "최근 7일"
    gfw_latest_date: str | None = None
    gfw_latest_sar_date: str | None = None
    gfw_lag_days: int | None = None
    gfw_chn_cell_count: int = 0
    gfw_chn_fishing_hours: float = 0.0
    gfw_chn_peak_vessels: int = 0
    gfw_sar_dark_detections: int = 0
    gfw_sar_total_detections: int = 0
    gfw_flag_breakdown: list[CountryCountItem] = Field(default_factory=list)
    gfw_hotspots: list[GfwHotspotItem] = Field(default_factory=list)
    gfw_1d_chn_cell_count: int = 0
    gfw_1d_chn_fishing_hours: float = 0.0
    gfw_1d_chn_peak_vessels: int = 0
    gfw_1d_sar_dark_detections: int = 0
    gfw_1d_sar_total_detections: int = 0
    gfw_1d_flag_breakdown: list[CountryCountItem] = Field(default_factory=list)
    gfw_1d_hotspots: list[GfwHotspotItem] = Field(default_factory=list)
    gfw_presence_cell_count: int = 0
    gfw_presence_hours: float = 0.0
    gfw_presence_flag_breakdown: list[CountryCountItem] = Field(default_factory=list)
    gfw_presence_hotspots: list[GfwHotspotItem] = Field(default_factory=list)
    gfw_presence_1d_cell_count: int = 0
    gfw_presence_1d_hours: float = 0.0
    gfw_presence_1d_flag_breakdown: list[CountryCountItem] = Field(default_factory=list)
    gfw_presence_1d_hotspots: list[GfwHotspotItem] = Field(default_factory=list)
    gfw_daily_series: list[GfwDailySeriesItem] = Field(default_factory=list)
    gfw_note: str | None = None


class OceanTelemetrySummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    station_name: str | None = None
    obs_code: str = "DT_0001"
    tide_level_cm: float | None = None
    water_temp_c: float | None = None
    wind_speed_mps: float | None = None
    record_time: str | None = None
    summary_text: str
    attribution: str = "KODIS OPEN-API"


class SeismicEventTelemetryItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str
    place: str
    mag: float
    depth_km: float | None = None
    lat: float
    lon: float
    time_utc: str | None = None
    time_iso: str | None = None
    in_korea: bool = False
    tsunami: bool = False
    url: str | None = None


class FaaEventItem(BaseModel):
    """One FAA NAS Status event (US airports only). Routine closures are flagged and never raise the warning colour."""

    model_config = ConfigDict(frozen=True)

    type: Literal["closure", "ground_stop"]
    airport_id: str = ""
    airport_name: str = ""
    routine: bool = False
    kind_label: str = ""
    start_kst: str | None = None
    end_kst: str | None = None
    notam_text: str = ""


class KoreaTelemetryDetailResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    scope: str = "korea_impact"
    bbox: dict[str, float] = Field(default_factory=dict)
    civilian_total: int | None = None
    civilian_top_countries: list[CountryCountItem] = Field(default_factory=list)
    faa_ground_stops: int = 0
    faa_closures: int = 0
    faa_routine_closures: int = 0
    faa_delays: int = 0
    faa_events_summary: list[str] = Field(default_factory=list)
    faa_events: list[FaaEventItem] = Field(default_factory=list)
    military_global_total: int | None = None
    military_korea_count: int = 0
    military_region_counts: list[CountryCountItem] = Field(default_factory=list)
    military_aircraft: list[MilitaryAircraftTelemetryItem] = Field(default_factory=list)
    gps_low_nacp_count: int = 0
    gps_checked_count: int = 0
    vessels: VesselTelemetrySummary
    ocean_observation: OceanTelemetrySummary | None = None
    earthquakes: list[SeismicEventTelemetryItem] = Field(default_factory=list)


class LiveTelemetrySignalsResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    overall_level: Literal["normal", "caution", "high"]
    elevated_count: int = Field(ge=0)
    signals: list[TelemetrySignalItemResponse] = Field(default_factory=list)
    korea_telemetry: KoreaTelemetryDetailResponse | None = None
    updated_at: str
    cached: bool = False


class TelemetryTimeseriesPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    timestamp: str
    label: str
    military_count: float | None = None
    civilian_count: float | None = None
    gps_low_nacp_count: int = 0
    coastal_ais_count: float | None = None
    aisstream_sample_count: float | None = None
    tanker_count: int = 0
    korea_tanker_count: int = 0
    warship_count: int = 0
    gfw_chn_fishing_hours: float | None = None
    gfw_sar_dark_detections: int | None = None
    gfw_presence_cells: float | None = None
    earthquake_count: int = 0
    space_weather_kp: float | None = None
    brent_crude: float | None = None
    usd_krw: float | None = None
    kospi: float | None = None


class TelemetryGfwSeriesPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: str
    label: str
    chn_fishing_hours: float | None = None
    chn_cell_count: int | None = None
    sar_dark_detections: int | None = None
    presence_hours: float | None = None
    presence_cell_count: int | None = None


class TelemetryMarketSeriesPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: str
    label: str
    brent_crude: float | None = None
    lng_ng: float | None = None
    heating_oil: float | None = None
    usd_krw: float | None = None
    kospi: float | None = None
    dxy: float | None = None
    eur_usd: float | None = None
    usd_jpy: float | None = None
    usd_cny: float | None = None
    gbp_usd: float | None = None
    usd_rub: float | None = None
    usd_chf: float | None = None
    usd_cad: float | None = None
    aud_usd: float | None = None


class TelemetryMetricSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    current: float | None = None
    baseline_avg: float | None = None
    min_val: float | None = None
    max_val: float | None = None
    delta_pct: float | None = None
    z_score: float | None = None
    anomaly_level: Literal["normal", "elevated", "spike"] = "normal"
    sample_count: int = 0


class TelemetryTimeseriesResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    scope: str
    window: Literal["24h", "48h", "7d", "30d"]
    sample_count: int = 0
    bucket_minutes: int = 30
    points: list[TelemetryTimeseriesPoint] = Field(default_factory=list)
    gfw_series: list[TelemetryGfwSeriesPoint] = Field(default_factory=list)
    market_series: list[TelemetryMarketSeriesPoint] = Field(default_factory=list)
    summaries: dict[str, TelemetryMetricSummary] = Field(default_factory=dict)
    updated_at: str
