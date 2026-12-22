from pathlib import Path

import pytest

from app import health_config
from app.health_config import (
    HealthConfigError,
    StoredSleepCache,
    WearableConfig,
    auth_path,
    clear_xiaomi_credentials,
    key_path,
    load_sleep_cache,
    load_wearable_config,
    load_xiaomi_credentials,
    mask_user_id,
    save_sleep_cache,
    save_wearable_config,
    save_xiaomi_credentials,
    sleep_cache_path,
    wearable_secrets,
)


@pytest.fixture(autouse=True)
def isolated_health_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(health_config, "DATA_ROOT", tmp_path)
    return tmp_path


def test_load_wearable_config_default_creates_no_files(tmp_path: Path) -> None:
    cfg = load_wearable_config()
    assert cfg.enabled is False
    assert cfg.region == "cn"
    # 默认读取不应创建目录或任何持久化文件。
    assert list(tmp_path.iterdir()) == []


def test_save_and_reload_wearable_config_and_invalid_region() -> None:
    saved = save_wearable_config(enabled=True, region="sg")
    assert saved == WearableConfig(enabled=True, region="sg")
    assert load_wearable_config() == WearableConfig(enabled=True, region="sg")

    for bad_region in ("../sg", "sg/eu", "cn!@#"):
        with pytest.raises(HealthConfigError):
            save_wearable_config(enabled=True, region=bad_region)


def test_xiaomi_credentials_fernet_round_trip_and_no_plaintext() -> None:
    pass_token = "pt-ultra-secret-token-abcdef123456"
    user_id = "1234567890"
    save_xiaomi_credentials(user_id=user_id, pass_token=pass_token, region="sg")

    assert auth_path().exists()
    assert key_path().exists()
    raw_auth = auth_path().read_text(encoding="utf-8")
    # 凭据文件使用 Fernet 加密，不得包含明文 pass_token 或 user_id。
    assert pass_token not in raw_auth
    assert user_id not in raw_auth

    loaded = load_xiaomi_credentials()
    assert loaded is not None
    assert loaded.user_id == user_id
    assert loaded.pass_token == pass_token
    assert loaded.region == "sg"


def test_clear_xiaomi_credentials_removes_auth_and_cache() -> None:
    save_xiaomi_credentials(
        user_id="1234567890",
        pass_token="pt-to-be-cleared-123456",
        region="cn",
    )
    save_sleep_cache(
        StoredSleepCache(
            last_synced_at="2026-12-22T00:00:00Z",
            records=[{"id": "mi:sleep:1", "local_date": "2026-12-22"}],
        )
    )
    assert auth_path().exists()
    assert sleep_cache_path().exists()

    clear_xiaomi_credentials()
    assert not auth_path().exists()
    assert not sleep_cache_path().exists()
    assert load_xiaomi_credentials() is None
    assert load_sleep_cache() == StoredSleepCache()


def test_sleep_cache_default_and_round_trip() -> None:
    assert load_sleep_cache() == StoredSleepCache()
    assert not sleep_cache_path().exists()

    expected = StoredSleepCache(
        last_synced_at="2026-12-22T01:30:00Z",
        records=[{"id": "mi:sleep:u1:100", "local_date": "2026-12-22"}],
    )
    save_sleep_cache(expected)
    assert load_sleep_cache() == expected


def test_wearable_secrets_includes_high_entropy_dedupes_and_excludes_short_and_ids() -> None:
    pass_token = "pass-token-secret-xyz-999"
    runtime_ssec = "runtime-ssec-abcdef123456"
    save_xiaomi_credentials(user_id="1234567890", pass_token=pass_token, region="cn")
    fernet_key = key_path().read_bytes().decode("utf-8").strip()

    secrets = wearable_secrets(
        runtime_secrets=[
            pass_token,
            runtime_ssec,
            runtime_ssec,
            "short",
            "12345678901",
            "123456789",
        ]
    )

    assert fernet_key in secrets
    assert pass_token in secrets
    assert runtime_ssec in secrets
    assert len(secrets) == len(set(secrets))
    assert list(secrets).count(pass_token) == 1
    assert list(secrets).count(runtime_ssec) == 1
    assert "short" not in secrets
    assert "12345678901" not in secrets
    assert "123456789" not in secrets
    assert "1234567890" not in secrets


@pytest.mark.parametrize(
    ("raw_id", "expected"),
    [
        ("", "***"),
        ("1234", "***"),
        ("12345", "1***"),
        ("123456", "123*56"),
        ("1234567890", "123*****90"),
        ("  1234567890  ", "123*****90"),
    ],
)
def test_mask_user_id_short_and_long(raw_id: str, expected: str) -> None:
    assert mask_user_id(raw_id) == expected
