from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.medium,
]

SCALE_FACTOR = 0.01


@pytest.fixture(scope="module")
def library_obt(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark

    benchmark = TPCDSOBTBenchmark(scale_factor=SCALE_FACTOR, output_dir=tmp_path_factory.mktemp("obt_native"))
    return benchmark.generate_data()


def _obt_files(result: dict[str, Any]) -> list[str]:
    return [Path(path).as_posix() for path in result["output_files"]]


def test_every_sql_query_executes_on_the_library_obt(library_obt: dict[str, Any]) -> None:
    duckdb = pytest.importorskip("duckdb")

    from benchbox.core.tpcds_obt.queries import TPCDSOBTQueryManager
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME

    files = ", ".join(f"'{path}'" for path in _obt_files(library_obt))
    conn = duckdb.connect(":memory:")
    try:
        conn.execute(f"CREATE VIEW {OBT_TABLE_NAME} AS SELECT * FROM read_parquet([{files}])")
        execution_errors: dict[str, str] = {}
        for query_id, sql in TPCDSOBTQueryManager().get_queries().items():
            try:
                conn.execute(sql).fetchall()
            except Exception as error:
                execution_errors[query_id] = str(error)
    finally:
        conn.close()

    assert not execution_errors, f"Queries failed to execute: {execution_errors}"


def test_dataframe_queries_agree_on_the_library_obt(library_obt: dict[str, Any]) -> None:
    pd = pytest.importorskip("pandas")
    pl = pytest.importorskip("polars")
    pytest.importorskip("pyarrow")

    from benchbox.core.tpcds_obt.dataframe_queries import get_dataframe_queries, get_load_columns
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    columns = get_load_columns()
    frame = pd.concat([pd.read_parquet(path, columns=columns) for path in _obt_files(library_obt)], ignore_index=True)
    assert len(frame) > 0

    class _PandasContext:
        def get_table(self, name: str) -> Any:
            assert name == OBT_TABLE_NAME
            return frame

    ctx = PolarsDataFrameAdapter().create_context()
    ctx.register_table(OBT_TABLE_NAME, pl.from_pandas(frame).lazy())

    def normalized(result: Any) -> Any:
        if hasattr(result, "collect"):
            result = result.collect()
        if isinstance(result, pl.DataFrame):
            result = result.to_pandas()
        for column in result.columns:
            if result[column].map(lambda value: isinstance(value, Decimal)).any():
                result[column] = result[column].astype(float)
        return result.sort_values(by=list(result.columns)).reset_index(drop=True)

    queries = get_dataframe_queries()
    assert queries
    for query in queries:
        expression = normalized(query.expression_impl(ctx))
        native = normalized(query.pandas_impl(_PandasContext()))
        assert expression.columns.tolist() == native.columns.tolist(), query.query_id
        assert len(expression) > 0, query.query_id
        pd.testing.assert_frame_equal(expression, native, check_dtype=False, rtol=1e-6)
