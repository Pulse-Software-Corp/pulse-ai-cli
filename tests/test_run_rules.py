from __future__ import annotations

import base64
import io
import json
import ssl
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, TextIO

import httpx
import pytest
from pulse.core.parse_error import ParsingError
from rich.console import Console

from pulse_cli.api.client import PulseClient, Request
from pulse_cli.api.contract import Operation, catalog
from pulse_cli.commands import runner
from pulse_cli.errors import UNANSWERED
from pulse_cli.io import output

from .samples import request, sample

URL = "https://files.test/doc-{}.pdf"
PARSE_IN = "parse-00000000-0000-4000-8000-00000000000{}"
BUSY = {"title": "Unavailable", "status": 503, "code": "SERVICE_UNAVAILABLE", "detail": "Busy."}
REFUSED = {"title": "Bad request", "status": 400, "code": "REQUEST_INVALID", "detail": "Refused."}
GONE = {"title": "Gone", "status": 410, "code": "RESULT_EXPIRED", "detail": "Gone."}
FAILED = {"status": 422, "code": "DOCUMENT_UNREADABLE", "detail": "Unreadable."}
HEARD = {
    "submit-refused": "REQUEST_INVALID",
    "submit-dropped": "Lost the connection to Pulse",
    "failed": " failed · DOCUMENT_UNREADABLE",
    "status-down": "SERVICE_UNAVAILABLE",
    "read-410": "RESULT_EXPIRED",
    "read-503": "SERVICE_UNAVAILABLE",
    "bad-export": "Invalid chart export",
    "save-crash": "The disk failed",
    "page-down": "SERVICE_UNAVAILABLE · Busy. Read the rest with pulse batch result batch-",
    "ctrl-c-page": "Stopped. Read the rest with pulse batch result batch-",
}
ODD = {"surrogate": "\ud800", "non-ascii": "é"}
SDK_REFUSES: dict[tuple[str, ...], Callable[[Any], None]] = {
    ("parse",): lambda data: data["elements"].append({**data["elements"][0], "category": "Chart"}),
    ("extract",): lambda data: data["history"].update(file_name=None),
    ("charts",): lambda data: data["charts"][0].update(page=None),
    ("evals", "parse"): lambda data: data["documents"][0].update(document_id=None),
    ("batch",): lambda data: data[0].update(created_at=None),
}
ROUTES = [
    ("/parse/batch", ("batch",), "batch_id", "batch"),
    ("/eval/run/parse", ("evals", "parse"), "run_id", "eval-run"),
    ("/parse", ("parse",), "parse_id", "parse"),
    ("/extract", ("extract",), "extract_id", "extract"),
    ("/charts", ("charts",), "charts_id", "charts"),
]
COMMANDS: dict[str, tuple[list[str], tuple[str, ...], bool, bool]] = {
    "parse": (["parse"], ("parse",), True, True),
    "extract": (["extract"], ("extract",), True, True),
    "charts": (["charts"], ("charts",), True, True),
    "batch": (["batch", URL.format(1)], ("batch",), False, False),
    "result": (["parse", "result", "parse-given1"], ("parse",), False, False),
    "watch": (["parse", "status", "parse-given1", "--watch"], ("parse",), False, False),
    "eval-run": (
        ["evals", "parse", "run", "eval-1", "--name", "N"],
        ("evals", "parse"),
        False,
        False,
    ),
    "eval-result": (
        ["evals", "parse", "result", "eval-run-given1"],
        ("evals", "parse"),
        False,
        False,
    ),
    "batch-result": (["jobs", "result", "batch-given1", "--all"], ("batch",), False, False),
}
JOBS = {"parse", "extract", "charts", "batch", "eval-run"}
READERS = {"result", "eval-result", "batch-result"}
SUBMITS = {"submit-refused", "submit-dropped", "ctrl-c-submit"}
WAITS = {"failed", "timeout", "status-blip", "status-down", "ctrl-c-wait"}
READS = {"read-410", "read-503", "ctrl-c-read"}
SAVES = {"name-taken", "read-only", "save-crash"}
PAGES = {"page-blip", "page-down", "ctrl-c-page"}
EVENTS = [
    "none",
    *sorted(SUBMITS),
    *sorted(WAITS),
    *sorted(READS),
    *sorted(SAVES),
    "bad-export",
    *ODD,
    "sdk-refuses",
    *sorted(PAGES),
]
OUTPUTS = ["none", "file", "dir", "new-dir", "exports"]
TERMINALS = ["pipe", "tty", "strict"]
UNDRIVEN = {
    ("settings", "org", "update"): "An API key is refused before any request: no answer to keep.",
}


@dataclass(frozen=True)
class Case:
    command: str
    inputs: int
    at: int
    stage: str
    output: str
    json: bool
    mode: str
    terminal: str
    event: str

    @property
    def id(self) -> str:
        where = f"{self.inputs}@{self.at}" + ("-parse" if self.stage == "parse" else "")
        flags = ("json" if self.json else "plain", self.mode, self.terminal)
        return "-".join([self.command, where, self.output, *flags, self.event])

    @property
    def rejected(self) -> bool:
        return (self.output == "file" and self.inputs > 1) or (
            self.output == "exports" and self.mode == "no-wait"
        )


def _applies(case: Case) -> bool:
    event, waited = case.event, case.mode != "no-wait" or case.stage == "parse"
    if case.terminal == "strict" and event not in ODD:
        return False
    if event in SUBMITS:
        return case.command in JOBS
    if event in WAITS:
        return waited and case.command not in READERS
    if event in READS or event in ODD or event == "sdk-refuses":
        return case.mode != "no-wait" and case.stage == "step"
    if event in SAVES:
        return case.output != "none" and case.stage == "step"
    if event == "bad-export":
        return case.output == "exports" and case.stage == "step"
    if event in PAGES:
        return COMMANDS[case.command][1] == ("batch",) and case.mode != "no-wait"
    return True


def _cases() -> Iterator[Case]:
    for command, (_, _, several, sync) in COMMANDS.items():
        modes = ["wait", "no-wait", *(["sync"] if sync else [])] if command in JOBS else ["wait"]
        outputs = [o for o in OUTPUTS if o != "exports" or command == "charts"]
        placements = [(1, 1), *([(2, 1), (2, 2)] if several else [])]
        stages = ["step", "parse"] if command == "extract" else ["step"]
        for (inputs, at), out, as_json, mode, terminal in (
            (p, o, j, m, t)
            for p in placements
            for o in outputs
            for j in (False, True)
            for m in modes
            for t in TERMINALS
        ):
            base = Case(command, inputs, at, "step", out, as_json, mode, terminal, "none")
            if base.rejected:
                if at == 1 and _applies(base):
                    yield base
                continue
            for stage in stages:
                for event in EVENTS:
                    case = Case(command, inputs, at, stage, out, as_json, mode, terminal, event)
                    if (event != "none" or stage == "step") and _applies(case):
                        if event == "none" and at == 2:
                            continue
                        yield case


CASES = list(_cases())


@cache
def _answer(command: tuple[str, ...]) -> str:
    return json.dumps(sample(" ".join(command)))


def _sample(command: tuple[str, ...]) -> Any:
    return json.loads(_answer(command))


EXCLUSIONS: list[tuple[str, Callable[[Case, str, Server, list[Any]], bool]]] = [
    (
        "An automatic parse whose step's result is saved: the file names it in"
        " history.previous_step, and a correct run prints only its Saved line.",
        lambda case, job, server, kept: job.startswith("parse-") and _contains(kept, job),
    ),
    (
        "An automatic parse whose step was sent with --no-wait: the receipt is all a correct run"
        " prints, and the step's result names the parse in history.previous_step.",
        lambda case, job, server, kept: (
            case.mode == "no-wait"
            and job.startswith("parse-")
            and job.replace("parse", "extract") in server.issued
        ),
    ),
    (
        "A batch read without -o: its manifest, which names every parse the batch made, is all"
        " a correct run prints.",
        lambda case, job, server, kept: (
            job.startswith("batch-") and case.output == "none" and server.served != []
        ),
    ),
]


def _contains(document: Any, part: Any) -> bool:
    if document == part:
        return True
    if isinstance(document, dict):
        return any(_contains(v, part) for v in document.values())
    if isinstance(document, list):
        return any(_contains(v, part) for v in document)
    return False


def _files(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _identifier(data: Any) -> str:
    if not isinstance(data, dict):
        return "result"
    return data.get("run_id") or next(
        (v for k, v in data.items() if k.endswith("_id") and isinstance(v, str)), "result"
    )


@dataclass
class Server:
    case: Case
    target: Path | None
    requests: list[tuple[str, str, int]] = field(default_factory=list)
    issued: list[str] = field(default_factory=list)
    served: list[Any] = field(default_factory=list)
    planted: dict[Path, bytes] = field(default_factory=dict)
    locked: list[Path] = field(default_factory=list)
    fired: bool = False
    crash: bool = False
    polls: Counter = field(default_factory=Counter)

    def _group(self) -> tuple[str, ...]:
        return ("parse",) if self.case.stage == "parse" else COMMANDS[self.case.command][1]

    def _hit(self, group: tuple[str, ...], index: int, events: set[str]) -> bool:
        hit = self.case.event in events and group == self._group() and index == self.case.at
        self.fired |= hit
        return hit

    def _sabotage(self, data: Any) -> None:
        if self.target is None:
            return
        if self.case.event == "save-crash":
            self.crash = True
            return
        name = _identifier(data) + ".json"
        if self.case.event == "name-taken":
            if self.case.output == "exports":
                charts = data["charts_id"]
                paths = [self.target / "chart-data.csv", self.target / charts / "chart-data.csv"]
            elif self.case.output == "file":
                paths = [self.target]
            else:
                paths = [self.target / name]
            for path in paths:
                if not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"taken\n")
                    self.planted[path] = b"taken\n"
        else:
            folder = self.target.parent if self.case.output == "file" else self.target
            while not folder.exists():
                folder = folder.parent
            folder.chmod(0o500)
            self.locked.append(folder)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path, content = req.url.path, req.read()
        prefix, group, key, kind = next(r for r in ROUTES if req.url.path.startswith(r[0]))
        rest = path[len(prefix) :].strip("/")
        if req.method == "POST":
            two = any(m in content for m in (b"doc-2", PARSE_IN.format(2).encode(), b'"parse-2"'))
            index = 2 if two else 1
        else:
            index = int(rest.split("/")[0][-1])
        self.requests.append((req.method, prefix, index))
        job = f"{kind}-{index}"
        mine = group == COMMANDS[self.case.command][1]
        if req.method == "POST":
            sync = mine and self.case.mode == "sync"
            if self._hit(group, index, {"ctrl-c-submit"}):
                raise KeyboardInterrupt
            if self._hit(group, index, {"submit-dropped"}):
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            if self._hit(group, index, {"submit-refused"}):
                return httpx.Response(400, json=REFUSED)
            if sync and self._hit(group, index, {"timeout"}):
                raise httpx.ReadTimeout("held open past the limit")
            nonce = f"answer-{len(self.served)}"
            receipt = {key: job, "created_at": "now", "matrix_nonce": nonce}
            if sync:
                receipt["completed_at"] = "now"
            self.issued.append(job)
            if mine and self.case.mode == "no-wait":
                if self._hit(group, index, SAVES):
                    self._sabotage(receipt)
                self.served.append(receipt)
            return httpx.Response(200 if sync else 202, json=receipt)
        if not rest.endswith("/result"):
            self.polls[job] += 1
            if self._hit(group, index, {"ctrl-c-wait"}):
                raise KeyboardInterrupt
            if self._hit(group, index, {"status-down"}) or (
                self.polls[job] == 1 and self._hit(group, index, {"status-blip"})
            ):
                return httpx.Response(503, json=BUSY)
            state = _sample((*group, "status"))
            error = state.pop("error")
            state.update({key: rest, "status": "completed"})
            if self._hit(group, index, {"timeout"}):
                state["status"] = "processing"
            elif self._hit(group, index, {"failed"}):
                state.update(status="failed", error={**error, **FAILED})
            return httpx.Response(200, json=state)
        job = rest.split("/")[0]
        page = req.url.params.get("cursor")
        if page:
            self.polls[rest] += 1
            if self._hit(group, index, {"ctrl-c-page"}):
                raise KeyboardInterrupt
            if self._hit(group, index, {"page-down"}) or (
                self.polls[rest] == 1 and self._hit(group, index, {"page-blip"})
            ):
                return httpx.Response(503, json=BUSY)
        if self._hit(group, index, {"ctrl-c-read"}):
            raise KeyboardInterrupt
        if self._hit(group, index, {"read-410"}):
            return httpx.Response(410, json=GONE)
        if self._hit(group, index, {"read-503"}):
            return httpx.Response(503, json=BUSY)
        data = _sample((*group, "result"))
        nonce = f"answer-{len(self.served)}"
        headers = {"content-type": "application/json"}
        if isinstance(data, list):
            data[0].update(parse_id="parse-b2" if page else "parse-b1", matrix_nonce=nonce)
            if not page:
                headers["link"] = f'<https://engine.test{path}?cursor=page-2>; rel="next"'
        else:
            data.update({key: job, "matrix_nonce": nonce})
        if group == ("parse",):
            data.update(markdown=f"# {job}", history={"file_name": f"doc-{index}.pdf"})
        elif group in {("extract",), ("charts",)}:
            source = PARSE_IN.format(index) if group == ("charts",) else f"parse-{index}"
            data["history"] = {"file_name": f"doc-{index}.pdf", "previous_step": source}
        if group == ("charts",):
            payload = base64.b64encode(f"{job}\n".encode()).decode()
            if self._hit(group, index, {"bad-export"}):
                payload = "!"
            export = {"filename": "chart-data.csv", "content_base64": payload}
            data["exports"] = [{**data["exports"][0], **export}]
        if group == ("evals", "parse"):
            data["documents"] = data["documents"][:1]
        if self._hit(group, index, set(ODD)):
            text = ODD[self.case.event]
            (data[0] if isinstance(data, list) else data)["note"] = f"a lone {text} character"
            if group == ("parse",):
                data["markdown"] += f" {text}"
            elif group == ("charts",):
                data["charts"][0]["title"] = f"Chart {text}"
            elif group == ("evals", "parse"):
                data["name"] = f"Eval {text}"
        if self._hit(group, index, {"sdk-refuses"}):
            SDK_REFUSES[group](data)
        if mine and self._hit(group, index, SAVES):
            self._sabotage(data)
        self.served.append(data)
        return httpx.Response(200, content=json.dumps(data), headers=headers)


def _arguments(case: Case, root: Path) -> tuple[list[str], Path | None]:
    words, _, _, _ = COMMANDS[case.command]
    args = list(words)
    for n in range(1, case.inputs + 1):
        if case.command == "parse":
            args.append(URL.format(n))
        elif case.command == "extract":
            document = root / "in" / f"doc-{n}.pdf"
            document.write_bytes(b"%PDF- test")
            args.append(str(document))
        elif case.command == "charts":
            args.append(PARSE_IN.format(n))
    if case.command == "extract":
        args += ["--config-id", "config-1"]
    if case.command == "charts":
        args += ["--export", "csv"]
    out = root / "out"
    target = {
        "none": None,
        "file": out / "new.json",
        "dir": out,
        "new-dir": out / "new",
        "exports": out / "exports",
    }[case.output]
    if target is not None:
        args += ["--download-exports" if case.output == "exports" else "-o", str(target)]
    if case.json:
        args.append("--json")
    if case.mode != "wait":
        args.append("--" + case.mode)
    if case.event == "timeout":
        args += ["--timeout", "0.05"]
    return args, target


def _said(text: str) -> str:
    return " ".join(text.split())


def check(
    case: Case,
    server: Server,
    code: int,
    stdout: str,
    stderr: str,
    shown: str,
    before: dict[Path, bytes],
    after: dict[Path, bytes],
) -> list[str]:
    broken = []
    sent = server.requests
    if case.rejected:
        if sent or code == 0:
            broken.append(f"refused combination sent {sent} and exited {code}")
        return broken
    if not sent:
        return [f"sent nothing and exited {code}: {_said(stderr)}"]
    said = _said(stderr)
    if case.event != "none" and not server.fired:
        broken.append(f"event {case.event} never happened")
    if HEARD.get(case.event, "") not in said or " v2 response" in said:
        broken.append(f"the CLI did not get the {case.event} the stub meant: {said[:300]}")
    saved = {p: c for p, c in after.items() if p not in before}
    documents = []
    for content in saved.values():
        try:
            documents.append(json.loads(content.decode()))
        except ValueError:
            pass
    piped = case.terminal == "pipe" or case.json
    printed: Any = None
    text = shown + stdout
    if piped and text.strip():
        try:
            printed = json.loads(text)
        except ValueError:
            broken.append(f"R3 stdout is not one JSON document: {text[:200]!r}")
    elif stdout.strip():
        try:
            printed = json.loads(stdout)
        except ValueError:
            pass
    for part in (p for body in server.served for p in (body if isinstance(body, list) else [body])):
        kept = any(d == part or (isinstance(d, list) and part in d) for d in documents) or (
            printed is not None and _contains(printed, part)
        )
        if kept:
            continue
        nonce = part.get("matrix_nonce")
        job = _identifier(part)
        summary = "Full result:" in _said(shown) and f" {job} --json" in _said(shown)
        if piped:
            broken.append(f"R1 {nonce} was read but is neither saved nor on stdout")
        elif str(nonce) not in shown and not summary:
            broken.append(f"R1 {nonce} was read but is neither saved, shown nor named in full")
    names = " ".join(str(p) for p in saved)
    everywhere = stdout + stderr + shown + names
    for job in server.issued:
        excused = any(applies(case, job, server, documents) for _, applies in EXCLUSIONS)
        if job not in everywhere and not excused:
            broken.append(f"R2 {job} is named nowhere: {_said(stderr)[:300]}")
    if case.event.startswith("ctrl-c"):
        expected = "130"
    elif case.event in {"none", "status-blip", "page-blip", "sdk-refuses", *ODD}:
        expected = "0"
    else:
        expected = "nonzero"
    if (expected == "nonzero" and code in {0, 130}) or (
        expected != "nonzero" and str(code) != expected
    ):
        broken.append(f"R4 exit {code}, expected {expected}: {_said(stderr)[:300]}")
    if case.mode == "no-wait" and "finished, and its result" in said:
        broken.append(f"R2 a receipt is called a finished job's result: {said[:300]}")
    if case.inputs == 1 and "Resume with" in said and "without parsing again" in said:
        broken.append(f"R5 a step that may still be running is offered a rerun: {said[:300]}")
    unanswered = case.event in {"ctrl-c-submit", "timeout"} and case.stage == "step"
    if case.mode == "sync" and unanswered and UNANSWERED not in said:
        broken.append(f"R5 a held-open submit with no answer lacks the warning: {said[:300]}")
    parse = f"parse-{case.at}"
    if case.stage == "step" and COMMANDS[case.command][1] != ("parse",) and parse in server.issued:
        maybe = f"{parse} finished. If the step did not start, run "
        plain = f"{parse} finished. To use it without parsing again, run "
        if case.event == "submit-dropped" or (case.mode == "sync" and unanswered):
            if maybe not in said or "To use it without parsing again" in said:
                broken.append(f"R5 a step that may have started is offered a rerun: {said[:300]}")
        elif case.event in {"submit-refused", "failed"} and (plain not in said or maybe in said):
            broken.append(f"R2 a step that did not run lacks its parse's reuse: {said[:300]}")
    submits = Counter((prefix, n) for method, prefix, n in sent if method == "POST")
    for (prefix, n), count in submits.items():
        if count > 1:
            broken.append(f"R5 POST {prefix} sent {count} times for input {n}")
    for path, content in before.items():
        if after.get(path) != content:
            broken.append(f"R6 {path.name} changed")
    return broken


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", lambda *_args, **_kw: None)


@pytest.fixture
def run_case(
    invoke: Callable, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[Case], list[str]]:
    def run(case: Case) -> list[str]:
        (tmp_path / "in").mkdir()
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "keep.txt").write_bytes(b"keep\n")
        args, target = _arguments(case, tmp_path)
        server = Server(case, target)
        raw, encoding = io.BytesIO(), "ascii" if case.event == "non-ascii" else "utf-8"
        screen: TextIO = io.StringIO()
        if case.terminal == "strict":
            screen = io.TextIOWrapper(raw, encoding=encoding, errors="strict")
        if case.terminal != "pipe":
            console = Console(
                file=screen, width=200, force_terminal=True, color_system=None, theme=output.theme
            )
            monkeypatch.setattr(output, "console", console)
            monkeypatch.setattr(runner, "console", console)
            monkeypatch.setenv("PULSE_NO_ANIMATION", "1")
        save = output._save

        def crash(path: Path, content: bytes, job: str | None) -> None:
            if server.crash:
                server.crash = False
                raise RuntimeError("The disk failed.")
            save(path, content, job)

        monkeypatch.setattr(output, "_save", crash)
        before = _files(tmp_path / "out")
        try:
            result = invoke(args, server)
        finally:
            for folder in server.locked:
                folder.chmod(0o700)
        before.update(server.planted)
        screen.flush()
        return check(
            case,
            server,
            result.exit_code,
            result.stdout,
            result.stderr,
            screen.getvalue()
            if isinstance(screen, io.StringIO)
            else raw.getvalue().decode(encoding),
            before,
            _files(tmp_path / "out"),
        )

    return run


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_every_exit_keeps_the_rules(case: Case, run_case: Callable[[Case], list[str]]) -> None:
    broken = run_case(case)
    assert not broken, "\n".join(broken)


@pytest.mark.parametrize("group", list(SDK_REFUSES), ids="-".join)
def test_the_installed_sdk_refuses_each_body_the_sdk_refuses_event_sends(
    group: tuple[str, ...],
) -> None:
    op = catalog()[(*group, "result")]
    data = _sample(op.command)
    SDK_REFUSES[group](data)
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=data))
    path = {name: "job-1" for name in op.params("path")}
    with PulseClient("pk_test", "https://engine.test", transport=transport) as client:
        with pytest.raises(ParsingError):
            client._request(Request(op, path), {})


def _sweep() -> Iterator[Any]:
    for op in catalog().values():
        if op.command in UNDRIVEN:
            continue
        for form in ("file", "dir"):
            for way in ("saved", "name-taken", "read-only"):
                for as_json in (False, True):
                    name = "-".join([op.spec["operationId"], form, way, str(as_json).lower()])
                    yield pytest.param(op, form, way, as_json, id=name)


@pytest.mark.parametrize(("op", "form", "way", "as_json"), list(_sweep()))
def test_every_answer_saved_or_not_is_kept(
    op: Operation,
    form: str,
    way: str,
    as_json: bool,
    invoke: Callable,
    tmp_path: Path,
) -> None:
    status = "202" if op.starts_job else next(c for c in op.spec["responses"] if c[0] == "2")
    answer = sample(" ".join(op.command))
    (tmp_path / "in").mkdir()
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_bytes(b"keep\n")
    target = out / "new.json" if form == "file" else out
    args = [*request(" ".join(op.command)), "-o", str(target), *(["--json"] if as_json else [])]
    planted: dict[Path, bytes] = {}
    locked: list[Path] = []
    sent = []

    def serve(req: httpx.Request) -> httpx.Response:
        sent.append(req.url.path)
        if way == "name-taken":
            path = target if form == "file" else out / (_identifier(answer) + ".json")
            path.write_bytes(b"taken\n")
            planted[path] = b"taken\n"
        elif way == "read-only":
            out.chmod(0o500)
            locked.append(out)
        if answer is None:
            return httpx.Response(int(status))
        return httpx.Response(int(status), json=answer)

    before = _files(out)
    try:
        result = invoke(args, serve)
    finally:
        for folder in locked:
            folder.chmod(0o700)
    before.update(planted)
    after = _files(out)
    assert len(sent) == 1, result.output
    for path, content in before.items():
        assert after.get(path) == content, f"R6 {path.name} changed"
    if result.stdout.strip():
        json.loads(result.stdout)
    saved = [json.loads(c) for p, c in after.items() if p not in before and p.suffix == ".json"]
    if way == "saved":
        assert result.exit_code == 0, result.output
        assert saved == [answer]
        assert (json.loads(result.stdout) == answer) if as_json else not result.stdout
        return
    assert result.exit_code not in {0, 130}, result.output
    if answer is not None:
        assert saved == [] and json.loads(result.stdout) == answer, result.output
