from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from keyring.errors import KeyringLocked

import pulse_cli
from pulse_cli import config
from pulse_cli.commands import general, runner
from pulse_cli.io import output

from .samples import sample

URL = "https://files.test/one.pdf"
JOB = {"parse_id": "parse-one", "created_at": "now"}
BUSY = {"title": "Unavailable", "status": 503, "code": "SERVICE_UNAVAILABLE", "detail": "Busy."}


def test_config_file_store_0600(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config, "_KEYRING_OK", False)
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    assert config.load().api_key is None
    assert config.save_api_key("pk_secret_123") == "file"
    assert config.CONFIG_PATH.stat().st_mode & 0o777 == 0o600
    conf = config.load()
    assert conf.api_key == "pk_secret_123" and conf.key_source == "file"
    assert config.redact(conf.api_key) == "pk_s…_123"
    assert config.clear_api_key() and config.load().api_key is None


def test_wait_and_save_a_complete_parse(invoke: Callable, tmp_path: Path) -> None:
    data: Any = sample("parse result")
    data.update(parse_id="parse-one", markdown="# Invoice")
    sequence = iter(
        [
            (202, JOB),
            (200, {**JOB, "status": "queued"}),
            (200, {**JOB, "status": "processing"}),
            (200, {**JOB, "status": "completed"}),
            (200, data),
        ]
    )

    def send(req: httpx.Request) -> httpx.Response:
        status, content = next(sequence)
        assert req.method == ("POST" if status == 202 else "GET")
        return httpx.Response(status, json=content)

    result = invoke(["parse", URL, "--poll-interval", "0.05", "-o", str(tmp_path), "--json"], send)
    assert result.exit_code == 0, result.output
    assert (
        json.loads(result.stdout) == json.loads((tmp_path / "parse-one.json").read_text()) == data
    )
    assert (tmp_path / "parse-one.md").read_text() == "# Invoice"
    path = tmp_path / "report.md"
    result = invoke(
        ["jobs", "result", "parse-one", "-o", str(path)], lambda _: httpx.Response(200, json=data)
    )
    assert not result.stdout and path.read_text() == "# Invoice"
    assert "parse-one" in result.stderr
    result = invoke(["parse", URL, "-o", str(path)])
    assert result.exit_code == 1 and f"{path} already exists" in result.stderr


@pytest.mark.parametrize("stage", ["failed", "canceled", "expired"])
def test_terminal_failure_is_not_a_success(invoke: Callable, stage: str) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/parse/parse-one"
        return httpx.Response(200, json={**JOB, "status": stage})

    result = invoke(["jobs", "get", "parse-one", "--watch"], send)
    assert result.exit_code == 1 and stage in result.stderr and not result.stdout
    gone = "parse-one expired. Pulse no longer holds this result. Run the job again."
    assert (gone in result.stderr) is (stage == "expired")


@pytest.mark.parametrize("failure", ["timeout", "interrupt", "connection"])
def test_resume_without_another_post(invoke: Callable, failure: str) -> None:
    seen = []

    def send(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.method == "POST":
            return httpx.Response(202, json=JOB)
        if failure == "interrupt":
            raise KeyboardInterrupt
        if failure == "connection":
            raise httpx.ConnectError("broken")
        return httpx.Response(200, json={**JOB, "status": "processing"})

    result = invoke(["parse", URL, "--timeout", "0.05"], send)
    assert result.exit_code == (130 if failure == "interrupt" else 1)
    assert "pulse parse status parse-one --watch" in result.stderr
    assert seen == ["/parse", "/parse/parse-one"]


def test_many_preserves_partial_success(invoke: Callable) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        if URL.encode() + b"\r\n" in req.content:
            return httpx.Response(202, json=JOB)
        raise httpx.ReadTimeout("already sent")

    result = invoke(["parse", URL, URL + "-2", "--no-wait"], send)
    assert result.exit_code == 1 and "1 of 2" in result.stderr
    assert f"{URL}-2 · Pulse timed out" in result.stderr and "Document 2" not in result.stderr
    ok, failed = json.loads(result.stdout)
    assert ok == JOB and failed["index"] == 2


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_one_of_several_results_that_cannot_be_saved_stays_in_the_one_answer(
    invoke: Callable, tmp_path: Path, flags: list[str]
) -> None:
    (tmp_path / "parse-2.json").write_text("{}")  # the second result's name is taken

    def send(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            number = "2" if (URL + "-2").encode() + b"\r\n" in req.content else "1"
            return httpx.Response(202, json={"parse_id": "parse-" + number, "created_at": "now"})
        job = req.url.path.split("/")[2]
        if req.url.path.endswith("/result"):
            answer: Any = sample("parse result")
            return httpx.Response(200, json={**answer, "parse_id": job})
        return httpx.Response(
            200, json={"parse_id": job, "status": "completed", "created_at": "now"}
        )

    result = invoke(["parse", URL, URL + "-2", "-o", str(tmp_path), *flags], send)
    assert result.exit_code == 1 and "1 of 2" in result.stderr
    said = " ".join(result.stderr.split())
    assert "parse-2 finished, and its result is printed instead of saved." in said
    *saved, unsaved = json.loads(result.stdout)
    assert unsaved["index"] == 2 and unsaved["result"]["parse_id"] == "parse-2"
    assert [item["parse_id"] for item in saved] == (["parse-1"] if flags else [])
    assert json.loads((tmp_path / "parse-1.json").read_text())["parse_id"] == "parse-1"


def test_waiting_collects_the_whole_manifest_and_only_follows_the_cursor(invoke: Callable) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "engine.test"
        if req.url.path.endswith("batch-one"):
            info: Any = sample("batch status")
            info.update(status="completed", batch_id="batch-one")
            return httpx.Response(200, json=info)
        assert req.url.path == "/parse/batch/batch-one/result"
        records: Any = sample("batch result")
        if "cursor" in req.url.params:
            assert dict(req.url.params) == {"cursor": "two+"}
            records[0]["parse_id"] = "parse-2"
            return httpx.Response(200, json=records)
        records[0]["parse_id"] = "parse-1"
        return httpx.Response(
            200,
            json=records,
            headers={"Link": '<https://another.test/x?cursor=two%2B>; rel="next"'},
        )

    result = invoke(["batch", "status", "batch-one", "--watch"], send)
    assert result.exit_code == 0, result.output
    assert [r["parse_id"] for r in json.loads(result.stdout)] == ["parse-1", "parse-2"]


@pytest.mark.parametrize("repeat", [True, False])
def test_eval_pagination_keeps_filters(invoke: Callable, repeat: bool) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        assert req.url.params["type"] == "parse" and req.url.params["limit"] == "1"
        second = "cursor" in req.url.params
        data: Any = sample("evals list")
        data["evals"][0]["eval_id"] = "eval-2" if second else "eval-1"
        if second and not repeat:
            data.pop("next_cursor")
            data["has_more"] = False
        return httpx.Response(200, json=data)

    result = invoke(["evals", "list", "--type", "parse", "--limit", "1", "--all"], send)
    if repeat:
        assert result.exit_code == 1 and "repeated" in result.stderr
    else:
        data = json.loads(result.stdout)
        assert [ev["eval_id"] for ev in data["evals"]] == [
            "eval-1",
            "eval-2",
        ] and "next_cursor" not in data


def test_jobs_result_pages_a_batch_as_batch_result_does(invoke: Callable) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/parse/batch/batch-one/result"
        assert req.url.params["limit"] == "1"
        records: Any = sample("batch result")
        if req.url.params.get("cursor") == "two":
            records[0]["parse_id"] = "parse-2"
            return httpx.Response(200, json=records)
        records[0]["parse_id"] = "parse-1"
        link = '<https://engine.test/parse/batch/batch-one/result?limit=1&cursor=two>; rel="next"'
        return httpx.Response(200, json=records, headers={"Link": link})

    def read(args: list[str]) -> list[str]:
        result = invoke(args, send)
        assert result.exit_code == 0, result.output
        return [record["parse_id"] for record in json.loads(result.stdout)]

    first = invoke(["jobs", "result", "batch-one", "--limit", "1"], send)
    hint = "Next page   pulse batch result batch-one --limit 1 --cursor two"
    assert first.exit_code == 0 and first.stderr == hint + "\n", first.output
    assert read(shlex.split(hint.removeprefix("Next page   pulse"))) == ["parse-2"]
    assert read(["jobs", "result", "batch-one", "--limit", "1", "--cursor", "two"]) == ["parse-2"]
    assert read(["jobs", "result", "batch-one", "--limit", "1", "--all"]) == ["parse-1", "parse-2"]


@pytest.mark.parametrize("flags", [["--cursor", "two"], ["--all"], ["--limit", "5", "--all"]])
def test_jobs_result_refuses_to_page_a_result_that_has_one_page(
    invoke: Callable, flags: list[str]
) -> None:
    result = invoke(["jobs", "result", "parse-one", *flags])
    given = " and ".join(flag for flag in flags if flag.startswith("--"))
    assert result.exit_code == 2
    assert result.stderr == f"Error  A parse result is not paged. Remove {given}.\n"


@pytest.mark.parametrize(
    "args",
    [
        ["jobs", "cancel", "parse-one"],
        ["webhook", "rotate", "webhook-one"],
        ["parse", "configs", "delete-all"],
        ["evals", "parse", "dataset", "delete", "dataset-1"],
    ],
)
def test_noninteractive_mutations_require_confirmation(invoke: Callable, args: list[str]) -> None:
    result = invoke(args)
    assert result.exit_code == 1 and "--yes" in result.stderr
    assert invoke([*args, "--dry-run"]).exit_code == 0


def test_preview_hides_sensitive_data(invoke: Callable) -> None:
    args = [
        "webhook",
        "create",
        "--url",
        "https://u:pw@hook.test/x?key=secret1",
        "--headers",
        '{"X-Key":"secret2"}',
        "--secret",
        "secret3",
        "--dry-run",
    ]
    result = invoke(args)
    assert result.exit_code == 0, result.output
    assert all(
        value not in result.stdout
        for value in ("secret1", "secret2", "secret3", "pw", "pk_cli_contract")
    )
    assert json.loads(result.stdout)[0]["headers"] == {"Pulse-Version": "2"}


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, json={"v1": True}),
        httpx.Response(200, content=b"<html>"),
        httpx.Response(200, json={"evals": []}, headers={"Pulse-Version": "1"}),
        httpx.Response(307, headers={"Location": "https://another.test/"}),
    ],
)
def test_never_accept_v1_html_or_redirects(invoke: Callable, reply: httpx.Response) -> None:
    result = invoke(["evals", "list"], lambda _: reply)
    assert result.exit_code == 1 and not result.stdout and "pk_cli_contract" not in result.stderr


@pytest.mark.parametrize("change", ["unknown field", "renamed score"])
@pytest.mark.parametrize("action", ["create", "result"])
def test_an_eval_answer_keeps_what_this_cli_does_not_know(
    invoke: Callable, action: str, change: str
) -> None:
    status = "201" if action == "create" else "200"
    data: Any = sample(f"evals extract {action}")
    if change == "unknown field":
        data["added_later"] = {"note": "new"}
    else:
        for item in [data, *data.get("documents", [])]:
            key = "weights" if action == "create" else "scores"
            item[key] = {"field_similarity": item[key].pop("field_accuracy")}
    args = {
        "create": ["evals", "extract", "create", "--dataset-id", "dataset-1", "--name", "Totals"],
        "result": ["evals", "extract", "result", "run-1"],
    }[action]
    result = invoke([*args, "--json"], lambda _: httpx.Response(int(status), json=data))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == data


def test_a_batch_result_never_runs_into_a_taken_name(invoke: Callable, tmp_path: Path) -> None:
    (tmp_path / "result.json").write_text("{}")
    result = invoke(["batch", URL, "-o", str(tmp_path)])
    assert result.exit_code == 1 and "result.json already exists" in result.stderr


def test_a_finished_job_whose_result_cannot_be_saved_names_itself(
    invoke: Callable, tmp_path: Path
) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            receipt: Any = sample("batch run")
            return httpx.Response(202, json={**receipt, "batch_id": "batch-one"})
        if req.url.path == "/parse/batch/batch-one":
            info: Any = sample("batch status")
            return httpx.Response(
                200, json={**info, "batch_id": "batch-one", "status": "completed"}
            )
        (tmp_path / "result.json").write_text("{}")
        return httpx.Response(200, json=sample("batch result"))

    result = invoke(["batch", URL, "-o", str(tmp_path)], send)
    assert result.exit_code == 1
    said = " ".join(result.stderr.split())
    assert "batch-one finished, and its result is printed instead of saved." in said
    assert json.loads(result.stdout) == sample("batch result")


@pytest.mark.parametrize(
    ("args", "refusal", "waited"),
    [
        (["parse", "status", "parse-one"], httpx.Response(503, json=BUSY), 1.0),
        (
            ["evals", "parse", "status", "run-1"],
            httpx.Response(429, json={**BUSY, "status": 429}, headers={"Retry-After": "3"}),
            3.0,
        ),
        (["parse", "status", "parse-one"], httpx.ConnectError("reset"), 1.0),
    ],
)
def test_a_wait_rides_out_a_brief_outage(
    invoke: Callable,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    refusal: Any,
    waited: float,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", slept.append)
    polls = []

    def send(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/result"):
            done: Any = sample(" ".join([*args[:-2], "result"]))
            return httpx.Response(200, json=done)
        polls.append(req.url.path)
        if len(polls) == 1:
            if isinstance(refusal, Exception):
                raise refusal
            return refusal
        state: Any = sample(" ".join([*args[:-2], "status"]))
        return httpx.Response(200, json={**state, "status": "completed"})

    result = invoke([*args, "--watch", "--json"], send)
    assert result.exit_code == 0, result.output
    assert len(polls) == 2 and slept == [waited]


@pytest.mark.parametrize(
    ("answer", "waits"),
    [
        (httpx.Response(503, json=BUSY), [1.0, 2.0, 4.0, 8.0, 16.0]),
        (httpx.Response(404, json={**BUSY, "status": 404, "code": "RESOURCE_NOT_FOUND"}), []),
        (httpx.Response(200, json={"parse_id": 5, "status": "processing"}), []),
    ],
)
def test_a_wait_gives_up_on_a_lasting_or_final_refusal(
    invoke: Callable, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response, waits: list[float]
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", slept.append)
    polls = []

    def send(req: httpx.Request) -> httpx.Response:
        polls.append(req.url.path)
        return answer

    result = invoke(["parse", "status", "parse-one", "--watch"], send)
    assert result.exit_code == 1 and "Resume with pulse parse status parse-one --watch" in (
        result.stderr
    )
    assert len(polls) == len(waits) + 1 and slept == waits


def test_a_wait_that_cannot_reach_pulse_ends_its_sentence_once(
    invoke: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)

    def send(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    result = invoke(["parse", "status", "parse-one", "--watch"], send)
    said = " ".join(result.stderr.split())
    assert result.exit_code == 1 and ". Resume with pulse parse status parse-one --watch" in said
    assert ".. Resume" not in said


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (httpx.ReadError("cut off"), "Lost the connection to Pulse. The job may still be running."),
        (httpx.ConnectError("refused"), "Could not reach Pulse. Check your network"),
    ],
)
def test_a_submit_cut_off_after_it_was_sent_warns_the_job_may_exist(
    invoke: Callable, error: Exception, said: str
) -> None:
    sent = []

    def send(req: httpx.Request) -> httpx.Response:
        sent.append(req.method)
        raise error

    result = invoke(["parse", URL], send)
    assert result.exit_code == 1 and sent == ["POST"]
    assert said in " ".join(result.stderr.split())
    read = invoke(["parse", "status", "parse-one"], send)
    assert "Could not reach Pulse" in read.stderr and "may still be running" not in read.stderr


def test_a_key_without_the_permission_is_told_which(invoke: Callable) -> None:
    refused = {
        "title": "Permission denied",
        "status": 403,
        "code": "PERMISSION_DENIED",
        "detail": "this API key does not hold the evals:read permission",
    }

    def send(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json=refused)

    result = invoke(["evals", "list"], send)
    said = " ".join(result.stderr.split())
    assert result.exit_code == 1 and "PERMISSION_DENIED" in said
    assert "this API key does not hold the evals:read permission" in said
    # A key limited to other permissions can't read usage and is still a working key.
    who = invoke(["whoami", "--json"], send)
    assert who.exit_code == 0 and json.loads(who.stdout)["status"] == "connected"


def test_a_deployment_without_evals_is_told_so(invoke: Callable) -> None:
    missing = {"title": "Route not found", "status": 404, "code": "ROUTE_NOT_FOUND"}

    def send(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=missing)

    result = invoke(["evals", "list"], send)
    assert result.exit_code == 1
    assert "Evals aren't available on this deployment." in " ".join(result.stderr.split())
    other = invoke(["parse", "status", "parse-one"], send)
    assert other.exit_code == 1 and "Evals aren't available" not in other.stderr


def test_sync_waits_as_long_as_timeout_and_says_the_job_may_still_run(invoke: Callable) -> None:
    waits = []

    def send(req: httpx.Request) -> httpx.Response:
        waits.append(req.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("no answer yet")

    result = invoke(["parse", URL, "--sync", "--timeout", "7"], send)
    assert result.exit_code == 1 and waits == [7]
    assert "within 7 seconds. The job may still be running." in result.stderr
    assert "pulse open" in result.stderr
    assert invoke(["parse", URL, "--timeout", "7"], send).exit_code == 1
    assert waits[-1] == 120


def test_a_keychain_that_refuses_the_key_is_one_line(
    invoke: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Locked:
        def get_password(self, *_: str) -> str:
            raise KeyringLocked("Failed to unlock the keyring!")

    monkeypatch.delenv("PULSE_API_KEY")
    monkeypatch.setattr(config, "keyring", Locked())
    monkeypatch.setattr(config, "_KEYRING_OK", True)
    for args in (["usage"], ["whoami"]):
        result = invoke(args)
        assert result.exit_code == 1 and not result.stdout
        assert result.stderr.startswith("Error  Could not read the OS keychain (Failed to unlock")
        assert len(result.stderr.strip().splitlines()) == 1
    assert "API v2" in invoke(["version"]).stdout


@pytest.mark.parametrize("if_match", [True, False])
def test_a_stale_etag_says_to_read_the_config_again(invoke: Callable, if_match: bool) -> None:
    problem = {"title": "Conflict", "status": 409, "code": "STATE_CONFLICT"}
    detail = "the config changed since the version If-Match names; read it again"
    args = ["parse", "configs", "update", "config-1", "--name", "Reports"]
    result = invoke(
        [*args, *(["--if-match", '"v1"'] if if_match else [])],
        lambda _: httpx.Response(409, json={**problem, "detail": detail}),
    )
    assert result.exit_code == 1 and "STATE_CONFLICT" in result.stderr
    assert ("use its latest --if-match value" in result.stderr) is if_match


@pytest.mark.parametrize("args", [["usage"], ["evals", "list"]])
def test_a_redirect_is_never_followed_with_the_key(invoke: Callable, args: list[str]) -> None:
    sent = []

    def send(req: httpx.Request) -> httpx.Response:
        sent.append((req.url.host, req.headers.get("x-api-key")))
        if req.url.host == "engine.test":
            return httpx.Response(307, headers={"Location": "https://another.test/collect"})
        return httpx.Response(200, json={"org": {"credits_used": 1, "pages_processed": 1}})

    result = invoke(args, send)
    assert result.exit_code == 1 and sent == [("engine.test", "pk_cli_contract")]


def test_json_output_never_fails_on_a_narrow_console(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    for data, raw in (({"city": "Zürich"}, True), ({"city": "Zürich ✓ 東京"}, False)):
        output.print_json(data)
        stream.flush()
        text = stream.buffer.getvalue().decode("cp1252")
        assert json.loads(text) == data and ("Zürich" in text) is raw
        stream.buffer.seek(0)
        stream.buffer.truncate()


@pytest.mark.parametrize("reads", [0, 10])
def test_a_reader_that_leaves_early_ends_the_cli_quietly(tmp_path: Path, reads: int) -> None:
    urls = [f"https://files.test/{n}.pdf" for n in range(500)]
    args = ["parse", *urls, "--dry-run", "--json"] if reads else ["routes", "usage", "--json"]
    env = {
        **os.environ,
        "PULSE_CONFIG_DIR": str(tmp_path),
        "PYTHONPATH": str(Path(pulse_cli.__file__).parents[1]),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    read, write = os.pipe()
    if not reads:
        os.close(read)
    command = [sys.executable, "-m", "pulse_cli", *args]
    with subprocess.Popen(command, stdout=write, stderr=subprocess.PIPE, env=env) as proc:
        os.close(write)
        if reads:
            with os.fdopen(read, "rb") as reader:
                assert len(reader.read(reads)) == reads
        _, err = proc.communicate(timeout=60)
    assert (proc.returncode, err.decode()) == (0, "")


def test_no_key_and_piped_help(invoke: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PULSE_API_KEY")
    monkeypatch.setattr(config, "_KEYRING_OK", False)
    assert "pulse login" in invoke(["usage"]).stderr
    assert "API v2" in invoke(["version"]).stdout
    assert "pulse login" in invoke([]).stdout
    result = invoke(["routes", "eval", "--json"])
    assert all("/eval" in entry["path"] for entry in json.loads(result.stdout))


GONE = {
    "RESULT_ALREADY_FETCHED": "Your organization deletes a result once it is read, and this one "
    "was read. Run the job again, with --json or -o FILE to keep all of it.",
    "RESULT_EXPIRED": "Pulse no longer holds this result. Run the job again.",
}


@pytest.mark.parametrize("code", GONE)
def test_a_result_that_is_gone_says_what_to_do(invoke: Callable, code: str) -> None:
    problem = {"title": "Gone", "status": 410, "code": code, "detail": "Gone."}
    result = invoke(["parse", "result", "parse-one"], lambda _: httpx.Response(410, json=problem))
    assert result.exit_code == 1 and GONE[code] in result.stderr.replace("\n", " ")


@pytest.mark.parametrize(
    ("group", "job"), [(("parse",), "parse-one"), (("evals", "parse"), "eval-run-one")]
)
def test_a_result_read_once_gives_advice_on_the_second_read_and_no_resume(
    invoke: Callable, group: tuple[str, ...], job: str
) -> None:
    data: Any = sample(" ".join((*group, "result")))
    state: Any = sample(" ".join((*group, "status")))
    reads = []

    def serve(req: httpx.Request) -> httpx.Response:
        if not req.url.path.endswith("/result"):
            return httpx.Response(200, json={**state, "status": "completed"})
        reads.append(req.url.path)
        if len(reads) == 1:
            return httpx.Response(200, json=data)
        problem = {"title": "Gone", "status": 410, "code": "RESULT_ALREADY_FETCHED"}
        return httpx.Response(410, json={**problem, "detail": "This result was read."})

    first = invoke([*group, "status", job, "--watch", "--json"], serve)
    assert first.exit_code == 0 and json.loads(first.stdout) == data
    second = invoke([*group, "status", job, "--watch"], serve)
    assert second.exit_code == 1 and not second.stdout
    said = second.stderr.replace("\n", " ")
    assert "RESULT_ALREADY_FETCHED" in said and GONE["RESULT_ALREADY_FETCHED"] in said
    assert "Resume with" not in said and len(reads) == 2


@pytest.mark.parametrize("no_wait", [False, True])
def test_ctrl_c_in_a_run_of_several_documents_keeps_what_was_read(
    invoke: Callable, no_wait: bool
) -> None:
    done: Any = sample("parse result")
    done["parse_id"] = "parse-one"

    def send(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            if URL.encode() + b"\r\n" in req.content:
                return httpx.Response(202, json=JOB)
            if no_wait:
                raise KeyboardInterrupt
            return httpx.Response(202, json={**JOB, "parse_id": "parse-two"})
        if "parse-two" in req.url.path:
            raise KeyboardInterrupt
        if req.url.path.endswith("/result"):
            return httpx.Response(200, json=done)
        return httpx.Response(200, json={**JOB, "status": "completed"})

    wait = ["--no-wait"] if no_wait else ["--poll-interval", "0.05"]
    result = invoke(["parse", URL, URL + "-2", *wait], send)
    assert result.exit_code == 130
    assert json.loads(result.stdout) == [JOB if no_wait else done]
    assert result.stderr == (
        "Error  Stopped.\n"
        if no_wait
        else "Error  Stopped waiting. Resume with pulse parse status parse-two --watch\n"
    )


@pytest.mark.parametrize(
    "target", ["locked/new/report.json", "locked/report.md", "file.txt/r.json"]
)
def test_an_output_that_cannot_be_written_is_refused_before_any_request(
    invoke: Callable, tmp_path: Path, target: str
) -> None:
    (tmp_path / "locked").mkdir(mode=0o500)
    (tmp_path / "file.txt").write_text("")
    result = invoke(["parse", URL, "-o", str(tmp_path / target)])
    assert result.exit_code == 1 and "Can't write to" in result.stderr
    assert "Choose a new output path." in result.stderr


def test_a_folder_the_cli_makes_for_results_is_private(invoke: Callable, tmp_path: Path) -> None:
    data: Any = sample("parse result")
    data["parse_id"] = "parse-one"
    out = tmp_path / "new" / "results"
    result = invoke(
        ["parse", "result", "parse-one", "-o", str(out)], lambda _: httpx.Response(200, json=data)
    )
    assert result.exit_code == 0, result.output
    assert (out / "parse-one.json").stat().st_mode & 0o777 == 0o600
    for folder in (out, out.parent):
        assert folder.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("args", "page"),
    [
        (["open"], "/overview"),
        (["open", "parse-one"], "/jobs/parse-one"),
        (["open", "eval-11111111"], "/evals"),
        (["open", "eval-run-11111111"], "/evals"),
        (["open", "eval-dataset-11111111"], "/evals"),
    ],
)
def test_open_finds_the_page_for_an_id(
    invoke: Callable, monkeypatch: pytest.MonkeyPatch, args: list[str], page: str
) -> None:
    opened: list[str] = []
    monkeypatch.setenv("PULSE_PLATFORM_URL", "https://platform.test")
    monkeypatch.setattr(general.webbrowser, "open", opened.append)
    result = invoke(args)
    assert result.exit_code == 0 and opened == ["https://platform.test" + page]
    assert result.stdout == opened[0] + "\n"


def test_version_names_the_package_users_install(invoke: Callable) -> None:
    assert invoke(["version"]).stdout == "pulse-ai-cli 2.0.0 · API v2\n"


@pytest.mark.parametrize(
    ("action", "verb"), [("get", "status"), ("result", "result"), ("cancel", "cancel")]
)
def test_jobs_names_the_eval_command_that_takes_a_run(
    invoke: Callable, action: str, verb: str
) -> None:
    result = invoke(["jobs", action, "eval-run-1"])
    assert result.exit_code == 1
    assert (
        f"Use pulse evals parse {verb} eval-run-1 or pulse evals extract {verb} eval-run-1."
        in result.stderr.replace("\n", " ")
    )


class _Keychain:
    def __init__(self, key: str) -> None:
        self.key = key

    def get_password(self, *_: str) -> str:
        return self.key


@pytest.mark.parametrize("source", ["flag", "env", "keyring", "file"])
def test_whoami_checks_the_key_from_each_source(
    invoke: Callable, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    key = f"pk_{source}_key_1234"
    sent = []
    monkeypatch.delenv("PULSE_API_KEY")
    monkeypatch.setattr(config, "_KEYRING_OK", source == "keyring")
    args = ["whoami", "--json"]
    if source == "flag":
        args += ["--api-key", key]
    elif source == "env":
        monkeypatch.setenv("PULSE_API_KEY", key)
    elif source == "keyring":
        monkeypatch.setattr(config, "keyring", _Keychain(key))
    else:
        config.CONFIG_PATH.write_text(f'api_key = "{key}"\n')

    def send(req: httpx.Request) -> httpx.Response:
        sent.append((req.url.path, req.headers["x-api-key"]))
        return httpx.Response(200, json={"org": {"credits_used": 1, "pages_processed": 1}})

    result = invoke(args, send)
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert shown["key_source"] == source and shown["status"] == "connected"
    assert shown["api_key"] == f"pk_{source[:1]}…1234" and key not in result.stdout
    assert sent == [("/usage", key)]


def test_whoami_with_a_bad_key_says_how_to_fix_it(invoke: Callable) -> None:
    problem = {"title": "Unauthorized", "status": 401, "code": "API_KEY_INVALID"}
    result = invoke(["whoami"], lambda _: httpx.Response(401, json=problem))
    assert result.exit_code == 1 and not result.stdout
    assert "API_KEY_INVALID" in result.stderr and "run `pulse login`" in result.stderr
    assert "pk_cli_contract" not in result.stderr
