from __future__ import annotations

import inspect
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs, urlsplit

import httpx
from pulse import Pulse
from pulse.core.api_error import ApiError
from pulse.core.parse_error import ParsingError
from pydantic import BaseModel

from pulse_cli import __version__
from pulse_cli.api.contract import Operation, Schema, catalog, resolve
from pulse_cli.errors import (
    NO_EVALS,
    TRANSIENT,
    UNANSWERED,
    PulseCliError,
    PulseEngineError,
    PulseUnreachableError,
)

NEWER_SDK = "This command needs a newer Pulse SDK. Upgrade with pip install -U pulse-ai."


@dataclass
class Request:
    op: Operation
    path: dict[str, str] = field(default_factory=dict)
    body: Schema = field(default_factory=dict)
    query: Schema = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float | None = None


@dataclass
class Reply:
    data: Any
    cursor: str | None = None


def _uploads(stack: ExitStack, body: Schema) -> Schema:
    def part(filename: str) -> tuple[str, Any]:
        path = Path(filename).expanduser()
        return path.name, stack.enter_context(path.open("rb"))

    values = body.copy()
    if "file" in values:
        values["file"] = part(values["file"])
    if "files" in values:
        values["files"] = [part(name) for name in values["files"]]
    return values


def _seconds(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


def _refusal(status: int, body: Any, headers: Any, req: Request) -> PulseEngineError:
    code = body.get("code") if isinstance(body, dict) else None
    absent = req.op.command[0] == "evals" and code == "ROUTE_NOT_FOUND"
    return PulseEngineError(
        status,
        body,
        headers.get("x-request-id"),
        retry_after=_seconds(headers.get("retry-after")),
        if_match="If-Match" in req.headers,
        note=NO_EVALS if absent else None,
    )


def _problem(exc: ApiError | ParsingError, req: Request) -> PulseEngineError:
    body = exc.body
    if isinstance(body, BaseModel):
        body = body.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return _refusal(exc.status_code or 502, body, exc.headers or {}, req)


def _reply(req: Request, response: httpx.Response, data: Any) -> Reply:
    if response.headers.get("Pulse-Version", "2") != "2":
        raise PulseCliError("Pulse returned a different API version. Check your v2 base URL.")
    contract = req.op.spec["responses"].get(str(response.status_code))
    if contract is None:
        raise PulseCliError(f"Unexpected HTTP {response.status_code} from Pulse API v2.")
    schema = contract.get("content", {}).get("application/json", {}).get("schema")
    if schema:
        shape = resolve(schema)
        if shape.get("type") == "object" and (
            not isinstance(data, dict) or not set(shape.get("required", ())) <= data.keys()
        ):
            raise PulseCliError("Pulse returned an incomplete v2 response.")
        if shape.get("type") == "array" and not isinstance(data, list):
            raise PulseCliError("Expected a list from Pulse API v2.")
    link = response.links.get("next", {}).get("url", "")
    try:
        cursor = parse_qs(urlsplit(link).query).get("cursor", [None])[0]
    except ValueError as exc:
        raise PulseCliError("Pulse returned an invalid pagination link.") from exc
    if isinstance(data, dict) and data.get("has_more"):
        cursor = data.get("next_cursor")
        if not cursor:
            raise PulseCliError("Pulse reported more results without a next cursor.")
    return Reply(data, cursor)


class PulseClient:
    def __init__(
        self, api_key: str, base_url: str, *, transport: httpx.BaseTransport | None = None
    ):
        try:
            version("pulse-python-sdk")
        except PackageNotFoundError:
            pass
        else:
            raise PulseCliError(
                "pulse-python-sdk conflicts with pulse-ai. Use an isolated v2 installation."
            )
        try:
            url = urlsplit(base_url)
            _ = url.port
        except ValueError as exc:
            raise PulseCliError("Invalid --base-url. Check the v2 engine host and port.") from exc
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise PulseCliError(
                "Use an HTTP(S) engine base URL without credentials or query parameters."
            )
        if not api_key.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in api_key):
            raise PulseCliError("Invalid API key. Check PULSE_API_KEY or run `pulse login`.")
        self.http = httpx.Client(transport=transport, follow_redirects=False)
        self.sdk = Pulse(
            api_key=api_key,
            base_url=base_url.rstrip("/"),
            pulse_version="2",
            pulse_source="cli",
            headers={"User-Agent": f"pulse-cli/{__version__}"},
            httpx_client=self.http,
            timeout=120.0,
            max_retries=0,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.http.close()

    def check_key(self) -> None:
        """A scoped key may be valid without permission to read organization usage."""
        try:
            self.send(Request(catalog()[("usage",)]))
        except PulseEngineError as exc:
            if (exc.status_code, exc.code) != (403, "PERMISSION_DENIED"):
                raise

    def _sdk_call(self, req: Request, body: Schema) -> tuple[Callable[..., Any], Schema]:
        target: Any = self.sdk
        for name in req.op.group:
            target = getattr(target, name, None)
        method = getattr(getattr(target, "with_raw_response", None), req.op.method, None)
        if method is None:
            raise PulseCliError(NEWER_SDK)
        params = inspect.signature(method).parameters
        values = {**req.path, **req.query, **({"request": body} if "request" in params else body)}
        kwargs = {key if key in params else f"{key}_": value for key, value in values.items()}
        if not kwargs.keys() <= params.keys():
            raise PulseCliError(NEWER_SDK)
        return method, kwargs

    def _request(self, req: Request, body: Schema) -> httpx.Response:
        method, kwargs = self._sdk_call(req, body)
        options: Any = {"max_retries": 0, "additional_headers": req.headers}
        if req.timeout:
            options["timeout_in_seconds"] = req.timeout
        return method(**kwargs, request_options=options).response

    def send(self, req: Request) -> Reply:
        try:
            with ExitStack() as stack:
                response = self._request(req, _uploads(stack, req.body))
        except ParsingError as exc:
            status = exc.status_code or 0
            if not 200 <= status < 300:
                raise _problem(exc, req) from exc
            return _reply(req, httpx.Response(status, headers=exc.headers), exc.body)
        except ApiError as exc:
            raise _problem(exc, req) from exc
        except httpx.TimeoutException as exc:
            if req.timeout:
                raise PulseCliError(
                    f"Pulse did not answer within {req.timeout:g} seconds. {UNANSWERED}"
                ) from exc
            raise PulseUnreachableError(
                "Pulse timed out. Check the job before submitting again."
            ) from exc
        except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            if req.op.starts_job and not isinstance(exc, httpx.ConnectError):
                raise PulseUnreachableError(f"Lost the connection to Pulse. {UNANSWERED}") from exc
            raise PulseUnreachableError(
                "Could not reach Pulse. Check your network and --base-url."
            ) from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise PulseCliError(
                "Could not reach Pulse. Check your network and --base-url."
            ) from exc
        except (TypeError, ValueError, AttributeError) as exc:
            raise PulseCliError(
                "Invalid response from Pulse. Check the engine URL and v2 SDK."
            ) from exc

        try:
            data = response.json() if response.content else None
        except ValueError as exc:
            if response.status_code not in TRANSIENT:
                raise PulseCliError(
                    f"Expected JSON from Pulse (HTTP {response.status_code}). Check --base-url."
                ) from exc
            data = None
        if not response.is_success:
            raise _refusal(response.status_code, data, response.headers, req)
        return _reply(req, response, data)
