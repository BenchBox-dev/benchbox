from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.cli.app import cli
from benchbox.cli.config import ConfigManager
from benchbox.cli.exit_codes import ExitCode

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]


@pytest.fixture
def default_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("BENCHBOX_NO_COMPRESSION", raising=False)
    assert ConfigManager().get("output.compression.enabled", False) is True
    return home


@pytest.mark.parametrize("backend_args", [[], ["--datagen-backend", "native"]])
def test_datagen_writes_native_output_with_the_default_compression_config(
    default_config_home: Path, tmp_path: Path, backend_args: list[str]
) -> None:
    output = tmp_path / "tpch"
    result = CliRunner().invoke(
        cli,
        ["datagen", "--benchmark", "tpch", "--scale", "0.01", "--output", str(output), *backend_args],
    )
    assert result.exit_code == 0, result.output
    manifests = list(output.rglob("_datagen_manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    tables = sorted(path for path in manifests[0].parent.glob("*.tbl"))
    assert len(tables) == 8
    assert not list(manifests[0].parent.glob("*.zst")) and not list(manifests[0].parent.glob("*.gz"))


def test_explicit_compression_with_native_still_fails_loudly(default_config_home: Path, tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--phases",
            "generate",
            "--compression",
            "zstd",
            "--datagen-backend",
            "native",
            "--output",
            str(tmp_path / "out"),
            "--non-interactive",
            "--no-progress",
        ],
    )
    assert result.exit_code != 0
    output = " ".join(result.output.split())
    assert "uncompressed delimited files" in output
    assert "--datagen-backend legacy" in output


@pytest.mark.parametrize("benchmark_name", ["tpch", "tpcds"])
def test_official_run_with_explicit_native_is_refused_naming_legacy(benchmark_name: str, tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            benchmark_name,
            "--scale",
            "1",
            "--official",
            "--datagen-backend",
            "native",
            "--dry-run",
            str(tmp_path / "dry"),
            "--non-interactive",
            "--no-progress",
        ],
    )
    assert result.exit_code == ExitCode.USAGE
    assert "--official" in result.output
    assert "--datagen-backend legacy" in result.output


def test_fresh_default_tpch_run_exports_non_null_data_generation_hash(
    default_config_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb", reason="DuckDB not installed")
    from benchbox.utils.datagen_version import DATA_GENERATION_VERSION, compute_base_constants_hash

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "benchmark_runs"))
    data_dir = tmp_path / "data"
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--phases",
            "generate,load,power",
            "--queries",
            "1",
            "--output",
            str(data_dir),
            "--non-interactive",
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output
    manifest = json.loads(next(data_dir.rglob("_datagen_manifest.json")).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    payloads = list((tmp_path / "benchmark_runs" / "results").glob("*.json"))
    assert len(payloads) == 1
    benchmark = json.loads(payloads[0].read_text(encoding="utf-8"))["benchmark"]
    assert benchmark["data_generation_version"] == DATA_GENERATION_VERSION
    assert benchmark["data_generation_hash"] == compute_base_constants_hash("tpch")
