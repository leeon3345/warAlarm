"""Safe HTTP fetcher with strict timeouts and streaming size limits (T02).

Enforces Blueprint Section 3.2 and Section 4.1:
- Explicit connect and read timeouts (defaults: 3s connect, 10s read)
- Maximum response body limit (default: 2 MB) with early streaming abort
- Conditional HTTP requests using ETag / Last-Modified
- Structured error handling: timeouts, 429 with Retry-After, 401/403, 404, 5xx
"""

from __future__ import annotations

from email.utils import parsedate_to_datetime
import shutil
import subprocess
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from war_alarm.collector.base import CollectorTarget, HTTPResponsePayload
from war_alarm.config import Settings, get_settings
from war_alarm.domain.enums import CollectionFailureType

DEFAULT_USER_AGENT = "WarAlarm-OSINT-Collector/0.1.0 (+https://github.com/leeon3345/warAlarm)"
_CURL_FALLBACK_HOSTS: frozenset[str] = frozenset({
    "news.un.org",
})


def _try_curl_fallback_for_cdn_feed(
    target: CollectorTarget,
    *,
    request_headers: dict[str, str],
    timeout_sec: float,
    max_bytes: int,
) -> HTTPResponsePayload | None:
    """Fallback via system curl (HTTP/2 + libcurl TLS) for official feeds whose CDN blocks Python httpx TLS."""
    try:
        parsed = urlsplit(target.url)
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if parsed.scheme.lower() != "https" or host not in _CURL_FALLBACK_HOSTS:
        return None
    curl_bin = shutil.which("curl")
    if not curl_bin:
        return None
    max_time = str(max(5, int(round(timeout_sec))))
    cmd = [
        curl_bin,
        "-fsSL",
        "--max-time",
        max_time,
        "-A",
        request_headers.get("User-Agent", DEFAULT_USER_AGENT),
        "-H",
        f"Accept: {request_headers.get('Accept', 'application/rss+xml, application/xml, text/xml, */*')}",
        target.url,
    ]
    try:
        proc = subprocess.run(  # noqa: S603 - strict allowlisted HTTPS URL via system curl binary
            cmd,
            capture_output=True,
            timeout=timeout_sec + 2.0,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    raw_bytes = proc.stdout
    if len(raw_bytes) > max_bytes:
        truncated = _try_truncate_oversized_xml_feed([raw_bytes[:max_bytes]])
        if truncated is None:
            return None
        raw_bytes = truncated
    head_lower = raw_bytes[:2048].lower()
    if not any(tag in head_lower for tag in (b"<rss", b"<feed", b"<rdf:rdf", b"<?xml")):
        return None
    return HTTPResponsePayload(
        status_code=200,
        headers={
            "content-type": "application/rss+xml; charset=utf-8",
            "x-war-alarm-transport": "curl-fallback",
        },
        content_bytes=raw_bytes,
        etag=target.etag,
        last_modified=target.last_modified,
    )


def _try_truncate_oversized_xml_feed(chunks: list[bytes]) -> bytes | None:
    """Safely close a streamed RSS/Atom document at the last complete entry if truncated at max_bytes."""
    raw = b"".join(chunks)
    if not raw:
        return None
    head_lower = raw[:2048].lower()
    if not any(tag in head_lower for tag in (b"<rss", b"<feed", b"<rdf:rdf")):
        return None

    item_end = raw.rfind(b"</item>")
    if item_end != -1:
        return raw[: item_end + len(b"</item>")] + b"\n</channel></rss>"

    entry_end = raw.rfind(b"</entry>")
    if entry_end != -1:
        return raw[: entry_end + len(b"</entry>")] + b"\n</feed>"

    return None


class HTTPFetchError(Exception):
    """Normalized exception raised by HTTP fetcher with classified failure type."""

    def __init__(
        self,
        *,
        failure_type: CollectionFailureType,
        message: str,
        status_code: int | None = None,
        retry_after_seconds: int | None = None,
        raw_sample: str | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_type = failure_type
        self.message = message
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.raw_sample = raw_sample


def parse_retry_after(header_value: str | None) -> int | None:
    """Parse HTTP Retry-After header into integer seconds (RFC 7231 / RFC 9110)."""
    if not header_value or not header_value.strip():
        return None
    raw = header_value.strip()
    # 1. Delta-seconds
    if raw.isdigit():
        return max(0, int(raw))
    # 2. HTTP-date
    try:
        dt = parsedate_to_datetime(raw)
        delta = (dt.timestamp() - time.time())
        return max(0, int(delta))
    except Exception:
        return None


class SafeHTTPFetcher:
    """Production-grade HTTP client with streaming limits and conditional headers."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        default_headers: dict[str, str] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._transport = transport
        self._default_headers = default_headers or {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        }

    def fetch(self, target: CollectorTarget) -> HTTPResponsePayload:
        """Execute HTTP request against target with timeouts, conditional headers, and streaming limit."""
        connect_timeout = (
            target.http_connect_timeout_sec
            if target.http_connect_timeout_sec is not None
            else self._settings.http_connect_timeout_sec
        )
        read_timeout = (
            target.http_read_timeout_sec
            if target.http_read_timeout_sec is not None
            else self._settings.http_read_timeout_sec
        )
        max_bytes = (
            target.max_response_bytes
            if target.max_response_bytes is not None
            else self._settings.max_response_bytes
        )

        timeout = httpx.Timeout(
            timeout=connect_timeout + read_timeout,
            connect=connect_timeout,
            read=read_timeout,
            write=read_timeout,
        )

        request_headers = dict(self._default_headers)
        if target.etag:
            request_headers["If-None-Match"] = target.etag
        if target.last_modified:
            request_headers["If-Modified-Since"] = target.last_modified
        request_headers.update(target.custom_headers)

        try:
            with httpx.Client(
                transport=self._transport,
                timeout=timeout,
                follow_redirects=True,
                max_redirects=5,
            ) as client:
                with client.stream("GET", target.url, headers=request_headers) as response:
                    status = response.status_code
                    headers_dict = {k.lower(): v for k, v in response.headers.items()}
                    etag = headers_dict.get("etag")
                    last_modified = headers_dict.get("last-modified")

                    # HTTP 304 Not Modified: clean empty payload, preserve conditional tokens
                    if status == 304:
                        return HTTPResponsePayload(
                            status_code=304,
                            headers=headers_dict,
                            content_bytes=b"",
                            etag=etag or target.etag,
                            last_modified=last_modified or target.last_modified,
                        )

                    # HTTP 429 Too Many Requests: extract Retry-After
                    if status == 429:
                        retry_after = parse_retry_after(headers_dict.get("retry-after"))
                        raise HTTPFetchError(
                            failure_type=CollectionFailureType.HTTP_429,
                            message=f"HTTP 429 Too Many Requests from {target.url}",
                            status_code=429,
                            retry_after_seconds=retry_after,
                        )

                    # HTTP 401 / 403 Forbidden / Unauthorized
                    if status in (401, 403):
                        raise HTTPFetchError(
                            failure_type=CollectionFailureType.HTTP_401_403,
                            message=f"HTTP {status} Access Denied from {target.url}",
                            status_code=status,
                        )

                    # HTTP 404 Not Found
                    if status == 404:
                        raise HTTPFetchError(
                            failure_type=CollectionFailureType.HTTP_404,
                            message=f"HTTP 404 Not Found from {target.url}",
                            status_code=404,
                        )

                    # HTTP 5xx Server Errors
                    if 500 <= status < 600:
                        raise HTTPFetchError(
                            failure_type=CollectionFailureType.HTTP_5XX,
                            message=f"HTTP {status} Server Error from {target.url}",
                            status_code=status,
                        )

                    # Any other non-2xx status
                    if status < 200 or status >= 300:
                        raise HTTPFetchError(
                            failure_type=CollectionFailureType.NETWORK_ERROR,
                            message=f"HTTP {status} Unexpected Status Code from {target.url}",
                            status_code=status,
                        )

                    # Read response body under strict size limit
                    chunks: list[bytes] = []
                    total_bytes = 0
                    for chunk in response.iter_bytes(chunk_size=8192):
                        if total_bytes + len(chunk) > max_bytes:
                            remaining = max_bytes - total_bytes
                            if remaining > 0:
                                chunks.append(chunk[:remaining])
                            truncated_feed = _try_truncate_oversized_xml_feed(chunks)
                            if truncated_feed is not None:
                                return HTTPResponsePayload(
                                    status_code=status,
                                    headers=headers_dict,
                                    content_bytes=truncated_feed,
                                    etag=etag,
                                    last_modified=last_modified,
                                )
                            sample = (b"".join(chunks)[:512]).decode("utf-8", errors="replace")
                            raise HTTPFetchError(
                                failure_type=CollectionFailureType.PARSE_ERROR,
                                message=(
                                    f"Response body exceeded maximum allowed limit of "
                                    f"{max_bytes} bytes (received > {total_bytes + len(chunk)} bytes)"
                                ),
                                status_code=status,
                                raw_sample=sample,
                            )
                        total_bytes += len(chunk)
                        chunks.append(chunk)

                    body = b"".join(chunks)
                    return HTTPResponsePayload(
                        status_code=status,
                        headers=headers_dict,
                        content_bytes=body,
                        etag=etag,
                        last_modified=last_modified,
                    )

        except httpx.TimeoutException as exc:
            if self._transport is None:
                fallback = _try_curl_fallback_for_cdn_feed(
                    target,
                    request_headers=request_headers,
                    timeout_sec=connect_timeout + read_timeout,
                    max_bytes=max_bytes,
                )
                if fallback is not None:
                    return fallback
            raise HTTPFetchError(
                failure_type=CollectionFailureType.TIMEOUT,
                message=f"HTTP timeout connecting to or reading from {target.url}: {exc}",
            ) from exc
        except httpx.NetworkError as exc:
            if self._transport is None:
                fallback = _try_curl_fallback_for_cdn_feed(
                    target,
                    request_headers=request_headers,
                    timeout_sec=connect_timeout + read_timeout,
                    max_bytes=max_bytes,
                )
                if fallback is not None:
                    return fallback
            raise HTTPFetchError(
                failure_type=CollectionFailureType.NETWORK_ERROR,
                message=f"Network error connecting to {target.url}: {exc}",
            ) from exc
        except HTTPFetchError as exc:
            if self._transport is None and exc.failure_type in (
                CollectionFailureType.HTTP_404,
                CollectionFailureType.HTTP_401_403,
                CollectionFailureType.TIMEOUT,
                CollectionFailureType.NETWORK_ERROR,
            ):
                fallback = _try_curl_fallback_for_cdn_feed(
                    target,
                    request_headers=request_headers,
                    timeout_sec=connect_timeout + read_timeout,
                    max_bytes=max_bytes,
                )
                if fallback is not None:
                    return fallback
            raise
        except Exception as exc:
            raise HTTPFetchError(
                failure_type=CollectionFailureType.UNKNOWN,
                message=f"Unexpected error fetching {target.url}: {exc}",
            ) from exc
