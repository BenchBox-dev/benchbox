from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.core.tpch_skew.generator import TPCHSkewDataGenerator
from benchbox.utils.data_validation import BenchmarkDataValidator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import bind_datagen_backend, native_raw_table_inventory, write_native_tables

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PARTITIONED_TABLES = {"customer": 10, "nation": 25}


def _fake_library(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict[str, object]],
    rows: dict[str, int] | None = None,
    *,
    sharded: set[str] | None = None,
) -> None:
    module = ModuleType("benchbox_datagen")
    module.__version__ = "0.1.0"
    table_rows = PARTITIONED_TABLES if rows is None else rows
    sharded = set(table_rows) - {"nation", "region"} if sharded is None else sharded

    def write_tables(
        benchmark,
        scale_factor,
        output_dir,
        format="parquet",
        compression=None,
        threads=None,
        parts=1,
        seed=None,
        options=None,
        tables=None,
    ):
        calls.append({"benchmark": benchmark, "format": format, "parts": parts})
        codec_suffix = ".gz" if compression else ""
        stats = []
        for table, count in table_rows.items():
            splits = parts if table in sharded else 1
            base, extra = divmod(count, splits)
            for index in range(splits):
                share = base + (1 if index < extra else 0)
                suffix = f".{index + 1}" if splits > 1 else ""
                path = Path(output_dir) / f"{table}.tbl{suffix}{codec_suffix}"
                path.write_text("".join(f"{table}-{index}-{row}|\n" for row in range(share)), encoding="utf-8")
                stats.append(SimpleNamespace(table=table, path=str(path), rows=share, bytes=path.stat().st_size))
        return stats

    module.write_tables = write_tables
    module.table_scales = lambda *_: {table: {"source_rows": 1_000_000} for table in sharded}
    monkeypatch.setattr("benchbox.utils.native_datagen.load_benchbox_datagen", lambda: module)


def _native_tpch(tmp_path: Path, parallel: int) -> TPCHDataGenerator:
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=parallel, force_regenerate=True)
    bind_datagen_backend(
        SimpleNamespace(__dict__={"data_generator": generator}, data_generator=generator), "native", "0.1.0"
    )
    return generator


def _paths(value: Path | list[Path]) -> list[Path]:
    assert isinstance(value, list)
    return value


def _manifest(directory: Path) -> dict:
    return json.loads((directory / "_datagen_manifest.json").read_text(encoding="utf-8"))


def test_write_native_tables_requests_parts_and_groups_them_by_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls)

    generation = write_native_tables("tpch", 0.01, tmp_path, parts=3)

    assert calls == [{"benchmark": "tpch", "format": "tbl", "parts": 3}]
    customer = generation.files["customer"]
    assert [part.path.name for part in customer.parts] == ["customer.tbl.1", "customer.tbl.2", "customer.tbl.3"]
    assert [part.rows for part in customer.parts] == [4, 3, 3]
    assert customer.rows == 10
    assert customer.size_bytes == sum(part.path.stat().st_size for part in customer.parts)
    assert [part.path.name for part in generation.files["nation"].parts] == ["nation.tbl"]


def test_write_native_tables_defaults_to_whole_tables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls)

    generation = write_native_tables("tpch", 0.01, tmp_path)

    assert calls[0]["parts"] == 1
    assert [part.path.name for part in generation.files["customer"].parts] == ["customer.tbl"]


def test_part_files_keep_their_index_when_the_extension_is_renamed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_library(monkeypatch, [], {"item": 4})

    generation = write_native_tables("tpcds", 1.0, tmp_path, parts=2)

    assert [part.path.name for part in generation.files["item"].parts] == ["item.dat.1", "item.dat.2"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["item.dat.1", "item.dat.2"]


def test_tpch_manifest_lists_every_part_with_rows_and_sizes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls)
    generator = _native_tpch(tmp_path, parallel=3)

    tables = generator.generate()

    assert calls[0]["parts"] == 3
    assert [path.name for path in _paths(tables["customer"])] == ["customer.tbl.1", "customer.tbl.2", "customer.tbl.3"]
    assert tables["nation"] == tmp_path / "nation.tbl"
    manifest = _manifest(tmp_path)
    assert manifest["parallel"] == 3
    entries = manifest["tables"]["customer"]["formats"]["tbl"]
    assert [entry["path"] for entry in entries] == ["customer.tbl.1", "customer.tbl.2", "customer.tbl.3"]
    assert [entry["row_count"] for entry in entries] == [4, 3, 3]
    assert [entry["size_bytes"] for entry in entries] == [
        (tmp_path / entry["path"]).stat().st_size for entry in entries
    ]
    assert len(manifest["tables"]["nation"]["formats"]["tbl"]) == 1


def test_a_single_process_generator_still_writes_whole_tables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls)
    generator = _native_tpch(tmp_path, parallel=1)

    tables = generator.generate()

    assert calls[0]["parts"] == 1
    assert tables["customer"] == tmp_path / "customer.tbl"
    assert len(_manifest(tmp_path)["tables"]["customer"]["formats"]["tbl"]) == 1


def test_tpcds_requests_its_configured_parts_and_records_parallel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls, {"item": 6})
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, parallel=2, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)

    tables = generator.generate()

    assert calls[0]["parts"] == 2
    assert [path.name for path in tables["item"]] == ["item.dat.1", "item.dat.2"]
    manifest = _manifest(tmp_path)
    assert manifest["parallel"] == 2
    assert [entry["row_count"] for entry in manifest["tables"]["item"]["formats"]["tbl"]] == [3, 3]


@pytest.mark.parametrize(("cached", "requested"), [(1, 4), (4, 1), (4, 4)])
def test_tpcds_regenerates_only_when_shardable_tables_have_the_wrong_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cached: int, requested: int
) -> None:
    calls: list[dict[str, object]] = []
    rows = dict.fromkeys(BenchmarkDataValidator.TPCDS_TABLE_EXPECTATIONS, 8)
    _fake_library(monkeypatch, calls, rows, sharded={"inventory"})
    generator = TPCDSDataGenerator(scale_factor=1, output_dir=tmp_path, parallel=cached)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    generator.validator.table_expectations = {
        table: replace(generator.validator.table_expectations[table], expected_rows=count)
        for table, count in rows.items()
    }
    generator.generate()
    before = _manifest(tmp_path)
    generator.parallel = requested

    expected = (
        [tmp_path / "inventory.dat"]
        if requested == 1
        else [tmp_path / f"inventory.dat.{index}" for index in range(1, requested + 1)]
    )
    paths = generator.generate()
    assert paths["inventory"] == expected
    assert paths["item"] == [tmp_path / "item.dat"]
    manifest = _manifest(tmp_path)
    assert generator.manifest_matches_datagen_identity(manifest)
    del manifest["tables"]["income_band"]
    assert not generator.manifest_matches_datagen_identity(manifest)
    assert len(calls) == (1 if cached == requested else 2)
    assert _manifest(tmp_path)["base_constants_hash"] == before["base_constants_hash"]


def test_legacy_tpcds_returns_validated_native_parts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls, {"inventory": 8, "item": 8}, sharded={"inventory"})
    generator = TPCDSDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=4, compression_type="none")
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    generator.validator.table_expectations = {
        table: replace(generator.validator.table_expectations[table], expected_rows=8)
        for table in ("inventory", "item")
    }
    native_paths = generator.generate()
    generator.datagen_binding = BoundDatagenBackend("legacy")
    (tmp_path / "inventory.dat").write_bytes(b"stale whole table\n")

    assert generator.generate() == native_paths
    assert len(calls) == 1

    manifest = _manifest(tmp_path)
    manifest["tables"]["inventory"]["formats"]["csv"] = [
        {"path": "inventory.dat", "size_bytes": (tmp_path / "inventory.dat").stat().st_size, "row_count": 8}
    ]
    manifest["format_preference"] = ["csv", "tbl"]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def reject_native_layout(_: Path) -> dict[str, list[Path]]:
        raise RuntimeError("regenerate incompatible cache")

    monkeypatch.setattr(generator, "_regenerate_tracked", reject_native_layout)
    with pytest.raises(RuntimeError, match="regenerate incompatible cache"):
        generator.generate()


def test_organized_tpcds_reuses_whole_raw_table_with_historical_parallel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn

    calls: list[dict[str, object]] = []
    rows = dict.fromkeys(BenchmarkDataValidator.TPCDS_TABLE_EXPECTATIONS, 8)
    _fake_library(monkeypatch, calls, rows, sharded=set())
    generator = TPCDSDataGenerator(scale_factor=1, output_dir=tmp_path, parallel=1)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    generator.validator.table_expectations = {
        name: replace(expectation, expected_rows=8)
        for name, expectation in generator.validator.table_expectations.items()
    }
    generator.generate()
    manifest = _manifest(tmp_path)
    manifest["parallel"] = 2
    generator.parallel = 4
    generator._data_organization_config = DataOrganizationConfig(
        table_configs={"inventory": [SortColumn("inv_date_sk")]}
    )
    manifest["data_organization"] = generator._native_layout(manifest["tables"])
    artifact = tmp_path / "inventory.parquet"
    artifact.write_bytes(b"organized")
    manifest["tables"]["inventory"]["formats"]["parquet"] = [
        {"path": artifact.name, "size_bytes": artifact.stat().st_size, "row_count": 8}
    ]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert generator.manifest_matches_datagen_identity(manifest)
    assert generator.generate()["inventory"] == [artifact]
    assert len(calls) == 1

    (tmp_path / "inventory.dat").unlink()
    assert not generator.manifest_matches_datagen_identity(manifest)


def test_native_tpch_identity_accepts_a_legacy_subset(tmp_path: Path) -> None:
    generator = _native_tpch(tmp_path, parallel=1)
    nation = tmp_path / "nation.tbl"
    nation.write_bytes(b"legacy")
    manifest = {"benchmark": "tpch", "tables": {"nation": [{"path": nation.name, "size_bytes": 6}]}}

    assert generator.manifest_matches_datagen_identity(manifest)


def test_tpch_skew_writes_and_reuses_multi_part_tables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    skew_tables = {
        "customer": 6,
        "lineitem": 9,
        "nation": 25,
        "orders": 6,
        "part": 6,
        "partsupp": 6,
        "region": 5,
        "supplier": 6,
    }
    _fake_library(monkeypatch, calls, skew_tables)
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=3)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")

    first = generator.generate()
    second = generator.generate()

    assert len(calls) == 1
    assert calls[0]["parts"] == 3
    assert [path.name for path in _paths(first["lineitem"])] == ["lineitem.tbl.1", "lineitem.tbl.2", "lineitem.tbl.3"]
    assert second == first
    manifest = _manifest(tmp_path)
    assert manifest["parallel"] == 3
    assert len(manifest["tables"]["lineitem"]["formats"]["tbl"]) == 3


@pytest.mark.parametrize(
    "damage",
    [
        "missing_table",
        "missing_file",
        "duplicate_part",
        "wrong_index",
        "directory",
        "size",
        "duplicate_nation",
        "codec",
    ],
)
def test_skew_regenerates_an_incomplete_delimited_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: str
) -> None:
    calls: list[dict[str, object]] = []
    rows = dict.fromkeys(("customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"), 8)
    _fake_library(monkeypatch, calls, rows)
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=2)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    expected = generator.generate()
    manifest = _manifest(tmp_path)
    orders = manifest["tables"]["orders"]["formats"]["tbl"]
    if damage == "missing_table":
        del manifest["tables"]["orders"]
    elif damage == "missing_file":
        (tmp_path / orders[1]["path"]).unlink()
    elif damage == "duplicate_part":
        orders[1] = orders[0]
    elif damage == "duplicate_nation":
        nation = manifest["tables"]["nation"]["formats"]["tbl"]
        nation.append(nation[0])
    elif damage == "directory":
        shard = tmp_path / orders[1]["path"]
        shard.unlink()
        shard.mkdir()
    elif damage == "size":
        (tmp_path / orders[1]["path"]).write_bytes(b"short\n")
    elif damage == "codec":
        shard = tmp_path / orders[1]["path"]
        shard.rename(shard.with_name(shard.name + ".gz"))
        orders[1]["path"] += ".gz"
    else:
        wrong = tmp_path / "orders.tbl.3"
        (tmp_path / orders[1]["path"]).rename(wrong)
        orders[1]["path"] = wrong.name
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    if damage not in {"missing_file", "directory", "size", "codec"}:
        assert not generator.manifest_matches_datagen_identity(manifest)
    assert generator.generate() == expected
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("generator_class", "table", "suffix"),
    [
        (TPCHDataGenerator, "orders", "tbl"),
        (TPCDSDataGenerator, "inventory", "dat"),
        (TPCHSkewDataGenerator, "orders", "tbl"),
    ],
)
@pytest.mark.parametrize("alternate_codec", [False, True])
def test_native_output_collisions_preserve_cache_until_all_reserved_paths_are_safe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generator_class, table: str, suffix: str, alternate_codec: bool
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(monkeypatch, calls, {table: 8})
    generator = generator_class(scale_factor=1, output_dir=tmp_path, parallel=2, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    generator.generate()
    before = _manifest(tmp_path)
    blocked = tmp_path / f"{table}.{suffix}.2{'.gz' if alternate_codec else ''}"
    if not alternate_codec:
        blocked.unlink()
    blocked.mkdir()
    (blocked / "keep").write_text("user data", encoding="utf-8")
    empty = tmp_path / f"{table}.{suffix}.2.zst"
    empty.mkdir()

    with pytest.raises(IsADirectoryError, match=blocked.name):
        generator.generate()

    assert _manifest(tmp_path) == before
    assert (tmp_path / f"{table}.{suffix}.1").is_file()
    assert (blocked / "keep").read_text(encoding="utf-8") == "user data"
    assert empty.is_dir()

    (blocked / "keep").unlink()
    generator.generate()

    assert not empty.exists()
    if alternate_codec:
        assert not blocked.exists()
    else:
        assert blocked.is_file()
    assert len(calls) == 2


@pytest.mark.parametrize(
    "damage",
    ["missing_raw", "missing_file", "gapped", "prefix", "duplicate", "size", "dimension_shard", "organized_directory"],
)
def test_organized_cache_validates_the_recorded_raw_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: str
) -> None:
    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn

    calls: list[dict[str, object]] = []
    generator = _native_tpch(tmp_path, parallel=3)
    rows = dict.fromkeys(generator.validator.table_expectations, 12)
    _fake_library(monkeypatch, calls, rows)
    generator.generate()
    manifest = _manifest(tmp_path)
    fmt = "iceberg" if damage == "organized_directory" else "parquet"
    generator._data_organization_config = DataOrganizationConfig(
        table_configs={"orders": [SortColumn("o_orderkey")]}, output_format=fmt
    )
    manifest["data_organization"] = generator._native_layout(manifest["tables"])
    formats = manifest["tables"]["orders"]["formats"]
    raw = formats["tbl"]
    organized = tmp_path / f"orders.{fmt}"
    is_directory = fmt == "iceberg"
    if is_directory:
        organized.mkdir()
        artifact = organized / "data"
    else:
        artifact = organized
    artifact.write_bytes(b"organized")
    formats[fmt] = [
        {"path": organized.name, "size_bytes": artifact.stat().st_size, "row_count": 12, "is_directory": is_directory}
    ]
    generator.parallel = 1
    assert not generator.manifest_matches_datagen_identity(manifest)
    generator.parallel = 3
    assert generator.manifest_matches_datagen_identity(manifest)
    raw.reverse()
    assert native_raw_table_inventory(tmp_path, manifest, "orders").paths == [
        tmp_path / f"orders.tbl.{index}" for index in range(1, 4)
    ]
    if damage == "missing_raw":
        del formats["tbl"]
    elif damage == "missing_file":
        (tmp_path / raw[0]["path"]).unlink()
    elif damage == "gapped":
        del raw[1]
    elif damage == "prefix":
        del raw[0]
    elif damage == "duplicate":
        raw[0] = raw[1]
    elif damage == "dimension_shard":
        dimension = manifest["tables"]["nation"]["formats"]["tbl"][0]
        (tmp_path / dimension["path"]).rename(tmp_path / "nation.tbl.1")
        dimension["path"] = "nation.tbl.1"
    elif damage == "organized_directory":
        artifact.unlink()
    else:
        (tmp_path / raw[0]["path"]).write_bytes(b"short")

    assert not generator.manifest_matches_datagen_identity(manifest)
    if damage != "organized_directory":
        table = "nation" if damage == "dimension_shard" else "orders"
        with pytest.raises(ValueError):
            native_raw_table_inventory(tmp_path, manifest, table)


def test_skew_does_not_accept_a_surviving_shard_as_a_whole_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    rows = dict.fromkeys(("customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"), 8)
    _fake_library(monkeypatch, calls, rows)
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=2)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    generator.generate()
    manifest = _manifest(tmp_path)
    for table in manifest["tables"].values():
        del table["formats"]["tbl"][:-1]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    generator.parallel = 1

    assert not generator.manifest_matches_datagen_identity(manifest)
    assert generator.generate()["orders"] == tmp_path / "orders.tbl"
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("name", "table"), [("tpch", "nation"), ("tpch", "region"), ("tpch", "orders"), ("tpch_skew", "orders")]
)
def test_native_tpch_rejects_cache_that_omits_a_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, table: str
) -> None:
    from benchbox import TPCH, TPCHSkew
    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.utils.data_validation import BenchmarkDataValidator

    benchmark_class = TPCH if name == "tpch" else TPCHSkew
    benchmark = benchmark_class(scale_factor=0.01, output_dir=tmp_path, parallel=2)
    generator = benchmark._impl.data_generator
    calls: list[dict[str, object]] = []
    expectations = BenchmarkDataValidator("tpch", 0.01).table_expectations
    rows = {table_name: expectation.expected_rows for table_name, expectation in expectations.items()}
    _fake_library(monkeypatch, calls, rows)
    bind_datagen_backend(benchmark, "native", "0.1.0")
    expected = generator.generate()
    config = BenchmarkConfig(name=name, display_name="TPC-H", scale_factor=0.01)
    assert _validate_manifest_if_present(benchmark, config, quiet=True)[0]
    manifest = _manifest(tmp_path)
    del manifest["tables"][table]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert not _validate_manifest_if_present(benchmark, config, quiet=True)[0]
    assert generator.generate() == expected
    assert len(calls) == 2


@pytest.mark.parametrize(("before_parts", "after_parts"), [(1, 4), (4, 1), (4, 3), (4, 4)])
def test_tpch_cache_uses_actual_part_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, before_parts: int, after_parts: int
) -> None:
    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig

    calls: list[dict[str, object]] = []
    first = _native_tpch(tmp_path, parallel=before_parts)
    rows = {name: expectation.expected_rows for name, expectation in first.validator.table_expectations.items()}
    _fake_library(monkeypatch, calls, rows)
    first.generate()
    before = _manifest(tmp_path)
    before["parallel"] = after_parts
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(before), encoding="utf-8")

    from benchbox import TPCH

    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path, parallel=after_parts)
    bind_datagen_backend(benchmark, "native", "0.1.0")
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01)
    assert _validate_manifest_if_present(benchmark, config, quiet=True)[0] is (before_parts == after_parts)

    tables = benchmark._impl.data_generator.generate()
    expected = (
        tmp_path / "customer.tbl"
        if after_parts == 1
        else [tmp_path / f"customer.tbl.{index}" for index in range(1, after_parts + 1)]
    )
    assert tables["customer"] == expected
    assert tables["nation"] == tmp_path / "nation.tbl"
    assert tables["region"] == tmp_path / "region.tbl"
    assert len(calls) == (1 if before_parts == after_parts else 2)
    assert _manifest(tmp_path)["base_constants_hash"] == before["base_constants_hash"]
    assert benchmark._impl.data_generator.generate() == tables
    assert len(calls) == (1 if before_parts == after_parts else 2)


@pytest.mark.parametrize(("cached", "requested"), [(1, 4), (4, 1), (4, 4), (1, 1)])
def test_tpcds_sf1_cache_checks_inventory_but_keeps_smaller_tables_whole(
    tmp_path: Path, cached: int, requested: int
) -> None:
    pytest.importorskip("benchbox_datagen")
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, parallel=requested)
    generator.datagen_binding = BoundDatagenBackend("native", None)
    manifest = {
        "benchmark": "tpcds",
        "tables": {
            "inventory": {
                "formats": {
                    "tbl": [
                        {"path": "inventory.dat" if cached == 1 else f"inventory.dat.{index + 1}"}
                        for index in range(cached)
                    ]
                }
            },
            "item": {"formats": {"tbl": [{"path": "item.dat"}]}},
            "store_sales": {"formats": {"tbl": [{"path": "store_sales.dat", "row_count": 2_880_404}]}},
        },
    }

    for table in manifest["tables"].values():
        for entry in table["formats"]["tbl"]:
            (tmp_path / entry["path"]).write_bytes(b"data\n")
            entry["size_bytes"] = 5
    assert generator.manifest_matches_datagen_identity(manifest) is (cached == requested)


@pytest.mark.parametrize("generator_class", [TPCHDataGenerator, TPCDSDataGenerator, TPCHSkewDataGenerator])
def test_parallel_must_be_integral(generator_class, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="integer"):
        generator_class(output_dir=tmp_path, parallel=2.5)


@pytest.mark.parametrize("generator_class", [TPCHDataGenerator, TPCDSDataGenerator, TPCHSkewDataGenerator])
@pytest.mark.parametrize("force", [False, True])
def test_invalid_runtime_parallel_preserves_native_cache(generator_class, force, tmp_path, monkeypatch):
    calls = []
    _fake_library(monkeypatch, calls, {"customer": 8})
    generator = generator_class(scale_factor=1, output_dir=tmp_path, parallel=2, force_regenerate=force)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    generator.generate()
    before = {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}
    assert tmp_path / "_datagen_manifest.json" in before
    for invalid in (0, 65, 2.5, True):
        generator.parallel = invalid
        with pytest.raises(ValueError, match="integer between 1 and 64"):
            generator.generate()
        assert {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()} == before
    assert len(calls) == 1


@pytest.mark.parametrize("parallel", [0, 65])
def test_skew_rejects_invalid_parallel_before_touching_cached_data(tmp_path: Path, parallel: int) -> None:
    existing = tmp_path / "lineitem.tbl"
    existing.write_bytes(b"cached\n")
    with pytest.raises(ValueError, match="between 1 and 64"):
        TPCHSkewDataGenerator(output_dir=tmp_path, parallel=parallel, force_regenerate=True).generate()
    assert existing.read_bytes() == b"cached\n"


def test_skew_facade_returns_flat_part_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from benchbox import TPCHSkew

    _fake_library(monkeypatch, [], {"lineitem": 8, "nation": 25})
    benchmark = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, parallel=2)
    bind_datagen_backend(benchmark, "native", "0.1.0")

    assert benchmark.generate_data() == [
        tmp_path / "lineitem.tbl.1",
        tmp_path / "lineitem.tbl.2",
        tmp_path / "nation.tbl",
    ]


@pytest.mark.parametrize(("directory_only", "error"), [(False, "duplicate"), (True, "file-based")])
def test_dataframe_discovery_rejects_unreadable_manifest_entries(
    tmp_path: Path, directory_only: bool, error: str
) -> None:
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    shard = tmp_path / "orders.tbl.1"
    shard.write_text("1|row|\n", encoding="utf-8")
    directory = tmp_path / "orders.iceberg"
    directory.mkdir()
    formats = (
        {"iceberg": [{"path": directory.name, "is_directory": True}]}
        if directory_only
        else {"tbl": [{"path": shard.name}, {"path": str(shard)}]}
    )
    manifest = {"tables": {"orders": {"formats": formats}}}
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    loader = DataFrameDataLoader(platform="polars-df", cache_dir=tmp_path / "cache")

    with pytest.raises(ValueError, match=error):
        loader.prepare_benchmark_data(SimpleNamespace(name="tpch"), 0.01, tmp_path)


def test_dataframe_distinct_shards_with_same_name_keep_distinct_rows(tmp_path: Path) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    entries = []
    for value in (11, 22):
        folder = tmp_path / str(value)
        folder.mkdir()
        path = folder / "orders.tbl.1"
        path.write_text(f"{value}|row|\n", encoding="utf-8")
        entries.append({"path": str(path.relative_to(tmp_path))})
    manifest = {"tables": {"orders": {"formats": {"tbl": entries}}}}
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    cache = tmp_path / "cache"
    cache.mkdir()
    loader = DataFrameDataLoader(cache_dir=cache)

    sources = loader._discover_files(tmp_path)
    dialects = loader._resolve_file_dialects(SimpleNamespace(), sources, ["orders"])
    output, _ = loader._convert_table_files(
        "orders", sources.paths["orders"], ["id", "text"], None, None, dialects["orders"], cache
    )

    assert [pq.read_table(path)["id"].to_pylist() for path in output] == [[11], [22]]


def test_dataframe_manifest_falls_back_from_unsupported_format(tmp_path: Path) -> None:
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    paths = {"vortex": tmp_path / "orders.vortex", "parquet": tmp_path / "orders.parquet"}
    for path in paths.values():
        path.touch()
    manifest = {
        "format_preference": ["vortex", "parquet"],
        "tables": {"orders": {"formats": {fmt: [{"path": path.name}] for fmt, path in paths.items()}}},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    inventory = DataFrameDataLoader(cache_dir=tmp_path / "cache")._discover_files(tmp_path)
    assert inventory.paths == {"orders": [paths["parquet"]]}


def test_tpcds_regeneration_removes_stale_native_part_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_library(monkeypatch, [], {"item": 4})
    stale = [tmp_path / "item.dat.1", tmp_path / "item.dat.2", tmp_path / "item_1_2.dat"]
    for path in stale:
        path.write_text("stale|\n", encoding="utf-8")
    generator = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, parallel=1, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", None)

    generator.generate()

    assert sorted(path.name for path in tmp_path.glob("item*")) == ["item.dat"]


def test_tpch_skew_regeneration_removes_stale_part_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skew_tables = {"lineitem": 8, "nation": 25}
    _fake_library(monkeypatch, [], skew_tables)
    stale = [tmp_path / "lineitem.tbl", *(tmp_path / f"lineitem.tbl.{index}" for index in range(1, 5))]
    for path in stale:
        path.write_text("stale|\n", encoding="utf-8")
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=2, force_regenerate=True)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")

    generator.generate()

    assert sorted(path.name for path in tmp_path.glob("lineitem*")) == ["lineitem.tbl.1", "lineitem.tbl.2"]


def test_compressed_part_files_keep_their_index_and_codec_suffix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_library(monkeypatch, [], {"item": 4})

    generation = write_native_tables("tpcds", 1.0, tmp_path, compression={"codec": "gzip", "level": 1}, parts=2)

    assert [part.path.name for part in generation.files["item"].parts] == ["item.dat.1.gz", "item.dat.2.gz"]


def test_tpch_skew_cache_survives_a_conversion_to_a_directory_format(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    _fake_library(
        monkeypatch,
        calls,
        dict.fromkeys(("customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"), 8),
    )
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=2)
    generator.datagen_binding = BoundDatagenBackend("native", "0.1.0")
    first = generator.generate()
    manifest = _manifest(tmp_path)
    for table, entry in manifest["tables"].items():
        converted = tmp_path / f"{table}_delta"
        converted.mkdir()
        entry["formats"]["delta"] = [
            {"path": converted.name, "size_bytes": 0, "row_count": 1, "format": "delta", "is_directory": True}
        ]
    manifest["format_preference"] = ["delta", "tbl"]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    second = generator.generate()

    assert len(calls) == 1
    assert second == first
