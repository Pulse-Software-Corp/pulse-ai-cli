from __future__ import annotations

from typing import Any

import click

from pulse_cli.api.contract import catalog
from pulse_cli.commands.options import all_pages_option, common_options, wait_options
from pulse_cli.commands.runner import execute
from pulse_cli.errors import PulseCliError
from pulse_cli.io.inputs import parameters
from pulse_cli.io.output import fail

PAGED = catalog()[("batch", "result")]


@click.group()
def jobs() -> None:
    """Look up, resume or cancel a v2 job by ID."""


def _job(action: str) -> click.Command:
    paging: list[click.Parameter] = []
    if action == "result":
        paging = [
            *(p for p in parameters(PAGED) if isinstance(p, click.Option)),
            all_pages_option(),
        ]

    def invoke(job_id: str, **values: Any) -> None:
        name = job_id.partition("-")[0]
        key = (name, action if action != "get" else "status")
        if name == "eval":
            run = job_id if job_id.startswith("eval-run-") else "RUN_ID"
            raise PulseCliError(
                f"Use pulse evals parse {key[1]} {run} or pulse evals extract {key[1]} {run}."
            )
        if key not in catalog() or (name, "run") not in catalog():
            raise PulseCliError("Use a v2 job ID such as parse-… or batch-….")
        op = catalog()[key]
        given = [p.opts[0] for p in paging if values.get(p.name or "")]
        if given and "cursor" not in op.params("query"):
            raise fail(f"A {name} result is not paged. Remove {' and '.join(given)}.", 2)
        values[next(iter(op.params("path")))] = job_id
        execute(op, values)

    params: list[click.Parameter] = [click.Argument(["job_id"]), *paging, *common_options()]
    if action == "get":
        params += [
            click.Option(["--watch"], is_flag=True, help="Wait and fetch the result."),
            *wait_options(),
        ]
    if action == "cancel":
        params.append(
            click.Option(
                ["--yes", "-y"], is_flag=True, help="Confirm this action without prompting."
            )
        )
    return click.Command(
        action,
        callback=invoke,
        params=params,
        help={
            "get": "Read status or --watch for the result.",
            "result": "Read the result.",
            "cancel": "Cancel the job.",
        }[action],
    )


for action in ("get", "result", "cancel"):
    jobs.add_command(_job(action))
