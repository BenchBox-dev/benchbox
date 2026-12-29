from __future__ import annotations

import json
from datetime import date
from functools import cache
from pathlib import Path

import duckdb
import pytest

from benchbox.core.equivalence import dataframe_surface
from benchbox.core.tpcds.qualification import library, replay, runner, summary
from benchbox.core.tpcds.qualification.row_evidence import read_rows, write_rows
from benchbox.core.tpcds.qualification.verification import Reference, ranking_query
from benchbox.core.tpchavoc.validation import ResultValidator
from scripts import scheduled_incident_report
from tests.unit.core.tpcds.test_qualification_classification import _RETURNS, _worker_job

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcds]

_SECRET = "SECRET-CUSTOMER"


class _Generated:
    def __init__(self, output_dir=None, **kwargs):
        from benchbox.core.tpcds.schema.registry import TABLES
        from benchbox.core.tpcds.schema.tables import DBGEN_VERSION

        self.path = Path(output_dir) / "customer.dat"
        self.tables = dict.fromkeys((table.name for table in TABLES if table.name != DBGEN_VERSION.name), [self.path])

    def generate_data(self):
        if not self.path.exists():
            self.path.write_text("customer 1", encoding="utf-8")
        return [self.path]


def _qualification(tmp_path, monkeypatch, candidate=None, worker_table=None):
    directory = tmp_path / "evidence"
    private = tmp_path / "private"
    directory.mkdir()
    private.mkdir()
    job, data_dir = _worker_job(directory, monkeypatch, [["C1"]], _RETURNS)
    monkeypatch.setattr("benchbox.tpcds.TPCDS", _Generated)
    (data_dir / "customer.dat").write_text(worker_table or "customer 1", encoding="utf-8")
    prepared = json.loads(job.read_text(encoding="utf-8"))
    monkeypatch.setattr(library, "prepare_inputs", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(library, "STATEMENTS", ("1",))
    monkeypatch.setattr(summary, "ENGINES", ("polars",))
    if candidate is not None:
        monkeypatch.setattr(dataframe_surface, "materialize_rows", lambda result: candidate)
    worker_exit = runner.worker(job, "polars", directory / "polars.jsonl", data_dir, private)
    _write_summary(directory, "match", 103)
    return directory, private, worker_exit


def _write_summary(directory, status, completed):
    records = [
        {"event": "limits", "max_rss_bytes": 9 * 1024**3},
        {"event": "engine_result", "engine": "polars", "status": status, "completed": completed},
    ]
    (directory / "summary.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _summarize(directory, private, capsys):
    report_path = directory / "report.json"
    code = summary.main(
        [str(directory), "--private-dir", str(private), "--answers-dir", str(directory), "--json", str(report_path)]
    )
    output = capsys.readouterr()
    return code, json.loads(report_path.read_text(encoding="utf-8")), output


def _published(directory):
    return "".join(path.read_text(encoding="utf-8") for path in directory.glob("*.json*") if path.name != "inputs.json")


def _replayed(report):
    return report["engines"]["polars"]["replay_failed"]


def test_replay_passes_matching_rows_and_removes_them(tmp_path, monkeypatch, capsys):
    directory, private, worker_exit = _qualification(tmp_path, monkeypatch)
    assert worker_exit == 0 and [path.name for path in private.iterdir()] == ["polars-1.rows"]
    code, report, output = _summarize(directory, private, capsys)
    assert code == 0 and report["gate"] == "pass" and _replayed(report) == {}
    assert output.err == ""
    assert list(private.iterdir()) == []


def test_an_always_matching_comparator_cannot_qualify_wrong_rows(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(library, "compare_rows", lambda e, a, *args: {"status": "match", "rows": len(a)})
    monkeypatch.setattr(ResultValidator, "validate_results_exact", lambda *args, **kwargs: True)
    directory, private, worker_exit = _qualification(tmp_path, monkeypatch, [(_SECRET,)])
    assert worker_exit == 0
    code, report, output = _summarize(directory, private, capsys)
    failure = _replayed(report)["1"]
    assert code == 1 and report["gate"] == "fail"
    assert failure["reason"] == "dataframe_to_sql_divergence"
    assert (failure["kind"], failure["row"], failure["column_name"]) == ("value", 0, "c_customer_id")
    assert _SECRET not in output.out + output.err + _published(directory)
    assert list(private.iterdir()) == []


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.unlink(),
        lambda path: path.write_bytes(path.read_bytes()[:-1]),
        lambda path: path.write_bytes(path.read_bytes().replace(b"C1", b"C2")),
    ],
    ids=["missing", "truncated", "altered"],
)
def test_damaged_row_evidence_fails_closed(tmp_path, monkeypatch, capsys, damage):
    directory, private, _ = _qualification(tmp_path, monkeypatch)
    damage(private / "polars-1.rows")
    code, report, _ = _summarize(directory, private, capsys)
    assert code == 1 and _replayed(report) == {"1": {"reason": "row_evidence_invalid"}}
    assert list(private.iterdir()) == []


def test_one_altered_digit_in_a_worker_table_fails(tmp_path, monkeypatch, capsys):
    directory, private, worker_exit = _qualification(tmp_path, monkeypatch, worker_table="customer 2")
    assert worker_exit == 0
    code, report, _ = _summarize(directory, private, capsys)
    assert code == 1 and _replayed(report) == {"engine": {"reason": "input_mismatch"}}
    assert list(private.iterdir()) == []


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_rows_and_regenerated_tables_are_removed_when_replay_raises(tmp_path, monkeypatch, capsys, error):
    directory, private, _ = _qualification(tmp_path, monkeypatch)

    def broken(data_dir, *args):
        (data_dir / "partial.dat").write_text("partial", encoding="utf-8")
        raise error(_SECRET)

    monkeypatch.setattr(replay, "load_inputs", broken)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            _summarize(directory, private, capsys)
    else:
        code, report, output = _summarize(directory, private, capsys)
        assert code == 1 and report["replay_error"]["type"] == "RuntimeError"
        assert "qualification preflight engine replay_runtime_error" in output.err.splitlines()
        assert _SECRET not in output.out + output.err
    assert list(private.iterdir()) == []


def test_rows_are_removed_when_the_summary_itself_raises(tmp_path, monkeypatch):
    directory, private, _ = _qualification(tmp_path, monkeypatch)
    (directory / "polars.jsonl").write_text("{partial", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        summary.main([str(directory), "--private-dir", str(private)])
    assert list(private.iterdir()) == []


@pytest.mark.parametrize("loaded", [False, True], ids=["before_load", "after_load"])
def test_a_crashed_engine_reports_one_engine_level_reason(tmp_path, monkeypatch, capsys, loaded):
    directory, private, _ = _qualification(tmp_path, monkeypatch)
    events = directory / "polars.jsonl"
    events.write_text(events.read_text(encoding="utf-8").splitlines(True)[0] if loaded else "", encoding="utf-8")
    _write_summary(directory, "failure", 0)
    if not loaded:
        monkeypatch.setattr(replay, "load_inputs", lambda *args: pytest.fail("tables were generated"))
    code, report, output = _summarize(directory, private, capsys)
    assert code == 1 and _replayed(report) == {}
    assert output.err.splitlines() == ["qualification polars engine engine_result_failure"]


def test_failure_lines_give_the_incident_reporter_a_signature_per_statement():
    def signature(query):
        report = {
            "gate": "fail",
            "engines": {
                "polars": {
                    "engine_failure": None,
                    "failed": [],
                    "replay_failed": {query: {"reason": "dataframe_to_sql_divergence", "row": 3}},
                }
            },
        }
        lines = summary.failure_lines(report, {"polars": {}})
        return scheduled_incident_report._summaries("\n".join(f"2026-12-20T17:11:25.1Z {line}" for line in lines), 1)

    assert signature("47") == {"qualification polars 47 replay_dataframe_to_sql_divergence"}
    assert signature("47") != signature("57")


def test_worker_events_locate_differences_without_values(tmp_path, monkeypatch):
    directory, _, worker_exit = _qualification(tmp_path, monkeypatch, [(_SECRET,)])
    assert worker_exit == 1
    published = _published(directory)
    assert _SECRET not in published
    record = json.loads((directory / "polars.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert record["dataframe_to_sql"]["difference"]["row"] == 0

    def broken(result):
        raise ValueError(_SECRET)

    monkeypatch.setattr(dataframe_surface, "materialize_rows", broken)
    events = tmp_path / "error.jsonl"
    assert runner.worker(directory / "inputs.json", "polars", events, directory / "data", tmp_path) == 1
    text = events.read_text(encoding="utf-8")
    error = json.loads(text.splitlines()[-1])["error"]
    assert _SECRET not in text
    assert error["type"] == "ValueError" and error["at"].startswith("benchbox/core/tpcds/qualification/runner.py:")
    assert error["function"] == "worker"


def test_runner_rejects_a_row_directory_inside_the_uploaded_output(tmp_path):
    with pytest.raises(SystemExit):
        runner.main(["--output-dir", str(tmp_path), "--private-dir", str(tmp_path / "rows")])


def test_row_evidence_round_trips_every_compared_type(tmp_path):
    rows = [(None, "a", 1, 1.5, float("inf"), True, date(2000, 1, 2))]
    path = tmp_path / "rows"
    assert read_rows(path, write_rows(path, rows)) == rows


def _reference(connection, sql):
    cursor = connection.execute(sql)
    columns = [(column[0], str(column[1])) for column in cursor.description]
    rows = cursor.fetchall()
    return columns, rows, Reference(rows, connection.execute(ranking_query(sql, columns)).fetchall(), len(columns))


_TIED = "SELECT * FROM (VALUES (1, 'x'), (2, 'y'), (2, 'z'), (3, 'w')) AS t(a, b) ORDER BY a LIMIT 2;\n-- end"


@pytest.mark.parametrize(
    ("actual", "matches"),
    [
        ([(1, "x"), (2, "y")], True),
        ([(1, "x"), (2, "z")], True),
        ([(2, "z"), (1, "x")], False),
        ([(1, "x"), (2, "q")], False),
        ([(1, "x"), (3, "w")], False),
        ([(1, "x")], False),
    ],
)
def test_only_a_real_boundary_tie_may_replace_a_truncated_row(actual, matches):
    with duckdb.connect() as connection:
        _, rows, reference = _reference(connection, _TIED)
    assert reference.matches(actual) is matches


def test_an_order_by_expression_is_checked_against_the_returned_order():
    sql = "SELECT * FROM (VALUES (1, 3), (3, 1)) AS t(a, b) ORDER BY a - b"
    with duckdb.connect() as connection:
        _, rows, reference = _reference(connection, sql)
    assert reference.matches(rows)
    assert not reference.matches(rows[::-1])


def test_an_exact_pair_moves_when_a_tolerance_only_row_needs_it():
    reference = Reference([(1.0,)] * 2, [(1.0,), (1.0 + 9e-11,)], 1)
    assert reference.matches([(1.0,), (1.0 - 9e-11,)])
    assert not reference.matches([(1.0 - 9e-11,), (1.0 - 9e-11,)])


@pytest.mark.parametrize(
    ("boundary", "other", "tied"),
    [
        ("1.0::DOUBLE", "1.00000000005::DOUBLE", False),
        ("-100000000000000.0::DOUBLE", "-99999999999999.984375::DOUBLE", False),
        ("123456789012345678.01::DECIMAL(38,2)", "123456789012345678.02::DECIMAL(38,2)", False),
        ("2.5::DOUBLE", "2.5::DOUBLE", True),
        ("NULL::DOUBLE", "NULL::DOUBLE", True),
    ],
    ids=["near", "one_float_step", "large_decimal", "equal", "null"],
)
@pytest.mark.parametrize("term", ["k", "-k DESC"])
def test_only_rows_the_database_ranks_equal_can_replace_each_other(boundary, other, tied, term):
    values = f"(VALUES ({boundary}, 'a'), ({other}, 'b')) AS t(k, name)"
    with duckdb.connect() as connection:
        _, _, reference = _reference(connection, f"SELECT k, name FROM {values} ORDER BY {term} LIMIT 1")
        rows = connection.execute(f"SELECT k, name FROM {values} ORDER BY name").fetchall()
    assert [reference.matches([row]) for row in rows] == [True, tied]


def test_order_terms_outside_the_output_fail_closed():
    sql = "SELECT a FROM (VALUES (1, 3), (3, 1)) AS t(a, b) ORDER BY b LIMIT 1"
    with duckdb.connect() as connection, pytest.raises((ValueError, duckdb.Error)):
        _reference(connection, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "(SELECT a FROM t ORDER BY a LIMIT 1)",
        "SELECT a FROM (SELECT a FROM t LIMIT 1) AS inner_rows ORDER BY a",
    ],
    ids=["subquery_wrapper", "inner_limit"],
)
def test_an_unsupported_statement_shape_fails_closed(sql):
    with pytest.raises(ValueError, match="Unsupported pinned statement shape"):
        ranking_query(sql, [("a", "BIGINT")])


@cache
def _pinned_sql():
    values = library.qualification_parameters()["values"]
    return library.render_statements(values, "duckdb", "legacy")[0]


_MONTHLY = {
    "47": (
        "CREATE TABLE store(s_store_sk INT, s_store_name VARCHAR, s_company_name VARCHAR);"
        "INSERT INTO store VALUES (1, 'store', 'company');"
        "CREATE TABLE store_sales AS SELECT i AS ss_item_sk, d_date_sk AS ss_sold_date_sk, 1 AS ss_store_sk, "
        "(10 + i + 100 * (d_moy % 3 = 0)::INT)::DECIMAL(7,2) AS ss_sales_price FROM date_dim, range(60) AS r(i)"
    ),
    "57": (
        "CREATE TABLE call_center(cc_call_center_sk INT, cc_name VARCHAR);"
        "INSERT INTO call_center VALUES (1, 'center');"
        "CREATE TABLE catalog_sales AS SELECT i AS cs_item_sk, d_date_sk AS cs_sold_date_sk, 1 AS cs_call_center_sk, "
        "(10 + i + 100 * (d_moy % 3 = 0)::INT)::DECIMAL(7,2) AS cs_sales_price FROM date_dim, range(60) AS r(i)"
    ),
}


@pytest.mark.parametrize("query", ["47", "57"])
def test_a_changed_measure_in_a_truncated_statement_fails(query):
    sql = _pinned_sql()[query]
    with duckdb.connect() as connection:
        connection.execute(
            "CREATE TABLE date_dim AS SELECT y * 100 + m AS d_date_sk, y AS d_year, m AS d_moy "
            "FROM range(1998, 2001) AS a(y), range(1, 13) AS b(m);"
            "CREATE TABLE item AS SELECT i AS i_item_sk, 'category' AS i_category, 'brand' || i AS i_brand "
            "FROM range(60) AS r(i)"
        )
        connection.execute(_MONTHLY[query])
        columns, rows, reference = _reference(connection, sql)
    assert len(rows) == 100
    assert reference.matches(rows)
    measure = [name for name, _ in columns].index("nsum")
    changed = [list(row) for row in rows]
    changed[0][measure] += 1
    changed = [tuple(row) for row in changed]
    assert not reference.matches(changed)
    assert reference.locate(changed, columns) == {"kind": "value", "row": 0, "column": measure, "column_name": "nsum"}
