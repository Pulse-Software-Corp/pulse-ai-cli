from __future__ import annotations

import base64
import binascii
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from pulse_cli.api.contract import Schema
from pulse_cli.errors import PulseCliError

theme = Theme(
    {
        "brand": "#0E7BC9",
        "accent": "#98E2FD",
        "muted": "#85C4E4",
        "body": "#CCDEE4",
        "heading": "bold #E9F0F8",
        "ok": "#52D8B2",
        "err": "bold #FF837F",
    }
)
console = Console(theme=theme, highlight=False)
err_console = Console(theme=theme, stderr=True, highlight=False)


def motion() -> bool:
    return (
        console.is_terminal
        and not console.no_color
        and not console.is_dumb_terminal
        and "PULSE_NO_ANIMATION" not in os.environ
    )


def print_json(data: Any) -> None:
    try:
        sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(data, indent=2) + "\n")


def fail(message: str, code: int = 1) -> SystemExit:
    err_console.print(Text.assemble(("Error  ", "err"), message), soft_wrap=True)
    return SystemExit(code)


def _bar(fraction: float, width: int) -> Text:
    n = max(0, min(width, round(fraction * width)))
    return Text.assemble(("━" * n, "#319FEB"), ("━" * (width - n), "#21425E"))


def usage_view(data: Schema) -> Table:
    org = data.get("org") or {}
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="muted")
    grid.add_column(style="heading", justify="right")
    if not org:
        grid.add_row("Organization usage", "Unavailable")
        return grid
    used, limit = org["credits_used"], org.get("credit_allowance")
    grid.add_row("  Pages processed", f"{org['pages_processed']:,}")
    grid.add_row("  Credits used", f"{used:,}")
    if limit is not None:
        grid.add_row("  Plan allowance", f"{limit:,}")
    return grid


def _full(again: str, job: str, indent: str = "") -> None:
    if again:
        console.print(Text(f"{indent}Full result: {again} {job} --json", "muted"), soft_wrap=True)


def _scores(data: Schema, again: str) -> None:
    scores = data["scores"]
    console.print(
        Text.assemble(
            ("  ✓  ", "ok"),
            (data.get("name", "Eval"), "heading"),
            ("    " + data["run_id"], "muted"),
        )
    )
    grid = Table.grid(padding=(0, 2))
    grid.add_column(min_width=14)
    grid.add_column()
    grid.add_column(justify="right")
    for name, score in [("overall", data.get("overall")), *scores.items()]:
        if isinstance(score, (int, float)):
            grid.add_row(
                Text(
                    "  " + name.replace("_", " ").capitalize(),
                    "heading" if name == "overall" else "body",
                ),
                _bar(score, max(6, min(32, console.width - 32))),
                Text(f"{score:.1%}", "accent"),
            )
    console.print()
    console.print(grid)
    count = len(data["documents"])
    errors = sum(bool(item.get("error")) for item in data["documents"])
    note = f"    ·    {errors} ungraded" if errors else ""
    console.print(Text(f"\n  {count} document{'' if count == 1 else 's'}{note}", "muted"))
    _full(again, data["run_id"], "  ")


def _list(data: Schema) -> bool:
    for key, identifier in (
        ("evals", "eval_id"),
        ("datasets", "dataset_id"),
        ("runs", "run_id"),
        ("configs", "config_id"),
        ("webhooks", "webhook_id"),
    ):
        if key not in data:
            continue
        rows = data[key]
        if not rows:
            console.print(f"No {key} found.", style="muted")
            return True
        table = Table(box=None, padding=(0, 1), header_style="muted")
        columns = [
            k
            for k in ("name", "url", "type", "status", "overall", identifier, "created_at")
            if any(k in row for row in rows)
        ]
        longest = max((len(r.get(identifier, "")) for r in rows), default=0)
        if console.width < max(74, longest + 63) and "created_at" in columns:
            columns.remove("created_at")
        for k in columns:
            title = k.replace("_", " ").title().replace(" Id", " ID")
            table.add_column(
                "Created (UTC)" if k == "created_at" else title,
                style="accent" if k == identifier else "body",
                justify="right" if k == "overall" else "left",
                overflow="fold" if k == identifier else "ellipsis",
                min_width=min(longest, console.width // 2) if k == identifier else None,
            )
        for row in rows:
            fields = []
            for k in columns:
                value = row.get(k)
                if k == "overall" and isinstance(value, (int, float)):
                    fields.append(Text(f"{value:.1%}", "ok"))
                elif k == "created_at" and isinstance(value, str) and value.endswith("Z"):
                    fields.append(Text(value[:16].replace("T", " ")))
                else:
                    fields.append(Text(str(value) if value is not None else "—"))
            table.add_row(*fields)
        console.print(table)
        if data.get("next_cursor"):
            console.print(Text(f"Next page   --cursor {data['next_cursor']}", "muted"))
        return True
    return False


def _charts(data: Schema, again: str) -> None:
    console.print(
        Text.assemble(
            ("✓  ", "ok"),
            (data["charts_id"], "accent"),
            (f"    {len(data['charts'])} charts    ·    {len(data['exports'])} exports", "muted"),
        )
    )
    if data["charts"]:
        table = Table(
            "Page", "Type", "Title", "Series", box=None, padding=(0, 1), header_style="muted"
        )
        for chart in data["charts"]:
            table.add_row(
                str(chart["page"]),
                Text(chart["type"]),
                Text(chart["title"] or "Untitled"),
                str(len(chart["series"])),
            )
        console.print(table)
    _full(again, data["charts_id"])
    if data["exports"] and again:
        console.print(
            Text(f"Export files: {again} {data['charts_id']} --download-exports DIR", "muted"),
            soft_wrap=True,
        )


def _summary(data: Any, again: str) -> bool:
    if data is None:
        console.print("✓  Done", style="ok")
    elif isinstance(data, dict) and "charts" in data and "exports" in data:
        _charts(data, again)
    elif isinstance(data, dict) and "run_id" in data and "scores" in data:
        _scores(data, again)
    elif isinstance(data, dict) and set(data) == {"org"}:
        console.print(usage_view(data))
    elif isinstance(data, dict) and _list(data):
        pass
    elif isinstance(data, dict) and "markdown" in data:
        console.print(
            Text.assemble(
                ("✓  ", "ok"),
                (data["parse_id"], "accent"),
                ("    " + str(len(data.get("elements", []))) + " elements", "muted"),
            )
        )
        console.print(Text(data["markdown"]))
        _full(again, data["parse_id"])
        return bool(data.get("failed_pages") or data.get("warnings"))
    else:
        console.print_json(data=data, ensure_ascii=False)
    return False


def display(data: Any, *, raw: bool = False, again: str = "") -> None:
    if raw or not console.is_terminal:
        print_json(data)
        return
    try:
        with console:
            attention = _summary(data, again)
    except UnicodeEncodeError:
        console.begin_capture()
        console.end_capture()
        print_json(data)
        return
    if attention:
        err_console.print(
            "Some pages or features need attention. The full result names them.",
            style="yellow",
        )


def _safe_name(name: str) -> str:
    if not re.fullmatch(r"[^/\\:\x00-\x1f]+", name) or name in {".", ".."}:
        raise PulseCliError("Refusing an unsafe result filename.")
    return name


def _save(path: Path, content: bytes, job: str | None) -> None:
    for folder in reversed([path.parent, *path.parent.parents]):
        if not folder.exists():
            folder.mkdir(mode=0o700, exist_ok=True)
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(content)
    except FileExistsError as exc:
        raise PulseCliError(f"{path} already exists. Choose a new output path.") from exc
    line = Text.assemble(("✓  ", "ok"), ("Saved  ", "muted"), str(path))
    if job:
        line.append(f"    {job}", "muted")
    err_console.print(line)


def _identifier(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    return data.get("run_id") or next(
        (v for k, v in data.items() if k.endswith("_id") and isinstance(v, str)), None
    )


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", "backslashreplace")


def save_result(data: Any, output: Path, *, multiple: bool, job: str | None = None) -> None:
    named = _identifier(data) or job
    if output.is_dir() or multiple or not output.suffix:
        output = output / (_safe_name(_identifier(data) or "result") + ".json")
        if isinstance(data, dict) and "markdown" in data:
            _save(output.with_suffix(".md"), _utf8(data["markdown"]), named)
    if output.suffix.lower() == ".md":
        if not isinstance(data, dict) or "markdown" not in data:
            raise PulseCliError("Markdown output needs a completed parse. Use a .json path.")
        _save(output, _utf8(data["markdown"]), named)
    else:
        _save(output, _utf8(json.dumps(data, indent=2, ensure_ascii=False) + "\n"), named)


def save_exports(data: Schema, directory: Path) -> None:
    files = []
    for item in data.get("exports", []):
        try:
            name = _safe_name(item["filename"])
            files.append((name, base64.b64decode(item["content_base64"], validate=True)))
        except (KeyError, TypeError, ValueError, binascii.Error) as exc:
            named = item.get("filename") if isinstance(item, dict) else None
            raise PulseCliError(
                f"Invalid chart export for {named or 'a file with no name'}."
            ) from exc
    job = data.get("charts_id")
    if isinstance(job, str) and any((directory / name).exists() for name, _ in files):
        folder = directory / _safe_name(job)
        err_console.print(
            Text(
                f"{directory} already has files with these names, so {job}'s exports go in {folder}."
            )
        )
        directory = folder
    for name, raw in files:
        _save(directory / name, raw, job if isinstance(job, str) else None)
