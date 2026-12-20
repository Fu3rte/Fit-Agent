import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import health_config
from app.health_config import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_CACHE_TTL_SECONDS,
    ENV_ENABLED,
    ENV_TIMEOUT_SECONDS,
    HealthConfigError,
    HealthConfigStatus,
    HealthNotConfigured,
    clear_health_config,
    load_health_config,
    load_health_config_status,
    mi_health_auth_path,
    mi_health_journal_path,
    mi_health_path,
    save_health_config,
    saved_health_api_key,
    validate_health_base_url,
)

_ENV_KEYS = (
    ENV_BASE_URL,
    ENV_API_KEY,
    ENV_TIMEOUT_SECONDS,
    ENV_CACHE_TTL_SECONDS,
    ENV_ENABLED,
)


@pytest.fixture(autouse=True)
def isolated_health_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(health_config, "DATA_ROOT", tmp_path)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_save_load_status_masking_keep_existing_and_clear() -> None:
    raw_key = "sk-health-1234567890"
    status = save_health_config(
        base_url="  http://127.0.0.1:8787///  ",
        enabled=True,
        timeout_seconds=12.0,
        cache_ttl_seconds=90,
        api_key=raw_key,
    )
    assert status.configured is True
    assert status.source == "file"
    assert status.base_url == "http://127.0.0.1:8787"
    assert status.enabled is True
    assert status.timeout_seconds == 12.0
    assert status.cache_ttl_seconds == 90
    assert status.has_api_key is True
    assert status.api_key_preview == "sk-h...890"
    assert raw_key not in status.model_dump_json()

    reloaded_status = load_health_config_status()
    assert reloaded_status == status
    assert raw_key not in reloaded_status.model_dump_json()

    cfg = load_health_config()
    assert cfg.base_url == "http://127.0.0.1:8787"
    assert cfg.api_key == raw_key
    assert cfg.timeout_seconds == 12.0
    assert cfg.cache_ttl_seconds == 90
    assert raw_key not in repr(cfg)

    # keep_existing_api_key=True preserves stored key when api_key is None
    kept = save_health_config(
        base_url="http://127.0.0.1:9000/",
        enabled=True,
        timeout_seconds=5.0,
        cache_ttl_seconds=30,
        api_key=None,
        keep_existing_api_key=True,
    )
    assert kept.base_url == "http://127.0.0.1:9000"
    assert kept.has_api_key is True
    assert kept.api_key_preview == "sk-h...890"
    assert load_health_config().api_key == raw_key

    # Short key masks completely
    short = save_health_config(
        base_url="http://127.0.0.1:9000",
        api_key="short9",
    )
    assert short.has_api_key is True
    assert short.api_key_preview == "***"
    assert "short9" not in short.model_dump_json()

    # Explicitly saving api_key=None without keep_existing clears the key
    cleared_key = save_health_config(
        base_url="http://127.0.0.1:9000",
        api_key=None,
        keep_existing_api_key=False,
    )
    assert cleared_key.has_api_key is False
    assert cleared_key.api_key_preview is None
    assert load_health_config().api_key is None

    # clear_health_config removes both files and resets status
    cleared = clear_health_config()
    assert cleared == HealthConfigStatus()
    assert not mi_health_path().exists()
    assert not mi_health_auth_path().exists()
    assert not mi_health_journal_path().exists()
    assert load_health_config_status() == HealthConfigStatus()


def test_clear_health_config_unconfigured_and_corrupted() -> None:
    assert clear_health_config() == HealthConfigStatus()

    mi_health_path().write_text("{not-json", encoding="utf-8")
    with pytest.raises(HealthConfigError):
        clear_health_config()
    assert mi_health_path().exists()


def test_journal_recovery_rolls_back_previous_files() -> None:
    save_health_config(
        base_url="http://v1.local:8000",
        timeout_seconds=4.0,
        cache_ttl_seconds=20,
        api_key="v1-secret-key-0001",
    )
    old_settings = mi_health_path().read_text(encoding="utf-8")
    old_auth = mi_health_auth_path().read_text(encoding="utf-8")

    # Simulate partial write followed by crash leaving a journal behind
    mi_health_path().write_text(
        json.dumps(
            {
                "base_url": "http://v2.local:8000",
                "enabled": True,
                "timeout_seconds": 10.0,
                "cache_ttl_seconds": 60,
            }
        ),
        encoding="utf-8",
    )
    mi_health_auth_path().write_text(
        json.dumps({"api_key": "v2-secret-key-9999"}),
        encoding="utf-8",
    )
    mi_health_journal_path().write_text(
        json.dumps({"settings": old_settings, "auth": old_auth}),
        encoding="utf-8",
    )

    recovered = load_health_config_status()
    assert recovered.base_url == "http://v1.local:8000"
    assert recovered.timeout_seconds == 4.0
    assert recovered.cache_ttl_seconds == 20
    assert load_health_config().api_key == "v1-secret-key-0001"
    assert not mi_health_journal_path().exists()

    # Journal with null entries removes leftover files created during interrupted first save
    mi_health_journal_path().write_text(
        json.dumps({"settings": None, "auth": None}),
        encoding="utf-8",
    )
    assert load_health_config_status() == HealthConfigStatus()
    assert not mi_health_path().exists()
    assert not mi_health_auth_path().exists()
    assert not mi_health_journal_path().exists()


@pytest.mark.parametrize(
    "journal_content",
    [
        "{corrupted",
        json.dumps({"settings": "{}"}),
        json.dumps({"settings": 123, "auth": None}),
        json.dumps(["not", "a", "dict"]),
    ],
)
def test_journal_recovery_rejects_corrupted_journal(journal_content: str) -> None:
    mi_health_journal_path().write_text(journal_content, encoding="utf-8")
    with pytest.raises(HealthConfigError):
        load_health_config_status()


def test_interrupted_save_rolls_back_via_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_health_config(
        base_url="http://stable.local:8787",
        timeout_seconds=6.0,
        cache_ttl_seconds=45,
        api_key="stable-key-123456",
    )
    real_replace = health_config._replace
    calls = 0

    def flaky_replace(staged: Path, path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise HealthConfigError("模拟中断")
        real_replace(staged, path)

    monkeypatch.setattr(health_config, "_replace", flaky_replace)

    with pytest.raises(HealthConfigError):
        save_health_config(
            base_url="http://broken.local:8787",
            timeout_seconds=15.0,
            cache_ttl_seconds=120,
            api_key="broken-key-654321",
        )

    assert not mi_health_journal_path().exists()
    cfg = load_health_config()
    assert cfg.base_url == "http://stable.local:8787"
    assert cfg.timeout_seconds == 6.0
    assert cfg.cache_ttl_seconds == 45
    assert cfg.api_key == "stable-key-123456"


def test_env_fallback_only_when_file_missing_and_file_overrides_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_BASE_URL, "http://env.local:9000/")
    monkeypatch.setenv(ENV_API_KEY, "env-secret-key-999")
    monkeypatch.setenv(ENV_TIMEOUT_SECONDS, "12.5")
    monkeypatch.setenv(ENV_CACHE_TTL_SECONDS, "120")
    monkeypatch.setenv(ENV_ENABLED, "true")

    env_status = load_health_config_status()
    assert env_status.configured is True
    assert env_status.source == "env"
    assert env_status.base_url == "http://env.local:9000"
    assert env_status.timeout_seconds == 12.5
    assert env_status.cache_ttl_seconds == 120
    assert env_status.has_api_key is True
    assert env_status.api_key_preview == "env-...999"
    assert "env-secret-key-999" not in env_status.model_dump_json()

    env_cfg = load_health_config()
    assert env_cfg.base_url == "http://env.local:9000"
    assert env_cfg.api_key == "env-secret-key-999"

    # File config completely overrides env (including api_key=None)
    file_status = save_health_config(
        base_url="http://file.local:8787",
        enabled=True,
        timeout_seconds=3.0,
        cache_ttl_seconds=15,
        api_key=None,
    )
    assert file_status.source == "file"
    assert file_status.has_api_key is False
    file_cfg = load_health_config()
    assert file_cfg.base_url == "http://file.local:8787"
    assert file_cfg.api_key is None
    assert file_cfg.timeout_seconds == 3.0
    assert file_cfg.cache_ttl_seconds == 15

    # Clearing file restores env fallback
    clear_health_config()
    assert load_health_config_status().source == "env"


def test_env_validation_and_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_BASE_URL, "ftp://bad-scheme.local")
    with pytest.raises(HealthConfigError):
        load_health_config_status()

    monkeypatch.setenv(ENV_BASE_URL, "http://env.local:8787")
    monkeypatch.setenv(ENV_ENABLED, "maybe")
    with pytest.raises(HealthConfigError):
        load_health_config_status()

    monkeypatch.setenv(ENV_ENABLED, "false")
    assert load_health_config_status().enabled is False
    with pytest.raises(HealthNotConfigured):
        load_health_config()

    monkeypatch.setenv(ENV_ENABLED, "true")
    monkeypatch.setenv(ENV_TIMEOUT_SECONDS, "0.2")
    with pytest.raises(HealthConfigError):
        load_health_config_status()

    monkeypatch.setenv(ENV_TIMEOUT_SECONDS, "8.0")
    monkeypatch.setenv(ENV_CACHE_TTL_SECONDS, "601")
    with pytest.raises(HealthConfigError):
        load_health_config_status()


def test_url_validation_bounds_and_disabled_file() -> None:
    assert validate_health_base_url(" https://health.example.com/ ") == (
        "https://health.example.com"
    )
    for bad_url in ("", "   ", "ftp://health.local", "file:///etc/passwd", "localhost:8787"):
        with pytest.raises(ValueError):
            validate_health_base_url(bad_url)

    with pytest.raises(ValueError):
        validate_health_base_url(123)  # type: ignore[arg-type]

    # Boundary values accepted
    min_status = save_health_config(
        base_url="http://127.0.0.1:8787",
        timeout_seconds=1.0,
        cache_ttl_seconds=0,
    )
    assert min_status.timeout_seconds == 1.0
    assert min_status.cache_ttl_seconds == 0

    max_status = save_health_config(
        base_url="http://127.0.0.1:8787",
        timeout_seconds=25.0,
        cache_ttl_seconds=600,
    )
    assert max_status.timeout_seconds == 25.0
    assert max_status.cache_ttl_seconds == 600

    for bad_timeout in (0.9, 25.1, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            save_health_config(
                base_url="http://127.0.0.1:8787",
                timeout_seconds=bad_timeout,
            )

    for bad_ttl in (-1, 601):
        with pytest.raises(ValidationError):
            save_health_config(
                base_url="http://127.0.0.1:8787",
                cache_ttl_seconds=bad_ttl,
            )

    with pytest.raises(ValidationError):
        save_health_config(
            base_url="http://127.0.0.1:8787",
            api_key="   ",
        )

    disabled = save_health_config(
        base_url="http://127.0.0.1:8787",
        enabled=False,
    )
    assert disabled.configured is True
    assert disabled.enabled is False
    with pytest.raises(HealthNotConfigured):
        load_health_config()


def test_saved_health_api_key_precedence_and_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert saved_health_api_key() is None

    monkeypatch.setenv(ENV_API_KEY, "env-only-key-1234")
    assert saved_health_api_key() == "env-only-key-1234"

    # Existing auth file with null takes precedence over env
    save_health_config(base_url="http://127.0.0.1:8787", api_key=None)
    assert mi_health_auth_path().exists()
    assert saved_health_api_key() is None

    # Existing auth file with key returns file key
    save_health_config(
        base_url="http://127.0.0.1:8787",
        api_key="file-only-key-5678",
    )
    assert saved_health_api_key() == "file-only-key-5678"

    # Corrupted auth file raises HealthConfigError
    mi_health_auth_path().write_text("not-json", encoding="utf-8")
    with pytest.raises(HealthConfigError):
        saved_health_api_key()
