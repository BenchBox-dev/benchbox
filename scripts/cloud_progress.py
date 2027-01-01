from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass, replace

from make_timing import _load_clock

mono_time = _load_clock().mono_time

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
    return int(mono_time())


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
    worker_start: int = 0

    def on_worker(self) -> Progress:
        if self.worker_start:
            return self
        now = timestamp()
        return replace(self, since=now, updated=now, worker_start=now)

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

    def remaining(self, now: int, *, worker: bool = False) -> tuple[int, str]:
        origin = self.worker_start if worker else self.started
        age = 0 if self.worker_start and not worker else max(0, now - self.updated)
        limits = [(OVERALL - max(0, now - origin), "overall timeout"), (IDLE - age, "missing heartbeat")]
        if not self.done and not self.failed and self.phase in LIMITS:
            limits.append((LIMITS[self.phase] - (self.updated - self.since) - age, f"{self.phase} timeout"))
        return min(limits)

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
            and all(type(value) is int for value in (state.started, state.since, state.updated, state.worker_start))
            and state.started > 0
            and state.worker_start >= 0
            and 0 < (state.worker_start or state.started) <= state.since <= state.updated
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
