from __future__ import annotations

from pathlib import Path

import click


def common_options() -> list[click.Option]:
    return [
        click.Option(
            ["--json", "json_out"], is_flag=True, help="Print the complete JSON response."
        ),
        click.Option(
            ["--output", "-o"],
            type=click.Path(path_type=Path),
            help="Save as .json, parse .md, or in a directory.",
        ),
        click.Option(
            ["--dry-run"], is_flag=True, help="Validate and preview locally, without an API key."
        ),
        click.Option(["--api-key"], help="One-time API key. Defaults to PULSE_API_KEY or login."),
        click.Option(["--base-url"], help="Override the v2 API base URL."),
    ]


def all_pages_option() -> click.Option:
    return click.Option(["--all", "all_pages"], is_flag=True, help="Read all pages.")


def wait_options() -> list[click.Option]:
    return [
        click.Option(
            ["--timeout"],
            type=click.FloatRange(min=0, min_open=True),
            default=900,
            help="Maximum seconds to wait per job.",
            show_default=True,
        ),
        click.Option(
            ["--poll-interval"],
            type=click.FloatRange(min=0.05),
            default=2,
            help="Seconds between polls.",
            show_default=True,
        ),
    ]
