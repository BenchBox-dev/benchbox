from __future__ import annotations

import errno
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.utils.resource_limits import MemorySnapshot
from tests.uat import docker_assets, managed_runtime, matrix

HERMETIC_FREE_MEMORY_GIB = 64.0

HERMETIC_FREE_SPACE_GIB = 500.0

CONTAINER_CLIS = frozenset({"container", "docker", "mocker"})


@contextmanager
def platform_reachability(value: bool = True, *, probe=None):
    with patch("tests.uat.phases.execute.platform_is_reachable", return_value=value):
        if probe is None:
            with patch("tests.uat.phases.execute.probe_platform_reachability", return_value=value):
                yield
        else:
            with patch("tests.uat.phases.execute.probe_platform_reachability", side_effect=probe):
                yield


def docker_verb(argv) -> str:
    if "up" in argv:
        return "up"
    if "ps" in argv:
        return "ps"
    if "stats" in argv:
        return "stats"
    if "logs" in argv:
        return "logs"
    return "down"


def healthy_ps_stdout(service: str = "svc") -> str:
    return f"NAME      IMAGE     COMMAND   STATUS\n{service}   img       cmd       Up 5 seconds\n"


@pytest.fixture(autouse=True)
def isolate_reachability_cache():
    matrix._REACHABILITY_CACHE.clear()
    yield
    matrix._REACHABILITY_CACHE.clear()


@pytest.fixture(scope="session")
def refusing_container_clis(tmp_path_factory):
    directory = tmp_path_factory.mktemp("refusing-container-clis")
    for name in CONTAINER_CLIS:
        stub = directory / name
        stub.write_text('#!/bin/sh\necho "UAT tests cannot run container commands" >&2\nexit 127\n', encoding="utf-8")
        stub.chmod(0o755)
    return directory


@pytest.fixture(autouse=True)
def refuse_real_container_commands(monkeypatch, refusing_container_clis):
    monkeypatch.setenv("PATH", str(refusing_container_clis), prepend=os.pathsep)
    start_process = subprocess.Popen.__init__

    def guarded(self, args, *rest, **kwargs):
        first = args if isinstance(args, (str, bytes, os.PathLike)) else next(iter(args), "")
        program = os.fsdecode(kwargs.get("executable") or first)
        if {Path(program).name, Path(program.partition(" ")[0]).name} & CONTAINER_CLIS:
            self.returncode = None
            self._child_created = False
            raise FileNotFoundError(errno.ENOENT, "UAT tests cannot run container commands", program)
        start_process(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


@pytest.fixture(autouse=True)
def isolate_container_cli_resolution(monkeypatch):
    docker_assets.resolve_container_cli.cache_clear()
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, "docker")
    monkeypatch.setattr(docker_assets, "_which_container_cli", lambda cli: f"/usr/bin/{cli}")
    yield
    docker_assets.resolve_container_cli.cache_clear()


@pytest.fixture(autouse=True)
def isolate_free_memory_reading(monkeypatch):
    monkeypatch.setattr(
        "tests.uat.phases.execute.default_free_memory_reader",
        lambda: MemorySnapshot(free_gib=HERMETIC_FREE_MEMORY_GIB, swap_used_percent=0.0),
    )


@pytest.fixture(autouse=True)
def isolate_free_space_reading(monkeypatch):
    monkeypatch.setattr(
        "tests.uat.phases.execute.default_free_space_reader",
        lambda _path: HERMETIC_FREE_SPACE_GIB,
    )
    monkeypatch.setattr(
        "tests.uat.orchestrator.free_space_gib",
        lambda _path: HERMETIC_FREE_SPACE_GIB,
    )


@pytest.fixture(autouse=True)
def isolate_declared_settings_probe(request, monkeypatch):
    if request.module.__name__.endswith("test_declared_settings"):
        return
    monkeypatch.setattr(managed_runtime, "check_declared_settings", lambda *args, **kwargs: None)
