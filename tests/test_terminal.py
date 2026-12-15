import io
import json
import os
import re
import sys
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import click
import httpx
import pytest
from rich.console import Console

from pulse_cli import config
from pulse_cli.app import cli
from pulse_cli.commands import general, runner
from pulse_cli.io import output
from pulse_cli.ui import dashboard, shell
from pulse_cli.ui.logo import HEARTBEAT, render_logo, wave_color

from .samples import sample


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    stream = io.StringIO()
    console = Console(
        file=stream, width=84, force_terminal=True, color_system=None, theme=output.theme
    )
    monkeypatch.setattr(output, "console", console)
    monkeypatch.setattr(runner, "console", console)
    monkeypatch.setattr(dashboard, "console", console)
    monkeypatch.setattr(shell, "console", console)
    monkeypatch.setenv("PULSE_NO_ANIMATION", "1")
    return stream


def test_heartbeat_follows_brand_grid() -> None:
    assert len(set(HEARTBEAT)) == 8
    assert all(len(line) == 23 for line in render_logo().plain.splitlines())
    for i in range(8):
        assert wave_color(i, 0) == wave_color(i, 24)
        assert wave_color(i, 2 * i + 4) != wave_color(i, 0)


def test_interactive_shell_shares_commands(
    terminal: io.StringIO, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    lines = iter(["help evals", "pulse routes /eval/run/parse", "exit"])
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return next(lines)

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(shell, "readline", None)
    monkeypatch.setattr(
        shell.config, "load", lambda: config.Config(api_key="never-print-this", key_source="env")
    )
    shell.run_repl(cli)
    assert "never-print-this" not in terminal.getvalue()
    assert "API v2" in terminal.getvalue() and prompts == ["pulse › "] * 3
    assert "pulse evals parse result" in capsys.readouterr().out


@pytest.mark.parametrize("colour", [True, False])
def test_the_shell_prompt_marks_each_escape_for_readline(
    monkeypatch: pytest.MonkeyPatch, colour: bool
) -> None:
    if not colour:
        monkeypatch.setenv("NO_COLOR", "1")
    console = Console(
        file=io.StringIO(), force_terminal=True, color_system="truecolor", theme=output.theme
    )
    monkeypatch.setattr(shell, "console", console)
    monkeypatch.setattr(dashboard, "console", console)
    monkeypatch.setattr(shell, "readline", SimpleNamespace(set_auto_history=lambda on: None))
    monkeypatch.setattr(shell.config, "load", lambda: config.Config())
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "exit"

    monkeypatch.setattr("builtins.input", answer)
    shell.run_repl(cli)
    (prompt,) = prompts
    marked = re.findall("\001(.*?)\002", prompt)
    assert re.sub("\001.*?\002", "", prompt) == "pulse › "
    assert all(re.fullmatch(r"\x1b\[[0-9;]*m", escape) for escape in marked)
    assert bool(marked) == colour and "\x1b" not in re.sub("\001.*?\002", "", prompt)


@pytest.mark.usefixtures("terminal")
def test_the_shell_blames_the_input_only_for_a_bad_quote(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    @click.group()
    def root() -> None:
        pass

    @root.command()
    def boom() -> None:
        raise ValueError("bad state")

    lines = iter(['parse "unbalanced', "boom", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(lines))
    monkeypatch.setattr(shell, "readline", None)
    monkeypatch.setattr(shell.config, "load", lambda: config.Config())
    shell.run_repl(root)
    said = capsys.readouterr().err
    assert said.count("Check your input.") == 1 and "No closing quotation" in said
    assert "Error  Unexpected ValueError: bad state\n" in said
    assert next(lines, None) is None


@pytest.mark.usefixtures("terminal")
def test_a_broken_pipe_in_the_shell_leaves_its_terminal_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def gone(_rows: Any) -> None:
        raise BrokenPipeError(32, "Broken pipe")

    moved: list[Any] = []
    monkeypatch.setattr(general, "print_json", gone)
    monkeypatch.setattr(os, "dup2", lambda *fds: moved.append(fds))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "fileno", lambda: 1)
    lines = iter(["routes --json", "version", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(lines))
    monkeypatch.setattr(shell, "readline", None)
    monkeypatch.setattr(shell.config, "load", lambda: config.Config())
    shell.run_repl(cli)
    out, err = capsys.readouterr()
    assert "pulse-ai-cli" in out and "Broken pipe" not in err and moved == []


def test_dashboard_is_private_and_once(invoke: Callable, terminal: io.StringIO) -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/usage"
        return httpx.Response(200, json={"org": {"credits_used": 765, "pages_processed": 652}})

    result = invoke(["dashboard", "--once"], serve)
    assert result.exit_code == 0
    assert "765" in terminal.getvalue() and "652" in terminal.getvalue()
    assert "pk_cli_contract" not in terminal.getvalue()


def test_eval_scores_and_json_are_separate(invoke: Callable, terminal: io.StringIO) -> None:
    data: Any = sample("evals parse result")
    data.update(overall=0.947, scores={"words": 0.99})

    def serve(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=data)

    args = ["evals", "parse", "result", "run-one"]
    assert invoke(args, serve).exit_code == 0
    rendered = terminal.getvalue()
    assert "94.7%" in rendered and "99.0%" in rendered
    assert json.loads(invoke([*args, "--json"], serve).stdout) == data
    assert terminal.getvalue() == rendered


def test_charts_view_does_not_dump_binary_exports(terminal: io.StringIO) -> None:
    data: Any = sample("charts result")
    output.display(data, again="pulse charts result")
    assert data["exports"][0]["content_base64"] not in terminal.getvalue()
    assert (
        f"Export files: pulse charts result {data['charts_id']} --download-exports DIR"
        in terminal.getvalue()
    )


@pytest.mark.parametrize(
    ("args", "group", "key"),
    [
        (["parse", "result", "parse-one"], ("parse",), "parse_id"),
        (["jobs", "get", "parse-one", "--watch"], ("parse",), "parse_id"),
        (["charts", "result", "charts-one"], ("charts",), "charts_id"),
        (["evals", "extract", "result", "eval-run-one"], ("evals", "extract"), "run_id"),
        (["evals", "parse", "status", "eval-run-one", "--watch"], ("evals", "parse"), "run_id"),
    ],
)
def test_a_summary_names_its_id_and_the_command_that_reads_it_whole(
    invoke: Callable, terminal: io.StringIO, args: list[str], group: tuple[str, ...], key: str
) -> None:
    data: Any = sample(" ".join((*group, "result")))
    data[key] = next(arg for arg in args if arg.startswith(("parse-", "charts-", "eval-run-")))
    if key == "run_id":
        data["documents"] = data["documents"][:1]

    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/result"):
            return httpx.Response(200, json=data)
        state: Any = sample(" ".join((*group, "status")))
        return httpx.Response(200, json={**state, key: data[key], "status": "completed"})

    assert invoke(args, serve).exit_code == 0
    shown = terminal.getvalue()
    assert f"Full result: pulse {' '.join(group)} result {data[key]} --json" in shown
    assert "--json for" not in shown and "See --json" not in shown
    if key == "run_id":
        assert "  1 document " in shown and "1 documents" not in shown


def test_a_step_given_a_file_names_the_parse_it_ran(
    invoke: Callable, terminal: io.StringIO
) -> None:
    url = "https://files.test/document.pdf"

    def serve(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            job = "parse-123" if req.url.path == "/parse" else "tables-9"
            return httpx.Response(202, json={job.split("-")[0] + "_id": job, "created_at": "now"})
        group = req.url.path.split("/")[1]
        state: Any = sample(f"{group} status")
        if req.url.path.endswith("/result"):
            done: Any = sample(f"{group} result")
            return httpx.Response(200, json={**done, "tables_id": "tables-9"})
        return httpx.Response(200, json={**state, "status": "completed"})

    assert invoke(["tables", url, "--poll-interval", "0.05"], serve).exit_code == 0
    assert f"Parsed {url} as parse-123. Pass that ID to reuse it." in terminal.getvalue()
    assert invoke(["tables", url, "--poll-interval", "0.05", "--json"], serve).exit_code == 0
    assert terminal.getvalue().count("Parsed ") == 1


def test_history_shows_scores_and_ids_without_truncation(terminal: io.StringIO) -> None:
    key = "run-" + "x" * 36
    output.display(
        {
            "runs": [
                {
                    "run_id": key,
                    "name": "Baseline",
                    "status": "completed",
                    "overall": 0.875,
                    "created_at": "2026-12-10T00:00:00Z",
                }
            ]
        }
    )
    assert key in terminal.getvalue() and "87.5%" in terminal.getvalue()


@pytest.mark.parametrize("kind", ["parse", "extract"])
def test_a_mistyped_eval_subcommand_is_named_not_run_as_an_eval(
    invoke: Callable, kind: str
) -> None:
    result = invoke(["evals", kind, "datasets", "--name", "baseline"])
    assert result.exit_code == 2
    assert "No such command 'datasets'" in result.output and "dataset" in result.output


@pytest.mark.parametrize("kind", ["parse", "extract"])
def test_an_eval_id_alone_still_runs_the_eval(invoke: Callable, kind: str) -> None:
    eval_id = "eval-11111111-1111-4111-8111-111111111111"
    extra = (
        ["--schema", '{"type":"object","properties":{"total":{"type":"number"}}}']
        if kind == "extract"
        else []
    )
    result = invoke(["evals", kind, eval_id, "--name", "baseline", "--dry-run", *extra])
    assert result.exit_code == 0, result.output
    sent = json.loads(result.output)[0]
    assert (sent["method"], sent["path"]) == ("POST", f"/eval/run/{kind}")
    assert sent["body"]["eval_id"] == eval_id


def test_a_products_shorthand_still_takes_a_file(invoke: Callable, tmp_path: Any) -> None:
    document = tmp_path / "report.pdf"
    document.write_bytes(b"%PDF-1.4")
    result = invoke(["parse", str(document), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)[0]["path"] == "/parse"


def test_every_commands_one_line_of_help_is_a_sentence_not_the_contracts_title() -> None:
    def lines(group: Any, path: tuple[str, ...] = ()) -> Any:
        for name, command in group.commands.items():
            if hasattr(command, "commands"):
                yield from lines(command, (*path, name))
            yield (*path, name), command.get_short_help_str(limit=200)

    said = dict(lines(cli))
    assert said[("evals", "parse", "result")] == "Show a completed run's scores."
    assert said[("evals", "list")] == "List your evals."
    assert said[("usage",)] == "Get usage."
    titled = {
        " ".join(path): text
        for path, text in said.items()
        if any(
            w[:1].isupper()
            for w in text.split()[1:]
            if w.isalpha()
            and w
            not in {
                "JSON",
                "HTML",
                "Markdown",
                "Excel",
                "CSV",
                "LAS",
                "URLs",
                "URL",
                "API",
                "CLI",
                "ID",
                "Schema",
                "Pulse",
            }
        )
    }
    assert titled == {}
    assert all(text.endswith(".") or text.endswith("...") for text in said.values()), said
