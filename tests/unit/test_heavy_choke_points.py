from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from benchbox.utils.host_lock import EXIT_ADMISSION
from tests.utilities.paths import REPO_ROOT

pytestmark = [pytest.mark.medium, pytest.mark.unit]

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process semantics")
needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is required")
needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")

WRAPPER = "scripts/linux_machine_run.sh"
WRAPPER_PATH = REPO_ROOT / WRAPPER
MACHINE_RUN = re.compile(r"\bcontainer machine run\b")
QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
SEPARATORS = re.compile(r"&&|\|\||;")
COMPOSE_TOKENS = frozenset({"compose", "$(COMPOSE)"})
ADMIT_TOKEN = "$(COMPOSE_ADMIT)"
PROSE_COMMANDS = frozenset({"echo", "printf"})
PYTHON_UP_ARGV = re.compile(r"""["']up["']\s*,\s*["']-d["']""")
PYTHON_UP_OWNER = "tests/uat/docker_assets.py"


def _logical_lines(text: str) -> list[str]:
    return [line for line in re.sub(r"\\\n\s*", " ", text).splitlines() if line.strip()]


def _is_prose(line: str) -> bool:
    stripped = line.lstrip("@ \t")
    return stripped.startswith(("echo ", "printf ", "#"))


def _shell_sources() -> dict[str, str]:
    paths = [REPO_ROOT / "Makefile", *sorted((REPO_ROOT / "make").glob("*.mk"))]
    paths += sorted((REPO_ROOT / "scripts").rglob("*.sh")) + sorted((REPO_ROOT / "_project" / "scripts").rglob("*.sh"))
    return {path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8") for path in paths}


def _python_sources() -> dict[str, str]:
    paths = sorted((REPO_ROOT / "scripts").rglob("*.py")) + sorted(
        path for path in (REPO_ROOT / "tests" / "uat").rglob("*.py") if not path.name.startswith("test_")
    )
    return {path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8") for path in paths}


def _blocks(text: str) -> list[str]:
    blocks: list[str] = []
    previous_continues = False
    for raw in text.splitlines(keepends=True):
        if blocks and (raw.startswith("\t") or previous_continues):
            blocks[-1] += raw
        else:
            blocks.append(raw)
        previous_continues = raw.rstrip("\n").endswith("\\")
    return blocks


def _compose_up_without_admission(block: str) -> list[str]:
    found: list[str] = []
    admitted = False
    for line in _logical_lines(block):
        for segment in SEPARATORS.split(QUOTED.sub('""', line)):
            tokens = segment.replace("@", " ", 1).split()
            if tokens and tokens[0] in PROSE_COMMANDS:
                continue
            armed = False
            for token in tokens:
                if token == ADMIT_TOKEN:
                    admitted = True
                elif token in COMPOSE_TOKENS:
                    armed = True
                elif token == "up" and armed:
                    armed = False
                    if not admitted:
                        found.append(segment.strip())
    return found


def find_violations(shell: dict[str, str], python: dict[str, str]) -> list[str]:
    violations: list[str] = []
    for name, text in shell.items():
        for line in _logical_lines(text):
            if _is_prose(line):
                continue
            if MACHINE_RUN.search(line) and name != WRAPPER:
                violations.append(f"{name}: container machine run outside {WRAPPER}: {line.strip()}")
            if "linux_machine_run.sh" in line and name != WRAPPER:
                guarded = "host_lock" in line or "$(HOST_LOCK_CLI)" in line
                if not (guarded and " run " in line and "--guard" in line):
                    violations.append(f"{name}: {WRAPPER} not under host_lock run --guard: {line.strip()}")
        for block in _blocks(text):
            violations.extend(
                f"{name}: compose up without $(COMPOSE_ADMIT): {segment}"
                for segment in _compose_up_without_admission(block)
            )
    for name, text in python.items():
        if name != PYTHON_UP_OWNER and PYTHON_UP_ARGV.search(text):
            violations.append(f"{name}: compose up argv built outside compose_up_command")
    return violations


def test_the_current_tree_has_no_unguarded_vm_runs_or_compose_bring_ups() -> None:
    assert find_violations(_shell_sources(), _python_sources()) == []


def test_the_wrapper_is_the_only_machine_run_call_and_is_referenced() -> None:
    shell = _shell_sources()
    callers = [name for name, text in shell.items() if name != WRAPPER and "linux_machine_run.sh" in text]
    assert "scripts/linux_preflight_pytest.sh" in callers
    assert any(name == "Makefile" or name.startswith("make/") for name in callers), callers


def test_the_compose_admission_variable_runs_host_admission() -> None:
    text = (REPO_ROOT / "make" / "platform-tests.mk").read_text(encoding="utf-8")
    definition = next(line for line in text.splitlines() if line.startswith("COMPOSE_ADMIT"))
    assert "$(HOST_LOCK_CLI) admit --need-gib" in definition


@pytest.mark.parametrize(
    ("shell", "python", "expected"),
    [
        ({"Makefile": "x:\n\t@container machine run -n m -- true\n"}, {}, "container machine run outside"),
        ({"scripts/a.sh": "container machine run -n m -- true\n"}, {}, "container machine run outside"),
        ({"Makefile": "x:\n\tbash scripts/linux_machine_run.sh m -- true\n"}, {}, "not under host_lock"),
        ({"make/a.mk": "x:\n\t$(COMPOSE) -p p -f f.yml up -d --wait\n"}, {}, "compose up without"),
        ({"scripts/a.sh": "docker compose -f f.yml up -d\n"}, {}, "compose up without"),
        ({"make/a.mk": "x:\n\t@set -e; foo && docker compose -f f.yml up -d\n"}, {}, "compose up without"),
        (
            {"make/a.mk": "x:\n\t$(COMPOSE_ADMIT) true\ny:\n\t$(COMPOSE) -p p up -d\n"},
            {},
            "compose up without",
        ),
        ({"make/a.mk": "x:\n\t$(COMPOSE) -p p up -d; $(COMPOSE_ADMIT) true\n"}, {}, "compose up without"),
        ({}, {"scripts/x.py": 'argv = ["compose", "up", "-d"]\n'}, "outside compose_up_command"),
    ],
)
def test_the_choke_point_check_flags_a_direct_call(
    shell: dict[str, str], python: dict[str, str], expected: str
) -> None:
    violations = find_violations(shell, python)
    assert violations and expected in violations[0]


def test_the_choke_point_check_ignores_usage_lines_and_guarded_calls() -> None:
    shell = {
        "Makefile": (
            '\t@echo "  container machine run -n m"\n'
            "\t$(HOST_LOCK_CLI) run --guard -- bash scripts/linux_machine_run.sh m -- true\n"
            "\t$(COMPOSE_ADMIT) $(COMPOSE) -p p -f f.yml up -d --wait\n"
            "test-docker-up-%:\n"
            '\t@echo "bringing compose up"; echo up-to-date\n'
            "\t$(COMPOSE_ADMIT) x=1; $(COMPOSE) -p p up -d\n"
        )
    }
    assert find_violations(shell, {}) == []


STUB_CONTAINER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_LOG"
case "$1 $2" in
  "machine list")
    status="$STUB_STATUS"
    [ -f "$STUB_LOG.running" ] && status=running
    [ -f "$STUB_LOG.stopped" ] && status=stopped
    printf '[{"status":"%s","id":"%s","default":true},{"status":"running","id":"other"}]\\n' "$status" "${STUB_MACHINE:-m}" ;;
  "machine run")
    case "$*" in
      *"SIGRTMIN+4"*) [ -n "${STUB_GUEST_IGNORES_POWEROFF:-}" ] || touch "$STUB_LOG.stopped"; exit 0 ;;
    esac
    rm -f "$STUB_LOG.stopped"; touch "$STUB_LOG.running"
    [ -n "${STUB_RUN_HOOK:-}" ] && bash -c "$STUB_RUN_HOOK"; exit "${STUB_RUN_EXIT:-0}" ;;
  "machine stop")
    [ -n "${STUB_STOP_STUCK:-}" ] || touch "$STUB_LOG.stopped"
    [ -n "${STUB_STOP_OUT:-}" ] && echo "$STUB_STOP_OUT"
    [ -n "${STUB_STOP_HANG:-}" ] && { echo $$ > "$STUB_LOG.stop.pid"; exec sleep 30; }
    exit "${STUB_STOP_EXIT:-0}" ;;
esac
"""


def _machine_name(tmp_path: Path) -> str:
    return f"m-{os.getpid()}-{tmp_path.name}"


def _stub_env(tmp_path: Path, status: str, **extra: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "container"
    stub.write_text(STUB_CONTAINER, encoding="utf-8")
    stub.chmod(0o755)
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        STUB_LOG=str(tmp_path / "calls.log"),
        STUB_STATUS=status,
        PYTHONPATH=str(REPO_ROOT),
        BENCHBOX_TEST_LOCK_DIR=str(tmp_path / "lock"),
        BENCHBOX_TEST_LOCK_WAIT_SECONDS="0",
        BENCHBOX_HEAVY_ADMIT="force",
        BENCHBOX_HEAVY_WATCHDOG="off",
        **{
            "STUB_MACHINE": _machine_name(tmp_path),
            "BENCHBOX_PYTHON": sys.executable,
            "STUB_GUEST_IGNORES_POWEROFF": "1",
            "BENCHBOX_LINUX_POWEROFF_WAIT_SECONDS": "0",
            **extra,
        },
    )
    for key in (
        "BENCHBOX_TEST_SESSION_OWNER",
        "BENCHBOX_SKIP_TEST_LOCK",
        "BENCHBOX_HEAVY_RUNS_FILE",
        "BENCHBOX_HEAVY_RUN_ID",
        "BENCHBOX_HEAVY_ROOT_RUN_ID",
    ):
        if key not in extra:
            env.pop(key, None)
    return env


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [line for line in lines if line != "machine list --format json"]


def _wrapper(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "scripts/linux_machine_run.sh", env["STUB_MACHINE"], *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=REPO_ROOT,
    )


def _locked_wrapper(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "benchbox.utils.host_lock",
            "run",
            "--guard",
            "--",
            "bash",
            str(WRAPPER_PATH),
            env["STUB_MACHINE"],
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=REPO_ROOT,
    )


@posix_only
@needs_bash
def test_the_wrapper_refuses_to_boot_the_machine_outside_the_host_lock(tmp_path: Path) -> None:
    result = _wrapper(_stub_env(tmp_path, "stopped"), "--", "true")
    assert result.returncode == 2
    assert _calls(tmp_path) == []


@posix_only
@needs_bash
def test_a_machine_this_run_started_is_stopped_afterwards_and_the_lock_is_held_meanwhile(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    check = "from benchbox.utils import host_lock as h; print(h.lock_is_held(h.lock_path()))"
    hook = f'{sys.executable} -c "{check}" > {probe}'
    result = _locked_wrapper(_stub_env(tmp_path, "stopped", STUB_RUN_HOOK=hook), "-e", "A=1", "--", "true")
    assert result.returncode == 0, result.stderr
    assert probe.read_text(encoding="utf-8").strip() == "True"
    calls = _calls(tmp_path)
    assert [call for call in calls if call != "machine list --format json"][-3:] == [
        f"machine run -n {_machine_name(tmp_path)} -e A=1 -- true",
        f"machine run -n {_machine_name(tmp_path)} --uid 0 -- /bin/kill -s SIGRTMIN+4 1",
        f"machine stop {_machine_name(tmp_path)}",
    ]


@posix_only
@needs_bash
@pytest.mark.parametrize("prior", ["running", "stopped", "unknown"])
def test_the_machine_is_stopped_after_a_run_whatever_state_it_was_in(tmp_path: Path, prior: str) -> None:
    result = _locked_wrapper(_stub_env(tmp_path, prior), "--", "true")
    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path)[-1] == f"machine stop {_machine_name(tmp_path)}"


@posix_only
@needs_bash
@pytest.mark.parametrize(("prior", "stops"), [("running", False), ("unknown", False), ("stopped", True)])
def test_keep_machine_leaves_its_prior_state(tmp_path: Path, prior: str, stops: bool) -> None:
    env = _stub_env(tmp_path, prior, BENCHBOX_KEEP_LINUX_MACHINE="1")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    assert any(call.startswith("machine stop") for call in _calls(tmp_path)) is stops


def _checker(tmp_path: Path, script: str) -> str:
    path = tmp_path / "checker"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@posix_only
@needs_bash
def test_a_live_foreign_machine_run_prevents_the_stop_and_is_logged(tmp_path: Path) -> None:
    checker = _checker(
        tmp_path,
        "#!/bin/sh\necho \"==> linux machine '$4' left running: in use by pid 4242\" >&2\nexit 0\n",
    )
    result = _locked_wrapper(_stub_env(tmp_path, "running", BENCHBOX_PYTHON=checker, STUB_RUN_EXIT="3"), "--", "false")
    assert result.returncode == 3
    assert not any(call.startswith("machine stop") for call in _calls(tmp_path))
    assert "left running: in use by pid 4242" in result.stderr


@posix_only
@needs_bash
@pytest.mark.parametrize("code", [1, 2, 127])
def test_a_failing_cleanup_helper_leaves_the_machine_running_with_a_warning_and_keeps_the_status(
    tmp_path: Path, code: int
) -> None:
    checker = _checker(tmp_path, f"#!/bin/sh\nexit {code}\n")
    result = _locked_wrapper(_stub_env(tmp_path, "running", BENCHBOX_PYTHON=checker, STUB_RUN_EXIT="6"), "--", "true")
    assert result.returncode == 6, result.stderr
    assert not any(call.startswith("machine stop") for call in _calls(tmp_path))
    assert f"cleanup helper failed (exit {code})" in result.stderr
    assert "left running for the sentinel" in result.stderr


@posix_only
@needs_bash
def test_the_real_process_check_finds_no_foreign_run_and_the_machine_is_stopped(tmp_path: Path) -> None:
    machine = f"m-{tmp_path.name}"
    env = _stub_env(
        tmp_path,
        "running",
        BENCHBOX_PYTHON=sys.executable,
        STUB_MACHINE=machine,
        STUB_RUN_HOOK="sleep 0.2",
    )
    result = _locked_wrapper(env, "-e", "A=1", "--", "true")
    assert result.returncode == 0, result.stderr
    assert "left running" not in result.stderr
    assert _calls(tmp_path)[-1] == f"machine stop {machine}"


@posix_only
@needs_bash
def test_a_sigterm_during_the_cleanup_does_not_abort_it_and_keeps_the_status(tmp_path: Path) -> None:
    marker = tmp_path / "cleanup.done"
    checker = _checker(
        tmp_path,
        f'#!/bin/sh\n[ "$5" = --own-pid ] || exit 9\nkill -TERM "$6"\nsleep 1\ntouch {marker}\nexit 0\n',
    )
    env = _stub_env(tmp_path, "running", BENCHBOX_PYTHON=checker, STUB_RUN_EXIT="5")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 5, result.stderr
    assert marker.exists()


def _stop_pid_alive(tmp_path: Path) -> bool:
    pid = int((tmp_path / "calls.log.stop.pid").read_text(encoding="utf-8"))
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@posix_only
@needs_bash
def test_a_hanging_stop_that_leaves_the_machine_running_is_diagnosed_and_the_status_survives(tmp_path: Path) -> None:
    env = _stub_env(
        tmp_path,
        "running",
        STUB_STOP_HANG="1",
        STUB_STOP_STUCK="1",
        STUB_STOP_OUT="Error: XPC connection interrupted",
        BENCHBOX_LINUX_STOP_TIMEOUT_SECONDS="6",
        STUB_RUN_EXIT="4",
    )
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 4, result.stderr
    assert "timed out after 6s" in result.stderr
    assert "Error: XPC connection interrupted" in result.stderr
    assert f"ERROR: linux machine '{env['STUB_MACHINE']}' is still running" in result.stderr
    assert "no force-stop" in result.stderr
    assert not _stop_pid_alive(tmp_path)


@posix_only
@needs_bash
def test_a_slow_stop_that_lands_after_the_timeout_is_reconciled_to_the_actual_state(tmp_path: Path) -> None:
    env = _stub_env(tmp_path, "running", STUB_STOP_HANG="1", BENCHBOX_LINUX_STOP_TIMEOUT_SECONDS="6")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    assert "timed out after 6s but the machine is now 'stopped'" in result.stderr
    assert "ERROR" not in result.stderr


@posix_only
@needs_bash
def test_a_failing_stop_shows_the_cli_output_and_a_machine_that_did_stop_is_not_an_error(tmp_path: Path) -> None:
    env = _stub_env(tmp_path, "running", STUB_STOP_EXIT="1", STUB_STOP_OUT="Error: machine already stopping")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    assert "Error: machine already stopping" in result.stderr
    assert "exit 1 but the machine is now 'stopped'" in result.stderr
    assert "ERROR" not in result.stderr


@posix_only
@needs_bash
def test_a_guest_that_powers_off_is_stopped_without_machine_stop(tmp_path: Path) -> None:
    env = _stub_env(tmp_path, "running", STUB_GUEST_IGNORES_POWEROFF="", BENCHBOX_LINUX_POWEROFF_WAIT_SECONDS="5")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert calls[-1] == f"machine run -n {env['STUB_MACHINE']} --uid 0 -- /bin/kill -s SIGRTMIN+4 1"
    assert not any(call.startswith("machine stop") for call in calls)
    assert "could not confirm" not in result.stderr and "ERROR" not in result.stderr


@posix_only
@needs_bash
def test_a_guest_that_ignores_poweroff_falls_back_to_machine_stop(tmp_path: Path) -> None:
    env = _stub_env(tmp_path, "running", BENCHBOX_LINUX_POWEROFF_WAIT_SECONDS="1")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path)[-2:] == [
        f"machine run -n {env['STUB_MACHINE']} --uid 0 -- /bin/kill -s SIGRTMIN+4 1",
        f"machine stop {env['STUB_MACHINE']}",
    ]
    assert "ERROR" not in result.stderr


@posix_only
@needs_bash
def test_a_zero_exit_stop_that_leaves_the_machine_running_is_still_an_error(tmp_path: Path) -> None:
    env = _stub_env(tmp_path, "running", STUB_STOP_STUCK="1")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    assert (
        f"ERROR: linux machine '{env['STUB_MACHINE']}' is still running after 'container machine stop' (exit 0"
        in result.stderr
    )


@posix_only
@needs_bash
def test_the_cleanup_is_recorded_with_the_run_id_and_the_actual_outcome(tmp_path: Path) -> None:
    machine = f"m-{tmp_path.name}"
    env = _stub_env(
        tmp_path,
        "running",
        BENCHBOX_PYTHON=sys.executable,
        STUB_MACHINE=machine,
        BENCHBOX_HEAVY_RUN_ID="run-123",
        STUB_STOP_STUCK="1",
    )
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    rows = [
        json.loads(line) for line in (tmp_path / "lock" / "heavy-runs.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    cleanup = [row for row in rows if row["event"].startswith("vm_cleanup_")]
    assert [row["event"] for row in cleanup] == ["vm_cleanup_started", "vm_cleanup_finished"]
    run_ids = {row["run_id"] for row in cleanup}
    assert len(run_ids) == 1 and next(iter(run_ids))
    assert run_ids == {row["run_id"] for row in rows if row["event"] == "run_finished"}
    assert cleanup[-1]["outcome"] == "still_running"
    assert cleanup[-1]["details"]["machine"] == machine
    assert cleanup[-1]["duration_seconds"] >= 0


@posix_only
@needs_bash
def test_keep_machine_with_a_stopped_prior_state_still_yields_to_a_foreign_run(tmp_path: Path) -> None:
    checker = _checker(
        tmp_path,
        "#!/bin/sh\necho \"==> linux machine '$4' left running: in use by pid 4242\" >&2\nexit 0\n",
    )
    env = _stub_env(tmp_path, "stopped", BENCHBOX_PYTHON=checker, BENCHBOX_KEEP_LINUX_MACHINE="1")
    result = _locked_wrapper(env, "--", "true")
    assert result.returncode == 0, result.stderr
    assert not any(call.startswith("machine stop") for call in _calls(tmp_path))
    assert "left running: in use by pid 4242" in result.stderr


@posix_only
@needs_bash
@pytest.mark.parametrize(("signal_name", "code"), [("INT", 130), ("HUP", 129), ("TERM", 143)])
def test_a_signal_during_the_run_exits_with_its_conventional_code_and_still_stops_the_machine(
    tmp_path: Path, signal_name: str, code: int
) -> None:
    hook = f'kill -{signal_name} "$(ps -o ppid= -p $PPID | tr -d " ")"'
    result = _locked_wrapper(_stub_env(tmp_path, "stopped", STUB_RUN_HOOK=hook), "--", "true")
    assert result.returncode == code, result.stderr
    assert _calls(tmp_path)[-1] == f"machine stop {_machine_name(tmp_path)}", result.stderr


@posix_only
@needs_bash
def test_the_run_status_survives_the_stop(tmp_path: Path) -> None:
    result = _locked_wrapper(_stub_env(tmp_path, "stopped", STUB_RUN_EXIT="7", STUB_STOP_EXIT="1"), "--", "false")
    assert result.returncode == 7
    assert _calls(tmp_path)[-1] == f"machine stop {_machine_name(tmp_path)}"


STUB_ENGINE = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_LOG"
exit 0
"""


def _make_up(
    tmp_path: Path, *make_args: str, target: str = "test-docker-up-postgresql", **extra: str
) -> subprocess.CompletedProcess[str]:
    engine = tmp_path / "engine"
    engine.write_text(STUB_ENGINE, encoding="utf-8")
    engine.chmod(0o755)
    env = dict(
        os.environ,
        STUB_LOG=str(tmp_path / "calls.log"),
        PYTHONPATH=str(REPO_ROOT),
        **extra,
    )
    env.pop("BENCHBOX_DATA_DIR", None)
    env.setdefault("BENCHBOX_HEAVY_ADMIT", "")
    return subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-s",
            target,
            f"CONTAINER_ENGINE={engine}",
            f"DOCKER_TEST_STATE_DIR={tmp_path / 'state'}",
            f"HOST_LOCK_CLI={sys.executable} -m benchbox.utils.host_lock",
            *make_args,
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@posix_only
@needs_make
def test_the_compose_bring_up_invokes_the_engine_unchanged_when_admission_passes(tmp_path: Path) -> None:
    result = _make_up(tmp_path, BENCHBOX_HEAVY_ADMIT="force")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path)
    assert len(calls) == 1
    assert calls[0].startswith("compose -p benchbox-postgresql-test-")
    assert calls[0].endswith("-f docker/postgresql/docker-compose.yml up -d --wait")


STUB_MOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_LOG"
if [ "$1" = exec ]; then
  tries=$(($(cat "$STUB_LOG.tries" 2>/dev/null || echo 0) + 1))
  echo "$tries" > "$STUB_LOG.tries"
  [ "$tries" -gt "$STUB_FAILED_CHECKS" ] || { echo "starting up" >&2; exit 1; }
fi
exit 0
"""


def _make_up_on_mocker(tmp_path: Path, failed_checks: int, timeout_s: int) -> subprocess.CompletedProcess[str]:
    commands = tmp_path / "bin"
    commands.mkdir()
    mocker = commands / "mocker"
    mocker.write_text(STUB_MOCKER, encoding="utf-8")
    mocker.chmod(0o755)
    return _make_up(
        tmp_path,
        "CONTAINER_ENGINE=mocker",
        f"MOCKER_HEALTH_CLI={sys.executable} -m tests.uat.mocker_launch --timeout-s {timeout_s}",
        BENCHBOX_HEAVY_ADMIT="force",
        PATH=f"{commands}{os.pathsep}{os.environ['PATH']}",
        STUB_FAILED_CHECKS=str(failed_checks),
    )


@posix_only
@needs_make
def test_the_mocker_bring_up_waits_until_the_healthcheck_passes(tmp_path: Path) -> None:
    result = _make_up_on_mocker(tmp_path, failed_checks=1, timeout_s=60)
    assert result.returncode == 0, result.stdout + result.stderr
    up, *checks = _calls(tmp_path)
    project = up.split()[2]
    assert up == f"compose -p {project} -f docker/postgresql/docker-compose.yml up -d --wait"
    assert checks == [f"exec {project}-postgresql-1 sh -c pg_isready -U benchbox -d benchbox_test"] * 2
    assert (tmp_path / "state" / "postgresql.project").read_text(encoding="utf-8").strip() == project


@posix_only
@needs_make
def test_the_mocker_bring_up_fails_and_removes_only_its_project_when_never_healthy(tmp_path: Path) -> None:
    result = _make_up_on_mocker(tmp_path, failed_checks=1000, timeout_s=1)
    assert result.returncode != 0
    assert "service postgresql did not become healthy within 1s: starting up" in result.stderr
    up, down, *volumes = [call for call in _calls(tmp_path) if not call.startswith("exec ")]
    project = up.split()[2]
    assert down == f"compose -p {project} -f docker/postgresql/docker-compose.yml down -v"
    assert all(call.startswith(f"volume rm {project}") for call in volumes)
    assert not (tmp_path / "state" / "postgresql.project").exists()


@posix_only
@pytest.mark.parametrize("cli", ["container", "docker", "mocker"])
def test_container_commands_are_refused_outside_uat(cli, tmp_path, refusing_container_clis):
    from tests.uat import docker_assets

    stand_in = tmp_path / cli
    stand_in.write_text('#!/bin/sh\necho reached >> "$0.log"\n', encoding="utf-8")
    stand_in.chmod(0o755)
    assert shutil.which(cli) == str(refusing_container_clis / cli)
    for program in (cli, str(stand_in)):
        ran = docker_assets.run_docker_command([program, "--version"], env={"PATH": str(tmp_path)})
        assert ran.returncode == 127 and "Tests cannot run" in ran.stderr
    for argv in ([cli, "--version"], ["sh", "-c", f"true; {cli} --version"], ["env", cli, "--version"]):
        refused = subprocess.run(argv, capture_output=True, text=True, check=False)
        assert refused.returncode == 127 and "Tests cannot run" in refused.stderr
    assert not stand_in.with_suffix(".log").exists()


def _load_bring_up():
    import importlib.util

    path = REPO_ROOT / "scripts" / "uat-bring-up" / "uat_bring_up.py"
    spec = importlib.util.spec_from_file_location("uat_bring_up_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bring_up_harness(monkeypatch: pytest.MonkeyPatch, module, admission):
    from benchbox.utils import host_lock
    from tests.uat import matrix

    monkeypatch.delenv(host_lock.OWNER_ENV, raising=False)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        from tests.uat import docker_assets

        return docker_assets.DockerCommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module.docker_assets, "resolve_container_cli", lambda: "docker")
    monkeypatch.setattr(module.docker_assets, "run_docker_command", fake_run)
    monkeypatch.setattr(host_lock, "check_admission", admission)
    monkeypatch.setattr(matrix, "platform_is_reachable", lambda platform: True)
    return calls


def test_uat_bring_up_refuses_before_invoking_the_engine_when_admission_fails(monkeypatch, capsys) -> None:
    from benchbox.utils import host_lock

    module = _load_bring_up()
    needs: list[float | None] = []

    def refuse(*, need_gib=None, environ=None):
        needs.append(need_gib)
        raise host_lock.AdmissionRefused("free memory 0.1 GiB below floor")

    calls = _bring_up_harness(monkeypatch, module, refuse)
    assert module.main(["--platform", "postgresql"]) == EXIT_ADMISSION
    assert calls == []
    assert "free memory 0.1 GiB below floor" in capsys.readouterr().err
    assert needs and (needs[0] is None or needs[0] > 0)


def test_uat_bring_up_skips_admission_inside_a_locked_run(monkeypatch) -> None:
    from benchbox.utils import host_lock

    module = _load_bring_up()

    def refuse(*, need_gib=None, environ=None):
        raise AssertionError("a locked run owns admission")

    calls = _bring_up_harness(monkeypatch, module, refuse)
    monkeypatch.setenv(host_lock.OWNER_ENV, "1:1.0")
    assert module.main(["--platform", "postgresql"]) == 0
    assert len(calls) == 1


def test_uat_bring_up_invokes_the_engine_unchanged_when_admission_passes(monkeypatch) -> None:
    module = _load_bring_up()
    calls = _bring_up_harness(monkeypatch, module, lambda *, need_gib=None, environ=None: "admitted")
    assert module.main(["--platform", "postgresql"]) == 0
    assert len(calls) == 1 and "up" in calls[0]


def test_uat_bring_up_dry_run_skips_admission(monkeypatch) -> None:
    module = _load_bring_up()

    def refuse(*, need_gib=None, environ=None):
        raise AssertionError("dry run must not run admission")

    _bring_up_harness(monkeypatch, module, refuse)
    assert module.main(["--platform", "postgresql", "--dry-run"]) == 0
