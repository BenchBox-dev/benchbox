from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pytest

from benchbox.core.tpcdi.dataframe.common import Warehouse, conform, empty_table
from benchbox.core.tpcdi.dataframe.family import staging, steps
from benchbox.core.tpcdi.dataframe.family.runner import FAMILY_TRANSFORMS, FamilyRun
from benchbox.core.tpcdi.etl import historical as sql_historical, incremental as sql_incremental
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME, load_batch
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from tests.unit.core.tpcdi import family_slice_fixtures as fixtures

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("polars")
pytest.importorskip("datafusion")
pytest.importorskip("dask")

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

ENGINES = ["polars", "datafusion", "pandas", "dask"]
SPREAD_PARTITIONS = 16
SLICE_TABLES = ("DimAccount", "FactMarketHistory")
SLICE_NAMES = ("dim_account", "fact_market_history")
INCREMENTAL_INGEST = {step.name: step for step in sql_incremental.INCREMENTAL_INGEST_STEPS}


@pytest.fixture(autouse=True)
def only_account_and_market_steps(monkeypatch):
    transforms = FAMILY_TRANSFORMS["expression"]
    selected = replace(
        transforms,
        historical=tuple(step for step in transforms.historical if step.table in SLICE_TABLES),
        incremental=tuple(step for step in transforms.incremental if step.table in SLICE_TABLES),
    )
    for family in ("expression", "pandas"):
        monkeypatch.setitem(FAMILY_TRANSFORMS, family, selected)


def adapter_context(engine: str):
    if engine == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        return PolarsDataFrameAdapter().create_context()
    if engine == "pandas":
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

        return PandasDataFrameAdapter().create_etl_context()
    if engine == "dask":
        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        return DaskDataFrameAdapter(execution_engine="threaded").create_etl_context(partitions=SPREAD_PARTITIONS)
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    return DataFusionDataFrameAdapter().create_context()


def seed(connection, name: str, table: pa.Table) -> None:
    cursor = connection.cursor()
    cursor.register("seed_rows", table)
    cursor.execute(f"DELETE FROM {name}")
    cursor.execute(f"INSERT INTO {name} SELECT * FROM seed_rows")
    cursor.unregister("seed_rows")


def snapshot(connection, name: str) -> pa.Table:
    return conform(connection.cursor().sql(f"SELECT * FROM {name}").to_arrow_table(), name)


def canonical_run(root: Path) -> tuple[dict[int, dict[str, pa.Table]], list[tuple]]:
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    for name, table in fixtures.prerequisite_tables().items():
        seed(connection, name, table)
    seed(connection, "DimCustomer", fixtures.customers_after(1))
    management = staging.read_customer_mgmt(root / "Batch1" / "CustomerMgmt.xml")
    connection.register("management_text", management)
    connection.execute(
        "CREATE TABLE CustomerMgmtRaw AS SELECT CAST(customerid AS BIGINT) AS customerid, "
        "CAST(accountid AS BIGINT) AS accountid, CAST(brokerid AS BIGINT) AS brokerid, accountdesc, "
        "CAST(taxstatus AS SMALLINT) AS taxstatus, actiontype, CAST(update_ts AS TIMESTAMP) AS update_ts "
        "FROM management_text"
    )
    load_batch(
        connection,
        root,
        1,
        steps=[STEPS_BY_NAME["batch_date"], STEPS_BY_NAME["daily_market"]],
        allow_third_party_extensions=False,
    )
    steps = [step for step in sql_historical.HISTORICAL_STEPS if step.name in SLICE_NAMES]
    sql_historical.load_historical(connection, steps=steps)
    phases = {1: {name: snapshot(connection, name) for name in SLICE_TABLES}}
    for batch in (2, 3):
        seed(connection, "DimCustomer", fixtures.customers_after(batch))
        load_batch(
            connection,
            root,
            batch,
            steps=[INCREMENTAL_INGEST[name] for name in ("batch_date", "account", "daily_market")],
            allow_third_party_extensions=False,
        )
        steps = [step for step in sql_incremental.INCREMENTAL_STEPS if step.name in SLICE_NAMES]
        sql_incremental.load_incremental(connection, batch, steps=steps)
        phases[batch] = {name: snapshot(connection, name) for name in SLICE_TABLES}
    alerts = (
        connection.cursor()
        .execute(
            "SELECT BatchID, MessageSource, MessageText, MessageType, MessageData FROM DImessages "
            "WHERE MessageSource = 'FactMarketHistory' AND MessageType = 'Alert'"
        )
        .fetchall()
    )
    return phases, sorted(alerts)


def family_warehouse() -> tuple[Warehouse, list, list]:
    commits: list = []
    emitted: list = []
    warehouse = Warehouse(sink=emitted.append, tables={name: empty_table(name) for name in SLICE_TABLES})
    warehouse.tables.update(fixtures.prerequisite_tables())
    warehouse.tables["DimCustomer"] = fixtures.customers_after(1)
    return warehouse, commits, emitted


def family_run(engine: str, root: Path) -> tuple[dict[int, dict[str, pa.Table]], list, list]:
    warehouse, commits, emitted = family_warehouse()
    run = FamilyRun(adapter_context(engine), warehouse, root, lambda tables, pending: commits.append(dict(pending)))
    phases: dict[int, dict[str, pa.Table]] = {}
    run.historical()
    phases[1] = {name: warehouse.tables[name] for name in SLICE_TABLES}
    for batch in (2, 3):
        warehouse.tables["DimCustomer"] = fixtures.customers_after(batch)
        run.incremental(batch)
        phases[batch] = {name: warehouse.tables[name] for name in SLICE_TABLES}
    return phases, commits, emitted


def ordered(table: pa.Table) -> pa.Table:
    return table.sort_by([(name, "ascending") for name in table.column_names])


@pytest.fixture(scope="module")
def staged(tmp_path_factory) -> Path:
    return fixtures.write_staging(tmp_path_factory.mktemp("staging"))


def test_finwire_sequence_spans_sorted_files_without_reordering_records(tmp_path):
    (tmp_path / "FINWIRE2005Q1").write_text("20050102-111213CMPfirst\n20050101-101112SECsecond\n", encoding="utf-8")
    (tmp_path / "FINWIRE2005Q2").write_text("20050401-091011FINthird\n", encoding="utf-8")

    records = staging.read_finwire(tmp_path)

    assert records.to_pydict() == {
        "rectype": ["CMP", "SEC", "FIN"],
        "recdate": [date(2005, 1, 2), date(2005, 1, 1), date(2005, 4, 1)],
        "value": ["first", "second", "third"],
        "rects": [datetime(2005, 1, 2, 11, 12, 13), datetime(2005, 1, 1, 10, 11, 12), datetime(2005, 4, 1, 9, 10, 11)],
        "_seq": [0, 1, 2],
    }


@pytest.fixture(scope="module")
def expected(staged) -> tuple[dict[int, dict[str, pa.Table]], list[tuple]]:
    return canonical_run(staged)


@pytest.mark.parametrize("engine", ENGINES)
def test_the_family_slice_equals_the_canonical_sql_for_every_phase(engine, staged, expected):
    produced, _, emitted = family_run(engine, staged)
    phases, alerts = expected
    for batch in (1, 2, 3):
        for name in SLICE_TABLES:
            assert ordered(produced[batch][name]).equals(ordered(phases[batch][name])), (engine, batch, name)
    assert alerts
    emitted_alerts = sorted(
        (row["BatchID"], row["MessageSource"], row["MessageText"], row["MessageType"], row["MessageData"])
        for table in emitted
        for row in table.to_pylist()
    )
    assert emitted_alerts == alerts


def test_the_historical_commit_overwrites_nothing_and_the_incremental_commit_replaces_then_appends(staged):
    _, commits, _ = family_run("polars", staged)
    historical, first, second = commits
    assert {name: table.num_rows for name, table in historical.items() if table is not None} == {
        "DimAccount": 8,
        "FactMarketHistory": 11,
    }
    assert first["DimAccount"] is None
    assert second["DimAccount"] is None
    assert first["FactMarketHistory"].num_rows == 3
    assert second["FactMarketHistory"].num_rows == 2


@pytest.mark.parametrize("engine", ENGINES)
def test_the_run_leaves_the_shared_context_without_any_table(engine, staged):
    ctx = adapter_context(engine)
    warehouse, _, _ = family_warehouse()
    FamilyRun(ctx, warehouse, staged, lambda tables, pending: None).historical()
    assert ctx.list_tables() == []


def test_a_family_without_a_transform_set_is_refused():
    with pytest.raises(ValueError, match="cudf family"):
        FamilyRun(SimpleNamespace(family="cudf"), Warehouse(sink=lambda messages: None), Path("."), lambda *_: None)


@pytest.mark.parametrize("engine", ENGINES)
def test_a_failing_step_publishes_nothing(engine, staged):
    warehouse, commits, emitted = family_warehouse()
    before = dict(warehouse.tables)
    run = FamilyRun(adapter_context(engine), warehouse, staged, lambda tables, pending: commits.append(pending))

    def explode(ctx, inputs):
        raise RuntimeError("boom")

    failing = replace(run.transforms.historical[1], run=explode)
    run.transforms = replace(run.transforms, historical=(run.transforms.historical[0], failing))
    with pytest.raises(RuntimeError, match="boom"):
        run.historical()
    assert commits == []
    assert emitted == []
    assert warehouse.tables == before
    assert warehouse.pending == {}
    assert warehouse.batch_dates.num_rows == 0


@pytest.mark.parametrize("engine", ENGINES)
def test_duplicate_timestamps_keep_the_later_file_row(engine, tmp_path):
    management = (
        fixtures.XML_HEAD
        + "".join(
            [
                fixtures.action("NEW", "2010-01-01T10:00:00", 1, 11, brokerid=7, accountdesc="first", taxstatus=1),
                fixtures.action("UPDACCT", "2012-02-29T09:00:00", 1, 11, accountdesc="tie one"),
                fixtures.action("UPDACCT", "2012-02-29T09:00:00", 1, 11, accountdesc="tie two"),
            ]
        )
        + fixtures.XML_TAIL
    )
    root = fixtures.write_staging(tmp_path, management=management)
    warehouse, _, _ = family_warehouse()
    FamilyRun(adapter_context(engine), warehouse, root, lambda tables, pending: None).historical()
    accounts = warehouse.tables["DimAccount"].sort_by("EffectiveDate").to_pylist()
    assert [(row["AccountDesc"], row["EndDate"].isoformat()) for row in accounts] == [
        ("first", "2012-02-29"),
        ("tie two", "9999-12-31"),
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_empty_incremental_files_leave_typed_tables_unchanged(engine, tmp_path):
    root = fixtures.write_staging(tmp_path, accounts={2: "", 3: ""}, increments={2: [], 3: []})
    warehouse, commits, _ = family_warehouse()
    run = FamilyRun(adapter_context(engine), warehouse, root, lambda tables, pending: commits.append(pending))
    run.historical()
    settled = {name: warehouse.tables[name] for name in SLICE_TABLES}
    results = run.incremental(2)
    assert {result.step.name: result.rows for result in results} == {
        "batch_date": 1,
        "account": 0,
        "daily_market": 0,
        "dim_account": 0,
        "fact_market_history": 0,
        "delta_commit": 0,
    }
    for name in SLICE_TABLES:
        assert ordered(warehouse.tables[name]).equals(ordered(settled[name]))
        assert warehouse.tables[name].schema.equals(settled[name].schema)
    assert commits[-1]["FactMarketHistory"].num_rows == 0
    assert commits[-1]["FactMarketHistory"].schema.equals(settled["FactMarketHistory"].schema)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [
        (125, 100, 1),
        (-125, 100, -1),
        (125, -100, -1),
        (-125, -100, 1),
        (150, 100, 2),
        (-150, 100, -2),
        (149, 100, 1),
        (0, 5, 0),
    ],
)
def test_the_signed_ratio_rounds_half_away_from_zero(engine, numerator, denominator, expected):
    ctx = adapter_context(engine)
    scaled = steps.half_away_quotient(ctx, ctx.col("n") * 10, ctx.col("d") * 10)
    table = pa.table({"n": [numerator], "d": [denominator]})
    assert ctx.to_arrow(ctx.from_arrow(table).select(scaled.alias("q")))["q"].to_pylist() == [expected]


def test_the_dask_run_joins_and_windows_account_keys_that_span_partitions(staged, expected):
    ctx = adapter_context("dask")
    registered = list(
        staging.register_batch(
            ctx, staged / "Batch1", steps.HISTORICAL_BATCH, list(STEPS_BY_NAME.values()), {staging.CUSTOMER_MGMT}
        )
    )
    management = ctx.get_table(staging.CUSTOMER_MGMT)
    spanning = (
        management.native.map_partitions(
            lambda part: part[["accountid"]].drop_duplicates(), meta=management.native._meta[["accountid"]]
        )
        .compute()["accountid"]
        .value_counts()
    )
    assert registered and (spanning > 1).any()
    produced, _, _ = family_run("dask", staged)
    for batch in (1, 2, 3):
        for name in SLICE_TABLES:
            assert ordered(produced[batch][name]).equals(ordered(expected[0][batch][name]))
