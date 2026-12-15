from __future__ import annotations

from typing import Any

TRANSIENT = frozenset({429, 502, 503, 504})
GONE = "Pulse no longer holds this result. Run the job again."
UNANSWERED = (
    "The job may still be running. Find it on the platform with pulse open before you submit it "
    "again."
)
NO_EVALS = "Evals aren't available on this deployment."
ADVICE = {
    "RESULT_ALREADY_FETCHED": "Your organization deletes a result once it is read, and this one "
    "was read. Run the job again, with --json or -o FILE to keep all of it.",
    "RESULT_EXPIRED": GONE,
}


class PulseCliError(Exception):
    """A message safe to show in the terminal."""


class PulseUnreachableError(PulseCliError):
    """Pulse did not answer. A read can be sent again; a submit may already have been applied."""


class MissingApiKeyError(PulseCliError):
    def __init__(self) -> None:
        super().__init__("No Pulse API key found. Run `pulse login`, or set PULSE_API_KEY.")


class PulseEngineError(PulseCliError):
    def __init__(
        self,
        status: int,
        body: Any,
        request_id: str | None = None,
        *,
        retry_after: float | None = None,
        if_match: bool = False,
        note: str | None = None,
    ) -> None:
        problem = body if isinstance(body, dict) else {}
        self.status_code = status
        self.code = problem.get("code")
        self.request_id = problem.get("request_id") or request_id
        self.retry_after = retry_after
        self.transient = status in TRANSIENT
        parts = [
            self.code or f"HTTP {status}",
            problem.get("detail") or problem.get("title") or "Unexpected API response",
        ]
        for field in problem.get("errors") or []:
            if isinstance(field, dict) and field.get("issue"):
                issue = (
                    f"{field.get('field') or field.get('pointer') or 'request'}: {field['issue']}"
                )
                if issue not in parts:
                    parts.append(issue)
        if status == 401:
            parts.append("Check PULSE_API_KEY or run `pulse login`.")
        if self.code in ADVICE:
            parts.append(ADVICE[self.code])
        if status == 409 and if_match:
            parts.append("Read the current config and use its latest --if-match value.")
        if note:
            parts.append(note)
        if self.request_id:
            parts.append(f"request {self.request_id}")
        super().__init__("  ·  ".join(map(str, parts)))
