from __future__ import annotations

from pathlib import Path

import pytest

from _project.scripts.resolve_datagen_budget_wheel import select_release

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LINUX_DIGEST = "b" * 64


def write_project(root: Path, *, locked_version: str = "9.8.7", linux_wheel: bool = True) -> None:
    (root / "pyproject.toml").write_text(
        "[project]\ndependencies = [\"benchbox-datagen==9.8.7; sys_platform == 'linux'\"]\n", encoding="utf-8"
    )
    wheels = [
        f'{{ url = "https://files.pythonhosted.org/benchbox_datagen-{locked_version}-cp311-abi3-macosx_11_0_arm64.whl", '
        f'hash = "sha256:{"a" * 64}" }}',
    ]
    if linux_wheel:
        wheels.append(
            f'{{ url = "https://files.pythonhosted.org/benchbox_datagen-{locked_version}-cp311-abi3-manylinux_2_28_x86_64.whl", '
            f'hash = "sha256:{LINUX_DIGEST}" }}'
        )
    (root / "uv.lock").write_text(
        '[[package]]\nname = "benchbox-datagen"\n'
        f'version = "{locked_version}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
        f"wheels = [{', '.join(wheels)}]\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("requested", ["", "project"])
def test_default_follows_project_pin_and_picks_runner_wheel(tmp_path: Path, requested: str) -> None:
    write_project(tmp_path)
    assert select_release(tmp_path, requested) == ("9.8.7", LINUX_DIGEST, "", "uv.lock")


def test_historical_dispatch_does_not_borrow_current_lock_hash(tmp_path: Path) -> None:
    write_project(tmp_path)
    version, digest, commit, source = select_release(tmp_path, "0.1.0")
    assert version == "0.1.0"
    assert digest == "bd2dc129491d86f9388916462cc9765674ad38cfe1467bb33d8c5fb37feb9ff8"
    assert commit == "12f681bec0aa4b248001804d84bf0b1ad908eda3"
    assert source == "historical pin"


def test_default_does_not_fall_back_to_historical_wheel_when_lock_is_stale(tmp_path: Path) -> None:
    write_project(tmp_path, locked_version="0.1.0")
    with pytest.raises(ValueError, match="does not match the PyPI lock entry"):
        select_release(tmp_path, "project")


def test_default_rejects_lock_without_runner_wheel(tmp_path: Path) -> None:
    write_project(tmp_path, linux_wheel=False)
    with pytest.raises(ValueError, match="expected one hash-pinned .*manylinux"):
        select_release(tmp_path, "project")
