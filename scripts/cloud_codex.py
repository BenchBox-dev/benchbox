from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

THREAD = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def command(model: str, effort: str, thread: str = "") -> list[str]:
    args = ["codex", "exec"]
    if thread:
        if not THREAD.fullmatch(thread):
            raise ValueError("invalid Codex thread")
        args.append("resume")
    args += ["--cloud", "--json"]
    environment = os.environ.get("BENCHBOX_CODEX_ENV")
    if not thread and environment:
        args += ["--env", environment]
    if model:
        args += ["--model", model]
    if effort:
        if effort not in ("low", "medium", "high", "xhigh"):
            raise ValueError("unsupported Codex effort")
        args += ["-c", f'model_reasoning_effort="{effort}"']
    if thread:
        args.append(thread)
    return args


def check_cli(*, resume: bool = False) -> None:
    args = ["codex", "exec"]
    flags = [b"--cloud", b"--json"]
    if resume:
        args.append("resume")
    elif os.environ.get("BENCHBOX_CODEX_ENV"):
        flags.append(b"--env")
    result = subprocess.run([*args, "--help"], capture_output=True, timeout=10, check=False)
    if result.returncode or not all(flag in result.stdout.split() for flag in flags):
        raise ValueError("Codex CLI lacks the requested cloud options")


def run(args: list[str], prompt: str, cwd: Path, started: Callable[[str], None], timeout: float = 5400) -> str:
    with subprocess.Popen(
        args + [prompt], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        assert proc.stdout is not None
        thread = answer = ""
        complete = False
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            proc.kill()

        timer = threading.Timer(timeout, expire)
        timer.start()
        try:
            for raw in proc.stdout:
                event = json.loads(raw)
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise ValueError("invalid event")
                kind = event["type"]
                if complete:
                    raise ValueError("unexpected event after completion")
                if kind == "thread.started":
                    session = event.get("thread_id")
                    if thread or not isinstance(session, str) or not THREAD.fullmatch(session):
                        raise ValueError("unexpected thread")
                    thread = session
                    started(thread)
                elif kind in ("turn.failed", "error"):
                    raise ValueError("Codex reported a failure")
                elif kind == "item.completed":
                    item = event.get("item")
                    if not isinstance(item, dict):
                        raise ValueError("invalid completed item")
                    if item.get("type") != "agent_message" or item.get("phase") == "commentary":
                        continue
                    text = item.get("text")
                    if item.get("phase") not in (None, "final_answer") or not thread or answer:
                        raise ValueError("unexpected answer")
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError("empty answer")
                    answer = text.strip()
                elif kind == "turn.completed":
                    if not answer:
                        raise ValueError("missing or duplicate result")
                    complete = True
            status = proc.wait()
            if expired.is_set():
                raise TimeoutError("Codex stream timed out")
            if status or not complete:
                raise ValueError("incomplete stream")
            return answer
        finally:
            timer.cancel()
            timer.join()
            if proc.poll() is None:
                proc.kill()
