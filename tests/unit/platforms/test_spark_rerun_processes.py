from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox import TPCH, TransactionPrimitives, WritePrimitives
from benchbox.core.benchmark_table_ownership import STAGING_MANIFEST_TABLES
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER, TUNING_METADATA_TABLE
from benchbox.platforms.spark import SparkAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _leftover_warehouse(root: Path, *, marked: bool) -> Path:
    database = root / "bench.db"
    for name in ("orders", *([DATABASE_MARKER] if marked else [])):
        (database / name).mkdir(parents=True)
        pq.write_table(pa.table({"id": [1]}), database / name / "part-0.parquet")
    return database


def _session(root: Path, known: set[str]) -> Any:
    return SimpleNamespace(
        conf=SimpleNamespace(get=lambda *_: str(root)),
        catalog=SimpleNamespace(currentDatabase=lambda: "bench", tableExists=lambda name: name.strip("`") in known),
    )


def _adapter(monkeypatch: pytest.MonkeyPatch, *, force: bool = False) -> SparkAdapter:
    monkeypatch.setattr("benchbox.platforms.spark.check_platform_dependencies", lambda *_, **__: (True, []))
    return SparkAdapter(database="bench", force_recreate=force)


_CREATED = ["`orders`", "lineitem"]


@pytest.mark.parametrize(("marked", "force"), [(True, False), (False, True)], ids=["marked", "forced"])
def test_leftover_folders_are_cleared_before_any_table_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marked: bool, force: bool
) -> None:
    database = _leftover_warehouse(tmp_path, marked=marked)

    _adapter(monkeypatch, force=force)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)

    assert not (database / "orders").exists()


def test_interrupted_task_output_is_not_committed_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)
    pending = database / "orders" / "_temporary" / "0" / "attempt"
    pending.mkdir(parents=True)
    (pending / "part-0.parquet").write_bytes(b"unfinished")
    adapter = _adapter(monkeypatch)
    adapter._clear_own_orphaned_tables(
        _session(tmp_path, set()), _CREATED, TPCH(scale_factor=0.01, output_dir=tmp_path)
    )
    assert not (database / "orders").exists()


@pytest.mark.parametrize("benchmark_type", [TransactionPrimitives, WritePrimitives])
@pytest.mark.parametrize("manifest", sorted(STAGING_MANIFEST_TABLES))
def test_fresh_load_checks_all_staging_manifests_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, benchmark_type: type, manifest: str
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)
    benchmark = benchmark_type(scale_factor=0.01, output_dir=tmp_path / "source")
    for name in (
        TUNING_METADATA_TABLE,
        "__benchbox_refresh_state__",
        benchmark._impl._STAGING_TABLE_NAMES[0],
        manifest,
    ):
        folder = database / name
        folder.mkdir()
        if name == manifest:
            (folder / "part-0.parquet").write_bytes(b"invalid")
        else:
            pq.write_table(pa.table({"id": [1]}), folder / "part-0.parquet")
    before = {file: file.read_bytes() for file in database.rglob("*.parquet")}
    adapter = _adapter(monkeypatch)
    adapter.benchmark_instance = benchmark
    monkeypatch.setattr(adapter, "_check_load_source", lambda _: None)
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: [])
    with pytest.raises(RuntimeError, match=f"Cannot check stored Spark table {manifest} "):
        adapter._setup_fresh_database_phases(benchmark, _session(tmp_path, set()), None)
    assert {file: file.read_bytes() for file in database.rglob("*.parquet")} == before


def test_regular_finder_metadata_does_not_prevent_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)
    (database / "orders" / ".DS_Store").write_bytes(b"finder")
    _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)
    assert not (database / "orders").exists()


@pytest.mark.parametrize("name", [".DS_Store", ".DS_Store.bak"])
def test_finder_exemption_rejects_links_and_unknown_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)
    target = database / "orders" / name
    if name == ".DS_Store":
        target.symlink_to(target.with_name("part-0.parquet"))
    else:
        target.write_bytes(b"other")
    with pytest.raises(RuntimeError, match="remove a link|unsupported file"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)
    assert target.exists()


@pytest.mark.parametrize("stored", ["excess", "corrupt", "unknown", "link"])
def test_check_all_stored_tables_before_removing_any(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)
    table = database / "orders"
    marker = database / TUNING_METADATA_TABLE
    marker.mkdir()
    (marker / "metadata").write_text("keep", encoding="utf-8")
    if stored == "excess":
        pq.write_table(pa.table({"id": range(15_000)}), table / "part-1.parquet")
    elif stored == "link":
        (table / "link.parquet").symlink_to(table / "part-0.parquet")
    else:
        (table / ("part-1.parquet" if stored == "corrupt" else "other.txt")).write_bytes(b"invalid")
    adapter = _adapter(monkeypatch)
    adapter.benchmark_instance = TPCH(scale_factor=0.01, output_dir=tmp_path / "source")
    with pytest.raises(
        RuntimeError, match=r"orders \(15,001 rows|Cannot check stored Spark table orders|remove a link"
    ):
        adapter._drop_leftover_records(_session(tmp_path, set()))
    assert (table / "part-0.parquet").is_file()
    assert (marker / "metadata").read_text(encoding="utf-8") == "keep"


def test_a_table_spark_knows_keeps_its_folder_even_beside_a_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)

    _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, {"orders"}), _CREATED)

    assert (database / "orders" / "part-0.parquet").exists()


@pytest.mark.parametrize(
    ("case_sensitive", "folder"), [("false", "benchdb.db/dimaccount"), ("true", "BenchDb.db/DimAccount")]
)
def test_a_mixed_case_table_is_looked_up_in_the_folder_spark_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case_sensitive: str, folder: str
) -> None:
    (tmp_path / folder).mkdir(parents=True)
    session = _session(tmp_path, set())
    session.catalog.currentDatabase = lambda: "BenchDb"
    settings = {"spark.sql.warehouse.dir": str(tmp_path), "spark.sql.caseSensitive": case_sensitive}
    session.conf.get = settings.get

    found = _adapter(monkeypatch)._warehouse_table_dir(session, "`DimAccount`")

    assert found == (tmp_path / folder).resolve()


def test_a_refused_load_keeps_the_tuning_records_it_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=False)
    record = database / TUNING_METADATA_TABLE / "part-0.parquet"
    record.parent.mkdir()
    record.write_text("record", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to replace table"):
        _adapter(monkeypatch)._drop_leftover_records(_session(tmp_path, set()))

    assert record.read_text(encoding="utf-8") == "record"


def test_a_leftover_folder_that_cannot_be_removed_stops_the_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leftover_warehouse(tmp_path, marked=True)

    def fail(path: Path) -> None:
        raise PermissionError(path)

    monkeypatch.setattr("benchbox.platforms.spark.shutil", SimpleNamespace(rmtree=fail))

    with pytest.raises(RuntimeError, match=r"Could not remove the files an earlier run left in .*orders"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)


@pytest.mark.parametrize("database", ["other", "default"])
def test_a_qualified_name_is_looked_up_in_the_database_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: str
) -> None:
    folder = tmp_path / ("other.db/orders" if database == "other" else "orders")
    folder.mkdir(parents=True)

    found = _adapter(monkeypatch)._warehouse_table_dir(_session(tmp_path, set()), f"`{database}`.`orders`")

    assert found == folder.resolve()


def test_the_current_databases_marker_does_not_clear_another_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leftover_warehouse(tmp_path, marked=True)
    theirs = tmp_path / "other.db" / "orders" / "mine.txt"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("mine", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to replace table"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), ["`other`.`orders`"])

    assert theirs.exists()


@pytest.mark.parametrize(
    ("setting", "value"), [("skip_database_management", True), ("table_mode", "external")], ids=["skip", "external"]
)
def test_unmanaged_and_external_runs_remove_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, value: object
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)
    adapter = _adapter(monkeypatch, force=True)
    setattr(adapter, setting, value)

    adapter._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)

    assert (database / "orders" / "part-0.parquet").exists()


def test_an_empty_marker_folder_as_spark_leaves_it_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=False)
    (database / DATABASE_MARKER).mkdir()

    _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)

    assert not (database / "orders").exists()


def test_a_plain_file_is_not_a_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=False)
    (database / DATABASE_MARKER).write_text("x", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to replace table"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)

    assert (database / "orders" / "part-0.parquet").exists()


def test_a_colliding_folder_is_left_alone_when_database_management_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)

    def sql(statement: str) -> Any:
        if statement.startswith("CREATE") and (database / "orders").exists():
            raise RuntimeError("[LOCATION_ALREADY_EXISTS] location already exists")
        return SimpleNamespace(collect=list)

    session = _session(tmp_path, set())
    session.sql = sql
    adapter = _adapter(monkeypatch)
    adapter.skip_database_management = True
    for name, result in [
        ("claim_database_for_schema", None),
        ("_create_schema_with_tuning", "CREATE TABLE orders (id INTEGER)"),
        ("may_replace_schema_tables", True),
        ("require_ownership_to_drop", None),
        ("_record_primitive_ddl", None),
    ]:
        monkeypatch.setattr(adapter, name, lambda *_, _result=result, **__: _result)

    with pytest.raises(RuntimeError, match="LOCATION_ALREADY_EXISTS"):
        adapter.create_schema(SimpleNamespace(), session)

    assert (database / "orders" / "part-0.parquet").exists()


def _linked_warehouse(root: Path, link: str, target: str, *, rows: bool = True) -> tuple[Path, Path]:
    warehouse = root / "warehouse"
    (warehouse / "bench.db" / DATABASE_MARKER).mkdir(parents=True)
    kept = root / target
    kept.mkdir(parents=True)
    if rows:
        (kept / "mine.txt").write_text("mine", encoding="utf-8")
    (warehouse / link).symlink_to(kept, target_is_directory=True)
    return warehouse, kept


@pytest.mark.parametrize(
    ("link", "target", "rows"),
    [
        ("bench.db/orders", "warehouse/prod.db/orders", True),
        ("bench.db/orders", "elsewhere", True),
        ("bench.db/orders", "elsewhere", False),
        ("orders", "warehouse/prod.db/orders", True),
    ],
    ids=["inside-warehouse", "outside-warehouse", "empty-target", "default-database"],
)
def test_a_linked_table_folder_is_refused_and_its_target_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str, target: str, rows: bool
) -> None:
    warehouse, kept = _linked_warehouse(tmp_path, link, target, rows=rows)
    session = _session(warehouse, set())
    if "/" not in link:
        session.catalog.currentDatabase = lambda: "default"

    with pytest.raises(RuntimeError, match="is a link or is reached through one"):
        _adapter(monkeypatch, force=True)._clear_own_orphaned_tables(session, ["orders"])

    assert (warehouse / link).is_symlink()
    assert (kept / "mine.txt").exists() is rows


def test_a_linked_database_folder_is_not_cleared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = tmp_path / "prod.db" / "orders" / "mine.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")
    (tmp_path / "bench.db").symlink_to(tmp_path / "prod.db", target_is_directory=True)

    with pytest.raises(RuntimeError, match="is a link or is reached through one"):
        _adapter(monkeypatch, force=True)._clear_own_orphaned_tables(_session(tmp_path, set()), ["orders"])

    assert mine.exists()


def test_a_linked_marker_folder_proves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=False)
    (tmp_path / "theirs").mkdir()
    (database / DATABASE_MARKER).symlink_to(tmp_path / "theirs", target_is_directory=True)

    with pytest.raises(RuntimeError, match="refusing to replace table"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)

    assert (database / "orders" / "part-0.parquet").exists()


def test_publishing_the_marker_does_not_delete_through_a_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    warehouse, kept = _linked_warehouse(tmp_path, f"bench.db/{TUNING_METADATA_TABLE}", "elsewhere")
    (warehouse / "bench.db" / DATABASE_MARKER).rmdir()
    (warehouse / "bench.db" / DATABASE_MARKER).symlink_to(kept, target_is_directory=True)

    with pytest.raises(RuntimeError, match="is a link or is reached through one"):
        _adapter(monkeypatch)._publish_server_marker(_session(warehouse, set()), False)

    assert (kept / "mine.txt").exists()


@pytest.mark.parametrize("name", ["bench.", ".", "..", "bench..", "orders/.."])
def test_a_name_without_a_table_part_names_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)

    _adapter(monkeypatch, force=True)._clear_own_orphaned_tables(_session(tmp_path, set()), [name])

    assert (database / "orders" / "part-0.parquet").exists()


def test_leftovers_are_cleared_when_the_warehouse_path_is_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _leftover_warehouse(tmp_path / "real", marked=True)
    (tmp_path / "warehouse").symlink_to(tmp_path / "real", target_is_directory=True)

    _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path / "warehouse", set()), _CREATED)

    assert not (database / "orders").exists()


def test_tables_without_a_format_are_not_hive_tables_unless_the_user_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    setting = "spark.sql.legacy.createHiveTableByDefault"
    adapter = _adapter(monkeypatch)
    assert adapter._get_spark_conf()[setting] == "false"

    adapter.spark_config = {setting: "true"}
    assert adapter._get_spark_conf()[setting] == "true"
