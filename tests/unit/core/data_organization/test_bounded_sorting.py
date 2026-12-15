from __future__ import annotations

import random
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization import sorting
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


def test_organized_time_supports_hour_extraction_across_groups(tmp_path):
    import duckdb

    source = tmp_path / "source.parquet"
    pq.write_table(pa.table({"order_time": ["23:59:59", None, "00:00:00", "11:42:01"]}), source)
    writer = SortedParquetWriter(
        DataOrganizationConfig(sort_columns=[SortColumn("order_time")], row_group_size=2),
        schema_registry={"order_lines": {"columns": [{"name": "order_time", "type": "TIME"}]}},
    )
    output = writer.write_sorted_from_parquet("order_lines", source, tmp_path / "out")
    assert pq.read_schema(output).field("order_time").type == pa.time32("ms")
    with duckdb.connect() as conn:
        assert conn.execute("SELECT EXTRACT(HOUR FROM order_time) FROM read_parquet(?)", [str(output)]).fetchall() == [
            (0,),
            (11,),
            (23,),
            (None,),
        ]
    original = output.read_bytes()
    for clock in ("24:00:00", "12:00:60", "12:34:56+01:00", "7:01:02"):
        pq.write_table(pa.table({"order_time": [clock]}), source)
        with pytest.raises(ValueError, match="Invalid TIME"):
            writer.write_sorted_from_parquet("order_lines", source, tmp_path / "out")
        assert output.read_bytes() == original


def test_explicit_default_row_count_is_preserved_through_serialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sorting, "PARQUET_ROW_GROUP_BYTES", 20)
    source = _source(tmp_path, rows=10)
    for config, expected_groups in (
        (DataOrganizationConfig(sort_columns=[SortColumn("id")]), 10),
        (DataOrganizationConfig(sort_columns=[SortColumn("id")], row_group_size=122_880), 1),
    ):
        writer = SortedParquetWriter(DataOrganizationConfig.from_dict(config.to_dict()))
        output = writer.write_sorted_from_parquet("t", source, tmp_path / "out")
        assert pq.read_metadata(output).num_row_groups == expected_groups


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
    assert list((tmp_path / "out").iterdir()) == []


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
    assert list((tmp_path / "out").iterdir()) == []


def test_many_groups_do_not_bypass_the_key_memory_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "6000")
    config = DataOrganizationConfig(table_configs={"t": [SortColumn("x", SortOrder.ASC)]}, row_group_size=3)
    with pytest.raises(RuntimeError, match="safety limit"):
        SortedParquetWriter(config).write_sorted_from_parquet("t", _source(tmp_path), tmp_path / "out")


def test_fixed_width_dictionary_must_fit_even_for_single_row_groups(tmp_path, monkeypatch):
    source = tmp_path / "dictionary.parquet"
    rows = 1024
    table = pa.table(
        {"id": [0] * rows, "payload": pa.array([i.to_bytes(64, "little") for i in range(rows)], type=pa.binary(64))}
    )
    pq.write_table(table, source, use_dictionary=True, compression=None)
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "48000")
    writer = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")], row_group_size=1))
    with pytest.raises(RuntimeError, match="safety limit"):
        writer.write_sorted_from_parquet("t", source, tmp_path / "out")


def test_scalar_sort_preserves_struct_payload(tmp_path):
    source = tmp_path / "nested.parquet"
    table = pa.table({"id": [2, 1, 3], "payload": [{"label": "two", "count": 2}, None, {"label": "three", "count": 3}]})
    pq.write_table(table, source)
    writer = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")], row_group_size=1))
    output = writer.write_sorted_from_parquet("t", source, tmp_path / "out")
    assert pq.read_table(output).equals(table.sort_by("id"))


def test_nested_text_and_lists_use_element_width_not_column_size(tmp_path, monkeypatch):
    source = tmp_path / "payload.parquet"
    rows = 1000
    table = pa.table(
        {
            "id": range(rows, 0, -1),
            "payload": [{"names": [str(i), "x"], "ids": [i], "text": f"item {i}"} for i in range(rows)],
        }
    )
    pq.write_table(table, source, use_dictionary=False)
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "1000000")
    writer = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")]))
    output = writer.write_sorted_from_parquet("t", source, tmp_path / "out")
    assert pq.read_table(output).equals(table.sort_by("id"))


def test_real_default_writes_122880_row_groups(tmp_path: Path) -> None:
    rows = 245_761
    source = tmp_path / "source.parquet"
    pq.write_table(pa.table({"id": range(rows - 1, -1, -1)}), source)
    config = DataOrganizationConfig.from_dict({"sort_columns": [{"name": "id"}]})
    output = SortedParquetWriter(config).write_sorted_from_parquet("t", source, tmp_path / "out")
    metadata = pq.read_metadata(output)
    assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [122_880, 122_880, 1]
    assert pq.read_table(output).column("id").combine_chunks().equals(pa.array(range(rows)))


def test_default_layout_caps_wide_payloads_without_clamping_explicit_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sorting, "PARQUET_ROW_GROUP_BYTES", 5_000)
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "30000")
    table = pa.table({"id": list(range(99, -1, -1)), "payload": [bytes([i]) * 200 for i in range(100)]})
    source = tmp_path / "wide.parquet"
    pq.write_table(table, source, use_dictionary=False)
    default = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")]))
    explicit = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")], row_group_size=50))
    default_path = default.write_sorted_from_parquet("t", source, tmp_path / "default")
    explicit_path = explicit.write_sorted_from_parquet("t", source, tmp_path / "explicit")
    assert pq.read_metadata(default_path).row_group(0).num_rows < 50
    assert pq.read_metadata(explicit_path).row_group(0).num_rows == 50
    assert pq.read_table(default_path).equals(table.sort_by("id"))


def test_wide_vectors_bound_decoded_source_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dimensions = 65_536
    rows = 3
    payload = pa.FixedSizeListArray.from_arrays(pa.array([0.0] * (rows * dimensions), pa.float32()), dimensions)
    table = pa.table({"id": [2, 0, 1], "vector": payload})
    source = tmp_path / "wide.parquet"
    pq.write_table(table, source)
    monkeypatch.setattr(sorting, "_SOURCE_BATCH_BYTES", 524_288)

    observed = []
    original = SortedParquetWriter._positioned_batches

    def observe(*args):
        for batch in original(*args):
            observed.append(batch.nbytes)
            yield batch

    monkeypatch.setattr(SortedParquetWriter, "_positioned_batches", staticmethod(observe))
    output = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")])).write_sorted_from_parquet(
        "t", source, tmp_path / "out"
    )
    assert observed and max(observed) <= 524_288
    assert pq.read_table(output).cast(table.schema).equals(table.sort_by("id"))


def test_scatter_batch_and_group_limits_include_index_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = 16_384
    table = pa.table({"flag": [True, False] * (rows // 2)})
    source = tmp_path / "flags.parquet"
    pq.write_table(table, source)
    limit = 400_000
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", str(limit))
    batches = []
    original = SortedParquetWriter._positioned_batches

    def observe(*args):
        for batch in original(*args):
            batches.append((batch.num_rows, batch.nbytes))
            yield batch

    monkeypatch.setattr(SortedParquetWriter, "_positioned_batches", staticmethod(observe))
    config = DataOrganizationConfig(sort_columns=[SortColumn("flag")], row_group_size=1024)
    output = SortedParquetWriter(config).write_sorted_from_parquet("t", source, tmp_path / "out")
    assert sum(count for count, _ in batches) == rows
    assert max(rows * 4 + 2 * size + count * 16 for count, size in batches) <= limit
    assert pq.read_table(output).equals(table.sort_by("flag"))

    oversized = DataOrganizationConfig(sort_columns=[SortColumn("flag")], row_group_size=rows)
    with pytest.raises(RuntimeError, match="safety limit"):
        SortedParquetWriter(oversized).write_sorted_from_parquet("t", source, tmp_path / "oversized")


@pytest.mark.parametrize("method", ["z_order", "hilbert"])
def test_clustering_budget_covers_sorted_key_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    rows = 256
    source = tmp_path / "keys.parquet"
    pq.write_table(pa.table({"x": range(3000, 3000 - rows, -1), "y": range(4000, 4000 + rows)}), source)
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "19000")
    config = DataOrganizationConfig(
        sort_columns=[SortColumn("x")],
        table_cluster_configs={"t": ["x", "y"]},
        table_clustering_methods={"t": method},
        row_group_size=16,
    )
    with pytest.raises(RuntimeError, match="safety limit"):
        SortedParquetWriter(config).write_sorted_from_parquet("t", source, tmp_path / "out")


def test_scatter_reads_payload_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = []
    probes = []

    class CountingParquetFile(pq.ParquetFile):
        def __init__(self, *args, read_dictionary=None, **kwargs):
            super().__init__(*args, read_dictionary=read_dictionary, **kwargs)
            self.dictionary_columns = read_dictionary

        def iter_batches(self, batch_size=65_536, row_groups=None, columns=None, **kwargs):
            if columns is None or "label" in columns:
                scans.append(("iter_batches", row_groups, columns))
            yield from super().iter_batches(batch_size, row_groups, columns, **kwargs)

        def read(self, columns=None, **kwargs):
            if columns is None or "label" in columns:
                scans.append(("read", None, columns))
            return super().read(columns, **kwargs)

        def read_row_group(self, i, columns=None, **kwargs):
            if self.dictionary_columns == ["label"] and columns == ["label"]:
                probes.append(i)
            elif columns is None or "label" in columns:
                scans.append(("read_row_group", i, columns))
            return super().read_row_group(i, columns, **kwargs)

        def read_row_groups(self, row_groups, columns=None, **kwargs):
            if columns is None or "label" in columns:
                scans.append(("read_row_groups", row_groups, columns))
            return super().read_row_groups(row_groups, columns, **kwargs)

    source = _source(tmp_path)
    monkeypatch.setattr(sorting, "ParquetFile", CountingParquetFile)
    config = DataOrganizationConfig(sort_columns=[SortColumn("x")], row_group_size=2)
    output = SortedParquetWriter(config).write_sorted_from_parquet("t", source, tmp_path / "out")
    assert scans == [("iter_batches", None, None)]
    assert probes == list(range(pq.read_metadata(source).num_row_groups))
    assert pq.read_table(output).equals(pq.read_table(source).sort_by([("x", "ascending")]))


def test_repeated_dictionary_payload_obeys_decoded_batch_and_group_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "dictionary.parquet"
    table = pa.table({"id": list(range(63, -1, -1)), "payload": [b"x" * 1024] * 64})
    pq.write_table(table, source, use_dictionary=True)
    monkeypatch.setattr(sorting, "_SOURCE_BATCH_BYTES", 4096)
    monkeypatch.setattr(sorting, "PARQUET_ROW_GROUP_BYTES", 8192)
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "16384")
    observed = []
    original = SortedParquetWriter._positioned_batches

    def observe(*args):
        for batch in original(*args):
            observed.append(batch.column("payload").nbytes)
            yield batch

    monkeypatch.setattr(SortedParquetWriter, "_positioned_batches", staticmethod(observe))
    writer = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")]))
    output = writer.write_sorted_from_parquet("t", source, tmp_path / "out")
    assert len(observed) > 1 and max(observed) <= 4096
    with pq.ParquetFile(output) as parquet:
        assert parquet.num_row_groups > 1
        assert all(parquet.read_row_group(index).nbytes <= 8192 for index in range(parquet.num_row_groups))
        assert parquet.read().equals(table.sort_by("id"))

    explicit = SortedParquetWriter(DataOrganizationConfig(sort_columns=[SortColumn("id")], row_group_size=32))
    with pytest.raises(RuntimeError, match="safety limit"):
        explicit.write_sorted_from_parquet("t", source, tmp_path / "explicit")


@pytest.mark.parametrize("codec, extension", [("gzip", ".gz"), ("zstd", ".zst")])
def test_compressed_tbl_rejects_decoded_input_over_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codec: str, extension: str
) -> None:
    source = tmp_path / f"source.tbl{extension}"
    payload = "x" * 64
    rows = [f"{i}|{payload}|\n" for i in range(255, -1, -1)]
    with pa.CompressedOutputStream(str(source), codec) as compressed:
        compressed.write("".join(rows).encode())
    config = DataOrganizationConfig(sort_columns=[SortColumn("id")])
    schema = {"t": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "payload", "type": "VARCHAR"}]}}
    writer = SortedParquetWriter(config, schema)
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "8000")

    with pytest.raises(RuntimeError, match="safety limit"):
        writer.write_sorted_parquet("t", [source], tmp_path / "out")

    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "100000")
    output = writer.write_sorted_parquet("t", [source], tmp_path / "out")
    assert pq.read_table(output).to_pydict() == {"id": list(range(256)), "payload": [payload] * 256}


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_lake_reorder_budget_accounts_for_input_and_output_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_format: str
) -> None:
    source = tmp_path / "source.parquet"
    pq.write_table(pa.table({"id": range(999, -1, -1)}), source)
    config = DataOrganizationConfig(output_format=output_format, sort_columns=[SortColumn("id")])
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "15000")

    with pytest.raises(RuntimeError, match="safety limit"):
        SortedParquetWriter(config).write_sorted_from_parquet("t", source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(("rows", "prefix", "limit"), [(128, 8192, 100_000), (16_384, 0, 8_000_000)])
def test_prefix_probe_measures_expansion_in_bounded_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int, prefix: int, limit: int
) -> None:
    source = tmp_path / "prefix.parquet"
    rng = random.Random(42)
    table = pa.table({"label": ["a" * prefix + rng.randbytes(32).hex() for _ in range(rows)]})
    pq.write_table(table, source, use_dictionary=False, column_encoding="DELTA_BYTE_ARRAY")
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", str(limit))
    with pq.ParquetFile(source) as parquet:
        assert SortedParquetWriter._parquet_column_widths(source, parquet)["label"] == prefix + 64 + 5


@pytest.mark.parametrize("kind", ["binary", "list"])
def test_width_probe_budget_includes_length_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    source = tmp_path / "source.parquet"
    rows = 128
    payload = (
        pa.array([bytes([i % 256]) * 64 for i in range(2 * rows)])
        if kind == "binary"
        else pa.array([[i] for i in range(2 * rows)], type=pa.list_(pa.int32()))
    )
    pq.write_table(pa.table({"value": payload}), source, row_group_size=rows)
    with pq.ParquetFile(source) as parquet:
        if kind == "binary":
            groups = [parquet.metadata.row_group(i) for i in range(parquet.num_row_groups)]
            limit = max(group.column(0).total_uncompressed_size for group in groups) + 10 * rows
        else:
            limit = 14 * rows
        monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", str(limit))

        with pytest.raises(RuntimeError, match="safety limit"):
            SortedParquetWriter._parquet_column_widths(source, parquet)
