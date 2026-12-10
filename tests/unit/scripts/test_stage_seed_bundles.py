from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts/stage_seed_bundles.py"
WORKFLOW = REPO_ROOT / ".github/workflows/seed-corpus.yml"
SPEC = importlib.util.spec_from_file_location("stage_seed_bundles", SCRIPT)
assert SPEC and SPEC.loader
stage_seed_bundles = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = stage_seed_bundles
SPEC.loader.exec_module(stage_seed_bundles)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("artifact", "relative"),
    [
        ("seed-bundle--tpcdi--duckdb--sf5", "tpcdi/duckdb/sf5"),
        ("seed-bundle--tpcds--clickhouse-local--sf1.0", "tpcds/clickhouse-local/sf1.0"),
        ("seed-bundle--tpcds_obt--datafusion--sf0.01", "tpcds_obt/datafusion/sf0.01"),
    ],
)
def test_destination_is_benchmark_platform_scale(tmp_path: Path, artifact: str, relative: str) -> None:
    assert stage_seed_bundles.destination(tmp_path, artifact) == tmp_path / relative


@pytest.mark.parametrize(
    "artifact",
    [
        "seed-status--tpch--duckdb--sf1",
        "seed-bundle--tpch--duckdb",
        "seed-bundle--tpch--duckdb--1",
        "seed-bundle--tpch--du--ckdb--sf1",
        "seed-bundle--..--duckdb--sf1",
        "seed-bundle--tpch--duckdb--sf1/../x",
    ],
)
def test_destination_rejects_names_that_cannot_be_placed(tmp_path: Path, artifact: str) -> None:
    with pytest.raises(ValueError):
        stage_seed_bundles.destination(tmp_path, artifact)


def test_single_artifact_lands_nested_not_flat(tmp_path: Path) -> None:
    def download(name: str, target: Path) -> None:
        (target / "tpcdi_sf5_duckdb_sql_20261210_085202_e3271b43.json").write_text("{}", encoding="utf-8")

    staged = stage_seed_bundles.stage(["seed-bundle--tpcdi--duckdb--sf5"], tmp_path, download)

    assert staged == [tmp_path / "tpcdi/duckdb/sf5"]
    assert [p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.json")] == [
        "tpcdi/duckdb/sf5/tpcdi_sf5_duckdb_sql_20261210_085202_e3271b43.json"
    ]


def test_each_artifact_gets_its_own_directory(tmp_path: Path) -> None:
    def download(name: str, target: Path) -> None:
        (target / f"{name}.json").write_text("{}", encoding="utf-8")

    stage_seed_bundles.stage(
        ["seed-bundle--tpch--duckdb--sf1", "seed-bundle--tpch--datafusion--sf1"], tmp_path, download
    )

    assert (tmp_path / "tpch/duckdb/sf1").is_dir() and (tmp_path / "tpch/datafusion/sf1").is_dir()


def test_failed_download_fails_staging(tmp_path: Path) -> None:
    def download(name: str, target: Path) -> None:
        raise RuntimeError("download failed")

    with pytest.raises(RuntimeError, match="download failed"):
        stage_seed_bundles.stage(["seed-bundle--tpch--duckdb--sf1"], tmp_path, download)


def test_download_that_adds_nothing_fails_even_when_the_directory_holds_bundles(tmp_path: Path) -> None:
    target = tmp_path / "tpch/duckdb/sf1"
    target.mkdir(parents=True)
    (target / "earlier.json").write_text("{}", encoding="utf-8")

    with pytest.raises(RuntimeError, match="no bundle landed"):
        stage_seed_bundles.stage(["seed-bundle--tpch--duckdb--sf1"], tmp_path, lambda name, target: None)


def test_repeated_artifact_names_download_once(tmp_path: Path) -> None:
    calls: list[str] = []

    def download(name: str, target: Path) -> None:
        calls.append(name)
        (target / "b.json").write_text("{}", encoding="utf-8")

    stage_seed_bundles.stage(["seed-bundle--tpch--duckdb--sf1"] * 2, tmp_path, download)

    assert calls == ["seed-bundle--tpch--duckdb--sf1"]


def test_empty_download_fails_staging(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="no bundle landed"):
        stage_seed_bundles.stage(["seed-bundle--tpch--duckdb--sf1"], tmp_path, lambda name, target: None)


def test_workflow_stages_through_the_script_without_swallowing_errors() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    steps = workflow["jobs"]["create-pr"]["steps"]
    assert any("stage_seed_bundles.py" in step.get("run", "") for step in steps)
    assert not any("seed-bundle--*" in str(step.get("with", {})) for step in steps)
    assert "|| true" not in "".join(step.get("run", "") for step in steps)
    assert workflow["jobs"]["create-pr"]["permissions"]["actions"] == "read"
