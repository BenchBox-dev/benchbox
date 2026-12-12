from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.tpcdi import export
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks
from scripts.tpcdi import compare_warehouses as harness

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

NO_DIFFERENCES = Path(harness.__file__).with_name("EXPECTED_DIFFERENCES_NONE.yaml")


def build_warehouse(path: Path, *, status: str = "Active", visibility_2: int = 1) -> Path:
    connection = duckdb.connect(str(path))
    TPCDISchemaManager().create_schema(connection, "duckdb")
    connection.execute("INSERT INTO StatusType VALUES ('ACTV', ?)", [status])
    for position in range(visibility_2):
        connection.execute(
            "INSERT INTO DImessages VALUES (TIMESTAMP '2026-01-01 00:00:00', 2, 'Visibility_2', 'rows', "
            f"'Visibility_2', '{position}')"
        )
    connection.execute(
        "INSERT INTO DImessages VALUES (TIMESTAMP '2026-01-01 00:00:00', 2, 'Visibility_1', 'rows', 'PCR', 'x')"
    )
    connection.close()
    return path


def export_of(database: Path, directory: Path, monkeypatch) -> Path:
    monkeypatch.setenv(export.EXPORT_ENV, str(directory))
    connection = duckdb.connect(str(database), read_only=True)
    try:
        profile = profile_for("duckdb")
        assert profile is not None
        written = export.export_warehouse(TPCDIRuntime(profile, DuckDBTPCDIHooks(None)), connection)
    finally:
        connection.close()
    assert written is not None
    return written


def compare(left: Path, right: Path) -> int:
    return harness.main([str(left), str(right), "--expected", str(NO_DIFFERENCES)])


def test_the_shipped_none_list_holds_no_expected_differences():
    assert harness.load_expected(NO_DIFFERENCES) == []


def test_a_warehouse_equals_its_own_export_with_no_expected_differences(tmp_path, monkeypatch, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")

    result = compare(database, export_of(database, tmp_path / "export", monkeypatch))

    assert result == 0
    assert "RESULT: 0 unaccepted differences" in capsys.readouterr().out


def test_a_changed_value_is_a_finding_when_nothing_is_expected(tmp_path, monkeypatch, capsys):
    exported = export_of(
        build_warehouse(tmp_path / "right.duckdb", status="Inactive"), tmp_path / "export", monkeypatch
    )
    left = build_warehouse(tmp_path / "left.duckdb")

    assert compare(left, exported) == 1
    assert "FINDING table=StatusType" in capsys.readouterr().out


def test_tables_outside_the_export_scope_are_not_compared(tmp_path, monkeypatch, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")
    connection = duckdb.connect(str(database))
    connection.execute("CREATE TABLE TradeRaw (t_id BIGINT)")
    connection.close()

    assert compare(database, export_of(database, tmp_path / "export", monkeypatch)) == 0
    assert "TradeRaw" not in capsys.readouterr().out


def test_visibility_message_counts_depend_on_run_time_and_are_not_compared(tmp_path, monkeypatch, capsys):
    exported = export_of(build_warehouse(tmp_path / "right.duckdb", visibility_2=9), tmp_path / "export", monkeypatch)
    left = build_warehouse(tmp_path / "left.duckdb", visibility_2=2)

    assert compare(left, exported) == 0
    output = capsys.readouterr().out
    assert "batch 2 Visibility_2" in output
    assert "batch 2 PCR" in output


def test_missing_visibility_message_group_is_a_finding(tmp_path, capsys):
    left = build_warehouse(tmp_path / "left.duckdb")
    right = build_warehouse(tmp_path / "right.duckdb", visibility_2=0)
    assert compare(left, right) == 1
    assert "FINDING table=DImessages" in capsys.readouterr().out


def test_an_export_whose_file_changed_after_the_manifest_is_refused(tmp_path, monkeypatch, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")
    exported = export_of(database, tmp_path / "export", monkeypatch)
    victim = exported / "StatusType.parquet"
    victim.write_bytes(victim.read_bytes() + b"x")

    assert compare(database, exported) == 2
    assert "checksum differs from the manifest" in capsys.readouterr().err


def test_a_directory_without_a_manifest_is_not_an_export(tmp_path, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")
    (tmp_path / "empty").mkdir()

    assert compare(database, tmp_path / "empty") == 2
    assert "not a warehouse export" in capsys.readouterr().err


def test_an_export_with_a_wrong_row_count_in_its_manifest_is_refused(tmp_path, monkeypatch, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")
    exported = export_of(database, tmp_path / "export", monkeypatch)
    manifest = json.loads((exported / "manifest.json").read_text(encoding="utf-8"))
    manifest["tables"]["StatusType"]["rows"] = 5
    (exported / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert compare(database, exported) == 2
    assert "loaded 1 rows but the manifest lists 5" in capsys.readouterr().err


def test_the_audit_modification_proof_reports_original_and_modified_outcomes(tmp_path, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")

    result = harness.main(
        [
            str(database),
            "--audit-only",
            "--audit-modifications",
            "flag_comparisons_to_boolean",
            "--json",
            str(tmp_path / "proof.json"),
        ]
    )

    output = capsys.readouterr().out
    proof = json.loads((tmp_path / "proof.json").read_text(encoding="utf-8"))
    assert proof["modifications"] == ["flag_comparisons_to_boolean"]
    assert proof["original_sha256"] != proof["modified_sha256"]
    assert f"original sha256={proof['original_sha256']}" in output
    assert result == (1 if proof["differing"] else 0)
    assert all(set(row) >= {"original", "modified"} for row in proof["rows"])


def test_an_unregistered_modification_is_refused_with_exit_two(tmp_path, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")

    assert harness.main([str(database), "--audit-only", "--audit-modifications", "not_a_modification"]) == 2
    assert "error:" in capsys.readouterr().err


def test_modifications_need_audit_only(tmp_path):
    with pytest.raises(SystemExit):
        harness.parse_arguments(["a.duckdb", "b.duckdb", "--audit-modifications", "x"])
