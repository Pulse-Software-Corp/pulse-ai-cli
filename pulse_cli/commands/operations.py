from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from pulse_cli.api.contract import Operation, catalog
from pulse_cli.commands.options import all_pages_option, common_options, wait_options
from pulse_cli.commands.runner import execute
from pulse_cli.errors import PulseCliError
from pulse_cli.io.inputs import parameters

GROUP_HELP = {
    "parse": "Read files, folders or URLs as Markdown and elements.",
    "extract": "Fill a JSON Schema from a file or parse ID.",
    "classify": "Sort a document into your categories.",
    "split": "Find pages by topic.",
    "tables": "Read tables as HTML, Markdown or JSON.",
    "charts": "Rebuild chart data and export Excel, CSV or LAS.",
    "batch": "Parse up to 1,000 files, URLs or a cloud folder.",
    "pipeline": "Run a parse and its downstream steps.",
    "configs": "Manage saved configs for this product.",
    "evals": "Create datasets, score configs and compare runs.",
    "dataset": "Create, inspect or delete a dataset.",
    "datasets": "Browse datasets across eval types.",
    "settings": "Read organization settings.",
    "org": "Read organization settings.",
    "webhook": "Manage endpoints, events and signing secrets.",
}
EXAMPLES = {
    "parse": "pulse parse report.pdf --pages 1-5 -o report.md",
    "extract": "pulse extract invoice.pdf --schema invoice.json",
    "classify": "pulse classify scan.pdf -c invoice -c statement -c other",
    "split": "pulse split parse-ID -t Summary -t Financials",
    "tables": "pulse tables parse-ID --format md",
    "charts": "pulse charts parse-ID --export csv --download-exports ./charts",
    "batch": "pulse batch ./inbox --no-wait",
    "pipeline": "pulse pipeline report.pdf --config flow.json",
    "evals": "pulse evals parse run eval-ID --name baseline",
}
DASHBOARD_ONLY = {
    ("settings", "org", "update"): "An API key can't change organization settings. An admin "
    "changes them in the dashboard.",
}
EVAL_HELP = {
    ("evals", "list"): "List your evals.",
    ("datasets", "list"): "List your datasets.",
    ("dataset", "create"): "Create a dataset of documents and ground truth.",
    ("dataset", "get"): "Show a dataset.",
    ("dataset", "delete"): "Delete a dataset with its evals and runs.",
    ("create",): "Create an eval on a dataset.",
    ("get",): "Show an eval.",
    ("run",): "Run an eval with a config.",
    ("runs",): "List an eval's runs.",
    ("status",): "Show a run's progress.",
    ("result",): "Show a completed run's scores.",
    ("cancel",): "Cancel a run.",
}


class Product(click.Group):
    """Allow both 'pulse parse file.pdf' and 'pulse parse run file.pdf'."""

    def __init__(self, *args: Any, ids: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.ids = ids

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if (
            "run" in self.commands
            and args
            and args[0] not in self.commands
            and args[0] not in ("--help", "-h")
            and (self.ids is None or args[0].startswith((self.ids, "-")))
        ):
            args.insert(0, "run")
        return super().parse_args(ctx, args)


def _short_help(op: Operation) -> str:
    if op.command[0] == "evals":
        said = EVAL_HELP.get(op.command[-2:]) or EVAL_HELP.get(op.command[-1:])
        if said:
            return said
    first, _, rest = op.spec["summary"].partition(" ")
    return f"{first} {rest.lower()}".strip().rstrip(".") + "."


def _operation(op: Operation) -> click.Command:
    options = list(parameters(op))
    if op.starts_job:
        options += [
            click.Option(["--no-wait"], is_flag=True, help="Print the submitted ID and return."),
            *wait_options(),
        ]
    if op.command[-1] == "status":
        options += [
            click.Option(["--watch"], is_flag=True, help="Wait and fetch the result."),
            *wait_options(),
        ]
    if "cursor" in op.params("query"):
        options.append(all_pages_option())
    if op.confirm:
        options.append(
            click.Option(
                ["--yes", "-y"], is_flag=True, help="Confirm this action without prompting."
            )
        )
    if op.command[0] == "charts" and op.command[-1] in {"run", "result", "status"}:
        options.append(
            click.Option(
                ["--download-exports"],
                type=click.Path(path_type=Path),
                help="Decode chart exports into a directory.",
            )
        )
    example = EXAMPLES.get(op.command[0]) if op.starts_job else None
    if op.command == ("evals", "extract", "run"):
        example = "pulse evals extract run eval-ID --name baseline --schema invoice.json"
    description = op.spec["description"] if "description" in op.spec else op.spec["summary"]
    description = description.split(". ")[0].replace("`", "")
    if op.command in DASHBOARD_ONLY:
        description += ". " + DASHBOARD_ONLY[op.command]
    if "parse_id" in op.fields:
        description += ". A file or URL starts a billable parse first"

    def invoke(**values: Any) -> None:
        if op.command in DASHBOARD_ONLY:
            raise PulseCliError(DASHBOARD_ONLY[op.command])
        execute(op, values)

    return click.Command(
        op.command[-1],
        callback=invoke,
        params=[*options, *common_options()],
        hidden=op.command in DASHBOARD_ONLY,
        short_help=_short_help(op),
        help=f"{op.verb} {op.path}\n\n{description.rstrip('.')}.",
        epilog=f"Example   {example}" if example else None,
    )


def add_operations(root: click.Group) -> None:
    for command, op in catalog().items():
        group = root
        for index, part in enumerate(command[:-1]):
            existing = group.commands.get(part)
            if existing is None:
                help_text = GROUP_HELP.get(part, part.capitalize())
                if index == 1 and command[0] == "evals" and part in {"parse", "extract"}:
                    help_text = f"Manage {part} datasets, evals and runs."
                example = EXAMPLES.get(part) if index == 0 else None
                if example and (part, "run") in catalog():
                    example += f"\n\nUse pulse {part} run -h for all flags."
                ids = "eval-" if index == 1 and command[0] == "evals" else None
                existing = Product(part, help=help_text, epilog=example, ids=ids)
                group.add_command(existing)
            if not isinstance(existing, click.Group):
                raise PulseCliError(f"Conflicting OpenAPI group {part}")
            group = existing
        group.add_command(_operation(op))
