from __future__ import annotations

import re
import shlex
from types import ModuleType

import click
from rich.text import Text

from pulse_cli import config
from pulse_cli.io.output import console, err_console
from pulse_cli.ui.dashboard import welcome

readline: ModuleType | None
try:
    import readline as _readline

    readline = _readline
except ImportError:
    readline = None

PROMPT = "pulse › "


def _prompt() -> str:
    if console.no_color or not console.color_system:
        return PROMPT
    with console.capture() as capture:
        console.print(Text(PROMPT, "bold #60CEFB"), end="")
    styled = capture.get()
    if readline is None:
        return styled
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", lambda escape: f"\001{escape[0]}\002", styled)


def run_repl(command: click.Group) -> None:
    if readline:
        readline.set_auto_history(False)
    welcome(config.load())
    while True:
        try:
            line = input(_prompt())
        except EOFError:
            console.print()
            return
        except KeyboardInterrupt:
            console.print()
            continue
        try:
            args = shlex.split(line)
        except ValueError as exc:
            click.echo(f"Check your input. {exc}", err=True)
            continue
        if args and args[0] == "pulse":
            args = args[1:]
        if not args or args == ["--no-animation"]:
            continue
        if args[0] in {"q", "quit", "exit"}:
            return
        if args[0] in {"help", "?"}:
            args = [*args[1:], "--help"]
        if readline and not any(
            "key" in arg or "secret" in arg or "://" in arg or "header" in arg or "body" in arg
            for arg in args
        ):
            readline.add_history(line)
        try:
            command.main(args, prog_name="pulse", standalone_mode=False)
        except EOFError:
            console.print()
            return
        except (KeyboardInterrupt, click.Abort):
            console.print()
        except click.ClickException as exc:
            exc.show()
        except SystemExit:
            pass
        except Exception as exc:
            said = " ".join(f"Unexpected {type(exc).__name__}: {exc}".split()).rstrip(":")
            err_console.print(Text.assemble(("Error  ", "err"), said), soft_wrap=True)
