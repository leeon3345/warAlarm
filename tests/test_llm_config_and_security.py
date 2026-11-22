"""Unit tests for T14-0 LLM configuration validation, secret redaction, and tinyproxy allowlist."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from war_alarm.config import Settings
from war_alarm.notifier.base import sanitize_error_message

ROOT = Path(__file__).resolve().parents[1]


def test_settings_llm_defaults_are_safe_and_disabled() -> None:
    cfg = Settings()
    assert cfg.llm_enabled is False
    assert cfg.llm_providers == ["gemini"]
    assert cfg.gemini_api_key is None
    assert cfg.gemini_model == "gemini-3.5-flash-lite"
    assert cfg.gemini_api_base_url == "https://generativelanguage.googleapis.com"
    assert cfg.llm_batch_size == 15
    assert cfg.llm_timeout_sec == 15.0
    assert cfg.llm_min_interval_sec == 5.0
    assert cfg.llm_max_daily_requests == 400
    assert cfg.llm_cooldown_sec == 300
    assert cfg.llm_cache_dir == Path("./.cache/llm_classifier")
    assert cfg.llm_cache_ttl_days == 7


def test_settings_llm_enabled_requires_non_blank_gemini_key_and_masks_repr() -> None:
    with pytest.raises(ValidationError, match="gemini_api_key must be provided"):
        Settings(llm_enabled=True)

    with pytest.raises(ValidationError, match="gemini_api_key must be provided"):
        Settings(llm_enabled=True, gemini_api_key="   ")

    cfg = Settings(llm_enabled=True, gemini_api_key="dummy-test-key")
    assert cfg.llm_enabled is True
    assert cfg.gemini_api_key is not None
    assert cfg.gemini_api_key.get_secret_value() == "dummy-test-key"
    assert "dummy-test-key" not in repr(cfg)


def test_settings_gemini_base_url_enforces_https_and_blocks_query_or_credentials() -> None:
    with pytest.raises(ValidationError, match="must use HTTPS"):
        Settings(
            environment="development",
            gemini_api_base_url="http://generativelanguage.googleapis.com",
        )

    with pytest.raises(ValidationError, match="must use HTTPS"):
        Settings(
            environment="production",
            gemini_api_base_url="http://127.0.0.1:9999",
        )

    testing_cfg = Settings(
        environment="testing",
        gemini_api_base_url="http://127.0.0.1:9999",
    )
    assert testing_cfg.gemini_api_base_url == "http://127.0.0.1:9999"

    with pytest.raises(ValidationError, match="query parameters or fragments"):
        Settings(
            gemini_api_base_url="https://generativelanguage.googleapis.com?key=secret123",
        )

    with pytest.raises(ValidationError, match="embedded user credentials"):
        Settings(
            gemini_api_base_url="https://user:pass@generativelanguage.googleapis.com",
        )

    with pytest.raises(ValidationError, match="valid hostname"):
        Settings(gemini_api_base_url="https:///v1/interactions")


def test_settings_llm_providers_validation() -> None:
    with pytest.raises(ValidationError, match="Unsupported LLM provider"):
        Settings(llm_providers=["unknown_provider"])

    with pytest.raises(ValidationError, match="at least one provider"):
        Settings(llm_enabled=True, llm_providers=[])

    with pytest.raises(ValidationError, match="gemini_model must not be empty"):
        Settings(gemini_model="   ")

    groq_only = Settings(llm_enabled=True, llm_providers=["groq"])
    assert groq_only.llm_providers == ["groq"]


def test_sanitize_error_message_redacts_gemini_headers_and_google_key_tokens() -> None:
    synthetic_google_token = "AIza" + "Sy" + ("0" * 33)
    raw = (
        f"HTTP 401 failed with x-goog-api-key: {synthetic_google_token}, "
        f"x-api-key=other_secret_123 and inline {synthetic_google_token} in response"
    )
    cleaned = sanitize_error_message(raw)
    assert cleaned is not None
    assert synthetic_google_token not in cleaned
    assert "other_secret_123" not in cleaned
    assert "x-goog-api-key: ***REDACTED***" in cleaned
    assert "x-api-key= ***REDACTED***" in cleaned
    assert "***REDACTED_GOOGLE_API_KEY***" in cleaned

    unchanged = "Timeout reaching https://generativelanguage.googleapis.com/v1/interactions"
    assert sanitize_error_message(unchanged) == unchanged


def test_tinyproxy_allowlist_permits_gemini_googleapis_domain() -> None:
    allowlist_path = ROOT / "deploy" / "ncp" / "lb-mon" / "tinyproxy" / "allowlist.txt"
    allowlist_text = allowlist_path.read_text(encoding="utf-8")
    assert r"^generativelanguage\.googleapis\.com$" in allowlist_text
