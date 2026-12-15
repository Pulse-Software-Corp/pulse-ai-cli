from __future__ import annotations

import base64
import hashlib
import socket
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from pulse_cli.auth import oauth
from pulse_cli.errors import PulseCliError

PLATFORM = "https://platform.test"


def _browser(redirect: dict[str, str] | None, *, tamper_state: bool = False):
    seen: dict[str, Any] = {}

    def open_browser(url: str) -> bool:
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        seen.update(url=url, query=query)
        if redirect is None:
            return True
        state = "forged" if tamper_state else query["state"]

        def deliver() -> None:
            seen["status"] = httpx.get(
                query["redirect_uri"], params={**redirect, "state": state}
            ).status_code

        threading.Thread(target=deliver, daemon=True).start()
        return True

    return open_browser, seen


@pytest.fixture
def token_requests(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def post(url: str, data: dict) -> httpx.Response:
        calls.append((url, data))
        return httpx.Response(200, json={"access_token": "jwt"})

    monkeypatch.setattr(oauth, "_post", post)
    return calls


def test_exchanges_the_code_with_the_verifier_behind_the_challenge(token_requests):
    open_browser, seen = _browser({"code": "the-code"})

    tokens = oauth.browser_login(PLATFORM, open_browser, timeout=5)

    assert tokens == {"access_token": "jwt"}
    url, data = token_requests[0]
    assert url == f"{PLATFORM}/api/v1/oauth/token"
    digest = hashlib.sha256(data["code_verifier"].encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert seen["query"]["code_challenge"] == challenge
    assert seen["query"]["code_challenge_method"] == "S256"
    assert seen["query"]["scope"] == "keys:create"
    assert data["code"] == "the-code"
    assert data["redirect_uri"] == seen["query"]["redirect_uri"]


@pytest.mark.usefixtures("token_requests")
def test_listens_on_ipv4_loopback_only():
    open_browser, seen = _browser({"code": "the-code"})

    oauth.browser_login(PLATFORM, open_browser, timeout=5)

    redirect = urlsplit(seen["query"]["redirect_uri"])
    assert (redirect.scheme, redirect.hostname, redirect.path) == ("http", "127.0.0.1", "/callback")


def test_a_callback_with_the_wrong_state_is_refused(token_requests):
    open_browser, seen = _browser({"code": "injected"}, tamper_state=True)

    with pytest.raises(PulseCliError, match="timed out"):
        oauth.browser_login(PLATFORM, open_browser, timeout=2)

    assert seen["status"] == 404
    assert token_requests == []


def test_an_idle_connection_does_not_block_the_callback(token_requests, monkeypatch):
    assert oauth._CallbackHandler.timeout is not None
    monkeypatch.setattr(oauth._CallbackHandler, "timeout", 0.2)
    deliver, _ = _browser({"code": "the-code"})
    idle: list[socket.socket] = []

    def open_browser(url: str) -> bool:
        redirect = urlsplit(parse_qs(urlsplit(url).query)["redirect_uri"][0])
        idle.append(socket.create_connection((redirect.hostname, redirect.port)))
        return deliver(url)

    tokens = oauth.browser_login(PLATFORM, open_browser, timeout=5)

    idle[0].close()
    assert tokens == {"access_token": "jwt"}
    assert token_requests[0][1]["code"] == "the-code"


def test_denial_in_the_browser_stops_the_login(token_requests):
    open_browser, _ = _browser({"error": "access_denied"})

    with pytest.raises(PulseCliError, match="denied"):
        oauth.browser_login(PLATFORM, open_browser, timeout=5)

    assert token_requests == []


@pytest.mark.usefixtures("token_requests")
def test_a_browser_that_fails_to_open_still_gets_the_callback():
    deliver, _ = _browser({"code": "the-code"})

    def open_browser(url: str) -> bool:
        deliver(url)
        return False

    tokens = oauth.browser_login(PLATFORM, open_browser, timeout=5)

    assert tokens == {"access_token": "jwt"}


def test_no_loopback_listener_points_at_the_device_flow(monkeypatch):
    def refuse(*_args: Any) -> None:
        raise OSError("Cannot assign requested address")

    monkeypatch.setattr(oauth, "_CallbackServer", refuse)
    opened: list[str] = []

    with pytest.raises(PulseCliError, match="--device"):
        oauth.browser_login(PLATFORM, opened.append, timeout=1)

    assert opened == []


@pytest.mark.parametrize(
    "params,title",
    [
        ({"code": "c"}, "You're signed in"),
        ({"error": "access_denied"}, "Sign-in cancelled"),
        ({"error": "invalid_scope"}, "Sign-in failed"),
    ],
)
def test_the_callback_page_says_how_the_login_ended(params, title):
    assert f"<h1>{title}</h1>".encode() in oauth._callback_page(params)


def test_a_timeout_points_at_the_device_flow():
    with pytest.raises(PulseCliError, match="--device"):
        oauth.browser_login(PLATFORM, lambda _url: False, timeout=1)


def test_a_failed_exchange_is_reported(monkeypatch):
    monkeypatch.setattr(oauth, "_post", lambda _url, _data: httpx.Response(400, text="bad"))
    open_browser, _ = _browser({"code": "the-code"})

    with pytest.raises(PulseCliError, match="HTTP 400"):
        oauth.browser_login(PLATFORM, open_browser, timeout=5)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(
    ("answers", "outcome", "slept"),
    [
        (["authorization_pending", "slow_down", "ok"], {"access_token": "jwt"}, [5, 5, 10]),
        (["authorization_pending", "access_denied"], "denied in the browser", [5, 5]),
        (["authorization_pending"] * 200, "code expired", [5] * 12),
        (["expired_token"], "code expired", [5]),
    ],
)
def test_device_polling_waits_as_told_until_an_answer(
    monkeypatch: pytest.MonkeyPatch, answers: list[str], outcome: Any, slept: list[int]
) -> None:
    clock = _Clock()
    replies = iter(answers)
    monkeypatch.setattr(oauth, "time", clock)

    def post(url: str, data: dict) -> httpx.Response:
        assert url == f"{PLATFORM}/api/v1/oauth/token" and data["device_code"] == "dc"
        error = next(replies)
        if error == "ok":
            return httpx.Response(200, json={"access_token": "jwt"})
        return httpx.Response(400, json={"error": error})

    monkeypatch.setattr(oauth, "_post", post)
    if isinstance(outcome, dict):
        assert oauth.poll_for_tokens(PLATFORM, "dc", interval=5, expires_in=60) == outcome
    else:
        with pytest.raises(PulseCliError, match=outcome):
            oauth.poll_for_tokens(PLATFORM, "dc", interval=5, expires_in=60)
    assert clock.slept == slept
