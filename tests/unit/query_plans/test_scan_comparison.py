from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from click.testing import CliRunner

from benchbox.cli.commands.compare import compare
from benchbox.cli.commands.compare_plans import compare_plans
from benchbox.core.analysis.sampling import plan_work
from benchbox.core.query_plans.comparison import (
    compare_query_plans,
    generate_plan_comparison_summary,
    scan_information,
)
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.read_primitives.pair_plans import plan_evidence
from benchbox.core.read_primitives.sampling_sql import SAMPLING_QUERIES
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.query_plan_models import QueryPlanDAG
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _plan(platform: str, explain_output: str) -> QueryPlanDAG:
    plan = get_parser_for_platform(platform).parse_explain_output("1", explain_output)
    assert plan is not None
    return plan


def _sqlite(detail: str) -> QueryPlanDAG:
    return _plan("sqlite", f"2|0|{detail}")


def _postgres(node_type: str, **fields: object) -> QueryPlanDAG:
    condition = "Index Cond" if "Index" in node_type else "Filter"
    node = {"Node Type": node_type, "Relation Name": "orders", condition: "(o_orderkey = 1)", **fields}
    return _plan("postgresql", json.dumps([{"Plan": node}]))


def _duckdb(rows_scanned: int | None) -> QueryPlanDAG:
    scan = {"operator_name": "SEQ_SCAN", "extra_info": {"Table": "orders"}, "children": []}
    if rows_scanned is not None:
        scan["operator_rows_scanned"] = rows_scanned
    return _plan("duckdb", json.dumps({"children": [scan]}))


def _results(plan: QueryPlanDAG, platform: str):
    row = {
        "query_id": "1",
        "execution_time_ms": 5.0,
        "status": "SUCCESS",
        "rows_returned": 1,
        "run_type": "measurement",
        "query_plan": plan,
        "plan_fingerprint": plan.plan_fingerprint,
    }
    return make_benchmark_results(platform=platform, query_plans_captured=1, query_results=[row])


@pytest.mark.parametrize(
    ("baseline", "current", "expected"),
    [
        (
            _sqlite("SCAN orders"),
            _sqlite("SEARCH orders USING INDEX idx_key (o_orderkey=?)"),
            [("SCAN", "INDEX_SCAN using index idx_key")],
        ),
        (_postgres("Seq Scan"), _postgres("Index Scan"), [("Seq Scan", "Index Scan")]),
        (
            _sqlite("SCAN orders USING COVERING INDEX idx_date"),
            _sqlite("SCAN orders USING COVERING INDEX idx_status"),
            [("SCAN using index idx_date", "SCAN using index idx_status")],
        ),
        (_sqlite("SCAN orders"), _sqlite("SCAN orders"), []),
    ],
    ids=["sqlite", "postgresql", "covering-indexes", "repeated"],
)
def test_access_path_note_leaves_verdict_identical(baseline, current, expected) -> None:
    comparison = compare_query_plans(baseline, current)
    summary = generate_plan_comparison_summary(_results(baseline, "engine"), _results(current, "engine"))

    assert comparison.plans_identical
    assert summary.plans_unchanged == 1
    for source in (comparison, summary.structural_differences[0]):
        notes = scan_information(source).get("access_path_differences", [])
        assert [(note["baseline"], note["current"]) for note in notes] == expected
        assert all(note["table"] == "orders" for note in notes)


def test_missing_scan_type_gives_no_note() -> None:
    known = _sqlite("SCAN orders")
    unknown = _sqlite("SEARCH orders USING INDEX idx_key (o_orderkey=?)")
    unknown.logical_root.physical_operator = None

    assert scan_information(compare_query_plans(known, unknown)) == {}
    assert scan_information(compare_query_plans(unknown, known)) == {}


def _analyzed_postgres(rows: float, removed: int, loops: int) -> QueryPlanDAG:
    return _postgres("Seq Scan", **{"Actual Rows": rows, "Rows Removed by Filter": removed, "Actual Loops": loops})


@pytest.mark.parametrize(
    ("baseline", "current", "platforms", "expected"),
    [
        (_duckdb(100), _duckdb(7), ("DuckDB", "DuckDB"), {"baseline": 100, "current": 7, "approximate": False}),
        (
            _analyzed_postgres(10, 5, 1),
            _analyzed_postgres(2, 0, 1),
            ("PostgreSQL", "PostgreSQL"),
            {"baseline": 15, "current": 2, "approximate": True},
        ),
        (_duckdb(None), _duckdb(None), ("DuckDB", "DuckDB"), None),
        (_duckdb(100), _duckdb(None), ("DuckDB", "DuckDB"), None),
        (_postgres("Seq Scan"), _analyzed_postgres(2, 0, 1), ("PostgreSQL", "PostgreSQL"), None),
        (_duckdb(100), _analyzed_postgres(2, 0, 1), ("DuckDB", "PostgreSQL"), None),
        (_analyzed_postgres(2, 0, 1), _analyzed_postgres(2, 0, 1), ("PostgreSQL", "TimescaleDB"), None),
    ],
    ids=["duckdb", "postgresql", "unanalyzed", "one-duckdb", "one-postgresql", "cross-engine", "same-parser"],
)
def test_rows_read_shown_only_for_two_analyzed_runs_of_one_engine(
    tmp_path: Path, baseline, current, platforms, expected
) -> None:
    runs = [_results(plan, platform) for plan, platform in zip((baseline, current), platforms, strict=True)]
    summary = generate_plan_comparison_summary(*runs)

    assert scan_information(summary.structural_differences[0]).get("rows_read") == expected
    if platforms[0] == platforms[1]:
        assert scan_information(compare_query_plans(baseline, current)).get("rows_read") == expected


def _save(directory: Path, plan: QueryPlanDAG, platform: str) -> str:
    return str(ResultExporter(output_dir=directory).export_result(_results(plan, platform), ["json"])["json"])


def _postgres_tree(node: dict) -> QueryPlanDAG:
    return _plan("postgresql", json.dumps([{"Plan": node}]))


def _pg_scan(node_type: str = "Seq Scan", table: str | None = "orders", **fields: object) -> dict:
    return {"Node Type": node_type, **({"Relation Name": table} if table else {}), **fields}


def _analyzed_scan(rows: float, loops: int = 1, node_type: str = "Seq Scan", **fields: object) -> dict:
    return _pg_scan(node_type, **{"Actual Rows": rows, "Actual Loops": loops, **fields})


def test_postgresql_rows_read_is_counted_once_or_withheld() -> None:
    recheck = {"Rows Removed by Filter": 1, "Rows Removed by Index Recheck": 100}
    child = _analyzed_scan(5)
    cases = (
        (_analyzed_scan(10, node_type="Bitmap Heap Scan", **recheck), "PostgreSQL", 111),
        (_analyzed_scan(0, 1_000_000), "PostgreSQL", None),
        (_analyzed_scan(10.0, 3, **{"Rows Removed by Filter": 0}), "PostgreSQL", None),
        (_analyzed_scan(10.5, 2), "PostgreSQL", 21),
        ({"Node Type": "Append", "Plans": [child, child]}, "PostgreSQL", 10),
        (_analyzed_scan(5, node_type="Custom Scan", Plans=[child]), "PostgreSQL", None),
        ({"Node Type": "Custom Scan", "Plans": [child]}, "PostgreSQL", None),
        (child, "TimescaleDB", None),
        (child, "pg_duckdb", None),
    )
    for node, platform, expected in cases:
        results = _results(_postgres_tree(node), platform)
        summary = generate_plan_comparison_summary(results, results)
        rows = scan_information(summary.structural_differences[0]).get("rows_read")
        assert (rows and rows["baseline"]) == expected, (node, platform)


def _bitmap(*indexes: str) -> QueryPlanDAG:
    scans = [_pg_scan("Bitmap Index Scan", None, **{"Index Name": index}) for index in indexes]
    inner = scans[0] if len(scans) == 1 else {"Node Type": "BitmapAnd", "Plans": scans}
    return _postgres_tree(_pg_scan("Bitmap Heap Scan", Plans=[inner]))


def _singlestore(key: str) -> QueryPlanDAG:
    return _plan("singlestore", f"Project [o.id]\n    IndexRangeScan db.orders, KEY {key} (id) scan:[id > 1]")


def _doris(index: str) -> QueryPlanDAG:
    return _plan("doris", f"PLAN FRAGMENT 0\n  0:VOlapScanNode(1)\n     TABLE: db.orders({index}), PREAGGREGATION: ON")


def _questdb(access: str) -> QueryPlanDAG:
    return _plan("questdb", f"PageFrame\n    {access}\n    Frame forward scan on: orders")


def test_index_names_are_noted_without_changing_the_verdict() -> None:
    def indexed(name: str) -> QueryPlanDAG:
        return _postgres_tree(_pg_scan("Index Scan", **{"Index Name": name}))

    cases = (
        (indexed("a"), indexed("b"), "Index Scan using index a", "Index Scan using index b"),
        (_bitmap("a"), _bitmap("b"), "Bitmap Heap Scan using index a", "Bitmap Heap Scan using index b"),
        (_bitmap("a", "c"), _bitmap("c", "b"), "using index a, c", "using index b, c"),
        (_singlestore("a"), _singlestore("b"), "using index a", "using index b"),
        (_doris("orders"), _doris("by_date"), "VOlapScanNode", "using index by_date"),
        (
            _questdb("Row forward scan"),
            _questdb("Index forward scan on: sym"),
            "PageFrame",
            "PageFrame using index sym",
        ),
    )
    for baseline, current, before, after in cases:
        comparison = compare_query_plans(baseline, current)
        assert comparison.plans_identical, (before, after)
        [note] = scan_information(comparison)["access_path_differences"]
        assert note["baseline"].endswith(before) and note["current"].endswith(after), note


def test_rows_read_is_zero_only_when_the_plan_proves_no_table_was_read() -> None:
    connection = duckdb.connect()
    connection.execute("create table orders as select range as o_orderkey from range(10)")

    def explain(query: str, options: str) -> str:
        return connection.execute(f"explain ({options}format json) {query}").fetchall()[0][1]

    one_time_false = {"Node Type": "Result", "Actual Rows": 0, "Actual Loops": 1, "One-Time Filter": "false"}
    never_executed = _pg_scan(**{"Actual Rows": 0, "Actual Loops": 0})
    undecoded = {"Node Type": "Gather", "Actual Rows": 0, "Actual Loops": 1}
    empty = "select * from orders where 1 = 0"
    cases = (
        ("duckdb", explain(empty, "analyze, "), 0),
        ("duckdb", explain("select count(*) from orders where false", "analyze, "), 0),
        ("duckdb", explain(empty, ""), None),
        ("duckdb", json.dumps({"children": [{"operator_name": "HASH_JOIN", "cardinality": 0}]}), None),
        ("postgresql", json.dumps([{"Plan": one_time_false}]), 0),
        ("postgresql", json.dumps([{"Plan": {"Node Type": "Append", "Plans": [never_executed]}}]), 0),
        ("postgresql", json.dumps([{"Plan": {"Node Type": "Result", "One-Time Filter": "false"}}]), None),
        ("postgresql", json.dumps([{"Plan": undecoded}]), None),
    )
    query_id = next(iter(SAMPLING_QUERIES))
    for platform, output, expected in cases:
        plan = _plan(platform, output)
        rows = scan_information(compare_query_plans(plan, plan)).get("rows_read")
        assert (None if rows is None else rows["baseline"]) == expected, output
        assert plan_work([{"query_id": query_id, "query_plan": plan}])[query_id].rows_read == expected, output
        assert plan_evidence(platform.removesuffix("ql"), None, output)["work"]["rows_scanned"] == expected, output

    truncated = _plan("duckdb", explain(empty, "analyze, "))
    truncated.truncated_at_depth = 1
    assert scan_information(compare_query_plans(truncated, truncated)) == {}


def test_saved_results_show_the_same_information_in_text_and_json(tmp_path: Path) -> None:
    first = _save(tmp_path / "first", _analyzed_postgres(10, 5, 1), "PostgreSQL")
    index_scan = _postgres("Index Scan", **{"Actual Rows": 2, "Actual Loops": 1})
    second = _save(tmp_path / "second", index_scan, "PostgreSQL")
    note = "1: access path differs on orders: Seq Scan (baseline) vs Index Scan (current)"
    rows = "1: rows read by scans: approximately 15 (baseline), approximately 2 (current)"
    runs = ["--run1", first, "--run2", second]

    for arguments in (runs, [*runs, "--query-id", "1"], [*runs, "--summary"]):
        output = CliRunner().invoke(compare_plans, arguments).output
        assert note in output, arguments
        assert rows in output, arguments
    for name, extra in (("queries.html", []), ("summary.html", ["--summary"])):
        page = tmp_path / name
        CliRunner().invoke(compare_plans, [*runs, *extra, "--output", "html", "--output-file", str(page)])
        assert note in page.read_text(encoding="utf-8"), name
        assert rows in page.read_text(encoding="utf-8"), name

    for output_format in ("text", "markdown", "html"):
        output = CliRunner().invoke(compare, [first, second, "--include-plans", "--format", output_format]).output
        unwrapped = " ".join(output.replace("\\", "").split())
        assert note in unwrapped, output_format
        assert rows in unwrapped, output_format

    report = tmp_path / "plans.json"
    CliRunner().invoke(compare_plans, [*runs, "--output", "json", "--output-file", str(report)])
    entry = json.loads(report.read_text(encoding="utf-8"))[0]
    assert entry["plans_identical"]
    assert entry["access_path_differences"] == [{"table": "orders", "baseline": "Seq Scan", "current": "Index Scan"}]
    assert entry["rows_read"] == {"baseline": 15, "current": 2, "approximate": True}
