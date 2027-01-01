from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

READINESS = 30
CREATION = 120
CHECKOUT = 120
BOOTSTRAP = 600
HEARTBEAT = 60
IDLE = 300
OVERALL = 90 * 60
PHASES = ("launch", "workspace", "bootstrap", "preflight", "publication")
LIMITS = {"bootstrap": BOOTSTRAP}
PREFIX = "Handoff: "


def timestamp() -> int:
    return int(datetime.now(UTC).timestamp())


@dataclass(frozen=True)
class Progress:
    provider: str
    attempt: str
    branch: str
    sha: str
    started: int
    phase: str
    since: int
    updated: int
    session: str = ""
    done: bool = False
    failed: bool = False

    def launching(self) -> Progress:
        now = timestamp()
        return replace(self, since=now, updated=now)

    def advance(self, phase: str, session: str = "") -> Progress:
        now = timestamp()
        if phase != self.phase and PHASES.index(phase) != PHASES.index(self.phase) + 1:
            raise ValueError("out-of-order handoff phase")
        return replace(
            self,
            phase=phase,
            since=self.since if phase == self.phase else now,
            updated=now,
            session=session or self.session,
            done=self.done and phase == self.phase,
        )

    def message(self, headline: str = "") -> str:
        provider = "Codex " if self.provider == "codex" else ""
        suffix = " failed" if self.failed else " complete" if self.done else ""
        first = headline or f"pending: {provider}{self.phase}{suffix}"
        link = f"Session: {self.session}\n" if self.session else ""
        return f"{first}\n\n{link}{PREFIX}{json.dumps(asdict(self), separators=(',', ':'))}"

    def remaining(self, now: int) -> tuple[int, str]:
        limits = [(self.started + OVERALL, "overall timeout"), (self.updated + IDLE, "missing heartbeat")]
        if not self.done and not self.failed and self.phase in LIMITS:
            limits.append((self.since + LIMITS[self.phase], f"{self.phase} timeout"))
        until, reason = min(limits)
        return until - now, reason

    @property
    def completed(self) -> str:
        if self.done:
            return self.phase
        if self.phase == "bootstrap":
            return "checkout"
        return PHASES[PHASES.index(self.phase) - 1] if self.phase != "launch" else "none"


def parse(message: str, sha: str) -> Progress | None:
    record = next((line[len(PREFIX) :] for line in message.splitlines() if line.startswith(PREFIX)), None)
    if record is None:
        return None
    try:
        state = Progress(**json.loads(record))
        if (
            state.sha == sha
            and state.provider in ("claude", "codex")
            and state.phase in PHASES
            and re.fullmatch(r"[0-9a-f]{32}", state.attempt)
            and isinstance(state.session, str)
            and isinstance(state.done, bool)
            and isinstance(state.failed, bool)
            and not (state.done and state.failed)
            and isinstance(state.branch, str)
            and all(type(value) is int for value in (state.started, state.since, state.updated))
            and 0 < state.started <= state.since <= state.updated <= timestamp() + 30
        ):
            return state
    except (TypeError, ValueError):
        pass
    raise ValueError("invalid handoff progress or wrong commit")


def failure(reason: str, elapsed: float, state: Progress | None = None, *, retry_safe: bool = False) -> None:
    detail = {
        "reason": reason,
        "phase": state.phase if state else "unknown",
        "last_completed": state.completed if state else "unknown",
        "elapsed_seconds": max(0, timestamp() - state.started if state else int(elapsed)),
        "retry_safe": retry_safe,
    }
    print(f"cloud-handoff: failure_detail: {json.dumps(detail)}", file=sys.stderr, flush=True)
