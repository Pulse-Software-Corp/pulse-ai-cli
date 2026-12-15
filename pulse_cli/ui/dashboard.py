from __future__ import annotations

import sys
import time

import click
from rich.console import Group
from rich.live import Live
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from pulse_cli import __version__, config
from pulse_cli.api.client import PulseClient, Request
from pulse_cli.api.contract import catalog
from pulse_cli.io.output import console, motion, usage_view
from pulse_cli.ui.logo import render_logo


def banner(conf: config.Config, frame: int = 0) -> Group:
    title = Text.assemble(("P U L S E", "heading"), (f"    CLI {__version__}", "muted"))
    session = (
        Text.assemble(("●  ", "ok"), ("Key loaded", "body"), (f"   ·   {conf.key_source}", "muted"))
        if conf.api_key
        else Text.assemble(("○  ", "muted"), ("Run login to connect", "body"))
    )
    info = Group(
        title,
        Text("Document processing & evals", "muted"),
        Text(""),
        session,
        Text(conf.api_url, "accent"),
        Text(""),
        Text(f"API v2    ·    {len(catalog())} operations", "muted"),
    )
    grid = Table.grid(padding=(0, 4))
    if console.width >= 56 and not console.no_color:
        grid.add_column(width=23)
        grid.add_column()
        grid.add_row(render_logo(frame), info)
    else:
        grid.add_row(info)
    return Group(Text(""), grid, Text(""), Rule(style="#244A68"), Text(""))


def welcome(conf: config.Config) -> None:
    if motion() and console.width >= 56:
        with Live(banner(conf), console=console, auto_refresh=False) as live:
            for frame in range(1, 25):
                time.sleep(0.032)
                live.update(banner(conf, frame), refresh=True)
    else:
        console.print(banner(conf))
    table = Table.grid(padding=(0, 3))
    table.add_column(style="muted")
    table.add_column(style="body")
    for caption, command in [
        ("Read", "parse report.pdf -o report.md"),
        ("Extract", "extract invoice.pdf --schema invoice.json"),
        ("Evaluate", "evals list"),
        ("Explore", "routes  ·  dashboard  ·  help"),
    ]:
        table.add_row("  " + caption, command)
    console.print(table)
    console.print(Text("\n  Try help <command> for flags. Type exit to leave.\n", "muted"))


@click.option("--once", is_flag=True, help="Print a single snapshot.")
@click.option("--base-url", help="Override the v2 API base URL.")
@click.option("--api-key", help="Override the active key.")
def run_dashboard(once: bool, base_url: str | None, api_key: str | None) -> None:
    """Show account and usage. Press r to refresh or q to quit."""
    conf = config.load(api_key, base_url)
    interactive = not once and console.is_terminal and sys.stdin.isatty() and not console.no_color
    with PulseClient(conf.require_api_key(), conf.api_url) as client:
        while True:
            data = client.send(Request(catalog()[("usage",)])).data
            if interactive:
                console.clear()
            console.print(banner(conf))
            console.print(
                "  Organization usage   [muted]·   Last 30 days[/muted]\n", style="heading"
            )
            console.print(usage_view(data))
            console.print(
                Text(
                    "\n  Allowance follows your plan period. Use usage --from and --to for custom dates.",
                    "muted",
                )
            )
            if not interactive:
                return
            console.print("\n  [accent]r[/accent] refresh    [accent]q[/accent] quit")
            while (key := click.getchar().lower()) not in {"q", "r"}:
                pass
            if key == "q":
                return
