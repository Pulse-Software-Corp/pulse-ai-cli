from __future__ import annotations

from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from pulse_cli.errors import PulseCliError

Schema = dict[str, Any]
Command = tuple[str, ...]
UPGRADE = "This CLI's contract may be older than Pulse. Upgrade with pip install -U pulse-ai-cli."


@cache
def document() -> Schema:
    path = Path(__file__).with_name("v2.yaml")
    spec = yaml.load(path.read_bytes(), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    if spec["info"]["version"] != "2":
        raise PulseCliError("Expected the Pulse API v2 contract. Reinstall pulse-ai-cli.")
    return spec


def resolve(schema: Schema) -> Schema:
    if "$ref" in schema:
        return document()["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema


@cache
def validator() -> Draft202012Validator:
    return Draft202012Validator(document())


def validate(schema: Schema, value: Any, label: str) -> None:
    error = next(validator().evolve(schema=schema).iter_errors(value), None)
    if error:
        field = ".".join([label, *map(str, error.absolute_path)])
        if error.validator == "required":
            issue = error.message
            missing = next(k for k in error.validator_value if k not in error.instance)
            hint = {"input_schema": "schema", "classifications": "category", "topics": "topic"}.get(
                missing
            )
            if hint:
                issue += f". Pass --{hint} or use --config-id."
        elif error.validator == "additionalProperties":
            issue = f"contains fields this CLI does not know. {UPGRADE}"
        elif error.validator in {"oneOf", "anyOf"}:
            issue = "doesn't match any allowed form"
        else:
            issue = f"expected {error.validator} {error.validator_value}"
        raise PulseCliError(f"{field} · {issue}")


def command_for(group: Command, method: str, *, job_group: bool) -> Command:
    """Use SDK names, keeping the type together for all steps of an eval."""
    if group[0] == "eval":
        if method == "list":
            return ("evals", *(("datasets",) if group[1:] == ("dataset",) else ()), "list")
        parts = method.split("_")
        if len(parts) > 1 and parts[1] in {"parse", "extract"}:
            action, kind, *suffix = parts
            if group[1:] == ("dataset",):
                return ("evals", kind, "dataset", action)
            if suffix:
                action = "-".join(suffix)
            elif group[1:] == ("run",) and action == "get":
                action = "status"
            return ("evals", kind, action)
    if group == ("parse", "batch"):
        group = ("batch",)
    if group == ("usage",) and method == "get":
        return group
    if job_group and method == "get":
        method = "status"
    return tuple(word.replace("_", "-") for word in (*group, method.removeprefix("get_")))


@dataclass(frozen=True)
class Operation:
    path: str
    verb: str
    spec: Schema
    job_group: bool

    @property
    def group(self) -> Command:
        return tuple(self.spec["x-fern-sdk-group-name"])

    @property
    def method(self) -> str:
        return self.spec["x-fern-sdk-method-name"]

    @property
    def command(self) -> Command:
        return command_for(self.group, self.method, job_group=self.job_group)

    @property
    def label(self) -> str:
        return "pulse " + " ".join(self.command)

    @property
    def starts_job(self) -> bool:
        return (
            (self.job_group or self.group == ("eval", "run"))
            and "202" in self.spec["responses"]
            and self.command[-1] == "run"
        )

    @property
    def confirm(self) -> bool:
        return (
            self.verb == "DELETE"
            or self.command[-1] == "rotate"
            or self.verb == "PATCH"
            and self.group == ("settings", "org")
        )

    def params(self, location: str) -> dict[str, Schema]:
        return {
            p["name"]: p["schema"]
            for p in self.spec.get("parameters", [])
            if p["in"] == location and p["name"].lower() != "pulse-version"
        }

    @cached_property
    def variants(self) -> list[Schema]:
        variants = []
        for media in self.spec.get("requestBody", {}).get("content", {}).values():
            schema = resolve(media["schema"])
            variants.extend(schema.get("oneOf", [schema]))
        return variants

    @cached_property
    def fields(self) -> dict[str, Schema]:
        return {k: v for variant in self.variants for k, v in variant.get("properties", {}).items()}

    @cached_property
    def config(self) -> dict[str, Schema]:
        return resolve(self.fields.get("config", {})).get("properties", {})

    def validate(self, body: Schema) -> None:
        if not self.variants and not body:
            return
        unknown = body.keys() - self.fields.keys()
        if unknown:
            raise PulseCliError(
                f"Unknown field {sorted(unknown)[0]!r}. See {self.label} -h. {UPGRADE}"
            )
        candidates = [v for v in self.variants if body.keys() <= v["properties"].keys()]
        if not candidates:
            raise PulseCliError(
                f"Incompatible options. Use one source and one config. See {self.label} -h."
            )

        def missing(variant: Schema) -> set[str]:
            return set(variant.get("required", [])) - body.keys()

        variant = min(candidates, key=lambda v: len(missing(v)))
        if missing(variant):
            choices = sorted({" + ".join(sorted(missing(v))) for v in candidates})
            raise PulseCliError(f"Provide {' or '.join(choices)}. See {self.label} -h.")
        validate(variant, body, "body")


def operations(spec: Schema) -> dict[Command, Operation]:
    routes = [
        (path, verb.upper(), data)
        for path, methods in spec["paths"].items()
        for verb, data in methods.items()
        if verb in {"get", "put", "post", "patch", "delete", "head", "options", "trace"}
    ]
    groups: dict[Command, set[str]] = {}
    for _, _, data in routes:
        group = tuple(data["x-fern-sdk-group-name"])
        groups.setdefault(group, set()).add(data["x-fern-sdk-method-name"])
    items = {}
    for path, verb, data in routes:
        group = tuple(data["x-fern-sdk-group-name"])
        op = Operation(path, verb, data, job_group={"run", "get", "get_result"} <= groups[group])
        if op.command in items:
            raise PulseCliError(f"Duplicate command {op.label} in v2 OpenAPI.")
        items[op.command] = op
    return items


@cache
def catalog() -> dict[Command, Operation]:
    return operations(document())
