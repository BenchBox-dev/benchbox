from __future__ import annotations

import hashlib
import json
import os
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
        profile = profile_for("duckdb", "sql")
        assert profile is not None
        written = export.export_warehouse(TPCDIRuntime(profile, DuckDBTPCDIHooks(None)), connection)
    finally:
        connection.close()
    assert written is not None
    return written


def compare(left: Path, right: Path) -> int:
    return harness.main([str(left), str(right)])


def replace_export_table(directory: Path, name: str, table) -> None:
    from pyarrow import parquet

    path = directory / f"{name}.parquet"
    parquet.write_table(table, path)
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["tables"][name] = {"rows": table.num_rows, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_extra_export_columns_are_reported_in_tables_and_messages(tmp_path, monkeypatch, capsys):
    left = build_warehouse(tmp_path / "left.duckdb")
    right = build_warehouse(tmp_path / "right.duckdb")
    with duckdb.connect(str(right)) as connection:
        connection.execute("ALTER TABLE StatusType ADD COLUMN ETLExtra INTEGER")
        connection.execute("ALTER TABLE DImessages ADD COLUMN TraceID VARCHAR")

    assert compare(left, export_of(right, tmp_path / "export", monkeypatch)) == 1
    output = capsys.readouterr().out
    assert "kind=column_only_right ETLExtra" in output
    assert "kind=column_only_right TraceID" in output


def test_scale_six_tax_rate_is_not_rounded_before_comparison(tmp_path, monkeypatch, capsys):
    left = build_warehouse(tmp_path / "left.duckdb")
    right = build_warehouse(tmp_path / "right.duckdb")
    with duckdb.connect(str(left)) as connection:
        connection.execute("INSERT INTO TaxRate VALUES ('US1', 'Federal', 0.12345)")
    with duckdb.connect(str(right)) as connection:
        connection.execute("ALTER TABLE TaxRate ALTER COLUMN TX_RATE TYPE DECIMAL(18,6)")
        connection.execute("INSERT INTO TaxRate VALUES ('US1', 'Federal', 0.123451)")

    assert compare(left, export_of(right, tmp_path / "export", monkeypatch)) == 1
    output = capsys.readouterr().out
    assert "kind=column_type TX_RATE DECIMAL(6,5) vs DECIMAL(18,6)" in output
    assert "kind=column_value TX_RATE" in output


def test_export_refuses_decimals_that_duckdb_would_read_as_doubles(tmp_path, monkeypatch, capsys):
    from decimal import Decimal

    import pyarrow as pa

    left = build_warehouse(tmp_path / "left.duckdb")
    directory = export_of(left, tmp_path / "export", monkeypatch)
    replace_export_table(
        directory,
        "TaxRate",
        pa.table(
            {
                "TX_ID": ["US1"],
                "TX_NAME": ["Federal"],
                "TX_RATE": pa.array([Decimal("0.12345")], type=pa.decimal256(39, 5)),
            }
        ),
    )

    assert compare(left, directory) == 2
    assert "cannot read these decimals losslessly: TX_RATE" in capsys.readouterr().err


@pytest.mark.parametrize("payloads", [(), ("7",), ("7", "8")])
def test_prospect_messages_preserve_presence_multiplicity_and_payloads(tmp_path, monkeypatch, capsys, payloads):
    left = build_warehouse(tmp_path / "left.duckdb")
    right = build_warehouse(tmp_path / "right.duckdb")
    for path, values in ((left, ("7", "7")), (right, payloads)):
        with duckdb.connect(str(path)) as connection:
            for value in values:
                connection.execute(
                    "INSERT INTO DImessages VALUES (current_timestamp, 2, 'Prospect', 'Inserted rows', 'Status', ?)",
                    [value],
                )

    directory = export_of(right, tmp_path / "export", monkeypatch)
    assert compare(left, directory) == 1
    assert "FINDING table=DImessages kind=messages" in capsys.readouterr().out
    if not payloads:
        assert compare(left, right) == 0
        assert "ACCEPTED table=DImessages kind=messages" in capsys.readouterr().out


def test_native_clickhouse_arrow_dates_and_widened_decimals_compare_losslessly(tmp_path, monkeypatch, capsys):
    chdb = pytest.importorskip("chdb")
    left = build_warehouse(tmp_path / "left.duckdb")
    with duckdb.connect(str(left)) as connection:
        connection.execute("INSERT INTO TaxRate VALUES ('US1', 'Federal', 0.12345)")
        connection.execute(
            "INSERT INTO DimSecurity VALUES "
            "(1, 'X', 'COMMON', 'ACTIVE', 'Example', 'NYSE', 1, 100, "
            "DATE '1950-01-01', DATE '1950-01-02', 0.12, true, 1, DATE '1899-12-31', DATE '9999-12-31')"
        )
    exported = export_of(left, tmp_path / "export", monkeypatch)
    table = chdb.query(
        "SELECT toInt64(1) sk_securityid, 'X' symbol, 'COMMON' issue, 'ACTIVE' status, 'Example' name, "
        "'NYSE' exchangeid, toInt64(1) sk_companyid, toInt64(100) sharesoutstanding, "
        "toDate32('1950-01-01') firsttrade, toDate32('1950-01-02') firsttradeonexchange, "
        "toDecimal64('0.12', 2) dividend, true iscurrent, toInt32(1) batchid, "
        "toDate32('1899-12-31') effectivedate, toDate32('9999-12-31') enddate",
        "ArrowTable",
    )
    replace_export_table(exported, "DimSecurity", table)
    replace_export_table(
        exported,
        "TaxRate",
        chdb.query("SELECT 'US1' tx_id, 'Federal' tx_name, toDecimal64('0.12345', 5) tx_rate", "ArrowTable"),
    )

    assert compare(left, exported) == 0
    assert "RESULT: 0 unaccepted differences" in capsys.readouterr().out


def test_datafusion_export_preserves_matching_lowercase_columns(tmp_path, monkeypatch, capsys):
    datafusion = pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import PLAIN_STRING_TYPES_SETTING, DataFusionConnectionCompat
    from benchbox.platforms.datafusion_tpcdi import DataFusionTPCDIHooks

    left = build_warehouse(tmp_path / "left.duckdb")
    statements = (
        "INSERT INTO TaxRate VALUES ('US1', 'Federal', 0.12345)",
        "INSERT INTO DimTime VALUES (100, TIME '12:34:56', 12, '12', 34, '34', 56, '56', true, true)",
    )
    with duckdb.connect(str(left)) as connection:
        for statement in statements:
            connection.execute(statement)
    directory = export_of(left, tmp_path / "export", monkeypatch)
    config = datafusion.SessionConfig().with_target_partitions(1).set(PLAIN_STRING_TYPES_SETTING, "false")
    connection = DataFusionConnectionCompat(datafusion.SessionContext(config))
    profile = profile_for("datafusion", "sql")
    assert profile is not None
    TPCDISchemaManager().create_schema(connection, profile.dialect)
    for statement in statements:
        connection.execute(statement)
    connection.execute(
        "INSERT INTO DImessages VALUES "
        "(TIMESTAMP '2026-02-01 00:00:00', 2, 'Visibility_2', 'rows', 'Visibility_2', '0'), "
        "(TIMESTAMP '2026-02-01 00:00:00', 2, 'Visibility_1', 'rows', 'PCR', 'x')"
    )
    hooks = DataFusionTPCDIHooks()
    for name in ("TaxRate", "DimTime", "DImessages"):
        replace_export_table(directory, name, hooks.export_arrow(connection, name))

    assert compare(left, directory) == 0
    assert "RESULT: 0 unaccepted differences" in capsys.readouterr().out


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


FULL = ("DimAccount", "DimBroker")
BOTH_BATCHES = {(2, "Visibility_2"): FULL, (3, "Visibility_2"): FULL}
ONE_BATCH = {(2, "Visibility_2"): FULL}


def message_warehouse(path: Path, messages: dict[tuple[int, str], tuple[str, ...]]) -> Path:
    connection = duckdb.connect(str(path))
    TPCDISchemaManager().create_schema(connection, "duckdb")
    for (batch, message_type), sources in messages.items():
        for source in sources:
            connection.execute(
                "INSERT INTO DImessages VALUES (TIMESTAMP '2026-01-01 00:00:00', ?, ?, 'Row count', ?, '1')",
                [batch, source, message_type],
            )
    connection.close()
    return path


@pytest.mark.parametrize("swap", [False, True])
def test_a_complete_visibility_2_batch_on_one_side_only_is_accepted_and_named(tmp_path, capsys, swap):
    sides = [message_warehouse(tmp_path / "one.duckdb", ONE_BATCH)]
    sides.append(message_warehouse(tmp_path / "both.duckdb", BOTH_BATCHES))
    if swap:
        sides.reverse()

    assert compare(*sides) == 0
    side = "benchbox" if swap else "duckdb-implementation"
    assert f"Visibility_2 batch 3 ran on {side} only" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("left", "right"),
    [
        pytest.param(ONE_BATCH, ONE_BATCH | {(3, "Visibility_2"): ("DimAccount",)}, id="incomplete-set"),
        pytest.param({}, BOTH_BATCHES, id="no-visibility-2-on-one-side"),
        pytest.param(ONE_BATCH, ONE_BATCH | {(3, "Visibility_1"): FULL}, id="visibility-1"),
        pytest.param(BOTH_BATCHES, ONE_BATCH | {(3, "Visibility_2"): ("DimAccount", "DimDate")}, id="different-sets"),
    ],
)
def test_other_one_sided_visibility_groups_stay_findings(tmp_path, capsys, left, right):
    assert compare(message_warehouse(tmp_path / "l.duckdb", left), message_warehouse(tmp_path / "r.duckdb", right)) == 1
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


def test_a_modification_that_does_not_apply_alone_fails_naming_its_id(tmp_path, monkeypatch, capsys):
    from benchbox.core.tpcdi import audit_modifications

    monkeypatch.setitem(
        audit_modifications.AUDIT_MODIFICATIONS,
        "fixture_that_does_not_apply",
        audit_modifications.AuditModification(
            id="fixture_that_does_not_apply",
            rewrite="cast_compared_columns",
            description="Casts a column the audit never compares",
            arguments=lambda: {"columns": {"NoSuchColumn": "BIGINT"}},
        ),
    )
    database = build_warehouse(tmp_path / "left.duckdb")

    result = harness.main(
        [
            str(database),
            "--audit-only",
            "--audit-modifications",
            "flag_comparisons_to_boolean,fixture_that_does_not_apply",
        ]
    )

    assert result == 1
    error = capsys.readouterr().err
    assert "fixture_that_does_not_apply" in error
    assert "flag_comparisons_to_boolean" not in error


def test_the_broken_warehouse_matrix_agrees_and_reports_unexercised_pieces(tmp_path, monkeypatch, capsys):
    exported = export_of(build_warehouse(tmp_path / "left.duckdb"), tmp_path / "export", monkeypatch)
    monkeypatch.setattr(harness, "targeted_broken_cases", dict)

    result = harness.main(
        [
            str(exported),
            "--audit-only",
            "--broken-matrix",
            "--audit-modifications",
            "flag_comparisons_to_boolean,decorrelate_aggregate_scalar_subqueries",
            "--json",
            str(tmp_path / "matrix.json"),
        ]
    )

    output = capsys.readouterr().out
    proof = json.loads((tmp_path / "matrix.json").read_text(encoding="utf-8"))
    assert result == 0
    assert [case["case"] for case in proof["cases"]][:2] == ["empty", "batch1_only"]
    assert {case["case"] for case in proof["cases"]} >= {"truncated_DimAccount", "truncated_DimTime"}
    assert proof["disagreements"] == []
    assert all(entry["failed_in"] for entry in proof["pieces"] if entry["piece"] not in proof["unexercised"])
    assert any(row["test"] == "DImessages validation reports" for row in proof["preexisting_failures"])
    validation = next(row for row in proof["pieces"] if row["piece"].startswith("DImessages validation reports /"))
    assert validation["failed_in"] == []
    assert "RESULT: " in output


def test_targeted_mutations_bind_to_the_warehouse_schema():
    with duckdb.connect() as connection:
        TPCDISchemaManager().create_schema(connection, "duckdb")
        for case, (statements, _) in harness.targeted_broken_cases().items():
            for statement in statements:
                try:
                    connection.execute(f"EXPLAIN {statement}")
                except duckdb.Error as error:
                    pytest.fail(f"{case}: {error}")


def test_targeted_cases_fail_the_original_audit_on_the_retained_export():
    export_path = os.environ.get("BENCHBOX_TPCDI_SF001_EXPORT")
    if not export_path:
        pytest.skip("Set BENCHBOX_TPCDI_SF001_EXPORT to the retained SF0.01 reference export")

    retained = Path(export_path)
    manifest_sha256 = hashlib.sha256((retained / "manifest.json").read_bytes()).hexdigest()
    assert manifest_sha256 == "876017315f8ade9a698ab56636d6984eccdee0365af8b7fbb5bd371cfb02ec90"
    _, failures, proof = harness.run_broken_matrix(retained, ["lowercase_identifiers"], None)
    assert not proof["missing_targets"]
    assert not proof["skipped_cases"]
    assert failures == 0
    baseline_cases = harness.broken_warehouse_cases().keys()
    targeted_cases = harness.targeted_broken_cases().keys()
    assert {case["case"] for case in proof["cases"]} == baseline_cases | targeted_cases
    uncovered = {
        piece["piece"].split(" / ", 1)[0]
        for piece in proof["pieces"]
        if baseline_cases.isdisjoint(piece["failed_in"]) and targeted_cases.isdisjoint(piece["failed_in"])
    }
    assert uncovered == {"DimAccount inactive customers"}


def test_broken_matrix_fails_when_target_does_not_fail(tmp_path, monkeypatch, capsys):
    exported = export_of(build_warehouse(tmp_path / "left.duckdb"), tmp_path / "export", monkeypatch)
    monkeypatch.setattr(harness, "broken_warehouse_cases", dict)
    monkeypatch.setattr(harness, "targeted_broken_cases", lambda: {"unchanged": ([], ["DimBroker IsCurrent"])})
    report = tmp_path / "matrix.json"

    result = harness.main(
        [
            str(exported),
            "--audit-only",
            "--broken-matrix",
            "--audit-modifications",
            "flag_comparisons_to_boolean",
            "--json",
            str(report),
        ]
    )

    proof = json.loads(report.read_text(encoding="utf-8"))
    assert result == 1
    assert not proof["disagreements"]
    assert not proof["complete"]
    assert proof["missing_targets"] == {"unchanged": ["DimBroker IsCurrent / All rows have IsCurrent = 1"]}
    assert "MISSING TARGET unchanged" in capsys.readouterr().out


def test_broken_matrix_rejects_target_rows_absent_from_clean_audit(tmp_path, monkeypatch, capsys):
    database = build_warehouse(tmp_path / "source.duckdb")
    with duckdb.connect(str(database)) as connection:
        connection.execute("DELETE FROM DImessages")
    exported = export_of(database, tmp_path / "export", monkeypatch)
    monkeypatch.setattr(harness, "broken_warehouse_cases", dict)
    monkeypatch.setattr(
        harness,
        "targeted_broken_cases",
        lambda: {
            "new_batch": (
                ["INSERT INTO DImessages VALUES (TIMESTAMP '2026-01-01 00:00:00', 4, 'Test', 'rows', 'PCR', '0')"],
                ["DImessages validation reports"],
            )
        },
    )

    result = harness.main(
        [
            str(exported),
            "--audit-only",
            "--broken-matrix",
            "--audit-modifications",
            "decorrelate_aggregate_scalar_subqueries",
        ]
    )

    assert result == 1
    assert "MISSING TARGET new_batch: no original OK-to-failure transition" in capsys.readouterr().out


def test_the_modified_audit_reads_an_export_directory_like_its_database(tmp_path, monkeypatch, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")
    exported = export_of(database, tmp_path / "export", monkeypatch)
    modification = ["--audit-only", "--audit-modifications", "flag_comparisons_to_boolean"]

    assert harness.main([str(database), *modification]) == 0
    from_database = capsys.readouterr().out
    assert harness.main([str(exported), *modification]) == 0

    assert capsys.readouterr().out == from_database
    assert "0 differ between original and modified" in from_database


def test_postgresql_proof_runs_the_split_checks_and_preserves_union_rows(tmp_path):
    database = build_warehouse(tmp_path / "left.duckdb")
    args = harness.parse_arguments([str(database), "--audit-only", "--audit-platform", "postgresql"])
    changes = tuple(args.audit_modifications)
    profile = harness.audit_profile(changes)
    assert len(harness.audit_statements(profile)) == 130
    assert not harness.noop_modifications(changes)
    rows = harness.run_official_audit(database, modifications=changes)
    assert sorted(map(repr, rows)) == sorted(map(repr, harness.run_official_audit(database)))


def test_broken_matrix_rejects_targets_already_failing_before_mutation(tmp_path, monkeypatch, capsys):
    exported = export_of(build_warehouse(tmp_path / "left.duckdb"), tmp_path / "export", monkeypatch)
    monkeypatch.setattr(harness, "targeted_broken_cases", lambda: {"unchanged": ([], ["DImessages batches"])})

    result = harness.main(
        [str(exported), "--audit-only", "--broken-matrix", "--audit-modifications", "lowercase_identifiers"]
    )

    assert result == 2
    assert "already fail on the unmodified export: DImessages batches" in capsys.readouterr().err


@pytest.mark.parametrize("has_later_case", [False, True], ids=["final-case", "skips-later-case"])
def test_the_broken_warehouse_matrix_fails_on_an_injected_disagreement(tmp_path, monkeypatch, capsys, has_later_case):
    exported = export_of(build_warehouse(tmp_path / "left.duckdb"), tmp_path / "export", monkeypatch)
    genuine = harness.run_official_audit
    cases = {"first": []}
    if has_later_case:
        cases["must_not_build"] = ["SELECT missing"]
    monkeypatch.setattr(harness, "broken_warehouse_cases", lambda: cases)
    monkeypatch.setattr(harness, "targeted_broken_cases", dict)
    report = tmp_path / "matrix.json"

    def disagreeing(path, memory_limit=None, modifications=()):
        rows = genuine(path, memory_limit, modifications)
        if modifications:
            test, batch, _, description = rows[0]
            rows[0] = (test, batch, "Injected", description)
        return rows

    monkeypatch.setattr(harness, "run_official_audit", disagreeing)

    result = harness.main(
        [
            str(exported),
            "--audit-only",
            "--broken-matrix",
            "--audit-modifications",
            "flag_comparisons_to_boolean",
            "--json",
            str(report),
        ]
    )

    output = capsys.readouterr().out
    proof = json.loads(report.read_text(encoding="utf-8"))
    assert result == 1
    assert "DISAGREEMENT first" in output
    assert "modified=Injected" in output
    assert "incomplete matrix" in output
    assert "UNEXERCISED" not in output
    assert not proof["complete"]
    assert proof["skipped_cases"] == (["must_not_build"] if has_later_case else [])
    assert proof["unexercised"] is None


def test_an_audit_piece_is_not_credited_for_a_sibling_branch_with_the_same_description():
    pieces = harness.audit_pieces(harness.audit_sql(()))
    shared = "IsCurrent is 1 if EndDate is the end of time, else Iscurrent is 0"
    siblings = [piece for piece in pieces if piece.description == shared]

    assert len(siblings) > 1
    failing = siblings[0]
    credited = [piece for piece in siblings if piece.matches(failing.test, failing.batch or "null", shared)]
    assert credited == [
        piece for piece in siblings if piece.test == failing.test and piece.batch in (None, failing.batch)
    ]
    assert len(credited) < len(siblings)


TYPED_NULL_ORIGINAL = (
    "SELECT 'T' AS Test, NULL AS Batch, 'OK' AS Result, 'd' AS Description "
    "UNION SELECT 'U' AS Test, 1 AS Batch, 'OK' AS Result, 'e' AS Description"
)


def modified_to(monkeypatch, old: str, new: str) -> None:
    modified = TYPED_NULL_ORIGINAL.replace(old, new)
    assert modified != TYPED_NULL_ORIGINAL
    monkeypatch.setattr(harness, "audit_sql", lambda names: modified if names else TYPED_NULL_ORIGINAL)


def test_a_cast_directly_over_null_is_the_same_batch(monkeypatch):
    modified_to(monkeypatch, "NULL AS Batch", "CAST(NULL AS INT) AS Batch")

    assert list(harness.modified_pieces(("typed",)).values()) == [["typed"]]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("NULL AS Batch", "CAST(2 AS INT) AS Batch"),
        ("NULL AS Batch", "CAST(CAST(NULL AS TEXT) AS INT) AS Batch"),
        ("NULL AS Batch", "COALESCE(CAST(NULL AS INT), 2) AS Batch"),
        ("1 AS Batch", "CAST(NULL AS INT) AS Batch"),
        ("'U' AS Test", "'V' AS Test"),
        ("'e' AS Description", "'f' AS Description"),
    ],
)
def test_a_changed_batch_test_or_description_is_still_refused(monkeypatch, old, new):
    modified_to(monkeypatch, old, new)

    with pytest.raises(ValueError, match="changes the audit's rows"):
        harness.modified_pieces(("typed",))


def test_an_unregistered_modification_is_refused_with_exit_two(tmp_path, capsys):
    database = build_warehouse(tmp_path / "left.duckdb")

    assert harness.main([str(database), "--audit-only", "--audit-modifications", "not_a_modification"]) == 2
    assert "error:" in capsys.readouterr().err


def test_modifications_need_audit_only(tmp_path):
    with pytest.raises(SystemExit):
        harness.parse_arguments(["a.duckdb", "b.duckdb", "--audit-modifications", "x"])


def test_cross_engine_comparison_fails_on_a_different_export_and_passes_on_an_identical_one(
    tmp_path, monkeypatch, capsys
):
    from scripts.tpcdi import compare_cross_engine

    reference = export_of(build_warehouse(tmp_path / "ref.duckdb"), tmp_path / "reference", monkeypatch)
    same = export_of(build_warehouse(tmp_path / "same.duckdb"), tmp_path / "same", monkeypatch)
    different = export_of(
        build_warehouse(tmp_path / "other.duckdb", status="Inactive"), tmp_path / "different", monkeypatch
    )

    assert compare_cross_engine.compare_exports(reference, [same]) == 0
    assert compare_cross_engine.compare_exports(reference, [same, different]) == 1
    assert "reference vs different: FAILED" in capsys.readouterr().out
    assert compare_cross_engine.main([str(reference), str(same), str(different)]) == 1
