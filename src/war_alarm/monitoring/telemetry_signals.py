"""Live zero-cost quantitative OSINT telemetry signals (market, aviation, seismic, space weather)."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import socket
import ssl
import struct
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from war_alarm.analysis.evidence import build_evidence
from war_alarm.config import Settings, get_settings
from war_alarm.domain.keys import utc_now

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_TTL_SEC = 180.0
_OPENSKY_GLOBAL_CACHE_TTL_SEC = 300.0
_GFW_CACHE_TTL_SEC = 1800.0
_CACHE_LOCK = threading.Lock()
_SIGNAL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MARKET_HISTORY_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_OPENSKY_GLOBAL_CACHE: tuple[float, tuple[int, list[dict[str, Any]]]] | None = None
_GFW_CACHE: tuple[float, dict[str, Any]] | None = None
_GFW_GLOBAL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_KOREA_LAT_MIN = 32.0
_KOREA_LAT_MAX = 43.0
_KOREA_LON_MIN = 123.0
_KOREA_LON_MAX = 133.0

_NOAA_K_INDEX_RE = re.compile(r"(?:K-index\s+of\s+|ALTK0?|WARK0?)([0-9])", re.IGNORECASE)
_NOAA_R_SCALE_RE = re.compile(r"\bR([1-5])\s*(?:Minor|Moderate|Strong|Severe|Extreme)?", re.IGNORECASE)

_LEVEL_RANK = {"unavailable": 0, "normal": 1, "caution": 2, "high": 3}


def clear_telemetry_signal_cache() -> None:
    """Clear in-memory telemetry cache (primarily for deterministic testing)."""
    global _GFW_CACHE, _OPENSKY_GLOBAL_CACHE
    with _CACHE_LOCK:
        _SIGNAL_CACHE.clear()
        _MARKET_HISTORY_CACHE.clear()
        _OPENSKY_GLOBAL_CACHE = None
        _GFW_CACHE = None
        _GFW_GLOBAL_CACHE.clear()


def _unavailable_signal(
    *,
    key: str,
    label: str,
    category: str,
    source_name: str,
    detail: str = "실시간 피드 응답 대기 또는 일시 지연",
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "category": category,
        "value_text": "수신 대기",
        "delta_text": None,
        "status": "unavailable",
        "source_name": source_name,
        "detail": detail,
    }


def _extract_yahoo_latest_and_prev_close(payload: dict[str, Any]) -> tuple[float | None, float | None]:
    chart = payload.get("chart") if isinstance(payload, dict) else None
    results = chart.get("result") if isinstance(chart, dict) else None
    if not isinstance(results, list) or not results:
        return None, None
    first = results[0] if isinstance(results[0], dict) else {}
    meta = first.get("meta") if isinstance(first.get("meta"), dict) else {}
    raw_price = meta.get("regularMarketPrice")
    price = float(raw_price) if isinstance(raw_price, (int, float)) else None

    closes: list[float] = []
    indicators = first.get("indicators") if isinstance(first.get("indicators"), dict) else {}
    quote_list = indicators.get("quote") if isinstance(indicators.get("quote"), list) else []
    if quote_list and isinstance(quote_list[0], dict):
        for val in quote_list[0].get("close") or []:
            if isinstance(val, (int, float)):
                closes.append(float(val))

    if price is None and closes:
        price = closes[-1]

    prev_close: float | None = None
    if len(closes) >= 2:
        prev_close = closes[-2]
    elif isinstance(meta.get("previousClose"), (int, float)):
        prev_close = float(meta["previousClose"])
    elif isinstance(meta.get("chartPreviousClose"), (int, float)):
        prev_close = float(meta["chartPreviousClose"])

    return price, prev_close


def _yahoo_market_z(payload: dict[str, Any]) -> dict[str, Any] | None:
    """z-score of the latest daily % change from the SAME 1-month daily response (no extra request)."""
    from war_alarm.analysis.tension_index import market_z_score

    try:
        first = payload["chart"]["result"][0]
        stamps = first.get("timestamp") or []
        closes = first["indicators"]["quote"][0].get("close") or []
    except (KeyError, IndexError, TypeError):
        return None
    series: list[tuple[str, float]] = []
    for ts_raw, close_raw in zip(stamps, closes, strict=False):
        if isinstance(ts_raw, (int, float)) and isinstance(close_raw, (int, float)):
            series.append((datetime.fromtimestamp(float(ts_raw), tz=timezone.utc).strftime("%Y-%m-%d"), float(close_raw)))
    return market_z_score(series)


def _fetch_yahoo_market_signal(
    client: httpx.Client,
    *,
    key: str,
    symbol: str,
    label: str,
    category: str,
    value_fmt: str,
    caution_pct: float,
    high_pct: float,
    direction: str,  # "up" | "down" | "abs"
    source_name: str = "Yahoo Finance",
) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1mo&interval=1d"
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
        price, prev_close = _extract_yahoo_latest_and_prev_close(payload)
        if price is None:
            return _unavailable_signal(
                key=key, label=label, category=category, source_name=source_name
            )
        pct_change = (
            ((price - prev_close) / prev_close) * 100.0
            if prev_close and prev_close > 0
            else 0.0
        )
        signal_status = "normal"
        if direction == "up":
            if pct_change >= high_pct:
                signal_status = "high"
            elif pct_change >= caution_pct:
                signal_status = "caution"
        elif direction == "down":
            if pct_change <= -abs(high_pct):
                signal_status = "high"
            elif pct_change <= -abs(caution_pct):
                signal_status = "caution"
        else:
            if abs(pct_change) >= high_pct:
                signal_status = "high"
            elif abs(pct_change) >= caution_pct:
                signal_status = "caution"

        sign = "+" if pct_change > 0 else ""
        z_info = _yahoo_market_z(payload)
        facts = [
            ("심볼", symbol),
            ("최신", value_fmt.format(price)),
            ("전일 종가", value_fmt.format(prev_close) if prev_close else "없음"),
            ("전일 대비", f"{sign}{pct_change:.2f}%"),
        ]
        if z_info is not None:
            facts.append(("z-score", f"{z_info['z']:+.2f} (직전 {z_info['n']}일 일간 변동 σ {z_info['std']:.2f}%)"))
        else:
            facts.append(("z-score", "30일 기준선 수집 중"))
        facts.append(("판정", f"주의 ≥ {caution_pct}% · 경계 ≥ {high_pct}% ({'상승' if direction == 'up' else ('하락' if direction == 'down' else '절대값')} 방향)"))
        return {
            "key": key,
            "label": label,
            "category": category,
            "value_text": value_fmt.format(price),
            "delta_text": f"전일 대비 {sign}{pct_change:.2f}%",
            "status": signal_status,
            "source_name": source_name,
            "detail": f"직전 종가 {value_fmt.format(prev_close)}" if prev_close else "최근 거래 기준",
            "numeric_value": round(price, 4),
            "evidence": build_evidence(
                source_name=source_name,
                source_url=f"https://finance.yahoo.com/quote/{symbol}",
                observed_at=utc_now(),
                facts=facts,
                records=[{"title": f"{label} {symbol}", "detail": "Yahoo Finance 시세 페이지", "url": f"https://finance.yahoo.com/quote/{symbol}"}],
            ),
        }
    except Exception as exc:
        logger.debug("Telemetry Yahoo fetch failed for %s: %s", symbol, exc)
        return _unavailable_signal(
            key=key, label=label, category=category, source_name=source_name
        )


def fetch_market_history_30d(
    *,
    settings: Settings | None = None,
    transport: httpx.BaseTransport | None = None,
    use_cache: bool = True,
    window: str = "30d",
) -> dict[str, dict[str, float]]:
    """Fetch 30-day daily (or 24h/48h hourly) closing prices for Brent, KOSPI, KRW, and global FX."""
    from concurrent.futures import ThreadPoolExecutor

    cfg = settings or get_settings()
    if cfg.environment == "testing" and transport is None:
        return {}
    is_hourly = window in ("24h", "48h")
    cache_key = "market_1h" if is_hourly else "market_30d"
    cache_ttl = 300.0 if is_hourly else _GFW_CACHE_TTL_SEC
    now_m = time.monotonic()
    if use_cache and transport is None:
        with _CACHE_LOCK:
            cached = _MARKET_HISTORY_CACHE.get(cache_key)
            if cached is not None and (now_m - cached[0]) < cache_ttl:
                return {str(row["date"]): dict(row["values"]) for row in cached[1]}

    symbols = (
        ("brent_crude", "BZ=F", 2),
        ("lng_ng", "NG=F", 3),
        ("heating_oil", "HO=F", 3),
        ("usd_krw", "KRW=X", 2),
        ("kospi", "^KS11", 2),
        ("dxy", "DX-Y.NYB", 2),
        ("eur_usd", "EURUSD=X", 4),
        ("usd_jpy", "JPY=X", 2),
        ("usd_cny", "CNY=X", 4),
        ("gbp_usd", "GBPUSD=X", 4),
        ("usd_rub", "RUB=X", 2),
        ("usd_chf", "CHF=X", 4),
        ("usd_cad", "CAD=X", 4),
        ("aud_usd", "AUDUSD=X", 4),
    )
    by_date: dict[str, dict[str, float]] = {}
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(connect=3.0, read=6.0, write=3.0, pool=3.0),
        "headers": {"User-Agent": "WAR-ALARM-Telemetry/1.0 (+https://github.com/leeon3345/warAlarm)"},
        "follow_redirects": False,
        "trust_env": True,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    query_params = "range=5d&interval=1h" if is_hourly else "range=1mo&interval=1d"
    kst_tz = timezone(timedelta(hours=9))

    def _fetch_one(spec: tuple[str, str, int]) -> list[tuple[str, str, float]]:
        metric_key, symbol, decimals = spec
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query_params}"
        try:
            with httpx.Client(**client_kwargs) as client:
                resp = client.get(url)
                resp.raise_for_status()
                payload = resp.json()
        except Exception as exc:
            logger.debug("Telemetry Yahoo history fetch skipped (%s, %s): %s", symbol, window, exc)
            return []
        chart = payload.get("chart") if isinstance(payload, dict) else None
        results = chart.get("result") if isinstance(chart, dict) else None
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            return []
        first = results[0]
        timestamps = first.get("timestamp") or []
        indicators = first.get("indicators") if isinstance(first.get("indicators"), dict) else {}
        quote_list = indicators.get("quote") if isinstance(indicators.get("quote"), list) else []
        closes = quote_list[0].get("close") if quote_list and isinstance(quote_list[0], dict) else []
        if not isinstance(timestamps, list) or not isinstance(closes, list):
            return []
        pts: list[tuple[str, str, float]] = []
        for ts_raw, close_raw in zip(timestamps, closes, strict=False):
            if not isinstance(ts_raw, (int, float)) or not isinstance(close_raw, (int, float)):
                continue
            if is_hourly:
                hour_epoch = int(float(ts_raw) // 3600) * 3600
                d_str = datetime.fromtimestamp(hour_epoch, tz=timezone.utc).astimezone(kst_tz).strftime("%Y-%m-%d %H:00")
            else:
                d_str = datetime.fromtimestamp(float(ts_raw), tz=timezone.utc).strftime("%Y-%m-%d")
            pts.append((d_str, metric_key, round(float(close_raw), decimals)))
        return pts

    try:
        if transport is not None:
            for spec in symbols:
                for d_str, metric_key, val in _fetch_one(spec):
                    by_date.setdefault(d_str, {})[metric_key] = val
        else:
            with ThreadPoolExecutor(max_workers=6) as pool:
                for rows in pool.map(_fetch_one, symbols):
                    for d_str, metric_key, val in rows:
                        by_date.setdefault(d_str, {})[metric_key] = val
    except Exception as exc:
        logger.debug("Telemetry market history fetch failed (%s): %s", window, exc)

    if by_date:
        sorted_keys = sorted(by_date.keys())
        metric_keys = [spec[0] for spec in symbols]
        last_seen: dict[str, float] = {}
        for k in sorted_keys:
            row = by_date[k]
            for mk in metric_keys:
                if mk in row and row[mk] is not None:
                    last_seen[mk] = row[mk]
                elif mk in last_seen:
                    row[mk] = last_seen[mk]
        first_seen: dict[str, float] = {}
        for k in reversed(sorted_keys):
            row = by_date[k]
            for mk in metric_keys:
                if mk in row and row[mk] is not None:
                    first_seen[mk] = row[mk]
                elif mk in first_seen:
                    row[mk] = first_seen[mk]

    if use_cache and transport is None and by_date:
        rows = [{"date": d, "values": by_date[d]} for d in sorted(by_date)]
        with _CACHE_LOCK:
            _MARKET_HISTORY_CACHE[cache_key] = (now_m, rows)
    return by_date


FAA_NAS_STATUS_URL = "https://nasstatus.faa.gov"
_KST = timezone(timedelta(hours=9))
# NOTAM text patterns for *routine* (scheduled, everyday) airport closures. Only positive evidence marks a closure routine;
# an unknown / empty text stays "unscheduled" so a real closure is never silently greyed out.
_FAA_CLSD_EXC_RE = re.compile(r"\bCLSD\s+EXC\b", re.IGNORECASE)  # "AD AP CLSD EXC HEL" - closed except helicopters
_FAA_CLSD_DLY_RE = re.compile(r"\bCLSD\s+DLY\s+\d{4}\s*-\s*\d{4}\b", re.IGNORECASE)  # "CLSD DLY 0730-1415"
_FAA_NIGHT_MAX_HOURS = 12.0  # a local-night closure shorter than this is the usual night curfew
_FAA_NIGHT_START_HOUR = 20  # local 20:00 ...
_FAA_NIGHT_END_HOUR = 10  # ... to 10:00 next day (both ends of the closure must fall inside)


def _parse_faa_time(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _to_kst_text(dt: datetime | None) -> str | None:
    return dt.astimezone(_KST).strftime("%m-%d %H:%M KST") if dt is not None else None


def _local_hour_by_longitude(dt: datetime, lon: float) -> int:
    """Approximate local clock hour from longitude (15 deg per hour, no DST) - enough to tell night from day."""
    return int((dt.astimezone(timezone.utc) + timedelta(hours=round(lon / 15.0))).hour)


def classify_faa_closure(closure: dict[str, Any], *, longitude: float | None = None) -> dict[str, Any]:
    """Classify one FAA ``airportClosure`` object as a routine (everyday) or unscheduled closure.

    Routine when the NOTAM text says ``CLSD EXC ...`` (closed except helicopters / life-flight), ``CLSD DLY hhmm-hhmm``
    (daily recurring), or - with a known longitude - the closure lasts under 12 h and sits inside the local night.
    """
    text = str(closure.get("simpleText") or closure.get("text") or "").strip()
    start = _parse_faa_time(closure.get("startTime"))
    end = _parse_faa_time(closure.get("endTime"))
    reason = "unscheduled"
    if text:
        if _FAA_CLSD_DLY_RE.search(text):
            reason = "daily"
        elif _FAA_CLSD_EXC_RE.search(text):
            reason = "except"
    if reason == "unscheduled" and start is not None and end is not None and longitude is not None and end > start:
        hours = (end - start).total_seconds() / 3600.0
        if hours < _FAA_NIGHT_MAX_HOURS:
            sh, eh = _local_hour_by_longitude(start, longitude), _local_hour_by_longitude(end, longitude)

            def _night(h: int) -> bool:
                return h >= _FAA_NIGHT_START_HOUR or h < _FAA_NIGHT_END_HOUR

            if _night(sh) and _night(eh):
                reason = "night"
    labels = {
        "daily": "정기 폐쇄(매일 반복 NOTAM)",
        "except": "정기 폐쇄(헬기 등 예외 운항 허용)",
        "night": "정기 폐쇄(현지 야간 12시간 미만)",
        "unscheduled": "비정기 폐쇄",
    }
    return {
        "routine": reason != "unscheduled",
        "routine_reason": reason,
        "kind_label": labels[reason],
        "notam_text": text,
        "notam_number": closure.get("notamNumber"),
        "start_kst": _to_kst_text(start),
        "end_kst": _to_kst_text(end),
    }


def _fetch_faa_nas_events(client: httpx.Client) -> dict[str, Any]:
    """Fetch live US FAA National Airspace System ground stops, closures, and delays (US airports only).

    ``closures`` counts only non-routine closures; everyday NOTAM closures (night curfews, "CLSD EXC HEL", "CLSD DLY")
    are counted separately in ``routine_closures`` so they never raise the warning colour. ``events`` keeps the
    airport name, KST times and the NOTAM text for the "근거 보기" drill-down.
    """
    url = "https://nasstatus.faa.gov/api/airport-events"
    empty: dict[str, Any] = {
        "ok": False,
        "ground_stops": 0,
        "closures": 0,
        "routine_closures": 0,
        "delays": 0,
        "events_summary": [],
        "events": [],
    }
    try:
        resp = client.get(url, timeout=httpx.Timeout(connect=3.0, read=6.0, write=3.0, pool=3.0))
        resp.raise_for_status()
        items = resp.json()
        if not isinstance(items, list):
            return dict(empty)
        ground_stops = 0
        closures = 0
        routine_closures = 0
        delays = 0
        summaries: list[str] = []
        events: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            code = str(item.get("airportId") or "").strip()
            name = str(item.get("airportLongName") or "").strip()
            try:
                lon = float(item["longitude"]) if item.get("longitude") not in (None, "") else None
            except (TypeError, ValueError):
                lon = None
            gs = item.get("groundStop")
            cl = item.get("airportClosure")
            gd = item.get("groundDelay")
            ad = item.get("arrivalDelay")
            dd = item.get("departureDelay")
            if isinstance(cl, dict) and cl:
                info = classify_faa_closure(cl, longitude=lon)
                if info["routine"]:
                    routine_closures += 1
                else:
                    closures += 1
                    reason = str(cl.get("reason") or info["notam_text"] or "폐쇄").strip().replace("\r", " ")
                    if code:
                        summaries.append(f"{code}: 공항 폐쇄 ({reason[:28]})")
                events.append(
                    {
                        "type": "closure",
                        "airport_id": code,
                        "airport_name": name,
                        "routine": info["routine"],
                        "kind_label": info["kind_label"],
                        "start_kst": info["start_kst"],
                        "end_kst": info["end_kst"],
                        "notam_text": info["notam_text"][:300].replace("\r", " "),
                    }
                )
            if isinstance(gs, dict) and gs:
                ground_stops += 1
                reason = str(gs.get("reason") or gs.get("simpleText") or "Ground Stop").strip().replace("\r", " ")
                if code:
                    summaries.append(f"{code}: 이륙 중단 ({reason[:28]})")
                events.append(
                    {
                        "type": "ground_stop",
                        "airport_id": code,
                        "airport_name": name,
                        "routine": False,
                        "kind_label": "이륙 중단(Ground Stop)",
                        "start_kst": _to_kst_text(_parse_faa_time(gs.get("startTime"))),
                        "end_kst": _to_kst_text(_parse_faa_time(gs.get("endTime"))),
                        "notam_text": reason[:300],
                    }
                )
            if any(isinstance(d, dict) and d for d in (gd, ad, dd)):
                delays += 1
                if code and len(summaries) < 6:
                    d_obj = gd if isinstance(gd, dict) and gd else (ad if isinstance(ad, dict) and ad else dd)
                    reason = str((d_obj or {}).get("reason") or "지연").strip()
                    summaries.append(f"{code}: 운항 지연 ({reason[:24]})")
        return {
            "ok": True,
            "ground_stops": ground_stops,
            "closures": closures,
            "routine_closures": routine_closures,
            "delays": delays,
            "events_summary": summaries[:6],
            "events": events[:20],
        }
    except Exception as exc:
        logger.debug("Telemetry FAA NAS fetch failed: %s", exc)
        return dict(empty)


def _fetch_opensky_airspace_signal(
    client: httpx.Client,
    *,
    scope: str = "korea_impact",
    use_cache: bool = True,
) -> tuple[dict[str, Any], int | None, list[dict[str, Any]], dict[str, Any]]:
    global _OPENSKY_GLOBAL_CACHE
    is_global = (scope or "korea_impact").strip().lower() in ("global", "all")

    if is_global:
        faa_info = _fetch_faa_nas_events(client)
        count: int | None = None
        top_countries_list: list[dict[str, Any]] = []
        now_mono = time.monotonic()

        if use_cache:
            with _CACHE_LOCK:
                if _OPENSKY_GLOBAL_CACHE is not None and (now_mono - _OPENSKY_GLOBAL_CACHE[0]) < _OPENSKY_GLOBAL_CACHE_TTL_SEC:
                    count, top_countries_list = _OPENSKY_GLOBAL_CACHE[1]

        if count is None:
            try:
                resp = client.get(
                    "https://opensky-network.org/api/states/all",
                    timeout=httpx.Timeout(connect=4.0, read=12.0, write=4.0, pool=4.0),
                )
                resp.raise_for_status()
                payload = resp.json()
                states = payload.get("states") if isinstance(payload, dict) else None
                if isinstance(states, list):
                    count = len(states)
                    countries: dict[str, int] = {}
                    for st in states:
                        if isinstance(st, list) and len(st) > 2 and isinstance(st[2], str):
                            c = st[2].strip() or "Unknown"
                            countries[c] = countries.get(c, 0) + 1
                    ranked = sorted(countries.items(), key=lambda x: -x[1])
                    top_countries_list = [{"country": k, "count": v} for k, v in ranked[:5]]
                    if use_cache:
                        with _CACHE_LOCK:
                            _OPENSKY_GLOBAL_CACHE = (time.monotonic(), (count, top_countries_list))
            except Exception as exc:
                logger.debug("Telemetry OpenSky global fetch failed: %s", exc)

        gs = int(faa_info.get("ground_stops") or 0)
        cl = int(faa_info.get("closures") or 0)
        routine_cl = int(faa_info.get("routine_closures") or 0)
        dl = int(faa_info.get("delays") or 0)
        faa_ok = bool(faa_info.get("ok"))

        if count is None and not faa_ok:
            return (
                _unavailable_signal(
                    key="korea_airspace_adsb",
                    label="글로벌 항공 · 공항 통제",
                    category="항공·물리",
                    source_name="OpenSky · FAA NAS(미국 공항만)",
                ),
                None,
                [],
                faa_info,
            )

        # Warning colour only for ground stops and NON-routine closures (T28 2-B): everyday night/helicopter-only NOTAMs
        # are counted separately and never raise the status.
        if cl >= 3 or gs >= 3 or (count is not None and count < 1500):
            signal_status = "high"
        elif cl >= 1 or gs >= 1 or (count is not None and count < 2800):
            signal_status = "caution"
        else:
            signal_status = "normal"

        val_text = f"{count:,}대" if count is not None else (f"FAA 중단 {gs}·폐쇄 {cl}" if (gs or cl) else "FAA 정상")
        # Keep the historical substring "FAA 중단 .. · 폐쇄 .. · 지연 .." intact for existing consumers.
        delta_text = (
            f"FAA 중단 {gs} · 폐쇄 {cl} · 지연 {dl} · 정기 폐쇄 {routine_cl} (미국 공항만)"
            if faa_ok
            else "전세계 실시간 공역"
        )
        top_str = ", ".join(f"{c['country']} {c['count']:,}" for c in top_countries_list[:3])
        if gs > 0 or cl > 0:
            detail = " / ".join(faa_info.get("events_summary") or []) or f"미 공항 Ground Stop {gs} · 폐쇄 {cl}"
        elif count is not None and count < 2800:
            detail = f"전세계 운항기 수 평시 대비 저조 ({count:,}대)"
        elif routine_cl > 0:
            detail = f"미 FAA 정기 폐쇄(일상) {routine_cl}건은 경고에서 제외 · 전세계 실시간 공역 모니터링"
        elif top_str:
            detail = f"전세계 실시간 공역 ({top_str})"
        else:
            detail = "미 FAA 공항 정상 · 전세계 실시간 공역 모니터링"

        faa_records = [
            {
                "title": f"{e.get('airport_id') or '?'} {e.get('airport_name') or ''} — {e.get('kind_label') or ''}".strip(),
                "detail": " · ".join(
                    x
                    for x in (
                        f"{e.get('start_kst')} ~ {e.get('end_kst')}" if e.get("start_kst") or e.get("end_kst") else "",
                        str(e.get("notam_text") or ""),
                    )
                    if x
                ),
                "url": FAA_NAS_STATUS_URL,
            }
            for e in (faa_info.get("events") or [])
        ]
        evidence = build_evidence(
            source_name="미국 FAA NAS Status(미국 공항만) · OpenSky Network",
            source_url=FAA_NAS_STATUS_URL,
            observed_at=utc_now(),
            facts=[
                ("범위", "미국 공항만 — 한반도 안보와 무관한 참고 신호이며 긴장도 지수 입력에서 제외"),
                ("Ground Stop", f"{gs}건"),
                ("비정기 폐쇄", f"{cl}건"),
                ("정기 폐쇄(일상)", f"{routine_cl}건 — 회색, 경고 제외"),
                ("운항 지연", f"{dl}건"),
                ("OpenSky 전세계 항공기", f"{count:,}대" if count is not None else "수신 대기"),
            ],
            records=faa_records,
        )

        return (
            {
                "key": "korea_airspace_adsb",
                "label": "글로벌 항공 · 공항 통제",
                "category": "항공·물리",
                "value_text": val_text,
                "delta_text": delta_text,
                "status": signal_status,
                "source_name": "OpenSky · FAA(미국 공항만)",
                "detail": detail,
                "evidence": evidence,
            },
            count,
            top_countries_list,
            faa_info,
        )

    empty_faa = {"ok": False, "ground_stops": 0, "closures": 0, "routine_closures": 0, "delays": 0, "events_summary": [], "events": []}
    url = (
        f"https://opensky-network.org/api/states/all"
        f"?lamin={_KOREA_LAT_MIN}&lomin={_KOREA_LON_MIN}"
        f"&lamax={_KOREA_LAT_MAX}&lomax={_KOREA_LON_MAX}"
    )
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
        states = payload.get("states") if isinstance(payload, dict) else None
        if not isinstance(states, list):
            return (
                _unavailable_signal(
                    key="korea_airspace_adsb",
                    label="한반도 상공 ADS-B 항공기",
                    category="항공·물리",
                    source_name="OpenSky Network",
                ),
                None,
                [],
                empty_faa,
            )
        count = len(states)
        countries: dict[str, int] = {}
        for st in states:
            if isinstance(st, list) and len(st) > 2 and isinstance(st[2], str):
                c = st[2].strip() or "Unknown"
                countries[c] = countries.get(c, 0) + 1
        ranked = sorted(countries.items(), key=lambda x: -x[1])
        top_countries_list = [{"country": k, "count": v} for k, v in ranked[:5]]
        top_countries = ", ".join(f"{k} {v}" for k, v in ranked[:3])
        signal_status = "caution" if count < 5 else "normal"
        detail = (
            f"실시간 공역 통과 ({top_countries})"
            if top_countries
            else "한반도 FIR(33~43N) ADS-B 수신"
        )
        if count < 5:
            detail = "탐지 항공기 수 급감(<5대) — 야간 시간대 또는 공역 통제 가능성"
        return (
            {
                "key": "korea_airspace_adsb",
                "label": "한반도 상공 ADS-B 항공기",
                "category": "항공·물리",
                "value_text": f"{count}대",
                "delta_text": "실시간 레이더" if count >= 5 else "운항 밀도 급감",
                "status": signal_status,
                "source_name": "OpenSky Network",
                "detail": detail,
            },
            count,
            top_countries_list,
            empty_faa,
        )
    except Exception as exc:
        logger.debug("Telemetry OpenSky fetch failed: %s", exc)
        return (
            _unavailable_signal(
                key="korea_airspace_adsb",
                label="한반도 상공 ADS-B 항공기",
                category="항공·물리",
                source_name="OpenSky Network",
            ),
            None,
            [],
            empty_faa,
        )


def _classify_global_theater(lat: float, lon: float) -> str:
    if 34.0 <= lat <= 72.0 and -12.0 <= lon <= 45.0:
        return "유럽·흑해"
    if 12.0 <= lat <= 40.0 and 32.0 <= lon <= 65.0:
        return "중동·홍해"
    if 5.0 <= lat <= 55.0 and 100.0 <= lon <= 160.0:
        return "인도·태평양"
    if 15.0 <= lat <= 72.0 and -170.0 <= lon <= -50.0:
        return "북미"
    return "기타 해역·대양"


def _fetch_korea_military_adsb_signal(
    client: httpx.Client,
    *,
    scope: str = "korea_impact",
) -> tuple[dict[str, Any], int | None, list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Fetch free unauthenticated military ADS-B transponders (Korea theater or Global)."""
    is_global = (scope or "korea_impact").strip().lower() in ("global", "all")
    endpoints = (
        ("https://opendata.adsb.fi/api/v2/mil", "adsb.fi"),
        ("https://api.adsb.lol/v2/mil", "adsb.lol"),
    )
    payload: dict[str, Any] | None = None
    used_source = "adsb.fi"
    for url, src_name in endpoints:
        try:
            resp = client.get(url)
            resp.raise_for_status()
            candidate = resp.json()
            if isinstance(candidate, dict) and isinstance(candidate.get("ac"), list):
                payload = candidate
                used_source = src_name
                break
        except Exception as exc:
            logger.debug("Telemetry military ADS-B failed (%s): %s", src_name, exc)

    if payload is None:
        return (
            _unavailable_signal(
                key="korea_military_adsb",
                label="글로벌 공개 군용기 ADS-B" if is_global else "한반도 공개 군용기 ADS-B",
                category="군용기·정찰",
                source_name="adsb.fi",
            ),
            None,
            [],
            [],
            0,
            0,
        )

    ac_list = payload.get("ac") or []
    total_global = len(ac_list)
    selected_aircraft: list[dict[str, Any]] = []
    type_counts: dict[str, int] = {}
    region_counts_map: dict[str, int] = {}
    gps_checked_count = 0
    gps_low_nacp_count = 0

    for item in ac_list:
        if not isinstance(item, dict):
            continue
        lat = item.get("lat")
        lon = item.get("lon")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            continue
        lat_f, lon_f = float(lat), float(lon)
        raw_nacp = item.get("nac_p")
        nac_p = int(raw_nacp) if isinstance(raw_nacp, (int, float)) and not isinstance(raw_nacp, bool) else None
        if nac_p is not None:
            gps_checked_count += 1
            if nac_p < 8:
                gps_low_nacp_count += 1

        theater = _classify_global_theater(lat_f, lon_f)
        region_counts_map[theater] = region_counts_map.get(theater, 0) + 1

        in_korea = 31.0 <= lat_f <= 44.0 and 122.0 <= lon_f <= 134.0
        if not is_global and not in_korea:
            continue

        callsign = str(item.get("flight") or item.get("r") or item.get("hex") or "MIL").strip()
        ac_type = str(item.get("t") or "MIL").strip()
        desc = str(item.get("desc") or ac_type).strip()
        reg = str(item.get("r") or "").strip() or None
        raw_alt = item.get("alt_baro")
        on_ground = isinstance(raw_alt, str) and raw_alt.strip().lower() == "ground"
        alt_ft = 0 if on_ground else (int(raw_alt) if isinstance(raw_alt, (int, float)) else None)
        raw_gs = item.get("gs")
        speed_kts = round(float(raw_gs), 1) if isinstance(raw_gs, (int, float)) else None
        raw_track = item.get("track")
        track_deg = round(float(raw_track), 1) if isinstance(raw_track, (int, float)) else None

        type_counts[ac_type] = type_counts.get(ac_type, 0) + 1
        selected_aircraft.append(
            {
                "hex": str(item.get("hex") or ""),
                "callsign": callsign,
                "aircraft_type": ac_type,
                "description": desc,
                "registration": reg,
                "altitude_ft": alt_ft,
                "on_ground": on_ground,
                "speed_kts": speed_kts,
                "track_deg": track_deg,
                "nac_p": nac_p,
                "lat": round(lat_f, 4),
                "lon": round(lon_f, 4),
            }
        )

    region_counts = [
        {"country": k, "count": v}
        for k, v in sorted(region_counts_map.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    ]
    type_summary = ", ".join(
        f"{t} {n}" for t, n in sorted(type_counts.items(), key=lambda x: -x[1])[:3]
    )

    if is_global:
        prioritized = sorted(
            selected_aircraft,
            key=lambda a: (
                0 if (isinstance(a.get("nac_p"), int) and a["nac_p"] < 8) else 1,
                1 if a.get("on_ground") else 0,
                a.get("callsign") or "",
            ),
        )
        display_aircraft = _diversify_geo_items(prioritized, limit=160)
        signal_status = "high" if total_global >= 400 else ("caution" if total_global >= 250 else "normal")
        region_brief = " · ".join(f"{r['country']} {r['count']}" for r in region_counts[:3])
        return (
            {
                "key": "korea_military_adsb",
                "label": "글로벌 공개 군용기 ADS-B",
                "category": "군용기·정찰",
                "value_text": f"{total_global:,}대",
                "delta_text": type_summary or "전세계 트랜스폰더 공개",
                "status": signal_status,
                "source_name": used_source,
                "detail": region_brief or f"GPS 저정밀(NACp<8) {gps_low_nacp_count}대 · 전세계 ADS-B ON",
            },
            total_global,
            display_aircraft,
            region_counts,
            gps_low_nacp_count,
            gps_checked_count,
        )

    korea_count = len(selected_aircraft)
    signal_status = "high" if korea_count >= 12 else ("caution" if korea_count >= 6 else "normal")
    return (
        {
            "key": "korea_military_adsb",
            "label": "한반도 공개 군용기 ADS-B",
            "category": "군용기·정찰",
            "value_text": f"{korea_count}대 (전세계 {total_global}대)",
            "delta_text": type_summary or "트랜스폰더 공개 기준",
            "status": signal_status,
            "source_name": used_source,
            "detail": "ADS-B ON 군용기(전투기 다수 비노출)",
        },
        total_global,
        selected_aircraft,
        region_counts,
        gps_low_nacp_count,
        gps_checked_count,
    )


def _fetch_usgs_seismic_signal(
    client: httpx.Client,
    *,
    scope: str = "korea_impact",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    url = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson"
    is_global_scope = (scope or "korea_impact").strip().lower() in ("global", "all")
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
        features = payload.get("features") if isinstance(payload, dict) else None
        if not isinstance(features, list):
            return (
                _unavailable_signal(
                    key="usgs_seismic",
                    label="실시간 지진 센서 (24h)",
                    category="지질·재난",
                    source_name="USGS GeoJSON",
                ),
                [],
            )

        korea_events: list[dict[str, Any]] = []
        global_major: list[dict[str, Any]] = []
        for idx, feat in enumerate(features):
            if not isinstance(feat, dict):
                continue
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            mag = props.get("mag")
            place = str(props.get("place") or "Unknown")
            if not isinstance(mag, (int, float)):
                continue
            if len(coords) < 2 or not isinstance(coords[0], (int, float)) or not isinstance(coords[1], (int, float)):
                continue
            lon, lat = float(coords[0]), float(coords[1])
            depth_km = round(float(coords[2]), 1) if len(coords) >= 3 and isinstance(coords[2], (int, float)) else None
            mag_f = round(float(mag), 1)
            in_korea = _KOREA_LAT_MIN <= lat <= _KOREA_LAT_MAX and _KOREA_LON_MIN <= lon <= _KOREA_LON_MAX
            raw_ms = props.get("time")
            time_utc: str | None = None
            time_iso: str | None = None
            if isinstance(raw_ms, (int, float)):
                _ev_dt = datetime.fromtimestamp(float(raw_ms) / 1000.0, tz=timezone.utc)
                time_utc = _ev_dt.strftime("%Y-%m-%d %H:%M UTC")
                time_iso = _ev_dt.isoformat().replace("+00:00", "Z")
            raw_url = str(props.get("url") or "").strip()
            safe_url = raw_url if raw_url.startswith("https://") else None
            item = {
                "event_id": str(feat.get("id") or f"usgs-{idx}"),
                "place": place,
                "mag": mag_f,
                "depth_km": depth_km,
                "lat": round(lat, 3),
                "lon": round(lon, 3),
                "time_utc": time_utc,
                "time_iso": time_iso,
                "in_korea": in_korea,
                "tsunami": bool(props.get("tsunami")),
                "url": safe_url,
            }
            if in_korea:
                korea_events.append(item)
            if mag_f >= 4.5:
                global_major.append(item)

        korea_events.sort(key=lambda x: -x["mag"])
        global_major.sort(key=lambda x: -x["mag"])

        # Combine deduplicated Korea M2.5+ and global M4.5+ events for map & sidebar inspection
        seen_ids: set[str] = set()
        combined_events: list[dict[str, Any]] = []
        for ev in [*korea_events, *global_major]:
            eid = ev["event_id"]
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
            combined_events.append(ev)
        combined_events = combined_events[:40]

        if korea_events:
            top_kr = korea_events[0]
            max_mag = top_kr["mag"]
            signal_status = "high" if max_mag >= 4.5 else ("caution" if max_mag >= 3.0 else "normal")
            return (
                {
                    "key": "usgs_seismic",
                    "label": "실시간 지진 센서 (24h)",
                    "category": "지질·재난",
                    "value_text": f"한반도 인접 M{max_mag:.1f}",
                    "delta_text": f"주변 {len(korea_events)}건 · 글로벌 M4.5+ {len(global_major)}건",
                    "status": signal_status,
                    "source_name": "USGS GeoJSON",
                    "detail": top_kr["place"],
                },
                combined_events,
            )

        if global_major:
            top_gl = global_major[0]
            top_mag = top_gl["mag"]
            if is_global_scope:
                signal_status = "high" if top_mag >= 7.0 else ("caution" if top_mag >= 6.0 else "normal")
                val_text = f"글로벌 {len(global_major)}건 · 최대 M{top_mag:.1f}"
                delta_text = "한반도 0건 · 24h M4.5+ 기준"
                detail_text = f"최대 지진: {top_gl['place']}"
            else:
                # 한반도 기준에서는 한반도 주변 지진이 0건이면 해외 지진 때문에 주의 단계로 올리지 않는다.
                signal_status = "normal"
                val_text = "한반도 0건"
                delta_text = f"글로벌 M4.5+ {len(global_major)}건 (최대 M{top_mag:.1f})"
                detail_text = f"한반도 이상 없음 · 해외 최대: {top_gl['place']}"
            return (
                {
                    "key": "usgs_seismic",
                    "label": "실시간 지진 센서 (24h)",
                    "category": "지질·재난",
                    "value_text": val_text,
                    "delta_text": delta_text,
                    "status": signal_status,
                    "source_name": "USGS GeoJSON",
                    "detail": detail_text,
                },
                combined_events,
            )

        return (
            {
                "key": "usgs_seismic",
                "label": "실시간 지진 센서 (24h)",
                "category": "지질·재난",
                "value_text": "한반도 0건",
                "delta_text": "글로벌 M4.5+ 0건",
                "status": "normal",
                "source_name": "USGS GeoJSON",
                "detail": "최근 24시간 내 특이 강진 없음",
            },
            combined_events,
        )
    except Exception as exc:
        logger.debug("Telemetry USGS fetch failed: %s", exc)
        return (
            _unavailable_signal(
                key="usgs_seismic",
                label="실시간 지진 센서 (24h)",
                category="지질·재난",
                source_name="USGS GeoJSON",
            ),
            [],
        )


def _fetch_noaa_space_weather_signal(
    client: httpx.Client,
    *,
    now: datetime,
    scope: str = "korea_impact",
    gps_low_count: int = 0,
    gps_checked_count: int = 0,
) -> dict[str, Any]:
    is_global = (scope or "korea_impact").strip().lower() in ("global", "all")
    sig_label = "글로벌 GPS·우주기상" if is_global else "전파·GPS 우주기상"
    url = "https://services.swpc.noaa.gov/products/alerts.json"
    try:
        resp = client.get(url)
        resp.raise_for_status()
        items = resp.json()
        if not isinstance(items, list):
            return _unavailable_signal(
                key="noaa_space_weather",
                label=sig_label,
                category="전자전·통신",
                source_name="NOAA SWPC",
            )

        cutoff = now - timedelta(hours=24)
        max_k = 0
        max_r = 0
        recent_count = 0
        latest_code = "정상"
        for item in items[:20]:
            if not isinstance(item, dict):
                continue
            issue_str = str(item.get("issue_datetime") or "").strip()
            msg = str(item.get("message") or "")
            code = str(item.get("product_id") or "")
            issued_dt: datetime | None = None
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    issued_dt = datetime.strptime(issue_str, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if issued_dt is None or issued_dt < cutoff:
                continue
            recent_count += 1
            if latest_code == "정상" and code:
                latest_code = code
            k_match = _NOAA_K_INDEX_RE.search(msg)
            if k_match:
                max_k = max(max_k, int(k_match.group(1)))
            r_match = _NOAA_R_SCALE_RE.search(msg)
            if r_match:
                max_r = max(max_r, int(r_match.group(1)))

        if max_k >= 6 or max_r >= 3:
            signal_status = "high"
            val_text = f"경계 (K{max_k}/R{max_r})"
        elif max_k >= 4 or max_r >= 1:
            signal_status = "caution"
            val_text = f"주의 (K{max_k}" + (f"/R{max_r})" if max_r else ")")
        elif is_global and gps_checked_count >= 10 and gps_low_count >= 8:
            signal_status = "caution"
            val_text = f"GPS 저정밀 ({gps_low_count}대)"
        else:
            signal_status = "normal"
            val_text = "정상 (교란 없음)"

        delta_text = (
            f"24h 경보 {recent_count}건 · GPS 저정밀 {gps_low_count}/{gps_checked_count}"
            if (is_global and gps_checked_count > 0)
            else f"24h 경보 {recent_count}건"
        )
        detail = (
            f"최근 코드 {latest_code} · 전지구 GNSS(NACp<8) · HF 교란 감시"
            if is_global
            else f"최근 코드 {latest_code} · HF/GPS 전파 교란 모니터링"
        )
        return {
            "key": "noaa_space_weather",
            "label": sig_label,
            "category": "전자전·통신",
            "value_text": val_text,
            "delta_text": delta_text,
            "status": signal_status,
            "source_name": "NOAA · ADS-B" if (is_global and gps_checked_count > 0) else "NOAA SWPC",
            "detail": detail,
            "numeric_value": float(max_k),
        }
    except Exception as exc:
        logger.debug("Telemetry NOAA SWPC fetch failed: %s", exc)
        return _unavailable_signal(
            key="noaa_space_weather",
            label=sig_label,
            category="전자전·통신",
            source_name="NOAA SWPC",
        )


def _build_default_vessel_summary() -> dict[str, Any]:
    return {
        "status": "approval_or_paid_required",
        "coastal_ais_count": None,
        "warship_carrier_note": "군함·항공모함은 작전보안상 AIS 미송출 (공식 보도·위성 간접 추적)",
        "coastal_note": "연안 상선 척수는 공공데이터포털(해수부 연안AIS 통계) 승인·인증키 필요",
        "aisstream_configured": False,
        "aisstream_area": "korea",
        "aisstream_sample_count": 0,
        "tanker_count": 0,
        "korea_tanker_count": 0,
        "warship_count": 0,
        "tanker_flag_breakdown": [],
        "flag_breakdown": [],
        "ship_type_breakdown": [],
        "live_vessels": [],
        "aisstream_note": ".env WAR_ALARM_AISSTREAM_API_KEY 설정 시 한국·중국·일본 등 국적·선종별 선박 표시",
        "gfw_configured": False,
        "gfw_presence_mode": "korea_fishing_sar",
        "gfw_window_label": "관측 대기",
        "gfw_latest_date": None,
        "gfw_latest_sar_date": None,
        "gfw_lag_days": None,
        "gfw_chn_cell_count": 0,
        "gfw_chn_fishing_hours": 0.0,
        "gfw_chn_peak_vessels": 0,
        "gfw_sar_dark_detections": 0,
        "gfw_sar_total_detections": 0,
        "gfw_flag_breakdown": [],
        "gfw_hotspots": [],
        "gfw_1d_chn_cell_count": 0,
        "gfw_1d_chn_fishing_hours": 0.0,
        "gfw_1d_chn_peak_vessels": 0,
        "gfw_1d_sar_dark_detections": 0,
        "gfw_1d_sar_total_detections": 0,
        "gfw_1d_flag_breakdown": [],
        "gfw_1d_hotspots": [],
        "gfw_presence_cell_count": 0,
        "gfw_presence_hours": 0.0,
        "gfw_presence_flag_breakdown": [],
        "gfw_presence_hotspots": [],
        "gfw_presence_1d_cell_count": 0,
        "gfw_presence_1d_hours": 0.0,
        "gfw_presence_1d_flag_breakdown": [],
        "gfw_presence_1d_hotspots": [],
        "gfw_daily_series": [],
        "gfw_note": ".env WAR_ALARM_GFW_API_TOKEN 설정 시 서해 중국어선 조업·SAR 암흑선박 표시",
    }


_MID_COUNTRY_TABLE: dict[str, tuple[str, str]] = {
    # 대한민국
    "440": ("대한민국", "KR"),
    "441": ("대한민국", "KR"),
    # 중국
    "412": ("중국", "CN"),
    "413": ("중국", "CN"),
    "414": ("중국", "CN"),
    # 홍콩 · 대만 · 마카오
    "477": ("홍콩", "HK"),
    "416": ("대만", "TW"),
    "453": ("마카오", "MO"),
    # 일본 · 북한 · 러시아
    "431": ("일본", "JP"),
    "432": ("일본", "JP"),
    "445": ("북한", "KP"),
    "273": ("러시아", "RU"),
    # 미국 · 주요 편의치적 · 동남아 · 유럽
    "338": ("미국", "US"),
    "366": ("미국", "US"),
    "367": ("미국", "US"),
    "368": ("미국", "US"),
    "369": ("미국", "US"),
    "351": ("파나마", "PA"),
    "352": ("파나마", "PA"),
    "353": ("파나마", "PA"),
    "354": ("파나마", "PA"),
    "355": ("파나마", "PA"),
    "356": ("파나마", "PA"),
    "357": ("파나마", "PA"),
    "370": ("파나마", "PA"),
    "371": ("파나마", "PA"),
    "372": ("파나마", "PA"),
    "373": ("파나마", "PA"),
    "374": ("파나마", "PA"),
    "636": ("라이베리아", "LR"),
    "637": ("라이베리아", "LR"),
    "538": ("마셜제도", "MH"),
    "563": ("싱가포르", "SG"),
    "564": ("싱가포르", "SG"),
    "565": ("싱가포르", "SG"),
    "566": ("싱가포르", "SG"),
    "574": ("베트남", "VN"),
    "548": ("필리핀", "PH"),
    "525": ("인도네시아", "ID"),
    "533": ("말레이시아", "MY"),
    "567": ("태국", "TH"),
    "215": ("몰타", "MT"),
    "229": ("몰타", "MT"),
    "248": ("몰타", "MT"),
    "249": ("몰타", "MT"),
    "256": ("몰타", "MT"),
    "209": ("키프로스", "CY"),
    "210": ("키프로스", "CY"),
    "212": ("키프로스", "CY"),
    "232": ("영국", "GB"),
    "233": ("영국", "GB"),
    "234": ("영국", "GB"),
    "235": ("영국", "GB"),
    "211": ("독일", "DE"),
    "218": ("독일", "DE"),
    "308": ("바하마", "BS"),
    "309": ("바하마", "BS"),
    "311": ("바하마", "BS"),
}


def _resolve_mmsi_flag(mmsi: str) -> tuple[str, str, bool]:
    """Resolve (flag_country_ko, iso2_code, is_chinese) from 9-digit MMSI ITU MID prefix."""
    digits = re.sub(r"\D", "", mmsi or "")
    if len(digits) == 9:
        mid = digits[:3]
    elif len(digits) == 10 and digits.startswith("0"):
        mid = digits[1:4]
    else:
        return "기타·미상", "OTHER", False
    country, code = _MID_COUNTRY_TABLE.get(mid, ("기타 외국적", "OTHER"))
    return country, code, code == "CN"


def _decode_ais_ship_type(raw_type: Any) -> str | None:
    if raw_type is None:
        return None
    try:
        t = int(raw_type)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    if t == 30:
        return "어선"
    if t in (31, 32, 52):
        return "예인선"
    if t == 35:
        return "군함·경비함"
    if t in (36, 37):
        return "레저·요트"
    if t == 50:
        return "도선선"
    if t == 51:
        return "수색·구조선"
    if t == 55:
        return "관공·법집행선"
    if 60 <= t <= 69:
        return "여객선"
    if 70 <= t <= 79:
        return "화물선"
    if 80 <= t <= 89:
        return "유조선·케미컬"
    if 40 <= t <= 49:
        return "고속선"
    return f"기타({t})"


def _ws_read_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed cleanly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_frame(sock: ssl.SSLSocket, payload: bytes, *, opcode: int = 0x1) -> None:
    mask_key = os.urandom(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _open_aisstream_tcp_socket(host: str, port: int, *, timeout: float) -> socket.socket:
    """Open TCP socket directly or via HTTP CONNECT proxy (`HTTPS_PROXY`) for Private Subnet egress."""
    from urllib.parse import urlsplit

    if not host or any(ord(ch) < 33 or ch in ("\r", "\n") for ch in host):
        raise ValueError("Invalid AISStream target host")

    raw_proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()
    if not raw_proxy:
        return socket.create_connection((host, port), timeout=timeout)

    parsed = urlsplit(raw_proxy if "://" in raw_proxy else f"http://{raw_proxy}")
    proxy_host = parsed.hostname
    proxy_port = parsed.port or 8888
    if not proxy_host:
        return socket.create_connection((host, port), timeout=timeout)

    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        connect_req = (
            f"CONNECT {host}:{port} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Proxy-Connection: Keep-Alive\r\n\r\n"
        ).encode("ascii")
        sock.sendall(connect_req)
        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(1024)
            if not chunk:
                raise EOFError("HTTPS_PROXY CONNECT closed unexpectedly")
            resp.extend(chunk)
            if len(resp) > 8192:
                raise ValueError("HTTPS_PROXY CONNECT response too large")
        status_line = bytes(resp).split(b"\r\n", 1)[0]
        if b" 200 " not in status_line:
            raise ConnectionError(f"HTTPS_PROXY CONNECT failed: {status_line.decode('ascii', 'replace')}")
        return sock
    except Exception:
        sock.close()
        raise


def _collect_aisstream_messages(
    api_key: str,
    *,
    sample_seconds: float = 3.0,
    max_messages: int = 400,
) -> list[dict[str, Any]]:
    """Sample live AIS messages over RFC 6455 TLS WebSocket from stream.aisstream.io."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return []

    host = "stream.aisstream.io"
    port = 443
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    req_lines = [
        "GET /v0/stream HTTP/1.1",
        f"Host: {host}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {ws_key}",
        "Sec-WebSocket-Version: 13",
        "User-Agent: WAR-ALARM-Telemetry/1.0",
        "",
        "",
    ]
    subscription = json.dumps(
        {
            "APIKey": clean_key,
            "BoundingBoxes": [[[31.0, 121.0], [40.0, 134.0]]],
        }
    ).encode("utf-8")

    messages: list[dict[str, Any]] = []
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    with _open_aisstream_tcp_socket(host, port, timeout=12.0) as raw_sock:
        with ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            tls_sock.settimeout(12.0)
            tls_sock.sendall("\r\n".join(req_lines).encode("ascii"))
            resp_buf = bytearray()
            while b"\r\n\r\n" not in resp_buf:
                chunk = tls_sock.recv(2048)
                if not chunk:
                    raise EOFError("WebSocket handshake interrupted")
                resp_buf.extend(chunk)
                if len(resp_buf) > 16384:
                    raise ValueError("WebSocket handshake response too large")
            header_end = resp_buf.index(b"\r\n\r\n") + 4
            status_line = bytes(resp_buf[:header_end]).split(b"\r\n", 1)[0]
            if b" 101 " not in status_line:
                raise ConnectionError(f"Unexpected WebSocket status: {status_line.decode('ascii', 'replace')}")

            extra = bytearray(resp_buf[header_end:])

            def _rx_exact(n: int) -> bytes:
                out = bytearray()
                if extra:
                    take = min(n, len(extra))
                    out.extend(extra[:take])
                    del extra[:take]
                while len(out) < n:
                    chunk = tls_sock.recv(n - len(out))
                    if not chunk:
                        raise EOFError("WebSocket closed cleanly")
                    out.extend(chunk)
                return bytes(out)

            _ws_send_frame(tls_sock, subscription, opcode=0x1)
            deadline = time.monotonic() + max(0.5, min(20.0, float(sample_seconds)))
            frag_buf = bytearray()

            while time.monotonic() < deadline and len(messages) < max_messages:
                remaining = max(0.25, deadline - time.monotonic())
                tls_sock.settimeout(min(remaining, 2.0))
                try:
                    b1, b2 = _rx_exact(2)
                except (TimeoutError, socket.timeout, EOFError):
                    break
                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", _rx_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", _rx_exact(8))[0]
                if length > 262144:
                    break
                mask_key = _rx_exact(4) if masked else b""
                payload = _rx_exact(length) if length else b""
                if masked and payload:
                    payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping
                    _ws_send_frame(tls_sock, payload, opcode=0xA)
                    continue
                if opcode == 0xA:  # Pong
                    continue
                if opcode in (0x0, 0x1, 0x2):  # AISStream sends JSON in binary (0x2) or text (0x1) frames
                    frag_buf.extend(payload)
                    if fin and frag_buf:
                        try:
                            parsed = json.loads(frag_buf.decode("utf-8", "replace"))
                            if isinstance(parsed, dict) and parsed.get("MessageType") != "SubscriptionConfirmation":
                                messages.append(parsed)
                        except json.JSONDecodeError:
                            pass
                        frag_buf.clear()

    return messages


_ORIG_COLLECT_AISSTREAM_MESSAGES = _collect_aisstream_messages
_AISSTREAM_LOCK = threading.Lock()
_AISSTREAM_VESSELS: dict[str, dict[str, Any]] = {}
_AISSTREAM_TTL_SEC = 900.0  # Keep vessels observed within the last 15 minutes
_AISSTREAM_MAX_VESSELS = 1200

_AISSTREAM_BBOX_PRESETS: dict[str, list[list[list[float]]]] = {
    "korea": [[[29.0, 119.5], [41.5, 135.0]]],
    "chokepoints": [
        [[24.5, 54.5], [27.3, 58.2]],   # 호르무즈 해협
        [[0.8, 100.2], [4.5, 105.0]],   # 말라카·싱가포르 해협
        [[21.5, 117.5], [26.0, 122.0]], # 대만해협
        [[11.8, 42.2], [15.2, 45.6]],   # 바브엘만데브·홍해
        [[29.3, 32.1], [31.6, 33.0]],   # 수에즈 운하
        [[35.5, -6.5], [36.4, -4.8]],   # 지브롤터 해협
        [[40.7, 28.5], [41.5, 29.6]],   # 보스포루스 해협
    ],
    "world": [[[-90.0, -180.0], [90.0, 180.0]]],
}

# Names in the same order as `_AISSTREAM_BBOX_PRESETS["chokepoints"]`.
CHOKEPOINT_NAMES: tuple[str, ...] = (
    "호르무즈 해협",
    "말라카·싱가포르 해협",
    "대만해협",
    "바브엘만데브·홍해",
    "수에즈 운하",
    "지브롤터 해협",
    "보스포루스 해협",
)


def count_chokepoint_vessels(live_vessels: Sequence[Mapping[str, Any]] | None) -> dict[str, dict[str, int]]:
    """Per chokepoint: vessels seen and tankers among them (from the AIS live list; a ship counts once, in its first box)."""
    out = {name: {"vessels": 0, "tankers": 0} for name in CHOKEPOINT_NAMES}
    boxes = _AISSTREAM_BBOX_PRESETS["chokepoints"]
    for vessel in live_vessels or ():
        lat, lon = vessel.get("lat"), vessel.get("lon")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            continue
        for name, ((lat1, lon1), (lat2, lon2)) in zip(CHOKEPOINT_NAMES, boxes, strict=True):
            if lat1 <= lat <= lat2 and lon1 <= lon <= lon2:
                out[name]["vessels"] += 1
                if vessel.get("ship_type") == "유조선·케미컬":
                    out[name]["tankers"] += 1
                break
    return out


_AISSTREAM_STREAMS: dict[str, dict[str, Any]] = {
    "korea": {"vessels": _AISSTREAM_VESSELS, "error": None, "connected": False, "thread": None, "key": None},
    "chokepoints": {"vessels": {}, "error": None, "connected": False, "thread": None, "key": None},
    "world": {"vessels": {}, "error": None, "connected": False, "thread": None, "key": None},
}


_AISSTREAM_STATIC_META: dict[str, tuple[str | None, str | None]] = {}


def _ingest_aisstream_message(
    msg: dict[str, Any],
    store: dict[str, dict[str, Any]],
    *,
    now_mono: float,
) -> str | None:
    """Parse one AISStream JSON message (Class A/B position or static) into `store`. Returns error string if API rejected."""
    if msg.get("error"):
        return str(msg.get("error"))
    if msg.get("MessageType") == "SubscriptionConfirmation":
        return None

    meta = msg.get("MetaData") if isinstance(msg.get("MetaData"), dict) else {}
    inner = msg.get("Message") if isinstance(msg.get("Message"), dict) else {}
    pos = (
        inner.get("PositionReport")
        or inner.get("StandardClassBPositionReport")
        or inner.get("ExtendedClassBPositionReport")
        or {}
    )
    if not isinstance(pos, dict):
        pos = {}
    static = inner.get("ShipStaticData") or inner.get("StaticDataReport") or {}
    if not isinstance(static, dict):
        static = {}

    raw_mmsi = meta.get("MMSI") or pos.get("UserID") or static.get("UserID")
    mmsi = str(raw_mmsi or "").strip()
    if not mmsi or not mmsi.isdigit():
        return None

    lat = _safe_float(meta.get("latitude") or pos.get("Latitude"))
    lon = _safe_float(meta.get("longitude") or pos.get("Longitude"))
    if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if lat == 0.0 and lon == 0.0:
        return None

    flag_country, flag_code, is_chinese = _resolve_mmsi_flag(mmsi)
    cached_name, cached_type = _AISSTREAM_STATIC_META.get(mmsi, (None, None))
    entry = store.get(mmsi)
    if entry is None:
        entry = {
            "mmsi": mmsi,
            "flag_country": flag_country,
            "flag_code": flag_code,
            "ship_name": cached_name,
            "ship_type": cached_type,
            "lat": round(lat, 4),
            "lon": round(lon, 4),
            "sog_kts": None,
            "cog_deg": None,
            "is_chinese": is_chinese,
            "_last_seen": now_mono,
        }
        store[mmsi] = entry
    else:
        entry["lat"] = round(lat, 4)
        entry["lon"] = round(lon, 4)
        entry["_last_seen"] = now_mono

    report_a = static.get("ReportA") if isinstance(static.get("ReportA"), dict) else {}
    report_b = static.get("ReportB") if isinstance(static.get("ReportB"), dict) else {}
    raw_name = str(
        meta.get("ShipName") or static.get("Name") or report_a.get("Name") or ""
    ).strip().strip("@")
    if raw_name:
        entry["ship_name"] = raw_name
    elif not entry.get("ship_name") and cached_name:
        entry["ship_name"] = cached_name
    ship_type = _decode_ais_ship_type(
        static.get("Type") if static.get("Type") is not None else report_b.get("ShipType")
    )
    if ship_type:
        entry["ship_type"] = ship_type
    elif not entry.get("ship_type") and cached_type:
        entry["ship_type"] = cached_type
    if entry.get("ship_name") or entry.get("ship_type"):
        if len(_AISSTREAM_STATIC_META) > 5000:
            _AISSTREAM_STATIC_META.clear()
        _AISSTREAM_STATIC_META[mmsi] = (entry.get("ship_name"), entry.get("ship_type"))
    sog = _safe_float(pos.get("Sog"))
    if sog is not None and 0.0 <= sog < 102.0:
        entry["sog_kts"] = round(sog, 1)
    cog = _safe_float(pos.get("Cog"))
    if cog is not None and 0.0 <= cog <= 360.0:
        entry["cog_deg"] = round(cog, 1)
    return None


def _prune_vessel_map(vessels_map: dict[str, dict[str, Any]], now_m: float) -> None:
    stale_keys = [
        k
        for k, v in vessels_map.items()
        if (now_m - float(v.get("_last_seen", now_m))) > _AISSTREAM_TTL_SEC
    ]
    for sk in stale_keys:
        vessels_map.pop(sk, None)
    if len(vessels_map) > _AISSTREAM_MAX_VESSELS:
        oldest = sorted(
            vessels_map.items(),
            key=lambda kv: float(kv[1].get("_last_seen", 0.0)),
        )[: len(vessels_map) - (_AISSTREAM_MAX_VESSELS - 150)]
        for ok, _ in oldest:
            vessels_map.pop(ok, None)


def _in_any_bbox(lat: float, lon: float, bboxes: list[list[list[float]]]) -> bool:
    for box in bboxes:
        if (box[0][0] <= lat <= box[1][0]) and (box[0][1] <= lon <= box[1][1]):
            return True
    return False


def _aisstream_background_worker(api_key: str, area_mode: str = "korea") -> None:
    """Continuously stream AIS messages into `_AISSTREAM_STREAMS` using minimal sockets."""
    from war_alarm.notifier.base import sanitize_error_message

    host = "stream.aisstream.io"
    port = 443
    backoff = 5.0
    is_shared_regional = area_mode in ("korea", "chokepoints")
    target_modes = ("korea", "chokepoints") if is_shared_regional else (area_mode,)
    bboxes = (
        _AISSTREAM_BBOX_PRESETS["korea"] + _AISSTREAM_BBOX_PRESETS["chokepoints"]
        if is_shared_regional
        else _AISSTREAM_BBOX_PRESETS.get(area_mode, _AISSTREAM_BBOX_PRESETS["korea"])
    )
    stream_state = _AISSTREAM_STREAMS[area_mode]

    while True:
        with _AISSTREAM_LOCK:
            if stream_state.get("key") != api_key:
                return
        try:
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            req_lines = [
                "GET /v0/stream HTTP/1.1",
                f"Host: {host}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
                "User-Agent: WAR-ALARM-Telemetry/1.0",
                "",
                "",
            ]
            subscription = json.dumps(
                {
                    "APIKey": api_key,
                    "BoundingBoxes": bboxes,
                }
            ).encode("utf-8")

            ctx = ssl.create_default_context()
            ctx.set_alpn_protocols(["http/1.1"])
            with _open_aisstream_tcp_socket(host, port, timeout=15.0) as raw_sock:
                with ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
                    tls_sock.settimeout(15.0)
                    tls_sock.sendall("\r\n".join(req_lines).encode("ascii"))
                    resp_buf = bytearray()
                    while b"\r\n\r\n" not in resp_buf:
                        chunk = tls_sock.recv(2048)
                        if not chunk:
                            raise EOFError("WebSocket handshake interrupted")
                        resp_buf.extend(chunk)
                        if len(resp_buf) > 16384:
                            raise ValueError("WebSocket handshake response too large")
                    header_end = resp_buf.index(b"\r\n\r\n") + 4
                    status_line = bytes(resp_buf[:header_end]).split(b"\r\n", 1)[0]
                    if b" 101 " not in status_line:
                        raise ConnectionError(f"Unexpected WebSocket status: {status_line.decode('ascii', 'replace')}")

                    extra = bytearray(resp_buf[header_end:])

                    def _rx_exact(
                        n: int,
                        _extra: bytearray = extra,
                        _sock: ssl.SSLSocket = tls_sock,
                    ) -> bytes:
                        out = bytearray()
                        if _extra:
                            take = min(n, len(_extra))
                            out.extend(_extra[:take])
                            del _extra[:take]
                        while len(out) < n:
                            chunk = _sock.recv(n - len(out))
                            if not chunk:
                                raise EOFError("WebSocket closed")
                            out.extend(chunk)
                        return bytes(out)

                    _ws_send_frame(tls_sock, subscription, opcode=0x1)
                    with _AISSTREAM_LOCK:
                        for tm in target_modes:
                            _AISSTREAM_STREAMS[tm]["connected"] = True
                            _AISSTREAM_STREAMS[tm]["error"] = None
                    backoff = 5.0
                    frag_buf = bytearray()

                    while True:
                        with _AISSTREAM_LOCK:
                            if stream_state.get("key") != api_key:
                                return
                        tls_sock.settimeout(30.0)
                        try:
                            b1, b2 = _rx_exact(2)
                        except (TimeoutError, socket.timeout):
                            _ws_send_frame(tls_sock, b"ping", opcode=0x9)
                            continue
                        fin = bool(b1 & 0x80)
                        opcode = b1 & 0x0F
                        masked = bool(b2 & 0x80)
                        length = b2 & 0x7F
                        if length == 126:
                            length = struct.unpack("!H", _rx_exact(2))[0]
                        elif length == 127:
                            length = struct.unpack("!Q", _rx_exact(8))[0]
                        if length > 262144:
                            break
                        mask_key = _rx_exact(4) if masked else b""
                        payload = _rx_exact(length) if length else b""
                        if masked and payload:
                            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                        if opcode == 0x8:
                            break
                        if opcode == 0x9:
                            _ws_send_frame(tls_sock, payload, opcode=0xA)
                            continue
                        if opcode == 0xA:
                            continue
                        if opcode in (0x0, 0x1, 0x2):
                            frag_buf.extend(payload)
                            if fin and frag_buf:
                                try:
                                    parsed = json.loads(frag_buf.decode("utf-8", "replace"))
                                except json.JSONDecodeError:
                                    parsed = None
                                frag_buf.clear()
                                if isinstance(parsed, dict):
                                    now_m = time.monotonic()
                                    with _AISSTREAM_LOCK:
                                        if is_shared_regional:
                                            meta = parsed.get("MetaData") if isinstance(parsed.get("MetaData"), dict) else {}
                                            inner = parsed.get("Message") if isinstance(parsed.get("Message"), dict) else {}
                                            pos = (
                                                inner.get("PositionReport")
                                                or inner.get("StandardClassBPositionReport")
                                                or inner.get("ExtendedClassBPositionReport")
                                                or {}
                                            )
                                            lat = _safe_float(meta.get("latitude") or (pos.get("Latitude") if isinstance(pos, dict) else None))
                                            lon = _safe_float(meta.get("longitude") or (pos.get("Longitude") if isinstance(pos, dict) else None))
                                            kr_hit = lat is not None and lon is not None and _in_any_bbox(lat, lon, _AISSTREAM_BBOX_PRESETS["korea"])
                                            err_str: str | None = None
                                            if kr_hit:
                                                err_str = _ingest_aisstream_message(parsed, _AISSTREAM_STREAMS["korea"]["vessels"], now_mono=now_m)
                                            # Always keep Korea-area ships visible in global chokepoints view too
                                            cp_err = _ingest_aisstream_message(parsed, _AISSTREAM_STREAMS["chokepoints"]["vessels"], now_mono=now_m)
                                            err_str = err_str or cp_err
                                            if err_str:
                                                for tm in target_modes:
                                                    _AISSTREAM_STREAMS[tm]["error"] = "AISStream API 키 오류 또는 제한 — 키 재확인 필요"
                                                return
                                            _prune_vessel_map(_AISSTREAM_STREAMS["korea"]["vessels"], now_m)
                                            _prune_vessel_map(_AISSTREAM_STREAMS["chokepoints"]["vessels"], now_m)
                                        else:
                                            vessels_map: dict[str, dict[str, Any]] = stream_state["vessels"]
                                            err_str = _ingest_aisstream_message(
                                                parsed, vessels_map, now_mono=now_m
                                            )
                                            if err_str:
                                                stream_state["error"] = "AISStream API 키 오류 또는 제한 — 키 재확인 필요"
                                                logger.debug(
                                                    "AISStream API error (%s): %s",
                                                    area_mode,
                                                    sanitize_error_message(err_str, extra_secrets=(api_key,)),
                                                )
                                                return
                                            _prune_vessel_map(vessels_map, now_m)
        except Exception as exc:
            safe_err = sanitize_error_message(str(exc), extra_secrets=(api_key,))
            is_429 = "429" in safe_err or "Too Many Requests" in safe_err
            logger.warning("AISStream background stream (%s) reconnecting: %s", area_mode, safe_err)
            with _AISSTREAM_LOCK:
                for tm in target_modes:
                    _AISSTREAM_STREAMS[tm]["connected"] = False
                    if is_429:
                        _AISSTREAM_STREAMS[tm]["error"] = "AISStream 동시 연결 제한(429) — 기존 실행 서버(8001 등) 종료 후 자동 재연결"
            time.sleep(max(backoff, 45.0) if is_429 else backoff)
            backoff = min(max(backoff * 1.8, 10.0 if is_429 else 5.0), 120.0)


def _ensure_aisstream_background_stream(api_key: str, area_mode: str = "korea") -> None:
    eff_mode = area_mode if area_mode in _AISSTREAM_STREAMS else "korea"
    if eff_mode in ("korea", "chokepoints"):
        shared_state = _AISSTREAM_STREAMS["korea"]
        with _AISSTREAM_LOCK:
            th = shared_state.get("thread")
            if (
                shared_state.get("key") == api_key
                and isinstance(th, threading.Thread)
                and th.is_alive()
            ):
                _AISSTREAM_STREAMS["chokepoints"]["key"] = api_key
                return
            shared_state["key"] = api_key
            _AISSTREAM_STREAMS["chokepoints"]["key"] = api_key
            t = threading.Thread(
                target=_aisstream_background_worker,
                args=(api_key, "korea"),
                name="aisstream-regional-unified",
                daemon=True,
            )
            shared_state["thread"] = t
            t.start()
        return

    stream_state = _AISSTREAM_STREAMS[eff_mode]
    with _AISSTREAM_LOCK:
        th = stream_state.get("thread")
        if (
            stream_state.get("key") == api_key
            and isinstance(th, threading.Thread)
            and th.is_alive()
        ):
            return
        stream_state["key"] = api_key
        t = threading.Thread(
            target=_aisstream_background_worker,
            args=(api_key, eff_mode),
            name=f"aisstream-{eff_mode}",
            daemon=True,
        )
        stream_state["thread"] = t
        t.start()


def _diversify_geo_items(items: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    """Round-robin pick sorted items across 10x15-deg global geo buckets so one hotspot doesn't crowd out the map."""
    if len(items) <= limit:
        return items
    buckets: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for item in items:
        lat = float(item.get("lat") or 0.0)
        lon = float(item.get("lon") or 0.0)
        bkey = (int((lat + 90.0) // 10.0), int((lon + 180.0) // 15.0))
        buckets.setdefault(bkey, []).append(item)
    ordered_keys = sorted(buckets.keys())
    selected: list[dict[str, Any]] = []
    idx = 0
    while len(selected) < limit:
        progressed = False
        for bk in ordered_keys:
            bucket = buckets[bk]
            if idx < len(bucket):
                selected.append(bucket[idx])
                progressed = True
                if len(selected) >= limit:
                    break
        if not progressed:
            break
        idx += 1
    return selected


_SHIP_TYPE_PRIORITY: dict[str, int] = {
    "군함·경비함": 0,
    "유조선·케미컬": 1,
    "화물선": 2,
    "여객선": 3,
    "어선": 4,
    "관공·법집행선": 5,
}


def _summarize_vessel_store(
    store: dict[str, dict[str, Any]],
    *,
    connected: bool = True,
    err_note: str | None = None,
    area_mode: str = "korea",
) -> dict[str, Any]:
    if err_note:
        return {
            "aisstream_configured": True,
            "aisstream_area": area_mode,
            "aisstream_sample_count": 0,
            "tanker_count": 0,
            "korea_tanker_count": 0,
            "warship_count": 0,
            "tanker_flag_breakdown": [],
            "flag_breakdown": [],
            "ship_type_breakdown": [],
            "live_vessels": [],
            "aisstream_note": err_note,
        }

    vessels_all = [
        {k: val for k, val in v.items() if k != "_last_seen"}
        for v in store.values()
    ]
    flag_counts: dict[str, int] = {}
    type_counts: dict[str, int] = {}
    tanker_flags: dict[tuple[str, str], int] = {}
    tanker_count = 0
    korea_tanker_count = 0
    warship_count = 0
    for v in vessels_all:
        flag_counts[v["flag_country"]] = flag_counts.get(v["flag_country"], 0) + 1
        raw_st = v.get("ship_type")
        st = raw_st or "선종 미수신"
        type_counts[st] = type_counts.get(st, 0) + 1
        if raw_st == "유조선·케미컬":
            tanker_count += 1
            fc = str(v.get("flag_code") or "OTHER").upper()
            fn = str(v.get("flag_country") or "기타")
            tanker_flags[(fc, fn)] = tanker_flags.get((fc, fn), 0) + 1
            if fc == "KR":
                korea_tanker_count += 1
        elif raw_st in ("군함·경비함", "관공·법집행선"):
            warship_count += 1

    flag_breakdown = [
        {"country": k, "count": cnt}
        for k, cnt in sorted(flag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    ]
    tanker_flag_breakdown = [
        {"country": fn, "flag_code": fc, "count": cnt}
        for (fc, fn), cnt in sorted(tanker_flags.items(), key=lambda kv: (-kv[1], kv[0][1]))[:10]
    ]
    ship_type_breakdown = [
        {"ship_type": k, "count": cnt}
        for k, cnt in sorted(type_counts.items(), key=lambda kv: (0 if kv[0] != "선종 미수신" else 1, -kv[1], kv[0]))[:7]
    ]

    if area_mode in ("chokepoints", "world"):
        ranked = sorted(
            vessels_all,
            key=lambda v: (
                0 if v.get("ship_type") else 1,
                _SHIP_TYPE_PRIORITY.get(str(v.get("ship_type") or ""), 9),
                v["mmsi"],
            ),
        )
        vessels_sorted = _diversify_geo_items(ranked, limit=300)
    else:
        vessels_sorted = sorted(
            vessels_all,
            key=lambda v: (
                0 if v.get("ship_type") in ("군함·경비함", "유조선·케미컬") else (1 if v.get("ship_type") else (2 if v["is_chinese"] else 3)),
                _SHIP_TYPE_PRIORITY.get(str(v.get("ship_type") or ""), 9),
                0 if v["flag_code"] == "KR" else 1,
                v["flag_country"],
                v["mmsi"],
            ),
        )[:220]

    cn_count = flag_counts.get("중국", 0)
    kr_count = flag_counts.get("대한민국", 0)
    if vessels_all:
        area_tag = "글로벌 요충지" if area_mode == "chokepoints" else ("전세계" if area_mode == "world" else "한반도")
        tanker_tag = f" · 유조선/케미컬 {tanker_count}(한국 {korea_tanker_count})" if tanker_count > 0 else ""
        note = f"AISStream {area_tag} 실시간 {len(vessels_all):,}척 (선종·국적 식별 · 한국 {kr_count} · 중국 {cn_count}{tanker_tag})"
    elif connected:
        note = (
            "AISStream 글로벌 실시간 스트림 누적 중..."
            if area_mode in ("chokepoints", "world")
            else "AISStream 연결됨 — 서해·한반도 지상 수신국 희소로 실시간 표본 0척"
        )
    else:
        note = "AISStream 서버 연결 중 (수 초 후 자동 누적 표시)"
    return {
        "aisstream_configured": True,
        "aisstream_area": area_mode,
        "aisstream_sample_count": len(vessels_all),
        "tanker_count": tanker_count,
        "korea_tanker_count": korea_tanker_count,
        "warship_count": warship_count,
        "tanker_flag_breakdown": tanker_flag_breakdown,
        "flag_breakdown": flag_breakdown,
        "ship_type_breakdown": ship_type_breakdown,
        "live_vessels": vessels_sorted,
        "aisstream_note": note,
    }


_AISSTREAM_REDIS_KEY_PREFIX = "war_alarm:aisstream:summary:v1:"
_AISSTREAM_REDIS_TTL_SEC = 900
_AISSTREAM_REDIS_CLIENT: Any | None = None
_AISSTREAM_REDIS_CLIENT_URL: str | None = None
_AISSTREAM_REDIS_LOCK = threading.Lock()


def _get_aisstream_redis_client(settings: Settings | None = None) -> Any | None:
    """Return a fail-open Redis client for cross-process AISStream vessel summary caching."""
    global _AISSTREAM_REDIS_CLIENT, _AISSTREAM_REDIS_CLIENT_URL
    cfg = settings or get_settings()
    if not getattr(cfg, "redis_cache_enabled", False):
        return None
    raw_secret = getattr(cfg, "redis_url", None)
    if raw_secret is None:
        return None
    url = (
        raw_secret.get_secret_value().strip()
        if hasattr(raw_secret, "get_secret_value")
        else str(raw_secret).strip()
    )
    if not url or url.lower().startswith("memory://"):
        return None
    with _AISSTREAM_REDIS_LOCK:
        if _AISSTREAM_REDIS_CLIENT is not None and _AISSTREAM_REDIS_CLIENT_URL == url:
            return _AISSTREAM_REDIS_CLIENT
        try:
            import redis as _redis_mod

            client = _redis_mod.Redis.from_url(
                url,
                socket_connect_timeout=float(getattr(cfg, "redis_socket_connect_timeout_sec", 0.5) or 0.5),
                socket_timeout=float(getattr(cfg, "redis_socket_timeout_sec", 0.5) or 0.5),
                decode_responses=True,
                health_check_interval=30,
            )
            _AISSTREAM_REDIS_CLIENT = client
            _AISSTREAM_REDIS_CLIENT_URL = url
            return client
        except Exception as exc:
            logger.debug("Redis AISStream client init skipped: %s", exc)
            return None


def _save_aisstream_summary_to_redis(
    area_mode: str,
    summary: dict[str, Any],
    *,
    redis_client: Any | None = None,
    settings: Settings | None = None,
) -> bool:
    """Persist non-empty AISStream summary to Redis (TTL=900s) so restarts and worker share live counts."""
    if int(summary.get("aisstream_sample_count") or 0) <= 0:
        return False
    client = redis_client if redis_client is not None else _get_aisstream_redis_client(settings)
    if client is None:
        return False
    key = f"{_AISSTREAM_REDIS_KEY_PREFIX}{area_mode}"
    try:
        client.set(key, json.dumps(summary, ensure_ascii=False), ex=_AISSTREAM_REDIS_TTL_SEC)
        return True
    except Exception as exc:
        logger.debug("Redis AISStream cache write skipped for %s: %s", key, exc)
        return False


def _load_aisstream_summary_from_redis(
    area_mode: str,
    *,
    redis_client: Any | None = None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """Load recent AISStream summary from Redis when in-process WebSocket is warming up or unconfigured."""
    client = redis_client if redis_client is not None else _get_aisstream_redis_client(settings)
    if client is None:
        return None
    key = f"{_AISSTREAM_REDIS_KEY_PREFIX}{area_mode}"
    try:
        raw = client.get(key)
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        parsed = json.loads(str(raw))
        if isinstance(parsed, dict) and int(parsed.get("aisstream_sample_count") or 0) > 0:
            return parsed
    except Exception as exc:
        logger.debug("Redis AISStream cache read skipped for %s: %s", key, exc)
    return None


def _fetch_aisstream_korea_vessels(
    *,
    api_key: str | None,
    sample_seconds: float = 3.0,
    area_mode: str = "korea",
    use_redis_cache: bool = False,
    redis_client: Any | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Fetch snapshot of MMSI vessel positions, nationalities, and ship types."""
    eff_mode = area_mode if area_mode in _AISSTREAM_STREAMS else "korea"
    clean_key = (api_key or "").strip()
    if not clean_key:
        if use_redis_cache:
            cached_summary = _load_aisstream_summary_from_redis(
                eff_mode,
                redis_client=redis_client,
                settings=settings,
            )
            if cached_summary is not None:
                return cached_summary
        return {
            "aisstream_configured": False,
            "aisstream_area": eff_mode,
            "aisstream_sample_count": 0,
            "tanker_count": 0,
            "korea_tanker_count": 0,
            "warship_count": 0,
            "tanker_flag_breakdown": [],
            "flag_breakdown": [],
            "ship_type_breakdown": [],
            "live_vessels": [],
            "aisstream_note": ".env WAR_ALARM_AISSTREAM_API_KEY 입력 시 한국·중국·일본 등 국적·선종별 실시간 선박 표시",
        }

    from war_alarm.notifier.base import sanitize_error_message

    if _collect_aisstream_messages is not _ORIG_COLLECT_AISSTREAM_MESSAGES:
        try:
            raw_msgs = _collect_aisstream_messages(clean_key, sample_seconds=sample_seconds)
        except Exception as exc:
            safe_err = sanitize_error_message(str(exc), extra_secrets=(clean_key,))
            logger.debug("Telemetry AISStream WebSocket fetch failed: %s", safe_err)
            return _summarize_vessel_store(
                {}, connected=False, err_note="AISStream 실시간 연결 대기 중 (네트워크/API 키 확인)", area_mode=eff_mode
            )
        by_mmsi: dict[str, dict[str, Any]] = {}
        now_m = time.monotonic()
        for msg in raw_msgs:
            err_str = _ingest_aisstream_message(msg, by_mmsi, now_mono=now_m)
            if err_str:
                return _summarize_vessel_store(
                    {}, connected=False, err_note="AISStream API 키 오류 또는 제한 — 키 재확인 필요", area_mode=eff_mode
                )
        summary = _summarize_vessel_store(by_mmsi, connected=True, area_mode=eff_mode)
        if use_redis_cache:
            if int(summary.get("aisstream_sample_count") or 0) > 0:
                _save_aisstream_summary_to_redis(eff_mode, summary, redis_client=redis_client, settings=settings)
            else:
                cached_summary = _load_aisstream_summary_from_redis(
                    eff_mode, redis_client=redis_client, settings=settings
                )
                if cached_summary is not None:
                    return cached_summary
        return summary

    _ensure_aisstream_background_stream(clean_key, area_mode=eff_mode)
    stream_state = _AISSTREAM_STREAMS[eff_mode]
    now_m = time.monotonic()
    with _AISSTREAM_LOCK:
        vessels_map: dict[str, dict[str, Any]] = stream_state["vessels"]
        stale_keys = [
            k
            for k, v in vessels_map.items()
            if (now_m - float(v.get("_last_seen", now_m))) > _AISSTREAM_TTL_SEC
        ]
        for sk in stale_keys:
            vessels_map.pop(sk, None)
        snapshot = dict(vessels_map)
        connected = bool(stream_state.get("connected"))
        err_note = stream_state.get("error")
    summary = _summarize_vessel_store(snapshot, connected=connected, err_note=err_note, area_mode=eff_mode)
    if use_redis_cache:
        if int(summary.get("aisstream_sample_count") or 0) > 0:
            _save_aisstream_summary_to_redis(eff_mode, summary, redis_client=redis_client, settings=settings)
        elif not err_note:
            cached_summary = _load_aisstream_summary_from_redis(
                eff_mode, redis_client=redis_client, settings=settings
            )
            if cached_summary is not None:
                return cached_summary
    return summary


_GFW_FLAG_COUNTRY: dict[str, str] = {
    "CHN": "중국",
    "KOR": "대한민국",
    "JPN": "일본",
    "TWN": "대만",
    "HKG": "홍콩",
    "RUS": "러시아",
    "PRK": "북한",
    "USA": "미국",
    "VNM": "베트남",
    "PHL": "필리핀",
    "IDN": "인도네시아",
    "PAN": "파나마",
    "LBR": "라이베리아",
    "MHL": "마셜제도",
    "SGP": "싱가포르",
    "BHS": "바하마",
    "MLT": "몰타",
    "GBR": "영국",
    "GRC": "그리스",
    "NOR": "노르웨이",
    "CYP": "키프로스",
    "ARE": "UAE",
    "IRN": "이란",
    "SAU": "사우디",
    "TUR": "튀르키예",
    "IND": "인도",
    "MYS": "말레이시아",
    "THA": "태국",
    "NLD": "네덜란드",
    "DEU": "독일",
    "FRA": "프랑스",
    "ITA": "이탈리아",
    "ESP": "스페인",
}


def _extract_gfw_4wings_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        return []
    first = entries[0]
    if not isinstance(first, dict):
        return []
    for val in first.values():
        if isinstance(val, list):
            return [row for row in val if isinstance(row, dict)]
    return []


def _summarize_gfw_subset(
    effort_rows: list[dict[str, Any]],
    sar_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate GFW daily 4Wings rows across cells without duplicate overlapping rectangles."""
    chn_by_cell: dict[tuple[float, float], dict[str, Any]] = {}
    chn_hours_total = 0.0
    chn_peak_vessels = 0
    flag_vessel_sum: dict[str, int] = {}

    for row in effort_rows:
        lat = _safe_float(row.get("lat"))
        lon = _safe_float(row.get("lon"))
        if lat is None or lon is None:
            continue
        raw_flag = str(row.get("flag") or "").strip().upper()
        hours = float(_safe_float(row.get("hours")) or 0.0)
        vessel_cnt = max(0, int(row.get("vesselIDs") or 0))
        if raw_flag and vessel_cnt > 0:
            label = _GFW_FLAG_COUNTRY.get(raw_flag, raw_flag)
            flag_vessel_sum[label] = flag_vessel_sum.get(label, 0) + vessel_cnt
        if raw_flag == "CHN" and (hours > 0.0 or vessel_cnt > 0):
            chn_hours_total += hours
            chn_peak_vessels = max(chn_peak_vessels, vessel_cnt)
            key = (round(lat, 2), round(lon, 2))
            existing = chn_by_cell.get(key)
            if existing is None:
                chn_by_cell[key] = {
                    "lat": key[0],
                    "lon": key[1],
                    "flag": "CHN",
                    "flag_country": "중국",
                    "vessel_count": vessel_cnt,
                    "fishing_hours": round(hours, 1),
                    "sar_detections": None,
                    "kind": "fishing_effort",
                    "bounds": [round(key[0] - 0.05, 2), round(key[1] - 0.05, 2), round(key[0] + 0.05, 2), round(key[1] + 0.05, 2)],
                }
            else:
                existing["fishing_hours"] = round(float(existing["fishing_hours"] or 0.0) + hours, 1)
                existing["vessel_count"] = max(int(existing["vessel_count"]), vessel_cnt)

    sar_total_detections = 0
    sar_dark_detections = 0
    dark_by_cell: dict[tuple[float, float], dict[str, Any]] = {}

    for row in sar_rows:
        lat = _safe_float(row.get("lat"))
        lon = _safe_float(row.get("lon"))
        if lat is None or lon is None:
            continue
        raw_flag = str(row.get("flag") or "").strip().upper()
        det_cnt = max(0, int(row.get("detections") or 0))
        vessel_cnt = max(0, int(row.get("vesselIDs") or 0))
        sar_total_detections += det_cnt
        if not raw_flag and det_cnt > 0:
            sar_dark_detections += det_cnt
            key = (round(lat, 2), round(lon, 2))
            existing = dark_by_cell.get(key)
            if existing is None:
                dark_by_cell[key] = {
                    "lat": key[0],
                    "lon": key[1],
                    "flag": "DARK",
                    "flag_country": "AIS 미송출(SAR)",
                    "vessel_count": vessel_cnt or det_cnt,
                    "fishing_hours": None,
                    "sar_detections": det_cnt,
                    "kind": "sar_dark",
                    "bounds": [round(key[0] - 0.05, 2), round(key[1] - 0.05, 2), round(key[0] + 0.05, 2), round(key[1] + 0.05, 2)],
                }
            else:
                existing["sar_detections"] = int(existing["sar_detections"] or 0) + det_cnt
                existing["vessel_count"] = max(int(existing["vessel_count"]), vessel_cnt or det_cnt)

    chn_cells = sorted(chn_by_cell.values(), key=lambda c: (-(c["fishing_hours"] or 0.0), -c["vessel_count"]))
    sar_dark_cells = sorted(dark_by_cell.values(), key=lambda c: (-(c["sar_detections"] or 0), -c["lat"]))
    return {
        "chn_cell_count": len(chn_cells),
        "chn_fishing_hours": round(chn_hours_total, 1),
        "chn_peak_vessels": chn_peak_vessels,
        "sar_dark_detections": sar_dark_detections,
        "sar_total_detections": sar_total_detections,
        "flag_breakdown": [
            {"country": k, "count": cnt}
            for k, cnt in sorted(flag_vessel_sum.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
        ],
        "hotspots": [*chn_cells[:75], *sar_dark_cells[:45]],
    }


def _pick_latest_observed_date(by_date: dict[str, list[dict[str, Any]]], *, min_rows: int) -> str | None:
    if not by_date:
        return None
    for d in sorted(by_date, reverse=True):
        if len(by_date[d]) >= min_rows:
            return d
    return max(by_date)


def _fetch_gfw_yellow_sea_vessels(
    client: httpx.Client,
    *,
    token: str | None,
    now_utc: datetime,
    force_refresh: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Fetch observed daily & 7-day Chinese fishing effort and SAR dark-vessel presence in Yellow Sea / Korea EEZ via GFW v3."""
    global _GFW_CACHE
    clean_token = (token or "").strip()
    if not clean_token:
        return {
            "gfw_configured": False,
            "gfw_window_label": "관측 대기",
            "gfw_latest_date": None,
            "gfw_latest_sar_date": None,
            "gfw_lag_days": None,
            "gfw_chn_cell_count": 0,
            "gfw_chn_fishing_hours": 0.0,
            "gfw_chn_peak_vessels": 0,
            "gfw_sar_dark_detections": 0,
            "gfw_sar_total_detections": 0,
            "gfw_flag_breakdown": [],
            "gfw_hotspots": [],
            "gfw_1d_chn_cell_count": 0,
            "gfw_1d_chn_fishing_hours": 0.0,
            "gfw_1d_chn_peak_vessels": 0,
            "gfw_1d_sar_dark_detections": 0,
            "gfw_1d_sar_total_detections": 0,
            "gfw_1d_flag_breakdown": [],
            "gfw_1d_hotspots": [],
            "gfw_daily_series": [],
            "gfw_note": ".env WAR_ALARM_GFW_API_TOKEN 설정 시 서해 중국어선 조업·SAR 암흑선박 표시",
        }

    now_mono = time.monotonic()
    if use_cache and not force_refresh:
        with _CACHE_LOCK:
            if _GFW_CACHE is not None and (now_mono - _GFW_CACHE[0]) < _GFW_CACHE_TTL_SEC:
                return dict(_GFW_CACHE[1])

    from war_alarm.notifier.base import sanitize_error_message

    end_date = now_utc.date()
    start_date = end_date - timedelta(days=35)
    date_range = f"{start_date.isoformat()},{end_date.isoformat()}"
    url = "https://gateway.api.globalfishingwatch.org/v3/4wings/report"
    req_headers = {
        "Authorization": f"Bearer {clean_token}",
        "Content-Type": "application/json",
    }
    aoi_body = {
        "geojson": {
            "type": "Polygon",
            "coordinates": [[[122.0, 32.0], [131.5, 32.0], [131.5, 39.5], [122.0, 39.5], [122.0, 32.0]]],
        }
    }
    gfw_timeout = httpx.Timeout(connect=4.0, read=18.0, write=4.0, pool=4.0)

    effort_by_date: dict[str, list[dict[str, Any]]] = {}
    sar_by_date: dict[str, list[dict[str, Any]]] = {}
    effort_fallback_rows: list[dict[str, Any]] = []
    sar_fallback_rows: list[dict[str, Any]] = []

    try:
        effort_resp = client.post(
            url,
            params={
                "spatial-resolution": "LOW",
                "temporal-resolution": "DAILY",
                "datasets[0]": "public-global-fishing-effort:latest",
                "date-range": date_range,
                "group-by": "FLAG",
                "format": "JSON",
            },
            json=aoi_body,
            headers=req_headers,
            timeout=gfw_timeout,
        )
        effort_resp.raise_for_status()
        for row in _extract_gfw_4wings_rows(effort_resp.json()):
            d_str = str(row.get("date") or "").strip()[:10]
            if len(d_str) == 10 and d_str[4] == "-" and d_str[7] == "-":
                effort_by_date.setdefault(d_str, []).append(row)
            else:
                effort_fallback_rows.append(row)

        sar_resp = client.post(
            url,
            params={
                "spatial-resolution": "LOW",
                "temporal-resolution": "DAILY",
                "datasets[0]": "public-global-sar-presence:latest",
                "date-range": date_range,
                "group-by": "FLAG",
                "format": "JSON",
            },
            json=aoi_body,
            headers=req_headers,
            timeout=gfw_timeout,
        )
        sar_resp.raise_for_status()
        for row in _extract_gfw_4wings_rows(sar_resp.json()):
            d_str = str(row.get("date") or "").strip()[:10]
            if len(d_str) == 10 and d_str[4] == "-" and d_str[7] == "-":
                sar_by_date.setdefault(d_str, []).append(row)
            else:
                sar_fallback_rows.append(row)
    except Exception as exc:
        safe_err = sanitize_error_message(str(exc), extra_secrets=(clean_token,))
        logger.debug("Telemetry GFW fetch failed: %s", safe_err)
        return {
            "gfw_configured": True,
            "gfw_window_label": "관측 지연",
            "gfw_latest_date": None,
            "gfw_latest_sar_date": None,
            "gfw_lag_days": None,
            "gfw_chn_cell_count": 0,
            "gfw_chn_fishing_hours": 0.0,
            "gfw_chn_peak_vessels": 0,
            "gfw_sar_dark_detections": 0,
            "gfw_sar_total_detections": 0,
            "gfw_flag_breakdown": [],
            "gfw_hotspots": [],
            "gfw_1d_chn_cell_count": 0,
            "gfw_1d_chn_fishing_hours": 0.0,
            "gfw_1d_chn_peak_vessels": 0,
            "gfw_1d_sar_dark_detections": 0,
            "gfw_1d_sar_total_detections": 0,
            "gfw_1d_flag_breakdown": [],
            "gfw_1d_hotspots": [],
            "gfw_note": "Global Fishing Watch API 일시 지연 또는 토큰 확인 필요",
        }

    if effort_by_date:
        recent_effort_dates = sorted(effort_by_date)[-7:]
        effort_rows_7d = [r for d in recent_effort_dates for r in effort_by_date[d]]
        latest_effort_date = _pick_latest_observed_date(effort_by_date, min_rows=20)
        effort_rows_1d = effort_by_date.get(latest_effort_date or "", [])
    else:
        recent_effort_dates = []
        effort_rows_7d = effort_fallback_rows
        latest_effort_date = None
        effort_rows_1d = effort_fallback_rows

    if sar_by_date:
        recent_sar_dates = sorted(sar_by_date)[-7:]
        sar_rows_7d = [r for d in recent_sar_dates for r in sar_by_date[d]]
        latest_sar_date = _pick_latest_observed_date(sar_by_date, min_rows=10)
        sar_rows_1d = sar_by_date.get(latest_sar_date or "", [])
    else:
        recent_sar_dates = []
        sar_rows_7d = sar_fallback_rows
        latest_sar_date = None
        sar_rows_1d = sar_fallback_rows

    sum_7d = _summarize_gfw_subset(effort_rows_7d, sar_rows_7d)
    sum_1d = _summarize_gfw_subset(effort_rows_1d, sar_rows_1d)

    all_gfw_dates = sorted(set(effort_by_date.keys()) | set(sar_by_date.keys()))[-35:]
    gfw_daily_series: list[dict[str, Any]] = []
    for d_str in all_gfw_dates:
        day_sum = _summarize_gfw_subset(effort_by_date.get(d_str, []), sar_by_date.get(d_str, []))
        gfw_daily_series.append(
            {
                "date": d_str,
                "chn_fishing_hours": day_sum["chn_fishing_hours"],
                "chn_cell_count": day_sum["chn_cell_count"],
                "sar_dark_detections": day_sum["sar_dark_detections"],
                "sar_total_detections": day_sum["sar_total_detections"],
            }
        )

    lag_days: int | None = None
    ref_date_str = latest_effort_date or latest_sar_date
    if ref_date_str:
        try:
            lag_days = max(0, (end_date - datetime.strptime(ref_date_str, "%Y-%m-%d").date()).days)
        except ValueError:
            lag_days = None

    if recent_effort_dates:
        win_label = f"관측 {recent_effort_dates[0][5:].replace('-', '/')}~{recent_effort_dates[-1][5:].replace('-', '/')}"
    else:
        win_label = f"관측 {start_date.strftime('%m/%d')}~{end_date.strftime('%m/%d')}"

    latest_mmdd = latest_effort_date[5:].replace("-", "/") if latest_effort_date else "-"
    lag_note = f"위성 {lag_days}일 지연" if lag_days is not None else "배치 집계"
    gfw_summary = {
        "gfw_configured": True,
        "gfw_window_label": win_label,
        "gfw_latest_date": latest_effort_date,
        "gfw_latest_sar_date": latest_sar_date,
        "gfw_lag_days": lag_days,
        "gfw_chn_cell_count": sum_7d["chn_cell_count"],
        "gfw_chn_fishing_hours": sum_7d["chn_fishing_hours"],
        "gfw_chn_peak_vessels": sum_7d["chn_peak_vessels"],
        "gfw_sar_dark_detections": sum_7d["sar_dark_detections"],
        "gfw_sar_total_detections": sum_7d["sar_total_detections"],
        "gfw_flag_breakdown": sum_7d["flag_breakdown"],
        "gfw_hotspots": sum_7d["hotspots"],
        "gfw_1d_chn_cell_count": sum_1d["chn_cell_count"],
        "gfw_1d_chn_fishing_hours": sum_1d["chn_fishing_hours"],
        "gfw_1d_chn_peak_vessels": sum_1d["chn_peak_vessels"],
        "gfw_1d_sar_dark_detections": sum_1d["sar_dark_detections"],
        "gfw_1d_sar_total_detections": sum_1d["sar_total_detections"],
        "gfw_1d_flag_breakdown": sum_1d["flag_breakdown"],
        "gfw_1d_hotspots": sum_1d["hotspots"],
        "gfw_daily_series": gfw_daily_series,
        "gfw_note": (
            f"GFW 최신 관측일 {latest_mmdd} ({lag_note}) · 1일 중국어선 {sum_1d['chn_cell_count']:,}해구 {sum_1d['chn_fishing_hours']:,.0f}h"
        ),
    }
    if use_cache:
        with _CACHE_LOCK:
            _GFW_CACHE = (time.monotonic(), dict(gfw_summary))
    return gfw_summary


def _geo_poly_box(lat1: float, lon1: float, lat2: float, lon2: float) -> list[list[list[float]]]:
    return [[[lon1, lat1], [lon2, lat1], [lon2, lat2], [lon1, lat2], [lon1, lat1]]]


_GFW_GLOBAL_AOI: dict[str, dict[str, Any]] = {
    "chokepoints": {
        "type": "MultiPolygon",
        "coordinates": [
            _geo_poly_box(25.0, 54.8, 27.0, 57.5),   # 호르무즈 해협
            _geo_poly_box(1.0, 101.0, 4.2, 104.8),   # 말라카·싱가포르
            _geo_poly_box(22.0, 118.0, 25.8, 121.8), # 대만해협
            _geo_poly_box(12.0, 42.5, 14.5, 45.2),   # 바브엘만데브·홍해
            _geo_poly_box(29.4, 32.1, 31.5, 32.8),   # 수에즈 운하
        ],
    },
    "world": {
        "type": "MultiPolygon",
        "coordinates": [
            _geo_poly_box(25.0, 54.8, 27.0, 57.5),   # 호르무즈 해협
            _geo_poly_box(1.0, 101.0, 4.2, 104.8),   # 말라카·싱가포르
            _geo_poly_box(22.0, 118.0, 25.8, 121.8), # 대만해협
            _geo_poly_box(12.0, 42.5, 14.5, 45.2),   # 바브엘만데브·홍해
            _geo_poly_box(29.4, 32.1, 31.5, 32.8),   # 수에즈 운하
            _geo_poly_box(49.5, -5.0, 51.8, 2.5),    # 영국해협·도버
            _geo_poly_box(35.6, -6.5, 36.4, -4.6),   # 지브롤터 해협
            _geo_poly_box(40.7, 28.4, 43.2, 32.0),   # 보스포루스·서흑해
            _geo_poly_box(7.8, -80.4, 9.8, -78.8),   # 파나마 운하
            _geo_poly_box(-35.2, 17.8, -33.6, 20.6), # 희망봉 항로
            _geo_poly_box(33.5, 128.0, 36.2, 140.5), # 대한해협~도쿄만
        ],
    },
}


def _summarize_gfw_presence_subset(rows: list[dict[str, Any]], *, limit: int = 160) -> dict[str, Any]:
    cell_map: dict[tuple[float, float], dict[str, Any]] = {}
    total_hours = 0.0
    flag_vessel_sum: dict[str, int] = {}

    for row in rows:
        lat = _safe_float(row.get("lat"))
        lon = _safe_float(row.get("lon"))
        if lat is None or lon is None:
            continue
        raw_flag = str(row.get("flag") or "").strip().upper()
        hours = float(_safe_float(row.get("hours")) or 0.0)
        vessel_cnt = max(0, int(row.get("vesselIDs") or 0))
        if hours <= 0.0 and vessel_cnt <= 0:
            continue
        total_hours += hours
        label = _GFW_FLAG_COUNTRY.get(raw_flag, raw_flag or "미상")
        if raw_flag and vessel_cnt > 0:
            flag_vessel_sum[label] = flag_vessel_sum.get(label, 0) + vessel_cnt

        key = (round(lat, 2), round(lon, 2))
        entry = cell_map.get(key)
        if entry is None:
            cell_map[key] = {
                "lat": key[0],
                "lon": key[1],
                "flag": raw_flag or "MULTI",
                "flag_country": label,
                "vessel_count": vessel_cnt,
                "fishing_hours": round(hours, 1),
                "sar_detections": None,
                "kind": "vessel_presence",
                "bounds": [round(key[0] - 0.05, 2), round(key[1] - 0.05, 2), round(key[0] + 0.05, 2), round(key[1] + 0.05, 2)],
                "_top_flag_hrs": hours,
            }
        else:
            entry["fishing_hours"] = round(float(entry["fishing_hours"] or 0.0) + hours, 1)
            entry["vessel_count"] = int(entry["vessel_count"]) + vessel_cnt
            if hours > float(entry["_top_flag_hrs"]):
                entry["_top_flag_hrs"] = hours
                entry["flag"] = raw_flag or "MULTI"
                entry["flag_country"] = label

    cells_sorted = sorted(
        ({k: v for k, v in cell.items() if k != "_top_flag_hrs"} for cell in cell_map.values()),
        key=lambda c: (-int(c["vessel_count"]), -(c["fishing_hours"] or 0.0)),
    )
    hotspots = _diversify_geo_items(cells_sorted, limit=limit)
    return {
        "cell_count": len(cell_map),
        "hours": round(total_hours, 1),
        "flag_breakdown": [
            {"country": k, "count": cnt}
            for k, cnt in sorted(flag_vessel_sum.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        ],
        "hotspots": hotspots,
    }


def _fetch_gfw_global_presence(
    client: httpx.Client,
    *,
    token: str | None,
    now_utc: datetime,
    area_mode: str = "chokepoints",
    force_refresh: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Fetch GFW global AIS Vessel Presence (flag-grouped density; ship type unsupported by dataset)."""
    eff_area = "world" if area_mode == "world" else "chokepoints"
    mode_tag = f"global_{eff_area}"
    clean_token = (token or "").strip()
    if not clean_token:
        return {
            "gfw_configured": False,
            "gfw_presence_mode": mode_tag,
            "gfw_window_label": "관측 대기",
            "gfw_latest_date": None,
            "gfw_lag_days": None,
            "gfw_presence_cell_count": 0,
            "gfw_presence_hours": 0.0,
            "gfw_presence_flag_breakdown": [],
            "gfw_presence_hotspots": [],
            "gfw_presence_1d_cell_count": 0,
            "gfw_presence_1d_hours": 0.0,
            "gfw_presence_1d_flag_breakdown": [],
            "gfw_presence_1d_hotspots": [],
            "gfw_daily_series": [],
            "gfw_note": ".env WAR_ALARM_GFW_API_TOKEN 설정 시 GFW 글로벌 통행 밀집(선종 미구분) 표시",
        }

    now_mono = time.monotonic()
    if use_cache and not force_refresh:
        with _CACHE_LOCK:
            cached = _GFW_GLOBAL_CACHE.get(eff_area)
            if cached is not None and (now_mono - cached[0]) < _GFW_CACHE_TTL_SEC:
                return dict(cached[1])

    from war_alarm.notifier.base import sanitize_error_message

    end_date = now_utc.date()
    start_date = end_date - timedelta(days=35)
    date_range = f"{start_date.isoformat()},{end_date.isoformat()}"
    url = "https://gateway.api.globalfishingwatch.org/v3/4wings/report"
    req_headers = {
        "Authorization": f"Bearer {clean_token}",
        "Content-Type": "application/json",
    }
    gfw_timeout = httpx.Timeout(connect=5.0, read=22.0, write=5.0, pool=5.0)
    by_date: dict[str, list[dict[str, Any]]] = {}
    fallback_rows: list[dict[str, Any]] = []

    try:
        resp = client.post(
            url,
            params={
                "spatial-resolution": "LOW",
                "temporal-resolution": "DAILY",
                "datasets[0]": "public-global-presence:latest",
                "date-range": date_range,
                "group-by": "FLAG",
                "format": "JSON",
            },
            json={"geojson": _GFW_GLOBAL_AOI[eff_area]},
            headers=req_headers,
            timeout=gfw_timeout,
        )
        resp.raise_for_status()
        for row in _extract_gfw_4wings_rows(resp.json()):
            d_str = str(row.get("date") or "").strip()[:10]
            if len(d_str) == 10 and d_str[4] == "-" and d_str[7] == "-":
                by_date.setdefault(d_str, []).append(row)
            else:
                fallback_rows.append(row)
    except Exception as exc:
        safe_err = sanitize_error_message(str(exc), extra_secrets=(clean_token,))
        logger.debug("Telemetry GFW global presence fetch failed (%s): %s", eff_area, safe_err)
        return {
            "gfw_configured": True,
            "gfw_presence_mode": mode_tag,
            "gfw_window_label": "관측 지연",
            "gfw_latest_date": None,
            "gfw_lag_days": None,
            "gfw_presence_cell_count": 0,
            "gfw_presence_hours": 0.0,
            "gfw_presence_flag_breakdown": [],
            "gfw_presence_hotspots": [],
            "gfw_presence_1d_cell_count": 0,
            "gfw_presence_1d_hours": 0.0,
            "gfw_presence_1d_flag_breakdown": [],
            "gfw_presence_1d_hotspots": [],
            "gfw_note": "GFW 글로벌 통행 밀집 API 일시 지연",
        }

    if by_date:
        recent_dates = sorted(by_date)[-5:]
        rows_multi = [r for d in recent_dates for r in by_date[d]]
        latest_date = _pick_latest_observed_date(by_date, min_rows=30)
        rows_1d = by_date.get(latest_date or "", [])
        win_label = f"관측 {recent_dates[0][5:].replace('-', '/')}~{recent_dates[-1][5:].replace('-', '/')}"
    else:
        rows_multi = fallback_rows
        latest_date = None
        rows_1d = fallback_rows
        win_label = f"관측 {start_date.strftime('%m/%d')}~{end_date.strftime('%m/%d')}"

    sum_multi = _summarize_gfw_presence_subset(rows_multi, limit=160)
    sum_1d = _summarize_gfw_presence_subset(rows_1d, limit=160)

    gfw_daily_series: list[dict[str, Any]] = []
    for d_str in sorted(by_date.keys())[-35:]:
        day_rows = by_date[d_str]
        day_hrs = round(sum(float(_safe_float(r.get("hours")) or 0.0) for r in day_rows), 1)
        day_cells = len({(round(float(r.get("lat") or 0.0), 2), round(float(r.get("lon") or 0.0), 2)) for r in day_rows if _safe_float(r.get("lat")) is not None})
        gfw_daily_series.append(
            {
                "date": d_str,
                "presence_hours": day_hrs,
                "presence_cell_count": day_cells,
            }
        )

    lag_days: int | None = None
    if latest_date:
        try:
            lag_days = max(0, (end_date - datetime.strptime(latest_date, "%Y-%m-%d").date()).days)
        except ValueError:
            lag_days = None

    latest_mmdd = latest_date[5:].replace("-", "/") if latest_date else "-"
    area_ko = "전세계 주요 항로" if eff_area == "world" else "5대 해상 요충지"
    summary = {
        "gfw_configured": True,
        "gfw_presence_mode": mode_tag,
        "gfw_window_label": win_label,
        "gfw_latest_date": latest_date,
        "gfw_latest_sar_date": None,
        "gfw_lag_days": lag_days,
        "gfw_presence_cell_count": sum_multi["cell_count"],
        "gfw_presence_hours": sum_multi["hours"],
        "gfw_presence_flag_breakdown": sum_multi["flag_breakdown"],
        "gfw_presence_hotspots": sum_multi["hotspots"],
        "gfw_presence_1d_cell_count": sum_1d["cell_count"],
        "gfw_presence_1d_hours": sum_1d["hours"],
        "gfw_presence_1d_flag_breakdown": sum_1d["flag_breakdown"],
        "gfw_presence_1d_hotspots": sum_1d["hotspots"],
        "gfw_daily_series": gfw_daily_series,
        "gfw_note": f"GFW {area_ko} 통행 밀집 ({latest_mmdd} 기준 · 국적 구분/선종 미구분 · {sum_1d['cell_count']:,}해구)",
    }
    if use_cache:
        with _CACHE_LOCK:
            _GFW_GLOBAL_CACHE[eff_area] = (time.monotonic(), dict(summary))
    return summary


def _safe_float(val: Any) -> float | None:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned:
            try:
                return float(cleaned)
            except ValueError:
                return None
    return None


def _extract_polygon_bounds(geometry: Any) -> tuple[float, float, list[float]] | None:
    """Compute center (lat, lon) and [lat_min, lon_min, lat_max, lon_max] from GeoJSON Polygon/MultiPolygon."""
    if not isinstance(geometry, dict):
        return None
    coords = geometry.get("coordinates")
    gtype = str(geometry.get("type") or "")
    ring: list[Any] | None = None
    if gtype == "MultiPolygon" and isinstance(coords, list) and coords and isinstance(coords[0], list) and coords[0]:
        ring = coords[0][0]
    elif gtype == "Polygon" and isinstance(coords, list) and coords:
        ring = coords[0]
    if not isinstance(ring, list) or not ring:
        return None
    lats: list[float] = []
    lons: list[float] = []
    for pt in ring:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            lon_v, lat_v = _safe_float(pt[0]), _safe_float(pt[1])
            if lon_v is not None and lat_v is not None:
                lons.append(lon_v)
                lats.append(lat_v)
    if not lats or not lons:
        return None
    lat_min, lat_max = min(lats), max(lats)
    lon_min, lon_max = min(lons), max(lons)
    return (
        round((lat_min + lat_max) / 2.0, 4),
        round((lon_min + lon_max) / 2.0, 4),
        [round(lat_min, 4), round(lon_min, 4), round(lat_max, 4), round(lon_max, 4)],
    )


def _fetch_kodis_ais_vessel_signal(
    client: httpx.Client,
    *,
    api_key: str | None,
    domain: str | None,
    now_utc: datetime,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Fetch GICOMS KODIS coastal AIS ship statistics (WFS GetFeature JSON) when configured."""
    clean_key = (api_key or "").strip()
    raw_domain = (domain or "localhost:8001").strip() or "localhost:8001"
    # GICOMS strips http(s):// and trailing slashes when registering application domains
    clean_domain = re.sub(r"^https?://", "", raw_domain, flags=re.IGNORECASE).strip("/") or "localhost:8001"
    vessel_summary = _build_default_vessel_summary()

    if not clean_key:
        sig = _unavailable_signal(
            key="kodis_ocean",
            label="한국 연안 선박 AIS",
            category="해상·물류",
            source_name="GICOMS KODIS",
            detail=".env WAR_ALARM_KODIS_API_KEY·DOMAIN 설정 시 연동",
        )
        sig["value_text"] = "키 미입력"
        sig["delta_text"] = "env 설정 대기"
        ocean_obs = {
            "status": "unconfigured",
            "station_name": None,
            "obs_code": "lage_ship_stats_view",
            "tide_level_cm": None,
            "water_temp_c": None,
            "wind_speed_mps": None,
            "record_time": None,
            "summary_text": ".env에 WAR_ALARM_KODIS_API_KEY 및 신청 도메인(WAR_ALARM_KODIS_DOMAIN)을 입력하면 한국 연안 AIS 선박 통계가 표시됩니다.",
            "attribution": "출처: 해양수산부 GICOMS 선박위치정보(AIS) 통계서비스",
        }
        return sig, ocean_obs, vessel_summary

    from war_alarm.notifier.base import sanitize_error_message

    url = "https://www.gicoms.go.kr/kodispub/openApi/wfs.do"
    kst_now = now_utc.astimezone(timezone(timedelta(hours=9)))
    candidate_slots = [
        kst_now - timedelta(hours=1),
        kst_now - timedelta(hours=2),
        kst_now,
    ]
    try:
        features: list[dict[str, Any]] = []
        used_dt = kst_now.strftime("%Y%m%d")
        used_hr = kst_now.strftime("%H")

        for slot_dt in candidate_slots:
            ship_dt = slot_dt.strftime("%Y%m%d")
            ship_hr = slot_dt.strftime("%H")
            ogc_filter = (
                "<ogc:Filter><ogc:And>"
                f"<ogc:PropertyIsEqualTo><ogc:PropertyName>ship_dt</ogc:PropertyName><ogc:Literal>{ship_dt}</ogc:Literal></ogc:PropertyIsEqualTo>"
                f"<ogc:PropertyIsEqualTo><ogc:PropertyName>ship_time</ogc:PropertyName><ogc:Literal>{ship_hr}</ogc:Literal></ogc:PropertyIsEqualTo>"
                "</ogc:And></ogc:Filter>"
            )
            resp = client.get(
                url,
                params={
                    "service": "WFS",
                    "version": "1.1.0",
                    "request": "GetFeature",
                    "typename": "lage_ship_stats_view",
                    "output": "application/json",
                    "maxfeatures": "500",
                    "srsname": "EPSG:4326",
                    "offeryear": ship_dt[:4],
                    "filter": ogc_filter,
                    "key": clean_key,
                    "domain": clean_domain,
                },
            )
            resp.raise_for_status()
            raw_text = resp.text.strip()
            if "ServiceException" in raw_text:
                exc_match = re.search(
                    r'<ServiceException[^>]*code="([^"]*)"[^>]*>([^<]+)</ServiceException>',
                    raw_text,
                )
                exc_code = exc_match.group(1) if exc_match else "API_ERROR"
                exc_msg = exc_match.group(2).strip() if exc_match else "GICOMS WFS 예외 응답"
                if exc_code == "INVALID_DOMAIN":
                    detail_msg = f"신청 URL 불일치 ({clean_domain}) — .env WAR_ALARM_KODIS_DOMAIN 확인"
                else:
                    detail_msg = f"{exc_code}: {exc_msg}"
                sig = _unavailable_signal(
                    key="kodis_ocean",
                    label="한국 연안 선박 AIS",
                    category="해상·물류",
                    source_name="GICOMS KODIS",
                    detail=detail_msg,
                )
                ocean_obs = {
                    "status": "unavailable",
                    "station_name": clean_domain,
                    "obs_code": "lage_ship_stats_view",
                    "tide_level_cm": None,
                    "water_temp_c": None,
                    "wind_speed_mps": None,
                    "record_time": None,
                    "summary_text": f"GICOMS KODIS 오류: {detail_msg}",
                    "attribution": "출처: 해양수산부 GICOMS KODIS OPEN-API",
                }
                return sig, ocean_obs, vessel_summary

            payload = resp.json()
            slot_features = payload.get("features") if isinstance(payload, dict) else None
            if isinstance(slot_features, list) and slot_features:
                features = slot_features
                used_dt = ship_dt
                used_hr = ship_hr
                break

        if not features:
            sig = _unavailable_signal(
                key="kodis_ocean",
                label="한국 연안 선박 AIS",
                category="해상·물류",
                source_name="GICOMS KODIS",
                detail=f"최근 시간대({used_dt} {used_hr}시) 집계 대기",
            )
            ocean_obs = {
                "status": "unavailable",
                "station_name": clean_domain,
                "obs_code": "lage_ship_stats_view",
                "tide_level_cm": None,
                "water_temp_c": None,
                "wind_speed_mps": None,
                "record_time": f"{used_dt} {used_hr}:00",
                "summary_text": f"GICOMS AIS 최근 시간대({used_dt} {used_hr}:00 KST) 데이터 대기 중",
                "attribution": "KODIS OPEN-API (해양수산부 GICOMS)",
            }
            return sig, ocean_obs, vessel_summary

        total_ships = 0
        vessel_grids: list[dict[str, Any]] = []
        count_keys = ("ais", "tot_cnt", "ship_cnt", "vssl_cnt", "ais_cnt", "cnt", "total_cnt")
        for feat in features:
            if not isinstance(feat, dict):
                continue
            props = feat.get("properties") or {}
            if not isinstance(props, dict):
                continue
            lower_props = {str(k).lower(): v for k, v in props.items()}
            val_num: float | None = None
            for ck in count_keys:
                if ck in lower_props:
                    val_num = _safe_float(lower_props[ck])
                    if val_num is not None:
                        break
            grid_count = int(round(val_num)) if val_num is not None else 0
            if grid_count > 0:
                total_ships += grid_count
                poly_info = _extract_polygon_bounds(feat.get("geometry"))
                if poly_info is not None:
                    c_lat, c_lon, bounds = poly_info
                    vessel_grids.append(
                        {
                            "grid_id": str(lower_props.get("map_nm") or feat.get("id") or ""),
                            "ais_count": grid_count,
                            "lat": c_lat,
                            "lon": c_lon,
                            "bounds": bounds,
                        }
                    )

        dt_label = f"{used_dt[:4]}-{used_dt[4:6]}-{used_dt[6:8]} {used_hr}:00 KST"
        val_text = f"{total_ships:,}척" if total_ships > 0 else f"해역 {len(features)}구역"
        sig = {
            "key": "kodis_ocean",
            "label": "한국 연안 선박 AIS",
            "category": "해상·물류",
            "value_text": val_text,
            "delta_text": f"대해구 {len(features)}구역",
            "status": "normal",
            "source_name": "GICOMS KODIS",
            "detail": f"기준 {dt_label} · 대해구 선박위치통계(AIS)",
        }
        vessel_summary = {
            "status": "active",
            "coastal_ais_count": total_ships if total_ships > 0 else len(features),
            "warship_carrier_note": "군함·항공모함은 작전보안상 AIS 미송출 (공식 보도·위성 간접 추적)",
            "coastal_note": f"GICOMS 연안 AIS 통계 {val_text} (대해구 {len(features)}구역 · {dt_label})",
            "record_time": dt_label,
            "vessel_grids": sorted(vessel_grids, key=lambda g: -g["ais_count"]),
        }
        ocean_obs = {
            "status": "normal",
            "station_name": f"대해구 {len(features)}구역",
            "obs_code": "lage_ship_stats_view",
            "tide_level_cm": None,
            "water_temp_c": None,
            "wind_speed_mps": None,
            "record_time": dt_label,
            "summary_text": f"한국 연안 AIS 선박 통계: {val_text} (대해구 {len(features)}구역 · {dt_label})",
            "attribution": "KODIS OPEN-API (해양수산부 GICOMS)",
        }
        return sig, ocean_obs, vessel_summary
    except Exception as exc:
        safe_err = sanitize_error_message(str(exc), extra_secrets=(clean_key,))
        logger.debug("Telemetry GICOMS KODIS fetch failed: %s", safe_err)
        sig = _unavailable_signal(
            key="kodis_ocean",
            label="한국 연안 선박 AIS",
            category="해상·물류",
            source_name="GICOMS KODIS",
            detail="GICOMS WFS 응답 대기 또는 인증키/도메인 확인 필요",
        )
        ocean_obs = {
            "status": "unavailable",
            "station_name": None,
            "obs_code": "lage_ship_stats_view",
            "tide_level_cm": None,
            "water_temp_c": None,
            "wind_speed_mps": None,
            "record_time": None,
            "summary_text": "GICOMS KODIS 응답 대기/오류 — 인증키 및 등록 도메인 확인 필요",
            "attribution": "KODIS OPEN-API (해양수산부 GICOMS)",
        }
        return sig, ocean_obs, vessel_summary


def _attach_signal_evidence(
    signals: list[dict[str, Any]],
    *,
    now_utc: datetime,
    scope: str,
    opensky_total: int | None,
    opensky_countries: Sequence[Mapping[str, Any]],
    mil_global_total: int | None,
    mil_kr_aircraft: Sequence[Mapping[str, Any]],
    mil_region_counts: Sequence[Mapping[str, Any]],
    gps_low_nacp_count: int,
    gps_checked_count: int,
    vessels: Mapping[str, Any],
    earthquakes: Sequence[Mapping[str, Any]],
    ocean_obs: Mapping[str, Any] | None,
) -> None:
    """Add the "근거 보기" payload to every signal that does not carry one yet (T28 Step 2-B). No new requests."""
    is_global = scope in ("global", "all")
    for sig in signals:
        if sig.get("evidence"):
            continue
        key = sig.get("key")
        if key == "korea_airspace_adsb":
            sig["evidence"] = build_evidence(
                source_name="OpenSky Network",
                source_url="https://opensky-network.org/",
                observed_at=now_utc,
                facts=[
                    ("범위", "한반도 FIR 상공 민간 항공기(ADS-B)"),
                    ("탐지 항공기", f"{opensky_total:,}대" if opensky_total is not None else "수신 대기"),
                    ("상위 등록국", ", ".join(f"{c.get('country')} {c.get('count')}" for c in opensky_countries[:4]) or "없음"),
                ],
            )
        elif key == "korea_military_adsb":
            sig["evidence"] = build_evidence(
                source_name="adsb.fi / adsb.lol (공개 군용기 ADS-B)",
                source_url="https://adsb.fi/",
                observed_at=now_utc,
                facts=[
                    ("공개 군용기", f"{mil_global_total}대(전세계)" if is_global and mil_global_total is not None else f"{len(mil_kr_aircraft)}대(한반도)"),
                    ("지역별", ", ".join(f"{r.get('country')} {r.get('count')}" for r in mil_region_counts[:6]) or "해당 없음"),
                    ("한계", "북·중·러 군용기는 ADS-B를 거의 켜지 않아 미·한 군용기 중심입니다"),
                ],
                records=[
                    {
                        "title": f"{a.get('callsign') or a.get('hex') or '?'} ({a.get('aircraft_type') or 'MIL'})",
                        "detail": f"{a.get('description') or ''} · {a.get('lat')}, {a.get('lon')}",
                        "url": None,
                    }
                    for a in list(mil_kr_aircraft)[:8]
                ],
            )
        elif key == "usgs_seismic":
            sig["evidence"] = build_evidence(
                source_name="USGS GeoJSON (2.5_day)",
                source_url="https://earthquake.usgs.gov/earthquakes/map/",
                observed_at=now_utc,
                facts=[
                    ("범위", "한반도 인접 M2.5+ · 전세계 M4.5+ (24시간)"),
                    ("표시 이벤트", f"{len(earthquakes)}건"),
                ],
                records=[
                    {
                        "title": f"M{e.get('mag')} · 깊이 {e.get('depth_km')}km · {e.get('place')}",
                        "detail": f"{e.get('time_utc') or '시각 미상'} · {'한반도 인접' if e.get('in_korea') else '해외'}",
                        "url": e.get("url"),
                    }
                    for e in list(earthquakes)[:8]
                ],
            )
        elif key == "noaa_space_weather":
            sig["evidence"] = build_evidence(
                source_name="NOAA SWPC · ADS-B NACp",
                source_url="https://www.swpc.noaa.gov/",
                observed_at=now_utc,
                facts=[
                    ("저정밀(NACp) 항공기", f"{gps_low_nacp_count} / 확인 {gps_checked_count}대"),
                    ("참고", "우주기상(Kp)은 전파 장애 참고용이며 긴장도 지수 입력에서 제외"),
                ],
            )
        elif key == "kodis_ocean":
            facts: list[tuple[str, str]] = [
                ("AISStream 표본", f"{int(vessels.get('aisstream_sample_count') or 0):,}척"),
                ("군함·항모", f"{int(vessels.get('warship_count') or 0)}척"),
                ("유조선", f"{int(vessels.get('tanker_count') or 0)}척"),
            ]
            if is_global:
                facts.append(("GFW 통행 해구", f"{int(vessels.get('gfw_presence_1d_cell_count') or vessels.get('gfw_presence_cell_count') or 0):,}개"))
            else:
                facts.append(("연안 AIS", f"{vessels.get('coastal_ais_count')}척" if vessels.get("coastal_ais_count") is not None else "수신 대기"))
                facts.append(("GFW SAR 미송출", f"{int(vessels.get('gfw_sar_dark_detections') or 0)}건"))
                facts.append(("GFW 중국어선 조업", f"{float(vessels.get('gfw_chn_fishing_hours') or 0):,.0f}시간"))
                if ocean_obs and ocean_obs.get("record_time"):
                    facts.append(("KODIS 관측 시각", str(ocean_obs.get("record_time"))))
            sig["evidence"] = build_evidence(
                source_name="AISStream · Global Fishing Watch" + ("" if is_global else " · GICOMS KODIS"),
                source_url="https://globalfishingwatch.org/",
                observed_at=now_utc,
                facts=facts,
                records=[
                    {"title": "AISStream", "detail": "실시간 선박 위치(AIS)", "url": "https://aisstream.io/"},
                    {"title": "Global Fishing Watch", "detail": "위성 선박 통행·SAR 탐지", "url": "https://globalfishingwatch.org/"},
                ],
            )


def collect_live_telemetry_signals(
    *,
    settings: Settings | None = None,
    transport: httpx.BaseTransport | None = None,
    force_refresh: bool = False,
    cache_ttl_sec: float = _DEFAULT_CACHE_TTL_SEC,
    scope: str = "korea_impact",
    vessel_area: str = "chokepoints",
) -> dict[str, Any]:
    """Fetch or return cached free quantitative OSINT signals (no API keys required)."""
    cfg = settings or get_settings()
    now_utc = utc_now()
    eff_scope = (scope or "korea_impact").strip().lower()
    if eff_scope not in ("korea_impact", "global", "korea", "all"):
        eff_scope = "korea_impact"
    is_global = eff_scope in ("global", "all")
    eff_area = "world" if (is_global and str(vessel_area or "").strip().lower() == "world") else (
        "chokepoints" if is_global else "korea"
    )

    # In test environments without an explicit mock transport, never make outbound network calls
    if cfg.environment == "testing" and transport is None:
        offline_signals = [
            _unavailable_signal(
                key="brent_crude", label="브렌트유 (BZ=F)", category="에너지·유가",
                source_name="Yahoo Finance", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="usd_krw", label="원/달러 환율", category="외환·금융",
                source_name="Yahoo Finance", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="kospi", label="코스피 (KOSPI)", category="국내 증시",
                source_name="Yahoo Finance", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="korea_airspace_adsb", label="한반도 상공 ADS-B 항공기", category="항공·물리",
                source_name="OpenSky Network", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="korea_military_adsb", label="한반도 공개 군용기 ADS-B", category="군용기·정찰",
                source_name="adsb.fi", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="usgs_seismic", label="실시간 지진 센서 (24h)", category="지질·재난",
                source_name="USGS GeoJSON", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="noaa_space_weather", label="전파·GPS 우주기상", category="전자전·통신",
                source_name="NOAA SWPC", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
            _unavailable_signal(
                key="kodis_ocean", label="한국 연안 해양관측", category="해양·기상",
                source_name="KODIS OPEN-API", detail="테스트 환경 — 외부 네트워크 호출 비활성",
            ),
        ]
        return {
            "overall_level": "normal",
            "elevated_count": 0,
            "signals": offline_signals,
            "korea_telemetry": {
                "scope": eff_scope,
                "bbox": {"lat_min": -85.0, "lat_max": 85.0, "lon_min": -180.0, "lon_max": 180.0}
                if is_global
                else {"lat_min": 31.0, "lat_max": 44.0, "lon_min": 122.0, "lon_max": 134.0},
                "civilian_total": None,
                "civilian_top_countries": [],
                "faa_ground_stops": 0,
                "faa_closures": 0,
                "faa_delays": 0,
                "faa_events_summary": [],
                "military_global_total": None,
                "military_korea_count": 0,
                "military_region_counts": [],
                "military_aircraft": [],
                "gps_low_nacp_count": 0,
                "gps_checked_count": 0,
                "vessels": _build_default_vessel_summary(),
                "earthquakes": [],
                "ocean_observation": {
                    "status": "unconfigured",
                    "station_name": None,
                    "obs_code": getattr(cfg, "kodis_obs_code", "DT_0001"),
                    "tide_level_cm": None,
                    "water_temp_c": None,
                    "wind_speed_mps": None,
                    "record_time": None,
                    "summary_text": "테스트 환경 — 외부 네트워크 호출 비활성",
                    "attribution": "KODIS OPEN-API (국립해양조사원)",
                },
            },
            "updated_at": now_utc.isoformat().replace("+00:00", "Z"),
            "cached": False,
        }

    now_mono = time.monotonic()
    cache_key = f"global:{eff_area}" if is_global else "korea_impact"

    aisstream_raw_key = cfg.aisstream_api_key.get_secret_value() if cfg.aisstream_api_key else None
    aisstream_sample_sec = float(getattr(cfg, "aisstream_sample_seconds", 3.0) or 3.0)
    use_ais_redis = (
        transport is None
        and getattr(cfg, "environment", "") != "testing"
        and bool(getattr(cfg, "redis_cache_enabled", False))
    )
    gfw_secret = getattr(cfg, "gfw_api_token", None)
    gfw_raw_token = gfw_secret.get_secret_value() if gfw_secret else None

    if not force_refresh and transport is None:
        with _CACHE_LOCK:
            cached = _SIGNAL_CACHE.get(cache_key)
            gfw_cached = _GFW_GLOBAL_CACHE.get(eff_area) if is_global else _GFW_CACHE
        if cached is not None and (now_mono - cached[0]) < cache_ttl_sec:
            cached_res = {**cached[1], "cached": True}
            vessel_patch: dict[str, Any] = {}
            if (aisstream_raw_key and aisstream_raw_key.strip()) or use_ais_redis:
                vessel_patch.update(
                    _fetch_aisstream_korea_vessels(
                        api_key=aisstream_raw_key,
                        sample_seconds=aisstream_sample_sec,
                        area_mode=eff_area,
                        use_redis_cache=use_ais_redis,
                        settings=cfg,
                    )
                )
            if gfw_raw_token and gfw_raw_token.strip():
                if gfw_cached is not None and (now_mono - gfw_cached[0]) < _GFW_CACHE_TTL_SEC:
                    vessel_patch.update(gfw_cached[1])
            if vessel_patch:
                kt = dict(cached_res.get("korea_telemetry") or {})
                kt["vessels"] = {**(kt.get("vessels") or {}), **vessel_patch}
                cached_res["korea_telemetry"] = kt
            return cached_res

    timeout = httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=3.0)
    headers = {"User-Agent": "WAR-ALARM-Telemetry/1.0"}
    client_kwargs: dict[str, Any] = {"timeout": timeout, "headers": headers, "follow_redirects": True}
    if transport is not None:
        client_kwargs["transport"] = transport

    kodis_raw_key = cfg.kodis_api_key.get_secret_value() if cfg.kodis_api_key else None
    kodis_domain = getattr(cfg, "kodis_domain", "http://localhost:8001")

    with httpx.Client(**client_kwargs) as client:
        opensky_sig, opensky_total, opensky_countries, faa_info = _fetch_opensky_airspace_signal(
            client,
            scope=eff_scope,
            use_cache=(transport is None),
        )
        (
            mil_sig,
            mil_global_total,
            mil_kr_aircraft,
            mil_region_counts,
            gps_low_nacp_count,
            gps_checked_count,
        ) = _fetch_korea_military_adsb_signal(client, scope=eff_scope)
        if is_global:
            kodis_ocean_obs = None
            kodis_vessels = _build_default_vessel_summary()
            kodis_sig = {
                "key": "kodis_ocean",
                "label": "글로벌 해상 요충지 선박",
                "category": "해상·물류",
                "value_text": "수신 대기",
                "delta_text": None,
                "status": "unavailable",
                "source_name": "AISStream · GFW",
                "detail": "실시간 요충지 선박 및 위성 통행 밀집 확인 중",
            }
        else:
            kodis_sig, kodis_ocean_obs, kodis_vessels = _fetch_kodis_ais_vessel_signal(
                client,
                api_key=kodis_raw_key,
                domain=kodis_domain,
                now_utc=now_utc,
            )
        aisstream_info = _fetch_aisstream_korea_vessels(
            api_key=aisstream_raw_key if transport is None else None,
            sample_seconds=aisstream_sample_sec,
            area_mode=eff_area,
            use_redis_cache=use_ais_redis,
            settings=cfg,
        )
        if is_global:
            gfw_info = _fetch_gfw_global_presence(
                client,
                token=gfw_raw_token,
                now_utc=now_utc,
                area_mode=eff_area,
                force_refresh=force_refresh,
                use_cache=(transport is None),
            )
        else:
            gfw_info = _fetch_gfw_yellow_sea_vessels(
                client,
                token=gfw_raw_token,
                now_utc=now_utc,
                force_refresh=force_refresh,
                use_cache=(transport is None),
            )
        if not kodis_vessels.get("aisstream_configured") or aisstream_info.get("aisstream_configured"):
            kodis_vessels = {**kodis_vessels, **aisstream_info}
        kodis_vessels = {**kodis_vessels, **gfw_info}
        if is_global:
            ais_cnt = int(kodis_vessels.get("aisstream_sample_count") or 0)
            pres_1d = int(kodis_vessels.get("gfw_presence_1d_cell_count") or kodis_vessels.get("gfw_presence_cell_count") or 0)
            if ais_cnt > 0 or pres_1d > 0:
                kodis_sig = {
                    "key": "kodis_ocean",
                    "label": "글로벌 해상 요충지 선박",
                    "category": "해상·물류",
                    "value_text": f"실시간 {ais_cnt:,}척" if ais_cnt > 0 else f"GFW {pres_1d:,}해구",
                    "delta_text": f"GFW {pres_1d:,}해구 (선종미구분)" if pres_1d > 0 else "AISStream 선종·국적",
                    "status": "normal",
                    "source_name": "AISStream · GFW",
                    "detail": kodis_vessels.get("gfw_note") or kodis_vessels.get("aisstream_note") or "글로벌 해상 모니터링",
                }
        else:
            if aisstream_info.get("aisstream_sample_count", 0) > 0 and kodis_sig.get("status") != "unavailable":
                top_flags = ", ".join(
                    f"{item['country']} {item['count']}" for item in aisstream_info.get("flag_breakdown", [])[:3]
                )
                tanker_cnt = int(aisstream_info.get("tanker_count") or 0)
                kr_tanker_cnt = int(aisstream_info.get("korea_tanker_count") or 0)
                if tanker_cnt > 0:
                    tanker_note = f"유조선·케미컬 {tanker_cnt}척(한국 {kr_tanker_cnt})"
                    top_flags = f"{tanker_note} · {top_flags}".strip(" ·")
                if top_flags:
                    kodis_sig["detail"] = f"{kodis_sig.get('detail', '')} · 국적표본({top_flags})".strip(" ·")
            if gfw_info.get("gfw_chn_cell_count", 0) > 0 and kodis_sig.get("status") != "unavailable":
                kodis_sig["detail"] = (
                    f"{kodis_sig.get('detail', '')} · GFW 서해 중국어선 {gfw_info['gfw_chn_fishing_hours']:,.0f}h / "
                    f"SAR 미송출 {gfw_info['gfw_sar_dark_detections']:,}건"
                ).strip(" ·")
        seismic_sig, seismic_events = _fetch_usgs_seismic_signal(client, scope=eff_scope)
        signals = [
            _fetch_yahoo_market_signal(
                client,
                key="brent_crude",
                symbol="BZ=F",
                label="브렌트유 (BZ=F)",
                category="에너지·유가",
                value_fmt="${:.2f}",
                caution_pct=2.5,
                high_pct=5.0,
                direction="up",
            ),
            _fetch_yahoo_market_signal(
                client,
                key="usd_krw",
                symbol="KRW=X",
                label="원/달러 환율",
                category="외환·금융",
                value_fmt="{:,.1f}원",
                caution_pct=0.8,
                high_pct=1.5,
                direction="up",
            ),
            _fetch_yahoo_market_signal(
                client,
                key="kospi",
                symbol="^KS11",
                label="코스피 (KOSPI)",
                category="국내 증시",
                value_fmt="{:,.1f}",
                caution_pct=2.0,
                high_pct=4.0,
                direction="down",
            ),
            opensky_sig,
            mil_sig,
            seismic_sig,
            _fetch_noaa_space_weather_signal(
                client,
                now=now_utc,
                scope=eff_scope,
                gps_low_count=gps_low_nacp_count,
                gps_checked_count=gps_checked_count,
            ),
            kodis_sig,
        ]

    _attach_signal_evidence(
        signals,
        now_utc=now_utc,
        scope=eff_scope,
        opensky_total=opensky_total,
        opensky_countries=opensky_countries,
        mil_global_total=mil_global_total,
        mil_kr_aircraft=mil_kr_aircraft,
        mil_region_counts=mil_region_counts,
        gps_low_nacp_count=gps_low_nacp_count,
        gps_checked_count=gps_checked_count,
        vessels=kodis_vessels,
        earthquakes=seismic_events,
        ocean_obs=kodis_ocean_obs,
    )

    elevated_count = sum(1 for s in signals if s["status"] in ("caution", "high"))
    has_high = any(s["status"] == "high" for s in signals)
    if has_high or elevated_count >= 3:
        overall_level = "high"
    elif elevated_count >= 1:
        overall_level = "caution"
    else:
        overall_level = "normal"

    result: dict[str, Any] = {
        "overall_level": overall_level,
        "elevated_count": elevated_count,
        "signals": signals,
        "korea_telemetry": {
            "scope": eff_scope,
            "bbox": {"lat_min": -85.0, "lat_max": 85.0, "lon_min": -180.0, "lon_max": 180.0}
            if is_global
            else {"lat_min": 31.0, "lat_max": 44.0, "lon_min": 122.0, "lon_max": 134.0},
            "civilian_total": opensky_total,
            "civilian_top_countries": opensky_countries,
            "faa_ground_stops": int(faa_info.get("ground_stops") or 0),
            "faa_closures": int(faa_info.get("closures") or 0),
            "faa_routine_closures": int(faa_info.get("routine_closures") or 0),
            "faa_delays": int(faa_info.get("delays") or 0),
            "faa_events_summary": list(faa_info.get("events_summary") or []),
            "faa_events": list(faa_info.get("events") or []),
            "military_global_total": mil_global_total,
            "military_korea_count": len(mil_kr_aircraft),
            "military_region_counts": mil_region_counts,
            "military_aircraft": mil_kr_aircraft,
            "gps_low_nacp_count": gps_low_nacp_count,
            "gps_checked_count": gps_checked_count,
            "vessels": kodis_vessels,
            "ocean_observation": kodis_ocean_obs,
            "earthquakes": seismic_events,
        },
        "updated_at": now_utc.isoformat().replace("+00:00", "Z"),
        "cached": False,
    }

    if transport is None:
        with _CACHE_LOCK:
            _SIGNAL_CACHE[cache_key] = (time.monotonic(), result)

    return result
