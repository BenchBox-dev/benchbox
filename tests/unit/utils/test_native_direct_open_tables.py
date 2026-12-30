from __future__ import annotations

import json
import os
import shutil
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.data_organization.config import parse_file_layout
from benchbox.core.nyctaxi.downloader import _TripDataDownloader
from benchbox.core.results.integrity_validator import CheckStatus, ResultIntegrityValidator
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _attach_datagen_version, _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, SUPERSEDED_TABLES_FILENAME
from benchbox.utils.datagen_version import resolve_manifest_datagen_hash
from benchbox.utils.format_converters import ConversionOptions, DeltaConverter, IcebergConverter
from tests.fixtures.result_dict_fixtures import make_benchmark_results

wheel = pytest.importorskip("benchbox_datagen")
deltalake = pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        not hasattr(wheel.FileStat, "sha256"), reason="requires benchbox-datagen with per-file SHA-256 digests"
    ),
]


def _config(name: str, table_format: str | None = None, codec: str = "snappy") -> BenchmarkConfig:
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=0.01,
        options={
            "datagen_backend": "native",
            "datagen_backend_version": wheel.__version__,
            **({"table_format": table_format, "table_format_compression": codec} if table_format else {}),
        },
    )


def _partitioned(config: BenchmarkConfig, layout: str) -> BenchmarkConfig:
    organization = {"output_format": "parquet", **parse_file_layout(layout)}
    config.options.setdefault("benchmark_options", {})["data_organization"] = organization
    return config


def _benchmark(config: BenchmarkConfig, directory: Path) -> Any:
    return get_benchmark_instance(config, benchmark_class=get_core_benchmark_class(config.name), output_dir=directory)


def _generate(config: BenchmarkConfig, directory: Path) -> tuple[bool, bool]:
    return _ensure_data_generated(_benchmark(config, directory), config)


def _convert(name: str, directory: Path, target: str) -> None:
    FormatConversionOrchestrator().convert_benchmark_tables(
        directory / MANIFEST_FILENAME,
        directory,
        target,
        _benchmark(_config(name), directory).get_schema(),
        ConversionOptions(compression="snappy"),
    )


def _manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _read(path: Path, table_format: str) -> pa.Table:
    if table_format == "delta":
        return deltalake.DeltaTable(str(path)).to_pyarrow_table()
    from benchbox.utils.iceberg_layout import open_static_iceberg_table, resolve_iceberg_metadata_file

    return open_static_iceberg_table(resolve_iceberg_metadata_file(path)).scan().to_arrow()


def _ordered_by_id(table: pa.Table) -> pa.Table:
    return table.sort_by(table.column_names[0])


def _tables(directory: Path, table_format: str) -> dict[str, pa.Table]:
    return {
        table: _read(directory / data["formats"][table_format][0]["path"], table_format)
        for table, data in _manifest(directory)["tables"].items()
    }


def _ordered(table: pa.Table) -> pa.Table:
    keys = [(field.name, "ascending") for field in table.schema if not pa.types.is_nested(field.type)]
    return table.sort_by(keys).combine_chunks()


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("name", ["tpch", "tpcds"])
def test_converting_a_parquet_only_dataset_equals_converting_the_delimited_one(
    tmp_path: Path, name: str, table_format: str
) -> None:
    results = {}
    for source, requested in (("delimited", None), ("parquet", "parquet")):
        directory = tmp_path / source
        _generate(_config(name, requested), directory)
        converted = CliRunner().invoke(
            cli,
            ["convert", "--input", str(directory), "--output", str(directory), "--format", table_format]
            + ["--benchmark", name],
        )
        assert converted.exit_code == 0, converted.output
        results[source] = _tables(directory, table_format)
    assert results["parquet"].keys() == results["delimited"].keys()
    for table, expected in results["delimited"].items():
        actual = results["parquet"][table]
        assert actual.schema.names == expected.schema.names
        assert actual.schema.types == expected.schema.types, table
        assert _ordered(actual).equals(_ordered(expected)), table
    assert not _generate(_config(name, "parquet"), tmp_path / "parquet")[0]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("name", ["tpch", "tpcds", "ssb", "h2odb", "vector_search"])
def test_a_direct_open_table_request_writes_only_the_tables_and_matches_the_converted_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, table_format: str
) -> None:
    converted = tmp_path / "converted"
    _generate(_config(name, "parquet" if name == "vector_search" else None), converted)
    _convert(name, converted, table_format)
    expected = _tables(converted, table_format)
    direct = tmp_path / "direct"

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the direct route wrote intermediate files")

    from benchbox.utils import native_datagen

    class DirectWriter:
        def __getattr__(self, name: str) -> Any:
            return getattr(wheel, name)

        write_tables = staticmethod(refuse)

    monkeypatch.setattr(native_datagen, "load_benchbox_datagen", DirectWriter)
    assert _generate(_config(name, table_format), direct)[0]

    manifest = _manifest(direct)
    assert manifest["formats"] == [table_format]
    table_directories = [direct / data["formats"][table_format][0]["path"] for data in manifest["tables"].values()]
    ownership = direct / SUPERSEDED_TABLES_FILENAME
    recorded = json.loads(ownership.read_bytes())
    assert set(recorded) == {directory.relative_to(direct).as_posix() for directory in table_directories}
    for directory in table_directories:
        members = recorded[directory.relative_to(direct).as_posix()]["files"]
        assert set(members) == {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()}
    for path in direct.rglob("*"):
        if path.is_file() and path not in (direct / MANIFEST_FILENAME, ownership):
            assert any(path.is_relative_to(directory) for directory in table_directories), path
    actual = _tables(direct, table_format)
    assert actual.keys() == expected.keys()
    for table, rows in expected.items():
        assert actual[table].column_names == rows.column_names
        assert _ordered(actual[table].cast(rows.schema)).equals(_ordered(rows)), table

    stamps = {path: path.stat().st_mtime_ns for path in direct.rglob("*") if path.is_file()}
    assert _generate(_config(name, table_format), direct) == (False, True)
    _convert(name, direct, table_format)
    assert {path: path.stat().st_mtime_ns for path in direct.rglob("*") if path.is_file()} == stamps


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_data_cached_by_the_converting_route_is_regenerated_once_and_keeps_user_files(
    tmp_path: Path, table_format: str
) -> None:
    _generate(_config("tpch"), tmp_path)
    _convert("tpch", tmp_path, table_format)
    mine = tmp_path / "mine.tbl"
    mine.write_text("keep")

    assert _generate(_config("tpch", table_format), tmp_path)[0]

    assert mine.read_text(encoding="utf-8") == "keep"
    assert [path.name for path in tmp_path.rglob("*.tbl")] == [mine.name]
    assert not (tmp_path / "lineitem").exists()
    assert not _generate(_config("tpch", table_format), tmp_path)[0]

    assert _generate(_config("tpch", "parquet"), tmp_path)[0]
    assert (tmp_path / "lineitem.parquet").is_file()
    assert mine.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_damaged_direct_table_is_repaired_without_rewriting_the_others(tmp_path: Path, table_format: str) -> None:
    config = _config("ssb", table_format)
    _generate(config, tmp_path)
    paths = {
        table: tmp_path / data["formats"][table_format][0]["path"]
        for table, data in _manifest(tmp_path)["tables"].items()
    }
    damaged = next(paths["customer"].rglob("*.parquet"))
    damaged.write_bytes(b"damaged")
    healthy = {path: path.stat().st_mtime_ns for path in paths["supplier"].rglob("*") if path.is_file()}

    assert _generate(config, tmp_path)[0]

    repaired = tmp_path / _manifest(tmp_path)["tables"]["customer"]["formats"][table_format][0]["path"]
    assert _read(repaired, table_format).num_rows == 300
    assert {path: path.stat().st_mtime_ns for path in healthy} == healthy
    assert not _generate(config, tmp_path)[0]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_only_delta_converts_the_coffeeshop_time_column(tmp_path: Path, table_format: str) -> None:
    config = _config("coffeeshop", table_format)
    _generate(config, tmp_path)
    converted = [path.name.split(".")[0] for path in tmp_path.glob("*.csv*")]
    assert converted == (["order_lines"] if table_format == "delta" else [])
    _convert("coffeeshop", tmp_path, table_format)
    time_type = _tables(tmp_path, table_format)["order_lines"].schema.field("order_time").type
    if table_format == "delta":
        assert time_type in (pa.string(), pa.large_string())
    else:
        assert time_type == pa.time64("us")
    assert not _generate(config, tmp_path)[0]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_parquet_vector_column_stays_a_list_when_converted(tmp_path: Path, table_format: str) -> None:
    _generate(_config("vector_search", "parquet"), tmp_path)
    expected = pq.read_table(tmp_path / "vectors.parquet")

    _convert("vector_search", tmp_path, table_format)

    converted = _tables(tmp_path, table_format)["vectors"]
    assert _ordered_by_id(converted).column(1).to_pylist() == _ordered_by_id(expected).column(1).to_pylist()


def test_parquet_sources_are_read_in_small_batches(tmp_path: Path) -> None:
    path = tmp_path / "numbers.parquet"
    pq.write_table(pa.table({"n": range(20_000)}), path)

    batches = list(DeltaConverter().iter_record_batches([path], {"columns": [{"name": "n", "type": "BIGINT"}]}))

    assert sum(batch.num_rows for batch in batches) == 20_000
    assert max(batch.num_rows for batch in batches) <= 4096


@pytest.mark.parametrize("name", ["tpch", "tpcds", "tpch_skew", "vector_search"])
def test_a_direct_dataset_keeps_the_data_identity_of_the_plain_one(tmp_path: Path, name: str) -> None:
    _generate(_config(name), tmp_path / "plain")
    _generate(_config(name, "delta"), tmp_path / "direct")
    plain, direct = _manifest(tmp_path / "plain"), _manifest(tmp_path / "direct")

    assert direct.get("data_generation_identity_hash") == plain.get("data_generation_identity_hash")
    assert resolve_manifest_datagen_hash(direct, table_format="delta") == resolve_manifest_datagen_hash(plain)
    assert not _generate(_config(name, "delta"), tmp_path / "direct")[0]


def test_flightdata_reuses_only_the_requested_format_and_codec(tmp_path: Path) -> None:
    requests = [("delta",), ("iceberg",), ("parquet",), (), ("delta",), ("delta", "zstd"), ()]
    for request_ in requests:
        config = _config("flightdata", *request_)

        assert _generate(config, tmp_path)[0], request_

        manifest = _manifest(tmp_path)
        assert manifest["formats"] == [request_[0] if request_ else "tbl"]
        if "zstd" in request_:
            assert manifest["data_organization"]["compression"] == "zstd"
        assert not _generate(config, tmp_path)[0], request_


def test_flightdata_reuses_only_the_requested_layout(tmp_path: Path) -> None:
    for layout in ("partition=flights.month", None, "partition=flights.month", "partition=flights.year", None):
        config = _config("flightdata", "parquet")
        config = _partitioned(config, layout) if layout else config

        assert _generate(config, tmp_path)[0], layout
        assert ("data_organization" in _manifest(tmp_path)) is bool(layout)
        assert not _generate(config, tmp_path)[0], layout


def test_nyctaxi_accepts_only_synthetic_data_of_the_requested_format_codec_and_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(*args: Any) -> Any:
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
    requests = [(), ("parquet",), ("parquet", "zstd"), ("delta",), ("delta", "zstd"), ("iceberg",)]
    requests.append(("parquet", "partition=trips.vendor_id"))
    benchmarks = {}
    for request_ in requests:
        config = _config("nyctaxi", *(value for value in request_ if "=" not in value))
        config.options["benchmark_options"] = {"allow_synthetic_fallback": True}
        config = _partitioned(config, request_[-1]) if request_ and "=" in request_[-1] else config
        benchmarks[request_] = _benchmark(config, tmp_path / "-".join(("data", *request_)))
        benchmarks[request_].generate_data()

    for cached in requests:
        manifest = _manifest(benchmarks[cached].output_dir)
        accepted = [name for name, item in benchmarks.items() if item.manifest_matches_datagen_identity(manifest)]
        assert accepted == [cached]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_vector_result_from_a_direct_table_has_a_valid_identity(tmp_path: Path, table_format: str) -> None:
    config = _config("vector_search", table_format)
    benchmark = _benchmark(config, tmp_path)
    _ensure_data_generated(benchmark, config)
    result = make_benchmark_results(
        benchmark_id="vector_search", benchmark_name="Vector Search", platform="DuckDB", scale_factor=0.01
    )

    result = _attach_datagen_version(result, benchmark, config=config)

    report = ResultIntegrityValidator().validate(build_result_payload(result))
    assert not [
        check for check in report.checks if check.name == "vector_dimensions" and check.status == CheckStatus.FAIL
    ]


def _generations(directory: Path) -> set[Path]:
    return {path for path in directory.glob("organized/*/*/*") if not path.name.startswith(".benchbox-writer-")}


def _current(directory: Path, table_format: str) -> set[Path]:
    return {directory / data["formats"][table_format][0]["path"] for data in _manifest(directory)["tables"].values()}


def test_replaced_direct_tables_are_removed(tmp_path: Path) -> None:
    for table_format, codec in [("delta", "snappy"), ("iceberg", "snappy"), ("delta", "zstd")]:
        _generate(_config("ssb", table_format, codec), tmp_path)
        assert _generations(tmp_path) == _current(tmp_path, table_format)
    _generate(_config("ssb"), tmp_path)
    assert not _generations(tmp_path)


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("repaired", [False, True])
def test_a_replaced_direct_table_holding_a_users_file_is_kept(
    tmp_path: Path, table_format: str, repaired: bool
) -> None:
    _generate(_config("ssb", table_format), tmp_path)
    paths = {path.name: path for path in _current(tmp_path, table_format)}
    metadata = paths["customer"] / ("_delta_log" if table_format == "delta" else "metadata")
    if repaired:
        notes = [next(paths["customer"].glob("data-*")) / "notes.txt"]
    else:
        notes = [paths["customer"] / "notes.txt", metadata / "notes.txt"]
    for note in notes:
        note.write_text("mine", encoding="utf-8")
    if repaired:
        next(paths["customer"].rglob("*.parquet")).write_bytes(b"damaged")
        _generate(_config("ssb", table_format), tmp_path)

    _generate(_config("ssb"), tmp_path)

    assert [note.read_text(encoding="utf-8") for note in notes] == ["mine"] * len(notes)
    assert _generations(tmp_path) == {paths["customer"]}


def test_a_run_killed_before_the_removal_leaves_it_to_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _generate(_config("ssb", "delta"), tmp_path)
    from benchbox.utils import organized_publication

    remove = organized_publication.remove_superseded_tables

    def killed(output_dir: Path) -> None:
        if (output_dir / MANIFEST_FILENAME).is_file() and _manifest(output_dir)["formats"] == ["iceberg"]:
            raise KeyboardInterrupt
        remove(output_dir)

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "remove_superseded_tables", killed)
        with pytest.raises(KeyboardInterrupt):
            _generate(_config("ssb", "iceberg"), tmp_path)
    assert len(_generations(tmp_path)) == 10

    assert not _generate(_config("ssb", "iceberg"), tmp_path)[0]

    assert _generations(tmp_path) == _current(tmp_path, "iceberg")


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_direct_table_folders_follow_the_umask(tmp_path: Path) -> None:
    previous = os.umask(0o022)
    try:
        _generate(_config("ssb", "delta"), tmp_path)
    finally:
        os.umask(previous)
    for table in _current(tmp_path, "delta"):
        assert table.parent.stat().st_mode & 0o777 == 0o755


def test_converting_a_direct_dataset_names_the_request_that_regenerates_it(tmp_path: Path) -> None:
    _generate(_config("ssb", "delta"), tmp_path)

    with pytest.raises(DatagenBackendError, match="--table-format parquet"):
        _convert("ssb", tmp_path, "parquet")


def test_a_legacy_run_over_a_direct_dataset_leaves_the_folder_usable(tmp_path: Path) -> None:
    _generate(_config("ssb", "delta"), tmp_path)
    legacy = _config("ssb")
    legacy.options = {"datagen_backend": "legacy"}

    assert _generate(legacy, tmp_path)[0]
    assert _generate(_config("ssb"), tmp_path)[0]
    assert _generate(_config("ssb", "delta"), tmp_path)[0]


@pytest.mark.parametrize(
    "record", ["not json", '{"organized/delta/gone/customer": 1}', '{"organized/delta/gone/customer": {}}', "[1]"]
)
def test_an_unusable_cleanup_record_is_kept_without_removing_anything(tmp_path: Path, record: str) -> None:
    _generate(_config("ssb", "delta"), tmp_path)
    tables = _generations(tmp_path)
    path = tmp_path / SUPERSEDED_TABLES_FILENAME
    path.write_text(record, encoding="utf-8")

    assert not _generate(_config("ssb", "delta"), tmp_path)[0]

    assert path.read_text(encoding="utf-8") == record
    assert _generations(tmp_path) == tables


def test_live_benchmark_keeps_previous_generation_until_it_exits(tmp_path: Path) -> None:
    config = _config("ssb", "delta")
    reader = _benchmark(config, tmp_path)
    _ensure_data_generated(reader, config)
    old = _current(tmp_path, "delta")

    replacement = _config("ssb", "iceberg")
    _generate(replacement, tmp_path)
    assert _generations(tmp_path) == old | _current(tmp_path, "iceberg")
    assert _read(next(path for path in old if path.name == "customer"), "delta").num_rows == 300

    del reader
    _generate(replacement, tmp_path)
    assert _generations(tmp_path) == _current(tmp_path, "iceberg")


@pytest.mark.parametrize("target", ["delta", "parquet"])
def test_format_switch_keeps_converted_iceberg_until_the_reader_exits(tmp_path: Path, target: str) -> None:
    from benchbox.core.runner.runner import _populate_tables_from_manifest

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, "iceberg")
    reader = _benchmark(config, tmp_path)
    assert _populate_tables_from_manifest(reader, _manifest(tmp_path), table_format="iceberg")
    customer = tmp_path / "customer"
    paths = set(customer.rglob("*.parquet"))
    assert paths

    replacement = _config("ssb", target)
    if target == "parquet":
        _partitioned(replacement, "parts=2")
    _generate(replacement, tmp_path)
    assert _read(customer, "iceberg").num_rows == 300
    del reader
    _generate(replacement, tmp_path)
    assert not any(path.exists() for path in paths)


@pytest.mark.parametrize(("previous", "target"), [("iceberg", "delta"), ("delta", "iceberg")])
def test_shared_converted_table_validates_before_and_after_cleanup(
    tmp_path: Path, previous: str, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.runner.runner import _validate_manifest_entry
    from benchbox.utils import organized_publication as publication
    from benchbox.utils.data_validation import BenchmarkDataValidator
    from benchbox.utils.organized_publication import (
        hold_generations,
        owned_table_paths,
        remove_replaced_files,
        remove_superseded_tables,
    )

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, previous)
    manifest = _manifest(tmp_path)
    reader = _benchmark(config, tmp_path)
    hold_generations(reader, tmp_path, manifest, previous)
    paths = owned_table_paths(tmp_path, manifest)["customer"]
    retired = {name for name in paths if name.startswith("customer/")}
    remove_replaced_files(tmp_path, "customer", retired, [])
    if os.name == "nt":
        with pytest.raises(DatagenBackendError, match="while in use"):
            _convert("ssb", tmp_path, target)
        assert _read(tmp_path / "customer", previous).num_rows == 300
        reader._generation_leases.close()
    _convert("ssb", tmp_path, target)
    current = _manifest(tmp_path)
    del current["tables"]["customer"]["formats"][previous]
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(current), encoding="utf-8")
    folder = tmp_path / "customer"

    def check_target() -> None:
        entry = _manifest(tmp_path)["tables"]["customer"]["formats"][target][0]
        assert _validate_manifest_entry(entry, tmp_path, "customer")
        assert BenchmarkDataValidator._validate_manifest_entries([entry], "customer", tmp_path)[0]
        assert _read(folder, target).num_rows == 300

    if os.name != "nt":
        remove_superseded_tables(tmp_path)
        assert retired and all((tmp_path / name).is_file() for name in retired)
        assert _read(folder, previous).num_rows == 300
    check_target()
    del reader

    def interrupt(journal: Path) -> None:
        assert not journal.with_name("member").exists()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_finish_move", interrupt)
        with pytest.raises(KeyboardInterrupt):
            remove_superseded_tables(tmp_path)
    remove_superseded_tables(tmp_path)
    assert not publication._interrupted(folder)
    assert not any((tmp_path / name).exists() for name in retired)
    check_target()
    next(folder.rglob("*.parquet")).unlink()
    entry = _manifest(tmp_path)["tables"]["customer"]["formats"][target][0]
    assert not _validate_manifest_entry(entry, tmp_path, "customer")
    assert not BenchmarkDataValidator._validate_manifest_entries([entry], "customer", tmp_path)[0]


@pytest.mark.parametrize("separate_root", [False, True])
@pytest.mark.parametrize("colon", [False, True])
def test_external_reader_protects_an_older_generation_before_cleanup(
    tmp_path: Path, separate_root: bool, colon: bool
) -> None:
    if colon and os.name == "nt":
        pytest.skip("requires POSIX directory names")
    alias = tmp_path / "local:"
    tmp_path = tmp_path / "dataset"
    config = _config("ssb", "delta")
    original = _benchmark(config, tmp_path)
    _ensure_data_generated(original, config)
    old = _current(tmp_path, "delta")
    _generate(_config("ssb", "iceberg"), tmp_path)
    del original

    config.options["table_mode"] = "external"
    reader = _benchmark(config, tmp_path / "caller" if separate_root else tmp_path)
    if colon:
        alias.symlink_to(tmp_path, target_is_directory=True)
    reader.tables = {folder.name: f"{alias}//{folder.relative_to(tmp_path)}" if colon else folder for folder in old}
    assert _ensure_data_generated(reader, config) == (False, False)
    _generate(_config("ssb", "iceberg"), tmp_path)
    assert _read(Path(reader.tables["customer"]), "delta").num_rows == 300
    del reader
    _generate(_config("ssb", "iceberg"), tmp_path)
    assert not old & _generations(tmp_path)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(("source", "target"), [("iceberg", "delta"), ("delta", "iceberg")])
def test_external_reader_keeps_its_snapshot_without_a_local_manifest(
    tmp_path: Path, nested: bool, source: str, target: str
) -> None:
    from benchbox.core.runner import runner

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, source)
    external = _config("ssb", source)
    external.options["table_mode"] = "external"
    reader = _benchmark(external, tmp_path / "external")
    folder = tmp_path / "customer"
    reader.tables = {"customer": next(folder.rglob("*.parquet")) if nested else folder}
    runner._run_data_generation_phase(
        reader, external, runner.LifecyclePhases(generate=True), runner.ValidationOptions(), None, None, []
    )
    _generate(_config("ssb", target), tmp_path)
    assert _read(folder, source).num_rows == 300
    assert not _generate(_config("ssb", target), tmp_path)[0]
    del reader
    runner.remove_superseded_tables(tmp_path)
    assert not folder.exists()


@pytest.mark.parametrize("empty", [[], {"formats": {}}, {"formats": {"delta": []}}])
def test_empty_manifest_inventory_preserves_recorded_generations(tmp_path: Path, empty: Any) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "organized/delta/run/customer"
    folder.mkdir(parents=True)
    member = folder / "data.parquet"
    member.write_bytes(b"original")
    publication.record_generation(tmp_path, folder, [member.name])
    record = tmp_path / SUPERSEDED_TABLES_FILENAME
    previous = record.read_bytes()
    path = tmp_path / MANIFEST_FILENAME
    path.write_text(json.dumps({"tables": {"customer": empty}}), encoding="utf-8")
    publication.remove_superseded_tables(tmp_path)
    assert member.read_bytes() == b"original"
    assert record.read_bytes() == previous


@pytest.mark.parametrize("spelling", ["relative", "absolute", "windows", "ancestor", "member", "case", "case-member"])
def test_cleanup_protects_equivalent_listed_paths(tmp_path: Path, spelling: str) -> None:
    from benchbox.utils.organized_publication import record_generation, remove_superseded_tables

    folder = tmp_path / "organized" / "delta" / "generation" / "orders"
    folder.mkdir(parents=True)
    member = folder / "data.parquet"
    member.write_bytes(b"live")
    record_generation(tmp_path, folder, [member.name])
    relative = folder.relative_to(tmp_path).as_posix()
    if spelling.startswith("case") and not (tmp_path / relative.upper()).is_dir():
        pytest.skip("requires a case-insensitive filesystem")
    path = {
        "relative": f"./{relative}",
        "absolute": str(folder),
        "windows": relative.replace("/", "\\"),
        "ancestor": str(folder.parent),
        "member": str(member),
        "case": relative.upper(),
        "case-member": f"{relative}/{member.name}".upper(),
    }[spelling]
    manifest = {"tables": {"orders": [{"path": path}]}}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    remove_superseded_tables(tmp_path)
    assert member.read_bytes() == b"live"


def test_retirement_never_overwrites_an_unexpected_quarantine_member(tmp_path: Path) -> None:
    from benchbox.utils import organized_publication as publication

    directory = tmp_path / "orders"
    directory.mkdir()
    original = directory / "part.parquet"
    original.write_bytes(b"original")

    def collide(member: Path) -> None:
        quarantine = next(member.parent.glob(".benchbox-retiring-*"))
        (quarantine / "member").write_bytes(b"foreign")

    with pytest.raises(DatagenBackendError):
        publication.remove_replaced_files(tmp_path, "orders", ["orders/part.parquet"], [], before_unlink=collide)
    assert original.read_bytes() == b"original"
    assert next(directory.glob(".benchbox-retiring-*/member")).read_bytes() == b"foreign"


def test_retirement_never_restores_over_a_replacement(tmp_path: Path) -> None:
    from benchbox.utils.organized_publication import _move_exclusive

    old, replacement = tmp_path / "private", tmp_path / "replacement"
    old.mkdir()
    replacement.mkdir()
    (old / "staged").write_bytes(b"old")
    assert not _move_exclusive(old, replacement)
    assert not list(replacement.iterdir())
    assert (old / "staged").read_bytes() == b"old"


@pytest.mark.parametrize("replacement", ["file", "link"])
def test_cleanup_preserves_a_replacement_during_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    from benchbox.utils.organized_publication import record_generation, remove_superseded_tables

    folder = tmp_path / "organized" / "delta" / "generation" / "orders"
    data = folder / "data"
    data.mkdir(parents=True)
    member = data / "part.parquet"
    member.write_bytes(b"old")
    record_generation(tmp_path, folder, ["data/part.parquet"])
    manifest = {"tables": {"orders": [{"path": "new.tbl"}]}}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    from benchbox.utils import organized_publication

    isolate = organized_publication._isolate_generation

    def replace_before_move(source: Path, target: Path) -> None:
        if source == folder:
            if replacement == "link":
                outside = tmp_path / "outside"
                data.rename(outside)
                data.symlink_to(outside, target_is_directory=True)
            else:
                member.write_bytes(b"mine")
        isolate(source, target)

    monkeypatch.setattr(organized_publication, "_isolate_generation", replace_before_move)
    remove_superseded_tables(tmp_path)
    if replacement == "link":
        assert (tmp_path / "outside" / member.name).read_bytes() == b"old"
    else:
        assert member.read_bytes() == b"mine"


def test_a_missing_unused_format_does_not_prevent_a_live_reader(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _populate_tables_from_manifest

    config = _config("ssb", "delta")
    _generate(config, tmp_path)
    manifest = _manifest(tmp_path)
    old = _current(tmp_path, "delta")
    manifest["tables"]["customer"]["formats"]["iceberg"] = [
        {"path": "organized/iceberg/absent/customer", "is_directory": True}
    ]
    manifest["format_preference"] = ["iceberg", "delta"]
    reader = _benchmark(config, tmp_path)
    with pytest.raises(DatagenBackendError, match="Table folder changed"):
        _populate_tables_from_manifest(reader, manifest, table_format="iceberg")

    assert _populate_tables_from_manifest(reader, manifest, table_format="delta")
    _generate(_config("ssb", "iceberg"), tmp_path)
    assert old <= _generations(tmp_path)
    assert _read(next(path for path in old if path.name == "customer"), "delta").num_rows == 300


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_direct_table_reuse_validates_without_writing(tmp_path: Path, table_format: str) -> None:
    from benchbox.core.runner.runner import _run_format_conversion

    config = _config("ssb", table_format)
    _generate(config, tmp_path)
    benchmark = _benchmark(config, tmp_path)
    path = tmp_path / MANIFEST_FILENAME
    original = path.read_bytes()
    assert _run_format_conversion(benchmark, config) == {}
    assert path.read_bytes() == original
    manifest = json.loads(original)
    entries = manifest["tables"]["customer"]["formats"][table_format]
    entries[0]["row_count"] += 1
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError) as mismatch:
        _run_format_conversion(benchmark, config)
    assert "row count mismatch" in str(mismatch.value.__cause__)
    entries.append(entries[0])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError) as duplicate:
        _run_format_conversion(benchmark, config)
    assert "more than once" in str(duplicate.value.__cause__)
    manifest["data_organization"]["version"] = 0
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError) as layout:
        _run_format_conversion(benchmark, config)
    assert "predates typed layouts" in str(layout.value.__cause__)


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_legacy_table_lists_reach_conversion(tmp_path: Path, table_format: str) -> None:
    from benchbox.core.runner.runner import _run_format_conversion

    _generate(_config("ssb"), tmp_path)
    config = _config("ssb", table_format)
    manifest = _manifest(tmp_path)
    tables = {name: table["formats"]["tbl"] for name, table in manifest["tables"].items()}
    legacy = {"benchmark": "ssb", "scale_factor": 0.01, "tables": tables}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(legacy), encoding="utf-8")
    assert _run_format_conversion(_benchmark(config, tmp_path), config)
    upgraded = _manifest(tmp_path)
    assert upgraded["version"] == 2
    assert _read(tmp_path / "customer", table_format).num_rows == 300


def test_read_only_reader_protects_a_generation_when_writes_resume(tmp_path: Path) -> None:
    from benchbox.core.runner import runner
    from benchbox.utils.organized_publication import remove_superseded_tables

    root = tmp_path / "shared"
    config = _config("ssb", "delta")
    _generate(config, root)
    old = _current(root, "delta")
    readers = []
    lock = root.with_name(".shared.parts.lock")
    lock.chmod(0o444)
    root.chmod(0o555)
    try:
        for _ in range(2):
            readers.append(_benchmark(config, root))
            runner._run_data_generation_phase(
                readers[-1], config, runner.LifecyclePhases(generate=True), runner.ValidationOptions(), None, None, []
            )
    finally:
        root.chmod(0o755)
        lock.chmod(0o644)

    _generate(_config("ssb", "iceberg"), root)
    assert old <= _generations(root)
    readers.pop()
    remove_superseded_tables(root)
    assert old <= _generations(root)
    readers.clear()
    remove_superseded_tables(root)
    assert not old & _generations(root)


@pytest.mark.parametrize("alias", ["link", "parent"])
def test_generation_through_a_dataset_alias_uses_the_actual_table_directory(tmp_path: Path, alias: str) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    if alias == "link":
        output = tmp_path / "link"
        output.symlink_to(root, target_is_directory=True)
    else:
        child = tmp_path / "child"
        child.mkdir()
        output = child / ".." / root.name
    _generate(_config("ssb", "delta"), output)
    assert _current(root, "delta") == _generations(root)
    customer = next(folder for folder in _current(root, "delta") if folder.name == "customer")
    assert _read(customer, "delta").num_rows == 300


def test_cleanup_refuses_null_stamp_before_moving_any_member(tmp_path: Path) -> None:
    from benchbox.utils.organized_publication import record_generation, remove_superseded_tables

    folder = tmp_path / "organized" / "delta" / "generation" / "orders"
    member = folder / "data" / "part.parquet"
    member.parent.mkdir(parents=True)
    member.write_bytes(b"untouched")
    record_generation(tmp_path, folder, ["data/part.parquet"])
    receipt = tmp_path / SUPERSEDED_TABLES_FILENAME
    records = json.loads(receipt.read_bytes())
    records[folder.relative_to(tmp_path).as_posix()]["files"]["data"] = None
    receipt.write_text(json.dumps(records), encoding="utf-8")
    manifest = {"tables": {"orders": [{"path": "new.tbl"}]}}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    remove_superseded_tables(tmp_path)
    assert member.read_bytes() == b"untouched"
    assert not list(tmp_path.glob(".benchbox-retiring-*"))


def test_append_outside_conversion_invalidates_the_delta_snapshot(tmp_path: Path) -> None:
    from deltalake import write_deltalake

    from benchbox.core.runner.runner import _validate_manifest_entry
    from benchbox.utils.data_validation import BenchmarkDataValidator

    _generate(_config("ssb"), tmp_path)
    _convert("ssb", tmp_path, "delta")
    entry = _manifest(tmp_path)["tables"]["customer"]["formats"]["delta"][0]
    folder = tmp_path / entry["path"]
    assert _validate_manifest_entry(entry, tmp_path, "customer")
    write_deltalake(folder, _read(folder, "delta").slice(0, 1), mode="append")
    assert _read(folder, "delta").num_rows == 301
    assert not _validate_manifest_entry(entry, tmp_path, "customer")
    assert not BenchmarkDataValidator._validate_manifest_entries([entry], "customer", tmp_path)[0]


@pytest.mark.parametrize("item", ["data", "metadata", "lock", "missing-record", "corrupt-record"])
def test_substituted_commit_members_never_become_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, item: str
) -> None:
    from benchbox.utils import native_datagen

    module = native_datagen.load_benchbox_datagen()
    swapped = []

    class SubstitutingWriter:
        def __getattr__(self, name: str) -> Any:
            return getattr(module, name)

        def commit_table(self, root: Path, *args: Any, **kwargs: Any) -> str:
            result = module.commit_table(root, *args, **kwargs)
            committed = json.loads(result)
            target = {
                "metadata": Path(committed["metadata_path"]),
                "lock": root / ".benchbox-commits/lock",
            }.get(item, root / committed["files"][0]["path"])
            if item == "missing-record":
                (tmp_path / SUPERSEDED_TABLES_FILENAME).unlink()
            elif item == "corrupt-record":
                (tmp_path / SUPERSEDED_TABLES_FILENAME).write_text("{")
            info = target.stat()
            other = tmp_path / "replacement"
            other.write_bytes(b"x" * max(info.st_size, 1))
            os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
            other.replace(target)
            swapped.append(target)
            return result

    with monkeypatch.context() as patch:
        patch.setattr(native_datagen, "load_benchbox_datagen", SubstitutingWriter)
        with pytest.raises(DatagenBackendError, match="ownership"):
            _generate(_config("ssb", "delta"), tmp_path)
    _generate(_config("ssb", "iceberg"), tmp_path)
    assert swapped[0].read_bytes().startswith(b"x")


def test_direct_validation_holds_its_snapshot_and_rejects_manifest_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import ExitStack

    from benchbox.utils.organized_publication import _lock_generation

    _generate(_config("ssb", "delta"), tmp_path)
    table = next(iter(_current(tmp_path, "delta")))
    validate = FormatConversionOrchestrator._keep_target_files

    def publish(self: Any, *args: Any) -> None:
        with ExitStack() as locks:
            assert not _lock_generation(locks, table, exclusive=True)
        manifest = _manifest(tmp_path)
        manifest["scale_factor"] = 1
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
        validate(self, *args)

    monkeypatch.setattr(FormatConversionOrchestrator, "_keep_target_files", publish)
    with pytest.raises(DatagenBackendError, match="changed during validation"):
        _convert("ssb", tmp_path, "delta")
    with ExitStack() as locks:
        assert _lock_generation(locks, table, exclusive=True)


def test_reuse_keeps_the_validated_generation_when_the_manifest_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.runner import runner

    config = _config("ssb", "delta")
    _generate(config, tmp_path)
    reader = _benchmark(config, tmp_path)
    expected = _current(tmp_path, "delta")
    ensure = runner._ensure_data_generated

    def replace(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
        result = ensure(*args, **kwargs)
        assert result == (False, True)
        _generate(_config("ssb", "delta", "zstd"), tmp_path)
        assert expected.isdisjoint(_current(tmp_path, "delta"))
        return result

    monkeypatch.setattr(runner, "_ensure_data_generated", replace)
    runner._run_data_generation_phase(
        reader, config, runner.LifecyclePhases(generate=False, load=True), runner.ValidationOptions(), None, None, []
    )
    assert set(reader.tables.values()) == expected
    assert all(path.is_dir() for path in expected)


@pytest.mark.parametrize("alias", ["customer", "CUSTOMER"])
def test_deferred_conversion_retains_a_directory_listed_under_an_alias(tmp_path: Path, alias: str) -> None:
    from benchbox.utils.organized_publication import (
        hold_generations,
        owned_table_paths,
        remove_replaced_files,
        remove_superseded_tables,
    )

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, "delta")
    manifest = _manifest(tmp_path)
    reader = _benchmark(config, tmp_path)
    hold_generations(reader, tmp_path, manifest, "delta")
    paths = owned_table_paths(tmp_path, manifest)["customer"]
    members = {name for name in paths if name.startswith("customer/")}
    remove_replaced_files(tmp_path, "customer", members, [])
    if not (tmp_path / alias).is_dir():
        pytest.skip("requires a case-insensitive filesystem")
    manifest["tables"]["alias"] = manifest["tables"].pop("customer")
    manifest["tables"]["alias"]["formats"]["delta"][0]["path"] = alias
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    del reader
    remove_superseded_tables(tmp_path)
    assert _read(tmp_path / "customer", "delta").num_rows == 300


@pytest.mark.parametrize("converted", [False, True])
def test_replaced_snapshot_cannot_pass_the_load_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, converted: bool
) -> None:
    from benchbox.core.runner import runner

    _generate(_config("ssb"), tmp_path)
    _convert("ssb", tmp_path, "delta")
    config = _config("ssb")
    reader = _benchmark(config, tmp_path)
    config.options["table_format"] = "delta"
    snapshot = _manifest(tmp_path)
    selected = None if converted else snapshot
    assert runner._validate_load_snapshot(reader, config, None, None, selected) == snapshot
    reader._generation_leases.close()
    hold = runner.hold_generations

    def publish(*args: Any) -> None:
        replacement = {**snapshot, "scale_factor": 99}
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(replacement), encoding="utf-8")
        hold(*args)

    monkeypatch.setattr(runner, "hold_generations", publish)
    with pytest.raises(RuntimeError, match="changed before loading"):
        runner._validate_load_snapshot(reader, config, None, None, selected)
    assert not getattr(reader, "tables", None)


def test_missing_manifest_at_load_cannot_reopen_an_unleased_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.runner import runner

    config = _config("ssb", "delta")
    _generate(config, tmp_path)
    reader = _benchmark(config, tmp_path)
    monkeypatch.setattr(runner, "read_source_manifest", lambda _: {})
    with pytest.raises(RuntimeError, match="changed before loading"):
        runner._validate_load_snapshot(reader, config, None, None)


def test_copied_iceberg_cannot_rely_on_the_original_snapshot(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _validate_manifest_entry
    from benchbox.utils.organized_publication import hold_external_generations, hold_generations

    source, copied = tmp_path / "source 50% complete", tmp_path / "copy"
    config = _config("ssb")
    _generate(config, source)
    _convert("ssb", source, "iceberg")
    shutil.copytree(source, copied)
    manifest = _manifest(copied)
    entry = manifest["tables"]["customer"]["formats"]["iceberg"][0]
    reader = _benchmark(config, copied)
    assert _validate_manifest_entry(entry, source, "customer")
    hold_generations(reader, source, manifest, "iceberg")
    reader._generation_leases.close()
    assert not _validate_manifest_entry(entry, copied, "customer")
    with pytest.raises(DatagenBackendError, match="outside"):
        hold_generations(reader, copied, manifest, "iceberg")
    with pytest.raises(DatagenBackendError, match="outside"):
        hold_external_generations(reader, {"customer": copied / "customer"})
    _convert("ssb", source, "iceberg")
    assert _read(source / "customer", "iceberg").num_rows == 300


@pytest.mark.parametrize("renamed", [False, True])
def test_copied_direct_iceberg_refuses_external_reader(tmp_path: Path, renamed: bool) -> None:
    from benchbox.utils.organized_publication import hold_external_generations

    config = _config("ssb", "iceberg")
    _generate(config, tmp_path)
    folder = next(iter(_current(tmp_path, "iceberg")))
    copy = tmp_path / "renamed" if renamed else tmp_path / "copy" / folder.relative_to(tmp_path)
    shutil.copytree(folder, copy)
    reader = _benchmark(config, tmp_path / "other")
    with pytest.raises(DatagenBackendError, match="outside"):
        hold_external_generations(reader, {folder.name: copy})


@pytest.mark.parametrize("previous", ["delta", "iceberg"])
@pytest.mark.parametrize("switch_again", ["none", "runner", "direct"])
def test_retired_conversion_can_share_a_partitioned_table_root(
    tmp_path: Path, previous: str, switch_again: str
) -> None:
    from benchbox.utils.organized_publication import hold_generations, remove_superseded_tables

    config = _config("tpch")
    _generate(config, tmp_path)
    _convert("tpch", tmp_path, previous)
    reader = _benchmark(config, tmp_path)
    hold_generations(reader, tmp_path, _manifest(tmp_path), previous)
    organized = _partitioned(_config("tpch", "parquet"), "partition=region.r_regionkey")
    _generate(organized, tmp_path)
    assert _read(tmp_path / "region", previous).num_rows == 5
    paths = [tmp_path / entry["path"] for entry in _manifest(tmp_path)["tables"]["region"]["formats"]["parquet"]]
    assert paths and all((tmp_path / "region") in path.parents for path in paths)
    if switch_again != "none":
        if switch_again == "runner":
            _generate(config, tmp_path)
        else:
            _benchmark(_config("tpch", "delta"), tmp_path).generate_data()
        assert not any(path.exists() for path in paths)
        assert _read(tmp_path / "region", previous).num_rows == 5
    reader._generation_leases.close()
    remove_superseded_tables(tmp_path)
    assert not (tmp_path / "region" / f".benchbox-{previous}.json").exists()
    if switch_again == "runner":
        assert not _generate(config, tmp_path)[0]
    elif switch_again == "none":
        assert all(path.is_file() for path in paths)
        assert not _generate(organized, tmp_path)[0]


def test_restored_mtime_cannot_make_edited_native_data_disposable(tmp_path: Path) -> None:
    _generate(_config("ssb", "delta"), tmp_path)
    folder = next(iter(_current(tmp_path, "delta")))
    member = next(folder.rglob("*.parquet"))
    original = member.stat()
    changed = b"x" * original.st_size
    member.write_bytes(changed)
    os.utime(member, ns=(original.st_atime_ns, original.st_mtime_ns))
    _generate(_config("ssb", "iceberg"), tmp_path)
    assert member.read_bytes() == changed


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing")
def test_windows_lease_is_shared_across_temp_directories(tmp_path: Path) -> None:
    import subprocess
    import sys
    from contextlib import ExitStack

    from benchbox.utils.organized_publication import _lock_generation

    other = tmp_path / "other"
    other.mkdir()
    script = """
import sys
from contextlib import ExitStack
from pathlib import Path
from benchbox.utils.organized_publication import _lock_generation
with ExitStack() as locks:
    print(_lock_generation(locks, Path(sys.argv[1]), exclusive=True))
"""

    def writer() -> str:
        return subprocess.check_output(
            [sys.executable, "-c", script, str(tmp_path)],
            env=dict(os.environ, TMP=str(other), TEMP=str(other)),
            text=True,
        ).strip()

    with ExitStack() as locks:
        assert _lock_generation(locks, tmp_path, exclusive=False)
        assert writer() == "False"
    assert writer() == "True"


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing")
def test_exclusive_lease_excludes_another_writer(tmp_path: Path) -> None:
    from contextlib import ExitStack

    from benchbox.utils.organized_publication import _lock_generation

    with ExitStack() as locks:
        assert _lock_generation(locks, tmp_path, exclusive=True)
        assert not _lock_generation(locks, tmp_path, exclusive=True)
        assert not _lock_generation(locks, tmp_path, exclusive=False)


@pytest.mark.parametrize("damage", ["renamed", "same_size", "link"])
def test_deletion_needs_exact_unchanged_metadata(tmp_path: Path, damage: str) -> None:
    _generate(_config("ssb", "delta"), tmp_path)
    customer = next(path for path in _current(tmp_path, "delta") if path.name == "customer")
    metadata = next((customer / "_delta_log").glob("*.json"))
    contents = metadata.read_bytes()
    if damage == "renamed":
        metadata = metadata.rename(metadata.with_name("stray.json"))
    elif damage == "same_size":
        metadata.write_bytes(b"x" * len(contents))
    else:
        outside = tmp_path / "outside"
        outside.write_bytes(contents)
        metadata.unlink()
        metadata.symlink_to(outside)

    _generate(_config("ssb", "iceberg"), tmp_path)
    assert _generations(tmp_path) == {customer} | _current(tmp_path, "iceberg")
    assert metadata.read_bytes() == (b"x" * len(contents) if damage == "same_size" else contents)


@pytest.mark.parametrize("manifest", [None, "not-json"])
def test_no_manifest_means_no_cleanup(tmp_path: Path, manifest: str | None) -> None:
    from benchbox.utils.organized_publication import remove_superseded_tables

    config = _config("ssb", "delta")
    reader = _benchmark(config, tmp_path)
    _ensure_data_generated(reader, config)
    _generate(_config("ssb", "iceberg"), tmp_path)
    old = _generations(tmp_path)
    assert len(old) > len(_current(tmp_path, "iceberg"))
    del reader
    path = tmp_path / MANIFEST_FILENAME
    if manifest is None:
        path.unlink()
    else:
        path.write_text(manifest, encoding="utf-8")
    remove_superseded_tables(tmp_path)
    assert _generations(tmp_path) == old


def test_interrupted_publication_keeps_only_unproven_leftovers(tmp_path: Path) -> None:
    from benchbox.utils.organized_publication import record_generation, remove_superseded_tables

    _generate(_config("ssb", "delta"), tmp_path)
    abandoned = tmp_path / "organized" / "delta" / "aborted"
    for table in ("recorded", "incomplete"):
        folder = abandoned / table
        spill = folder / "data-attempt" / ".benchbox-sort" / "runs"
        spill.parent.mkdir(parents=True)
        spill.write_bytes(b"spill")
        record_generation(tmp_path, folder, [spill.relative_to(folder).as_posix()] if table == "recorded" else ())

    remove_superseded_tables(tmp_path)

    assert not (abandoned / "recorded").exists()
    assert (abandoned / "incomplete" / "data-attempt" / ".benchbox-sort" / "runs").read_bytes() == b"spill"


@pytest.mark.parametrize("table_format", ["parquet", "iceberg"])
def test_repeat_conversion_replaces_without_accumulating_or_rehashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table_format: str
) -> None:
    from collections import Counter

    from benchbox.utils import organized_publication

    directory = tmp_path / "customer"
    hashes: Counter[int] = Counter()
    digest = organized_publication.file_sha256

    def counted(path: Path) -> str:
        hashes[path.stat().st_ino] += 1
        return digest(path)

    def publish(partition: str, content: bytes) -> None:
        with organized_publication.converting_table(directory, table_format) as (work, _):
            path = work / partition / "part.parquet"
            path.parent.mkdir()
            path.write_bytes(content)
            if table_format == "iceberg":
                metadata = work / "metadata" / "v1.metadata.json"
                metadata.parent.mkdir()
                metadata.write_bytes(content)

    monkeypatch.setattr(organized_publication, "file_sha256", counted)
    publish("key=old", b"before")
    member = directory / "key=old" / "part.parquet"
    assert hashes[member.stat().st_ino] == 1
    hashes.clear()
    publish("key=old", b"changed")
    assert hashes[member.stat().st_ino] == 1
    hashes.clear()
    foreign = directory / "keep"
    foreign.mkdir()
    publish("key=new", b"after")
    assert foreign.is_dir()
    assert set(directory.rglob("*.parquet")) == {directory / "key=new" / "part.parquet"}
    assert hashes[(directory / "key=new" / "part.parquet").stat().st_ino] == 1


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("relisted", [None, "member", "inventory", "table", "incomplete"])
def test_deferred_cleanup_recovers_its_own_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: bool, relisted: str | None
) -> None:
    from benchbox.utils import organized_publication as publication

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, "delta")
    reader = _benchmark(config, tmp_path)
    manifest = _manifest(tmp_path)
    publication.hold_generations(reader, tmp_path, manifest, "delta")
    _generate(_config("ssb", "iceberg"), tmp_path)
    reader._generation_leases.close()
    folder = tmp_path / "customer"
    member = folder / ".benchbox-delta.json" if receipt else next(folder.rglob("*.parquet"))
    rows = _read(folder, "delta")
    original = publication._stamp(member)
    check = publication._matches_moved

    def stop(path: Path, stamp: Any) -> bool:
        if tuple(stamp) == original:
            raise KeyboardInterrupt
        return check(path, stamp)

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_matches_moved", stop)
        with pytest.raises(KeyboardInterrupt):
            publication.remove_superseded_tables(tmp_path)
    journal = next(
        path
        for path in folder.glob(".benchbox-retiring-*/replacement.json")
        if json.loads(path.read_bytes())["name"] == member.relative_to(folder).as_posix()
    )
    saved = journal.with_name("member")
    state_path = tmp_path / publication.SUPERSEDED_TABLES_FILENAME
    state = json.loads(state_path.read_bytes())
    marker = "customer/.benchbox-delta.json"
    entry = state[marker]
    state[marker] = {}
    state_path.write_text(json.dumps(state))
    publication.remove_superseded_tables(tmp_path)
    with pytest.raises(DatagenBackendError):
        publication.owned_table_paths(tmp_path, _manifest(tmp_path))
    with pytest.raises(DatagenBackendError), publication.converting_table(folder, "delta"):
        pytest.fail("A deferred move needs its original receipt before conversion can resume.")
    assert saved.exists() and journal.exists() and not member.exists()
    state[marker] = entry
    entry["delta"][3] += 1
    state_path.write_text(json.dumps(state))
    publication.remove_superseded_tables(tmp_path)
    assert saved.exists() and journal.exists() and not member.exists()
    entry["delta"][3] -= 1
    state_path.write_text(json.dumps(state))
    if receipt:
        path = tmp_path / MANIFEST_FILENAME
        replacement = path.read_bytes()
        for listed in (saved, journal):
            metadata = {"directory_files": [listed.relative_to(folder).as_posix()]}
            directory_entry = {"path": "customer", "is_directory": True, "metadata": metadata}
            path.write_text(json.dumps({"tables": {"customer": [directory_entry]}}))
            with pytest.raises(DatagenBackendError):
                publication.owned_table_paths(tmp_path, _manifest(tmp_path))
            with pytest.raises(DatagenBackendError), publication.converting_table(folder, "delta"):
                pytest.fail("The current manifest refers to the interrupted move")
            assert saved.exists() and journal.exists()
        path.write_bytes(b"{")
        with pytest.raises(DatagenBackendError), publication.converting_table(folder, "delta"):
            pytest.fail("Unreadable inventory must not authorize recovery")
        assert saved.exists() and journal.exists()
        path.write_bytes(replacement)
    if relisted:
        path = tmp_path / MANIFEST_FILENAME
        replacement = path.read_bytes()
        if relisted == "member":
            manifest = {"tables": {"customer": [{"path": str(member)}]}}
        elif relisted == "inventory":
            metadata = {"directory_files": [member.relative_to(folder).as_posix()]}
            member_record = {"path": "customer", "is_directory": True, "metadata": metadata}
            manifest = {"tables": {"customer": {"formats": {"parquet": [member_record]}}}}
        else:
            manifest["tables"] = {"customer": manifest["tables"]["customer"]}
        path.write_text(json.dumps(manifest))
        if relisted == "incomplete":
            saved.unlink()
            publication.remove_superseded_tables(tmp_path)
            assert journal.is_file()
            with pytest.raises(DatagenBackendError):
                publication.hold_generations(reader, tmp_path, manifest, "delta")
            return
        publication.remove_superseded_tables(tmp_path)
        assert not journal.exists() and publication.file_sha256(member) == original[-1]
        if relisted == "table":
            publication.hold_generations(reader, tmp_path, manifest, "delta")
            assert _read(folder, "delta").equals(rows)
            reader._generation_leases.close()
            assert marker not in json.loads(state_path.read_bytes())
            return
        path.write_bytes(replacement)
    publication.remove_superseded_tables(tmp_path)
    assert not folder.exists()


def test_shared_sources_do_not_prevent_converted_recovery_or_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.utils import organized_publication as publication

    root = tmp_path / "derived"
    sibling = tmp_path / "tpch_sf001"
    sibling.mkdir()
    source = sibling / "orders.tbl"
    source.write_bytes(b"shared")
    config = _config("ssb")
    _generate(config, root)
    _convert("ssb", root, "delta")
    reader = _benchmark(config, root)
    publication.hold_generations(reader, root, _manifest(root), "delta")
    _generate(_config("ssb", "iceberg"), root)
    reader._generation_leases.close()
    folder = root / "customer"
    manifest = _manifest(root)
    manifest["tables"]["shared"] = {"formats": {"delta": [{"path": "../tpch_sf001/orders.tbl"}]}}
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    member = next(folder.rglob("*.parquet"))
    matches = publication._matches_moved

    def stop(path: Path, expected: Any) -> bool:
        if path.parent.parent == folder and expected[-1] == digest:
            raise KeyboardInterrupt
        return matches(path, expected)

    digest = publication.file_sha256(member)
    with monkeypatch.context() as patch:
        patch.setattr(publication, "_matches_moved", stop)
        with pytest.raises(KeyboardInterrupt):
            publication.remove_superseded_tables(root)
    assert not member.exists()
    with pytest.raises(KeyboardInterrupt), publication.converting_table(folder, "delta"):
        assert publication.file_sha256(member) == digest
        raise KeyboardInterrupt
    publication.remove_superseded_tables(root)
    assert not folder.exists()
    assert source.read_bytes() == b"shared"


@pytest.mark.parametrize("receipt", [False, True])
def test_committed_retirement_finishes_after_interrupted_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: bool
) -> None:
    from benchbox.utils import organized_publication as publication

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, "delta")
    reader = _benchmark(config, tmp_path)
    manifest = _manifest(tmp_path)
    publication.hold_generations(reader, tmp_path, manifest, "delta")
    _generate(_config("ssb", "iceberg"), tmp_path)
    reader._generation_leases.close()
    folder = tmp_path / "customer"
    finish = publication._finish_move

    def stop(journal: Path) -> None:
        if journal.parent.parent == folder:
            name = json.loads(journal.read_bytes())["name"]
            if name == ".benchbox-delta.json" if receipt else name.endswith(".parquet"):
                assert not journal.with_name("member").exists()
                raise KeyboardInterrupt
        finish(journal)

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_finish_move", stop)
        with pytest.raises(KeyboardInterrupt):
            publication.remove_superseded_tables(tmp_path)
    path = tmp_path / MANIFEST_FILENAME
    replacement = path.read_bytes()
    manifest["tables"] = {"customer": manifest["tables"]["customer"]}
    path.write_text(json.dumps(manifest))
    publication.remove_superseded_tables(tmp_path)
    with pytest.raises(DatagenBackendError):
        publication.hold_generations(reader, tmp_path, manifest, "delta")
    journal = next(folder.glob(".benchbox-retiring-*/replacement.json"))
    protected = [journal, journal.parent]
    if not receipt:
        protected.append(next(folder.glob(".benchbox-retiring-*/member")))
    for listed in protected:
        path.write_text(json.dumps({"tables": {"active": [{"path": str(listed)}]}}))
        publication.remove_superseded_tables(tmp_path)
        assert listed.exists()
    path.write_bytes(replacement)
    publication.remove_superseded_tables(tmp_path)
    assert not folder.exists()
    assert "customer/.benchbox-delta.json" not in json.loads((tmp_path / SUPERSEDED_TABLES_FILENAME).read_bytes())


def _junction(folder: Path, elsewhere: Path) -> None:
    import subprocess

    folder.rename(elsewhere)
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(folder), str(elsewhere)], check=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_converted_table_moved_behind_a_junction_is_preserved(tmp_path: Path) -> None:
    from benchbox.utils import organized_publication as publication

    root = tmp_path / "dataset"
    config = _config("ssb")
    _generate(config, root)
    _convert("ssb", root, "delta")
    reader = _benchmark(config, root)
    owned = publication.owned_table_paths(root, _manifest(root))["customer"]
    publication.hold_generations(reader, root, _manifest(root), "delta")
    _generate(_config("ssb", "iceberg"), root)
    reader._generation_leases.close()
    folder = root / "customer"
    elsewhere = tmp_path / "elsewhere"
    _junction(folder, elsewhere)
    before = _read(elsewhere, "delta")
    with pytest.raises(DatagenBackendError), publication.converting_table(folder, "delta"):
        pytest.fail("Publication must not follow a redirected table directory")
    retired = {name for name in owned if name.startswith("customer/")}
    with pytest.raises(DatagenBackendError):
        publication.remove_replaced_files(root, "customer", retired, [])
    publication.remove_superseded_tables(root)
    assert (elsewhere / ".benchbox-delta.json").is_file()
    assert _read(elsewhere, "delta").equals(before)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
@pytest.mark.parametrize("deferred", [False, True])
def test_move_recovery_leaves_redirected_quarantine_intact(
    tmp_path: Path, deferred: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "orders"
    with publication.converting_table(folder, "iceberg") as (work, _):
        (work / "part.parquet").write_bytes(b"old")
    receipt = folder / ".benchbox-iceberg.json"
    expected = list(publication._stamp(receipt))
    member = folder / "part.parquet"

    def stop(path: Path, stamp: Any) -> bool:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_matches_moved", stop)
        with pytest.raises(KeyboardInterrupt):
            if deferred:
                marker = f"orders/{receipt.name}"
                key = folder.stat().st_dev, folder.stat().st_ino
                publication._retire_members(
                    folder,
                    {member.name: publication._stamp(member)},
                    deferred=({marker: {"iceberg": expected}}, marker, key, expected),
                )
            else:
                with publication.converting_table(folder, "iceberg") as (work, _):
                    (work / "part.parquet").write_bytes(b"new")
    quarantine = next(folder.glob(".benchbox-retiring-*"))
    external = tmp_path / "moved"
    _junction(quarantine, external)
    original = {file.name: file.read_bytes() for file in external.iterdir()}
    with pytest.raises(DatagenBackendError):
        if deferred:
            publication._recover_retirement(receipt, expected)
        else:
            publication._restore_moves(folder)
    assert {file.name: file.read_bytes() for file in external.iterdir()} == original


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing")
def test_writer_lease_allows_pinned_replacement_and_removal(tmp_path: Path) -> None:
    from benchbox.utils import organized_publication as publication

    directory = tmp_path / "orders"
    for payload in (b"old", b"new"):
        with publication.converting_table(directory, "iceberg") as (work, _):
            (work / "part.parquet").write_bytes(payload)
    assert (directory / "part.parquet").read_bytes() == b"new"
    publication.remove_replaced_files(tmp_path, "orders", ["orders/part.parquet", "orders/.benchbox-iceberg.json"], [])
    assert not (directory / "part.parquet").exists()


@pytest.mark.parametrize("remaining", [None, b"wrong", b"new"])
def test_incomplete_replacement_needs_proof_of_installation(tmp_path: Path, remaining: bytes | None) -> None:
    from benchbox.utils import organized_publication as publication

    retired = tmp_path / ".benchbox-retiring-test"
    retired.mkdir()
    member = tmp_path / "part"
    member.write_bytes(b"old")
    original = publication._stamp(member)
    member.unlink()
    staged = tmp_path / "staged"
    staged.write_bytes(b"new")
    move = {"name": "part", "original": original, "replacement": publication.file_sha256(staged)}
    journal = retired / "replacement.json"
    journal.write_text(json.dumps(move), encoding="utf-8")
    if remaining is not None:
        member.write_bytes(remaining)
    if remaining == b"new":
        publication._restore_moves(tmp_path)
        assert not journal.exists()
    else:
        with pytest.raises(DatagenBackendError):
            publication._restore_moves(tmp_path)
        assert journal.is_file()


@pytest.mark.skipif(os.name == "nt", reason="Windows blocks relocation of a pinned directory")
def test_cleanup_never_unlinks_through_a_redirected_quarantine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import organized_publication as publication

    retired = tmp_path / ".benchbox-retiring-test"
    retired.mkdir()
    saved = retired / "member"
    saved.write_bytes(b"old")
    external = tmp_path / "external"
    external.mkdir()
    (external / "member").write_bytes(b"mine")
    matches = publication._matches_moved

    def redirect(path: Path, expected: Any) -> bool:
        verified = matches(path, expected)
        retired.rename(tmp_path / "original")
        retired.symlink_to(external, target_is_directory=True)
        return verified

    monkeypatch.setattr(publication, "_matches_moved", redirect)
    with pytest.raises(DatagenBackendError):
        publication._discard_saved(saved, publication._path_key(retired), list(publication._stamp(saved)))
    assert (external / "member").read_bytes() == b"mine"


def test_retirement_cannot_repin_a_substituted_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import organized_publication as publication

    folder, external = tmp_path / "orders", tmp_path / "external"
    folder.mkdir()
    external.mkdir()
    member = folder / "data"
    member.write_bytes(b"old")
    (external / "data").write_bytes(b"new")
    snapshot = publication._publication_parents

    def replace(root: Path, names: Any, **kwargs: Any) -> Any:
        if root == folder:
            if os.name == "nt":
                _junction(folder, tmp_path / "original")
            else:
                root.rename(tmp_path / "original")
                root.symlink_to(external, target_is_directory=True)
        return snapshot(root, names, **kwargs)

    monkeypatch.setattr(publication, "_publication_parents", replace)
    with pytest.raises((DatagenBackendError, FileNotFoundError)):
        publication._retire_members(folder, {"data": publication._stamp(member)})
    assert (external / "data").read_bytes() == b"new"
    assert (tmp_path / "original/data").read_bytes() == b"old"


@pytest.mark.skipif(os.name == "nt", reason="Windows pins the recovery source against rename")
def test_recovery_cannot_install_from_a_redirected_quarantine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import organized_publication as publication

    folder, external = tmp_path / "orders", tmp_path / "external"
    quarantine = folder / ".benchbox-retiring-test"
    quarantine.mkdir(parents=True)
    external.mkdir()
    (external / "member").write_bytes(b"foreign")
    saved = quarantine / "member"
    saved.write_bytes(b"old")
    document = {"name": "data", "original": publication._stamp(saved), "replacement": None}
    (quarantine / "replacement.json").write_text(json.dumps(document), encoding="utf-8")
    install = publication._install_member

    def redirect(source: Path, target: Path, **kwargs: Any) -> None:
        quarantine.rename(tmp_path / "original")
        quarantine.symlink_to(external, target_is_directory=True)
        install(source, target, **kwargs)

    monkeypatch.setattr(publication, "_install_member", redirect)
    with pytest.raises(DatagenBackendError):
        publication._restore_moves(folder)
    assert (external / "member").read_bytes() == b"foreign"
    assert (folder / "data").read_bytes() == b"old"
    assert (tmp_path / "original/member").read_bytes() == b"old"


@pytest.mark.parametrize("recover", [False, True])
def test_nested_parent_swap_cannot_redirect_a_conversion_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    from benchbox.utils import organized_publication as publication

    directory, external = tmp_path / "orders", tmp_path / "outside"
    directory.mkdir()
    external.mkdir()
    nested = directory / "metadata"
    nested.mkdir()
    member = nested / "data"
    install = publication._install_member

    def redirect(source: Path, target: Path, **kwargs: Any) -> None:
        if target.name == "data":
            nested.rename(tmp_path / "original")
            if os.name != "nt":
                nested.symlink_to(external, target_is_directory=True)
        install(source, target, **kwargs)

    monkeypatch.setattr(publication, "_install_member", redirect)
    if recover:
        member.write_bytes(b"old")
        retired = directory / ".benchbox-retiring-test"
        retired.mkdir()
        move = {"name": "metadata/data", "original": publication._stamp(member), "replacement": None}
        (retired / "replacement.json").write_text(json.dumps(move), encoding="utf-8")
        member.rename(retired / "member")
        with pytest.raises((DatagenBackendError, PermissionError)):
            publication._restore_moves(directory)
        assert (retired / "member").read_bytes() == b"old"
        assert (retired / "replacement.json").exists()
    else:
        with (
            pytest.raises((DatagenBackendError, PermissionError)),
            publication.converting_table(directory, "iceberg") as (work, _),
        ):
            (work / "metadata").mkdir()
            (work / "metadata/data").write_bytes(b"new")
    assert not (external / "data").exists()


@pytest.mark.parametrize("relative", [None, "path", "embedded"])
def test_external_path_like_reader_protects_its_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str | None
) -> None:
    from pathlib import PurePath
    from types import SimpleNamespace

    from benchbox.utils import organized_publication as publication

    if relative:
        if os.name == "nt":
            pytest.skip("requires POSIX directory names")
        monkeypatch.chdir(tmp_path)
        tmp_path = Path("s3:archive/local:" if relative == "embedded" else "s3:archive")
    folder = tmp_path / "organized/delta/run/customer"
    member = folder / "_delta_log/00.json"
    member.parent.mkdir(parents=True)
    member.write_bytes(b"live")
    publication.record_generation(tmp_path, folder, ["_delta_log/00.json"])
    reader = SimpleNamespace()
    path: str | PurePath = folder if relative else PurePath(folder)
    if relative == "embedded":
        path = f"{tmp_path}//organized/delta/run/customer"
    publication.hold_external_generations(reader, {"customer": [path]})
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps({"tables": {"customer": [{"path": "new.tbl"}]}}))
    publication.remove_superseded_tables(tmp_path)
    assert member.read_bytes() == b"live"
    reader._generation_leases.close()
    publication.remove_superseded_tables(tmp_path)
    assert not folder.exists()


@pytest.mark.parametrize("marker", ["_delta_log", ".benchbox-delta.json", ".benchbox-iceberg.json", "metadata"])
def test_external_member_keeps_the_enclosing_reader_despite_nested_marker(tmp_path: Path, marker: str) -> None:
    from contextlib import ExitStack

    from benchbox.utils import organized_publication as publication

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, "iceberg")
    folder = tmp_path / "customer"
    member = next(folder.rglob("*.parquet"))
    if marker.startswith("."):
        (member.parent / marker).write_text("{}")
    else:
        (member.parent / marker).mkdir()
        if marker == "metadata":
            (member.parent / marker / "version-hint.text").write_text("1")
    reader = _benchmark(config, tmp_path / "other")
    publication.hold_external_generations(reader, {"customer": member})
    with ExitStack() as locks:
        assert not publication._lock_generation(locks, folder, exclusive=True)
    reader._generation_leases.close()
    with ExitStack() as locks:
        assert publication._lock_generation(locks, folder, exclusive=True)


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslashes")
def test_manifest_uses_the_loader_path_for_literal_backslashes(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from benchbox.utils import organized_publication as publication

    root = tmp_path / "dataset"
    folder = root / "organized/delta/generation/orders"
    folder.mkdir(parents=True)
    member = folder / "data.parquet"
    member.write_bytes(b"live")
    publication.record_generation(root, folder, [member.name])
    alias = root / r"live\orders"
    alias.symlink_to(folder)
    (root / "live/orders").mkdir(parents=True)
    manifest = {"tables": {"orders": [{"path": alias.name, "is_directory": True}]}}
    manifest_path = root / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(manifest))
    publication.remove_superseded_tables(root)
    assert member.read_bytes() == b"live"
    reader = SimpleNamespace()
    publication.hold_generations(reader, root, manifest)
    manifest_path.write_text(json.dumps({"tables": {"orders": [{"path": "current.tbl"}]}}))
    publication.remove_superseded_tables(root)
    assert member.read_bytes() == b"live"
    reader._generation_leases.close()
    publication.remove_superseded_tables(root)
    assert not folder.exists()
    alias.unlink()
    alias.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="outside"):
        publication.hold_generations(reader, root, manifest)


@pytest.mark.parametrize("spelling", ["absolute", "relative", "linked"])
def test_manifest_cannot_lease_an_unrelated_dataset(tmp_path: Path, spelling: str) -> None:
    from types import SimpleNamespace

    from benchbox.utils.organized_publication import hold_generations

    dataset = tmp_path / "local"
    dataset.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / "_delta_log").mkdir()
    path = str(other) if spelling == "absolute" else "../other"
    if spelling == "linked":
        (dataset / "link").symlink_to(other, target_is_directory=True)
        path = "link"
    reader = SimpleNamespace()
    manifest = {"tables": {"customer": [{"path": path, "is_directory": True}]}}
    with pytest.raises(ValueError, match="outside"):
        hold_generations(reader, dataset, manifest)
    assert not hasattr(reader, "_generation_leases")


def test_shared_source_only_authorizes_the_recorded_table(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from benchbox.utils.organized_publication import hold_generations

    source, output = tmp_path / "tpch", tmp_path / "derived"
    source.mkdir()
    output.mkdir()
    reader = SimpleNamespace(data_generator=SimpleNamespace(source_dir=source))
    (source / "nation.tbl").write_bytes(b"nation")
    (source / "other.tbl").write_bytes(b"other")
    (source / MANIFEST_FILENAME).write_text(json.dumps({"tables": {"nation": [{"path": "nation.tbl"}]}}))
    manifest = {"tables": {"nation": [{"path": "../tpch/nation.tbl"}]}}
    hold_generations(reader, output, manifest)
    assert not hasattr(reader, "_generation_leases")
    manifest["tables"]["nation"][0]["path"] = "../tpch/other.tbl"
    with pytest.raises(ValueError, match="outside"):
        hold_generations(reader, output, manifest)


@pytest.mark.parametrize("selection", ["direct", "converted", "legacy", "directory"])
def test_selected_member_keeps_its_table_leased_across_manifest_replacement(tmp_path: Path, selection: str) -> None:
    from types import SimpleNamespace

    from benchbox.utils import organized_publication as publication

    config = _config("ssb", "delta" if selection == "direct" else None)
    _generate(config, tmp_path)
    if selection != "direct":
        _convert("ssb", tmp_path, "delta")
        folder = tmp_path / "customer"
    else:
        folder = next(iter(_current(tmp_path, "delta")))
    member = next(folder.rglob("*.parquet"))
    if selection == "directory":
        nested = folder / "_delta_log"
        selected = {"tables": {folder.name: [{"path": str(nested), "is_directory": True}]}}
    elif selection == "legacy":
        selected = _manifest(tmp_path)
        entry = selected["tables"][folder.name]["formats"]["delta"][0]
        entry.pop("metadata")
        entry["size_bytes"] = sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())
    else:
        selected = {"tables": {folder.name: [{"path": member.relative_to(tmp_path).as_posix()}]}}
    reader = SimpleNamespace()
    publication.hold_generations(reader, tmp_path, selected, "delta" if selection == "legacy" else None)
    _generate(_config("ssb", "iceberg"), tmp_path)
    publication.remove_superseded_tables(tmp_path)
    assert member.is_file()
    reader._generation_leases.close()
    publication.remove_superseded_tables(tmp_path)
    assert not folder.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_staging_excludes_windows_writes_through_installed_links(tmp_path: Path) -> None:
    from contextlib import ExitStack

    from benchbox.utils import organized_publication as publication

    source, target = tmp_path / "staged", tmp_path / "installed"
    source.write_bytes(b"data")
    with ExitStack() as locks:
        stamp = publication._stage_stamp(source, locks)
        publication._link_verified(source, target, stamp)
        with pytest.raises(PermissionError):
            target.write_bytes(b"edit")
        assert target.read_bytes() == b"data"
    target.write_bytes(b"edit")
    assert source.read_bytes() == b"edit"


def test_late_substitution_does_not_retire_the_prior_members(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "orders"
    with publication.converting_table(folder, "parquet") as (work, _):
        (work / "old").write_bytes(b"keep")
    install = publication._install_member
    installed = []

    def substitute(source: Path, target: Path, **kwargs: Any) -> None:
        install(source, target, **kwargs)
        if target.suffix == ".parquet":
            if installed:
                alternate = tmp_path / "alternate"
                alternate.write_bytes(b"alt")
                alternate.replace(installed[0])
            installed.append(folder / target.name)

    monkeypatch.setattr(publication, "_install_member", substitute)
    with pytest.raises(DatagenBackendError), publication.converting_table(folder, "parquet") as (work, _):
        for part in ("jan", "feb"):
            (work / f"{part}.parquet").write_bytes(b"new")
    assert installed[0].read_bytes() == b"alt"
    assert (folder / "old").read_bytes() == b"keep"


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_data_substitution_during_commit_rolls_back_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table_format: str
) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "orders"
    pointer = Path("_delta_log/01.json" if table_format == "delta" else "metadata/v1.metadata.json")
    with publication.converting_table(folder, table_format) as (work, _):
        (work / "prior.parquet").write_bytes(b"old")
        (work / pointer.parent).mkdir()
        (work / (pointer if table_format == "iceberg" else "_delta_log/00.json")).write_bytes(b"before")
    install = publication._install_member
    member = folder / "new.parquet"

    def substitute(source: Path, target: Path, **kwargs: Any) -> None:
        install(source, target, **kwargs)
        if target.name == pointer.name:
            other = tmp_path / "user"
            other.write_bytes(b"alt")
            other.replace(member)

    monkeypatch.setattr(publication, "_install_member", substitute)
    with pytest.raises(DatagenBackendError), publication.converting_table(folder, table_format) as (work, _):
        (work / member.name).write_bytes(b"new")
        (work / pointer.parent).mkdir(exist_ok=True)
        (work / pointer).write_bytes(b"after")
    assert member.read_bytes() == b"alt"
    assert (folder / "prior.parquet").read_bytes() == b"old"
    if table_format == "delta":
        assert not (folder / pointer).exists()
        assert (folder / "_delta_log/00.json").read_bytes() == b"before"
    else:
        assert (folder / pointer).read_bytes() == b"before"


@pytest.mark.parametrize("edit", ["member", "receipt", "mapped"])
def test_delta_member_or_receipt_changed_in_place_during_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    import mmap

    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "customer"
    with publication.converting_table(folder, "delta") as (work, _):
        (work / "old.parquet").write_bytes(b"old")
    install = publication._install_member
    changed = folder / (".benchbox-delta.json" if edit == "receipt" else "new.parquet")
    attempted = False

    def substitute(source: Path, target: Path, **kwargs: Any) -> None:
        nonlocal attempted
        install(source, target, **kwargs)
        if target.name == "new.parquet":
            info = changed.stat()
            attempted = True
            if edit == "mapped":
                with changed.open("r+b") as file, mmap.mmap(file.fileno(), 0) as mapping:
                    mapping[:] = b"x" * info.st_size
            else:
                changed.write_bytes(b"x" * info.st_size)
            os.utime(changed, ns=(info.st_atime_ns, info.st_mtime_ns))

    monkeypatch.setattr(publication, "_install_member", substitute)
    with (
        pytest.raises((DatagenBackendError, PermissionError)),
        publication.converting_table(folder, "delta") as (work, _),
    ):
        (work / "new.parquet").write_bytes(b"new")
        (work / "_delta_log").mkdir()
        (work / "_delta_log" / "01.json").write_bytes(b"log")
    assert attempted
    assert not (folder / "_delta_log" / "01.json").exists()
    assert (folder / "old.parquet").read_bytes() == b"old"


def test_deferred_delta_with_external_commit_is_preserved(tmp_path: Path) -> None:
    from deltalake import write_deltalake

    from benchbox.utils import organized_publication as publication

    config = _config("ssb")
    _generate(config, tmp_path)
    _convert("ssb", tmp_path, "delta")
    manifest = _manifest(tmp_path)
    reader = _benchmark(config, tmp_path)
    publication.hold_generations(reader, tmp_path, manifest, "delta")
    folder = tmp_path / "customer"
    _generate(_config("ssb", "iceberg"), tmp_path)
    extra = _read(folder, "delta").slice(0, 1)
    if os.name == "nt":
        with pytest.raises(deltalake.exceptions.DeltaError, match="being used by another process"):
            write_deltalake(folder, extra, mode="append")
        assert _read(folder, "delta").num_rows == 300
        reader._generation_leases.close()
    write_deltalake(folder, extra, mode="append")
    reader._generation_leases.close()
    publication.remove_superseded_tables(tmp_path)
    assert _read(folder, "delta").num_rows == 301


@pytest.mark.parametrize(("code", "expected"), [(32, DatagenBackendError), (5, PermissionError)])
def test_only_a_sharing_violation_is_reported_as_a_table_in_use(
    tmp_path: Path, code: int, expected: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.utils import organized_publication as publication

    class Refused(PermissionError):
        winerror = code

    def refuse(*_: object, **__: object) -> None:
        raise Refused("refused")

    source = tmp_path / "source"
    source.write_text("new", encoding="utf-8")
    folder = tmp_path / "table"
    folder.mkdir()
    parents = publication._publication_parents(folder, ["member"])
    monkeypatch.setattr(publication, "_link_verified", refuse)
    with pytest.raises(expected, match="while in use" if code == 32 else "refused"):
        publication._publish_member(folder, "member", source, publication._stamp(source), None, parents)
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("nested", [False, True])
def test_external_reader_leases_closest_table_not_organized_parent(tmp_path: Path, nested: bool) -> None:
    from contextlib import ExitStack

    from benchbox.utils import organized_publication as publication

    root = tmp_path / "organized/delta/run/dataset"
    config = _config("ssb")
    _generate(config, root)
    _convert("ssb", root, "delta")
    folder = root / "customer"
    reader = _benchmark(config, tmp_path / "other")
    path = next(folder.rglob("*.parquet")) if nested else folder
    publication.hold_external_generations(reader, {"customer": path})
    with ExitStack() as locks:
        assert not publication._lock_generation(locks, folder, exclusive=True)
        assert publication._lock_generation(locks, root, exclusive=True)
    reader._generation_leases.close()
    with ExitStack() as locks:
        assert publication._lock_generation(locks, folder, exclusive=True)


@pytest.mark.parametrize("new", [False, True])
def test_installed_member_substitution_prevents_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: bool
) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "orders"
    with publication.converting_table(folder, "parquet") as (work, _):
        (work / "month.parquet").write_bytes(b"old")
        (work / "retained.parquet").write_bytes(b"keep")
    member = folder / ("next.parquet" if new else "month.parquet")
    install = publication._install_member

    def substitute(source: Path, target: Path, **kwargs: Any) -> None:
        install(source, target, **kwargs)
        if target.name == member.name:
            alternate = tmp_path / "alternate"
            alternate.write_bytes(b"alt")
            alternate.replace(member)

    monkeypatch.setattr(publication, "_install_member", substitute)
    with pytest.raises(DatagenBackendError), publication.converting_table(folder, "parquet") as (work, _):
        (work / member.name).write_bytes(b"new")
    assert member.read_bytes() == b"alt"
    assert (folder / "retained.parquet").read_bytes() == b"keep"


def test_keep_substituted_receipt_after_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "orders"
    with publication.converting_table(folder, "parquet") as (work, _):
        (work / "month.parquet").write_bytes(b"old")
    receipt = folder / ".benchbox-parquet.json"
    install = publication._install_member

    def substitute(source: Path, target: Path, **kwargs: Any) -> None:
        install(source, target, **kwargs)
        if target.name == receipt.name:
            alternate = tmp_path / "alternate"
            alternate.write_bytes(b"user content")
            alternate.replace(receipt)

    monkeypatch.setattr(publication, "_install_member", substitute)
    with pytest.raises(DatagenBackendError), publication.converting_table(folder, "parquet") as (work, _):
        (work / "month.parquet").write_bytes(b"new")
    assert receipt.read_bytes() == b"user content"
    assert (folder / "month.parquet").read_bytes() == b"old"


def test_missing_identical_member_does_not_retire_others(tmp_path: Path) -> None:
    from benchbox.utils.organized_publication import converting_table

    folder = tmp_path / "orders"
    with converting_table(folder, "parquet") as (work, _):
        (work / "jan.parquet").write_bytes(b"reused")
        (work / "feb.parquet").write_bytes(b"retained")
    with pytest.raises(DatagenBackendError), converting_table(folder, "parquet") as (work, _):
        (work / "jan.parquet").write_bytes(b"reused")
        (folder / "jan.parquet").unlink()
    assert (folder / "feb.parquet").read_bytes() == b"retained"
    with converting_table(folder, "parquet") as (work, _):
        (work / "jan.parquet").write_bytes(b"reused")
    assert (folder / "jan.parquet").read_bytes() == b"reused"
    assert not (folder / "feb.parquet").exists()


@pytest.mark.parametrize("operation", ["stale", "deferred", "replace"])
@pytest.mark.parametrize("in_place", [False, True])
def test_converted_member_substituted_after_verification_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, in_place: bool
) -> None:
    from benchbox.utils import organized_publication as publication

    folder = tmp_path / "customer"
    member = folder / "old.parquet"
    with publication.converting_table(folder, "iceberg") as (work, _):
        (work / member.name).write_bytes(b"old")
        (work / "metadata").mkdir()
        (work / "metadata" / "v1.metadata.json").write_text(json.dumps({"location": folder.as_uri()}))
    checked = publication._unchanged

    def swap_after_check(path: Path, stamp: Any) -> bool:
        valid = checked(path, stamp)
        if path == member:
            if in_place:
                info = path.stat()
                path.write_bytes(b"new")
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            else:
                other = tmp_path / "other"
                other.write_bytes(b"new")
                other.replace(member)
        return valid

    monkeypatch.setattr(publication, "_unchanged", swap_after_check)
    if operation == "deferred":
        reader = _benchmark(_config("ssb"), tmp_path)
        publication.hold_external_generations(reader, {"customer": member})
        names = {path.relative_to(tmp_path).as_posix() for path in folder.rglob("*") if path.is_file()}
        publication.remove_replaced_files(tmp_path, "customer", names, [])
        manifest = {"tables": {"customer": [{"path": "customer.tbl"}]}}
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
        del reader
        publication.remove_superseded_tables(tmp_path)
    else:
        with pytest.raises(DatagenBackendError), publication.converting_table(folder, "iceberg") as (work, _):
            name = member.name if operation == "replace" else "current.parquet"
            (work / name).write_bytes(b"current")
    assert member.read_bytes() == b"new"


def test_interrupted_iceberg_publication_never_exposes_an_empty_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.utils import organized_publication
    from benchbox.utils.organized_publication import converting_table

    directory = tmp_path / "customer"
    directory.mkdir()
    install = organized_publication._install_member

    def interrupt(source: Path, target: Path, **kwargs: Any) -> None:
        install(source, target, **kwargs)
        if target.name == "part.parquet":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_install_member", interrupt)
        with pytest.raises(KeyboardInterrupt), converting_table(directory, "iceberg") as (work, _):
            (work / "part.parquet").write_bytes(b"complete")
    assert (directory / "part.parquet").read_bytes() == b"complete"
    with converting_table(directory, "iceberg") as (work, _):
        (work / "other.parquet").write_bytes(b"replacement")
    assert not (directory / "part.parquet").exists()
    assert (directory / "other.parquet").read_bytes() == b"replacement"


def test_repeating_iceberg_conversion_discards_previous_snapshot_files(tmp_path: Path) -> None:
    config = _config("ssb")
    _generate(config, tmp_path)
    schema = _benchmark(config, tmp_path).get_schema()["customer"]
    source = tmp_path / _manifest(tmp_path)["tables"]["customer"]["formats"]["tbl"][0]["path"]
    converter = IcebergConverter()
    options = ConversionOptions(compression="snappy")
    converter.convert([source], "customer", schema, options)
    table = tmp_path / "customer"
    old = set(table.rglob("*.parquet"))
    assert old
    converter.convert([source], "customer", schema, options)
    current = set(table.rglob("*.parquet"))
    assert len(current) == len(old)
    assert current.isdisjoint(old)
    assert _read(table, "iceberg").num_rows == 300


@pytest.mark.skipif(os.name == "nt", reason="counts the POSIX folder descriptor")
def test_failed_lock_attempt_keeps_no_descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import organized_publication as publication

    opened: list[int] = []
    real_open = os.open

    def record(*args: Any, **kwargs: Any) -> int:
        opened.append(real_open(*args, **kwargs))
        return opened[-1]

    with ExitStack() as holder, ExitStack() as contender:
        assert publication._lock_generation(holder, tmp_path, exclusive=True)
        monkeypatch.setattr(os, "open", record)
        assert not publication._lock_generation(contender, tmp_path, exclusive=False)
        monkeypatch.undo()
        with pytest.raises(OSError):
            os.fstat(opened[-1])


def test_unreadable_recovery_journal_warns_and_deletes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from benchbox.utils import organized_publication as publication

    retired = tmp_path / ".benchbox-retiring-broken"
    retired.mkdir()
    journal = retired / "replacement.json"
    journal.write_text("{")
    (retired / "member").write_bytes(b"old")

    with publication.staged_output(tmp_path):
        pass

    assert str(retired / "member") in caplog.text
    assert journal.read_text(encoding="utf-8") == "{"
    assert (retired / "member").read_bytes() == b"old"


@pytest.mark.parametrize("edited", [False, True])
def test_recovered_receipt_keeps_its_deferred_conversion(tmp_path: Path, edited: bool) -> None:
    from benchbox.utils import organized_publication as publication

    table = tmp_path / "customer"
    table.mkdir()
    (table / "part.parquet").write_bytes(b"rows")
    receipt = table / ".benchbox-delta.json"
    receipt.write_text(json.dumps({"files": {"part.parquet": "0" * 64}}))
    stamp = list(publication._stamp(receipt))
    stamp[4] -= 1
    if edited:
        stamp[5] = "0" * 64
    state = {"customer/.benchbox-delta.json": {"delta": stamp}}
    (tmp_path / SUPERSEDED_TABLES_FILENAME).write_text(json.dumps(state))

    assert publication.deferred_converted_table(table) is not edited
