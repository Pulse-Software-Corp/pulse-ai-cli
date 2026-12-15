import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import click
import pytest

from pulse_cli.api import client
from pulse_cli.api.client import PulseClient, Request
from pulse_cli.api.contract import Operation, catalog, document
from pulse_cli.app import cli


def test_command_inventory(invoke: Callable) -> None:
    rows = json.loads(invoke(["routes", "--json"]).stdout)
    paths = document()["paths"]
    assert {(r["method"], r["path"], r["operation_id"]) for r in rows} == {
        (method.upper(), path, op["operationId"])
        for path, ops in paths.items()
        for method, op in ops.items()
    }
    assert len({r["command"] for r in rows}) == len(rows)


@pytest.mark.parametrize("op", catalog().values(), ids=lambda o: o.spec["operationId"])
def test_each_operation_has_an_sdk_method_that_takes_its_whole_request(op: Operation) -> None:
    path = dict.fromkeys(op.params("path"), "id-1")
    query = dict.fromkeys(op.params("query"), "value")
    body = dict.fromkeys(op.fields, "value")
    with PulseClient("pk_cli_contract", "https://engine.test") as session:
        method, _ = session._sdk_call(Request(op, path, body, query), body)
    assert method.__name__ == op.method


def _raw(**methods: Callable) -> SimpleNamespace:
    return SimpleNamespace(with_raw_response=SimpleNamespace(**methods))


def _first_page(*, limit: int | None = None, request_options: Any = None) -> None:
    raise AssertionError(f"Unexpected call with {limit} and {request_options}")


@pytest.mark.parametrize(
    ("sdk", "args"),
    [
        (SimpleNamespace(eval=_raw()), ["evals", "list"]),
        (SimpleNamespace(eval=_raw(list=_first_page)), ["evals", "list", "--cursor", "c-1"]),
    ],
    ids=["no-method", "method-lacks-a-parameter"],
)
def test_an_sdk_without_the_call_asks_for_a_newer_sdk_and_sends_nothing(
    sdk: SimpleNamespace, args: list[str], invoke: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "Pulse", lambda **_options: sdk)
    result = invoke(args)
    assert result.exit_code == 1 and not result.stdout
    assert result.stderr == (
        "Error  This command needs a newer Pulse SDK. Upgrade with pip install -U pulse-ai.\n"
    )


@pytest.mark.parametrize("op", catalog().values(), ids=lambda o: o.spec["operationId"])
def test_each_operation_has_help_without_a_key(
    op: Operation, invoke: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PULSE_API_KEY")
    result = invoke([*op.command, "-h"])
    assert result.exit_code == 0 and op.path in result.stdout
    for k in op.fields:
        assert "--" + k.replace("_", "-") in result.stdout


def test_an_operation_no_api_key_may_use_is_refused_before_anything_and_hidden(
    invoke: Callable,
) -> None:
    for args in (["--name", "New"], ["--name", "New", "--yes"], ["--dry-run"]):
        result = invoke(["settings", "org", "update", *args])
        assert result.exit_code == 1 and not result.stdout
        assert result.stderr == (
            "Error  An API key can't change organization settings. An admin changes them in the "
            "dashboard.\n"
        )
    assert "update" not in invoke(["settings", "org", "-h"]).stdout
    assert invoke(["settings", "-h"]).stdout.count("Read organization settings.") == 2
    routes = json.loads(invoke(["routes", "--json"]).stdout)
    assert "pulse settings org update" in {route["command"] for route in routes}


def _commands(group: click.Group, path: tuple[str, ...] = ()) -> Any:
    for name, command in group.commands.items():
        if isinstance(command, click.Group):
            yield from _commands(command, (*path, name))
        else:
            yield (*path, name), command


def test_every_option_has_help() -> None:
    blank = [
        f"{' '.join(path)} {param.opts[0]}"
        for path, command in [((), cli), *_commands(cli)]
        for param in command.params
        if isinstance(param, click.Option) and not (param.help or "").strip()
    ]
    assert blank == []


def test_no_contract_field_takes_a_flag_another_option_has() -> None:
    def flags(param: click.Parameter) -> list[str]:
        return [*param.opts, *param.secondary_opts]

    fields: set[str] = set()
    builtins: set[str] = {"-h", "--help"}
    commands = dict(_commands(cli))
    for command in catalog():
        options = [p for p in commands[command].params if isinstance(p, click.Option)]
        named = [flag for option in options for flag in flags(option)]
        assert len(named) == len(set(named)), command
        for option in options:
            field = (option.name or "").startswith(("body_", "config_", "query_", "header_"))
            (fields if field else builtins).update(flags(option))
    assert len(fields) > 50 and {"--timeout", "--output", "--json", "--no-wait"} <= builtins
    assert fields & builtins == set()
