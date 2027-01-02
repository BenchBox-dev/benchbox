from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.cli.config import ConfigManager
from benchbox.core.exceptions import ReuseRefusedError, UnprovenTuningError
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.platforms.base.validation import REFRESHED_DATABASE_ISSUE, DatabaseValidator
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

FIXTURES = Path(__file__).parent / "fixtures" / "released_records"
EXPORTS = {
    release: json.loads((FIXTURES / f"benchbox_{release.replace('.', '_')}.json").read_text(encoding="utf-8"))
    for release in ("0.6.0", "0.6.1")
}
CASE_TUNING = {
    "tuned_columns": "tpch.yaml",
    "constraints_only": "constraints.yaml",
    "interrupted": "tpch.yaml",
    "interrupted_constraints_only": "constraints.yaml",
    "untuned": "notuning",
    "refreshed": "notuning",
}
UNPROVEN = "nothing shows that the requested table sorting"


def _restore(database: Path, exported: dict) -> None:
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(str(database)) as connection:
        for table, rows in exported["data_tables"].items():
            connection.execute(f'CREATE TABLE "{table}" AS SELECT * FROM range({rows})')
        for table, record in exported["records"].items():
            connection.execute(record["ddl"])
            placeholders = ", ".join("?" * len(record["rows"][0]))
            connection.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', record["rows"])


def _adapter_for(tmp_path: Path, release: str, case: str, tuning: str) -> tuple[DuckDBAdapter, Path]:
    exported = EXPORTS[release]["cases"][case]
    database = tmp_path / "database.duckdb"
    _restore(database, exported)
    options: dict = {"database_path": str(database)}
    if tuning != "notuning":
        options["tuning_enabled"] = True
        options["tuning_config"] = ConfigManager().load_unified_tuning_config(FIXTURES / tuning, "duckdb")
    adapter = DuckDBAdapter(**options)
    adapter.scale_factor = 0.01
    adapter.benchmark_instance = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path)
    layouts = {row[4] for record in exported["records"].values() for row in record["rows"] if row[1] == "table_layout"}
    assert len(layouts) <= 1
    adapter.load_file_layout = layouts.pop() if layouts else "layout of the current run"
    adapter.load_layout_requested = tuning == "tpch.yaml"
    adapter.load_layout_checked = True
    return adapter, database


def _open_with_develop(tmp_path: Path, release: str, case: str, tuning: str):
    adapter, database = _adapter_for(tmp_path, release, case, tuning)
    validator = DatabaseValidator(adapter, {"database_path": str(database)})
    try:
        tuning_accepted = validator.tuning_validator.validate().is_valid
    except UnprovenTuningError as refusal:
        return None, False, [str(refusal)]
    try:
        result = validator.validate()
    except ReuseRefusedError as refusal:
        return tuning_accepted, False, [str(refusal)]
    return tuning_accepted, result.is_valid, result.issues


def _contents(database: Path) -> dict[str, list]:
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(str(database), read_only=True) as connection:
        tables = [row[0] for row in connection.execute("SHOW TABLES").fetchall()]
        return {table: connection.execute(f'SELECT * FROM "{table}" ORDER BY ALL').fetchall() for table in tables}


@pytest.mark.parametrize(
    ("release", "case"),
    [
        ("0.6.0", "constraints_only"),
        ("0.6.0", "untuned"),
        ("0.6.1", "tuned_columns"),
        ("0.6.1", "constraints_only"),
        ("0.6.1", "untuned"),
    ],
)
def test_complete_load_is_reused_by_a_run_with_the_same_settings(tmp_path, release, case):
    assert _open_with_develop(tmp_path, release, case, CASE_TUNING[case]) == (True, True, [])


@pytest.mark.parametrize("case", ["tuned_columns", "interrupted"])
def test_sorted_060_load_is_refused_whether_or_not_it_finished(tmp_path, case):
    accepted, reused, issues = _open_with_develop(tmp_path, "0.6.0", case, "tpch.yaml")

    assert (accepted, reused) == (None, False)
    assert UNPROVEN in issues[0]


@pytest.mark.parametrize("managed", [False, True])
def test_refusing_a_sorted_060_load_leaves_the_database_unchanged(tmp_path, managed):
    adapter, database = _adapter_for(tmp_path, "0.6.0", "tuned_columns", "tpch.yaml")
    adapter.skip_database_management = managed
    adapter.check_benchmark_tables_exist = lambda **_: True
    check = adapter._check_managed_database if managed else adapter.handle_existing_database
    before = _contents(database)

    with pytest.raises(UnprovenTuningError, match=UNPROVEN):
        check(database_path=str(database))

    assert _contents(database) == before


@pytest.mark.parametrize("release", EXPORTS)
@pytest.mark.parametrize(
    ("case", "tuning"),
    [
        ("tuned_columns", "notuning"),
        ("tuned_columns", "constraints.yaml"),
        ("constraints_only", "notuning"),
        ("constraints_only", "tpch.yaml"),
        ("interrupted", "notuning"),
        ("interrupted_constraints_only", "notuning"),
        ("untuned", "tpch.yaml"),
        ("untuned", "constraints.yaml"),
    ],
)
def test_run_with_other_settings_refuses_the_records(tmp_path, release, case, tuning):
    accepted, reused, _ = _open_with_develop(tmp_path, release, case, tuning)

    assert (accepted, reused) == (False, False)


@pytest.mark.parametrize("case", ["interrupted", "interrupted_constraints_only"])
def test_interrupted_061_load_is_refused_by_its_tuning_records(tmp_path, case):
    accepted, reused, _ = _open_with_develop(tmp_path, "0.6.1", case, CASE_TUNING[case])

    assert (accepted, reused) == (False, False)


def test_interrupted_060_unsorted_load_is_refused_by_row_counts_not_its_tuning_records(tmp_path):
    accepted, reused, issues = _open_with_develop(tmp_path, "0.6.0", "interrupted_constraints_only", "constraints.yaml")

    assert (accepted, reused) == (True, False)
    assert any(issue.startswith("Table lineitem: expected") for issue in issues)


@pytest.mark.parametrize("release", EXPORTS)
def test_refreshed_database_is_not_reused(tmp_path, release):
    _, reused, issues = _open_with_develop(tmp_path, release, "refreshed", "notuning")

    assert reused is False
    assert REFRESHED_DATABASE_ISSUE in issues
