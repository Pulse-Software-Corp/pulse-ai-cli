from __future__ import annotations

import hashlib
import importlib
import itertools
from types import SimpleNamespace

import httpx
import pytest

from pulse_cli.auth import oauth
from pulse_cli.errors import PulseCliError

PLATFORM = "https://platform.test"


class _Http:
    def __init__(self, response: httpx.Response):
        self.response = response
        self.calls: list[tuple[str, str, dict]] = []

    def post(self, url, json=None, headers=None, **_):
        self.calls.append(("POST", url, {"json": json, "headers": headers}))
        return self.response

    def delete(self, url, headers=None, **_):
        self.calls.append(("DELETE", url, {"headers": headers}))
        return self.response

    RequestError = httpx.RequestError


def test_login_mints_a_cli_key_and_returns_the_string_once(monkeypatch):
    created = {"api_key": "minted-key", "key_id": "x" * 64, "expires_at": "2027-02-08T12:00:00Z"}
    http = _Http(httpx.Response(201, json=created))
    monkeypatch.setattr(oauth, "httpx", http)
    monkeypatch.setattr(oauth.secrets, "token_hex", lambda size: "abcd1234")
    monkeypatch.setattr(oauth.socket, "gethostname", lambda: "build-box")

    minted = oauth.mint_api_key(PLATFORM, "access-token")
    assert minted == ("minted-key", "2027-02-08T12:00:00Z")
    [(method, url, call)] = http.calls
    assert (method, url) == ("POST", f"{PLATFORM}/api/v1/keys")
    assert call["json"] == {"key_name": "pulse-cli build-box abcd1234", "source": "cli"}
    assert call["headers"]["authorization"] == "Bearer access-token"


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("build-box", "pulse-cli build-box abcd1234"),
        ("workstation.local", "pulse-cli workstation abcd1234"),
        ("café-ü.corp.example", "pulse-cli caf- abcd1234"),
        ("東京.example", "pulse-cli abcd1234"),
        ("", "pulse-cli abcd1234"),
        (".local", "pulse-cli abcd1234"),
        ("h" * 300, f"pulse-cli {'h' * 40} abcd1234"),
    ],
)
def test_a_login_key_names_the_machine_it_was_made_on(monkeypatch, host, name):
    monkeypatch.setattr(oauth.secrets, "token_hex", lambda size: "abcd1234")
    monkeypatch.setattr(oauth.socket, "gethostname", lambda: host)
    assert oauth.key_name() == name and len(name) <= 100


def test_login_fails_loudly_when_the_key_is_not_returned(monkeypatch):
    monkeypatch.setattr(oauth, "httpx", _Http(httpx.Response(201, json={"key_id": "x" * 64})))
    with pytest.raises(PulseCliError, match="did not return it"):
        oauth.mint_api_key(PLATFORM, "t")


def test_logout_deletes_by_key_id_with_the_key_itself(monkeypatch):
    http = _Http(httpx.Response(204))
    monkeypatch.setattr(oauth, "httpx", http)

    oauth.delete_api_key(PLATFORM, "minted-key")
    [(method, url, call)] = http.calls
    assert method == "DELETE"
    assert url == f"{PLATFORM}/api/v1/keys/{hashlib.sha256(b'minted-key').hexdigest()}"
    assert "minted-key" not in url
    assert call["headers"]["x-api-key"] == "minted-key"


@pytest.mark.parametrize("status", [401, 404])
def test_logout_treats_an_already_deleted_key_as_gone(monkeypatch, status):
    monkeypatch.setattr(oauth, "httpx", _Http(httpx.Response(status, json={"detail": "nope"})))
    oauth.delete_api_key(PLATFORM, "minted-key")


def test_logout_reports_a_key_the_platform_refused_to_delete(monkeypatch):
    refused = httpx.Response(403, json={"detail": "Admin access required"})
    monkeypatch.setattr(oauth, "httpx", _Http(refused))
    with pytest.raises(PulseCliError, match="HTTP 403"):
        oauth.delete_api_key(PLATFORM, "minted-key")


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSE_CONFIG_DIR", str(tmp_path / ".pulse"))
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    import pulse_cli.config as config

    config = importlib.reload(config)
    monkeypatch.setattr(config, "_KEYRING_OK", False)
    return config


def test_only_a_minted_key_is_marked_for_deletion(config):
    config.save_api_key("minted-key", minted_on=PLATFORM)
    assert config.stored_api_key() == ("minted-key", PLATFORM)
    config.save_api_key("pasted-key")
    assert config.stored_api_key() == ("pasted-key", None)
    config.save_api_key("minted-again", minted_on=PLATFORM)
    assert config.clear_api_key() is True
    assert config.stored_api_key() == (None, None)


class _Engine:
    ok = True

    def __init__(self, key, url):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def check_key(self):
        if not self.ok:
            raise PulseCliError("engine refused the key")


_FLOWS = {"browser": "_browser_login", "device": "_device_flow_login"}


@pytest.fixture(params=_FLOWS)
def cli(config, monkeypatch, request):
    from pulse_cli.commands import account

    deleted: list[tuple[str, str]] = []
    minted = (f"minted-{n}" for n in itertools.count(1))
    fake = SimpleNamespace(deleted=deleted, config=config, logout=account.logout, expires_at=None)
    monkeypatch.setattr(account, "PulseClient", _Engine)
    monkeypatch.setattr(_Engine, "ok", True)
    for helper in _FLOWS.values():
        monkeypatch.setattr(account, helper, lambda purl: pytest.fail("the other login flow ran"))
    monkeypatch.setattr(
        account, _FLOWS[request.param], lambda purl: oauth.MintedKey(next(minted), fake.expires_at)
    )
    monkeypatch.setattr(oauth, "delete_api_key", lambda purl, key: deleted.append((purl, key)))

    def login(api_key=None, base_url=None):
        account.login(
            api_key=api_key,
            base_url=base_url,
            platform_url=None,
            web=True,
            device=request.param == "device",
        )

    fake.login = login
    return fake


def test_each_login_flow_mints_with_its_own_access_token(monkeypatch):
    from pulse_cli.commands import account

    monkeypatch.setattr(account.webbrowser, "open", lambda url: None)
    monkeypatch.setattr(oauth, "browser_login", lambda purl, open_browser: {"access_token": "at-1"})
    device = {"verification_uri": "u", "user_code": "c", "device_code": "d"}
    monkeypatch.setattr(oauth, "device_authorization", lambda purl: device)
    monkeypatch.setattr(oauth, "poll_for_tokens", lambda *_, **__: {"access_token": "at-2"})
    monkeypatch.setattr(oauth, "mint_api_key", lambda purl, token: f"{purl} {token}")
    assert account._browser_login(PLATFORM) == f"{PLATFORM} at-1"
    assert account._device_flow_login(PLATFORM) == f"{PLATFORM} at-2"


def test_a_new_login_deletes_the_device_key_it_replaces(cli):
    cli.login()
    assert cli.deleted == []
    cli.login()
    assert cli.deleted == [(cli.config.DEFAULT_PLATFORM_URL, "minted-1")]
    cli.login(api_key="pasted-key")
    assert [key for _, key in cli.deleted] == ["minted-1", "minted-2"]
    assert cli.config.stored_api_key() == ("pasted-key", None)

    cli.login()
    assert [key for _, key in cli.deleted] == ["minted-1", "minted-2"]
    assert cli.config.stored_api_key() == ("minted-3", cli.config.DEFAULT_PLATFORM_URL)


def test_a_failed_login_deletes_the_key_it_minted_and_keeps_the_stored_one(cli, monkeypatch):
    cli.login()
    monkeypatch.setattr(_Engine, "ok", False)
    with pytest.raises(SystemExit):
        cli.login()
    assert [key for _, key in cli.deleted] == ["minted-2"]
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)


def test_logout_deletes_the_stored_device_key_even_with_pulse_api_key_set(cli, monkeypatch):
    cli.login()
    monkeypatch.setenv("PULSE_API_KEY", "ci-key")
    cli.logout()
    assert [key for _, key in cli.deleted] == ["minted-1"]
    assert cli.config.stored_api_key() == (None, None)


def test_logout_only_forgets_a_pasted_key(cli):
    cli.login(api_key="pasted-key")
    cli.logout()
    assert cli.deleted == []
    assert cli.config.stored_api_key() == (None, None)


class _Keychain:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}
        self.delete_fails = False
        self.get_fails = False

    def get_password(self, service, user):
        if self.get_fails:
            raise RuntimeError("keychain locked")
        return self.store.get((service, user))

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def delete_password(self, service, user):
        if self.delete_fails:
            raise RuntimeError("keychain locked")
        del self.store[(service, user)]


@pytest.fixture
def keychain(config, monkeypatch):
    chain = _Keychain()
    monkeypatch.setattr(config, "keyring", chain, raising=False)
    monkeypatch.setattr(config, "_KEYRING_OK", True)
    return chain


def test_a_key_the_keychain_kept_is_still_deleted_by_a_later_logout(cli, keychain):
    cli.login()
    keychain.delete_fails = True
    cli.logout()
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)

    keychain.delete_fails = False
    cli.logout()
    assert [key for _, key in cli.deleted] == ["minted-1", "minted-1"]
    assert cli.config.stored_api_key() == (None, None)


@pytest.mark.usefixtures("keychain")
def test_a_login_with_a_keychain_keeps_a_key_the_user_put_in_the_settings_file(cli):
    cli.config._write_file({"api_key": "users-own-key"})
    cli.login()
    cli.login()
    assert cli.config._read_file()["api_key"] == "users-own-key"
    assert cli.config.stored_api_key() == ("minted-2", cli.config.DEFAULT_PLATFORM_URL)
    assert [key for _, key in cli.deleted] == ["minted-1"]


def test_a_logout_the_keychain_refuses_changes_nothing_and_says_so(cli, keychain, capsys):
    cli.config._write_file({"api_key": "users-own-key"})
    cli.login()
    keychain.delete_fails = True
    cli.logout()
    assert "Could not remove the stored API key" in capsys.readouterr().out
    assert cli.config.load().api_key == "minted-1"
    assert cli.config._read_file()["api_key"] == "users-own-key"
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)

    keychain.delete_fails = False
    cli.logout()
    assert "Logged out." in capsys.readouterr().out
    assert cli.config.load().api_key is None


@pytest.mark.usefixtures("keychain")
def test_a_login_with_a_keychain_drops_the_device_key_it_stored_in_plain_text(cli, monkeypatch):
    monkeypatch.setattr(cli.config, "_KEYRING_OK", False)
    cli.login()
    monkeypatch.setattr(cli.config, "_KEYRING_OK", True)
    cli.login()
    assert "api_key" not in cli.config._read_file()
    assert cli.config.stored_api_key() == ("minted-2", cli.config.DEFAULT_PLATFORM_URL)
    assert [key for _, key in cli.deleted] == ["minted-1"]


def test_logout_survives_a_keychain_it_cannot_read(cli, keychain, capsys):
    cli.login()
    keychain.get_fails = True
    with pytest.raises(SystemExit):
        cli.logout()
    assert cli.deleted == []
    assert "could not read the OS keychain" in capsys.readouterr().err

    keychain.get_fails = False
    cli.logout()
    assert [key for _, key in cli.deleted] == ["minted-1"]
    assert cli.config.stored_api_key() == (None, None)


@pytest.mark.usefixtures("keychain")
def test_logout_without_a_keychain_keeps_the_marker_of_a_key_stored_there(cli, monkeypatch):
    cli.login()
    monkeypatch.setattr(cli.config, "_KEYRING_OK", False)
    with pytest.raises(SystemExit):
        cli.logout()
    assert cli.deleted == []

    monkeypatch.setattr(cli.config, "_KEYRING_OK", True)
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)
    cli.logout()
    assert [key for _, key in cli.deleted] == ["minted-1"]
    assert cli.config.stored_api_key() == (None, None)


@pytest.mark.usefixtures("keychain")
def test_login_without_a_keychain_refuses_to_orphan_the_device_key_stored_there(
    cli, monkeypatch, capsys
):
    cli.login()
    monkeypatch.setattr(cli.config, "_KEYRING_OK", False)
    for api_key in (None, "pasted-key"):
        with pytest.raises(SystemExit):
            cli.login(api_key=api_key)
    assert "keychain is unavailable" in capsys.readouterr().err
    assert cli.deleted == []

    monkeypatch.setattr(cli.config, "_KEYRING_OK", True)
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)
    cli.login()
    assert [key for _, key in cli.deleted] == ["minted-1"]


def test_a_config_write_failure_deletes_the_new_key_and_keeps_the_stored_one(
    cli, keychain, monkeypatch
):
    cli.login()

    def fail_write(_values):
        raise OSError("disk full")

    monkeypatch.setattr(cli.config, "_write_file", fail_write)
    with pytest.raises(SystemExit):
        cli.login()
    assert [key for _, key in cli.deleted] == ["minted-2"]
    assert keychain.get_password(cli.config.KEYRING_SERVICE, cli.config.KEYRING_USER) == "minted-1"
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)


def test_a_settings_write_failure_still_deletes_the_replaced_key(cli, monkeypatch):
    cli.login()

    def fail_settings(**_):
        raise OSError("disk full")

    monkeypatch.setattr(cli.config, "save_settings", fail_settings)
    with pytest.raises(OSError):
        cli.login(base_url="https://engine.test")
    assert [key for _, key in cli.deleted] == ["minted-1"]
    assert cli.config.stored_api_key() == ("minted-2", cli.config.DEFAULT_PLATFORM_URL)


def test_a_key_the_keychain_refused_leaves_the_stored_key_and_marker(cli, keychain, monkeypatch):
    cli.login()

    def refuse(*_):
        raise RuntimeError("keychain locked")

    monkeypatch.setattr(keychain, "set_password", refuse)
    with pytest.raises(SystemExit):
        cli.login()
    with pytest.raises(SystemExit):
        cli.login(api_key="pasted-key")
    assert [key for _, key in cli.deleted] == ["minted-2"]
    assert cli.config.stored_api_key() == ("minted-1", cli.config.DEFAULT_PLATFORM_URL)


def test_a_marker_for_another_key_does_not_mark_the_stored_one(cli, keychain):
    cli.login()
    keychain.set_password(cli.config.KEYRING_SERVICE, cli.config.KEYRING_USER, "pasted-key")
    assert cli.config.stored_api_key() == ("pasted-key", None)
    cli.logout()
    assert cli.deleted == []


def test_a_device_key_is_deleted_on_the_platform_that_minted_it(cli, monkeypatch):
    monkeypatch.setenv("PULSE_PLATFORM_URL", PLATFORM)
    cli.login()
    monkeypatch.delenv("PULSE_PLATFORM_URL")
    cli.logout()
    assert cli.deleted == [(PLATFORM, "minted-1")]


def test_an_interrupted_login_deletes_the_key_it_minted(cli, monkeypatch):
    def interrupt(_self):
        raise KeyboardInterrupt

    monkeypatch.setattr(_Engine, "check_key", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.login()
    assert [key for _, key in cli.deleted] == ["minted-1"]
    assert cli.config.stored_api_key() == (None, None)


def test_a_minted_keys_expiry_is_kept_with_it_and_goes_with_it(cli):
    cli.expires_at = "2027-02-08T12:00:00Z"
    cli.login()
    assert cli.config.load().expires_at == "2027-02-08T12:00:00Z"

    cli.login(api_key="minted-1")
    assert cli.config.load().expires_at == "2027-02-08T12:00:00Z"

    cli.login(api_key="pasted-key")
    assert cli.config.load().expires_at is None
    assert "expires_at" not in cli.config._read_file()


def test_an_expired_device_key_is_refused_before_any_call(cli, monkeypatch):
    from pulse_cli.commands import runner

    cli.expires_at = "2020-01-01T00:00:00Z"
    cli.login()
    with pytest.raises(PulseCliError, match=r"expired 2020-01-01T00:00:00Z\. Run `pulse login`"):
        runner.get_client()

    monkeypatch.setenv("PULSE_API_KEY", "ci-key")
    assert cli.config.load().require_api_key() == "ci-key"


def test_a_login_without_a_keychain_says_the_key_is_in_plain_text(cli, capsys):
    cli.login()
    out = capsys.readouterr().out
    assert "stored in plain text" in out
    assert cli.config._read_file()["api_key"] == "minted-1"


def test_login_reports_a_keychain_it_cannot_read_before_minting(cli, keychain, capsys):
    keychain.get_fails = True
    with pytest.raises(SystemExit):
        cli.login()
    assert "could not read the OS keychain" in capsys.readouterr().err
    assert cli.deleted == []
