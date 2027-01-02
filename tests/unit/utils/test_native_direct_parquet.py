from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _cached_format_unusable, _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.utils import datagen_manifest, native_datagen, organized_publication
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, REPLACED_FILES_FILENAME
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import validate_native_parquet_request

wheel = pytest.importorskip("benchbox_datagen")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        not hasattr(wheel.FileStat, "sha256"), reason="requires benchbox-datagen with per-file SHA-256 digests"
    ),
]

DELIMITED = (".tbl", ".dat", ".csv")

BENCHMARKS = [
    ("tpch", 0.01, {}),
    ("tpcds", 0.01, {}),
    ("ssb", 0.01, {}),
    ("tpch_skew", 0.01, {}),
    ("h2odb", 0.01, {}),
    ("vector_search", 0.01, {"dimensions": 8}),
    ("coffeeshop", 0.01, {}),
    ("clickbench", 0.01, {}),
    ("joinorder_synthetic", 0.01, {}),
    ("amplab", 0.01, {}),
    ("tsbs_devops", 0.01, {}),
    ("flightdata", 0.01, {}),
    ("read_primitives", 0.01, {}),
    ("tpchavoc", 0.01, {}),
    ("ai_primitives", 0.01, {}),
]
SOURCE_IDENTITY = ["ssb", "tpch_skew", "h2odb", "vector_search", "coffeeshop", "clickbench", "amplab", "tsbs_devops"]


def _config(
    name: str, scale: float, *, parquet: bool, codec: str = "zstd", options: dict[str, Any] | None = None
) -> BenchmarkConfig:
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=scale,
        options={
            "datagen_backend": "native",
            "datagen_backend_version": wheel.__version__,
            **({"table_format": "parquet", "table_format_compression": codec} if parquet else {}),
            **({"benchmark_options": options} if options else {}),
        },
    )


def _benchmark(config: BenchmarkConfig, directory: Path) -> Any:
    return get_benchmark_instance(config, benchmark_class=get_core_benchmark_class(config.name), output_dir=directory)


def _manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _LibraryCalls:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.formats: list[str] = []
        real = wheel.write_tables

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.formats.append(kwargs.get("format", "parquet"))
            return real(*args, **kwargs)

        monkeypatch.setattr(wheel, "write_tables", counted)


def _data_files(directory: Path) -> set[Path]:
    return {
        path
        for path in directory.rglob("*")
        if path.is_file() and path.name != MANIFEST_FILENAME and path.suffix != ".lock"
    }


@pytest.mark.parametrize("name, scale, options", BENCHMARKS, ids=[case[0] for case in BENCHMARKS])
def test_plain_parquet_is_written_once_with_digests_and_no_delimited_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, scale: float, options: dict[str, Any]
) -> None:
    calls = _LibraryCalls(monkeypatch)
    benchmark = _benchmark(_config(name, scale, parquet=True, options=options), tmp_path)
    benchmark.generate_data()

    assert calls.formats == ["parquet"]
    files = _data_files(tmp_path)
    assert files
    assert not [path for path in files if path.suffix in DELIMITED or ".tbl" in path.name]
    manifest = _manifest(tmp_path)
    assert manifest["formats"] == ["parquet"]
    assert manifest["parquet_compression"] == "zstd"
    assert manifest["parquet_row_group_size"] == 122_880
    assert manifest["parquet_writer"].startswith("benchbox-datagen")
    assert manifest["parquet_data_generation_identity_hash"]
    recorded = 0
    for table, data in manifest["tables"].items():
        assert set(data["formats"]) == {"parquet"}
        for entry in data["formats"]["parquet"]:
            assert entry["sha256"] == _sha256(tmp_path / entry["path"])
            assert entry["metadata"]["compression"] == "zstd"
            recorded += 1
    assert recorded == len([path for path in files if path.suffix == ".parquet"])
    assert all(str(path).endswith(".parquet") for path in _flatten(benchmark.tables))


def _flatten(tables: Any) -> list[Any]:
    values: list[Any] = []
    for value in tables.values():
        values.extend(value if isinstance(value, (list, tuple)) else [value])
    return values


@pytest.mark.parametrize(
    "name, scale, options", BENCHMARKS[:3] + BENCHMARKS[5:6], ids=["tpch", "tpcds", "ssb", "vector"]
)
def test_generation_never_opens_the_parquet_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, scale: float, options: dict[str, Any]
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("generated Parquet was opened during generation")

    benchmark = _benchmark(_config(name, scale, parquet=True, options=options), tmp_path)
    with monkeypatch.context() as patch:
        for attribute in ("read_table", "read_metadata", "read_schema", "ParquetFile"):
            patch.setattr(pq, attribute, refuse)
        benchmark.generate_data()
    assert _manifest(tmp_path)["formats"] == ["parquet"]


@pytest.mark.parametrize("codec", [None, "zstd"])
@pytest.mark.parametrize("name", ["tpch", "tpcds", "ssb"])
def test_delimited_digests_come_from_the_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, codec: str | None
) -> None:
    hashed: list[Any] = []
    digests = datagen_manifest._digests

    def record(root: Path, entries: list[Any]) -> list[str]:
        hashed.extend(entries)
        return digests(root, entries)

    config = _config(name, 0.01, parquet=False).model_copy(
        update={"compress_data": codec is not None, "compression_type": codec or "none"}
    )
    with monkeypatch.context() as patch:
        patch.setattr(datagen_manifest, "_digests", record)
        _benchmark(config, tmp_path).generate_data()
    assert hashed == []
    datagen_manifest.verify_file_digests(_manifest(tmp_path), tmp_path)


@pytest.mark.parametrize("name", SOURCE_IDENTITY)
def test_source_identity_is_the_same_for_parquet_and_delimited_output(tmp_path: Path, name: str) -> None:
    scale, options = next((case[1], case[2]) for case in BENCHMARKS if case[0] == name)
    _benchmark(_config(name, scale, parquet=False, options=options), tmp_path / "delimited").generate_data()
    _benchmark(_config(name, scale, parquet=True, options=options), tmp_path / "parquet").generate_data()
    delimited, parquet = _manifest(tmp_path / "delimited"), _manifest(tmp_path / "parquet")
    assert parquet["data_generation_identity_hash"] == delimited["data_generation_identity_hash"]
    assert "parquet_data_generation_identity_hash" not in delimited
    assert parquet["parquet_data_generation_identity_hash"] != parquet["data_generation_identity_hash"]


def _row_groups(path: Path) -> list[int]:
    metadata = pq.read_metadata(path)
    return [metadata.row_group(index).num_rows for index in range(metadata.num_row_groups)]


def test_sorted_vector_part_layouts_match_their_own_footer(tmp_path: Path) -> None:
    organization = DataOrganizationConfig(table_configs={"vectors": [SortColumn("category")]}, parts=2)
    options = {"dimensions": 1536, "data_organization": organization.to_dict()}
    _generate(_config("vector_search", 0.54, parquet=True, options=options), tmp_path)
    manifest = _manifest(tmp_path)
    entries = manifest["tables"]["vectors"]["formats"]["parquet"]
    assert len(entries) == 2
    groups = []
    for entry in entries:
        sizes = _row_groups(tmp_path / entry["path"])
        assert entry["metadata"]["row_group_rows"] == sizes
        groups.extend(sizes)
    assert manifest["parquet_table_layouts"]["vectors"]["row_group_rows"] == groups


def test_vector_search_records_the_physical_row_groups_without_reading_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def config(row_group_size: int | None = None) -> BenchmarkConfig:
        options: dict[str, Any] = {"dimensions": 1536}
        if row_group_size is not None:
            organization = DataOrganizationConfig(
                table_configs={"vectors": [SortColumn("category")]},
                compression="snappy",
                row_group_size=row_group_size,
            )
            options["data_organization"] = organization.to_dict()
        return _config("vector_search", 0.27, parquet=True, options=options)

    _generate(config(), tmp_path / "plain")
    organized = config(native_datagen.PARQUET_ROW_GROUP_ROWS)
    _generate(organized, tmp_path / "organized")
    groups = _row_groups(tmp_path / "plain" / "vectors.parquet")
    assert len(groups) > 1
    assert _row_groups(tmp_path / "organized" / "vectors.parquet") == groups
    expected = {"row_group_size": 122_880, "row_group_bytes": 128 * 1024**2, "row_group_rows": groups}
    for directory in ("plain", "organized"):
        manifest = _manifest(tmp_path / directory)
        assert manifest["parquet_table_layouts"] == {"vectors": expected}
        entry = manifest["tables"]["vectors"]["formats"]["parquet"][0]
        assert entry["metadata"]["row_group_rows"] == groups
    assert _benchmark(organized, tmp_path / "organized").data_generator.manifest_matches_datagen_identity(
        _manifest(tmp_path / "organized")
    )

    assert _manifest(tmp_path / "organized")["data_organization"]["tables"].keys() == {"vectors"}

    custom = config(10_000)
    _generate(custom, tmp_path / "custom")
    custom_groups = _row_groups(tmp_path / "custom" / "vectors.parquet")
    assert max(custom_groups) == 10_000
    assert "parquet_table_layouts" not in _manifest(tmp_path / "custom")

    calls = _LibraryCalls(monkeypatch)
    for directory, rerun in (("organized", organized), ("custom", custom)):
        assert _generate(rerun, tmp_path / directory) == (False, True)
    assert calls.formats == []


def _generate(config: BenchmarkConfig, directory: Path, **kwargs: Any) -> tuple[bool, bool]:
    return _ensure_data_generated(_benchmark(config, directory), config, **kwargs)


@pytest.mark.parametrize("name, scale, options", BENCHMARKS, ids=[case[0] for case in BENCHMARKS])
def test_warm_rerun_makes_no_library_call_and_keeps_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, scale: float, options: dict[str, Any]
) -> None:
    config = _config(name, scale, parquet=True, options=options)
    assert _generate(config, tmp_path)[0]
    stamps = {path: (path.stat().st_mtime_ns, _sha256(path)) for path in tmp_path.rglob("*") if path.is_file()}
    calls = _LibraryCalls(monkeypatch)
    assert _generate(config, tmp_path) == (False, True)
    assert calls.formats == []
    assert {path: (path.stat().st_mtime_ns, _sha256(path)) for path in tmp_path.rglob("*") if path.is_file()} == stamps


def test_changing_the_codec_regenerates_the_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(_config("ssb", 0.01, parquet=True), tmp_path)
    calls = _LibraryCalls(monkeypatch)
    assert _generate(_config("ssb", 0.01, parquet=True, codec="snappy"), tmp_path)[0]
    assert calls.formats == ["parquet"]
    assert _manifest(tmp_path)["parquet_compression"] == "snappy"
    assert pq.read_metadata(tmp_path / "customer.parquet").row_group(0).column(0).compression == "SNAPPY"


def test_switching_formats_regenerates_in_place_and_prunes_only_owned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delimited, parquet = _config("ssb", 0.01, parquet=False), _config("ssb", 0.01, parquet=True)
    foreign = {name: tmp_path / name for name in ("notes.txt", "other.parquet", "customer.bak", "lineorder.old")}
    tmp_path.mkdir(exist_ok=True)
    for path in foreign.values():
        path.write_text("keep", encoding="utf-8")

    assert _generate(delimited, tmp_path)[0]
    assert (tmp_path / "customer.tbl").exists() and not (tmp_path / "customer.parquet").exists()

    calls = _LibraryCalls(monkeypatch)
    assert _generate(parquet, tmp_path)[0]
    assert calls.formats == ["parquet"]
    assert (tmp_path / "customer.parquet").exists()
    assert not [path for path in tmp_path.iterdir() if path.suffix in DELIMITED]

    _benchmark(delimited, tmp_path).generate_data()
    assert calls.formats == ["parquet", "tbl"]
    assert (tmp_path / "customer.tbl").exists()
    assert not (tmp_path / "customer.parquet").exists()
    assert not (tmp_path / "lineorder.parquet").exists()
    assert (tmp_path / "other.parquet").read_text(encoding="utf-8") == "keep"
    assert all(path.read_text(encoding="utf-8") == "keep" for path in foreign.values())


def test_a_generator_without_a_format_request_replaces_a_parquet_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _benchmark(_config("tpch", 0.01, parquet=True), tmp_path).generate_data()
    calls = _LibraryCalls(monkeypatch)
    _benchmark(_config("tpch", 0.01, parquet=False), tmp_path).generate_data()
    assert calls.formats == ["tbl"]
    assert not list(tmp_path.glob("*.parquet"))
    assert (tmp_path / "region.tbl").exists()
    _benchmark(_config("tpch", 0.01, parquet=True), tmp_path).generate_data()
    assert calls.formats == ["tbl", "parquet"]
    assert not [path for path in tmp_path.iterdir() if ".tbl" in path.name]


def test_parquet_cache_follows_platform_format_capabilities(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _generate(_config("ssb", 0.01, parquet=True), tmp_path)
    plain = _config("ssb", 0.01, parquet=False)
    calls = _LibraryCalls(monkeypatch)
    assert _generate(plain, tmp_path, platform_name="duckdb") == (False, True)
    assert calls.formats == []
    assert _generate(plain, tmp_path, platform_name="athena")[0]
    assert calls.formats == ["tbl"]
    assert (tmp_path / "customer.tbl").exists() and not (tmp_path / "customer.parquet").exists()
    manifest = _manifest(tmp_path)
    assert _cached_format_unusable(manifest, {}, "athena", None) is None
    assert _cached_format_unusable({"parquet_compression": "snappy"}, {}, "quanton", None) is None
    assert _cached_format_unusable({"parquet_compression": "snappy"}, {}, "athena", None)
    assert (
        _cached_format_unusable({"parquet_compression": "snappy"}, {"table_format": "parquet"}, "athena", None) is None
    )


def test_a_compression_request_replaces_cached_parquet(tmp_path: Path) -> None:
    _generate(_config("ssb", 0.01, parquet=True), tmp_path)
    request = _config("ssb", 0.01, parquet=False).model_copy(
        update={"compress_data": True, "compression_type": "gzip", "compression_level": 5}
    )
    assert _generate(request, tmp_path, platform_name="duckdb")[0]
    assert (tmp_path / "customer.tbl.gz").exists() and not (tmp_path / "customer.parquet").exists()
    assert not _generate(request, tmp_path, platform_name="duckdb")[0]


@pytest.mark.parametrize(
    "request_, expected",
    [
        ({"partition_cols": ["a"]}, "partition columns"),
        ({"row_group_size": 5}, "a custom row-group size"),
        ({"data_page_version": "2.0"}, "a data page version"),
        ({"merge_shards": False}, "unmerged shards"),
        ({"require_duckdb_writer": True}, "the DuckDB writer requirement"),
    ],
)
def test_unsupported_parquet_requests_are_refused(request_: dict[str, Any], expected: str) -> None:
    with pytest.raises(DatagenBackendError, match=expected):
        validate_native_parquet_request(**request_)


def test_partition_columns_are_refused_before_the_output_directory_exists(tmp_path: Path) -> None:
    output = tmp_path / "out"
    config = _config("ssb", 0.01, parquet=True)
    config.options["table_format_partition_cols"] = ["c_region"]
    with pytest.raises(DatagenBackendError, match="partition columns"):
        _benchmark(config, output)
    assert not output.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--table-format", "parquet:zstd", "--compression", "gzip"],
        ["--table-format", "parquet", "--compression", "xz"],
        ["--table-format", "parquet", "--compression", "bzip2"],
        ["--table-format", "parquet:bzip2"],
    ],
)
def test_unusable_parquet_codecs_fail_before_the_output_directory_is_touched(
    tmp_path: Path, arguments: list[str]
) -> None:

    output = tmp_path / "out"
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            "ssb",
            "--scale",
            "0.01",
            "--phases",
            "generate",
            "--output",
            str(output),
            "--datagen-backend",
            "native",
            "--non-interactive",
            *arguments,
        ],
    )
    assert result.exit_code != 0
    assert "snappy" in result.output and "zstd" in result.output
    assert not output.exists()


def test_orchestrator_skips_current_native_parquet_and_stamps_the_files_it_converts(tmp_path: Path) -> None:
    parquet_dir, delimited_dir = tmp_path / "parquet", tmp_path / "delimited"
    _benchmark(_config("ssb", 0.01, parquet=True), parquet_dir).generate_data()
    path = parquet_dir / MANIFEST_FILENAME
    before = path.read_bytes()
    assert FormatConversionOrchestrator().convert_benchmark_tables(path, parquet_dir, "parquet", {}) == {}
    assert path.read_bytes() == before

    benchmark = _benchmark(_config("ssb", 0.01, parquet=False), delimited_dir)
    benchmark.generate_data()
    path = delimited_dir / MANIFEST_FILENAME
    results = FormatConversionOrchestrator().convert_benchmark_tables(
        path, delimited_dir, "parquet", benchmark.get_schema(), ConversionOptions(compression="zstd")
    )
    assert results
    entries = [entry for table in _manifest(delimited_dir)["tables"].values() for entry in table["formats"]["parquet"]]
    assert entries
    assert all(entry["sha256"] == _sha256(delimited_dir / entry["path"]) for entry in entries)


def _convert(directory: Path, target: str, codec: str = "zstd", output_dir: Path | None = None) -> dict[str, Any]:
    benchmark = _benchmark(_config("tpch", 0.01, parquet=False), directory)
    return FormatConversionOrchestrator().convert_benchmark_tables(
        directory / MANIFEST_FILENAME,
        directory,
        target,
        benchmark.get_schema(),
        ConversionOptions(compression=codec, output_dir=output_dir),
    )


@pytest.mark.parametrize("converted", ["delta", "iceberg", "vortex", "ducklake"])
@pytest.mark.parametrize("parquet_first", [True, False])
def test_a_dataset_moves_between_parquet_and_converted_formats(
    tmp_path: Path, converted: str, parquet_first: bool
) -> None:
    pytest.importorskip(
        {"delta": "deltalake", "iceberg": "pyiceberg", "vortex": "vortex", "ducklake": "duckdb"}[converted]
    )
    parquet = _config("tpch", 0.01, parquet=True)
    other = _config("tpch", 0.01, parquet=False)
    if parquet_first:
        assert _generate(parquet, tmp_path)[0]
    assert _generate(other, tmp_path)[0]
    assert _convert(tmp_path, converted)
    mine = tmp_path / "nation-notes"
    mine.mkdir()
    assert _generate(parquet, tmp_path)[0]
    recorded = {
        entry["path"]
        for table in _manifest(tmp_path)["tables"].values()
        for entries in table["formats"].values()
        for entry in entries
    }
    present = {path.name for path in tmp_path.iterdir() if not path.name.startswith((".", "_"))}
    assert present == recorded | {mine.name}
    assert not _generate(parquet, tmp_path)[0]


def test_a_direct_generator_call_replaces_converted_tables(tmp_path: Path) -> None:
    pytest.importorskip("deltalake")
    other = _config("tpch", 0.01, parquet=False)
    assert _generate(other, tmp_path)[0]
    assert _convert(tmp_path, "delta")
    generator = _benchmark(other, tmp_path).data_generator
    generator.force_regenerate = True
    generator.generate()
    assert not [path for path in tmp_path.iterdir() if path.is_dir() and not path.name.startswith(".")]
    assert not _generate(other, tmp_path)[0]


@pytest.mark.parametrize(
    ("module", "stop_at", "old_table_remains"),
    [(organized_publication, "remove_replaced_files", True), (native_datagen, "write_native_tables", False)],
)
def test_an_interrupted_switch_away_from_converted_tables_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: ModuleType, stop_at: str, old_table_remains: bool
) -> None:
    pytest.importorskip("deltalake")
    parquet = _config("tpch", 0.01, parquet=True)
    assert _generate(_config("tpch", 0.01, parquet=False), tmp_path)[0]
    assert _convert(tmp_path, "delta")

    def stop(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(module, stop_at, stop)
        with pytest.raises(KeyboardInterrupt):
            _generate(parquet, tmp_path)
    assert (tmp_path / "orders" / "_delta_log").is_dir() is old_table_remains
    assert _generate(parquet, tmp_path)[0]
    assert not (tmp_path / "orders").exists()
    assert not (tmp_path / REPLACED_FILES_FILENAME).exists()
    assert not _generate(parquet, tmp_path)[0]


@pytest.mark.parametrize("parts", [None, 2])
@pytest.mark.parametrize("converted", ["delta", "iceberg"])
@pytest.mark.parametrize("added", ["before", "after"])
def test_a_users_file_in_a_converted_table_directory_is_never_deleted(
    tmp_path: Path, converted: str, parts: int | None, added: str
) -> None:
    pytest.importorskip({"delta": "deltalake", "iceberg": "pyiceberg"}[converted])
    assert _generate(_config("tpch", 0.01, parquet=False), tmp_path)[0]
    mine = tmp_path / "orders" / "mine.parquet"
    if added == "after":
        assert _convert(tmp_path, converted)
    mine.parent.mkdir(exist_ok=True)
    mine.write_text("keep")
    if added == "before":
        assert _convert(tmp_path, converted)
    before = (tmp_path / MANIFEST_FILENAME).read_bytes()
    config = parts and DataOrganizationConfig(
        output_format="parquet", parts=parts, table_configs={"orders": [SortColumn("o_orderdate")]}
    )
    generator = TPCHDataGenerator(
        scale_factor=0.01, output_dir=tmp_path, data_organization=config, force_regenerate=True
    )
    generator.datagen_binding = BoundDatagenBackend("native", wheel.__version__)
    with pytest.raises(DatagenBackendError, match="Refusing to replace"):
        generator.generate()
    assert mine.read_text(encoding="utf-8") == "keep"
    assert (tmp_path / MANIFEST_FILENAME).read_bytes() == before


def _convert_without_file_lists(root: Path, table_format: str) -> None:
    assert _generate(_config("tpch", 0.01, parquet=False), root)[0]
    assert _convert(root, table_format)
    manifest = _manifest(root)
    for table in manifest["tables"].values():
        for entry in table["formats"][table_format]:
            del entry["metadata"]["directory_files"]
            (root / entry["path"] / f".benchbox-{table_format}.json").unlink(missing_ok=True)
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest))


@pytest.mark.parametrize(("table_format", "module"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_an_unverifiable_legacy_conversion_can_be_moved_aside_once(
    tmp_path: Path, table_format: str, module: str
) -> None:
    pytest.importorskip(module)
    _convert_without_file_lists(tmp_path, table_format)
    config = _config("tpch", 0.01, parquet=True)
    with pytest.raises(DatagenBackendError, match="Refusing to replace"):
        _generate(config, tmp_path)
    backup = tmp_path / "saved"
    backup.mkdir()
    for table in _manifest(tmp_path)["tables"]:
        (tmp_path / table).rename(backup / table)
    assert _generate(config, tmp_path)[0]
    assert (tmp_path / "lineitem.parquet").is_file()
    assert (backup / "lineitem").is_dir()


@pytest.mark.parametrize("link", [False, True])
def test_a_changed_conversion_without_a_recorded_file_list_is_refused_before_anything_changes(
    tmp_path: Path, link: bool
) -> None:
    pytest.importorskip("deltalake")
    _convert_without_file_lists(tmp_path, "delta")
    added = tmp_path / "lineitem" / "mine.parquet"
    if link:
        added.symlink_to(tmp_path / MANIFEST_FILENAME)
    else:
        added.write_bytes(b"mine")
    before = {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(DatagenBackendError, match="Refusing to replace"):
        _generate(_config("tpch", 0.01, parquet=True), tmp_path)
    assert {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_derived_dataset_drops_its_converted_tables_when_regenerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    pytest.importorskip("deltalake")
    config = _config("datavault", 0.01, parquet=False)
    assert _generate(config, tmp_path)[0]
    converted = CliRunner().invoke(cli, ["convert", "--input", str(tmp_path), "--format", "delta"])
    assert converted.exit_code == 0, converted.output
    assert (tmp_path / "hub_order" / "_delta_log").is_dir()
    config.options["force_regenerate"] = True
    if interrupted:

        def stop(*args: Any, **kwargs: Any) -> None:
            (tmp_path / MANIFEST_FILENAME).unlink()
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(get_core_benchmark_class("datavault"), "generate_data", stop)
            with pytest.raises(KeyboardInterrupt):
                _generate(config, tmp_path)
    assert _generate(config, tmp_path)[0]
    assert not (tmp_path / "hub_order").exists()
    assert not (tmp_path / REPLACED_FILES_FILENAME).exists()


def test_a_replacement_folder_is_kept_after_a_partial_run(tmp_path: Path) -> None:
    record = tmp_path / REPLACED_FILES_FILENAME
    record.write_text(json.dumps({"lineitem": ["lineitem/_delta_log/00000000000000000000.json"]}))
    mine = tmp_path / "lineitem" / "notes.txt"
    mine.parent.mkdir()
    mine.write_text("keep")
    with pytest.raises(DatagenBackendError, match="Refusing to replace"):
        _benchmark(_config("tpch", 0.01, parquet=True), tmp_path).generate_data()
    assert mine.read_text(encoding="utf-8") == "keep"


def test_split_files_replace_a_converted_table_directory(tmp_path: Path) -> None:
    pytest.importorskip("deltalake")
    assert _generate(_config("tpch", 0.01, parquet=False), tmp_path)[0]
    assert _convert(tmp_path, "delta")
    config = DataOrganizationConfig(
        output_format="parquet", parts=2, table_configs={"orders": [SortColumn("o_orderdate")]}
    )
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", wheel.__version__)
    generator.generate()
    assert sorted(path.name for path in (tmp_path / "orders").iterdir()) == ["part-00000.parquet", "part-00001.parquet"]
    assert not (tmp_path / "lineitem").exists()


def test_a_delimited_request_replaces_cached_parquet(tmp_path: Path) -> None:
    assert _generate(_config("ssb", 0.01, parquet=True), tmp_path)[0]
    plain = _config("ssb", 0.01, parquet=False)
    assert _generate(plain, tmp_path)[0]
    assert {path.suffix for path in _data_files(tmp_path)} == {".tbl"}
    assert not _generate(plain, tmp_path)[0]


def test_converting_into_another_directory_writes_the_files_there(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "export"
    _benchmark(_config("tpch", 0.01, parquet=True), source).generate_data()
    before = (source / MANIFEST_FILENAME).read_bytes()
    assert _convert(source, "parquet", "zstd", output_dir=target)
    assert {path.name for path in target.glob("*.parquet")} == {path.name for path in source.glob("*.parquet")}
    assert (source / MANIFEST_FILENAME).read_bytes() == before


def test_repeated_plain_exports_replace_only_prior_parquet_members(tmp_path: Path) -> None:
    target = tmp_path / "export"
    source = tmp_path / "source"
    for parts in (1, 4, 2, 1):
        options = {"data_organization": {"parts": parts}} if parts > 1 else {}
        _generate(_config("tpch", 0.01, parquet=False, options=options), source)
        assert _convert(source, "parquet", output_dir=target)
        expected = {f"orders.{n}.parquet" for n in range(1, parts + 1)} if parts > 1 else {"orders.parquet"}
        assert {path.name for path in target.glob("orders*.parquet")} == expected
        assert sum(pq.read_metadata(target / name).num_rows for name in expected) == 15_000
        assert list(source.glob("orders.tbl*"))


@pytest.mark.parametrize("name", ["orders.parquet", "orders.3.parquet"])
def test_split_export_refuses_an_unlisted_overlapping_file(tmp_path: Path, name: str) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    target.mkdir()
    foreign = target / name
    foreign.write_bytes(b"mine")
    _generate(_config("tpch", 0.01, parquet=False, options={"data_organization": {"parts": 2}}), source)
    with pytest.raises(DatagenBackendError, match="manifest does not list"):
        _convert(source, "parquet", output_dir=target)
    assert foreign.read_bytes() == b"mine"
    assert list(target.glob("*.parquet")) == [foreign]


def test_changing_codec_preserves_plain_parts_and_their_file_metadata(tmp_path: Path) -> None:
    options = {"data_organization": {"parts": 2}}
    _generate(_config("tpch", 0.01, parquet=True, options=options), tmp_path)
    original = set(tmp_path.glob("*.parquet"))
    assert tmp_path / "orders.2.parquet" in original
    assert _convert(tmp_path, "parquet", "snappy")
    assert set(tmp_path.glob("*.parquet")) == original
    manifest = _manifest(tmp_path)
    assert manifest["native_parts"] == 2
    for entry in manifest["tables"]["orders"]["formats"]["parquet"]:
        path = tmp_path / entry["path"]
        footer = pq.read_metadata(path)
        assert entry["size_bytes"] == path.stat().st_size
        assert entry["row_count"] == footer.num_rows
        assert entry["sha256"] == _sha256(path)
        assert entry["metadata"]["row_groups"] == footer.num_row_groups
        assert footer.row_group(0).column(0).compression == "SNAPPY"
    config = _config("tpch", 0.01, parquet=True, codec="snappy", options=options)
    assert _generate(config, tmp_path) == (False, True)


def test_a_converted_codec_is_reused_by_the_next_run(tmp_path: Path) -> None:
    _benchmark(_config("tpch", 0.01, parquet=True), tmp_path).generate_data()
    assert _convert(tmp_path, "parquet", "snappy")
    assert _manifest(tmp_path)["parquet_compression"] == "snappy"
    assert not _generate(_config("tpch", 0.01, parquet=False), tmp_path, platform_name="duckdb")[0]


def _loaded_rows(config: BenchmarkConfig, directory: Path) -> dict[str, list[tuple[Any, ...]]]:
    benchmark = _benchmark(config, directory)
    _ensure_data_generated(benchmark, config)
    adapter = DuckDBAdapter(database_path=str(directory.parent / f"{directory.name}.duckdb"))
    connection = adapter.create_connection()
    try:
        adapter.create_schema(benchmark, connection)
        adapter.load_data(benchmark, connection, directory)
        exclude = " EXCLUDE (load_dts)" if config.name == "datavault" else ""
        return {
            table: connection.execute(f"SELECT *{exclude} FROM {table} ORDER BY ALL").fetchall()
            for table in _manifest(directory)["tables"]
        }
    finally:
        connection.close()


@pytest.mark.parametrize("name", ["write_primitives", "transaction_primitives", "datavault"])
def test_derived_benchmarks_write_parquet_with_the_delimited_rows(tmp_path: Path, name: str) -> None:
    text, direct = tmp_path / "text", tmp_path / "direct"
    delimited = _config(name, 0.01, parquet=False)
    parquet = _config(name, 0.01, parquet=True)
    assert _generate(delimited, text)[0]
    assert _generate(parquet, direct)[0]

    assert not [path for path in direct.rglob("*") if ".tbl" in path.name]
    manifest = _manifest(direct)
    assert manifest["formats"] == ["parquet"]
    assert manifest["parquet_compression"] == "zstd"
    for data in manifest["tables"].values():
        assert set(data["formats"]) == {"parquet"}
        for entry in data["formats"]["parquet"]:
            assert entry["sha256"] == _sha256(direct / entry["path"])
            assert entry["row_count"] == pq.read_metadata(direct / entry["path"]).num_rows

    stamps = {path: (path.stat().st_mtime_ns, _sha256(path)) for path in _data_files(direct)}
    assert _generate(parquet, direct) == (False, True)
    assert {path: (path.stat().st_mtime_ns, _sha256(path)) for path in _data_files(direct)} == stamps

    expected = _loaded_rows(delimited, text)
    assert all(rows for table, rows in expected.items() if table.endswith("_stage") or name == "datavault")
    actual = _loaded_rows(parquet, direct)
    assert actual.keys() == expected.keys()
    assert [table for table in expected if actual[table] != expected[table]] == []

    assert _generate(parquet, text)[0]
    assert not [path for path in text.rglob("*") if ".tbl" in path.name]
    assert _generate(delimited, direct)[0]
    assert set(_manifest(direct)["formats"]) == {"tbl"}


def test_tpcds_obt_is_not_converted_through_the_plain_native_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tpcds_obt reached the plain native Parquet conversion")

    monkeypatch.setattr(FormatConversionOrchestrator, "_convert_native_parquet", refuse)
    manifest = {
        "version": 2,
        "benchmark": "tpcds_obt",
        "scale_factor": 0.01,
        "generator_backend": "benchbox-datagen",
        "tables": {"obt": {"formats": {"parquet": []}}},
    }
    path = tmp_path / MANIFEST_FILENAME
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert FormatConversionOrchestrator().convert_benchmark_tables(path, tmp_path, "parquet", {}) == {}


def test_organized_and_plain_tables_are_both_written_as_parquet_without_delimited_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
    from benchbox.core.tpch.benchmark import TPCHBenchmark
    from benchbox.utils.native_datagen import bind_datagen_backend, bind_native_output

    organization = DataOrganizationConfig(
        table_configs={"region": [SortColumn("r_name", SortOrder.DESC)]}, compression="none", row_group_size=1000
    )
    benchmark = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path, data_organization=organization)
    bind_datagen_backend(benchmark, "native", wheel.__version__)
    bind_native_output(benchmark, "parquet", "gzip")
    calls = _LibraryCalls(monkeypatch)
    benchmark.generate_data()

    assert calls.formats == ["parquet", "parquet"]
    assert not [path for path in _data_files(tmp_path) if ".tbl" in path.name]
    manifest = _manifest(tmp_path)
    assert manifest["formats"] == ["parquet"]
    organized = manifest["tables"]["region"]["formats"]["parquet"][0]
    assert organized["metadata"]["layout_hash"]
    assert organized["sha256"] == _sha256(tmp_path / "region.parquet")
    plain = manifest["tables"]["nation"]["formats"]["parquet"][0]
    assert plain["metadata"]["compression"] == "gzip"
    assert plain["sha256"] == _sha256(tmp_path / "nation.parquet")
    assert benchmark.data_generator.manifest_matches_datagen_identity(manifest)


def test_synthetic_flightdata_source_writes_parquet_with_the_requested_codec(tmp_path: Path) -> None:
    from benchbox.core.flightdata.schema import FLIGHT_SCHEMA
    from benchbox.core.library_synthetic import LibrarySyntheticSource
    from benchbox.utils.datagen_backend import BoundDatagenBackend

    binding = BoundDatagenBackend("benchbox-datagen", wheel.__version__, table_format="parquet", parquet_codec="zstd")
    source = LibrarySyntheticSource("flightdata", "Flight Data", 0.01, FLIGHT_SCHEMA, seed=None, binding=binding)
    tables = source.generate(tmp_path, list(FLIGHT_SCHEMA)[:2])
    assert all(path.suffix == ".parquet" for path in tables.values())
    assert not [path for path in _data_files(tmp_path) if path.suffix in DELIMITED]
    manifest = _manifest(tmp_path)
    assert manifest["formats"] == ["parquet"] and manifest["parquet_compression"] == "zstd"
    assert source.manifest_matches_datagen_identity(manifest)
    assert not LibrarySyntheticSource(
        "flightdata", "Flight Data", 0.01, FLIGHT_SCHEMA, seed=None
    ).manifest_matches_datagen_identity(manifest)


def test_only_covered_native_benchmarks_take_a_parquet_request() -> None:
    from benchbox.utils.native_datagen import native_output_request

    request = {"table_format": "parquet", "table_format_partition_cols": ["x"], "datagen_backend": "legacy"}
    assert native_output_request("tpch", request) is None
    for name in ("tpcdi", "tpcds_obt", "semi_structured"):
        assert native_output_request(name, {**request, "datagen_backend": "native"}) is None
    assert native_output_request("tpch", {"table_format": "vortex", "datagen_backend": "native"}) is None
    for name in ("write_primitives", "transaction_primitives", "datavault"):
        assert native_output_request(name, {"table_format": "parquet", "datagen_backend": "native"}) is not None
        for table_format in ("delta", "iceberg"):
            assert native_output_request(name, {"table_format": table_format, "datagen_backend": "native"}) is None
    with pytest.raises(DatagenBackendError, match="partition columns"):
        native_output_request("tpch", {**request, "datagen_backend": "native"})


def test_datagen_command_writes_parquet_directly_when_asked(tmp_path: Path) -> None:

    output = tmp_path / "out"
    result = CliRunner().invoke(
        cli,
        ["datagen", "--benchmark", "ssb", "--scale", "0.01", "--format", "parquet", "--output", str(output)]
        + ["--datagen-backend", "native"],
    )
    assert result.exit_code == 0, result.output
    files = _data_files(output)
    assert files and {path.suffix for path in files} == {".parquet"}
    assert _manifest(next(path.parent for path in files))["formats"] == ["parquet"]


@pytest.mark.parametrize("name", ["tpch", "tpcds", "tpch_skew", "tsbs_devops", "read_primitives"])
def test_generators_with_their_own_reuse_check_skip_current_parquet_and_regenerate_on_a_codec_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    scale = next(case[1] for case in BENCHMARKS if case[0] == name)
    _benchmark(_config(name, scale, parquet=True), tmp_path).generate_data()
    stamps = {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*.parquet")}
    calls = _LibraryCalls(monkeypatch)
    _benchmark(_config(name, scale, parquet=True), tmp_path).generate_data()
    assert calls.formats == []
    assert {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*.parquet")} == stamps
    _benchmark(_config(name, scale, parquet=True, codec="gzip"), tmp_path).generate_data()
    assert calls.formats == ["parquet"]
    assert _manifest(tmp_path)["parquet_compression"] == "gzip"


@pytest.mark.parametrize("parquet", [False, True], ids=["delimited", "parquet"])
@pytest.mark.parametrize("name", ["write_primitives", "datavault"])
def test_derived_generation_keeps_files_it_does_not_own(tmp_path: Path, name: str, parquet: bool) -> None:
    table = "hub_order" if name == "datavault" else "orders_stage"
    note = tmp_path / f"{table}.notes.txt"
    note.write_text("keep", encoding="utf-8")
    (tmp_path / f"{table}.backup").mkdir()
    _benchmark(_config(name, 0.01, parquet=parquet), tmp_path).generate_data()

    assert note.read_text(encoding="utf-8") == "keep"
    assert (tmp_path / f"{table}.backup").is_dir()
