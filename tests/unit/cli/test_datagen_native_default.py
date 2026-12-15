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
    assert len(manifest["tables"]) == 8
    for table in manifest["tables"].values():
        for entry in table["formats"]["tbl"]:
            path = manifests[0].parent / entry["path"]
            assert path.is_file() and path.suffix == ".tbl"


def test_run_uses_native_for_explicit_compression(default_config_home: Path, tmp_path: Path) -> None:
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
            "--output",
            str(tmp_path / "out"),
            "--non-interactive",
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output
    manifest = next((tmp_path / "out").rglob("_datagen_manifest.json"))
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    assert metadata["generator_backend"] == "benchbox-datagen"
    assert metadata["compression"]["type"] == "zstd"
    for entry in metadata["tables"]["lineitem"]["formats"]["tbl"]:
        with (manifest.parent / entry["path"]).open("rb") as stream:
            assert stream.read(4) == b"\x28\xb5\x2f\xfd"


@pytest.mark.parametrize(
    ("explicit_native", "disable_env"),
    [(False, False), (True, False), (True, True)],
)
def test_run_compresses_explicit_gzip_natively(
    default_config_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_native: bool, disable_env: bool
) -> None:
    if disable_env:
        monkeypatch.setenv("BENCHBOX_NO_COMPRESSION", "1")
    backend_args = ["--datagen-backend", "native"] if explicit_native else []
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
            "gzip",
            "--non-interactive",
            "--no-progress",
            "--output",
            str(tmp_path / "out"),
            *backend_args,
        ],
    )
    assert result.exit_code == 0, result.output
    manifest = next((tmp_path / "out").rglob("_datagen_manifest.json"))
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    nation = manifest.parent / metadata["tables"]["nation"]["formats"]["tbl"][0]["path"]
    if disable_env:
        assert metadata["generator_backend"] == "benchbox-datagen"
        assert metadata["compression"]["enabled"] is False
        assert nation.name == "nation.tbl" and nation.is_file()
        return
    assert metadata["generator_backend"] == "benchbox-datagen"
    assert metadata["compression"]["type"] == "gzip"
    assert nation.name == "nation.tbl.gz"
    with nation.open("rb") as stream:
        assert stream.read(2) == b"\x1f\x8b"


_OFFICIAL_FULL_SPEC_ARGS = {
    "tpch": [
        "--streams",
        "2",
        "--phases",
        "load,power,throughput",
        "--benchmark-option",
        "tpch_refresh_functions=true",
    ],
    "tpcds": ["--streams", "4", "--phases", "load,power,throughput,maintenance"],
}


def _official_dry_run_backend(benchmark_name: str, backend: str | None, tmp_path: Path) -> str:
    args = [
        "run",
        "--platform",
        "duckdb",
        "--benchmark",
        benchmark_name,
        "--scale",
        "1",
        "--official",
        *_OFFICIAL_FULL_SPEC_ARGS[benchmark_name],
        "--dry-run",
        str(tmp_path / "dry"),
        "--non-interactive",
        "--no-progress",
    ]
    if backend is not None:
        args += ["--datagen-backend", backend]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    document = json.loads(next((tmp_path / "dry").glob(f"{benchmark_name}_duckdb_2*.json")).read_text(encoding="utf-8"))
    return document["benchmark_config"]["options"]["datagen_backend"]


@pytest.mark.parametrize("benchmark_name", ["tpch", "tpcds"])
@pytest.mark.parametrize("backend", ["native", "legacy"])
def test_official_run_accepts_either_explicit_backend(benchmark_name: str, backend: str, tmp_path: Path) -> None:
    assert _official_dry_run_backend(benchmark_name, backend, tmp_path) == backend


def test_official_tpch_run_defaults_to_native_like_every_other_run(tmp_path: Path) -> None:
    assert _official_dry_run_backend("tpch", None, tmp_path) == "native"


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
