from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.amplab.benchmark import AMPLabBenchmark
from benchbox.core.clickbench.benchmark import ClickBenchBenchmark
from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.h2odb.benchmark import H2OBenchmark
from benchbox.core.joinorder_synthetic.benchmark import JoinOrderSyntheticBenchmark
from benchbox.core.runner.runner import _manifest_identity_matches, _validate_manifest_if_present
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.ssb.benchmark import SSBBenchmark
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.tpch_skew.benchmark import TPCHSkewBenchmark
from benchbox.core.tsbs_devops.benchmark import TSBSDevOpsBenchmark
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.utils import native_datagen
from benchbox.utils.datagen_backend import DatagenBackendError, resolve_datagen_backend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.datagen_version import manifest_datagen_is_current
from benchbox.utils.format_converters.base import normalize_schema_columns
from benchbox.utils.native_datagen import (
    NativeLibraryRequest,
    bind_datagen_backend,
    write_native_tables,
)

EXPECTED_PARQUET_WRITER = "benchbox-datagen-0"

wheel = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@dataclass(frozen=True)
class Case:
    benchmark: str
    create: Callable[..., Any]
    scale: float
    table: str
    sort: tuple[tuple[str, SortOrder], ...]
    library_arguments: dict[str, Any]
    delimited: str


CASES = [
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


def _expected(case: Case, directory: Path) -> pa.Table:
    generation = write_native_tables(
        NativeLibraryRequest(case.benchmark, case.scale, table_format="parquet", **case.library_arguments), directory
    )
    table = pq.read_table(generation.files[case.table].path)
    return table.sort_by(
        [(name, "descending" if order is SortOrder.DESC else "ascending") for name, order in case.sort]
    )


def _same_values(actual: pa.Table, expected: pa.Table) -> bool:
    return actual.cast(expected.schema).equals(expected)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_a_fresh_run_loads_every_part_of_a_split_table(tmp_path: Path, case: Case) -> None:
    from benchbox.platforms.base.data_loading import DataSourceResolver

    benchmark = _generate(case, tmp_path, dataclasses.replace(_layout(case), parts=2))
    source = DataSourceResolver(platform_name="duckdb").resolve(benchmark, tmp_path)
    assert source is not None
    paths = source.tables[case.table]
    files = [Path(path) for path in (paths if isinstance(paths, list) else [paths])]
    assert len(files) == 2
    entries = _manifest(tmp_path)["tables"][case.table]["formats"]["parquet"]
    assert sum(pq.read_metadata(path).num_rows for path in files) == sum(entry["row_count"] for entry in entries)
    assert {path.resolve() for path in files} == {(tmp_path / entry["path"]).resolve() for entry in entries}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_organized_native_output_matches_the_library_parquet_in_sorted_order(tmp_path: Path, case: Case) -> None:
    _generate(case, tmp_path / "organized", _layout(case))
    organized_path = tmp_path / "organized" / f"{case.table}.parquet"
    organized = pq.read_table(organized_path)
    expected = _expected(case, tmp_path / "reference")

    assert not (tmp_path / "organized" / f"{case.table}{case.delimited}").exists()
    if case.benchmark == "coffeeshop":
        import pyarrow.compute as pc

        assert organized.schema.field("order_time").type == pa.time32("ms")
        idx = expected.schema.get_field_index("order_time")
        typed_col = pc.cast(pc.strptime(expected.column(idx), format="%H:%M:%S", unit="ms"), pa.time32("ms"))
        expected = expected.set_column(
            idx,
            pa.field("order_time", pa.time32("ms"), nullable=expected.schema.field(idx).nullable),
            typed_col,
        )
    assert [str(field.type).replace("element", "item") for field in organized.schema] == [
        str(field.type).replace("element", "item") for field in expected.schema
    ]
    assert organized.column_names == expected.column_names
    assert _same_values(organized, expected)
    for field in expected.schema:
        assert organized.column(field.name).null_count == expected.column(field.name).null_count
    footer = pq.read_metadata(organized_path)
    assert (footer.metadata or {})[b"benchbox.parquet_writer"].decode() == EXPECTED_PARQUET_WRITER
    assert footer.row_group(0).num_rows == min(1000, footer.num_rows)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_organized_native_generation_is_single_pass_and_leaves_no_temp_files(
    tmp_path: Path, case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    original = native_datagen.write_native_tables

    def recording(*args: Any, **kwargs: Any) -> Any:
        calls.append({"args": args, "kwargs": kwargs})
        return original(*args, **kwargs)

    monkeypatch.setattr(native_datagen, "write_native_tables", recording)
    layout = _layout(case)
    _generate(case, tmp_path / "organized", layout)

    parquet_calls = [c for c in calls if c["args"][0].table_format == "parquet"]
    delimited_calls = [c for c in calls if c["args"][0].table_format != "parquet"]
    assert len(parquet_calls) == 1
    assert parquet_calls[0]["kwargs"]["tables"] == [case.table]
    assert parquet_calls[0]["kwargs"]["layout"] is not None
    for call in delimited_calls:
        assert case.table not in (call["kwargs"].get("tables") or [])
    assert not [path for path in (tmp_path / "organized").iterdir() if path.name.startswith(".")]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.benchmark)
def test_organization_leaves_untouched_delimited_files_byte_identical_and_parquet_is_deterministic(
    tmp_path: Path, case: Case
) -> None:
    first = tmp_path / "first"
    _generate(case, first, _layout(case))
    reference = tmp_path / "reference"
    write_native_tables(NativeLibraryRequest(case.benchmark, case.scale, **case.library_arguments), reference)

    assert not (first / f"{case.table}{case.delimited}").exists()
    for source in sorted(reference.iterdir()):
        if source.suffix == case.delimited and source.stem != case.table:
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
    assert manifest["parquet_writer"] == EXPECTED_PARQUET_WRITER
    assert manifest["parquet_data_generation_identity_hash"] != manifest["data_generation_identity_hash"]
    entry = manifest["tables"][case.table]["formats"]["parquet"][0]
    footer = pq.read_metadata(tmp_path / entry["path"])
    assert entry["row_count"] == footer.num_rows
    assert entry["metadata"]["parquet_writer"] == EXPECTED_PARQUET_WRITER
    assert entry["metadata"]["row_groups"] == footer.num_row_groups
    assert entry["metadata"]["row_group_size"] == 1000
    assert manifest_datagen_is_current(manifest, expected_backend="native", expected_table_format="parquet")

    config = BenchmarkConfig(name=case.benchmark, display_name=case.benchmark, scale_factor=case.scale)
    assert _validate_manifest_if_present(benchmark, config)[0]
    assert _manifest_identity_matches(benchmark, manifest)

    legacy_payload = layout.to_dict()
    assert "output_format" not in legacy_payload
    explicit_payload = dataclasses.replace(layout, output_format="parquet").to_dict()
    assert explicit_payload["output_format"] == "parquet"
    for payload in (legacy_payload, explicit_payload):
        replay = _bound(case.create(tmp_path, payload))
        assert _manifest_identity_matches(replay, manifest)

    if case.benchmark == "tpch_skew":
        previous = {**manifest, "data_organization": {k: v for k, v in recorded.items() if k != "declared_nullability"}}
        assert not _manifest_identity_matches(benchmark, previous)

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

    def counting(request, *args, **kwargs):
        writes.append(request.benchmark)
        return original(request, *args, **kwargs)

    monkeypatch.setattr(native_datagen, "write_native_tables", counting)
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


def test_native_accepts_data_organization_for_every_covered_benchmark() -> None:
    for benchmark in (case.benchmark for case in CASES):
        selection = resolve_datagen_backend(
            benchmark, requested="native", scale_factor=1.0, data_organization=True, extra_checker=lambda _: True
        )
        assert selection.backend == "native"


def test_vector_columns_keep_their_float_arrays_when_organized(tmp_path: Path) -> None:
    case = next(case for case in CASES if case.benchmark == "vector_search")
    _generate(case, tmp_path / "organized", _layout(case))
    organized = pq.read_table(tmp_path / "organized" / "vectors.parquet")
    reference = write_native_tables(
        NativeLibraryRequest("vector_search", 0.01, table_format="parquet", options={"dimensions": 4}),
        tmp_path / "reference",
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


@pytest.mark.parametrize(
    ("name", "output_format"),
    [
        ("clickbench", "delta"),
        ("clickbench", "iceberg"),
        ("vector_search", "delta"),
        ("vector_search", "iceberg"),
        ("coffeeshop", "iceberg"),
    ],
)
def test_organized_table_formats_hold_the_native_values_in_physical_order(
    tmp_path: Path, name: str, output_format: str
) -> None:
    pytest.importorskip("deltalake" if output_format == "delta" else "pyiceberg")
    case = next(case for case in CASES if case.benchmark == name)
    layout = _layout(case)
    layout.output_format = output_format
    benchmark = _generate(case, tmp_path / "organized", layout)
    manifest = _manifest(tmp_path / "organized")
    assert _manifest_identity_matches(benchmark, manifest)
    entry = manifest["tables"][case.table]["formats"][output_format][0]
    table_dir = tmp_path / "organized" / entry["path"]
    stored = _read_table_format(output_format, table_dir)
    expected = _expected(case, tmp_path / "reference")
    if name == "coffeeshop":
        import pyarrow.compute as pc

        idx = expected.schema.get_field_index("order_time")
        times = pc.cast(pc.strptime(expected.column(idx), format="%H:%M:%S", unit="us"), pa.time64("us"))
        expected = expected.set_column(idx, "order_time", times)
        assert stored.schema.field("order_time").type == pa.time64("us")

    (data_file,) = table_dir.glob("data-*/*.parquet")
    physical = pq.read_table(data_file)
    assert stored.num_rows == expected.num_rows == entry["row_count"]
    assert _same_values(physical, expected)
    keys = [(name, "descending" if order is SortOrder.DESC else "ascending") for name, order in case.sort]
    assert _same_values(stored.sort_by(keys), expected)
    assert pq.read_metadata(data_file).row_group(0).num_rows == min(1000, expected.num_rows)


def _organized_tpch(directory: Path, output_format: str, kind: str = "table_configs") -> TPCHBenchmark:
    column = SortColumn("l_shipdate") if kind == "table_configs" else "l_shipdate"
    layout = DataOrganizationConfig(output_format=output_format, **{kind: {"lineitem": [column]}})
    return _bound(TPCHBenchmark(scale_factor=0.01, output_dir=directory, data_organization=layout))


def _delimited(directory: Path) -> set[Path]:
    return {path for path in directory.rglob("*") if path.is_file() and ".tbl" in path.name}


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_primitives_reuse_open_tables_that_organize_no_table(tmp_path: Path, output_format: str) -> None:
    layout = DataOrganizationConfig(output_format=output_format)
    source = tmp_path / "tpch_sf001"
    runs = []
    for _ in range(2):
        benchmark = _bound(WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, data_organization=layout))
        benchmark.generate_data()
        runs.append({path: path.stat().st_mtime_ns for path in source.rglob("*") if path.is_file()})

    assert runs[0] == runs[1]
    assert not _delimited(source)
    assert output_format in _manifest(tmp_path)["tables"]["orders"]["formats"]


@pytest.mark.parametrize("kind", ["table_configs", "table_cluster_configs", "table_partition_configs"])
@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_an_organized_open_table_run_writes_every_table_without_delimited_files(
    tmp_path: Path, output_format: str, kind: str
) -> None:
    pytest.importorskip("deltalake" if output_format == "delta" else "pyiceberg")
    plain = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path / "plain")
    bind_datagen_backend(plain, "native", wheel.__version__, table_format=output_format)
    plain.generate_data()
    organized = _organized_tpch(tmp_path / "organized", output_format, kind)
    organized.generate_data()

    assert _delimited(tmp_path / "organized") == set()
    manifests = {name: _manifest(tmp_path / name)["tables"] for name in ("plain", "organized")}
    assert set(manifests["organized"]) == set(manifests["plain"])
    for table in set(manifests["plain"]) - {"lineitem"}:
        entries = {name: tables[table]["formats"][output_format][0] for name, tables in manifests.items()}
        assert entries["organized"]["row_count"] == entries["plain"]["row_count"]
        stored = {
            name: _read_table_format(output_format, tmp_path / name / entry["path"]) for name, entry in entries.items()
        }
        assert stored["organized"].equals(stored["plain"])
    assert _manifest_identity_matches(organized, _manifest(tmp_path / "organized"))


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_an_organized_dataset_with_delimited_tables_is_reused_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_format: str
) -> None:
    pytest.importorskip("deltalake" if output_format == "delta" else "pyiceberg")
    with monkeypatch.context() as patch:
        patch.setattr(native_datagen, "_written_unorganized", lambda config, table: False)
        _organized_tpch(tmp_path, output_format).generate_data()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert len(_delimited(tmp_path)) == 7

    again = _organized_tpch(tmp_path, output_format)
    assert _manifest_identity_matches(again, _manifest(tmp_path))
    again.generate_data()

    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


def _ordinary_coffeeshop(directory: Path, table_format: str) -> Any:
    benchmark = CoffeeShopBenchmark(scale_factor=0.01, output_dir=directory)
    bind_datagen_backend(benchmark, "native", wheel.__version__, table_format=table_format)
    return benchmark


def test_ordinary_iceberg_keeps_the_typed_time_and_delta_leaves_it_to_conversion(tmp_path: Path) -> None:
    pytest.importorskip("pyiceberg")
    case = next(case for case in CASES if case.benchmark == "coffeeshop")
    benchmark = _ordinary_coffeeshop(tmp_path / "iceberg", "iceberg")
    benchmark.generate_data()
    manifest = _manifest(tmp_path / "iceberg")
    assert _manifest_identity_matches(benchmark, manifest)
    entry = manifest["tables"][case.table]["formats"]["iceberg"][0]
    stored = _read_table_format("iceberg", tmp_path / "iceberg" / entry["path"])
    assert stored.schema.field("order_time").type == pa.time64("us")
    expected = _expected(case, tmp_path / "reference")
    keys = [("order_id", "ascending"), ("line_number", "ascending")]
    assert stored.sort_by(keys).column("order_time").cast(pa.string()).to_pylist() == [
        None if value is None else f"{value}.000000"
        for value in expected.sort_by(keys).column("order_time").to_pylist()
    ]

    delta = _ordinary_coffeeshop(tmp_path / "delta", "delta")
    delta.generate_data()
    assert set(_manifest(tmp_path / "delta")["tables"][case.table]["formats"]) == {"tbl"}


def test_converted_iceberg_data_is_reused_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pyiceberg")
    import pyarrow.compute as pc

    from benchbox.core.runner.conversion import FormatConversionOrchestrator
    from benchbox.utils.datagen_manifest import file_sha256
    from benchbox.utils.format_converters import ConversionOptions

    old, new = tmp_path / "converted", tmp_path / "typed"
    with monkeypatch.context() as patch:
        patch.setattr(
            native_datagen.NativeDatagenMixin,
            "native_organization_config",
            lambda self: dataclasses.replace(
                native_datagen.open_table_output(self.datagen_binding),
                converted_tables=frozenset({"order_lines"}),
            ),
        )
        benchmark = _ordinary_coffeeshop(old, "iceberg")
        benchmark.generate_data()
    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=old / MANIFEST_FILENAME,
        output_dir=old,
        target_format="iceberg",
        schemas=benchmark.get_schema(),
        options=ConversionOptions(delimiter=",", has_header=False),
    )

    def original_files() -> dict[Path, str]:
        return {path: file_sha256(path) for path in old.rglob("*") if path.is_file()}

    def times(directory: Path) -> pa.ChunkedArray:
        entry = _manifest(directory)["tables"]["order_lines"]["formats"]["iceberg"][0]
        table = _read_table_format("iceberg", directory / entry["path"])
        return table.sort_by([("order_id", "ascending"), ("line_number", "ascending")]).column("order_time")

    before = original_files()
    assert _manifest_identity_matches(_ordinary_coffeeshop(old, "iceberg"), _manifest(old))
    converted = times(old)
    assert pa.types.is_string(converted.type) or pa.types.is_large_string(converted.type)
    _ordinary_coffeeshop(new, "iceberg").generate_data()
    typed = times(new)
    assert typed.type == pa.time64("us")
    assert typed.equals(pc.strptime(converted, format="%H:%M:%S", unit="us").cast(typed.type))
    assert original_files() == before


@pytest.mark.parametrize("output_format", ["parquet", "iceberg"])
def test_generation_never_opens_the_parquet_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_format: str
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("generated Parquet was opened during generation")

    case = next(case for case in CASES if case.benchmark == "coffeeshop")
    layout = _layout(case)
    layout.output_format = output_format
    with monkeypatch.context() as patch:
        for name in ("read_table", "read_metadata", "read_schema", "ParquetFile"):
            patch.setattr(pq, name, refuse)
        _generate(case, tmp_path, layout)
    entry = _manifest(tmp_path)["tables"][case.table]["formats"][output_format][0]
    assert entry["row_count"] > 0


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
