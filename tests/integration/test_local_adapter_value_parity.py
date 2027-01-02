from __future__ import annotations

import datetime
from collections import Counter, defaultdict
from collections.abc import Iterator
from decimal import Decimal
from fractions import Fraction
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from benchbox.core.run_service import decimal_refusal
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.tpch.schema import TABLES, DataType
from tests.required_local_cases import (
    ADAPTER_PARITY_PLATFORMS,
    RequiredCaseError,
    check_top_n,
    check_typed_rows,
    execute_materialized,
)
from tests.utilities.optional_engines import chdb_skip_reason

pytestmark = [pytest.mark.integration, pytest.mark.medium]

TIED_ORDER_COUNTS_SQL = (
    "SELECT o_custkey, COUNT(*) AS order_count FROM orders GROUP BY o_custkey ORDER BY order_count DESC LIMIT 12"
)
CELL_TYPES = {DataType.INTEGER: int, DataType.DECIMAL: Decimal, DataType.DATE: datetime.date.fromisoformat}
QUERY_REWRITES = {
    "duckdb": "benchbox.platforms.duckdb.duckdb_query_text",
    "datafusion": "benchbox.platforms.datafusion_tpch_rewrites.rewrite_datafusion_tpch_query",
    "clickhouse-local": "benchbox.platforms.clickhouse.workload.rewrite_query_for_clickhouse",
}


class Engine(NamedTuple):
    platform: str
    adapter: Any
    connection: Any
    queries: dict[str, str]

    def rows(self, query_id: str, sql: str | None = None) -> list[tuple[Any, ...]]:
        return execute_materialized(self.adapter, self.connection, sql or self.queries[query_id], query_id, "tpch")


@pytest.fixture(scope="module")
def tpch(tmp_path_factory: pytest.TempPathFactory) -> TPCHBenchmark:
    benchmark = TPCHBenchmark(
        scale_factor=0.01, output_dir=tmp_path_factory.mktemp("adapter_value_parity"), compress_data=False
    )
    benchmark.generate_data()
    return benchmark


@pytest.fixture(scope="module")
def tables(tpch: TPCHBenchmark) -> dict[str, list[dict[str, Any]]]:
    loaded = {}
    for table in TABLES:
        if table.name not in {"customer", "orders", "lineitem", "part"}:
            continue
        columns = [(column.name, CELL_TYPES.get(column.data_type, str)) for column in table.columns]
        lines = (Path(tpch.output_dir) / f"{table.name}.tbl").read_text(encoding="utf-8").splitlines()
        loaded[table.name] = [
            {name: parse(text) for (name, parse), text in zip(columns, line.split("|"), strict=False)} for line in lines
        ]
    return loaded


def _adapter(platform: str, directory: Path) -> Any:
    if platform == "duckdb":
        from benchbox.platforms.duckdb import DuckDBAdapter

        return DuckDBAdapter(database_path=":memory:")
    if platform == "datafusion":
        from benchbox.platforms.datafusion import DataFusionAdapter

        return DataFusionAdapter(working_dir=str(directory / "datafusion"))
    if (reason := chdb_skip_reason()) is not None:
        pytest.skip(reason)
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    return ClickHouseLocalAdapter(data_path=str(directory / "parity.chdb"))


@pytest.fixture(scope="module", params=ADAPTER_PARITY_PLATFORMS)
def engine(request, tpch: TPCHBenchmark, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    adapter = _adapter(request.param, tmp_path_factory.mktemp("adapter_value_parity_engine"))
    connection = adapter.create_connection()
    try:
        adapter.create_schema(tpch, connection)
        adapter.load_data(tpch, connection, Path(tpch.output_dir))
        yield Engine(request.param, adapter, connection, tpch.get_queries(dialect=adapter.get_target_dialect()))
    finally:
        adapter.close_connection(connection)


def _discounted(line: dict[str, Any]) -> Decimal:
    return line["l_extendedprice"] * (1 - line["l_discount"])


def _expected_q1(tables) -> list[tuple[Any, ...]]:
    groups = defaultdict(list)
    for line in tables["lineitem"]:
        if line["l_shipdate"] <= datetime.date(1998, 9, 2):
            groups[line["l_returnflag"], line["l_linestatus"]].append(line)
    rows = []
    for key, lines in sorted(groups.items()):
        quantity = sum(line["l_quantity"] for line in lines)
        price = sum(line["l_extendedprice"] for line in lines)
        averages = (quantity, price, sum(line["l_discount"] for line in lines))
        rows.append(
            (
                *key,
                quantity,
                price,
                sum(map(_discounted, lines)),
                sum(_discounted(line) * (1 + line["l_tax"]) for line in lines),
                *(Fraction(total) / len(lines) for total in averages),
                len(lines),
            )
        )
    return rows


def _untruncated_q3(tables) -> list[tuple[Any, ...]]:
    cutoff = datetime.date(1995, 3, 15)
    customers = {row["c_custkey"] for row in tables["customer"] if row["c_mktsegment"] == "BUILDING"}
    orders = {
        row["o_orderkey"]: row
        for row in tables["orders"]
        if row["o_custkey"] in customers and row["o_orderdate"] < cutoff
    }
    revenue: dict[int, Decimal] = defaultdict(Decimal)
    for line in tables["lineitem"]:
        if line["l_orderkey"] in orders and line["l_shipdate"] > cutoff:
            revenue[line["l_orderkey"]] += _discounted(line)
    return [(key, total, orders[key]["o_orderdate"], orders[key]["o_shippriority"]) for key, total in revenue.items()]


def _expected_q6(tables) -> list[tuple[Any, ...]]:
    return [
        (
            sum(
                line["l_extendedprice"] * line["l_discount"]
                for line in tables["lineitem"]
                if line["l_shipdate"].year == 1994
                and Decimal("0.05") <= line["l_discount"] <= Decimal("0.07")
                and line["l_quantity"] < 24
            ),
        )
    ]


def _expected_q14(tables) -> list[tuple[Any, ...]]:
    promoted = {row["p_partkey"] for row in tables["part"] if row["p_type"].startswith("PROMO")}
    lines = [line for line in tables["lineitem"] if (line["l_shipdate"].year, line["l_shipdate"].month) == (1995, 9)]
    promo = sum(_discounted(line) for line in lines if line["l_partkey"] in promoted)
    return [(100 * Fraction(promo) / Fraction(sum(map(_discounted, lines))),)]


def test_adapter_value_parity(engine: Engine, tables) -> None:
    assert decimal_refusal(engine.platform, "tpch") is None
    assert decimal_refusal("sqlite", "tpch")
    check_typed_rows(_expected_q1(tables), engine.rows("1"), "1")
    check_typed_rows(_expected_q6(tables), engine.rows("6"), "6")
    check_typed_rows(_expected_q14(tables), engine.rows("14"), "14")
    check_top_n(_untruncated_q3(tables), engine.rows("3"), lambda row: (-row[1], row[2]), 10, "3")

    counts = list(Counter(order["o_custkey"] for order in tables["orders"]).items())
    ranked = sorted((count for _, count in counts), reverse=True)
    assert ranked[0] > ranked[11] == ranked[12], "the data has no tie at the LIMIT boundary"
    check_top_n(counts, engine.rows("tied", TIED_ORDER_COUNTS_SQL), lambda row: -row[1], 12, "tied")


def test_parity_requires_the_materialized_callback(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "benchbox.platforms.base.result_capture.apply_materialized_result_validation", lambda *args: None
    )
    with pytest.raises(RequiredCaseError, match="callback did not run"):
        engine.rows("6")


def test_adapter_only_rewrite_fails_parity_until_removed(
    engine: Engine, tables, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = partial(check_typed_rows, _expected_q6(tables), query_id="6")
    rewritten: list[str] = []

    with monkeypatch.context() as fault:
        module, name = QUERY_REWRITES[engine.platform].rsplit(".", 1)
        original = getattr(import_module(module), name)

        def widen_quantity_bound(query, *args):
            sql = original(query, *args)
            rewritten.append(sql.replace("< 24", "<= 24"))
            assert rewritten[-1] != sql
            return rewritten[-1]

        fault.setattr(QUERY_REWRITES[engine.platform], widen_quantity_bound)
        with pytest.raises(RequiredCaseError, match="Q6: row 0"):
            check(actual_rows=engine.rows("6"))
    assert len(rewritten) == 1
    check(actual_rows=engine.rows("6"))
