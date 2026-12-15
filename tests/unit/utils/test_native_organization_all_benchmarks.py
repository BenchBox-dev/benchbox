from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox import TPCDS, TPCH
from benchbox.core.amplab.benchmark import AMPLabBenchmark
from benchbox.core.clickbench.benchmark import ClickBenchBenchmark
from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.h2odb.benchmark import H2OBenchmark
from benchbox.core.joinorder_synthetic.benchmark import JoinOrderSyntheticBenchmark
from benchbox.core.runner.runner import _manifest_identity_matches, _validate_manifest_if_present
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.ssb.benchmark import SSBBenchmark
from benchbox.core.tpch_skew.benchmark import TPCHSkewBenchmark
from benchbox.core.tsbs_devops.benchmark import TSBSDevOpsBenchmark
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.utils import native_datagen
from benchbox.utils.datagen_backend import DatagenBackendError, resolve_datagen_backend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.datagen_version import manifest_datagen_is_current
from benchbox.utils.format_converters.base import normalize_schema_columns
from benchbox.utils.native_datagen import (
    ORGANIZED_PARQUET_WRITER,
    bind_datagen_backend,
    write_native_tables,
)

wheel = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_aggregate_state_resolves_relocated_native_organized_lineitem(tmp_path):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
    from benchbox.utils.scale_factor import format_scale_factor

    output_dir = tmp_path / "write-primitives"
    relocated = output_dir.parent / "datagen" / f"tpch_{format_scale_factor(0.01)}"
    tpch = TPCH(
        scale_factor=0.01,
        output_dir=relocated,
        data_organization=DataOrganizationConfig(table_configs={"lineitem": [SortColumn("l_orderkey")]}),
    )
    bind_datagen_backend(tpch, "native", str(wheel.__version__))
    tpch.generate_data()
    assert not (relocated / "lineitem.tbl").exists()

    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=output_dir)
    path = benchmark._resolve_aggregate_source_path("lineitem", None, output_dir, None)
    assert path == relocated / "lineitem.parquet"
    assert pq.read_metadata(path).num_rows > 0


@dataclass(frozen=True)
class Case:
    benchmark: str
    create: Callable[..., Any]
    scale: float
    table: str
    sort: tuple[tuple[str, SortOrder], ...]
    library_arguments: dict[str, Any]
    delimited: str
    retains_organized_delimited: bool = True


CASES = [
    Case(
        "tpch",
        lambda directory, layout: TPCH(scale_factor=0.01, output_dir=directory, data_organization=layout),
        0.01,
        "orders",
        (("o_orderstatus", SortOrder.DESC), ("o_orderkey", SortOrder.ASC)),
        {},
        ".tbl",
        retains_organized_delimited=False,
    ),
    Case(
        "tpcds",
        lambda directory, layout: TPCDS(scale_factor=0.01, output_dir=directory, data_organization=layout),
        0.01,
        "store_sales",
        (("ss_sold_date_sk", SortOrder.DESC), ("ss_item_sk", SortOrder.ASC)),
        {},
        ".dat",
        retains_organized_delimited=False,
    ),
    Case(
        "ssb",
        lambda directory, layout: SSBBenchmark(scale_factor=0.01, output_dir=directory, data_organization=layout),
        0.01,
        "customer",
        (("c_region", SortOrder.DESC), ("c_custkey", SortOrder.ASC)),
        {},
        ".tbl",
    ),
    Case(
        "tpch_skew",
        lambda directory, layout: TPCHSkewBenchmark(scale_factor=0.01, output_dir=directory, data_organization=layout),
        0.01,
        "orders",
        (("o_orderstatus", SortOrder.DESC), ("o_orderkey", SortOrder.ASC)),
        {},
        ".tbl",
    ),
    Case(
        "h2odb",
        lambda directory, layout: H2OBenchmark(scale_factor=0.001, output_dir=directory, data_organization=layout),
        0.001,
        "trips",
        (("passenger_count", SortOrder.DESC), ("pickup_datetime", SortOrder.ASC)),
        {},
        ".tbl",
    ),
    Case(
        "vector_search",
        lambda directory, layout: VectorSearchBenchmark(
            scale_factor=0.01, output_dir=directory, dimensions=4, data_organization=layout
        ),
        0.01,
        "vectors",
        (("category", SortOrder.DESC), ("id", SortOrder.ASC)),
        {"options": {"dimensions": 4}},
        ".csv",
    ),
    Case(
        "coffeeshop",
        lambda directory, layout: CoffeeShopBenchmark(
            scale_factor=0.01, output_dir=directory, data_organization=layout
        ),
        0.01,
        "order_lines",
        (("region", SortOrder.DESC), ("order_time", SortOrder.ASC), ("order_id", SortOrder.ASC)),
        {},
        ".csv",
    ),
    Case(
        "clickbench",
        lambda directory, layout: ClickBenchBenchmark(
            scale_factor=0.001, output_dir=directory, data_organization=layout
        ),
        0.001,
        "hits",
        (("CounterID", SortOrder.DESC), ("WatchID", SortOrder.ASC)),
        {},
        ".csv",
    ),
    Case(
        "joinorder_synthetic",
        lambda directory, layout: JoinOrderSyntheticBenchmark(
            scale_factor=0.01, output_dir=directory, data_organization=layout
        ),
        0.01,
        "title",
        (("production_year", SortOrder.DESC), ("id", SortOrder.ASC)),
        {},
        ".csv",
    ),
    Case(
        "amplab",
        lambda directory, layout: AMPLabBenchmark(scale_factor=0.01, output_dir=directory, data_organization=layout),
        0.01,
        "uservisits",
        (("searchWord", SortOrder.DESC), ("sourceIP", SortOrder.ASC)),
        {},
        ".tbl",
    ),
    Case(
        "tsbs_devops",
        lambda directory, layout: TSBSDevOpsBenchmark(
            scale_factor=0.01, output_dir=directory, seed=7, data_organization=layout
        ),
        0.01,
        "cpu",
        (("usage_user", SortOrder.DESC), ("hostname", SortOrder.ASC)),
        {"seed": 7},
        ".csv",
    ),
]


def _layout(case: Case, *, descending: bool = True) -> DataOrganizationConfig:
    columns = [SortColumn(name, order if descending else SortOrder.ASC) for name, order in case.sort]
    return DataOrganizationConfig(table_configs={case.table: columns}, compression="none", row_group_size=1000)


def _bound(benchmark: Any) -> Any:
    bind_datagen_backend(benchmark, "native", wheel.__version__)
    return benchmark


def _generate(case: Case, directory: Path, layout: DataOrganizationConfig | None) -> Any:
    benchmark = _bound(case.create(directory, layout))
    benchmark.generate_data()
    return benchmark


def _manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _expected_types(case: Case, table: pa.Table) -> pa.Table:
    if case.benchmark != "coffeeshop":
        return table
    index = table.schema.get_field_index("order_time")
    values = [time.fromisoformat(text) for text in table.column(index).to_pylist()]
    return table.set_column(index, "order_time", pa.array(values, type=pa.time32("ms")))


def _expected(case: Case, directory: Path) -> pa.Table:
    generation = write_native_tables(
        case.benchmark, case.scale, directory, table_format="parquet", **case.library_arguments
    )
    table = _expected_types(case, pq.read_table(generation.files[case.table].path))
    return table.sort_by(
        [(name, "descending" if order is SortOrder.DESC else "ascending") for name, order in case.sort]
    )


def _same_values(actual: pa.Table, expected: pa.Table) -> bool:
    return actual.cast(expected.schema).equals(expected)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_organized_native_output_matches_the_library_parquet_in_sorted_order(tmp_path: Path, case: Case) -> None:
    _generate(case, tmp_path / "organized", _layout(case))
    organized = pq.read_table(tmp_path / "organized" / f"{case.table}.parquet")
    expected = _expected(case, tmp_path / "reference")

    assert [str(field.type).replace("element", "item") for field in organized.schema] == [
        str(field.type).replace("element", "item") for field in expected.schema
    ]
    assert organized.column_names == expected.column_names
    if case.benchmark == "tpch_skew":
        assert all(not field.nullable for field in organized.schema)
    assert _same_values(organized, expected)
    for field in expected.schema:
        assert organized.column(field.name).null_count == expected.column(field.name).null_count
    footer = pq.read_metadata(tmp_path / "organized" / f"{case.table}.parquet")
    assert (footer.metadata or {})[b"benchbox.parquet_writer"].decode() == ORGANIZED_PARQUET_WRITER
    assert footer.row_group(0).num_rows == min(1000, footer.num_rows)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_bounded_organization_is_byte_identical_to_sorting_the_whole_table(
    tmp_path: Path, case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.data_organization.sorting import SortedParquetWriter

    registries: list[dict[str, Any]] = []
    bounded = SortedParquetWriter.write_sorted_from_parquet

    def record(self: SortedParquetWriter, *args: Any, **kwargs: Any) -> Path:
        registries.append(self.schema_registry)
        return bounded(self, *args, **kwargs)

    monkeypatch.setattr(SortedParquetWriter, "write_sorted_from_parquet", record)
    layout = _layout(case)
    _generate(case, tmp_path / "organized", layout)
    reference = write_native_tables(
        case.benchmark, case.scale, tmp_path / "library", table_format="parquet", **case.library_arguments
    )
    writer = SortedParquetWriter(layout)
    declared = (
        {
            column["name"]: column.get("nullable", True)
            for column in normalize_schema_columns(registries[0].get(case.table))
        }
        if registries[0]
        else {}
    )
    source = _expected_types(case, pq.read_table(reference.files[case.table].path))
    schema = pa.schema([pa.field(f.name, f.type, nullable=declared.get(f.name, f.nullable)) for f in source.schema])
    sort = [SortColumn(name, order) for name, order in case.sort]
    expected = writer._reorder_table(source.cast(schema), sort, [], [], "z_order")
    writer._write_parquet_table(case.table, expected, tmp_path / "whole")
    name = f"{case.table}.parquet"
    assert (tmp_path / "organized" / name).read_bytes() == (tmp_path / "whole" / name).read_bytes()
    assert not [path for path in (tmp_path / "organized").iterdir() if path.name.startswith(".")]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_organization_preserves_unreplaced_delimited_bytes_and_parquet_is_deterministic(
    tmp_path: Path, case: Case
) -> None:
    first = tmp_path / "first"
    _generate(case, first, _layout(case))
    reference = tmp_path / "reference"
    write_native_tables(case.benchmark, case.scale, reference, **case.library_arguments)

    for source in sorted(reference.iterdir()):
        if source.suffix == case.delimited:
            if source.stem == case.table and not case.retains_organized_delimited:
                assert not (first / source.name).exists()
            else:
                assert (first / source.name).read_bytes() == source.read_bytes()

    second = tmp_path / "second"
    _generate(case, second, _layout(case))
    name = f"{case.table}.parquet"
    assert (first / name).read_bytes() == (second / name).read_bytes()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_manifest_records_the_layout_and_the_run_reuses_it_only_for_the_same_layout(tmp_path: Path, case: Case) -> None:
    layout = _layout(case)
    benchmark = _generate(case, tmp_path, layout)
    manifest = _manifest(tmp_path)

    recorded = manifest["data_organization"]
    assert list(recorded["tables"]) == [case.table]
    assert recorded["tables"][case.table]["sort"] == [column.to_dict() for column in layout.table_configs[case.table]]
    assert recorded["format"] == "parquet"
    assert recorded["row_group_size"] == 1000
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["generator_backend_version"] == wheel.__version__
    assert manifest["parquet_writer"] == ORGANIZED_PARQUET_WRITER
    assert manifest["parquet_data_generation_identity_hash"] != manifest["data_generation_identity_hash"]
    entry = manifest["tables"][case.table]["formats"]["parquet"][0]
    footer = pq.read_metadata(tmp_path / entry["path"])
    assert entry["row_count"] == footer.num_rows
    assert entry["metadata"]["parquet_writer"] == ORGANIZED_PARQUET_WRITER
    assert entry["metadata"]["row_groups"] == footer.num_row_groups
    assert entry["metadata"]["row_group_size"] == max(
        footer.row_group(index).num_rows for index in range(footer.num_row_groups)
    )
    assert manifest_datagen_is_current(manifest, expected_backend="native", expected_table_format="parquet")

    config = BenchmarkConfig(name=case.benchmark, display_name=case.benchmark, scale_factor=case.scale)
    assert _validate_manifest_if_present(benchmark, config)[0]
    assert _manifest_identity_matches(benchmark, manifest)
    if case.benchmark == "coffeeshop":
        old_layout = dict(recorded)
        del old_layout["order_time_type"]
        assert not _manifest_identity_matches(benchmark, {**manifest, "data_organization": old_layout})

    other = _bound(case.create(tmp_path, _layout(case, descending=False)))
    assert not _manifest_identity_matches(other, manifest)
    assert not _validate_manifest_if_present(other, config)[0]
    plain = _bound(case.create(tmp_path, None))
    assert not _manifest_identity_matches(plain, manifest)
    assert not _validate_manifest_if_present(plain, config)[0]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_an_unorganized_native_run_records_no_layout_and_is_not_reused_as_organized(tmp_path: Path, case: Case) -> None:
    plain = _generate(case, tmp_path, None)
    manifest = _manifest(tmp_path)
    assert "data_organization" not in manifest
    assert not list(tmp_path.glob("*.parquet"))
    assert _manifest_identity_matches(plain, manifest)
    organized = _bound(case.create(tmp_path, _layout(case)))
    assert not _manifest_identity_matches(organized, manifest)


def test_skew_and_tsbs_regeneration_is_skipped_for_the_same_layout(tmp_path: Path, monkeypatch) -> None:
    writes: list[str] = []
    original = native_datagen.write_native_tables

    def counting(benchmark, *args, **kwargs):
        writes.append(benchmark)
        return original(benchmark, *args, **kwargs)

    monkeypatch.setattr(native_datagen, "write_native_tables", counting)
    monkeypatch.setattr("benchbox.core.tpch_skew.generator.write_native_tables", counting)
    for case in (case for case in CASES if case.benchmark in {"tpch_skew", "tsbs_devops"}):
        directory = tmp_path / case.benchmark
        first = _generate(case, directory, _layout(case)).tables
        manifest_bytes = (directory / MANIFEST_FILENAME).read_bytes()
        count = len(writes)
        rerun = _bound(case.create(directory, _layout(case)))
        rerun.generate_data()
        assert len(writes) == count
        assert (directory / MANIFEST_FILENAME).read_bytes() == manifest_bytes
        assert first[case.table] == directory / f"{case.table}.parquet"
        assert rerun.tables[case.table] == first[case.table]


def test_native_accepts_data_organization_for_every_covered_benchmark_and_tpcdi_still_refuses() -> None:
    for benchmark in (case.benchmark for case in CASES):
        selection = resolve_datagen_backend(
            benchmark, requested="native", scale_factor=1.0, data_organization=True, extra_checker=lambda _: True
        )
        assert selection.backend == "native"
    with pytest.raises(DatagenBackendError, match="does not support data organization for tpcdi"):
        resolve_datagen_backend(
            "tpcdi", requested="native", scale_factor=5, data_organization=True, extra_checker=lambda _: True
        )


def test_vector_columns_keep_their_float_arrays_when_organized(tmp_path: Path) -> None:
    case = next(case for case in CASES if case.benchmark == "vector_search")
    _generate(case, tmp_path / "organized", _layout(case))
    organized = pq.read_table(tmp_path / "organized" / "vectors.parquet")
    reference = write_native_tables(
        "vector_search", 0.01, tmp_path / "reference", table_format="parquet", options={"dimensions": 4}
    )

    assert organized.schema.field("embedding").type == pa.list_(pa.field("item", pa.float32()), 4)
    expected = pq.read_table(reference.files["vectors"].path)
    assert _same_values(organized.sort_by("id"), expected.sort_by("id"))


def _read_table_format(output_format: str, path: Path) -> pa.Table:
    if output_format == "delta":
        from deltalake import DeltaTable

        return DeltaTable(str(path)).to_pyarrow_table()
    from pyiceberg.table import StaticTable

    from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

    metadata = resolve_iceberg_metadata_file(path)
    assert metadata is not None
    return StaticTable.from_metadata(str(metadata)).scan().to_arrow()


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
@pytest.mark.parametrize("name", ["clickbench", "vector_search"])
def test_organized_table_formats_hold_the_native_values(tmp_path: Path, name: str, output_format: str) -> None:
    pytest.importorskip("deltalake" if output_format == "delta" else "pyiceberg")
    if output_format == "iceberg":
        pytest.importorskip("sqlalchemy")
    case = next(case for case in CASES if case.benchmark == name)
    layout = _layout(case)
    layout.output_format = output_format
    _generate(case, tmp_path / "organized", layout)
    entry = _manifest(tmp_path / "organized")["tables"][case.table]["formats"][output_format][0]
    stored = _read_table_format(output_format, tmp_path / "organized" / entry["path"])
    expected = _expected(case, tmp_path / "reference")

    keys = [(name, "descending" if order is SortOrder.DESC else "ascending") for name, order in case.sort]
    assert stored.num_rows == expected.num_rows == entry["row_count"]
    assert _same_values(stored.sort_by(keys), expected)


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_table_formats_keep_strings_a_delimited_round_trip_would_alter(tmp_path: Path, output_format: str) -> None:
    pytest.importorskip("deltalake" if output_format == "delta" else "pyiceberg")
    if output_format == "iceberg":
        pytest.importorskip("sqlalchemy")
    from benchbox.core.data_organization.sorting import SortedParquetWriter

    table = pa.table(
        {
            "key": pa.array([3, 1, 2, 4], pa.int64()),
            "text": pa.array(["a|b", 'say "hi"', "two\nlines", ""], pa.string()),
            "missing": pa.array([None, "x", None, "y"], pa.string()),
            "amount": pa.array([Decimal("0.10"), Decimal("12.50"), None, Decimal("0.00")], pa.decimal128(8, 2)),
            "vector": pa.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0], [7.0, 8.0]], pa.list_(pa.float32(), 2)),
        }
    )
    writer = SortedParquetWriter(DataOrganizationConfig(output_format=output_format, compression="none"))

    output = (
        writer._write_delta_table("t", table, tmp_path)
        if output_format == "delta"
        else writer._write_iceberg_table("t", table, tmp_path)
    )
    stored = _read_table_format(output_format, output).sort_by("key")

    assert stored.column("text").to_pylist() == ['say "hi"', "two\nlines", "a|b", ""]
    assert stored.column("missing").to_pylist() == ["x", None, None, "y"]
    assert stored.column("amount").to_pylist() == [Decimal("12.50"), None, Decimal("0.10"), Decimal("0.00")]
    assert stored.column("vector").to_pylist() == [[3.0, 4.0], [5.0, 6.0], [1.0, 2.0], [7.0, 8.0]]


def test_parquet_identity_of_organized_data_depends_on_the_generator_options(tmp_path: Path) -> None:
    from benchbox.core.manifest import ManifestV2, load_manifest
    from benchbox.core.runner.conversion import FormatConversionOrchestrator
    from benchbox.utils.format_converters import ConversionOptions

    case = next(case for case in CASES if case.benchmark == "vector_search")
    _generate(case, tmp_path, _layout(case))
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert isinstance(manifest, ManifestV2)
    assert manifest.extra_fields["native_options"] == {"dimensions": 4}

    def stamped(dimensions: int) -> str:
        manifest.extra_fields["native_options"] = {"dimensions": dimensions}
        FormatConversionOrchestrator()._stamp_parquet_provenance(manifest, {}, ConversionOptions())
        return manifest.extra_fields["parquet_data_generation_identity_hash"]

    assert stamped(4) != stamped(8)


def test_reading_no_organization_does_not_load_the_data_organization_package(monkeypatch) -> None:
    import sys

    from benchbox.core.native_organization import pop_data_organization_config
    from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

    monkeypatch.delenv(DATA_ORGANIZATION_ENV, raising=False)
    for name in ("benchbox.core.data_organization", "benchbox.core.data_organization.config"):
        monkeypatch.setitem(sys.modules, name, None)
    kwargs = {"scale_factor": 1}

    assert pop_data_organization_config(kwargs, __name__) is None
    assert kwargs == {"scale_factor": 1}
