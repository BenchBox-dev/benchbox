from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner, Result

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

import benchbox_datagen

from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.main import cli
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.native_parts import generate_part_slice, parse_part_spec, verify_part_set
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.sources import staging
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, write_generated_manifest
from benchbox.utils.format_converters import ConversionOptions
from tests.unit.core.tpcdi.test_native_source import NativeWriter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]


def _tpch(directory: Path, organization: DataOrganizationConfig | None = None) -> TPCHDataGenerator:
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=directory, data_organization=organization)
    generator.datagen_binding = BoundDatagenBackend("native", benchbox_datagen.__version__)
    generator.validator.table_expectations.clear()
    generator.generate()
    return generator


def _plain(directory: Path) -> Path:
    _tpch(directory)
    return directory / "orders.tbl"


def _sorted(directory: Path) -> Path:
    _tpch(
        directory,
        DataOrganizationConfig(output_format="parquet", table_configs={"orders": [SortColumn("o_orderdate")]}),
    )
    return next(path for path in directory.rglob("*.parquet") if "orders" in path.as_posix())


def _converted(directory: Path, table_format: str, options: ConversionOptions | None = None) -> Path:
    pytest.importorskip({"delta": "deltalake", "iceberg": "pyiceberg"}.get(table_format, "duckdb"))
    directory.mkdir()
    rows = b"".join(b"%d|%s|\n" % (n, (b"west", b"east")[n % 2]) for n in range(5000))
    (directory / "orders.tbl").write_bytes(rows)
    write_generated_manifest(
        {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "version": 2,
            "tables": {
                "orders": {"formats": {"tbl": [{"path": "orders.tbl", "size_bytes": len(rows), "row_count": 5000}]}}
            },
        },
        directory,
    )
    schema = {"columns": [{"name": "id", "type": "integer"}, {"name": "region", "type": "varchar"}]}
    FormatConversionOrchestrator().convert_benchmark_tables(
        directory / MANIFEST_FILENAME, directory, table_format, {"orders": schema}, options
    )
    return next(path for path in sorted((directory / "orders").rglob("*.parquet")))


def _partitioned(directory: Path) -> Path:
    return _converted(directory, "parquet", ConversionOptions(partition_cols=["region"]))


def _part_set(directory: Path) -> Path:
    generate_part_slice("tpch", 0.01, directory, parse_part_spec("1-2/2"))
    verify_part_set(directory)
    return directory / "orders.tbl.1"


@pytest.mark.parametrize(
    "build",
    [
        _plain,
        _sorted,
        _partitioned,
        lambda directory: _converted(directory, "delta"),
        lambda directory: _converted(directory, "iceberg"),
        lambda directory: _converted(directory, "ducklake"),
        _part_set,
    ],
    ids=["plain", "sorted", "partitioned", "delta", "iceberg", "ducklake", "parts"],
)
def test_verify_digests_passes_healthy_data_and_fails_a_same_size_edit(tmp_path: Path, build) -> None:
    directory = tmp_path / "data"
    victim = build(directory)
    _assert_verified_until_edited(directory, victim)


def test_verify_digests_checks_tpcdi_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    writer = NativeWriter()
    monkeypatch.setattr(staging, "load_benchbox_datagen", lambda: writer)
    directory = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench").generate_source_data().output_dir
    _assert_verified_until_edited(directory, directory / "Batch1" / "DailyMarket.txt")


def test_verify_digests_rejects_an_unrecorded_delta_append(tmp_path: Path) -> None:
    delta = pytest.importorskip("deltalake")
    directory = tmp_path / "data"
    table = _converted(directory, "delta").parent
    assert _verify(directory).exit_code == 0
    delta.write_deltalake(table, delta.DeltaTable(table).to_pyarrow_table().slice(0, 1), mode="append")
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR
    assert "Digests verified" not in result.output


def test_verify_digests_refuses_a_converted_folder_without_its_receipt(tmp_path: Path) -> None:
    directory = tmp_path / "data"
    victim = _converted(directory, "delta")
    (victim.parent / ".benchbox-delta.json").unlink()
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR, result.output


def _verify(directory: Path) -> Result:
    return CliRunner().invoke(cli, ["datagen", "--verify-digests", str(directory)])


def _assert_verified_until_edited(directory: Path, victim: Path) -> None:
    result = _verify(directory)
    assert result.exit_code == 0, result.output
    raw = victim.read_bytes()
    victim.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    result = _verify(directory)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert "Digests verified" not in result.output
