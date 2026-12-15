from __future__ import annotations

import webbrowser

import click

from pulse_cli import __version__, config
from pulse_cli.api.contract import catalog
from pulse_cli.io.inputs import validate_path
from pulse_cli.io.output import print_json


@click.command()
def version() -> None:
    """Print the CLI and API versions."""
    click.echo(f"pulse-ai-cli {__version__} · API v2")


@click.command()
@click.argument("search", required=False)
@click.option("--json", "json_out", is_flag=True, help="Print the matching operations as JSON.")
def routes(search: str | None, json_out: bool) -> None:
    """Search v2 commands by name, method, API path or operation ID."""
    rows = [
        {
            "command": op.label,
            "method": op.verb,
            "path": op.path,
            "operation_id": op.spec["operationId"],
        }
        for _, op in sorted(catalog().items())
    ]
    if search:
        rows = [row for row in rows if search.lower() in " ".join(row.values()).lower()]
    if json_out:
        print_json(rows)
    else:
        for row in rows:
            click.echo(f"{row['command']:<38} {row['method']:<7} {row['path']}")
        click.echo(f"\n{len(rows)} operations   ·   pulse <command> -h for flags")


@click.command("open")
@click.argument("job_id", required=False)
def open_platform(job_id: str | None) -> None:
    """Open the platform or a job in your browser. An eval, run or dataset ID opens your evals."""
    page = "/overview"
    if job_id:
        validate_path({"job_id": job_id})
        page = "/evals" if job_id.startswith("eval-") else f"/jobs/{job_id}"
    url = config.load().platform_url.rstrip("/") + page
    click.echo(url)
    webbrowser.open(url)
