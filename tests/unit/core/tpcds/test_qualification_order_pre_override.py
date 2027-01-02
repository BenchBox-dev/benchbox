import json
from pathlib import Path

import pytest

from benchbox.core.equivalence.cross_surface import (
    ORDER_UNVERIFIABLE,
    _derived_order_plan,
    _derived_order_violation,
    output_projection_names,
)
from benchbox.core.tpcds.qualification import library
from benchbox.utils.datagen_backend import resolve_effective_backend
from benchbox.utils.dialect_utils import translate_sql_query

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcds]

Q36_SPECIFICATION = (
    "SELECT CAST(SUM(ss_net_profit) AS DECIMAL) / SUM(ss_ext_sales_price) AS gross_margin, i_category, i_class, "
    "GROUPING(i_category) + GROUPING(i_class) AS lochierarchy, "
    "RANK() OVER (PARTITION BY GROUPING(i_category) + GROUPING(i_class), "
    "CASE WHEN GROUPING(i_class) = 0 THEN i_category END "
    "ORDER BY CAST(SUM(ss_net_profit) AS DECIMAL) / SUM(ss_ext_sales_price) ASC) AS rank_within_parent "
    "FROM store_sales, item GROUP BY ROLLUP (i_category, i_class) "
    "ORDER BY lochierarchy DESC, CASE WHEN lochierarchy = 0 THEN i_category END, rank_within_parent LIMIT 100"
)
Q36_EXECUTED = Q36_SPECIFICATION.replace(
    "CASE WHEN lochierarchy = 0 THEN",
    "CASE WHEN (GROUPING(i_category) + GROUPING(i_class)) = 0 THEN",
)
Q36_COLUMNS = [
    ("gross_margin", "DECIMAL(18,6)"),
    ("i_category", "VARCHAR(50)"),
    ("i_class", "VARCHAR(50)"),
    ("lochierarchy", "BIGINT"),
    ("rank_within_parent", "BIGINT"),
]
Q36_ROWS = [
    ("0.10", None, None, 2, 1),
    ("0.20", "Books", None, 1, 1),
    ("0.30", "Home", None, 1, 2),
    ("0.50", "Books", "fiction", 0, 1),
    ("0.40", "Books", "history", 0, 2),
    ("0.60", "Home", "decor", 0, 1),
]

Q70_SPECIFICATION = (
    "SELECT SUM(ss_net_profit) AS total_sum, s_state, s_county, "
    "GROUPING(s_state) + GROUPING(s_county) AS lochierarchy, "
    "RANK() OVER (PARTITION BY GROUPING(s_state) + GROUPING(s_county), "
    "CASE WHEN GROUPING(s_county) = 0 THEN s_state END ORDER BY SUM(ss_net_profit) DESC) AS rank_within_parent "
    "FROM store_sales, store GROUP BY ROLLUP (s_state, s_county) "
    "ORDER BY lochierarchy DESC, CASE WHEN lochierarchy = 0 THEN s_state END, rank_within_parent LIMIT 100"
)
Q70_EXECUTED = Q70_SPECIFICATION.replace(
    "CASE WHEN lochierarchy = 0 THEN",
    "CASE WHEN (GROUPING(s_state) + GROUPING(s_county)) = 0 THEN",
)
Q70_COLUMNS = [
    ("total_sum", "DECIMAL(18,2)"),
    ("s_state", "VARCHAR(2)"),
    ("s_county", "VARCHAR(30)"),
    ("lochierarchy", "BIGINT"),
    ("rank_within_parent", "BIGINT"),
]
Q70_ROWS = [
    ("90.00", None, None, 2, 1),
    ("50.00", "TN", None, 1, 1),
    ("40.00", "AL", None, 1, 2),
    ("25.00", "AL", "Mobile", 0, 1),
    ("15.00", "AL", "Baldwin", 0, 2),
    ("50.00", "TN", "Davidson", 0, 1),
]


def _answer(rows):
    return {
        "file": "q.ans",
        "sha256": "x",
        "null_tokens": ["NULL"],
        "columns": ("c",) * 5,
        "rows": tuple(tuple("NULL" if cell is None else str(cell) for cell in row) for row in rows),
        "null_order": "unspecified",
    }


def _typed(rows, columns):
    from benchbox.core.tpcds.qualification.library import convert_rows

    return convert_rows(_answer(rows), [kind for _, kind in columns])


def _evaluate(query, executed, specification, columns, rows, returned):
    return library.evaluate_statement(
        query,
        executed,
        columns,
        _typed(returned, columns),
        [_answer(rows)],
        dialect="postgres",
        order_sql=specification,
    )


@pytest.mark.parametrize(
    ("query", "executed", "specification", "columns", "rows"),
    [
        ("36", Q36_EXECUTED, Q36_SPECIFICATION, Q36_COLUMNS, Q36_ROWS),
        ("70", Q70_EXECUTED, Q70_SPECIFICATION, Q70_COLUMNS, Q70_ROWS),
    ],
)
def test_rollup_order_is_checked_against_the_specification_text(query, executed, specification, columns, rows):
    assert _evaluate(query, executed, specification, columns, rows, rows)["status"] == "match"

    misordered = [rows[0], rows[2], rows[1], *rows[3:]]
    result = _evaluate(query, executed, specification, columns, rows, misordered)
    detail = result["comparisons"][0]["sql_to_printed"]["detail"]
    assert result["status"] == "mismatch"
    assert "breaks the ORDER BY" in detail
    assert "Binder" not in detail

    misordered = [*rows[:3], rows[4], rows[3], rows[5]]
    detail = _evaluate(query, executed, specification, columns, rows, misordered)["comparisons"][0]["sql_to_printed"][
        "detail"
    ]
    assert "breaks the ORDER BY" in detail


def test_executed_rollup_order_without_the_specification_text_fails_closed():
    result = library.evaluate_statement(
        "36",
        Q36_EXECUTED,
        Q36_COLUMNS,
        _typed(Q36_ROWS, Q36_COLUMNS),
        [_answer(Q36_ROWS)],
        dialect="postgres",
    )
    detail = result["comparisons"][0]["sql_to_printed"]["detail"]
    assert result["status"] == "mismatch"
    assert "cannot be verified" in detail
    assert "GROUPING" in detail
    assert "Binder" not in detail


@pytest.mark.parametrize(
    "term",
    [
        "CASE WHEN (GROUPING(a) + GROUPING(b)) = 0 THEN a END",
        "SUM(a)",
        "RANK() OVER (ORDER BY b)",
    ],
)
def test_order_terms_computed_in_the_grouping_scope_are_not_labelled_verified(term):
    plan = _derived_order_plan(
        f"SELECT a, b FROM t GROUP BY ROLLUP (a, b) ORDER BY {term}",
        lambda: [("a", "BIGINT"), ("b", "BIGINT")],
    )
    assert plan.status.kind == ORDER_UNVERIFIABLE
    assert plan.status.computed
    assert plan.terms == ()


def test_output_column_names_guard_rejects_an_override_that_renames_a_column(monkeypatch):
    import json

    from benchbox.tpcds import TPCDS

    inputs = json.loads(library._INPUTS.read_text(encoding="utf-8"))
    values = library.qualification_parameters(manifest=inputs)["values"]
    monkeypatch.setattr(library, "STATEMENTS", ("36",))

    executed, specification = library.render_statements(values, "postgres", "native")
    assert "CASE WHEN lochierarchy = 0" in specification["36"]
    assert "CASE WHEN (GROUPING(i_category) + GROUPING(i_class)) = 0" in executed["36"]

    impl = TPCDS(scale_factor=1.0)._impl
    monkeypatch.setattr(
        type(impl),
        "_apply_target_dialect_overrides",
        lambda self, number, query, dialect, variant=None: query.replace("AS gross_margin", "AS margin"),
    )
    with pytest.raises(ValueError, match="changed the output columns of statement 36"):
        library.render_statements(values, "postgres", "native")


def test_computed_order_plan_reports_a_violation_in_the_shared_checker():
    columns = [("a", "BIGINT"), ("b", "BIGINT")]
    sql = "SELECT a, b FROM t GROUP BY ROLLUP (a, b) ORDER BY CASE WHEN GROUPING(a) = 0 THEN a END"
    violation = _derived_order_violation(sql, columns, [(1, 1), (2, 2)])
    assert violation is not None
    assert "cannot be verified" in violation
    assert "GROUPING" in violation
    assert _derived_order_violation(sql, columns, [(1, 1)]) is None


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "tsql", "bigquery", "spark", "databricks"])
def test_output_projection_names_compare_unnamed_projections_in_every_dialect(dialect):
    assert output_projection_names("SELECT a, 1 + b, c FROM t", dialect) == ("a", "", "c")
    assert output_projection_names("SELECT a, 1 + b, c FROM t", dialect) != output_projection_names(
        "SELECT a, c, 1 + b FROM t", dialect
    )
    assert output_projection_names("SELECT a, 1 + b FROM t", dialect) != output_projection_names(
        "SELECT a FROM t", dialect
    )
    assert output_projection_names("SELECT ((( FROM", dialect) is None


def test_output_name_guard_rejects_an_unparsable_override(monkeypatch):
    import json

    from benchbox.tpcds import TPCDS

    inputs = json.loads(library._INPUTS.read_text(encoding="utf-8"))
    values = library.qualification_parameters(manifest=inputs)["values"]
    monkeypatch.setattr(library, "STATEMENTS", ("36",))
    monkeypatch.setattr(
        type(TPCDS(scale_factor=1.0)._impl),
        "_apply_target_dialect_overrides",
        lambda self, number, query, dialect, variant=None: "SELECT ((( FROM",
    )
    with pytest.raises(ValueError, match="cannot parse the output columns of statement 36"):
        library.render_statements(values, "mysql", "native")


def _prepared(query, executed, specification, answer):
    return {
        "specification": "spec",
        "specification_url": "url",
        "specification_audit": {"pdf_sha256": "p"},
        "parameters_sha256": "v",
        "parameter_values_hash": "h",
        "sql": {query: executed},
        "order_sql": {query: specification},
        "answers": {query: [answer]},
        "generator": {"backend": "native", "version": "1"},
        "templates": {},
        "answer_manifest_sha256": "m",
    }


def test_receipt_matches_rollup_rows_by_checking_the_specification_order(monkeypatch):
    monkeypatch.setattr(library, "STATEMENTS", ("36",))
    monkeypatch.setattr(
        library,
        "prepare_inputs",
        lambda *args: _prepared("36", Q36_EXECUTED, Q36_SPECIFICATION, _answer(Q36_ROWS)),
    )
    receipt = library.qualify_tpcds(
        lambda sql: (Q36_COLUMNS, _typed(Q36_ROWS, Q36_COLUMNS)),
        Path("."),
        "postgres",
        {"name": "d", "scale_factor": 1},
        {},
    )
    statement = receipt.to_dict()["statements"][0]
    assert statement["verdict"] == "match"
    assert "comparison_detail" not in statement


def test_receipt_records_why_a_statement_failed(monkeypatch):
    answer = {**_answer([("1",)]), "columns": ("a",)}
    monkeypatch.setattr(library, "STATEMENTS", ("1",))
    monkeypatch.setattr(
        library,
        "prepare_inputs",
        lambda *args: {
            "specification": "spec",
            "specification_url": "url",
            "specification_audit": {"pdf_sha256": "p"},
            "parameters_sha256": "v",
            "parameter_values_hash": "h",
            "sql": {"1": "SELECT 2"},
            "order_sql": {"1": "SELECT 2"},
            "answers": {"1": [answer]},
            "generator": {"backend": "native", "version": "1"},
            "templates": {},
            "answer_manifest_sha256": "m",
        },
    )
    receipt = library.qualify_tpcds(
        lambda sql: ([("a", "BIGINT")], [(2,)]), Path("."), "duckdb", {"name": "d", "scale_factor": 1}, {}
    )
    statement = receipt.to_dict()["statements"][0]
    assert statement["detail"] == "unclassified_printed_mismatch"
    assert statement["comparison_detail"].startswith("q.ans: ")


def test_q41_mysql_order_over_a_parenthesised_output_column_is_checked(monkeypatch):
    monkeypatch.setattr(library, "STATEMENTS", ("41",))
    document = library.qualification_parameters(manifest=json.loads(library._INPUTS.read_text(encoding="utf-8")))
    _, specification = library.render_statements(document["values"], "mysql", resolve_effective_backend(None, "tpcds"))
    sql = translate_sql_query(specification["41"], "duckdb", source_dialect="mysql", identify=False, strict=True)
    columns = [("i_product_name", "VARCHAR")]
    ordered = [("alpha",), ("beta",)]

    assert library.compare_rows(ordered, ordered, "41", sql, columns, "mysql")["status"] == "match"
    assert library.compare_rows(ordered, ordered[::-1], "41", sql, columns, "mysql")["status"] == "mismatch"


def test_computed_term_does_not_fail_an_order_the_check_could_never_resolve():
    sql = (
        "SELECT a, b FROM t GROUP BY ROLLUP (a, b) ORDER BY CASE WHEN GROUPING(a) IS NULL THEN 1 ELSE 0 END, SUM(x), b"
    )
    plan = _derived_order_plan(sql, lambda: [("a", "BIGINT"), ("b", "BIGINT")])
    assert plan.status.kind == ORDER_UNVERIFIABLE
    assert not plan.status.computed
    assert (
        library.compare_rows([(1, 1), (2, 2)], [(1, 1), (2, 2)], "1", sql, [("a", "BIGINT"), ("b", "BIGINT")])["status"]
        == "match"
    )


@pytest.mark.parametrize("rewrite", [lambda sql: sql, lambda sql: f"{sql} SETTINGS x = 1"], ids=["same", "rewritten"])
@pytest.mark.parametrize("fails", [False, True])
def test_receipt_hashes_the_specification_and_the_text_the_engine_received(monkeypatch, rewrite, fails):
    from benchbox.core.qualification.receipt import sha256_text

    monkeypatch.setattr(library, "STATEMENTS", ("36",))
    monkeypatch.setattr(
        library,
        "prepare_inputs",
        lambda *args: _prepared("36", Q36_EXECUTED, Q36_SPECIFICATION, _answer(Q36_ROWS)),
    )
    clock = [0.0]
    monkeypatch.setattr(library, "mono_time", lambda: clock[0])
    monkeypatch.setattr(library, "elapsed_seconds", lambda start: clock[0] - start)
    received = []

    def prepare(sql):
        clock[0] += 50.0
        return rewrite(sql)

    def execute(sql):
        received.append(sql)
        clock[0] += 2.0
        if fails:
            raise RuntimeError("no engine")
        return Q36_COLUMNS, _typed(Q36_ROWS, Q36_COLUMNS)

    receipt = library.qualify_tpcds(execute, Path("."), "postgres", {"name": "d"}, {}, prepare=prepare)
    statement = receipt.to_dict()["statements"][0]

    assert received == [rewrite(Q36_EXECUTED)]
    assert statement["verdict"] == ("error" if fails else "match")
    assert statement["sql_sha256"] == sha256_text(Q36_EXECUTED)
    assert statement["submitted_sql_sha256"] == sha256_text(received[0])
    assert statement["seconds"] == 2.0


def test_receipt_of_a_failed_preparation_records_no_submitted_text(monkeypatch):
    monkeypatch.setattr(library, "STATEMENTS", ("36",))
    monkeypatch.setattr(
        library,
        "prepare_inputs",
        lambda *args: _prepared("36", Q36_EXECUTED, Q36_SPECIFICATION, _answer(Q36_ROWS)),
    )

    def prepare(_sql):
        raise ValueError("cannot prepare")

    receipt = library.qualify_tpcds(pytest.fail, Path("."), "postgres", {"name": "d"}, {}, prepare=prepare)
    statement = receipt.to_dict()["statements"][0]

    assert (statement["verdict"], statement["detail"]) == ("error", "cannot prepare")
    assert "submitted_sql_sha256" not in statement
