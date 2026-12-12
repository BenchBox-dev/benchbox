from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from _project.scripts import resolve_datagen_budget_wheel as resolver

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
    assert resolver.select_release(tmp_path, requested) == ("9.8.7", LINUX_DIGEST, "", "uv.lock")


def test_historical_dispatch_does_not_borrow_current_lock_hash(tmp_path: Path) -> None:
    write_project(tmp_path)
    version, digest, commit, source = resolver.select_release(tmp_path, "0.1.0")
    assert version == "0.1.0"
    assert digest == "bd2dc129491d86f9388916462cc9765674ad38cfe1467bb33d8c5fb37feb9ff8"
    assert commit == "12f681bec0aa4b248001804d84bf0b1ad908eda3"
    assert source == "historical pin"


def test_default_does_not_fall_back_to_historical_wheel_when_lock_is_stale(tmp_path: Path) -> None:
    write_project(tmp_path, locked_version="0.1.0")
    with pytest.raises(ValueError, match="does not match the PyPI lock entry"):
        resolver.select_release(tmp_path, "project")


def test_default_rejects_lock_without_runner_wheel(tmp_path: Path) -> None:
    write_project(tmp_path, linux_wheel=False)
    with pytest.raises(ValueError, match="expected one hash-pinned .*manylinux"):
        resolver.select_release(tmp_path, "project")


@pytest.mark.parametrize("published_digest", [None, "c" * 64, LINUX_DIGEST])
def test_pypi_must_publish_the_exact_locked_wheel(
    monkeypatch: pytest.MonkeyPatch, published_digest: str | None
) -> None:
    filename = "benchbox_datagen-9.8.7-cp311-abi3-manylinux_2_28_x86_64.whl"
    url = f"https://files.pythonhosted.org/packages/{filename}"
    files = (
        []
        if published_digest is None
        else [{"filename": filename, "url": url, "digests": {"sha256": published_digest}, "yanked": False}]
    )
    payload = json.dumps({"urls": files}).encode()

    monkeypatch.setattr(resolver, "urlopen", lambda *_args, **_kwargs: io.BytesIO(payload))
    if published_digest == LINUX_DIGEST:
        assert resolver.verify_pypi_wheel("9.8.7", LINUX_DIGEST) == url
    else:
        with pytest.raises(ValueError, match="missing or conflicts with its pinned digest"):
            resolver.verify_pypi_wheel("9.8.7", LINUX_DIGEST)
