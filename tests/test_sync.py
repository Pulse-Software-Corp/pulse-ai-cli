import json

import click
import httpx
import pytest
from click.testing import CliRunner

from pulse_cli.api.contract import operations
from pulse_cli.commands import operations as commands
from pulse_cli.errors import PulseCliError


def test_new_operation_and_flags_follow_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    operation = {
        "operationId": "exampleReview",
        "summary": "Review an example",
        "x-fern-sdk-group-name": ["example"],
        "x-fern-sdk-method-name": "review",
        "parameters": [
            {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1}}
        ],
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"review_mode": {"type": "string", "enum": ["fast", "deep"]}},
                        "required": ["review_mode"],
                    }
                }
            }
        },
        "responses": {
            "200": {
                "content": {
                    "application/json": {"schema": {"type": "object", "required": ["score"]}}
                }
            }
        },
    }
    synthetic = operations({"paths": {"/example": {"post": operation}}})
    monkeypatch.setattr(commands, "catalog", lambda: synthetic)
    group = click.Group()
    commands.add_operations(group)

    def unexpected(req: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected {req.method} {req.url}")

    monkeypatch.setattr(
        httpx.Client, "_transport_for_url", lambda self, url: httpx.MockTransport(unexpected)
    )
    monkeypatch.setenv("PULSE_API_KEY", "test")
    monkeypatch.setenv("PULSE_API_URL", "https://engine.test")
    args = ["example", "review", "--review-mode", "fast", "--limit", "3", "--json"]
    preview = CliRunner().invoke(group, [*args, "--dry-run"], catch_exceptions=False)
    assert preview.exit_code == 0 and json.loads(preview.stdout) == [
        {
            "method": "POST",
            "path": "/example",
            "headers": {"Pulse-Version": "2"},
            "query": {"limit": 3},
            "body": {"review_mode": "fast"},
        }
    ]
    with pytest.raises(PulseCliError, match="^This command needs a newer Pulse SDK. Upgrade with"):
        CliRunner().invoke(group, args, catch_exceptions=False)
