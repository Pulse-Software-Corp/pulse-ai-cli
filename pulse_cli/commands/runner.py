from __future__ import annotations

import os
import shlex
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import click
from click.core import ParameterSource
from rich.live import Live
from rich.text import Text

from pulse_cli import config
from pulse_cli.api.client import PulseClient, Reply, Request
from pulse_cli.api.contract import Operation, Schema, catalog, resolve
from pulse_cli.errors import (
    GONE,
    UNANSWERED,
    PulseCliError,
    PulseEngineError,
    PulseUnreachableError,
)
from pulse_cli.io.inputs import requests_for, validate_path
from pulse_cli.io.output import (
    console,
    display,
    err_console,
    fail,
    motion,
    print_json,
    save_exports,
    save_result,
)
from pulse_cli.ui.logo import wave_color

POLL_RETRIES = 5


def get_client(api_key: str | None = None, base_url: str | None = None) -> PulseClient:
    cfg = config.load(api_key_override=api_key, api_url_override=base_url)
    return PulseClient(cfg.require_api_key(), cfg.api_url)


def _preview(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (
                "<redacted>"
                if k.lower() in {"secret", "headers", "api_key", "authorization"}
                else _preview(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_preview(v) for v in value]
    if isinstance(value, str) and "://" in value:
        try:
            url = urlsplit(value)
        except ValueError:
            return "<redacted>"
        return (
            urlunsplit((url.scheme, url.netloc.split("@")[-1], url.path, "…", ""))
            if url.query or url.username or url.fragment
            else value
        )
    return value


def _confirm(op: Operation, values: Schema) -> None:
    if not op.confirm or values.get("yes"):
        return
    target = " ".join(values[name] for name in op.params("path"))
    if not sys.stdin.isatty():
        raise PulseCliError(f"Pass --yes to confirm {op.label} {target}".strip())
    click.confirm(f"{op.spec['summary']} {target}?".replace(" ?", "?"), abort=True, err=True)


@contextmanager
def _progress(enabled: bool, job_id: str) -> Iterator[Callable[[str], None]]:
    if not enabled or not motion() or not err_console.is_terminal:
        yield lambda _message: None
        return
    start = time.monotonic()
    message = "submitted"

    def update(status: str) -> None:
        nonlocal message
        message = status

    def render() -> Text:
        elapsed = time.monotonic() - start
        line = Text()
        for i, glyph in enumerate("▂▂▄█▄▂▁▂"):
            line.append(glyph, style=wave_color(i, int(elapsed * 15)))
        line.append(f"  {message}  ", "accent")
        line.append(f"{job_id}  ·  {elapsed:.0f}s", "muted")
        return line

    with Live(console=err_console, get_renderable=render, refresh_per_second=12, transient=True):
        yield update


class Unfinished(PulseCliError):
    def __init__(self, message: str, data: Any, job: str | None, code: int = 1) -> None:
        super().__init__(message)
        self.data, self.job, self.code = data, job, code


def _poll(client: PulseClient, req: Request, deadline: float) -> Reply:
    misses = 0
    while True:
        try:
            return client.send(req)
        except PulseCliError as exc:
            if isinstance(exc, PulseEngineError) and exc.transient:
                wait = 2.0**misses if exc.retry_after is None else exc.retry_after
            elif isinstance(exc, PulseUnreachableError):
                wait = 2.0**misses
            else:
                raise
            if misses == POLL_RETRIES or time.monotonic() + wait >= deadline:
                raise
            misses += 1
            time.sleep(wait)


def _follow(
    client: PulseClient,
    req: Request,
    job_id: str,
    values: Schema,
    *,
    prerequisite: bool = False,
    parsed: str | None = None,
) -> Any:
    group = req.op.command[:-1]
    status, result = (catalog()[(*group, k)] for k in ("status", "result"))
    path = {next(iter(status.params("path"))): job_id}
    validate_path(path)
    deadline = time.monotonic() + values.get("timeout", 900)
    resume = (
        f"When pulse jobs get {job_id} shows completed, run {_reuse(job_id)}"
        if prerequisite
        else f"Resume with {status.label} {job_id} --watch"
    )
    if parsed:
        resume = f"{job_id} runs on {parsed}. {resume}"
    stopped = f"Stopped waiting for {job_id}." if prerequisite else "Stopped waiting."
    reading = False
    try:
        with _progress(not values.get("json_out"), job_id) as progress:
            while True:
                state = _poll(client, Request(status, path), deadline).data
                stage = state.get("status")
                summary = state.get("summary") or {}
                if stage == "completed":
                    if prerequisite:
                        return job_id
                    reading = True
                    return _pages(client, Request(result, path), True, deadline)
                if stage in {"failed", "canceled", "expired"}:
                    error = state.get("error")
                    reason = (
                        f" · {PulseEngineError(error.get('status', 400), error)}"
                        if isinstance(error, dict)
                        else ""
                    )
                    if stage == "expired":
                        reason = f". {GONE}"
                    raise PulseCliError(f"{job_id} {stage}{reason}")
                if stage not in {"queued", "processing"}:
                    raise PulseCliError(f"Unexpected status for {job_id}. {resume}")
                count = summary.get("graded", summary.get("completed"))
                progress(
                    stage if count is None else f"{stage}  {count}/{summary.get('total', '?')}"
                )
                interval = values.get("poll_interval", 2)
                if time.monotonic() + interval >= deadline:
                    raise PulseCliError(f"{stopped} {resume}")
                time.sleep(interval)
    except KeyboardInterrupt as exc:
        raise fail(f"{stopped} {resume}", 130) from exc
    except Unfinished:
        raise
    except PulseCliError as exc:
        if (
            reading
            and isinstance(exc, PulseEngineError)
            and exc.status_code < 500
            and not exc.transient
        ):
            raise PulseCliError(f"{job_id} · {exc}") from exc
        if resume in str(exc) or str(exc).startswith(job_id):
            raise
        raise PulseCliError(f"{str(exc).rstrip('.')}. {resume}") from exc


def _next_page(req: Request, cursor: str) -> str:
    flags = [
        word
        for name, value in req.query.items()
        if name != "cursor"
        for word in ("--" + name.lower().replace("_", "-"), str(value))
    ]
    return shlex.join([*req.op.label.split(), *req.path.values(), *flags, "--cursor", cursor])


def _pages(client: PulseClient, req: Request, all_pages: bool, deadline: float) -> Any:
    reply = client.send(req)
    data = reply.data
    if not all_pages:
        if reply.cursor and isinstance(data, list):
            hint = f"Next page   {_next_page(req, reply.cursor)}"
            err_console.print(Text(hint, "muted"), soft_wrap=True)
        return data
    seen = set()
    while reply.cursor:
        if reply.cursor in seen:
            raise PulseCliError("Pulse returned a repeated pagination cursor.")
        seen.add(reply.cursor)
        req.query = {**req.query, "cursor": reply.cursor}
        try:
            reply = _poll(client, req, deadline)
        except (PulseCliError, KeyboardInterrupt) as exc:
            job = next(iter(req.path.values()), None) if req.op.command[-1] == "result" else None
            rest = _next_page(req, req.query["cursor"])
            stopped = isinstance(exc, KeyboardInterrupt)
            said = f"{'Stopped' if stopped else str(exc).rstrip('.')}. Read the rest with {rest}"
            raise Unfinished(said, data, job, 130 if stopped else 1) from exc
        if isinstance(data, list):
            data.extend(reply.data)
        else:
            name = next(k for k, v in data.items() if isinstance(v, list))
            data[name].extend(reply.data[name])
            data.pop("next_cursor", None)
            data.update({k: v for k, v in reply.data.items() if k != name})
    return data


def _reuse(parse_id: str) -> str:
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return parse_id
    words = [*ctx.command_path.split(), parse_id]
    for param in ctx.command.params:
        name = param.name or ""
        if (
            not isinstance(param, click.Option)
            or name == "api_key"
            or ctx.get_parameter_source(name) is not ParameterSource.COMMANDLINE
        ):
            continue
        value, flag = ctx.params[name], min(param.opts, key=len)
        if param.is_flag:
            words += [flag] if value else param.secondary_opts[:1]
        else:
            for item in value if param.multiple else [value]:
                words += [flag, str(item)]
    return shlex.join(words)


def _submit(client: PulseClient, req: Request, values: Schema) -> tuple[Schema, str]:
    if req.body.get("async") is False:
        req.timeout = values.get("timeout", 900)
    answer = client.send(req).data
    field = next(iter(catalog()[(*req.op.command[:-1], "status")].params("path")))
    if not isinstance(answer, dict) or not isinstance(answer.get(field), str):
        raise PulseCliError(f"Pulse did not return {field}. Check the job before resubmitting.")
    return answer, answer[field]


def _run(client: PulseClient, plan: list[Request], values: Schema) -> tuple[Any, str | None]:
    *parses, req = plan
    if values.get("watch"):
        watched = next(iter(req.path.values()))
        return _follow(client, req, watched, values), watched
    if not req.op.starts_job:
        job = next(iter(req.path.values())) if req.op.command[-1] == "result" else None
        deadline = time.monotonic() + values.get("timeout", 900)
        return _pages(client, req, values.get("all_pages", False), deadline), job
    parsed = None
    for parse in parses:
        parsed = _follow(
            client, parse, _submit(client, parse, values)[1], values, prerequisite=True
        )
        req.body["parse_id"] = parsed
    try:
        answer, job = _submit(client, req, values)
        if values.get("no_wait"):
            return answer, job
        return _follow(client, req, job, values, parsed=parsed), job
    except KeyboardInterrupt as exc:
        said = "Stopped." + (f" {UNANSWERED}" if req.timeout else "")
        raise fail(f"{said} {_paid(parsed, UNANSWERED in said)}" if parsed else said, 130) from exc
    except PulseCliError as exc:
        if parsed is None or isinstance(exc, Unfinished) or "Resume with" in str(exc):
            raise
        tail = _paid(parsed, UNANSWERED in str(exc))
        raise PulseCliError(f"{str(exc).rstrip('.')}. {tail}") from exc


def _paid(parsed: str, unanswered: bool) -> str:
    when = "If the step did not start" if unanswered else "To use it without parsing again"
    return f"{parsed} finished. {when}, run {_reuse(parsed)}"


def _source(plan: list[Request], number: int) -> str:
    for key in ("file", "file_url", "parse_id"):
        if isinstance(plan[0].body.get(key), str):
            return str(_preview(plan[0].body[key]))
    return f"Document {number}"


def _writable(folder: Path) -> None:
    existing = folder
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    if not existing.is_dir() or not os.access(existing, os.W_OK | os.X_OK):
        raise PulseCliError(f"Can't write to {folder}. Choose a new output path.")


def _unnamed(op: Operation, has_result: bool) -> bool:
    if has_result:
        op = catalog().get((*op.command[:-1], "result"), op)
    for code, reply in op.spec["responses"].items():
        schema = reply.get("content", {}).get("application/json", {}).get("schema")
        if code.startswith("2") and schema:
            shape = resolve(schema)
            return shape.get("type") == "array" or not any(
                name.endswith("_id") for name in shape.get("properties", {})
            )
    return False


def execute(op: Operation, values: Schema) -> None:
    plans = requests_for(op, values)
    output = values.get("output")
    multiple = len(plans) > 1
    if output and output.is_file():
        raise PulseCliError(f"{output} already exists. Choose a new output path.")
    if output and multiple and output.suffix and not output.is_dir():
        raise PulseCliError("Choose a new file or an output directory for multiple documents.")
    has_result = (
        op.command[-1] == "result"
        or values.get("watch")
        or op.starts_job
        and not values.get("no_wait")
    )
    if output and (output.is_dir() or not output.suffix) and _unnamed(op, bool(has_result)):
        if (output / "result.json").exists():
            raise PulseCliError(
                f"{output / 'result.json'} already exists. Choose a new output path."
            )
    if output:
        _writable(output if output.is_dir() or multiple or not output.suffix else output.parent)
    if values.get("download_exports"):
        _writable(values["download_exports"])
    if (
        output
        and not output.is_dir()
        and output.suffix.lower() == ".md"
        and (op.command[0] != "parse" or not has_result)
    ):
        raise PulseCliError("Markdown output needs a completed parse. Use a .json path.")
    if values.get("download_exports") and not has_result:
        raise PulseCliError("Wait for charts to finish to use --download-exports.")
    if values.get("dry_run"):
        display(
            [
                {
                    "method": req.op.verb,
                    "path": req.op.path.format(**req.path),
                    "headers": {"Pulse-Version": "2", **req.headers},
                    "query": req.query,
                    "body": _preview(req.body),
                }
                for plan in plans
                for req in plan
            ],
            raw=values.get("json_out", False),
        )
        return
    _confirm(op, values)
    results = []
    failures = 0
    parsed = []
    with get_client(values.get("api_key"), values.get("base_url")) as client:
        try:
            for number, plan in enumerate(plans, 1):
                try:
                    cut: Unfinished | None = None
                    try:
                        data, job = _run(client, plan, values)
                    except Unfinished as exc:
                        data, job, cut = exc.data, exc.job, exc
                    try:
                        if output:
                            save_result(data, output, multiple=multiple, job=job)
                        if values.get("download_exports"):
                            save_exports(data, values["download_exports"])
                    except Exception as exc:
                        why = str(exc).rstrip(".") or type(exc).__name__
                        if job is None:
                            said = f"{why}. The response is printed instead of saved."
                        elif values.get("no_wait"):
                            watch = catalog()[(*op.command[:-1], "status")].label
                            said = f"{why}. Resume with {watch} {job} --watch"
                        else:
                            said = f"{why}. {job} finished, and its result is printed instead of saved."
                        if cut is not None:
                            said = f"{said} {cut}"
                        if multiple:
                            failures += 1
                            err_console.print(Text(f"{_source(plan, number)} · {said}", "err"))
                            results.append({"error": said, "index": number, "result": data})
                            continue
                        print_json(data)
                        raise PulseCliError(said) from exc
                    if cut is not None:
                        if not multiple:
                            if not output or values.get("json_out"):
                                display(data, raw=values.get("json_out", False))
                            raise fail(str(cut), cut.code) from cut
                        failures += 1
                        err_console.print(Text(f"{_source(plan, number)} · {cut}", "err"))
                        results.append({"error": str(cut), "index": number, "result": data})
                        if cut.code == 130:
                            raise KeyboardInterrupt from cut
                        continue
                    if len(plan) > 1:
                        parsed.append((_source(plan, number), plan[-1].body["parse_id"]))
                    if not output or values.get("json_out"):
                        results.append(data)
                except (PulseCliError, OSError) as exc:
                    if not multiple:
                        raise
                    failures += 1
                    err_console.print(Text(f"{_source(plan, number)} · {exc}", "err"))
                    results.append({"error": str(exc), "index": number})
        except (KeyboardInterrupt, SystemExit) as exc:
            if isinstance(exc, SystemExit) and exc.code != 130:
                raise
            if multiple and results:
                display(results, raw=values.get("json_out", False))
            if isinstance(exc, SystemExit):
                raise
            raise fail("Stopped.", 130) from exc
    terminal = console.is_terminal and not values.get("json_out")
    if results:
        reread = catalog().get((*op.command[:-1], "result"))
        display(
            results if multiple else results[0],
            raw=values.get("json_out", False),
            again=reread.label if reread else "",
        )
        if values.get("no_wait") and terminal:
            status = catalog()[(*op.command[:-1], "status")]
            key = next(iter(status.params("path")))
            for result in results:
                if key in result:
                    console.print(
                        Text(f"Resume with {status.label} {result[key]} --watch", "accent")
                    )
    for source, parse_id in parsed:
        if terminal:
            line = f"Parsed {source} as {parse_id}. Pass that ID to reuse it."
            console.print(Text(line, "muted"), soft_wrap=True)
    if failures:
        raise PulseCliError(f"{failures} of {len(plans)} documents failed.")
