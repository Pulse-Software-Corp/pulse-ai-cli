from __future__ import annotations

import contextlib
import os
import sys
from typing import Any

import click

from pulse_cli import __version__
from pulse_cli.commands.account import login, logout, whoami
from pulse_cli.commands.general import open_platform, routes, version
from pulse_cli.commands.jobs import jobs
from pulse_cli.commands.operations import add_operations
from pulse_cli.errors import PulseCliError
from pulse_cli.io.output import fail
from pulse_cli.ui.dashboard import run_dashboard
from pulse_cli.ui.shell import run_repl

ROOT_HELP = """Pulse CLI v2   ·   Document processing and evals

\b
  pulse login
  pulse parse report.pdf -o report.md
  pulse extract invoice.pdf --schema invoice.json
  pulse evals list

Run pulse alone for the interactive shell. Use pulse routes to search the public API."""
CONTEXT = {"help_option_names": ["-h", "--help"], "max_content_width": 100}


class Root(click.Group):
    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        aliases = {"eval": "evals", "webhooks": "webhook"}
        return super().get_command(ctx, aliases.get(cmd_name, cmd_name))

    def invoke(self, ctx: click.Context) -> Any:
        try:
            result = super().invoke(ctx)
            sys.stdout.flush()
            return result
        except BrokenPipeError:
            if not sys.stdout.isatty():
                with contextlib.suppress(OSError, ValueError):
                    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            raise SystemExit(0) from None
        except (PulseCliError, OSError) as exc:
            raise fail(str(exc)) from exc


@click.group(cls=Root, invoke_without_command=True, context_settings=CONTEXT, help=ROOT_HELP)
@click.version_option(__version__, prog_name="pulse")
@click.option("--no-animation", is_flag=True, help="Disable terminal motion.")
@click.pass_context
def cli(ctx: click.Context, no_animation: bool) -> None:
    if no_animation:
        if "PULSE_NO_ANIMATION" not in os.environ:
            os.environ["PULSE_NO_ANIMATION"] = "1"
            ctx.call_on_close(lambda: os.environ.pop("PULSE_NO_ANIMATION", None))
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            run_repl(cli)
        else:
            click.echo(ctx.get_help())


for command in (version, routes, open_platform, jobs):
    cli.add_command(command)
for auth in (login, logout, whoami):
    cli.command()(auth)
cli.command("dashboard")(run_dashboard)
add_operations(cli)


def app() -> None:
    cli(prog_name="pulse")
