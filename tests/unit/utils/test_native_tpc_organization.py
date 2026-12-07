from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.read_primitives.generator import ReadPrimitivesDataGenerator
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _manifest_identity_matches
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.format_converters import ConversionOptions

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROWS = ["2|A|second|", "1|B|first|", "3|B||", "2|A|second|"]


def _install_input(monkeypatch, table, extra_table=None):
    writes = []

    def write_tables(benchmark, scale, output_dir, **kwargs):
        writes.append(benchmark)
        inputs = {table: ROWS}
        if extra_table is not None:
            inputs[extra_table] = ["7|"]
        stats = []
        for name, rows in inputs.items():
            path = output_dir / f"{name}.tbl"
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
            stats.append(SimpleNamespace(table=name, path=path, rows=len(rows), bytes=path.stat().st_size))
        return stats

    monkeypatch.setitem(
        sys.modules, "benchbox_datagen", SimpleNamespace(__version__="0.3.0", write_tables=write_tables)
    )
    return writes


@pytest.mark.parametrize(
    ("generator_type", "table", "key", "group"),
    [
        (TPCHDataGenerator, "region", "r_regionkey", "r_name"),
        (TPCDSDataGenerator, "reason", "r_reason_sk", "r_reason_id"),
    ],
)
def test_native_organization_preserves_rows_and_reuses_effective_layout(
    tmp_path, monkeypatch, generator_type, table, key, group
):
    untreated = "nation" if table == "region" else "income_band"
    writes = _install_input(monkeypatch, table, untreated)

    def generator_for(config):
        generator = generator_type(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
        generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
        generator.validator.table_expectations.clear()
        return generator

    def generate(config):
        paths = generator_for(config).generate()[table]
        return paths[0] if isinstance(paths, list) else paths

    manifest_path = tmp_path / "_datagen_manifest.json"
    raw = generate(None)
    assert raw.read_text(encoding="utf-8").splitlines() == ROWS

    config = DataOrganizationConfig(
        table_configs={table: [SortColumn(key, SortOrder.DESC)]},
        table_partition_configs={table: [group]},
        compression="none",
        row_group_size=2,
    )
    organized = generate(config.to_dict())
    first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    result = pq.read_table(organized)
    assert first_manifest["parquet_data_generation_identity_hash"] == first_manifest["data_generation_identity_hash"]
    assert result.column(key).to_pylist() == [2, 2, 3, 1]
    assert result.column(group).to_pylist() == ["A", "A", "B", "B"]
    assert result.column(2).to_pylist() == ["second", "second", None, "first"]
    assert pq.read_metadata(organized).num_row_groups == 2
    assert raw.read_text(encoding="utf-8").splitlines() == ROWS
    assert first_manifest["generator_backend"] == "benchbox-datagen"
    assert first_manifest["generator_backend_version"] == "0.3.0"

    config.table_clustering_methods["irrelevant"] = "hilbert"
    assert generate(config) == organized
    assert len(writes) == 2
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == first_manifest

    converted = FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path,
        tmp_path,
        "parquet",
        {untreated: {"name": untreated, "columns": [{"name": "key", "type": "INTEGER"}]}},
        ConversionOptions(validate_row_count=True),
    )
    assert pq.read_table(converted[untreated].output_files[0]).column("key").to_pylist() == [7]
    assert table not in converted
    assert pq.read_table(organized).equals(result)
    assert len(writes) == 2

    config.table_cluster_configs[table] = [key]
    benchmark = SimpleNamespace(_impl=SimpleNamespace(data_generator=generator_for(config)))
    assert not _manifest_identity_matches(benchmark, first_manifest)
    assert generate(config) == organized
    assert pq.read_table(organized).column(key).to_pylist() == [1, 2, 2, 3]
    next_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert next_manifest["data_generation_identity_hash"] != first_manifest["data_generation_identity_hash"]
    assert len(writes) == 3
    assert generate(None) == raw
    assert len(writes) == 4


def test_read_primitives_native_organization_keeps_delimited_inputs(monkeypatch, tmp_path: Path):
    wheel = pytest.importorskip("benchbox_datagen")
    monkeypatch.setenv(
        "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON",
        json.dumps(
            DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]}).to_dict()
        ),
    )
    generator = ReadPrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    generator.tpch_generator.datagen_binding = BoundDatagenBackend("native", wheel.__version__)

    result = generator.generate_data(["region"])
    parquet = pq.read_table(result["region"])
    assert parquet.column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]
    raw_rows = (tmp_path / "region.tbl").read_text(encoding="utf-8").splitlines()
    assert [int(row.split("|")[0]) for row in raw_rows] == list(range(5))


@pytest.mark.parametrize(("output_format", "dependency"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_native_organized_table_format_can_be_read_and_reused(tmp_path, monkeypatch, output_format, dependency):
    pytest.importorskip(dependency)
    if output_format == "iceberg":
        pytest.importorskip("sqlalchemy")
    writes = _install_input(monkeypatch, "region")
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format=output_format, table_configs={"region": [SortColumn("r_regionkey")]}
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    generator.validator.table_expectations.clear()
    output = generator.generate()["region"]
    if output_format == "delta":
        from deltalake import DeltaTable

        table = DeltaTable(str(output)).to_pyarrow_table()
    else:
        from pyiceberg.table import StaticTable

        from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

        metadata = resolve_iceberg_metadata_file(output)
        assert metadata is not None
        table = StaticTable.from_metadata(str(metadata)).scan().to_arrow()
    assert sorted(table.column("r_regionkey").to_pylist()) == [1, 2, 2, 3]
    assert table.column("r_comment").null_count == 1

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    entry = manifest["tables"]["region"]["formats"][output_format][0]
    assert entry["is_directory"]
    assert entry["row_count"] == 4
    assert not FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / "_datagen_manifest.json",
        tmp_path,
        output_format,
        {},
        ConversionOptions(validate_row_count=True),
    )
    assert generator.generate()["region"] == output
    assert len(writes) == 1
