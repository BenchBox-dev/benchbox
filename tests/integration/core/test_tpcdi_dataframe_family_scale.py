from __future__ import annotations

import copy
import json
from importlib.util import find_spec
from pathlib import Path

import pytest
from click.testing import CliRunner

duckdb = pytest.importorskip("duckdb")
pa = pytest.importorskip("pyarrow")
pytest.importorskip("polars")
pytest.importorskip("datafusion")
pytest.importorskip("dask")

from benchbox.cli.app import cli
from benchbox.core.results import corpus_rule
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.dataframe.common import Warehouse, conform, empty_table
from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.core.tpcdi.phases import run_historical_load, run_incremental_update, run_initialization
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence
from tests.utilities.lakesail_server import require_lakesail_server
from tests.utilities.optional_engines import require_pyspark

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
    pytest.mark.tpcdi,
    pytest.mark.usefixtures("local_spark_gateway", "spark_runtime_environment"),
]

BATCHES = (1, 2, 3)


def snapshot(connection, names: tuple[str, ...]) -> dict[str, pa.Table]:
    return {name: conform(connection.cursor().sql(f"SELECT * FROM {name}").to_arrow_table(), name) for name in names}


def ordered(table: pa.Table) -> pa.Table:
    return table.sort_by([(name, "ascending") for name in table.column_names])


@pytest.fixture(scope="module")
def staging_dir(tmp_path_factory) -> Path:
    output = tmp_path_factory.mktemp("tpcdi_sf001")
    return Path(TPCDIBenchmark(scale_factor=0.01, output_dir=output).generate_source_data().output_dir)


@pytest.fixture(scope="module")
def canonical(staging_dir) -> tuple[dict[int, dict[str, pa.Table]], list[tuple]]:
    connection = duckdb.connect()
    run_initialization(connection)
    run_historical_load(connection, staging_dir)
    phases = {1: snapshot(connection, DELTA_TABLES)}
    for batch in BATCHES[1:]:
        run_incremental_update(connection, staging_dir, batch)
        phases[batch] = snapshot(connection, DELTA_TABLES)
    alerts = sorted(
        connection.cursor()
        .execute(
            "SELECT BatchID, MessageSource, MessageText, MessageType, MessageData FROM DImessages "
            "WHERE MessageType = 'Alert' OR (MessageSource = 'Prospect' AND MessageType = 'Status')"
        )
        .fetchall()
    )
    connection.close()
    return phases, alerts


def adapter_context(engine: str):
    if engine == "lakesail":
        require_lakesail_server()
        from benchbox.platforms.dataframe.lakesail_df import LakeSailDataFrameAdapter

        return LakeSailDataFrameAdapter().create_context()
    if engine == "pyspark":
        require_pyspark()
        from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

        return PySparkDataFrameAdapter().create_context()
    if engine == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        return PolarsDataFrameAdapter().create_context()
    if engine == "pandas":
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

        return PandasDataFrameAdapter().create_etl_context()
    if engine == "dask":
        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        return DaskDataFrameAdapter().create_etl_context()
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    return DataFusionDataFrameAdapter().create_context()


@pytest.fixture
def datafusion_sql_calls(monkeypatch) -> list[str]:
    from datafusion import DataFrame, SessionContext

    calls: list[str] = []

    def refuse(owner: type, name: str) -> None:
        def refused(*args, **kwargs):
            calls.append(f"{owner.__name__}.{name}")
            raise AssertionError(f"DataFusion DataFrame mode ran SQL through {owner.__name__}.{name}")

        monkeypatch.setattr(owner, name, refused)

    for owner, names in (
        (SessionContext, ("sql", "sql_with_options", "parse_sql_expr")),
        (DataFrame, ("parse_sql_expr", "select_exprs")),
    ):
        for name in names:
            refuse(owner, name)
    return calls


@pytest.fixture
def spark_sql_calls(monkeypatch) -> list[str]:
    pytest.importorskip("pyspark")
    from pyspark.sql import SparkSession, functions
    from pyspark.sql.classic.dataframe import DataFrame

    sessions: list[type] = [SparkSession]
    modules = [functions]
    frames: list[type] = [DataFrame]
    if find_spec("grpc") is not None:
        from pyspark.sql.connect.dataframe import DataFrame as ConnectDataFrame
        from pyspark.sql.connect.functions import builtin as connect_functions
        from pyspark.sql.connect.session import SparkSession as ConnectSession

        sessions.append(ConnectSession)
        modules.append(connect_functions)
        frames.append(ConnectDataFrame)

    calls: list[str] = []

    def refuse(owner: object, name: str, *, only_text: bool = False) -> None:
        original = getattr(owner, name)

        def refused(*args, **kwargs):
            if only_text and not isinstance(args[1], str):
                return original(*args, **kwargs)
            calls.append(name)
            raise AssertionError(f"PySpark DataFrame mode ran SQL through {name}")

        monkeypatch.setattr(owner, name, refused)

    for session in sessions:
        refuse(session, "sql")
    for module in modules:
        refuse(module, "expr")
    for frame in frames:
        refuse(frame, "selectExpr")
        for name in ("filter", "where"):
            refuse(frame, name, only_text=True)
    return calls


@pytest.fixture
def this_tree_accepted(monkeypatch) -> None:
    rule = copy.deepcopy(corpus_rule.load_data())
    accepted = rule["tpcdi_etl"]["accepted_sql_sha256"]
    for platform in ("datafusion", "pandas", "dask", "pyspark", "lakesail"):
        digest = _etl_evidence(profile_for(platform, "dataframe"))["sql_sha256"]
        accepted.setdefault(f"{platform}:dataframe", []).append(digest)
    monkeypatch.setattr(corpus_rule, "load_data", lambda *_: rule)


def assert_the_dataframe_benchmark_passes(platform: str, engine: str, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))

    result = CliRunner().invoke(
        cli,
        [
            *("run", "--platform", platform, "--benchmark", "tpcdi", "--scale", "0.01"),
            *("--phases", "generate,load,power", "--non-interactive"),
        ],
    )

    assert result.exit_code == 0, result.output
    (path,) = [path for path in tmp_path.rglob("tpcdi_*.json") if not path.name.endswith(".manifest.json")]
    data = json.loads(path.read_bytes())
    assert data["summary"]["validation"] == "passed"
    assert data["config"]["money_type"] == "decimal"
    assert data["benchmark"]["tpcdi"]["etl"]["platform"] == engine
    assert corpus_rule.tpcdi_execution_mode(data) == "dataframe"
    assert corpus_rule.tpcdi_evidence_problems(data) == ()


@pytest.fixture
def case_only_column_pairs(monkeypatch) -> set[tuple[str, ...]]:
    from benchbox.platforms.dataframe.unified_frame import UnifiedLazyFrame

    found: set[tuple[str, ...]] = set()

    def record(columns: list[str]) -> None:
        spellings: dict[str, set[str]] = {}
        for column in columns:
            spellings.setdefault(column.lower(), set()).add(column)
        found.update(tuple(sorted(names)) for names in spellings.values() if len(names) > 1)

    build, join = UnifiedLazyFrame.__init__, UnifiedLazyFrame.join

    def checked_build(self, df, adapter):
        build(self, df, adapter)
        record(self.columns)

    def checked_join(self, other, *args, **kwargs):
        record([*self.columns, *other.columns])
        return join(self, other, *args, **kwargs)

    monkeypatch.setattr(UnifiedLazyFrame, "__init__", checked_build)
    monkeypatch.setattr(UnifiedLazyFrame, "join", checked_join)
    return found


@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask", "pyspark", "lakesail"])
def test_the_expression_family_equals_the_canonical_sql_at_scale_factor_001(
    engine, staging_dir, canonical, case_only_column_pairs, request
):
    phases, alerts = canonical
    emitted: list[pa.Table] = []
    warehouse = Warehouse(sink=emitted.append, tables={name: empty_table(name) for name in DELTA_TABLES})
    context = adapter_context(engine)
    if engine == "dask":
        request.addfinalizer(context.adapter.close)
    run = FamilyRun(context, warehouse, staging_dir, lambda tables, pending: None)
    for batch in BATCHES:
        run.historical() if batch == 1 else run.incremental(batch)
        for name in DELTA_TABLES:
            expected = phases[batch][name]
            assert ordered(warehouse.tables[name]).equals(ordered(expected)), (engine, batch, name)
    assert case_only_column_pairs == set()
    produced = sorted(
        (row["BatchID"], row["MessageSource"], row["MessageText"], row["MessageType"], row["MessageData"])
        for table in emitted
        for row in table.to_pylist()
    )
    assert produced == alerts


def test_the_datafusion_dataframe_benchmark_passes_without_any_sql(
    tmp_path, monkeypatch, datafusion_sql_calls, this_tree_accepted
):
    from datafusion import SessionContext

    with pytest.raises(AssertionError, match="ran SQL"):
        SessionContext().from_pydict({"a": [1]}).filter("a > 0")
    datafusion_sql_calls.clear()

    assert_the_dataframe_benchmark_passes("datafusion-df", "datafusion", tmp_path, monkeypatch)
    assert datafusion_sql_calls == []


def test_the_pandas_dataframe_benchmark_passes_without_sql_or_another_engine(tmp_path, monkeypatch, this_tree_accepted):
    import pandas as pd

    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    calls: list[str] = []

    def refuse(owner: object, name: str) -> None:
        def refused(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"pandas DataFrame mode called {name}")

        monkeypatch.setattr(owner, name, refused)

    for name in ("read_sql", "read_sql_query", "read_sql_table"):
        refuse(pd, name)
    for adapter in (PolarsDataFrameAdapter, DataFusionDataFrameAdapter):
        refuse(adapter, "create_context")

    assert_the_dataframe_benchmark_passes("pandas-df", "pandas", tmp_path, monkeypatch)
    assert calls == []


def test_the_pyspark_dataframe_benchmark_passes_without_any_sql(
    tmp_path, monkeypatch, spark_sql_calls, this_tree_accepted
):
    require_pyspark()
    from pyspark.sql import functions

    with pytest.raises(AssertionError, match="ran SQL"):
        functions.expr("1")
    spark_sql_calls.clear()

    assert_the_dataframe_benchmark_passes("pyspark-df", "pyspark", tmp_path, monkeypatch)
    assert spark_sql_calls == []


def test_the_lakesail_dataframe_benchmark_passes_without_any_sql(
    tmp_path, monkeypatch, spark_sql_calls, this_tree_accepted
):
    require_lakesail_server()

    assert_the_dataframe_benchmark_passes("lakesail-df", "lakesail", tmp_path, monkeypatch)
    assert spark_sql_calls == []


def test_the_dask_dataframe_benchmark_passes_without_sql_or_another_engine(tmp_path, monkeypatch, this_tree_accepted):
    import dask.dataframe as dd
    import pandas as pd

    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    calls: list[str] = []

    def refuse(owner: object, name: str) -> None:
        def refused(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"Dask DataFrame mode called {name}")

        monkeypatch.setattr(owner, name, refused)

    for name in ("read_sql", "read_sql_query", "read_sql_table"):
        refuse(pd, name)
    for name in ("read_sql", "read_sql_query", "read_sql_table"):
        refuse(dd, name)
    for adapter in (PolarsDataFrameAdapter, DataFusionDataFrameAdapter):
        refuse(adapter, "create_context")
    refuse(PandasDataFrameAdapter, "create_etl_context")

    assert_the_dataframe_benchmark_passes("dask-df", "dask", tmp_path, monkeypatch)
    assert calls == []
