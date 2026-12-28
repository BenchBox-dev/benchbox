from __future__ import annotations

import hashlib
import importlib.metadata
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox import TPCDS, TPCH
from benchbox.core.clickbench.generator import ClickBenchDataGenerator
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_manifest import file_sha256
from benchbox.utils.datagen_version import current_datagen_stamp, describe_datagen_staleness
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import (
    NativeLibraryRequest,
    bind_datagen_backend,
    load_benchbox_datagen,
    write_native_tables,
)
from tests.native_contract_stub import registry_contract_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

TPCH_ROWS = {
    **dict.fromkeys(("customer", "lineitem", "orders", "part", "partsupp", "supplier"), 1),
    "nation": 25,
    "region": 5,
}
TPCDS_ROWS = {**dict.fromkeys(TPCDS_TABLE_NAMES, 1), "item": 18_000, "store": 12}


def _fake_rows(start: int, stop: int) -> bytes:
    return "".join(f"{index}|row\n" for index in range(start, stop)).encode()


def _fake_stat(table: str, path: Path, rows: int) -> SimpleNamespace:
    parquet = path.suffix == ".parquet"
    return SimpleNamespace(
        table=table,
        path=str(path),
        rows=rows,
        bytes=path.stat().st_size,
        layout_hash=None,
        row_groups=1 if parquet else None,
        sha256=file_sha256(path) if parquet else None,
        parquet_writer="benchbox-datagen-0" if parquet else None,
    )


def _fake_suffix(compression: object) -> str:
    codec = str(compression["codec"]) if isinstance(compression, dict) else str(compression)
    return {"gzip": ".gz", "zstd": ".zst"}.get(codec, "")


def _fake_library(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[str, int],
    calls: list[dict[str, object]] | None = None,
    split: frozenset[str] = frozenset(),
) -> ModuleType:
    module = ModuleType("benchbox_datagen")
    module.__version__ = "0.1.0"
    module.output_contract_manifest = registry_contract_manifest

    def write_tables(
        benchmark,
        scale_factor,
        output_dir,
        format="parquet",
        compression=None,
        threads=None,
        parts=1,
        tables=None,
        digests=False,
    ):
        if calls is not None:
            calls.append({"benchmark": benchmark, "format": format, "compression": compression, "threads": threads})
        stats = []
        for table, count in rows.items():
            if tables is not None and table not in tables:
                continue
            if format != "parquet" and parts > 1 and table in split:
                bounds = [count * index // parts for index in range(parts + 1)]
                for part in range(parts):
                    path = Path(output_dir) / f"{table}.{format}.{part + 1}{_fake_suffix(compression)}"
                    path.write_bytes(_fake_rows(bounds[part], bounds[part + 1]))
                    stats.append(_fake_stat(table, path, bounds[part + 1] - bounds[part]))
                continue
            suffix = _fake_suffix(compression) if format != "parquet" else ""
            path = Path(output_dir) / f"{table}.{format}{suffix}"
            if format == "parquet":
                schema = pa.schema(
                    [pa.field("key", pa.int64())], metadata={b"benchbox.parquet_writer": b"benchbox-datagen-0"}
                )
                pq.write_table(pa.table({"key": list(range(count))}, schema=schema), path)
            else:
                path.write_bytes(_fake_rows(0, count))
            stats.append(_fake_stat(table, path, count))
        return stats

    module.write_tables = write_tables
    monkeypatch.setitem(sys.modules, "benchbox_datagen", module)
    return module


def test_missing_library_raises_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "benchbox_datagen", None)
    with pytest.raises(DatagenBackendError, match="benchbox-datagen.*Reinstall benchbox.*legacy"):
        load_benchbox_datagen()
    with pytest.raises(DatagenBackendError, match="benchbox-datagen"):
        write_native_tables(NativeLibraryRequest("tpch", 1.0), Path("unused"))


def test_unsupported_requests_raise_before_the_library_is_touched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCDS_ROWS, calls)
    with pytest.raises(DatagenBackendError, match="scale_factor >= 0.009"):
        write_native_tables(NativeLibraryRequest("tpcds", 0.005), tmp_path)
    with pytest.raises(DatagenBackendError, match="does not support --datagen-backend native"):
        write_native_tables(NativeLibraryRequest("joinorder", 1.0), tmp_path)
    assert calls == []


def test_a_library_row_count_the_benchmark_does_not_expect_is_refused_without_a_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_library(monkeypatch, {"hits": 5})
    generator = ClickBenchDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    bind_datagen_backend(generator, "native", "0.1.0")
    with pytest.raises(DatagenBackendError, match=r"row counts \{'hits': 5\}.*10000"):
        generator.generate_data()
    assert not (tmp_path / "_datagen_manifest.json").exists()


def test_tpcds_delimited_files_use_the_dat_extension(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_library(monkeypatch, TPCDS_ROWS)
    generation = write_native_tables(NativeLibraryRequest("tpcds", 1.0), tmp_path)
    assert generation.version == "0.1.0"
    assert {table: file.path.name for table, file in generation.files.items()} == {
        table: f"{table}.dat" for table in TPCDS_ROWS
    }
    assert generation.files["item"].rows == 18_000
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(f"{table}.dat" for table in TPCDS_ROWS)


def test_tpch_generator_records_backend_and_version_in_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCH_ROWS, calls)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, force_regenerate=True)
    bind_datagen_backend(
        SimpleNamespace(__dict__={"data_generator": generator}, data_generator=generator), "native", "0.1.0"
    )

    tables = generator.generate()

    assert calls == [{"benchmark": "tpch", "format": "tbl", "compression": None, "threads": None}]
    assert {table: Path(path).name for table, path in tables.items()} == {table: f"{table}.tbl" for table in TPCH_ROWS}
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["generator_backend_version"] == "0.1.0"
    assert "generator_binary_sha256" not in manifest
    assert manifest["row_counts_source"] == "measured"
    assert manifest["tables"]["nation"]["formats"]["tbl"][0]["row_count"] == 25


def test_tpch_generator_without_binding_never_uses_the_library(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCH_ROWS, calls)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    assert generator.uses_native_datagen is False
    bind_datagen_backend(
        SimpleNamespace(__dict__={"data_generator": generator}, data_generator=generator), "legacy", None
    )
    assert generator.uses_native_datagen is False
    assert calls == []


def test_native_binding_replaces_legacy_data_at_an_unverified_scale_and_then_reuses_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    generator = TPCHDataGenerator(scale_factor=0.02, output_dir=tmp_path, force_regenerate=True)
    rows = {name: expectation.expected_rows for name, expectation in generator.validator.table_expectations.items()}
    calls: list[dict[str, object]] = []
    library = _fake_library(monkeypatch, rows, calls)
    library.__version__ = importlib.metadata.version("benchbox-datagen")
    binder = SimpleNamespace(__dict__={"data_generator": generator}, data_generator=generator)
    bind_datagen_backend(binder, "native", library.__version__)
    generator.generate()
    manifest_path = tmp_path / "_datagen_manifest.json"
    legacy = json.loads(manifest_path.read_text(encoding="utf-8"))
    del legacy["generator_backend"], legacy["generator_backend_version"]
    legacy.update(current_datagen_stamp("tpch"))
    assert "generator_binary_sha256" in legacy
    assert describe_datagen_staleness(legacy, "tpch") is None
    assert "generated with backend 'legacy'" in describe_datagen_staleness(legacy, "tpch", expected_backend="native")
    manifest_path.write_text(json.dumps(legacy), encoding="utf-8")
    calls.clear()
    generator.force_regenerate = False

    generator.generate()

    assert len(calls) == 1
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["generator_backend"] == "benchbox-datagen"

    generator.generate()

    assert len(calls) == 1


@pytest.mark.parametrize(
    ("generator_class", "rows", "names"),
    [
        (TPCHDataGenerator, TPCH_ROWS, {table: f"{table}.tbl.zst" for table in TPCH_ROWS}),
        (TPCDSDataGenerator, TPCDS_ROWS, {table: [f"{table}.dat.zst"] for table in TPCDS_ROWS}),
    ],
)
def test_native_compression_keeps_codec_and_level_in_the_request_names_and_manifest(
    generator_class, rows, names, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, rows, calls)
    generator = generator_class(
        scale_factor=1.0, output_dir=tmp_path, compress_data=True, compression_type="zstd", compression_level=7
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")

    tables = generator.generate()

    assert [call["compression"] for call in calls] == [{"codec": "zstd", "level": 7}]
    assert {
        table: [Path(p).name for p in paths] if isinstance(paths, list) else Path(paths).name
        for table, paths in tables.items()
    } == names
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["compression"] == {"enabled": True, "type": "zstd", "level": 7}
    assert manifest["generator_backend"] == "benchbox-datagen"


def test_native_compression_uses_the_codec_default_level_and_removes_other_codec_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCH_ROWS, calls)
    for stale in ("nation.tbl", "nation.tbl.gz", "region.tbl.gz", "keep.tbl.gz"):
        (tmp_path / stale).write_text("stale")
    generator = TPCHDataGenerator(
        scale_factor=0.01, output_dir=tmp_path, compress_data=True, compression_type="zstd", force_regenerate=True
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")

    generator.generate()

    assert [call["compression"] for call in calls] == [{"codec": "zstd", "level": 3}]
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(
        ["_datagen_manifest.json", "keep.tbl.gz", *(f"{table}.tbl.zst" for table in TPCH_ROWS)]
    )


@pytest.mark.parametrize("output_format", ["parquet", "delta", "iceberg"])
def test_native_compression_applies_to_tables_outside_the_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, output_format: str
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCH_ROWS, calls)
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        compress_data=True,
        compression_type="gzip",
        data_organization={"output_format": output_format, "table_configs": {"nation": [{"name": "n_nationkey"}]}},
    )

    assert generator.native_compression() == {"codec": "gzip", "level": generator.get_compressor().level}


def test_tpcds_generator_records_backend_and_row_counts_in_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCDS_ROWS, calls)
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)

    tables = generator.generate()

    assert calls == [{"benchmark": "tpcds", "format": "tbl", "compression": None, "threads": None}]
    assert {table: [path.name for path in paths] for table, paths in tables.items()} == {
        table: [f"{table}.dat"] for table in TPCDS_ROWS
    }
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["generator_backend_version"] == "0.1.0"
    assert "generator_binary_sha256" not in manifest
    assert manifest["tables"]["item"]["formats"]["tbl"][0]["row_count"] == 18_000


def test_tpcds_native_subscale_generates_through_the_library(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCDS_ROWS, calls)
    generator = TPCDSDataGenerator(scale_factor=0.1, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    generator.generate()
    assert [call["benchmark"] for call in calls] == ["tpcds"]
    assert sorted(path.name for path in tmp_path.glob("*.dat")) == sorted(f"{table}.dat" for table in TPCDS_ROWS)


def test_bind_datagen_backend_reaches_wrapper_implementation_and_generator() -> None:
    generator = SimpleNamespace()
    implementation = SimpleNamespace(data_generator=generator)
    benchmark = SimpleNamespace(_impl=implementation)
    benchmark.__dict__["_impl"] = implementation
    bind_datagen_backend(benchmark, "native", "0.1.0")
    for target in (benchmark, implementation, generator):
        assert target.datagen_binding == BoundDatagenBackend("native", "0.1.0")


@pytest.mark.parametrize("benchmark_class", [TPCH, TPCDS])
def test_binding_either_backend_is_accepted_on_official_tpc_benchmark(benchmark_class, tmp_path):
    benchmark = benchmark_class(scale_factor=1.0, output_dir=tmp_path, official=True)
    bind_datagen_backend(benchmark, "native", "0.1.0")
    assert benchmark.datagen_binding == BoundDatagenBackend("native", "0.1.0")

    bind_datagen_backend(benchmark, "legacy", None)
    assert benchmark.datagen_binding == BoundDatagenBackend("legacy", None)


def test_native_parquet_conversion_stamps_library_writer_and_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCH_ROWS, calls)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    generator.generate()

    orchestrator = FormatConversionOrchestrator()
    manifest_path = tmp_path / "_datagen_manifest.json"
    results = orchestrator.convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", schemas={}, options=ConversionOptions(compression="zstd")
    )

    assert calls[-1] == {"benchmark": "tpch", "format": "parquet", "compression": "zstd", "threads": None}
    assert {table: result.row_count for table, result in results.items()} == TPCH_ROWS
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["parquet_writer"] == "benchbox-datagen-0"
    assert manifest["parquet_row_group_size"] == 122_880
    assert "parquet" in manifest["formats"]
    assert manifest["tables"]["nation"]["formats"]["parquet"][0]["row_count"] == 25
    assert (tmp_path / "nation.parquet").is_file()


def test_native_parquet_conversion_rejects_unsupported_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_library(monkeypatch, TPCH_ROWS)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    generator.generate()
    orchestrator = FormatConversionOrchestrator()
    manifest_path = tmp_path / "_datagen_manifest.json"
    with pytest.raises(DatagenBackendError, match="partition columns"):
        orchestrator.convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", schemas={}, options=ConversionOptions(partition_cols=["n_regionkey"])
        )
    with pytest.raises(DatagenBackendError, match="row-group size"):
        orchestrator.convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", schemas={}, options=ConversionOptions(row_group_size=1000)
        )


def test_library_is_a_range_pin_sourced_from_pypi_and_covered_by_the_registry() -> None:
    import tomllib

    from packaging.requirements import Requirement

    from benchbox.utils.datagen_contract_registry import registry_benchmarks

    root = Path(__file__).resolve().parents[3]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    (requirement,) = [
        Requirement(item) for item in project["project"]["dependencies"] if item.startswith("benchbox-datagen")
    ]
    assert {spec.operator for spec in requirement.specifier} == {">=", "<"}
    assert {"tpch", "tpcds"} <= registry_benchmarks()
    sources = project.get("tool", {}).get("uv", {}).get("sources", {})
    assert "benchbox-datagen" not in sources


def test_tpcds_native_subscales_are_registered_as_byte_identical() -> None:
    from benchbox.utils.datagen_version import is_byte_identical_source_data

    for scale in (0.01, 0.05, 0.1, 0.25, 0.5, 1.0):
        assert is_byte_identical_source_data("tpcds", backend_version="0.1.0", scale_factor=scale)
    assert not is_byte_identical_source_data("tpcds", backend_version="0.1.0", scale_factor=2.0)


def test_native_parquet_runs_need_native_written_data_while_delimited_data_is_shared() -> None:
    from benchbox.utils.datagen_version import current_datagen_stamp, manifest_datagen_is_current

    legacy = {"benchmark": "tpch", "scale_factor": 0.1, "formats": ["tbl"], **current_datagen_stamp("tpch")}
    legacy["generator_binary_sha256"] = "0" * 64
    native = {
        "benchmark": "tpch",
        "scale_factor": 0.1,
        "formats": ["tbl"],
        **current_datagen_stamp("tpch", backend="benchbox-datagen", backend_version="0.1.0"),
        **registry_output_stamp("tpch", 0.1, "0.1.0"),
    }

    def current(manifest: dict, backend: str, table_format: str) -> bool:
        return manifest_datagen_is_current(
            manifest,
            benchmark="tpch",
            expected_backend=backend,
            expected_table_format=table_format,
        )

    assert current(native, "native", "tbl") is True
    assert current(native, "native", "parquet") is True
    assert current(native, "legacy", "tbl") is True
    assert current(legacy, "native", "parquet") is False
    assert current(native, "legacy", "parquet") is False

    native_parquet = {**native, "formats": ["tbl", "parquet"], "parquet_writer": "benchbox-datagen-0"}
    native_parquet["parquet_row_group_size"] = 122_880
    assert current(native_parquet, "native", "parquet") is True
    assert current(native_parquet, "legacy", "parquet") is False


def test_parquet_writer_identity_is_read_from_file_metadata_and_required(tmp_path: Path) -> None:
    from benchbox.utils.native_datagen import read_parquet_writer

    anonymous = tmp_path / "anonymous.parquet"
    pq.write_table(pa.table({"key": [1]}), anonymous)
    with pytest.raises(DatagenBackendError, match="does not record its Parquet writer"):
        read_parquet_writer(anonymous)

    named = tmp_path / "named.parquet"
    schema = pa.schema([pa.field("key", pa.int64())], metadata={b"benchbox.parquet_writer": b"benchbox-datagen-0"})
    pq.write_table(pa.table({"key": [1]}, schema=schema), named)
    assert read_parquet_writer(named) == "benchbox-datagen-0"


def test_tpcds_native_parquet_conversion_uses_the_library_writer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, TPCDS_ROWS, calls)
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    generator.generate()
    manifest_path = tmp_path / "_datagen_manifest.json"
    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", schemas={}, options=ConversionOptions(compression="snappy")
    )
    assert calls[-1]["format"] == "parquet"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["parquet_writer"] == "benchbox-datagen-0"
    assert manifest["generator_backend"] == "benchbox-datagen"


def _native_tpch_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    _fake_library(monkeypatch, TPCH_ROWS)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    generator.generate()
    return tmp_path / "_datagen_manifest.json"


@pytest.mark.parametrize("validate_rows", [False, True])
def test_native_parquet_checks_explicit_count_when_enabled(monkeypatch, tmp_path, validate_rows):
    manifest_path = _native_tpch_dir(monkeypatch, tmp_path)
    options = ConversionOptions(validate_row_count=validate_rows, expected_row_count=0)
    orchestrator = FormatConversionOrchestrator()
    if validate_rows:
        with pytest.raises(RuntimeError, match="expected 0, found (1|5|25) in Parquet"):
            orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas={}, options=options)
        assert "parquet" not in json.loads(manifest_path.read_text(encoding="utf-8"))["formats"]
    else:
        results = orchestrator.convert_benchmark_tables(manifest_path, tmp_path, "parquet", schemas={}, options=options)
        assert {table: result.row_count for table, result in results.items()} == TPCH_ROWS


def test_native_parquet_honours_output_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    manifest_path = _native_tpch_dir(monkeypatch, tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", schemas={}, options=ConversionOptions(output_dir=target)
    )
    assert (target / "nation.parquet").is_file()
    assert not (tmp_path / "nation.parquet").exists()


@pytest.mark.parametrize(
    ("options", "fragment"),
    [
        (ConversionOptions(data_page_version="2.0"), "a data page version"),
        (ConversionOptions(merge_shards=False), "unmerged shards"),
        (ConversionOptions(metadata={"require_duckdb_writer": True}), "the DuckDB writer requirement"),
    ],
)
def test_native_parquet_rejects_options_it_cannot_honour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, options: ConversionOptions, fragment: str
) -> None:
    manifest_path = _native_tpch_dir(monkeypatch, tmp_path)
    with pytest.raises(DatagenBackendError, match=fragment):
        FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", schemas={}, options=options
        )


def test_native_parquet_refuses_data_stamped_with_other_contract_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest_path = _native_tpch_dir(monkeypatch, tmp_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest["output_contract_entries"]["freshness"]
    entries[next(iter(entries))] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(DatagenBackendError, match="the generated data is stale"):
        FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path, tmp_path, "parquet", schemas={}, options=ConversionOptions()
        )


def test_native_data_is_stale_when_its_contract_cases_differ() -> None:
    from benchbox.utils.datagen_version import current_datagen_stamp, manifest_datagen_is_current

    stamp = registry_output_stamp("tpch", 0.1, "0.1.0")
    manifest = {
        "benchmark": "tpch",
        "scale_factor": 0.1,
        "formats": ["tbl", "parquet"],
        "parquet_writer": "benchbox-datagen-0",
        "parquet_row_group_size": 122_880,
        **current_datagen_stamp("tpch", backend="benchbox-datagen", backend_version="0.1.0", output_stamp=stamp),
    }
    changed = json.loads(json.dumps(manifest))
    entries = changed["output_contract_entries"]["freshness"]
    entries[next(iter(entries))] = "0" * 64
    for candidate, expected in ((manifest, True), (changed, False)):
        assert (
            manifest_datagen_is_current(
                candidate, benchmark="tpch", expected_backend="native", expected_table_format="parquet"
            )
            is expected
        )


def test_tpcds_native_manifest_is_explicit_about_the_24_tables_and_validates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from benchbox.core.validation.engines import DataValidationEngine

    _fake_library(monkeypatch, TPCDS_ROWS)
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    generator.generate()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["excluded_tables"] == ["dbgen_version"]
    assert manifest["row_counts_source"] == "measured"
    assert manifest["table_count"] == len(TPCDS_ROWS)
    errors = DataValidationEngine().validate_generated_data(tmp_path / "_datagen_manifest.json").errors
    assert not any("dbgen_version" in error for error in errors)


def _tpcds_parts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, parallel: int | None
) -> tuple[dict[str, Path | list[Path]], list[int]]:
    from benchbox.utils import native_datagen

    _fake_library(monkeypatch, TPCDS_ROWS, None, frozenset({"item"}))
    requested: list[int] = []
    real = native_datagen.write_native_tables

    def spy(*args: object, parts: int = 1, **kwargs: object):
        requested.append(parts)
        return real(*args, parts=parts, **kwargs)

    monkeypatch.setattr(native_datagen, "write_native_tables", spy)
    options = {} if parallel is None else {"parallel": parallel}
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, force_regenerate=True, **options)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    return generator.generate(), requested


def test_tpcds_native_parallel_writes_every_part_and_lists_them_in_the_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tables, requested = _tpcds_parts(monkeypatch, tmp_path, 3)

    assert requested == [3]
    assert [path.name for path in _files(tables["item"])] == [f"item.dat.{part}" for part in (1, 2, 3)]
    assert [path.name for path in _files(tables["store"])] == ["store.dat"]
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    entries = manifest["tables"]["item"]["formats"]["tbl"]
    assert [entry["path"] for entry in entries] == [f"item.dat.{part}" for part in (1, 2, 3)]
    assert sum(entry["row_count"] for entry in entries) == TPCDS_ROWS["item"]
    assert manifest["native_parts"] == 3


@pytest.mark.parametrize("parallel", [None, 1])
def test_tpcds_native_without_parallel_keeps_single_files(
    parallel: int | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tables, requested = _tpcds_parts(monkeypatch, tmp_path, parallel)

    assert requested == [1]
    assert [path.name for path in _files(tables["item"])] == ["item.dat"]
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["tables"]["item"]["formats"]["tbl"]) == 1
    assert "native_parts" not in manifest


def test_tpcds_parity_test_scales_equal_the_verified_byte_identical_set() -> None:
    from benchbox.utils.datagen_frozen_history import VERIFIED_BYTE_IDENTICAL_BACKENDS
    from tests.native_parity_scales import TPCDS_PARITY_SCALES, TPCH_PARITY_SCALES

    latest = {
        benchmark: max(
            (pair for pair in VERIFIED_BYTE_IDENTICAL_BACKENDS if pair[0] == benchmark),
            key=lambda pair: tuple(map(int, pair[1].split("."))),
        )
        for benchmark in ("tpch", "tpcds")
    }
    assert set(TPCDS_PARITY_SCALES) == VERIFIED_BYTE_IDENTICAL_BACKENDS[latest["tpcds"]]
    assert set(TPCH_PARITY_SCALES) == VERIFIED_BYTE_IDENTICAL_BACKENDS[latest["tpch"]]


def test_ci_parity_jobs_cover_the_verified_scales() -> None:
    import yaml

    from benchbox.utils.datagen_frozen_history import VERIFIED_BYTE_IDENTICAL_BACKENDS

    root = Path(__file__).resolve().parents[3]
    jobs = yaml.safe_load((root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]

    def parity_scales(job: str, step_name: str) -> set[float]:
        (step,) = [step for step in jobs[job]["steps"] if step.get("name") == step_name]
        return {float(value) for value in step["env"]["BENCHBOX_NATIVE_PARITY_SCALES"].split(",")}

    verified = {scale for key, scales in VERIFIED_BYTE_IDENTICAL_BACKENDS.items() for scale in scales}
    per_pr = parity_scales(
        "native-datagen-parity",
        "Verify native datagen parity, SSB, TPC-H Skew and synthetic benchmark golden hashes and the query corpus replay",
    )
    assert per_pr == {scale for scale in verified if scale <= 1.0}
    pin = parity_scales(
        "native-datagen-pin-parity", "Verify the new benchbox-datagen pin at SF 0.01, 0.1, 1 and 10 with result digests"
    )
    assert 10.0 in pin and pin <= verified
    assert max(verified) in pin


def test_obt_evidence_workflow_covers_the_verified_obt_scales() -> None:
    import yaml

    from benchbox.utils.datagen_frozen_history import VERIFIED_OBT_OUTPUT_SCALES

    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github" / "workflows" / "tpcds-obt-evidence.yml").read_text(encoding="utf-8"))
    scales = {float(scale) for scale in workflow["jobs"]["oracle"]["strategy"]["matrix"]["scale"]}
    verified = {scale for scales_ in VERIFIED_OBT_OUTPUT_SCALES.values() for scale in scales_}
    assert scales
    assert scales < verified
    assert verified - scales == {10.0}


def test_ci_parity_jobs_use_the_locked_wheel_without_a_rust_toolchain() -> None:
    import yaml

    root = Path(__file__).resolve().parents[3]
    jobs = yaml.safe_load((root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    for name in ("native-datagen-parity", "native-datagen-pin-parity"):
        commands = [str(step.get("run", "")) for step in jobs[name]["steps"]]
        assert not any("rustup" in command or "cargo" in command for command in commands)
        assert any("uv sync" in command for command in commands)


def test_native_parity_trigger_covers_every_file_of_the_native_default_benchmarks() -> None:
    import re

    import yaml

    from benchbox.utils.datagen_backend import DEFAULT_DATAGEN_BACKENDS

    root = Path(__file__).resolve().parents[3]
    jobs = yaml.safe_load((root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    script = "\n".join(str(step.get("run", "")) for step in jobs["ci-paths"]["steps"])
    block = script[script.index("native_datagen_parity=false") : script.index("native-datagen-parity-needed")]
    pattern = re.compile(re.search(r"grep -qE '([^']+)'", block).group(1))
    for benchmark in DEFAULT_DATAGEN_BACKENDS:
        files = sorted((root / "benchbox" / "core" / benchmark).rglob("*.py"))
        assert files, benchmark
        missed = [
            str(path.relative_to(root)) for path in files if not pattern.search(path.relative_to(root).as_posix())
        ]
        assert missed == [], benchmark

    for name in ("order.json", "draws.jsonl", "wrapped.jsonl"):
        assert pattern.search(f"tests/fixtures/tpc_query_replay/{name}"), name
    for path in (
        "benchbox/_vendor/sqlglot.json",
        "benchbox/_vendor/__init__.py",
        "benchbox/utils/dialect_utils.py",
    ):
        assert pattern.search(path), f"{path} changes SQLGlot behaviour and must run the cross-engine step"


def _default_native_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.utils.datagen_backend.native_wheel_available", lambda *args, **kwargs: True)
    monkeypatch.setattr("benchbox.utils.datagen_backend._glibc_older_than_wheel_baseline", lambda *args: False)
    monkeypatch.delenv("BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON", raising=False)


def _derived_benchmarks(tmp_path: Path) -> dict[str, object]:
    from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark
    from benchbox.core.datavault.benchmark import DataVaultBenchmark
    from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
    from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

    return {
        "read_primitives": ReadPrimitivesBenchmark(scale_factor=1.0, output_dir=tmp_path / "read"),
        "write_primitives": WritePrimitivesBenchmark(scale_factor=1.0, output_dir=tmp_path / "write"),
        "transaction_primitives": TransactionPrimitivesBenchmark(scale_factor=1.0, output_dir=tmp_path / "txn"),
        "datavault": DataVaultBenchmark(scale_factor=1.0, output_dir=tmp_path / "vault"),
        "ai_primitives": AIPrimitivesBenchmark(scale_factor=1.0, output_dir=tmp_path / "ai"),
    }


def test_derived_defaults_keep_native_with_organization(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from benchbox.utils.datagen_backend import resolve_bound_backend

    _default_native_environment(monkeypatch)
    monkeypatch.setenv(
        "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON",
        json.dumps({"table_configs": {"lineitem": [{"name": "l_orderkey"}]}}),
    )
    for name, benchmark in _derived_benchmarks(tmp_path).items():
        assert resolve_bound_backend(benchmark).is_native, name


PART_ROWS = {
    name: expectation.expected_rows
    for name, expectation in TPCHDataGenerator(scale_factor=0.01).validator.table_expectations.items()
}
SPLIT = frozenset(PART_ROWS) - {"nation", "region"}


def _tpch_parts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    parts: int,
    calls: list[dict[str, object]] | None = None,
    **options: object,
) -> tuple[TPCHDataGenerator, dict[str, Path | list[Path]]]:
    _fake_library(monkeypatch, PART_ROWS, calls, SPLIT)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=parts, **options)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    return generator, generator.generate()


def _files(value: Path | list[Path]) -> list[Path]:
    return value if isinstance(value, list) else [value]


def _golden(rows: int) -> bytes:
    return _fake_rows(0, rows)


@pytest.mark.parametrize("parts", [1, 3])
def test_native_delimited_parts_concatenate_to_the_single_file_golden(
    parts: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, tables = _tpch_parts(monkeypatch, tmp_path, parts)

    files = _files(tables["lineitem"])
    assert [path.name for path in files] == (
        ["lineitem.tbl"] if parts == 1 else [f"lineitem.tbl.{part}" for part in range(1, parts + 1)]
    )
    joined = b"".join(path.read_bytes() for path in files)
    assert hashlib.sha256(joined).digest() == hashlib.sha256(_golden(PART_ROWS["lineitem"])).digest()
    assert tables["nation"] == tmp_path / "nation.tbl"


def test_native_manifest_lists_every_part_with_its_own_rows_and_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _tpch_parts(monkeypatch, tmp_path, 3)

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    entries = manifest["tables"]["lineitem"]["formats"]["tbl"]
    assert [entry["path"] for entry in entries] == [f"lineitem.tbl.{part}" for part in (1, 2, 3)]
    assert sum(entry["row_count"] for entry in entries) == PART_ROWS["lineitem"]
    assert [entry["size_bytes"] for entry in entries] == [
        (tmp_path / entry["path"]).stat().st_size for entry in entries
    ]
    assert len(manifest["tables"]["nation"]["formats"]["tbl"]) == 1
    assert manifest["native_parts"] == 3
    assert manifest["parallel"] == 3


def test_native_parts_keep_compression_suffix_after_the_part_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, tables = _tpch_parts(monkeypatch, tmp_path, 2, compress_data=True, compression_type="zstd")

    assert [path.name for path in _files(tables["lineitem"])] == ["lineitem.tbl.1.zst", "lineitem.tbl.2.zst"]
    assert tables["nation"] == tmp_path / "nation.tbl.zst"


def test_native_table_subset_splits_only_the_requested_tables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_library(monkeypatch, {"lineitem": 10, "orders": 5}, None, frozenset({"lineitem", "orders"}))

    generation = write_native_tables(NativeLibraryRequest("tpch", 0.01), tmp_path, tables=["lineitem"], parts=2)

    assert list(generation.files) == ["lineitem"]
    assert generation.files["lineitem"].rows == 10
    assert generation.files["lineitem"].size_bytes == sum(p.stat().st_size for p in tmp_path.iterdir())


def test_tpcds_parts_use_the_dat_extension(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_library(monkeypatch, {"item": 10}, None, frozenset({"item"}))

    generation = write_native_tables(NativeLibraryRequest("tpcds", 1.0), tmp_path, parts=2)

    assert [part.path.name for part in generation.files["item"].parts] == ["item.dat.1", "item.dat.2"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["item.dat.1", "item.dat.2"]


def test_changing_the_part_count_regenerates_instead_of_reusing_the_old_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _tpch_parts(monkeypatch, tmp_path, 1)
    assert (tmp_path / "lineitem.tbl").exists()

    _tpch_parts(monkeypatch, tmp_path, 3)
    assert not (tmp_path / "lineitem.tbl").exists()
    assert sorted(p.name for p in tmp_path.glob("lineitem*")) == [f"lineitem.tbl.{part}" for part in (1, 2, 3)]

    _tpch_parts(monkeypatch, tmp_path, 2)
    assert sorted(p.name for p in tmp_path.glob("lineitem*")) == ["lineitem.tbl.1", "lineitem.tbl.2"]

    _tpch_parts(monkeypatch, tmp_path, 1)
    assert sorted(p.name for p in tmp_path.glob("lineitem*")) == ["lineitem.tbl"]
    assert "native_parts" not in json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))


def test_matching_part_count_reuses_existing_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    generator, first = _tpch_parts(monkeypatch, tmp_path, 3, calls)

    again = generator.generate()

    assert len(calls) == 1
    assert again["lineitem"] == first["lineitem"]


@pytest.mark.parametrize("shards", [[1, 3], [1, 1, 2]])
def test_missing_or_duplicate_library_parts_are_refused(
    shards: list[int], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _fake_library(monkeypatch, {})

    def write_tables(benchmark, scale_factor, output_dir, **_):
        stats = []
        for shard in shards:
            path = Path(output_dir) / f"lineitem.tbl.{shard}"
            path.write_bytes(_fake_rows(1, 2))
            stats.append(_fake_stat("lineitem", path, 1))
        return stats

    module.write_tables = write_tables

    with pytest.raises(DatagenBackendError, match="lineitem"):
        write_native_tables(NativeLibraryRequest("tpch", 0.01), tmp_path, parts=3)


def test_data_organization_keeps_a_single_delimited_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=4)
    generator._data_organization_config = object()

    assert generator.native_parts() == 1


def test_a_missing_part_of_cached_native_data_forces_regeneration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    generator, _ = _tpch_parts(monkeypatch, tmp_path, 3, calls)
    (tmp_path / "lineitem.tbl.2").unlink()

    tables = generator.generate()

    assert len(calls) == 2
    assert all(path.exists() for path in _files(tables["lineitem"]))


def test_manifest_part_entries_resolve_to_every_part_for_loaders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    generator, tables = _tpch_parts(monkeypatch, tmp_path, 3)
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))

    assert generator._paths_from_manifest(tmp_path, manifest) == tables


def test_a_requested_table_the_library_does_not_return_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = {table: count for table, count in TPCH_ROWS.items() if table != "orders"}
    _fake_library(monkeypatch, rows)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")

    with pytest.raises(DatagenBackendError, match="orders"):
        generator.generate()
