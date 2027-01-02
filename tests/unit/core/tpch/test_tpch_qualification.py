from decimal import Decimal

import pytest

from benchbox.core.expected_results.loader import _find_tpch_answers_dir, parse_tpch_answer_values
from benchbox.core.tpch.qualification import COLUMN_KINDS, STATEMENTS, cell_matches, compare_answer

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpch]


def test_exact_cells():
    assert cell_matches(5, "5", "exact")
    assert not cell_matches(6, "5", "exact")
    assert cell_matches(Decimal("25.52"), "25.52", "exact")
    assert not cell_matches(Decimal("25.53"), "25.52", "exact")
    assert not cell_matches(Decimal("25.524"), "25.52", "exact")
    assert cell_matches("FRANCE   ", "FRANCE", "exact")
    assert cell_matches(None, "", "exact")


def test_sum_cells_allow_one_hundred_dollars():
    assert cell_matches(Decimal("1000.00"), "1100.00", "sum")
    assert not cell_matches(Decimal("1000.00"), "1100.01", "sum")


def test_ratio_cells_allow_one_percent_after_rounding():
    assert cell_matches(Decimal("16.5379"), "16.38", "ratio")
    assert not cell_matches(Decimal("16.60"), "16.38", "ratio")
    assert cell_matches(0.0296, "0.03", "ratio")


@pytest.mark.parametrize(
    ("actual", "printed", "status"),
    [
        ("348506.02", "348406.02", "match"),
        ("348506.03", "348406.02", "mismatch"),
        ("1010.01", "1000.00", "mismatch"),
    ],
)
def test_q17_must_meet_both_aggregate_limits(actual, printed, status):
    assert compare_answer(17, [(Decimal(actual),)], ((printed,),))["status"] == status


def test_row_count_and_width_are_checked():
    answer = (("1", "2"),)
    assert compare_answer(4, [("1-URGENT", 2)], (("1-URGENT", "2"),))["status"] == "match"
    assert compare_answer(4, [], answer)["status"] == "mismatch"
    assert compare_answer(4, [("1-URGENT",)], (("1-URGENT", "2"),))["status"] == "mismatch"


def test_dates_compare_by_iso_text():
    from datetime import UTC, date, datetime

    assert cell_matches(date(1995, 3, 5), "1995-03-05", "exact")
    assert cell_matches(datetime(1995, 3, 5), "1995-03-05", "exact")
    assert not cell_matches(datetime(1995, 3, 5, 12, 30), "1995-03-05", "exact")
    assert not cell_matches(datetime(1995, 3, 5, 0, 0, 0, 1, tzinfo=UTC), "1995-03-05", "exact")


def test_column_kinds_cover_every_answer_file():
    directory = _find_tpch_answers_dir()
    for statement in STATEMENTS:
        answer = parse_tpch_answer_values(directory / f"q{statement}.out")
        assert len(answer.columns) == len(COLUMN_KINDS[int(statement)]), statement
        assert answer.rows


def _failing_execute(sql):
    raise RuntimeError("no engine")


@pytest.mark.parametrize("backend", ["native", "legacy"])
def test_receipt_follows_the_backend_of_the_qualified_run(backend):
    from benchbox.core.tpch.qualification import qualify_tpch

    receipt = qualify_tpch(_failing_execute, "duckdb", {"name": "q"}, {}, backend=backend).to_dict()
    if backend == "native":
        assert receipt["generator"]["backend"] == "benchbox-datagen"
        assert "version" in receipt["generator"]
    else:
        assert receipt["generator"]["backend"] == "legacy"
        assert len(receipt["generator"]["qgen"]) == 64
        assert receipt["parameters"]["source"] == "qgen -d"


@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
@pytest.mark.parametrize("fails", [False, True])
def test_receipt_hashes_the_specification_and_the_text_the_engine_received(monkeypatch, dialect, fails):
    from benchbox.core.qualification.execution import submit_unchanged
    from benchbox.core.qualification.receipt import sha256_text
    from benchbox.core.tpch import qualification
    from benchbox.core.tpch.benchmark import TPCHBenchmark
    from benchbox.platforms.clickhouse.workload import ClickHouseWorkloadMixin

    monkeypatch.setattr(qualification, "STATEMENTS", ("3", "6"))
    received = []

    def execute(sql):
        received.append(sql)
        if fails:
            raise RuntimeError("no engine")
        return [], []

    prepares = {
        "duckdb": submit_unchanged,
        "clickhouse": lambda sql: ClickHouseWorkloadMixin.prepare_sql_for_execution(object(), sql),
    }
    statements = qualification.qualify_tpch(
        execute, dialect, {"name": "q"}, {}, backend="native", prepare=prepares[dialect]
    ).to_dict()["statements"]
    benchmark = TPCHBenchmark(scale_factor=1.0)
    specification = [benchmark.get_query(number, scale_factor=1.0, dialect=dialect) for number in (3, 6)]

    assert [entry["verdict"] for entry in statements] == ["error" if fails else "mismatch"] * 2
    assert [entry["sql_sha256"] for entry in statements] == [sha256_text(sql) for sql in specification]
    assert [entry["submitted_sql_sha256"] for entry in statements] == [sha256_text(sql) for sql in received]
    assert [a != b for a, b in zip(specification, received, strict=True)] == [dialect == "clickhouse"] * 2


def test_statement_time_excludes_generation_and_preparation(monkeypatch):
    from benchbox.core.tpch import qualification

    clock = [0.0]
    monkeypatch.setattr(qualification, "STATEMENTS", ("6",))
    monkeypatch.setattr(qualification, "mono_time", lambda: clock[0])
    monkeypatch.setattr(qualification, "elapsed_seconds", lambda start: clock[0] - start)

    def prepare(sql):
        clock[0] += 50.0
        return sql

    def execute(_sql):
        clock[0] += 2.0
        return [], []

    receipt = qualification.qualify_tpch(execute, "duckdb", {"name": "q"}, {}, backend="native", prepare=prepare)

    assert receipt.statements[0].seconds == 2.0
