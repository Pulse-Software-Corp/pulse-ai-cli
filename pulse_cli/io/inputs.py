from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click
from jsonschema import Draft7Validator, SchemaError

from pulse_cli.api.client import Request
from pulse_cli.api.contract import Operation, Schema, catalog, resolve, validate
from pulse_cli.errors import PulseCliError

URLS = ("http://", "https://", "s3://", "gs://")
BATCH_EXTENSIONS = set(
    ".pdf .jpg .jpeg .png .tif .tiff .docx .pptx .xlsx .xlsm .xls .html .htm".split()
)
EXTENSIONS = BATCH_EXTENSIONS | {".webp", ".gif", ".bmp", ".xlsb", ".csv"}
MAX_UPLOAD = 100 * 1024 * 1024
PARSE_ID = re.compile(r"parse-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ALIASES = {
    "input_schema": ["--schema"],
    "page_range": ["--pages"],
    "prompt": ["-p"],
    "export_formats": ["--export", "-e"],
}
UNDESCRIBED = {
    "name": "A name for the config.",
    "file": "A local file to upload.",
    "classify.config": "The categories to choose from and the pages to read.",
    "classify.page_range": "The pages to classify, such as 1-3, 6, 8-end.",
    "classify.classifications": "The categories to choose from, or repeat --category instead.",
    "settings.name": "The organization's name.",
    "settings.address": "The organization's address.",
    "settings.default_api_version": "The API version of a request without a Pulse-Version header.",
}


def json_input(value: str, label: str) -> Any:
    """Accept JSON literals, files (with an optional @), or stdin."""
    try:
        if value == "-":
            value = sys.stdin.read()
        elif not value.lstrip().startswith(("{", "[")):
            value = Path(value.removeprefix("@")).expanduser().read_text(encoding="utf-8")
        return json.loads(value)
    except (OSError, ValueError, RuntimeError) as exc:
        raise PulseCliError(f"{label} needs JSON, a JSON file, or - for stdin ({exc}).") from exc


def _value(name: str, schema: Schema, value: Any) -> Any:
    spec = resolve(schema)
    if name in ("format", "export_formats"):
        choices = [x.strip() for item in value for x in item.split(",")]
        return "all" if choices == ["all"] else choices
    if spec.get("type") == "array" and resolve(spec["items"]).get("type") == "string":
        if value.startswith(("[", "@")) or value == "-":
            return json_input(value, name)
        return [item.strip() for item in value.split(",")]
    if spec.get("type") in {"object", "array"} or "oneOf" in spec:
        return json_input(value, name)
    return value


def _field_option(name: str, schema: Schema, key: str, undescribed: str) -> click.Option:
    spec = resolve(schema)
    flag = "--" + name.lower().replace("_", "-")
    kind = spec.get("type")
    description = spec.get("description") or schema.get("description") or undescribed
    help_text = description.split(". ")[0].rstrip(".")
    if len(help_text) > 115:
        help_text = help_text[:112].rsplit(" ", 1)[0] + "…"
    if kind == "boolean":
        return click.Option(
            [flag + "/" + ("--sync" if name == "async" else "--no-" + flag[2:]), key],
            default=None,
            help=help_text,
        )
    kwargs: Schema = {}
    if name in {"format", "export_formats"}:
        formats = next(item["items"]["enum"] for item in spec["anyOf"] if "items" in item)
        kwargs.update(
            multiple=True,
            metavar="FORMAT",
            help=f"Choose {', '.join(formats)} or all. Repeat or comma-separate values.",
        )
    elif spec.get("enum"):
        kwargs["type"] = click.Choice(spec["enum"])
    elif kind == "integer":
        kwargs["type"] = click.IntRange(spec.get("minimum"), spec.get("maximum"))
    elif kind == "number":
        kwargs["type"] = float
    elif kind == "array" and resolve(spec["items"]).get("type") == "string":
        kwargs["metavar"] = "LIST"
        help_text += ". Comma-separated, JSON or @file."
    elif kind in {"array", "object"} or "oneOf" in spec:
        kwargs["metavar"] = "JSON|FILE"
    kwargs.setdefault("help", help_text)
    return click.Option([flag, *ALIASES.get(name, []), key], **kwargs)


def parameters(op: Operation) -> Iterator[click.Parameter]:
    for name in op.params("path"):
        yield click.Argument([name])
    if op.starts_job:
        operand = "PARSE_ID|FILE|URL" if "parse_id" in op.fields else "FILE|DIR|URL"
        if op.group == ("eval", "run"):
            operand = "EVAL_ID"
        yield click.Argument(["inputs"], nargs=-1, metavar=f"[{operand}]")
    for location, fields in (
        ("query", op.params("query")),
        ("header", op.params("header")),
        ("body", op.fields),
        ("config", op.config),
    ):
        for name, spec in fields.items():
            said = UNDESCRIBED.get(f"{op.command[0]}.{name}") or UNDESCRIBED.get(name, "")
            yield _field_option(name, spec, _key(location, name), said)
    if op.variants:
        yield click.Option(
            ["--body"], metavar="JSON|FILE", help="Full v2 request. Use - for stdin."
        )
    if "topics" in op.config:
        yield click.Option(
            ["--topic", "-t"],
            multiple=True,
            metavar="NAME[:DESCRIPTION]",
            help="Repeat for each topic.",
        )
    if "classifications" in op.config:
        yield click.Option(
            ["--category", "-c"],
            multiple=True,
            metavar="NAME[:DESCRIPTION]",
            help="Repeat for each class.",
        )
    if "extensions" in op.config:
        for flag, description in [
            ("html", "Include HTML."),
            ("footnotes", "Link footnotes."),
            ("document-metadata", "Read file properties."),
            ("figure-descriptions", "Describe figures."),
            ("show-images", "Include figure images."),
        ]:
            yield click.Option(["--" + flag], is_flag=True, help=description)
        yield click.Option(
            ["--chunking"], type=click.Choice(["semantic"]), help="Split text by meaning."
        )
        yield click.Option(
            ["--chunk-size"], type=click.IntRange(20, 100000), help="Limit semantic chunk length."
        )
    if "export_formats" in op.config:
        yield click.Option(
            ["--zoom", "--agentic-zoom"], is_flag=True, help="Refine small chart regions."
        )


def _key(location: str, name: str) -> str:
    return location + "_" + name.lower().replace("-", "_")


def _read_fields(location: str, fields: Schema, values: Schema) -> Schema:
    result = {}
    for name, schema in fields.items():
        value = values.get(_key(location, name))
        if value is not None and value != ():
            result[name] = _value(name, schema, value)
    return result


def _combine(target: Schema, extra: Schema) -> None:
    for key, value in extra.items():
        if key in target:
            if isinstance(target[key], dict) and isinstance(value, dict):
                _combine(target[key], value)
                continue
            raise PulseCliError(f"Set {key} only once.")
        target[key] = value


def _named(value: str) -> Schema:
    name, _, desc = value.partition(":")
    return {"name": name.strip(), **({"description": desc.strip()} if desc.strip() else {})}


def _config_flags(op: Operation, values: Schema) -> Schema:
    config = _read_fields("config", op.config, values)
    for option, key in [("topic", "topics"), ("category", "classifications")]:
        if values.get(option):
            _combine(config, {key: [_named(item) for item in values[option]]})
    extensions: Schema = {
        name: True for name in ("footnotes", "document_metadata") if values.get(name)
    }
    if values.get("html"):
        extensions["additional_formats"] = ["html"]
    if values.get("chunking") or values.get("chunk_size"):
        strategy: Schema = {"strategy": "semantic"}
        if values.get("chunk_size"):
            strategy["max_characters"] = values["chunk_size"]
        extensions["chunking"] = {"strategies": [strategy]}
    if extensions:
        _combine(config, {"extensions": extensions})
    if values.get("figure_descriptions"):
        _combine(config, {"enhancements": {"figures": {"describe": ["all"]}}})
    if values.get("show_images"):
        _combine(config, {"enhancements": {"figures": {"include": True}}})
    if values.get("zoom"):
        _combine(config, {"enhancements": {"zoom": True}})
    return config


def default_model(op: Operation) -> str:
    spec = resolve(op.config["model"])
    return spec["default"] if "default" in spec else spec["enum"][0]


def _body(op: Operation, values: Schema) -> Schema:
    body = json_input(values["body"], "--body") if values.get("body") is not None else {}
    if not isinstance(body, dict):
        raise PulseCliError("--body needs a JSON object.")
    _combine(body, _read_fields("body", op.fields, values))
    flags = _config_flags(op, values)
    if flags:
        _combine(body, {"config": flags})
    if "config" in body and "config_id" in body:
        raise PulseCliError("Choose --config-id or inline config options.")
    if op.starts_job and "config_id" not in body and "config" in op.fields:
        body.setdefault("config", {})
    if isinstance(body.get("config"), dict) and "model" in op.config:
        body["config"].setdefault("model", default_model(op))
    if "async" in op.fields:
        body.setdefault("async", True)
        if values.get("no_wait") and body["async"] is False:
            raise PulseCliError("--no-wait requires async submission. Remove --sync.")
    return body


def _local(item: str) -> Path:
    try:
        return Path(item).expanduser()
    except RuntimeError as exc:
        raise PulseCliError(
            f"File not found: {item}. Pass a local file, a URL or a v2 parse ID."
        ) from exc


def _expand(inputs: tuple[str, ...], batch: bool) -> list[str]:
    sources = []
    for item in inputs:
        path = _local(item)
        if item.startswith(URLS) or not path.is_dir():
            sources.append(item)
            continue
        supported = BATCH_EXTENSIONS if batch else EXTENSIONS
        found = sorted(
            str(f)
            for f in path.rglob("*")
            if f.is_file()
            and not f.is_symlink()
            and f.suffix.lower() in supported
            and not any(piece.startswith(".") for piece in f.relative_to(path).parts)
        )
        if not found:
            raise PulseCliError(f"No supported documents in {path}.")
        sources.extend(found)
    return sources


def _sources(op: Operation, values: Schema) -> list[Schema]:
    inputs = values.get("inputs")
    if not inputs:
        return [{}]
    if op.group == ("eval", "run"):
        if len(inputs) != 1:
            raise PulseCliError("Pass one eval ID.")
        return [{"eval_id": inputs[0]}]
    sources = _expand(inputs, "files" in op.fields)
    if "files" in op.fields:
        if all(item.startswith(URLS) for item in sources):
            return [{"file_urls": sources}]
        if any(item.startswith(URLS) for item in sources):
            raise PulseCliError("Run separate batches for files and URLs.")
        return [{"files": sources}]
    result = []
    for item in sources:
        if "parse_id" in op.fields and PARSE_ID.fullmatch(item) and not Path(item).is_file():
            result.append({"parse_id": item})
        else:
            result.append({"file_url" if item.startswith(URLS) else "file": item})
    return result


def validate_path(path: dict[str, str]) -> None:
    for name, value in path.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value) or value == "configs":
            raise PulseCliError(f"Invalid {name}. Pass a single v2 ID.")
        if name in {
            "parse_id",
            "classify_id",
            "extract_id",
            "tables_id",
            "charts_id",
            "pipeline_id",
            "split_id",
            "batch_id",
            "webhook_id",
        } and not re.fullmatch(name.removesuffix("_id") + r"-[A-Za-z0-9_-]+", value):
            raise PulseCliError(f"Expected a v2 {name}.")


def _check_files(body: Schema) -> None:
    for file in [body["file"]] if "file" in body else body.get("files", []):
        path = _local(file)
        if not path.is_file():
            raise PulseCliError(
                f"File not found: {path}. Pass a local file, a URL or a v2 parse ID."
            )
        size = path.stat().st_size
        if size == 0:
            raise PulseCliError(f"{path} is empty.")
        if size > MAX_UPLOAD:
            raise PulseCliError(f"{path} exceeds 100 MB. Send a file URL.")


def requests_for(op: Operation, values: Schema) -> list[list[Request]]:
    """Validate every step, including the optional parse prerequisite, before spending credits."""
    path = {k: values[k] for k in op.params("path")}
    validate_path(path)
    query = _read_fields("query", op.params("query"), values)
    headers = _read_fields("header", op.params("header"), values)
    for k, v in query.items():
        validate(op.params("query")[k], v, k)
    for name, value in headers.items():
        if not value.isascii() or not value.isprintable():
            raise PulseCliError(f"Invalid {name} header.")
        validate(op.params("header")[name], value, name)
    body = _body(op, values)
    plans = []
    for source in _sources(op, values):
        plan = []
        actual = body.copy()
        if "parse_id" in op.fields and ("file" in source or "file_url" in source):
            parse_op = catalog()[("parse", "run")]
            parse = Request(
                parse_op,
                body={**source, "config": {"model": default_model(parse_op)}, "async": True},
            )
            parse.op.validate(parse.body)
            _check_files(parse.body)
            plan.append(parse)
            source = {"parse_id": "parse-PREVIOUS"}
        _combine(actual, source)
        op.validate(actual)
        _check_files(actual)
        if "parse_id" in actual:
            validate_path({"parse_id": actual["parse_id"]})
        config = actual.get("config", {})
        if "input_schema" in actual or "input_schema" in config:
            schema = actual.get("input_schema", config.get("input_schema"))
            if schema.get("type") != "object" or not schema.get("properties"):
                raise PulseCliError("--schema needs an object root with at least one property.")
            try:
                Draft7Validator.check_schema(schema)
            except SchemaError as exc:
                raise PulseCliError("--schema must be valid Draft 7 JSON Schema.") from exc
        if "weights" in actual and sum(actual["weights"].values()) != 100:
            raise PulseCliError("Eval weights must add up to 100.")
        plan.append(Request(op, path, actual, query, headers))
        plans.append(plan)
    return plans
