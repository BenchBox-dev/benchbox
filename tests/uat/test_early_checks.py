from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.uat import docker_assets, early_checks
from tests.uat.config import load_config
from tests.uat.phases.enumerate import enumerate_cells_with_pruning

pytestmark = pytest.mark.medium


def _image(tmp_path: Path) -> list:
    compose = tmp_path / "docker-compose.yml"
    build = {"context": ".", "dockerfile": "Dockerfile"}
    compose.write_text(yaml.safe_dump({"services": {"server": {"build": build}}}), encoding="utf-8")
    (tmp_path / "Dockerfile").write_text("FROM scratch\nCOPY package/share /share\n", encoding="utf-8")
    spec = docker_assets.DockerPlatformSpec(platform="velox", compose_files=(compose,), services=("server",))
    return [(load_config(early_checks.DATAFRAME_CONFIG), spec)]


def _runner(calls: list, returncode: int):
    def run(argv, **_):
        calls.append(argv)
        return docker_assets.DockerCommandResult(argv=tuple(argv), returncode=returncode, stdout="", stderr="")

    return run


def test_image_check_fails_before_building_when_a_dockerfile_copies_a_hidden_path(tmp_path: Path, capsys):
    calls: list = []

    assert early_checks.build_images(_image(tmp_path), runner=_runner(calls, 0)) == 1

    assert calls == []
    assert "package/share" in capsys.readouterr().err


@pytest.mark.parametrize("returncode", [0, 1])
def test_image_check_reports_the_result_of_the_build(tmp_path: Path, returncode: int):
    images = _image(tmp_path)
    (tmp_path / "package" / "share").mkdir(parents=True)
    calls: list = []

    assert early_checks.build_images(images, runner=_runner(calls, returncode)) == returncode

    assert calls[0][-2:] == ["build", "server"]


def test_image_check_covers_every_gate_platform_that_builds_from_a_dockerfile():
    specs = docker_assets.docker_platform_specs()
    built = {
        name
        for name, spec in specs.items()
        if any(
            "build" in yaml.safe_load(path.read_text(encoding="utf-8"))["services"].get(service, {})
            for path in spec.compose_files
            for service in spec.services
        )
    }

    assert {spec.platform for _, spec in early_checks.gate_images()} == built
    assert built


@pytest.mark.parametrize("platform", ["pandas-df", "dask-df"])
def test_dataframe_check_keeps_the_release_limits(tmp_path: Path, platform: str):
    gate = load_config(early_checks.DATAFRAME_CONFIG)
    path = tmp_path / "check.yaml"
    path.write_text(yaml.safe_dump(early_checks.heavy_dataframe_config(platform)), encoding="utf-8")
    check = load_config(path)

    assert check.execute == gate.execute
    assert check.preflight == gate.preflight
    assert check.scales == gate.scales
    assert check.compatibility == gate.compatibility
    assert check.report.cross_scale_coverage_min_pairs is None
    cells = enumerate_cells_with_pruning(check).cells
    assert {cell.platform for cell in cells} == {platform}
    assert {cell.benchmark for cell in cells} <= set(early_checks.HEAVY_DATAFRAME_BENCHMARKS)
    assert cells
