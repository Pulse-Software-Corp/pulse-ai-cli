from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from pulse_cli import config
from pulse_cli.app import cli


@pytest.fixture
def invoke(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable:
    monkeypatch.setenv("PULSE_API_KEY", "pk_cli_contract")
    monkeypatch.setenv("PULSE_API_URL", "https://engine.test")
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config, "_KEYRING_OK", False)

    def run(args: list[str], handler: Callable | None = None, *, stdin: str | None = None):
        def unexpected(req: httpx.Request):
            raise AssertionError(f"Unexpected {req.method} {req.url.path}")

        mock = httpx.MockTransport(handler or unexpected)
        monkeypatch.setattr(httpx.Client, "_transport_for_url", lambda self, url: mock)
        return CliRunner().invoke(cli, args, input=stdin, catch_exceptions=False, prog_name="pulse")

    return run
