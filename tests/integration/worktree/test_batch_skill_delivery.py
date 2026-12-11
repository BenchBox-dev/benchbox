from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.medium]

ROOT = Path(__file__).resolve().parents[3]


DELIVERY_CATALOG_REV = "d4f0afb0a5804dd97799e264323ed05782f7d940"
SOURCE_REV = "864fdf23ebe5129434e24779ab543a7a4c8f593b"
TRACTABLE_VERSION = "1.4.0"
SCRIPTS_PROJECT = ROOT / "_project/scripts"
WHEEL = SCRIPTS_PROJECT / f"vendor/tractable-{TRACTABLE_VERSION}-py3-none-any.whl"
WHEEL_SHA256 = "3e759d469692b4fa2a2452c9afd52860804ca2a592dccb8b71c846a055bdd93b"
REQUIRED_BATCH_TOOLS = {"register_batch", "prepare", "bind_batch_pr", "abort_batch"}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _evidence() -> dict:
    path = ROOT / "_project/analysis/batch-rollout-evidence.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _rpc(proc: subprocess.Popen[str], method: str, params: dict | None = None, request_id: int = 1) -> dict:
    assert proc.stdin is not None and proc.stdout is not None
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        raise AssertionError(f"no response for {method}: {stderr}")
    return json.loads(line)


def test_pin_receipt_and_tracked_mirror_bind_catalog_tip() -> None:
    config = (ROOT / "skill-sync.conf").read_text(encoding="utf-8")
    receipt = (ROOT / ".claude/skills/skill-sync.receipt").read_text(encoding="utf-8")
    evidence = _evidence()

    pins = re.findall(r"^source = ~/Developer/skill-sync-skills\nrev\s+=\s+([0-9a-f]{40})$", config, re.MULTILINE)
    assert pins, "skill-sync.conf pins no catalog revision"
    for pin in pins:
        assert f"rev = {pin}" in receipt
    assert evidence["catalog"]["merge_revision"] == DELIVERY_CATALOG_REV
    assert evidence["source"]["merge_revision"] == SOURCE_REV
    assert evidence["benchbox_pin"]["after"] == DELIVERY_CATALOG_REV
    for relative, expected in evidence["mirrors"]["tracked_target"]["files"].items():
        assert _sha256(ROOT / ".claude/skills/todo" / relative) == expected


_DEVELOPER_PATH = re.compile(r"/(?:Users|home)/[^/\s\"']+/Developer")


def test_project_local_wheel_and_lock_are_exact_and_sibling_free() -> None:
    assert WHEEL.is_file()
    assert _sha256(WHEEL) == WHEEL_SHA256
    pyproject = (SCRIPTS_PROJECT / "pyproject.toml").read_text(encoding="utf-8")
    lock = (SCRIPTS_PROJECT / "uv.lock").read_text(encoding="utf-8")
    expected_path = f"vendor/tractable-{TRACTABLE_VERSION}-py3-none-any.whl"
    assert f'path = "{expected_path}"' in pyproject
    assert f'path = "{expected_path}"' in lock
    assert f'name = "tractable"\nversion = "{TRACTABLE_VERSION}"' in lock
    assert not _DEVELOPER_PATH.search(pyproject)
    assert not _DEVELOPER_PATH.search(lock)
    with zipfile.ZipFile(WHEEL) as archive:
        names = set(archive.namelist())
        metadata_name = next(name for name in names if name.endswith(".dist-info/METADATA"))
        metadata = archive.read(metadata_name).decode("utf-8")
    assert "Name: tractable\n" in metadata
    assert f"Version: {TRACTABLE_VERSION}\n" in metadata
    assert "tractable/mcp/server.py" in names
    assert "tractable/mcp/tools.py" in names
    assert "tractable/database.py" not in names


def _skip_unless_scripts_project_resolves_offline() -> None:
    probe = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(SCRIPTS_PROJECT),
            "--locked",
            "--offline",
            "--",
            "python",
            "-c",
            "import tractable",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0 and os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip(
            "the _project/scripts environment is not installed and cannot resolve offline; "
            "run `uv sync --project _project/scripts --locked` first (hosted CI always does)"
        )


def test_installed_runtime_handshake_exposes_registered_batch_tools(tmp_path: Path) -> None:
    _skip_unless_scripts_project_resolves_offline()
    remote = tmp_path / "state.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(remote)], check=True, capture_output=True)
    subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(SCRIPTS_PROJECT),
            "--locked",
            "--offline",
            "--",
            "tractable",
            "bootstrap",
            "--state-remote",
            str(remote),
            "--state-branch",
            "todo-state",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    proc = subprocess.Popen(
        [
            "uv",
            "run",
            "--project",
            str(SCRIPTS_PROJECT),
            "--locked",
            "--offline",
            "--",
            "tractable-mcp",
            "--state-remote",
            str(remote),
            "--state-branch",
            "todo-state",
            "--cache-dir",
            str(tmp_path / "cache"),
            "--actor",
            "batch-runtime-test",
        ],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        initialized = _rpc(
            proc,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "batch-runtime-test", "version": "1"},
            },
        )
        assert initialized["result"]["serverInfo"] == {"name": "tractable", "version": TRACTABLE_VERSION}
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        listed = _rpc(proc, "tools/list", {}, request_id=2)
        tools = listed["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert len(tools) == 23
        assert "record_decision" in names
        assert names >= REQUIRED_BATCH_TOOLS
        drop_schema = next(tool for tool in tools if tool["name"] == "drop")["inputSchema"]
        assert "reason" in drop_schema["required"]

        def call(request_id: int, name: str, arguments: dict) -> dict:
            response = _rpc(proc, "tools/call", {"name": name, "arguments": arguments}, request_id=request_id)
            result = response["result"]
            payload = json.loads(result["content"][0]["text"]) if not result.get("isError") else None
            return {"is_error": bool(result.get("isError")), "payload": payload}

        assert call(3, "create_item", {"id": "drop-probe", "title": "Drop probe"})["payload"]["ok"]
        assert call(4, "drop", {"id": "drop-probe"})["is_error"]
        blank = call(5, "drop", {"id": "drop-probe", "reason": "  "})
        assert blank["payload"]["ok"] is False and blank["payload"]["code"] == "E_STATE"
        assert call(6, "show_item", {"id": "drop-probe"})["payload"]["data"]["status"] == "open"
        reason = "Superseded.\nSee the successor."
        assert call(7, "drop", {"id": "drop-probe", "reason": reason})["payload"]["data"]["status"] == "dropped"
        shown = call(8, "show_item", {"id": "drop-probe"})["payload"]["data"]
        assert shown["status"] == "dropped" and shown["drop_reason"] == reason
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_rollout_evidence_records_active_runtime_capability() -> None:
    evidence = _evidence()
    runtime = evidence["runtime"]
    assert runtime["dependency_metadata_version"] == TRACTABLE_VERSION
    assert runtime["schema_version"] == 4
    assert runtime["tool_count"] == 23
    assert set(runtime["registered_batch_tools"]) == REQUIRED_BATCH_TOOLS
    assert evidence["verification"]["active_runtime_blocker"] is None
