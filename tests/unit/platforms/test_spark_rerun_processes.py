from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER, TUNING_METADATA_TABLE
from benchbox.platforms.spark import SparkAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _leftover_warehouse(root: Path, *, marked: bool) -> Path:
    database = root / "bench.db"
    for name in ("orders", *([DATABASE_MARKER] if marked else [])):
        (database / name).mkdir(parents=True)
        (database / name / "part-0.parquet").write_text(name, encoding="utf-8")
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


def test_tables_without_a_format_are_not_hive_tables_unless_the_user_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    setting = "spark.sql.legacy.createHiveTableByDefault"
    adapter = _adapter(monkeypatch)
    assert adapter._get_spark_conf()[setting] == "false"

    adapter.spark_config = {setting: "true"}
    assert adapter._get_spark_conf()[setting] == "true"
