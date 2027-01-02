# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import datetime
import inspect
import math
import re
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from scripts.sql_execution_gate import gate
from tests import required_local_cases as required

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MATRIX = required.MATRIX_MODULE
PARITY = required.ADAPTER_PARITY_MODULE
ROOT = Path(__file__).resolve().parents[2]


def test_inventory_is_exact_original_four_plus_value_parity() -> None:
    assert (
        f"{MATRIX}::test_local_platform_benchmark_matrix[tpch-duckdb]",
        f"{MATRIX}::test_local_platform_benchmark_matrix[tpcds-duckdb]",
        f"{MATRIX}::test_local_platform_benchmark_matrix[tpch-datafusion]",
        f"{MATRIX}::test_local_dataframe_platform_benchmark_matrix[tpch-polars-df]",
        f"{MATRIX}::test_sqlite_ssb_fixed_seed_value_parity",
        f"{PARITY}::test_adapter_value_parity[duckdb]",
        f"{PARITY}::test_adapter_value_parity[datafusion]",
        f"{PARITY}::test_adapter_value_parity[clickhouse-local]",
    ) == required.REQUIRED_LOCAL_CASES
    required.check_inventory(required.REQUIRED_LOCAL_CASES)


def test_every_required_case_is_a_node_pytest_collects() -> None:

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            MATRIX,
            PARITY,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    required.check_collected(line.strip() for line in result.stdout.splitlines() if "::" in line)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda nodes: [node for node in nodes if "[tpch-duckdb]" not in node],
        lambda nodes: [node.replace("[tpch-polars-df]", "[tpch-polars]") for node in nodes],
        lambda nodes: [
            node.replace("::test_sqlite_ssb_fixed_seed_value_parity", "::test_sqlite_renamed") for node in nodes
        ],
    ],
    ids=["removed", "reparametrized", "renamed"],
)
def test_a_removed_renamed_or_reparametrized_case_is_rejected(mutation) -> None:
    required.check_collected(required.REQUIRED_LOCAL_CASES)
    with pytest.raises(required.RequiredCaseError, match="not collected"):
        required.check_collected(mutation(required.REQUIRED_LOCAL_CASES))


@pytest.mark.parametrize("compressed", [False, True], ids=["tbl", "tbl-zst"])
def test_duckdb_reference_loader_accepts_apostrophe_path(tmp_path: Path, compressed: bool) -> None:
    import zstandard

    from benchbox.core.ssb.schema import TABLES
    from tests.integration import test_local_platform_benchmark_matrix as matrix

    datagen_dir = tmp_path / "case's data" / "datagen"
    datagen_dir.mkdir(parents=True)
    for table, spec in TABLES.items():
        values = ("1" if column["type"] == "INTEGER" else "A" for column in spec["columns"])
        row = ("|".join(values) + "|\n").encode()
        suffix = ".tbl.zst" if compressed else ".tbl"
        if compressed:
            row = zstandard.ZstdCompressor().compress(row)
        (datagen_dir / f"{table}{suffix}").write_bytes(row)

    connection = matrix._load_duckdb_from_generated_files(datagen_dir)
    try:
        counts = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES}
        assert counts == dict.fromkeys(required.SSB_TABLE_NAMES, 1)
        assert connection.execute("SELECT lo_extendedprice, lo_discount FROM lineorder").fetchall() == [(1, 1)]
        assert connection.execute("SELECT c_name FROM customer").fetchall() == [("A",)]
    finally:
        connection.close()


def test_sqlite_case_rejects_checkout_owned_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.integration import test_local_platform_benchmark_matrix as matrix

    monkeypatch.setattr(matrix, "is_platform_available", lambda platform: True)
    checkout = Path(matrix.__file__).resolve().parents[2]
    with pytest.raises(AssertionError, match="outside the checkout"):
        matrix.test_sqlite_ssb_fixed_seed_value_parity(checkout)


def test_sqlite_case_pins_workload_and_owns_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.integration import test_local_platform_benchmark_matrix as matrix

    class CapturedCommand(Exception):
        pass

    captured: dict = {}

    def capture(args, **kwargs):
        captured.update(args=args, **kwargs)
        raise CapturedCommand

    monkeypatch.setattr(matrix, "is_platform_available", lambda platform: True)
    monkeypatch.setattr(matrix, "run_cli_command", capture)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "unrelated"))
    with pytest.raises(CapturedCommand):
        matrix.test_sqlite_ssb_fixed_seed_value_parity(tmp_path)
    args = captured["args"]
    for flag, value in {
        "--platform": "sqlite",
        "--benchmark": "ssb",
        "--scale": "0.01",
        "--phases": "generate,load,power",
        "--queries": "Q1.1,Q1.2,Q2.1",
        "--seed": "42",
        "--iterations": "3",
    }.items():
        assert args[args.index(flag) + 1] == value
    case_dir = tmp_path / "sqlite_ssb_value_parity"
    assert captured["cwd"] == case_dir
    assert captured["env"]["BENCHBOX_OUTPUT_DIR"] == str(case_dir / "benchmark_runs")
    assert not (case_dir / "benchmark_runs").exists()


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda nodes: nodes[:-1], id="missing"),
        pytest.param(lambda nodes: [*nodes, f"{MATRIX}::test_extra"], id="extra"),
        pytest.param(lambda nodes: [*nodes, nodes[0]], id="duplicate"),
        pytest.param(lambda nodes: [n.replace("tpch-duckdb", "tpch-sqlite") for n in nodes], id="substituted"),
        pytest.param(lambda nodes: [], id="empty"),
    ],
)
def test_inventory_rejects_non_conserving_sets(mutate) -> None:
    with pytest.raises(required.RequiredCaseError):
        required.check_inventory(mutate(list(required.REQUIRED_LOCAL_CASES)))


def _measurements(ids: list[str], status: str = "SUCCESS") -> list[dict]:
    return [{"id": query_id, "run_type": "measurement", "status": status} for query_id in ids]


def test_expected_multiset_is_three_iterations_of_ssb_queries() -> None:
    assert required.expected_measurement_multiset() == Counter({"1.1": 3, "1.2": 3, "2.1": 3})


def test_measurement_multiset_accepts_exact_and_ignores_warmup() -> None:
    queries = [{"id": "1.1", "run_type": "warmup", "status": "SUCCESS"}, *_measurements(["1.1", "1.2", "2.1"] * 3)]
    required.check_measurement_multiset(queries, required.expected_measurement_multiset())


@pytest.mark.parametrize(
    "ids",
    [
        pytest.param(["1.1", "1.2", "2.1"] * 2, id="missing-iteration"),
        pytest.param(["1.1", "1.2", "2.1"] * 3 + ["1.2"], id="extra-duplicate"),
        pytest.param(["1.1", "1.1", "1.2", "2.1", "1.2", "2.1", "1.1", "1.2", "1.2"], id="same-size-wrong-mix"),
        pytest.param(["1.1", "1.2", "2.2"] * 3, id="wrong-id"),
        pytest.param([], id="empty"),
    ],
)
def test_measurement_multiset_rejects_non_conserving_runs(ids: list[str]) -> None:
    with pytest.raises(required.RequiredCaseError):
        required.check_measurement_multiset(_measurements(ids), required.expected_measurement_multiset())


def test_measurement_multiset_rejects_failed_row_even_when_count_restored() -> None:
    queries = [*_measurements(["1.1", "1.2", "2.1"] * 3), *_measurements(["1.2"], status="FAILED")]
    with pytest.raises(required.RequiredCaseError, match="non-successful"):
        required.check_measurement_multiset(queries, required.expected_measurement_multiset())


def test_population_covers_all_ssb_tables() -> None:
    assert sorted(required.SSB_TABLE_NAMES) == sorted(["date", "supplier", "part", "customer", "lineorder"])
    required.check_tables_populated(dict.fromkeys(required.SSB_TABLE_NAMES, 5))


@pytest.mark.parametrize("table", ["date", "lineorder", "part"])
def test_population_rejects_empty_table(table: str) -> None:
    counts = dict.fromkeys(required.SSB_TABLE_NAMES, 5)
    counts[table] = 0
    with pytest.raises(required.RequiredCaseError, match=table):
        required.check_tables_populated(counts)


def test_population_rejects_missing_table() -> None:
    counts = dict.fromkeys(required.SSB_TABLE_NAMES, 5)
    del counts["supplier"]
    with pytest.raises(required.RequiredCaseError, match="supplier"):
        required.check_tables_populated(counts)


REFERENCE = [("A", "F", Decimal("37734107.00"), 56586554400.73), ("N", "O", Decimal("991417.00"), 1487504710.38)]


def test_rows_match_accepts_reordered_and_decimal_vs_float_within_tolerance() -> None:
    actual = [("N", "O", 991417.0, 1487504710.38), ("A", "F", 37734107.0, 56586554400.73 * (1 + 1e-12))]
    required.check_rows_match(REFERENCE, actual, "1")


def test_rows_match_rejects_same_cardinality_wrong_value() -> None:
    actual = [REFERENCE[0], ("N", "O", Decimal("991417.00"), 1487504710.38 * (1 + 1e-6))]
    with pytest.raises(required.RequiredCaseError, match="Q1"):
        required.check_rows_match(REFERENCE, actual, "1")


def test_rows_match_rejects_q6_boundary_exclusion_shape() -> None:

    with pytest.raises(required.RequiredCaseError, match="Q6"):
        required.check_rows_match([(1272913.9338,)], [(771253.5606,)], "6")


def test_rows_match_rejects_wrong_string_and_row_count() -> None:
    with pytest.raises(required.RequiredCaseError):
        required.check_rows_match(REFERENCE, [("A", "X", *REFERENCE[0][2:]), REFERENCE[1]], "1")
    with pytest.raises(required.RequiredCaseError):
        required.check_rows_match(REFERENCE, REFERENCE[:1], "1")


def test_rows_match_rejects_vacuous_empty_reference() -> None:
    with pytest.raises(required.RequiredCaseError, match="vacuous"):
        required.check_rows_match([], [], "14")


def test_tolerance_is_pinned() -> None:
    assert required.VALUE_TOLERANCE == 1e-10


TYPED = [("A", Decimal("532348211.65"), Fraction(1, 3), datetime.date(1995, 3, 15), 7)]


@pytest.mark.parametrize("quotient", [1 / 3, Decimal("0.333333"), Decimal("0.3333333333")])
def test_typed_rows_accept_exact_money_and_a_faithful_quotient(quotient) -> None:
    required.check_typed_rows(TYPED, [(*TYPED[0][:2], quotient, *TYPED[0][3:])], "1")


@pytest.mark.parametrize(
    ("column", "value"),
    [
        pytest.param(1, 532348211.65, id="money-as-float"),
        pytest.param(1, Decimal("532348211.66"), id="money-off-by-one-cent"),
        pytest.param(2, Decimal("0.33"), id="quotient-rounded-to-cents"),
        pytest.param(2, Decimal("0.333335"), id="quotient-wrong-last-digit"),
        pytest.param(2, 0.333333, id="quotient-rounded-float"),
        pytest.param(2, math.nan, id="quotient-nan"),
        pytest.param(3, "1995-03-15", id="date-as-text"),
        pytest.param(4, 7.0, id="count-as-float"),
    ],
)
def test_typed_rows_reject_a_wrong_type_or_value(column: int, value) -> None:
    actual = [(*TYPED[0][:2], 1 / 3, *TYPED[0][3:])]
    required.check_typed_rows(TYPED, actual, "1")
    wrong = [tuple(value if index == column else cell for index, cell in enumerate(actual[0]))]
    with pytest.raises(required.RequiredCaseError, match="Q1: row 0"):
        required.check_typed_rows(TYPED, wrong, "1")


def test_typed_rows_reject_reordered_missing_and_vacuous_results() -> None:
    rows = [(1,), (2,)]
    for actual in (rows[::-1], rows[:1]):
        with pytest.raises(required.RequiredCaseError):
            required.check_typed_rows(rows, actual, "1")
    with pytest.raises(required.RequiredCaseError, match="vacuous"):
        required.check_typed_rows([], [], "1")


CANDIDATES = [("a", 5), ("b", 4), ("c", 3), ("d", 3), ("e", 3), ("f", 1)]


def _check_top_4(rows) -> None:
    required.check_top_n(CANDIDATES, rows, lambda row: -row[1], 4, "3")


def test_top_n_accepts_any_choice_among_rows_tied_at_the_limit() -> None:
    _check_top_4([("a", 5), ("b", 4), ("c", 3), ("d", 3)])
    _check_top_4([("a", 5), ("b", 4), ("e", 3), ("c", 3)])


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([("b", 4), ("a", 5), ("c", 3), ("d", 3)], id="out-of-order"),
        pytest.param([("a", 5), ("c", 3), ("d", 3), ("e", 3)], id="missing-untied-row"),
        pytest.param([("a", 5), ("b", 4), ("c", 3), ("c", 3)], id="duplicated-tied-row"),
        pytest.param([("a", 5), ("b", 4), ("z", 3), ("c", 3)], id="invented-row"),
        pytest.param([("a", 5), ("b", 4), ("c", 3.0), ("d", 3)], id="wrong-type"),
        pytest.param([("a", 5), ("b", 4), ("c", 3)], id="short"),
    ],
)
def test_top_n_rejects_rows_the_query_cannot_return(rows) -> None:
    with pytest.raises(required.RequiredCaseError, match="Q3"):
        _check_top_4(rows)


def test_top_n_requires_a_limit_that_truncates() -> None:
    with pytest.raises(required.RequiredCaseError, match="does not truncate"):
        required.check_top_n(CANDIDATES, CANDIDATES, lambda row: -row[1], 6, "3")


def _parity_selection(tmp_path: Path, changed: str) -> str:
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["ci-paths"]["steps"]
    (command,) = [step["run"] for step in steps if step.get("id") == "coverage-select"]
    (tmp_path / ".ci-paths").mkdir()
    (tmp_path / ".ci-paths/changed.txt").write_text(f"{changed}\n", encoding="utf-8")
    (tmp_path / "coverage-nodeids.txt").write_text("tests/unit/test_base.py\n", encoding="utf-8")
    path_filter = command[command.index("if grep -qE") :]
    subprocess.run(["bash", "-euo", "pipefail", "-c", path_filter], cwd=tmp_path, check=True)
    return (tmp_path / "coverage-nodeids.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "path",
    [
        "benchbox/platforms/duckdb.py",
        "benchbox/platforms/datafusion.py",
        "benchbox/platforms/datafusion_tpch_rewrites.py",
        "benchbox/platforms/clickhouse_local.py",
        "benchbox/platforms/clickhouse/client.py",
        "benchbox/platforms/clickhouse/workload.py",
        "benchbox/platforms/base/adapter.py",
        "benchbox/platforms/base/arrow_result.py",
        "benchbox/platforms/base/connection_lifecycle.py",
        "benchbox/platforms/base/data_loading.py",
        "benchbox/platforms/base/duckdb_dialect.py",
        "benchbox/platforms/base/local_sources.py",
        "benchbox/platforms/base/result_capture.py",
        "benchbox/core/results/fetch_mode.py",
        "benchbox/utils/dialect_utils.py",
        "benchbox/utils/duckdb_extensions.py",
        "benchbox/utils/duckdb_lambda.py",
        "benchbox/utils/duckdb_paths.py",
    ],
)
def test_a_local_adapter_change_selects_the_value_parity_cases(tmp_path: Path, path: str) -> None:
    assert (ROOT / path).is_file()
    assert _parity_selection(tmp_path, path) == f"tests/unit/test_base.py\n{PARITY}\n"


@pytest.mark.parametrize("path", ["benchbox/platforms/snowflake.py", "tests/benchbox/platforms/duckdb.py"])
def test_an_unrelated_change_does_not_select_the_value_parity_cases(tmp_path: Path, path: str) -> None:
    assert _parity_selection(tmp_path, path) == "tests/unit/test_base.py\n"


def test_the_selected_value_parity_cases_run_in_the_medium_tier() -> None:
    source = (ROOT / PARITY).read_text(encoding="utf-8")
    assert re.search(r"^pytestmark = \[pytest\.mark\.integration, pytest\.mark\.medium\]$", source, re.MULTILINE)


def test_a_change_to_the_order_resolver_runs_the_gate():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    [pattern] = re.findall(r"grep -qE '([^']+)' \.ci-paths/changed\.txt; then sql_evidence=true", workflow)
    resolver = Path(inspect.getfile(gate._order_by_result_key)).relative_to(ROOT).as_posix()
    assert re.match(pattern, resolver)
