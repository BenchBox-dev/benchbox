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


def check_cli() -> None:
    for args in (["exec"], ["exec", "resume"]):
        result = subprocess.run(["codex", *args, "--help"], capture_output=True, timeout=10, check=False)
        if result.returncode or not all(flag in result.stdout for flag in (b"--cloud", b"--json", b"--env")):
            raise ValueError("Codex CLI lacks cloud support; install 0.175.0 or later")


def run(args: list[str], prompt: str, cwd: Path, started: Callable[[str], None], timeout: float = 5400) -> str:
    with subprocess.Popen(
        args + [prompt], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        assert proc.stdout is not None
        thread = answer = ""
        complete = False
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            for raw in proc.stdout:
                event = json.loads(raw)
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise ValueError("invalid event")
                kind = event["type"]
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
                    if isinstance(item, dict) and item.get("phase") == "final_answer":
                        if not thread or answer or complete or not isinstance(item.get("text"), str):
                            raise ValueError("unexpected answer")
                        answer = item["text"].strip()
                elif kind == "turn.completed":
                    if not answer or complete:
                        raise ValueError("missing or duplicate result")
                    complete = True
            status = proc.wait()
            if not timer.is_alive():
                raise TimeoutError("Codex stream timed out")
            if status or not complete:
                raise ValueError("incomplete stream")
            return answer
        finally:
            timer.cancel()
            timer.join()
            if proc.poll() is None:
                proc.kill()
