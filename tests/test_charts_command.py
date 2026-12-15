import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from pulse_cli.errors import PulseCliError
from pulse_cli.io import output

from .samples import sample

PARSE_ID = "parse-0b8f1c2e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"


def test_chart_command_forwards_current_contract(invoke: Callable) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/charts"
        assert json.loads(req.content) == {
            "async": True,
            "parse_id": PARSE_ID,
            "config": {
                "page_range": "1, 3-4",
                "data_points": 42,
                "export_formats": ["excel", "csv"],
                "enhancements": {"zoom": True},
            },
        }
        return httpx.Response(202, json={"charts_id": "charts-42", "created_at": "now"})

    result = invoke(
        [
            "charts",
            PARSE_ID,
            "--pages",
            "1, 3-4",
            "--data-points",
            "42",
            "--zoom",
            "-e",
            "excel",
            "-e",
            "csv",
            "--no-wait",
        ],
        send,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["charts_id"] == "charts-42"


@pytest.mark.parametrize(
    ("filename", "payload", "expected"),
    [
        ("chart.csv", base64.b64encode(b"a,b").decode(), "Saved"),
        ("../outside.csv", "YQ==", "unsafe"),
        ("/outside.csv", "YQ==", "unsafe"),
        ("chart.csv", "!", "Invalid chart export"),
    ],
)
def test_charts_result_exports(
    invoke: Callable, tmp_path: Path, filename: str, payload: str, expected: str
) -> None:
    answer: Any = sample("charts result")
    answer["exports"][0].update(filename=filename, content_base64=payload)
    out = tmp_path / "exports"
    args = ["charts", "result", "charts-12", "--download-exports", str(out)]

    def send(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/charts/charts-12/result"
        return httpx.Response(200, json=answer)

    result = invoke(args, send)
    assert expected in result.stderr, result.output
    assert not (tmp_path / "outside.csv").exists()
    if expected == "Saved":
        assert result.exit_code == 0
        path = out / filename
        assert path.read_bytes() == b"a,b" and path.stat().st_mode & 0o777 == 0o600
        assert invoke(args, send).exit_code == 0
        assert (out / answer["charts_id"] / filename).read_bytes() == b"a,b"
        result = invoke(args, send)
        assert result.exit_code == 1 and "already exists" in result.stderr
        said = " ".join(result.stderr.split())
        assert "charts-12 finished, and its result is printed instead of saved." in said
        assert json.loads(result.stdout) == answer
    else:
        assert result.exit_code == 1


def test_two_chart_jobs_into_one_folder_keep_both(invoke: Callable, tmp_path: Path) -> None:
    def send(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            parse_id = json.loads(req.content)["parse_id"]
            return httpx.Response(
                202, json={"charts_id": "charts-" + parse_id[-1], "created_at": "now"}
            )
        job, done = req.url.path.split("/")[2], req.url.path.endswith("/result")
        answer: Any = {**sample("charts result" if done else "charts status"), "charts_id": job}
        if done:
            content = base64.b64encode(job.encode()).decode()
            answer["exports"][0].update(filename="chart-data.csv", content_base64=content)
        else:
            answer["status"] = "completed"
        return httpx.Response(200, json=answer)

    out = tmp_path / "charts"
    pair = [PARSE_ID[:-1] + "a", PARSE_ID[:-1] + "b"]
    args = ["charts", *pair, "-e", "csv", "--download-exports", str(out), "--json"]
    result = invoke(args, send)
    assert result.exit_code == 0, result.output
    assert (out / "chart-data.csv").read_bytes() == b"charts-a"
    assert (out / "charts-b" / "chart-data.csv").read_bytes() == b"charts-b"
    assert "charts-b's exports go in" in result.stderr.replace("\n", "")
    assert [item["charts_id"] for item in json.loads(result.stdout)] == ["charts-a", "charts-b"]


def test_chart_validation(invoke: Callable, tmp_path: Path) -> None:
    assert "page_range" in invoke(["charts", PARSE_ID, "--pages", "1:3"]).stderr
    result = invoke(["charts", PARSE_ID, "--download-exports", str(tmp_path), "--no-wait"])
    assert result.exit_code == 1 and "Wait for charts" in result.stderr


def test_an_export_folder_that_cannot_be_written_is_refused_before_any_request(
    invoke: Callable, tmp_path: Path
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    args = ["charts", PARSE_ID, "--export", "csv", "--download-exports", str(locked / "out")]
    result = invoke(args)  # any request fails the test
    assert result.exit_code == 1 and "Can't write to" in result.stderr


def test_an_export_without_a_filename_is_an_invalid_export(tmp_path: Path) -> None:
    data = {"charts_id": "charts-1", "exports": [{"format": "csv", "content_base64": "YQ=="}]}
    with pytest.raises(PulseCliError, match=r"^Invalid chart export for a file with no name\.$"):
        output.save_exports(data, tmp_path)
    assert list(tmp_path.iterdir()) == []
