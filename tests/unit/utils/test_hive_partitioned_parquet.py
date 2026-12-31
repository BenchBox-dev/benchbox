from __future__ import annotations

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, parse_file_layout
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.platforms.base.data_loading import DuckDBParquetHandler
from benchbox.platforms.base.external_scan import detect_external_scan
from benchbox.utils import native_datagen
from benchbox.utils.cloud_storage import CloudStagingPath, DatabricksPath
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256
from benchbox.utils.hive_paths import hive_partition_keys, require_hive_parquet_support
from benchbox.utils.native_datagen import bind_datagen_backend, generate_native_benchmark_tables

wheel = pytest.importorskip("benchbox_datagen")
pytestmark = [pytest.mark.unit, pytest.mark.medium]

TABLES = ("nation", "orders")


class Holder:
    def __init__(self, generator):
        self.data_generator = generator


def layout(**settings) -> DataOrganizationConfig:
    values = {
        "table_partition_configs": {"orders": ["o_orderstatus"]},
        "table_configs": {"orders": [SortColumn("o_orderdate")]},
        "physical_partitioning": True,
    }
    return DataOrganizationConfig(**{**values, **settings})


def generate(root: Path, config: DataOrganizationConfig | None, tables=TABLES, table_format: str | None = None):
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=root, data_organization=config)
    bind_datagen_backend(Holder(generator), "native", wheel.__version__, table_format=table_format)
    schemas = {table: generator._build_schema_registry()[table] for table in tables}
    rows = dict(wheel.row_counts("tpch", 0.01))
    paths = generate_native_benchmark_tables(
        generator, "tpch", root, label="TPC-H", expected_rows={t: rows[t] for t in tables}, schemas=schemas
    )
    return generator, paths


def plain(table: str) -> pa.Table:
    return pa.RecordBatchReader.from_stream(wheel.generate_table("tpch", table, 0.01)).read_all()


def manifest(root: Path) -> dict:
    return json.loads((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def state(root: Path) -> dict[str, tuple[int, str]]:
    return {
        path.relative_to(root).as_posix(): (path.stat().st_mtime_ns, file_sha256(path))
        for path in root.rglob("*.parquet")
    }


ROWS = dict(wheel.row_counts("tpch", 0.01))
OUTPUTS = {
    "hive": lambda root: generate(root, layout(), ROWS),
    "sorted": lambda root: generate(root, layout(table_partition_configs={}, physical_partitioning=False), ROWS),
    "parquet": lambda root: generate(root, None, ROWS, table_format="parquet"),
    "delimited": lambda root: generate(root, None, ROWS),
}


@pytest.mark.parametrize("output", OUTPUTS)
def test_every_layout_can_be_written_twice_through_a_symlinked_folder(tmp_path: Path, output: str) -> None:
    (tmp_path / "volume").mkdir()
    (tmp_path / "tpch").symlink_to(tmp_path / "volume", target_is_directory=True)

    for _ in range(2):
        _, paths = OUTPUTS[output](tmp_path / "tpch")

    assert all(path.is_file() for table in ROWS for path in as_list(paths[table]))


@pytest.mark.parametrize("through_symlink", [False, True])
@pytest.mark.parametrize("after", OUTPUTS)
@pytest.mark.parametrize("before", OUTPUTS)
def test_changing_the_format_leaves_exactly_the_recorded_files(
    tmp_path: Path, before: str, after: str, through_symlink: bool
) -> None:
    real = tmp_path / "data" / "tpch"
    real.mkdir(parents=True)
    root = real
    if through_symlink:
        (tmp_path / "link").symlink_to(tmp_path / "data", target_is_directory=True)
        root = tmp_path / "link" / "tpch"
    OUTPUTS[before](root)
    foreign = real / "orders-notes.txt"
    foreign.write_text("mine", encoding="utf-8")
    for step in (after, before):
        _, paths = OUTPUTS[step](root)
        entries = [
            entry
            for table in manifest(root)["tables"].values()
            for files in table["formats"].values()
            for entry in files
        ]
        on_disk = {path.relative_to(real).as_posix() for path in real.rglob("*") if path.is_file()}
        assert {entry["path"] for entry in entries} == {
            name for name in on_disk if name.endswith(".parquet") or ".tbl" in name
        }
        assert all(path.is_file() for table in ROWS for path in as_list(paths[table]))
        assert sum(entry["row_count"] for entry in entries) == sum(ROWS.values())
        assert foreign.read_text(encoding="utf-8") == "mine"


def as_list(paths) -> list[Path]:
    return paths if isinstance(paths, list) else [paths]


def with_float_money(table: pa.Table) -> pa.Table:
    for index, field in enumerate(table.schema):
        if pa.types.is_decimal(field.type):
            amounts = [None if value is None else float(value) for value in table[field.name].to_pylist()]
            table = table.set_column(index, field.name, pa.array(amounts, pa.float64()))
    return table


def multiset(table: pa.Table, names: list[str]) -> list[tuple]:
    return sorted(zip(*(table[name].to_pylist() for name in names), strict=True), key=repr)


def read_with_every_reader(root: Path, table: str, files: list[Path], columns: dict[str, str], schema: pa.Schema):
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    connection = duckdb.connect()
    connection.execute(f"CREATE TABLE {table} ({', '.join(f'{n} {t}' for n, t in columns.items())})")
    assert DuckDBParquetHandler(None).load_table_bulk(table, files, connection, None, None) == len(files_rows(files))
    reader = connection.cursor()

    class Benchmark:
        def get_schema(self):
            return {table: {"name": table, "columns": [{"name": n, "type": t} for n, t in columns.items()]}}

    scan = detect_external_scan(files, table_name=table, benchmark=Benchmark())
    keys = pa.schema(
        [
            (key, pa.string() if pa.types.is_decimal(schema.field(key).type) else schema.field(key).type)
            for key in hive_partition_keys(files[0])
        ]
    )
    dataset = ds.dataset(root / table, partitioning=ds.partitioning(keys, flavor="hive"))
    return {
        "duckdb": reader.sql(f"SELECT * FROM {table}").to_arrow_table(),
        "external": reader.sql(f"SELECT * FROM {scan.expression}").to_arrow_table(),
        "polars": PolarsDataFrameAdapter()._load_hive_parquet_files(files, columns).collect().to_arrow(),
        "pandas": pa.Table.from_pandas(PandasDataFrameAdapter()._load_hive_parquet_files(files, columns, None)),
        "pyarrow": dataset.to_table().select(list(columns)).cast(schema),
    }


def files_rows(files: list[Path]) -> range:
    import pyarrow.parquet as pq

    return range(sum(pq.ParquetFile(path).metadata.num_rows for path in files))


def assert_every_reader_returns(
    root: Path, table: str, files: list[Path], columns: dict[str, str], expected: pa.Table
) -> None:
    names = expected.column_names
    rows = multiset(expected, names)
    float_rows = multiset(with_float_money(expected), names)
    for reader, loaded in read_with_every_reader(root, table, files, columns, expected.schema).items():
        assert loaded.column_names == names, reader
        assert multiset(loaded, names) == (float_rows if reader == "pandas" else rows), reader


def declared(generator, table: str) -> dict[str, str]:
    return {c["name"]: str(c["type"]) for c in generator._build_schema_registry()[table]["columns"]}


@pytest.mark.parametrize(
    ("table", "key"),
    [
        ("orders", "o_orderstatus"),
        ("orders", "o_orderpriority"),
        ("orders", "o_orderdate"),
        ("customer", "c_nationkey"),
        ("part", "p_brand"),
        ("supplier", "s_acctbal"),
    ],
)
def test_typed_keys_survive_every_reader(tmp_path, table, key):
    config = DataOrganizationConfig(
        table_partition_configs={table: [key]}, physical_partitioning=True, max_partitions=3000
    )
    generator, paths = generate(tmp_path, config, tables=(table,))
    files = as_list(paths[table])
    expected = plain(table)
    names = expected.column_names
    assert all(hive_partition_keys(path) == (key,) for path in files)
    assert len(files) == len(set(expected[key].to_pylist()))

    assert_every_reader_returns(tmp_path, table, files, declared(generator, table), expected)
    with duckdb.connect() as connection:
        discovered = connection.execute(
            f"DESCRIBE SELECT * FROM read_parquet('{tmp_path / table}/**/*.parquet')"
        ).fetchall()
    assert sorted(row[0] for row in discovered) == sorted(names)


def test_composite_partition_rows_survive_every_reader(tmp_path):
    keys = ["o_orderstatus", "o_orderpriority"]
    generator, paths = generate(
        tmp_path, layout(table_partition_configs={"orders": keys}, table_configs={}), tables=("orders",)
    )
    files = as_list(paths["orders"])
    expected = plain("orders")
    assert {hive_partition_keys(path) for path in files} == {tuple(keys)}
    assert len(files) == len(set(zip(*(expected[key].to_pylist() for key in keys), strict=True)))

    assert_every_reader_returns(tmp_path, "orders", files, declared(generator, "orders"), expected)


def test_null_partition_rows_survive_every_reader(tmp_path):
    from benchbox.core.tpcds.generator import TPCDSDataGenerator
    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_organized_tables

    config = layout(table_partition_configs={"store_sales": ["ss_store_sk"]}, table_configs={})
    _, paths = write_native_organized_tables(
        NativeLibraryRequest("tpcds", 0.01), tmp_path, config=config, all_tables=["store_sales"], tables=["store_sales"]
    )
    stream = wheel.generate_table("tpcds", "store_sales", 0.01)
    expected = pa.RecordBatchReader.from_stream(stream).read_all()
    assert 0 < expected["ss_store_sk"].null_count < expected.num_rows
    columns = declared(TPCDSDataGenerator(scale_factor=1, output_dir=tmp_path / "schema"), "store_sales")

    assert_every_reader_returns(tmp_path, "store_sales", as_list(paths["store_sales"]), columns, expected)


def test_escaped_partition_values_are_decoded_without_leaving_the_table_folder(tmp_path):
    import pyarrow.parquet as pq

    encoded = {
        "a%2Fb": "a/b",
        "x%3Dy": "x=y",
        "%2E%2E": "..",
        "two words": "two words",
        "h\u00e9llo \u6771\u4eac": "h\u00e9llo \u6771\u4eac",
        "%2E%2E%2Foutside": "../outside",
    }
    files = []
    for number, folder in enumerate(encoded):
        files.append(tmp_path / "t" / f"tag={folder}" / "part-0.parquet")
        files[-1].parent.mkdir(parents=True)
        pq.write_table(pa.table({"id": [number]}), files[-1])
    for outside in (tmp_path, tmp_path / "outside", tmp_path / "b"):
        outside.mkdir(exist_ok=True)
        pq.write_table(pa.table({"id": [999]}), outside / "part-0.parquet")
    expected = pa.table({"id": pa.array(range(len(encoded)), pa.int64()), "tag": list(encoded.values())})

    assert_every_reader_returns(tmp_path, "t", files, {"id": "BIGINT", "tag": "VARCHAR"}, expected)


def test_parts_split_inside_partitions_in_sorted_order(tmp_path):
    _, paths = generate(tmp_path, layout(parts=4))
    entries = manifest(tmp_path)["tables"]["orders"]["formats"]["parquet"]
    assert [tmp_path / entry["path"] for entry in entries] == paths["orders"]
    limit = -(-15_000 // 4)
    assert all(entry["row_count"] <= limit for entry in entries)
    expected = plain("orders").sort_by([("o_orderstatus", "ascending"), ("o_orderdate", "ascending")])
    keys = pa.concat_tables([pa.table({"k": pq_column(path, "o_orderkey")}) for path in paths["orders"]])
    assert keys["k"].to_pylist() == expected["o_orderkey"].to_pylist()
    assert all(file_sha256(tmp_path / entry["path"]) == entry["sha256"] for entry in entries)


def pq_column(path: Path, name: str):
    import pyarrow.parquet as pq

    return pq.ParquetFile(path).read(columns=[name])[name]


def test_sorted_parts_use_readable_names_and_global_order(tmp_path):
    config = DataOrganizationConfig(table_configs={"orders": [SortColumn("o_orderdate")]}, parts=3)
    _, paths = generate(tmp_path, config)
    assert [path.relative_to(tmp_path).as_posix() for path in paths["orders"]] == [
        f"orders/part-{i:05d}.parquet" for i in range(3)
    ]
    expected = plain("orders").sort_by([("o_orderdate", "ascending")])
    actual = [key for path in paths["orders"] for key in pq_column(path, "o_orderkey").to_pylist()]
    assert actual == expected["o_orderkey"].to_pylist()


def test_unchanged_rerun_keeps_every_file_and_skips_generation(tmp_path, monkeypatch):
    generator, _ = generate(tmp_path, layout())
    before = state(tmp_path)
    assert generator.manifest_matches_datagen_identity(manifest(tmp_path))
    calls = []
    original = wheel.write_tables
    monkeypatch.setattr(wheel, "write_tables", lambda *a, **k: calls.append(k["tables"]) or original(*a, **k))
    generate(tmp_path, layout())
    assert state(tmp_path) == before
    assert calls == [["nation"]]


def test_copied_partitions_are_reused_without_reading_contents(tmp_path, monkeypatch):
    from benchbox.utils.datagen_manifest import verify_file_digests

    source, restored = tmp_path / "source", tmp_path / "restored"
    generator, paths = generate(source, layout())
    shutil.copytree(source, restored, copy_function=shutil.copyfile)
    generator.output_dir = restored
    victim = restored / paths["orders"][1].relative_to(source)
    data = bytearray(victim.read_bytes())
    data[0] ^= 1
    victim.write_bytes(data)
    os.utime(victim, ns=(1, 1))
    recorded = manifest(restored)
    with monkeypatch.context() as patch:
        patch.setattr("benchbox.utils.organized_publication.file_sha256", lambda p: pytest.fail(f"hashed {p}"))
        assert generator.manifest_matches_datagen_identity(recorded)
    with pytest.raises(ValueError, match="Files changed"):
        verify_file_digests(recorded, restored)
    generate(restored, layout())
    verify_file_digests(manifest(restored), restored)
    assert victim.read_bytes() == paths["orders"][1].read_bytes()


@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_only_damaged_tables_are_rewritten(tmp_path, monkeypatch, damage):
    config = layout(table_configs={"orders": [SortColumn("o_orderdate")], "nation": [SortColumn("n_name")]})
    generator, paths = generate(tmp_path, config)
    recorded, before = manifest(tmp_path), state(tmp_path)
    victim = paths["orders"][1]
    if damage == "missing":
        victim.unlink()
    else:
        victim.write_bytes(victim.read_bytes()[:-1])
    assert not generator.manifest_matches_datagen_identity(recorded)
    calls = []
    original = wheel.write_tables
    monkeypatch.setattr(wheel, "write_tables", lambda *a, **k: calls.append(k["tables"]) or original(*a, **k))
    generate(tmp_path, config)
    after = state(tmp_path)
    name = victim.relative_to(tmp_path).as_posix()
    assert calls == [["orders"]]
    assert {k: v for k, v in after.items() if k != name} == {k: v for k, v in before.items() if k != name}
    assert after[name][1] == before[name][1]
    assert generator.manifest_matches_datagen_identity(manifest(tmp_path))


def test_layout_change_replaces_owned_files_only(tmp_path):
    generate(tmp_path, layout())
    generate(tmp_path, layout(table_partition_configs={"orders": ["o_orderpriority"]}))
    folders = {path.name.split("=")[0] for path in (tmp_path / "orders").iterdir()}
    assert folders == {"o_orderpriority"}
    generate(tmp_path, DataOrganizationConfig(table_configs={"orders": [SortColumn("o_orderdate")]}))
    assert (tmp_path / "orders.parquet").is_file() and not (tmp_path / "orders").exists()


@pytest.mark.parametrize("link", [False, True])
def test_foreign_files_block_replacement_without_changing_anything(tmp_path, link):
    generate(tmp_path, layout())
    foreign = tmp_path / "orders" / "o_orderstatus=F" / "mine.parquet"
    if link:
        foreign.symlink_to(tmp_path / MANIFEST_FILENAME)
    else:
        foreign.write_bytes(b"mine")
    before, recorded = state(tmp_path), manifest(tmp_path)
    with pytest.raises(DatagenBackendError, match="does not list it"):
        generate(tmp_path, layout(compression="gzip"))
    assert state(tmp_path) == before and manifest(tmp_path) == recorded
    assert not list(tmp_path.glob(".organized-*"))


@pytest.mark.parametrize("relative", ["orders", "orders/o_orderstatus=F"])
def test_publication_refuses_redirected_partition_ancestors(tmp_path, relative):
    import os
    import subprocess

    root = tmp_path / "dataset"
    generate(root, layout())
    directory = root / relative
    external = tmp_path / "external"
    directory.rename(external)
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(directory), str(external)], check=True)
    else:
        directory.symlink_to(external, target_is_directory=True)
    before = {path: path.read_bytes() for path in external.rglob("*.parquet")}
    recorded = manifest(root)
    with pytest.raises(DatagenBackendError):
        generate(root, layout(compression="gzip"))
    assert before and all(path.read_bytes() == contents for path, contents in before.items())
    assert manifest(root) == recorded


@pytest.mark.parametrize("before_parents", [True, False])
@pytest.mark.parametrize("listed", [False, True])
def test_new_partition_never_overwrites_an_unexpected_file(tmp_path, before_parents, listed):
    from benchbox.utils import organized_publication as publication

    root = tmp_path / "dataset"
    root.mkdir()
    member = root / "orders/key=1/part.parquet"
    if not before_parents:
        member.parent.mkdir(parents=True)

    def collide(moves):
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(b"mine")

    owned = {"orders": [member.relative_to(root).as_posix()]} if listed else {}
    with pytest.raises(DatagenBackendError), publication.publishing_files(root, owned, before_publish=collide) as work:
        source = work / member.relative_to(root)
        source.parent.mkdir(parents=True)
        source.write_bytes(b"new")
    assert member.read_bytes() == b"mine"


@pytest.mark.parametrize("after_isolation", [False, True])
def test_existing_partition_refuses_a_late_file_swap(tmp_path, monkeypatch, after_isolation):
    from benchbox.utils import organized_publication as publication

    root = tmp_path / "dataset"
    root.mkdir()
    member = root / "orders.parquet"
    member.write_bytes(b"old")
    other = tmp_path / "unrelated"
    other.write_bytes(b"new")
    move = publication._move_exclusive

    def replace(source, target, **kwargs):
        if source.name == member.name and target.name == "member":
            if not after_isolation:
                other.replace(member)
            result = move(source, target, **kwargs)
            if after_isolation:
                other.replace(member)
            return result
        return move(source, target, **kwargs)

    monkeypatch.setattr(publication, "_move_exclusive", replace)
    with pytest.raises(DatagenBackendError), publication.publishing_files(root, {"orders": [member.name]}) as work:
        (work / member.name).write_bytes(b"generated")
    assert member.read_bytes() == b"new"
    if after_isolation:
        assert next(root.glob(".benchbox-retiring-*/member")).read_bytes() == b"old"


def test_partition_parent_cannot_redirect_an_inflight_replacement(tmp_path, monkeypatch):
    import os

    from benchbox.utils import organized_publication

    root = tmp_path / "dataset"
    generate(root, layout())
    place = organized_publication._place_staged_file
    external = tmp_path / "external"
    external.mkdir()
    victim = None

    def redirect(source, target, **kwargs):
        nonlocal victim
        if target.parent.parent == root / "orders" and victim is None:
            victim = external / target.name
            victim.write_bytes(b"mine")
            target.parent.rename(tmp_path / "original")
            if os.name != "nt":
                target.parent.symlink_to(external, target_is_directory=True)
        place(source, target, **kwargs)

    monkeypatch.setattr(organized_publication, "_place_staged_file", redirect)
    with pytest.raises((DatagenBackendError, PermissionError)):
        generate(root, layout(compression="gzip"))
    assert victim is not None and victim.read_bytes() == b"mine"


def interrupt_publication_after_two_files(monkeypatch) -> None:
    from benchbox.utils import organized_publication

    place, placed = organized_publication._place_staged_file, []

    def place_two_files(source, target, **kwargs):
        if len(placed) == 2:
            raise OSError("disk detached")
        placed.append(target)
        place(source, target, **kwargs)

    monkeypatch.setattr(organized_publication, "_place_staged_file", place_two_files)


def test_interrupted_publication_resumes_from_identical_files(tmp_path, monkeypatch):
    interrupt_publication_after_two_files(monkeypatch)
    with pytest.raises(OSError, match="disk detached"):
        generate(tmp_path, layout())
    monkeypatch.undo()
    assert not (tmp_path / MANIFEST_FILENAME).exists()
    partial = state(tmp_path)
    assert len(partial) == 2
    generator, _ = generate(tmp_path, layout())
    assert partial.items() <= state(tmp_path).items()
    assert generator.manifest_matches_datagen_identity(manifest(tmp_path))


@pytest.mark.parametrize("start", ["hive", "sorted"])
@pytest.mark.parametrize("resume", ["hive", "sorted", "by_priority", "parquet", "delimited"])
def test_interrupted_layout_change_can_go_forward_or_back(tmp_path, monkeypatch, start, resume):
    outputs = {
        **OUTPUTS,
        "by_priority": lambda root: generate(
            root, layout(table_partition_configs={"orders": ["o_orderpriority"]}), ROWS
        ),
    }
    outputs[resume](tmp_path / "expected")
    root = tmp_path / "data"
    outputs[start](root)
    interrupt_publication_after_two_files(monkeypatch)
    with pytest.raises(OSError, match="disk detached"):
        outputs["by_priority"](root)
    monkeypatch.undo()
    assert not (root / MANIFEST_FILENAME).exists()
    outputs[resume](root)
    names = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    expected = {
        p.relative_to(tmp_path / "expected").as_posix() for p in (tmp_path / "expected").rglob("*") if p.is_file()
    }
    assert names - {".benchbox.lock"} == expected - {".benchbox.lock"}


def clickbench(root: Path, column: str, **values) -> None:
    from benchbox.utils.native_datagen import NativeLibraryRequest, build_library_layout, write_native_organized_tables

    config = layout(table_partition_configs={"hits": [column]}, table_configs={}, **values)
    assert build_library_layout(config, ["hits"])
    write_native_organized_tables(NativeLibraryRequest("clickbench", 0.001), root, config=config, all_tables=["hits"])


def test_empty_string_keys_are_refused_before_anything_is_published(tmp_path):
    from benchbox.utils.datagen_backend import DatagenBackendError

    with pytest.raises(DatagenBackendError, match=r"ParamCurrency.*empty strings"):
        clickbench(tmp_path, "ParamCurrency")
    assert not list(tmp_path.rglob("*.parquet"))


def test_nullable_text_keys_with_nulls_are_refused_before_anything_is_published(tmp_path):
    from benchbox.utils.datagen_backend import DatagenBackendError
    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_organized_tables

    config = layout(table_partition_configs={"customer": ["c_salutation"]}, table_configs={})
    with pytest.raises(DatagenBackendError, match=r"c_salutation.*NULLs or empty strings"):
        write_native_organized_tables(
            NativeLibraryRequest("tpcds", 0.01), tmp_path, config=config, all_tables=["customer"], tables=["customer"]
        )
    assert not list(tmp_path.rglob("*.parquet"))


def test_real_null_keys_are_read_back_as_null(tmp_path):
    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_organized_tables

    config = layout(table_partition_configs={"store_sales": ["ss_store_sk"]}, table_configs={})
    _, paths = write_native_organized_tables(
        NativeLibraryRequest("tpcds", 0.01), tmp_path, config=config, all_tables=["store_sales"], tables=["store_sales"]
    )
    stream = wheel.generate_table("tpcds", "store_sales", 0.01)
    expected = pa.RecordBatchReader.from_stream(stream).read_all()["ss_store_sk"].null_count
    assert expected > 0
    files = [str(path) for path in as_list(paths["store_sales"])]
    query = "SELECT count(*) FROM read_parquet(?, hive_partitioning=true) WHERE ss_store_sk IS NULL"
    with duckdb.connect() as connection:
        assert connection.execute(query, [files]).fetchone() == (expected,)


@pytest.mark.parametrize("parts", [1, 3])
def test_motherduck_loads_every_recorded_part_and_refuses_partitions(tmp_path, parts):
    from unittest.mock import MagicMock

    from benchbox.platforms.motherduck import MotherDuckAdapter

    adapter = MotherDuckAdapter(token="token")
    order = {"orders": [SortColumn("o_orderdate")], "nation": [SortColumn("n_name")]}
    split = layout(table_configs=order, table_partition_configs={}, physical_partitioning=False, parts=parts)
    generate(tmp_path / "split", split)
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE benchbox_database_marker (id INTEGER)")
        for table in TABLES:
            source = tmp_path / "split" / table
            files = [str(p) for p in source.rglob("*.parquet")] or [str(source.with_suffix(".parquet"))]
            connection.execute(f"CREATE TABLE {table} AS SELECT * FROM read_parquet(?) LIMIT 0", [files])
        counts, _, _ = adapter.load_data(MagicMock(), connection, tmp_path / "split")
        assert counts == {table: ROWS[table] for table in TABLES}
    generate(tmp_path / "hive", layout())
    with pytest.raises(ValueError, match="Hive-partitioned"):
        adapter.load_data(MagicMock(), MagicMock(), tmp_path / "hive")


def test_cloud_spark_staging_refuses_partition_directories(tmp_path):
    from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging

    generate(tmp_path, layout())
    with pytest.raises(ValueError, match="Hive-partitioned"):
        CloudSparkStaging.from_uri(f"file://{tmp_path / 'staged'}").stage_dataset(
            ["orders"], tmp_path, benchmark="tpch", scale=0.01, file_format="parquet", platform_name="spark"
        )


def test_failed_generation_keeps_the_previous_dataset(tmp_path):
    generate(tmp_path, layout())
    before, recorded = state(tmp_path), manifest(tmp_path)
    with pytest.raises(ValueError, match="max_partitions=2"):
        generate(tmp_path, layout(compression="gzip", max_partitions=2))
    assert state(tmp_path) == before and manifest(tmp_path) == recorded


def test_concurrent_generation_publishes_one_consistent_dataset(tmp_path):
    with ThreadPoolExecutor(2) as pool:
        results = [f.result() for f in [pool.submit(generate, tmp_path, layout()) for _ in range(2)]]
    assert results[0][1] == results[1][1]
    assert results[0][0].manifest_matches_datagen_identity(manifest(tmp_path))
    assert not list(tmp_path.glob(".organized-*"))


def test_the_partition_limit_does_not_change_dataset_identity(tmp_path):
    generate(tmp_path, layout())
    generator, _ = generate(tmp_path / "other", layout(max_partitions=5))
    assert generator.manifest_matches_datagen_identity(manifest(tmp_path / "other"))
    first, second = manifest(tmp_path), manifest(tmp_path / "other")
    assert first["data_generation_identity_hash"] == second["data_generation_identity_hash"]
    assert first["layout_hashes"] == second["layout_hashes"]


def test_partition_files_follow_a_moved_dataset(tmp_path):
    generator, _ = generate(tmp_path / "a", layout())
    shutil.move(tmp_path / "a", tmp_path / "b")
    generator.output_dir = tmp_path / "b"
    assert generator.manifest_matches_datagen_identity(manifest(tmp_path / "b"))


@pytest.mark.parametrize("platform", ["postgresql", "datafusion", "clickhouse-local"])
def test_platforms_without_partition_support_refuse_hive_files(platform):
    files = [Path("/data/orders/o_orderstatus=F/part-00000.parquet")]
    with pytest.raises(ValueError, match=r"cannot load Hive-partitioned Parquet \(orders\)"):
        require_hive_parquet_support(platform, {"orders": files, "nation": [Path("/data/nation.parquet")]})
    require_hive_parquet_support(platform, {"orders": [Path("/runs/run=1/orders.tbl")]})
    require_hive_parquet_support("duckdb", {"orders": files})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("parts=4", {"parts": 4}),
        (
            "sort=Trade.t_dts, sort=trade.t_id,cluster=WatchHistory.w_c_id,cluster=WatchHistory.w_s_symb",
            {
                "table_configs": {"trade": [{"name": "t_dts", "order": "asc"}, {"name": "t_id", "order": "asc"}]},
                "table_cluster_configs": {"watchhistory": ["w_c_id", "w_s_symb"]},
            },
        ),
        (
            "partition=Orders.o_orderstatus, parts=4,partition=nation.n_name,partition=orders.o_clerk,max-partitions=20",
            {
                "physical_partitioning": True,
                "table_partition_configs": {"orders": ["o_orderstatus", "o_clerk"], "nation": ["n_name"]},
                "parts": 4,
                "max_partitions": 20,
            },
        ),
    ],
)
def test_file_layout_text(text, expected):
    assert parse_file_layout(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "hive", "parts", "parts=0", "parts=-1", "parts=²", "partitioned=1", "parts=2,parts=3", "max-partitions=5"]
    + ["sort=Trade", "cluster=.t_id", "sort=Trade.t_id,sort=trade.T_ID"],
)
def test_invalid_file_layout_text(text):
    with pytest.raises(ValueError):
        parse_file_layout(text)


SINGLE_FILE = DataOrganizationConfig(table_configs={"orders": [SortColumn("o_orderdate")]})


@pytest.mark.parametrize("link", [False, True])
@pytest.mark.parametrize(("config", "table_format"), [(None, "parquet"), (SINGLE_FILE, None)], ids=["plain", "sorted"])
def test_a_single_parquet_file_that_is_not_listed_is_never_replaced(tmp_path, config, table_format, link):
    foreign = tmp_path / "orders.parquet"
    if link:
        foreign.symlink_to(tmp_path / "elsewhere.parquet")
    else:
        foreign.write_bytes(b"mine")
    with pytest.raises(DatagenBackendError, match="does not list it"):
        generate(tmp_path, config, table_format=table_format)
    assert [path.name for path in tmp_path.iterdir()] == ["orders.parquet"]
    assert link or foreign.read_bytes() == b"mine"


@pytest.mark.parametrize(
    ("foreign", "table_format"), [("orders.parquet", None), ("orders.tbl", "parquet")], ids=["delimited", "parquet"]
)
def test_generation_leaves_unlisted_files_of_the_other_format_alone(tmp_path, foreign, table_format):
    (tmp_path / foreign).write_bytes(b"mine")
    generate(tmp_path, None, ROWS, table_format=table_format)
    generate(tmp_path, None, ROWS, table_format=table_format)
    assert (tmp_path / foreign).read_bytes() == b"mine"


def test_partitioning_a_table_keeps_unlisted_delimited_files(tmp_path):
    names = ("orders.tbl", "orders.tbl.7")
    for name in names:
        (tmp_path / name).write_bytes(b"mine")
    generate(tmp_path, layout(), ROWS)
    assert [(tmp_path / name).read_bytes() for name in names] == [b"mine", b"mine"]


@pytest.mark.parametrize("config", [None, SINGLE_FILE], ids=["plain", "sorted"])
def test_an_unlisted_parquet_file_is_kept_even_if_benchbox_wrote_it(tmp_path, config):
    generate(tmp_path, None, ROWS, table_format="parquet")
    (tmp_path / MANIFEST_FILENAME).unlink()
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.parquet")}
    with pytest.raises(DatagenBackendError, match="[.]parquet: this dataset's manifest does not list it"):
        generate(tmp_path, config, ROWS, table_format="parquet" if config is None else None)
    assert {path.name: path.read_bytes() for path in tmp_path.glob("*.parquet")} == before


@pytest.mark.parametrize("partitioned", [False, True])
def test_a_text_run_removes_the_sorted_files_of_an_interrupted_mixed_run(tmp_path, monkeypatch, partitioned):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(native_datagen, "publish_native_tables", interrupted)
        with pytest.raises(KeyboardInterrupt):
            generate(tmp_path, layout() if partitioned else SINGLE_FILE, table_format="parquet")
    assert list(tmp_path.glob("orders*"))

    generate(tmp_path, None, ROWS)

    assert [path.name for path in tmp_path.glob("orders*")] == ["orders.tbl"]


def test_an_interrupted_mixed_parquet_run_can_be_repeated(tmp_path, monkeypatch):
    write = native_datagen.write_native_tables

    def interrupted(request, output_dir, **kwargs):
        write(request, output_dir, **kwargs)
        (output_dir / "nation.parquet").write_bytes(b"partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(native_datagen, "write_native_tables", interrupted)
    with pytest.raises(KeyboardInterrupt):
        generate(tmp_path, SINGLE_FILE, table_format="parquet")
    monkeypatch.undo()
    generate(tmp_path, SINGLE_FILE, table_format="parquet")
    assert pq.read_metadata(tmp_path / "nation.parquet").num_rows == ROWS["nation"]


@pytest.mark.parametrize("wrapper", [CloudStagingPath, DatabricksPath])
@pytest.mark.parametrize("config", [SINGLE_FILE, layout()], ids=["sorted", "hive"])
def test_organized_parquet_is_written_through_cloud_staging_paths(tmp_path, wrapper, config):
    generate(wrapper(tmp_path / "staged", "s3://bucket/data"), config)
    assert manifest(tmp_path / "staged")["tables"].keys() == set(TABLES)


def test_changing_the_format_removes_the_listed_files_of_the_old_one(tmp_path):
    for table_format, kept in ((None, ".tbl"), ("parquet", ".parquet"), (None, ".tbl")):
        generate(tmp_path, None, ROWS, table_format=table_format)
        assert {path.suffix for path in tmp_path.glob("orders.*")} == {kept}


@pytest.mark.parametrize("escape", ["relative", "absolute"])
def test_recorded_paths_outside_the_dataset_do_not_pass_the_digest_check(tmp_path, escape):
    root = tmp_path / "data"
    generator, _ = generate(root, layout())
    recorded = manifest(root)
    assert generator.manifest_matches_datagen_identity(recorded)
    entry = recorded["tables"]["orders"]["formats"]["parquet"][0]
    outside = tmp_path / "outside.parquet"
    outside.write_bytes((root / entry["path"]).read_bytes())
    entry["path"] = "../outside.parquet" if escape == "relative" else str(outside)

    assert not generator.manifest_matches_datagen_identity(recorded)
