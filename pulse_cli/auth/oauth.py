from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import resources
from string import Template
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from pulse_cli import __version__
from pulse_cli.errors import PulseCliError

DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
CLIENT_ID = "pulse-cli"
SCOPE = "keys:create"
BROWSER_LOGIN_TIMEOUT_SECONDS = 300
_CALLBACK_PATH = "/callback"
_CALLBACK_PAGE = Template(
    resources.files("pulse_cli.auth").joinpath("callback.html").read_text(encoding="utf-8")
)
_CALLBACK_TEXT = {
    "success": ("You're signed in", "Return to your terminal. You can close this tab."),
    "cancelled": ("Sign-in cancelled", "Nothing was connected. You can close this tab."),
    "failed": ("Sign-in failed", "Check your terminal for details."),
}


def _callback_page(params: dict[str, str]) -> bytes:
    if "code" in params:
        outcome = "success"
    elif params.get("error") == "access_denied":
        outcome = "cancelled"
    else:
        outcome = "failed"
    title, message = _CALLBACK_TEXT[outcome]
    return _CALLBACK_PAGE.substitute(outcome=outcome, title=title, message=message).encode()


_HEADERS = {"user-agent": f"pulse-cli/{__version__}", "Pulse-Version": "2", "X-Pulse-Source": "cli"}


def _post(url: str, data: dict) -> httpx.Response:
    try:
        return httpx.post(url, data=data, headers=_HEADERS, timeout=30.0)
    except httpx.RequestError as exc:
        raise PulseCliError(f"could not reach {url}: {exc}") from exc


class _CallbackServer(HTTPServer):
    params: dict[str, str] | None = None
    expected_state = ""


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer
    timeout = 5

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path != _CALLBACK_PATH or params.get("state") != self.server.expected_state:
            self.send_error(404)
            return
        self.server.params = params
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(_callback_page(params))

    def log_message(self, *args: Any) -> None:
        pass


def browser_login(
    platform_url: str,
    open_browser: Callable[[str], object],
    *,
    timeout: float = BROWSER_LOGIN_TIMEOUT_SECONDS,
) -> dict:
    """Authorization code + PKCE on a loopback redirect. Returns the token response."""
    base = platform_url.rstrip("/")
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")

    try:
        server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
    except OSError as exc:
        raise PulseCliError(
            f"could not listen on 127.0.0.1 ({exc}) — run `pulse login --device` instead"
        ) from exc
    with server:
        server.expected_state = secrets.token_urlsafe(32)
        server.timeout = 1
        redirect_uri = f"http://127.0.0.1:{server.server_port}{_CALLBACK_PATH}"
        query = urlencode(
            {
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": redirect_uri,
                "scope": SCOPE,
                "state": server.expected_state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        open_browser(f"{base}/api/v1/oauth/authorize?{query}")
        deadline = time.monotonic() + timeout
        while server.params is None and time.monotonic() < deadline:
            server.handle_request()
        params = server.params

    if params is None:
        raise PulseCliError(
            "login timed out waiting for the browser — run `pulse login` again, "
            "or `pulse login --device` if this machine has no browser"
        )
    if params.get("error") == "access_denied":
        raise PulseCliError("login request was denied in the browser")
    if "code" not in params:
        raise PulseCliError(f"login failed: {params.get('error') or 'no code returned'}")

    resp = _post(
        f"{base}/api/v1/oauth/token",
        {
            "grant_type": "authorization_code",
            "code": params["code"],
            "code_verifier": verifier,
            "client_id": CLIENT_ID,
            "redirect_uri": redirect_uri,
        },
    )
    if not resp.is_success:
        raise PulseCliError(f"token request failed (HTTP {resp.status_code}): {resp.text[:200]}")
    return resp.json()


def device_authorization(platform_url: str) -> dict:
    """Start the flow; returns device_code, user_code, verification URIs, interval."""
    resp = _post(
        f"{platform_url.rstrip('/')}/api/v1/oauth/device/authorization",
        {"client_id": CLIENT_ID, "scope": SCOPE},
    )
    if not resp.is_success:
        raise PulseCliError(
            f"device authorization failed (HTTP {resp.status_code}): {resp.text[:200]}"
        )
    return resp.json()


def poll_for_tokens(
    platform_url: str,
    device_code: str,
    *,
    interval: int = 5,
    expires_in: int = 600,
) -> dict:
    """Poll the token endpoint until approval. Returns the token response."""
    token_url = f"{platform_url.rstrip('/')}/api/v1/oauth/token"
    deadline = time.monotonic() + expires_in
    wait = max(interval, 1)
    while time.monotonic() < deadline:
        time.sleep(wait)
        resp = _post(
            token_url,
            {"grant_type": DEVICE_GRANT_TYPE, "device_code": device_code, "client_id": CLIENT_ID},
        )
        body: Any = {}
        try:
            body = resp.json()
        except Exception:
            pass
        if resp.is_success:
            return body
        error = body.get("error") if isinstance(body, dict) else None
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            wait += 5
            continue
        if error == "access_denied":
            raise PulseCliError("login request was denied in the browser")
        if error == "expired_token":
            break
        raise PulseCliError(f"token request failed (HTTP {resp.status_code}): {resp.text[:200]}")
    raise PulseCliError(
        "login code expired before it was approved — run `pulse login --device` again"
    )


def key_id(api_key: str) -> str:
    """How the platform names a key after creation: sha256 of the string."""
    return hashlib.sha256(api_key.encode()).hexdigest()


class MintedKey(NamedTuple):
    api_key: str
    expires_at: str | None


def key_name() -> str:
    host = "".join(c for c in socket.gethostname().split(".")[0] if "!" <= c <= "~")[:40]
    return " ".join(part for part in ("pulse-cli", host, secrets.token_hex(4)) if part)


def mint_api_key(platform_url: str, access_token: str) -> MintedKey:
    """Create this device's own API key; the create response is the one place the key appears."""
    try:
        resp = httpx.post(
            f"{platform_url.rstrip('/')}/api/v1/keys",
            json={"key_name": key_name(), "source": "cli"},
            headers={**_HEADERS, "authorization": f"Bearer {access_token}"},
            timeout=30.0,
        )
    except httpx.RequestError as exc:
        raise PulseCliError(f"could not create an API key: {exc}") from exc
    if not resp.is_success:
        raise PulseCliError(
            f"failed to create an API key (HTTP {resp.status_code}): {resp.text[:200]}"
        )
    body = resp.json() or {}
    if not body.get("api_key"):
        raise PulseCliError("the platform created a key but did not return it")
    return MintedKey(body["api_key"], body.get("expires_at"))


def delete_api_key(platform_url: str, api_key: str) -> None:
    """Delete the key this CLI minted, authenticating with the key itself."""
    try:
        resp = httpx.delete(
            f"{platform_url.rstrip('/')}/api/v1/keys/{key_id(api_key)}",
            headers={**_HEADERS, "x-api-key": api_key},
            timeout=30.0,
        )
    except httpx.RequestError as exc:
        raise PulseCliError(f"could not delete the API key: {exc}") from exc
    if not resp.is_success and resp.status_code not in (401, 404):
        raise PulseCliError(
            f"failed to delete the API key (HTTP {resp.status_code}): {resp.text[:200]}"
        )
