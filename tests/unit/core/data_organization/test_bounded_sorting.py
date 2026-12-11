from __future__ import annotations

import random
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.data_organization.sorting import SortedParquetWriter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _source(tmp_path: Path, rows: int = 300) -> Path:
    generator = random.Random(7)
    table = pa.table(
        {
            "id": pa.array(range(rows), pa.int64()),
            "bucket": pa.array([generator.randrange(5) for _ in range(rows)], pa.int64()),
            "x": pa.array([generator.randrange(16) for _ in range(rows)], pa.int64()),
            "y": pa.array([generator.randrange(16) for _ in range(rows)], pa.int64()),
            "label": pa.array([None if i % 11 == 0 else f"v{i % 7}" for i in range(rows)], pa.string()),
        }
    )
    path = tmp_path / "source.parquet"
    pq.write_table(table, path, row_group_size=40)
    return path


def _expected(writer: SortedParquetWriter, source: Path, table: str, directory: Path) -> bytes:
    config = writer.config
    arrow = writer._reorder_table(
        pq.read_table(source),
        config.get_sort_columns_for_table(table),
        config.get_partition_columns_for_table(table),
        config.get_cluster_columns_for_table(table),
        config.get_clustering_method_for_table(table),
    )
    return writer._write_parquet_table(table, arrow, directory).read_bytes()


@pytest.mark.parametrize(
    "layout",
    [
        {"table_configs": {"t": [SortColumn("bucket", SortOrder.DESC), SortColumn("label", SortOrder.ASC)]}},
        {"table_configs": {"t": [SortColumn("x", SortOrder.ASC)]}, "table_partition_configs": {"t": ["bucket"]}},
        {"table_configs": {"t": [SortColumn("bucket", SortOrder.ASC)]}, "table_cluster_configs": {"t": ["x", "y"]}},
        {
            "table_configs": {"t": [SortColumn("bucket", SortOrder.ASC)]},
            "table_cluster_configs": {"t": ["x", "y"]},
            "table_clustering_methods": {"t": "hilbert"},
        },
    ],
    ids=["sort", "partition", "z_order", "hilbert"],
)
def test_output_equals_whole_table_reordering_across_many_scatter_spans(tmp_path: Path, layout: dict) -> None:
    config = DataOrganizationConfig(compression="none", row_group_size=3, **layout)
    writer = SortedParquetWriter(config)
    source = _source(tmp_path)
    output = writer.write_sorted_from_parquet("t", source, tmp_path / "bounded")
    assert pq.ParquetFile(output).metadata.num_row_groups == 100
    assert output.read_bytes() == _expected(writer, source, "t", tmp_path / "whole")
    assert [path.name for path in output.parent.iterdir()] == ["t.parquet"]


def test_scratch_files_are_removed_when_reordering_fails(tmp_path: Path) -> None:
    config = DataOrganizationConfig(
        table_configs={"t": [SortColumn("bucket", SortOrder.ASC)]},
        table_cluster_configs={"t": ["label", "x"]},
        compression="none",
        row_group_size=3,
    )
    writer = SortedParquetWriter(config)
    with pytest.raises(TypeError):
        writer.write_sorted_from_parquet("t", _source(tmp_path), tmp_path / "out")
    assert not [path for path in (tmp_path / "out").iterdir() if path.name != "t.parquet"]


def test_scratch_files_are_removed_when_interrupted_mid_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = DataOrganizationConfig(
        table_configs={"t": [SortColumn("x", SortOrder.ASC)]}, compression="none", row_group_size=3
    )
    writer = SortedParquetWriter(config)

    def interrupt(path: Path) -> pa.Table:
        raise KeyboardInterrupt

    monkeypatch.setattr(writer, "_read_group", interrupt)
    with pytest.raises(KeyboardInterrupt):
        writer.write_sorted_from_parquet("t", _source(tmp_path), tmp_path / "out")
    assert not [path for path in (tmp_path / "out").iterdir() if path.name != "t.parquet"]


def test_a_single_row_group_layout_keeps_the_in_memory_size_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "1")
    config = DataOrganizationConfig(table_configs={"t": [SortColumn("x", SortOrder.ASC)]}, compression="none")
    with pytest.raises(RuntimeError, match="safety limit"):
        SortedParquetWriter(config).write_sorted_from_parquet("t", _source(tmp_path), tmp_path / "out")
    config.row_group_size = 3
    assert SortedParquetWriter(config).write_sorted_from_parquet("t", _source(tmp_path), tmp_path / "out").exists()
