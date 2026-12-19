from __future__ import annotations

from pathlib import Path

import pytest

from _project.scripts import resolve_datagen_budget_wheel as resolver

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LINUX_DIGEST = "6596e8b5ea9317ad99216b6f9d8ac78a86392e4aefc89fabcb42591212359580"


def write_project(
    root: Path,
    *,
    pinned: str = "0.4.3",
    marker: str = "sys_platform == 'linux'",
    locked_version: str = "0.4.3",
    linux_wheel: bool = True,
    digest: str = LINUX_DIGEST,
    lock_marker: str | None = None,
    specifier: str | None = None,
) -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\ndependencies = ["benchbox-datagen{specifier or "==" + pinned}; {marker}"]\n', encoding="utf-8"
    )
    wheels = [
        f'{{ url = "https://files.pythonhosted.org/benchbox_datagen-{locked_version}-cp311-abi3-macosx_11_0_arm64.whl", '
        f'hash = "sha256:{"a" * 64}" }}',
    ]
    if linux_wheel:
        wheels.append(
            f'{{ url = "https://files.pythonhosted.org/benchbox_datagen-{locked_version}-cp311-abi3-manylinux_2_28_x86_64.whl", '
            f'hash = "sha256:{digest}" }}'
        )
    (root / "uv.lock").write_text(
        '[[package]]\nname = "benchbox-datagen"\n'
        f'version = "{locked_version}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
        + (f'resolution-markers = ["{lock_marker}"]\n' if lock_marker else "")
        + f"wheels = [{', '.join(wheels)}]\n",
        encoding="utf-8",
    )


def test_default_follows_project_pin_and_picks_runner_wheel(tmp_path: Path) -> None:
    write_project(tmp_path)
    assert resolver.select_release(tmp_path) == ("0.4.3", LINUX_DIGEST)


def test_a_range_requirement_resolves_to_the_version_the_lock_holds(tmp_path: Path) -> None:
    write_project(tmp_path, specifier=">=0.4.0,<0.5", locked_version="0.4.7")
    assert resolver.select_release(tmp_path) == ("0.4.7", LINUX_DIGEST)

    write_project(tmp_path, specifier=">=0.4.0,<0.5", locked_version="0.5.1")
    with pytest.raises(ValueError, match="does not satisfy the project requirement"):
        resolver.select_release(tmp_path)


@pytest.mark.parametrize(
    "marker", ["sys_platform == 'darwin'", "python_version >= '3.12'", "platform_machine == 'arm64'"]
)
def test_lock_cannot_select_an_inapplicable_wheel(tmp_path: Path, marker: str) -> None:
    write_project(tmp_path, marker=marker)
    with pytest.raises(ValueError, match="for the Linux runner"):
        resolver.select_release(tmp_path)


def test_disjoint_lock_fork_does_not_replace_the_runner_release(tmp_path: Path) -> None:
    write_project(tmp_path, lock_marker="sys_platform == 'linux'")
    with (tmp_path / "uv.lock").open("a", encoding="utf-8") as stream:
        stream.write(
            '[[package]]\nname = "benchbox-datagen"\nversion = "0.4.3"\n'
            'source = { registry = "https://darwin.example/simple" }\n'
            "resolution-markers = [\"sys_platform == 'darwin'\"]\n"
        )
    assert resolver.select_release(tmp_path)[:2] == ("0.4.3", LINUX_DIGEST)


@pytest.mark.parametrize("name", ["platform_release", "platform_version"])
def test_kernel_selection_cannot_be_shared_between_hosts(tmp_path: Path, name: str) -> None:
    write_project(tmp_path, marker=f"{name} != 'unknown'")
    with pytest.raises(ValueError, match="kernel-dependent"):
        resolver.select_release(tmp_path)


def test_source_override_cannot_reuse_a_stale_pypi_lock(tmp_path: Path) -> None:
    write_project(tmp_path)
    with (tmp_path / "pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write('[tool.uv.sources]\nBenchBox_Datagen = {path = "../datagen"}\n')
    with pytest.raises(ValueError, match="source override"):
        resolver.select_release(tmp_path)


def test_requirement_spelling_does_not_change_wheel_selection(tmp_path: Path) -> None:
    write_project(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["BenchBox_Datagen==0.4.3"]\n')
    assert resolver.select_release(tmp_path)[:2] == ("0.4.3", LINUX_DIGEST)


def test_default_does_not_fall_back_to_historical_wheel_when_lock_is_stale(tmp_path: Path) -> None:
    write_project(tmp_path, locked_version="0.1.0")
    with pytest.raises(ValueError, match="does not satisfy the project requirement"):
        resolver.select_release(tmp_path)


def test_default_rejects_lock_without_runner_wheel(tmp_path: Path) -> None:
    write_project(tmp_path, linux_wheel=False)
    with pytest.raises(ValueError, match="expected one hash-pinned .*manylinux"):
        resolver.select_release(tmp_path)


@pytest.mark.parametrize("published_digest", [None, "c" * 64, LINUX_DIGEST])
def test_pypi_must_publish_the_exact_locked_wheel(published_digest: str | None) -> None:
    filename = "benchbox_datagen-9.8.7-cp311-abi3-manylinux_2_28_x86_64.whl"
    url = f"https://files.pythonhosted.org/packages/{filename}"
    files = (
        []
        if published_digest is None
        else [{"filename": filename, "url": url, "digests": {"sha256": published_digest}, "yanked": False}]
    )
    if published_digest == LINUX_DIGEST:
        assert resolver.verify_pypi_wheel("9.8.7", LINUX_DIGEST, files) == url
    else:
        with pytest.raises(ValueError, match="missing or conflicts with its pinned digest"):
            resolver.verify_pypi_wheel("9.8.7", LINUX_DIGEST, files)


TAG_SHA = "78393b5a12a9f5f578832ac09b3ddade28ede5a7"
COMMIT_SHA = "b6f997e17e3a3dabd7181ed08cf906ef39fd1e2b"


def test_annotated_tag_resolves_to_its_commit() -> None:
    refs = f"{TAG_SHA}\trefs/tags/v0.4.3\n{COMMIT_SHA}\trefs/tags/v0.4.3^{{}}\n"
    assert resolver.tag_commit("0.4.3", refs) == COMMIT_SHA


def test_lightweight_tag_resolves_to_its_commit() -> None:
    assert resolver.tag_commit("0.4.3", f"{TAG_SHA}\trefs/tags/v0.4.3\n") == TAG_SHA


@pytest.mark.parametrize("refs", ["", f"{TAG_SHA}\trefs/tags/v0.4.2\n"])
def test_missing_release_tag_is_rejected(refs: str) -> None:
    with pytest.raises(ValueError, match="no v0.4.3 tag"):
        resolver.tag_commit("0.4.3", refs)
