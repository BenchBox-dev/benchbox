#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from benchbox.core.tpcdi.crosscheck import (
    CONTAINER_ENGINES,
    RECEIPT_SCALE,
    WorkTree,
    build_receipt,
    corpus_entries,
    engine_state,
    image_variables,
    receipt_path,
)
from benchbox.core.tpcdi.export import EXPORT_ENV
from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, profile_for
from benchbox.utils import host_lock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
REFERENCE_EXPORT = Path("~/Developer/benchmark_runs/tpcdi-reference/sf0.01/export")
COMPARE = Path(__file__).with_name("compare_cross_engine.py")


def holds_heavy_lock(environ: Mapping[str, str], path: Path) -> bool:
    owner = host_lock.holder_owner(path)
    return owner is not None and environ.get(host_lock.OWNER_ENV) == owner and host_lock.lock_is_held(path)


PLATFORM_OPTION = "--platform-option"
CONNECTION_OPTION_KEYS = ("host", "port", "endpoint", "url", "uri", "dsn", "address", "server", "connection")
DATA_DIR_ENV = "BENCHBOX_DATA_DIR"


def extra_problem(extra: Sequence[str]) -> str | None:
    tokens = list(extra)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith(f"{PLATFORM_OPTION}="):
            value = token.split("=", 1)[1]
            index += 1
        elif token == PLATFORM_OPTION and index + 1 < len(tokens):
            value = tokens[index + 1]
            index += 2
        else:
            return f"CROSSCHECK_ARGS accepts only {PLATFORM_OPTION} KEY=VALUE, not {token!r}; the receipt is for the fixed SF0.01 run"
        key = value.split("=", 1)[0].lower()
        if "=" not in value or any(part in key for part in CONNECTION_OPTION_KEYS):
            return f"{PLATFORM_OPTION} {value!r} must be KEY=VALUE and cannot point the run at a server other than the compose container"
    return None


def preflight(platform: str, environ: Mapping[str, str], path: Path, extra: Sequence[str] = ()) -> str | None:
    if not holds_heavy_lock(environ, path):
        return (
            "tpcdi-crosscheck runs only under the heavy-work lock; run: "
            f"make heavy-run HEAVY_ADMIT_WAIT=60 CMD='make tpcdi-crosscheck PLATFORM={platform}'"
        )
    if platform not in CONTAINER_ENGINES or profile_for(platform, EXECUTION_SQL) is None:
        return f"{platform!r} is not a container engine with a TPC-DI profile; choose one of {', '.join(CONTAINER_ENGINES)}"
    source = WorkTree(REPO_ROOT)
    if not corpus_entries(source, platform):
        return f"{platform} has no golden-corpus TPC-DI entries to key a receipt on"
    overridden = [name for name in image_variables(source, platform) if environ.get(name)]
    if overridden:
        return f"unset {', '.join(overridden)}: the receipt records the image the compose file pins, not an override"
    return extra_problem(extra)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_engine(platform: str, scratch: Path, extra: list[str]) -> bool:
    export = scratch / "export"
    environ = {**os.environ, "BENCHBOX_OUTPUT_DIR": str(scratch), EXPORT_ENV: str(export)}
    command = [
        sys.executable,
        "-c",
        "from benchbox.cli.app import main; main()",
        "run",
        "--platform",
        platform,
        "--benchmark",
        "tpcdi",
        "--scale",
        str(RECEIPT_SCALE),
        "--phases",
        "generate,load,power",
        *extra,
    ]
    if subprocess.run(command, env=environ, cwd=REPO_ROOT, check=False).returncode:
        return False
    compare = [sys.executable, str(COMPARE), str(REFERENCE_EXPORT.expanduser()), str(export)]
    return subprocess.run(compare, cwd=REPO_ROOT, check=False).returncode == 0


def command_line(platform: str, extra: Sequence[str]) -> str:
    base = f"make tpcdi-crosscheck PLATFORM={platform}"
    return f"{base} CROSSCHECK_ARGS={shlex.quote(shlex.join(extra))}" if extra else base


def run(platform: str, extra: list[str]) -> int:
    reference = REFERENCE_EXPORT.expanduser() / "manifest.json"
    if not reference.is_file():
        print(f"missing retained SF0.01 reference export: {reference}", file=sys.stderr)
        return 2
    state = engine_state(WorkTree(REPO_ROOT), platform)
    head = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()
    data_dir = os.environ.get(DATA_DIR_ENV, "")
    if data_dir:
        passed = run_engine(platform, Path(data_dir), extra)
    else:
        with tempfile.TemporaryDirectory(prefix="tpcdi-crosscheck-") as scratch:
            passed = run_engine(platform, Path(scratch), extra)
    receipt = build_receipt(
        platform,
        state,
        passed=passed,
        details={
            "benchbox_commit": head,
            "reference_manifest_sha256": file_sha256(reference),
            "run_date_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "command": command_line(platform, extra),
        },
    )
    target = REPO_ROOT / receipt_path(platform)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{receipt['result']}: wrote {target}")
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SF0.01 cross-check of a container engine against the DuckDB reference"
    )
    parser.add_argument("mode", choices=("preflight", "run"))
    parser.add_argument("platform")
    parser.add_argument("extra", nargs=argparse.REMAINDER, help="arguments appended to benchbox run")
    args = parser.parse_args(argv)
    refusal = preflight(args.platform, os.environ, host_lock.lock_path(), args.extra)
    if refusal:
        print(refusal, file=sys.stderr)
        return host_lock.EXIT_REFUSED
    return 0 if args.mode == "preflight" else run(args.platform, args.extra)


if __name__ == "__main__":
    sys.exit(main())
