from __future__ import annotations

import os
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import keyring
import tomlkit

from pulse_cli.auth.oauth import key_id
from pulse_cli.errors import MissingApiKeyError, PulseCliError

CONFIG_DIR = Path(os.environ.get("PULSE_CONFIG_DIR", "~/.pulse")).expanduser()
CONFIG_PATH = CONFIG_DIR / "config.toml"

DEFAULT_API_URL = "https://api.runpulse.com"
DEFAULT_PLATFORM_URL = "https://platform.runpulse.com"
KEYRING_SERVICE = "pulse-cli"
KEYRING_USER = "api_key"

_KEYRING_OK: bool | None = None


def _keyring_available() -> bool:
    global _KEYRING_OK
    if _KEYRING_OK is None:
        try:
            keyring.get_password(KEYRING_SERVICE, "__probe__")
            _KEYRING_OK = keyring.get_keyring().priority > 0
        except Exception:
            _KEYRING_OK = False
    return _KEYRING_OK


@dataclass
class Config:
    api_url: str = DEFAULT_API_URL
    platform_url: str = DEFAULT_PLATFORM_URL
    api_key: str | None = field(default=None, repr=False)
    key_source: str = "none"
    expires_at: str | None = None
    keychain_error: str | None = None

    @property
    def expired(self) -> bool:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.expires_at is not None and self.expires_at <= now

    def require_api_key(self) -> str:
        """The key to call Pulse with; refuses a missing one or a minted one that expired."""
        if not self.api_key and self.keychain_error:
            raise PulseCliError(
                f"Could not read the OS keychain ({self.keychain_error}). "
                "Unlock it and try again, or set PULSE_API_KEY."
            )
        if not self.api_key:
            raise MissingApiKeyError()
        if self.expired:
            raise PulseCliError(
                f"this device's API key expired {self.expires_at}. Run `pulse login` again."
            )
        return self.api_key


def _read_file() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        with open(CONFIG_PATH, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _write_file(values: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = tomlkit.dumps({key: value for key, value in values.items() if value is not None})
    with tempfile.NamedTemporaryFile(
        dir=CONFIG_DIR, mode="w", encoding="utf-8", delete=False
    ) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            tmp.replace(CONFIG_PATH)
        finally:
            tmp.unlink(missing_ok=True)


def load(api_key_override: str | None = None, api_url_override: str | None = None) -> Config:
    data = _read_file()
    cfg = Config(
        api_url=api_url_override
        or os.environ.get("PULSE_API_URL")
        or data.get("api_url", DEFAULT_API_URL),
        platform_url=os.environ.get("PULSE_PLATFORM_URL")
        or data.get("platform_url", DEFAULT_PLATFORM_URL),
    )

    if api_key_override:
        cfg.api_key, cfg.key_source = api_key_override, "flag"
    elif os.environ.get("PULSE_API_KEY"):
        cfg.api_key, cfg.key_source = os.environ["PULSE_API_KEY"], "env"
    elif _keyring_available() and (k := _keychain_key(cfg)):
        cfg.api_key, cfg.key_source = k, "keyring"
    elif data.get("api_key") and not cfg.keychain_error:
        cfg.api_key, cfg.key_source = data["api_key"], "file"
    if cfg.key_source in ("keyring", "file") and data.get("minted") == key_id(cfg.api_key or ""):
        cfg.expires_at = data.get("expires_at")

    return cfg


def _keychain_key(cfg: Config) -> str | None:
    try:
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception as exc:
        cfg.keychain_error = str(exc) or type(exc).__name__
        return None


def stored_api_key() -> tuple[str | None, str | None]:
    """The stored key, ignoring overrides, and the platform `pulse login` minted it on, if any."""
    data = _read_file()
    key = keyring.get_password(KEYRING_SERVICE, KEYRING_USER) if _keyring_available() else None
    key = key or data.get("api_key")
    if key and data.get("minted") == key_id(key):
        return key, data.get("minted_on")
    return key, None


def ensure_keychain_reachable() -> None:
    """Refuse when an unreadable keychain may hold the minted key, which only it can delete."""
    if _keyring_available():
        return
    data = _read_file()
    minted, key = data.get("minted"), data.get("api_key")
    if minted and not (key and key_id(key) == minted):
        raise PulseCliError(
            "the OS keychain is unavailable and may still hold this device's API key. "
            "Fix the keychain and run `pulse logout`, or delete the key under API Keys in the "
            f"dashboard and remove the `minted` lines from {CONFIG_PATH}."
        )


def save_api_key(
    api_key: str, *, minted_on: str | None = None, expires_at: str | None = None
) -> str:
    data = _read_file()
    new = dict(data)
    if minted_on:
        if new.get("minted") != key_id(api_key):
            new.pop("expires_at", None)
        new["minted"], new["minted_on"] = key_id(api_key), minted_on
        if expires_at:
            new["expires_at"] = expires_at
    else:
        _drop_marker(new)
    if _keyring_available():
        if (file_key := data.get("api_key")) and data.get("minted") == key_id(file_key):
            del new["api_key"]
        _write_file(new)
        try:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USER, api_key)
        except BaseException:
            _write_file(data)
            raise
        return "keyring"
    new["api_key"] = api_key
    _write_file(new)
    return "file"


def _drop_marker(data: dict) -> None:
    for name in ("minted", "minted_on", "expires_at"):
        data.pop(name, None)


def save_settings(api_url: str | None = None, platform_url: str | None = None) -> None:
    data = _read_file()
    if api_url:
        data["api_url"] = api_url
    if platform_url:
        data["platform_url"] = platform_url
    _write_file(data)


def clear_api_key() -> bool:
    removed = False
    if _keyring_available():
        try:
            if keyring.get_password(KEYRING_SERVICE, KEYRING_USER):
                keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
                removed = True
        except Exception:
            return False
    data = _read_file()
    new = dict(data)
    file_key = new.pop("api_key", None)
    if _keyring_available() or (file_key and new.get("minted") == key_id(file_key)):
        _drop_marker(new)
    if new != data:
        _write_file(new)
    return removed or file_key is not None


def redact(key: str | None) -> str:
    if not key:
        return "<none>"
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}…{key[-4:]}"
