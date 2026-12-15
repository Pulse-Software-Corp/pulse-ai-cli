import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

SCHEMA = {"type": "object", "properties": {"total": {"type": "number"}}}
URL = "https://files.test/document.pdf"
PARSE_ID = "parse-0b8f1c2e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"


def test_parse_options_and_schema_stdin(invoke: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PULSE_API_KEY")
    result = invoke(
        [
            "parse",
            URL,
            "--document-metadata",
            "--html",
            "--footnotes",
            "--pages",
            "1-3",
            "--chunk-size",
            "400",
            "--figure-descriptions",
            "--show-images",
            "--dry-run",
        ]
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)[0]["body"]
    assert body == {
        "async": True,
        "file_url": URL,
        "config": {
            "model": "ultra-2",
            "page_range": "1-3",
            "extensions": {
                "additional_formats": ["html"],
                "document_metadata": True,
                "footnotes": True,
                "chunking": {"strategies": [{"strategy": "semantic", "max_characters": 400}]},
            },
            "enhancements": {"figures": {"describe": ["all"], "include": True}},
        },
    }
    result = invoke(
        ["extract", URL, "--schema", "-", "--format", "raw", "--dry-run"], stdin=json.dumps(SCHEMA)
    )
    parse, extract = json.loads(result.stdout)
    assert parse["path"] == "/parse" and parse["body"]["file_url"] == URL
    assert extract["path"] == "/extract" and extract["body"]["config"] == {
        "input_schema": SCHEMA,
        "format": ["raw"],
    }


def test_parse_before_extract_without_consuming_the_parse(invoke: Callable, tmp_path: Path) -> None:
    source = tmp_path / "invoice.pdf"
    source.write_bytes(b"%PDF- test")
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps(SCHEMA))
    seen = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/parse":
            assert b'filename="invoice.pdf"' in req.read() and b"%PDF- test" in req.read()
            return httpx.Response(202, json={"parse_id": "parse-123", "created_at": "now"})
        if req.url.path == "/parse/parse-123":
            return httpx.Response(
                200, json={"parse_id": "parse-123", "status": "completed", "created_at": "now"}
            )
        assert json.loads(req.content) == {
            "parse_id": "parse-123",
            "config": {"input_schema": SCHEMA, "effort": "high"},
            "async": True,
        }
        return httpx.Response(202, json={"extract_id": "extract-101", "created_at": "now"})

    result = invoke(
        ["extract", str(source), "--schema", "@" + str(schema), "--effort", "high", "--no-wait"],
        serve,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["extract_id"] == "extract-101"
    assert seen == ["/parse", "/parse/parse-123", "/extract"]


@pytest.mark.parametrize(
    ("args", "field", "value"),
    [
        (["extract", PARSE_ID, "--config-id", "config-1"], "config_id", "config-1"),
        (
            ["split", PARSE_ID, "-t", "Terms:Payment terms", "-t", "Names"],
            "config",
            {"topics": [{"name": "Terms", "description": "Payment terms"}, {"name": "Names"}]},
        ),
        (
            ["classify", URL, "-c", "Receipt", "-c", "Invoice"],
            "config",
            {"classifications": [{"name": "Receipt"}, {"name": "Invoice"}]},
        ),
        (["tables", PARSE_ID, "--format", "html,json"], "config", {"format": ["html", "json"]}),
        (
            [
                "evals",
                "extract",
                "run",
                "eval-A",
                "--schema",
                json.dumps(SCHEMA),
                "--name",
                "Baseline",
            ],
            "config",
            {"input_schema": SCHEMA},
        ),
        (
            [
                "evals",
                "parse",
                "create",
                "--dataset-id",
                "dataset-A",
                "--name",
                "Baseline",
                "--weights",
                '{"tables":100}',
            ],
            "weights",
            {"tables": 100},
        ),
        (["batch", URL, URL + "-2"], "file_urls", [URL, URL + "-2"]),
    ],
)
def test_shortcuts(invoke: Callable, args: list[str], field: str, value: object) -> None:
    result = invoke([*args, "--dry-run"])
    assert result.exit_code == 0, result.output
    (plan,) = json.loads(result.stdout)
    assert plan["body"][field] == value


def test_only_an_input_shaped_like_a_parse_id_is_one(
    invoke: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    missing = invoke(["extract", "parse-results.pdf", "--config-id", "config-1"])
    assert missing.exit_code == 1, missing.output
    assert "File not found: parse-results.pdf." in missing.stderr
    (plan,) = json.loads(invoke(["tables", PARSE_ID, "--dry-run"]).stdout)
    assert plan["body"]["parse_id"] == PARSE_ID
    (tmp_path / PARSE_ID).write_bytes(b"%PDF- test")
    parse, _ = json.loads(invoke(["tables", PARSE_ID, "--dry-run"]).stdout)
    assert (parse["path"], parse["body"]["file"]) == ("/parse", PARSE_ID)


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (["extract", URL], "--schema"),
        (["extract", URL, "--schema", "{}"], "object root"),
        (
            ["extract", URL, "--schema", '{"type":"object","properties":{"x":{"type":"bogus"}}}'],
            "Draft 7",
        ),
        (["extract", URL, "--schema", "[not-json]"], "needs JSON"),
        (["extract", URL, "--body", "[]"], "JSON object"),
        (["parse", URL, "--pages", "2-3-4"], "page_range"),
        (["parse", URL, "--config-id", "id", "--html"], "--config-id"),
        (["parse", URL, "--file-url", URL], "only once"),
        (["parse", URL, "--body", '{"v1_format":true}'], "Unknown field"),
        (
            ["parse", URL, "--body", '{"v1_format":true}'],
            "Upgrade with pip install -U pulse-ai-cli",
        ),
        (
            ["parse", URL, "--config", '{"added_later":1}'],
            "Upgrade with pip install -U pulse-ai-cli",
        ),
        (["parse", "~no-such-user-pulse/a.pdf"], "File not found: ~no-such-user-pulse/a.pdf"),
        (["parse", "--body", '{"file":"~no-such-user-pulse/a.pdf"}'], "File not found"),
        (["extract", URL, "--schema", "@~no-such-user-pulse/s.json"], "needs JSON"),
        (["parse", URL, "--sync", "--no-wait"], "--sync"),
        (["parse", URL, "--no-wait", "-o", "report.md"], "completed parse"),
        (
            [
                "evals",
                "parse",
                "create",
                "--dataset-id",
                "dataset-A",
                "--name",
                "test",
                "--weights",
                '{"words":99}',
            ],
            "100",
        ),
        (["batch", URL, "invoice.pdf"], "separate batches"),
        (["parse", "status", "legacyUUID"], "Expected a v2"),
        (["parse", "status", "parse-"], "Expected a v2"),
        (["jobs", "get", "parse-123/../usage"], "Invalid parse_id"),
        (["jobs", "get", "legacy_job"], "v2 job ID"),
    ],
)
def test_reject_before_charging(invoke: Callable, args: list[str], error: str) -> None:
    result = invoke(args)
    assert result.exit_code == 1 and error in result.stderr, result.output


def test_an_upload_stops_at_100_mb(invoke: Callable, tmp_path: Path) -> None:
    document = tmp_path / "large.pdf"
    with document.open("wb") as stream:
        stream.truncate(100 * 1024 * 1024)
    assert invoke(["parse", str(document), "--dry-run"]).exit_code == 0
    with document.open("ab") as stream:
        stream.truncate(100 * 1024 * 1024 + 1)
    result = invoke(["parse", str(document), "--dry-run"])
    assert result.exit_code == 1 and "exceeds 100 MB" in result.stderr


@pytest.mark.parametrize("failure", ["refused", "failed"])
def test_a_failure_after_the_parse_names_the_parse_to_reuse(
    invoke: Callable, tmp_path: Path, failure: str
) -> None:
    source = tmp_path / "invoice.pdf"
    source.write_bytes(b"%PDF- test")
    seen = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.url.path == "/parse":
            return httpx.Response(202, json={"parse_id": "parse-123", "created_at": "now"})
        if req.url.path == "/parse/parse-123":
            return httpx.Response(
                200, json={"parse_id": "parse-123", "status": "completed", "created_at": "now"}
            )
        if req.url.path == "/extract" and failure == "refused":
            problem = {"title": "Not found", "status": 404, "code": "RESOURCE_NOT_FOUND"}
            return httpx.Response(404, json={**problem, "detail": "No config config-wrong."})
        if req.url.path == "/extract":
            return httpx.Response(202, json={"extract_id": "extract-101", "created_at": "now"})
        return httpx.Response(
            200, json={"extract_id": "extract-101", "status": "failed", "created_at": "now"}
        )

    args = ["extract", str(source), "--config-id", "config-wrong", "--api-key", "pk_other_secret"]
    result = invoke(args, serve)
    assert result.exit_code == 1
    assert (
        "parse-123 finished. To use it without parsing again, run "
        "pulse extract run parse-123 --config-id config-wrong"
    ) in result.stderr
    assert "pk_other_secret" not in result.output
    assert seen.count(("POST", "/parse")) == 1


def test_walk_a_directory_and_validate_every_file_first(invoke: Callable, tmp_path: Path) -> None:
    folder = tmp_path / "nested"
    folder.mkdir()
    a, b = tmp_path / "a.pdf", folder / "scan.PNG"
    for item in (a, b, tmp_path / ".private.pdf", folder / "other.txt"):
        item.write_bytes(b"document")
    (folder / "link.pdf").symlink_to(a)
    for command in ("parse", "batch"):
        result = invoke([command, str(tmp_path), "--dry-run"])
        assert result.exit_code == 0, result.output
        plans = json.loads(result.stdout)
        selected = (
            plans[0]["body"]["files"]
            if command == "batch"
            else [item["body"]["file"] for item in plans]
        )
        assert selected == [str(a), str(b)]
    b.write_bytes(b"")
    assert "empty" in invoke(["parse", str(tmp_path)]).stderr
    assert "File not found" in invoke(["parse", str(a), str(tmp_path / "missing.pdf")]).stderr


@pytest.mark.parametrize("failure", ["timeout", "interrupt"])
def test_a_parse_that_outlasts_the_wait_names_the_step_to_run_on_it(
    invoke: Callable, tmp_path: Path, failure: str
) -> None:
    source = tmp_path / "invoice.pdf"
    source.write_bytes(b"%PDF- test")
    seen = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(202, json={"parse_id": "parse-123", "created_at": "now"})
        if failure == "interrupt":
            raise KeyboardInterrupt
        return httpx.Response(
            200, json={"parse_id": "parse-123", "status": "processing", "created_at": "now"}
        )

    args = ["extract", str(source), "--config-id", "config-1", "--timeout", "0.05"]
    result = invoke(args, serve)
    assert result.exit_code == (130 if failure == "interrupt" else 1)
    assert (
        "Stopped waiting for parse-123. When pulse jobs get parse-123 shows completed, run "
        "pulse extract run parse-123 --config-id config-1 --timeout 0.05"
    ) in result.stderr.replace("\n", " ")
    assert "pulse parse status" not in result.stderr
    assert seen == [("POST", "/parse"), ("GET", "/parse/parse-123")]


def test_a_step_still_running_at_the_limit_is_resumed_not_sent_again(
    invoke: Callable, tmp_path: Path
) -> None:
    source = tmp_path / "invoice.pdf"
    source.write_bytes(b"%PDF- test")

    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/parse":
            return httpx.Response(202, json={"parse_id": "parse-123", "created_at": "now"})
        if req.url.path == "/parse/parse-123":
            return httpx.Response(
                200, json={"parse_id": "parse-123", "status": "completed", "created_at": "now"}
            )
        if req.method == "POST":
            return httpx.Response(202, json={"extract_id": "extract-101", "created_at": "now"})
        return httpx.Response(
            200, json={"extract_id": "extract-101", "status": "processing", "created_at": "now"}
        )

    args = ["extract", str(source), "--config-id", "config-1", "--timeout", "0.05"]
    result = invoke(args, serve)
    said = " ".join(result.stderr.split())
    assert result.exit_code == 1
    assert "Resume with pulse extract status extract-101 --watch" in said
    assert "without parsing again" not in said


def test_ctrl_c_while_the_step_is_sent_still_names_the_parse(
    invoke: Callable, tmp_path: Path
) -> None:
    source = tmp_path / "invoice.pdf"
    source.write_bytes(b"%PDF- test")

    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/parse":
            return httpx.Response(202, json={"parse_id": "parse-123", "created_at": "now"})
        if req.url.path == "/parse/parse-123":
            return httpx.Response(
                200, json={"parse_id": "parse-123", "status": "completed", "created_at": "now"}
            )
        raise KeyboardInterrupt

    result = invoke(["extract", str(source), "--config-id", "config-1", "--sync"], serve)
    said = " ".join(result.stderr.split())
    assert result.exit_code == 130
    assert (
        "Stopped. The job may still be running. Find it on the platform with pulse open before "
        "you submit it again. parse-123 finished. If the step did not start, run "
    ) in said
    assert "without parsing again" not in said
    assert "pulse extract run parse-123 " in said and "--config-id config-1" in said
