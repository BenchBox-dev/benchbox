from __future__ import annotations

import random

import pandas as pd
import polars as pl
import pyarrow as pa
import pytest

from benchbox.core.dataframe.data_loader import DataFrameDataLoader
from benchbox.core.dataframe.float_arrays import parse_float_array_column
from benchbox.core.dataframe.query_resolution import registry_dataframe_queries
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.core.vector_search.dataframe_queries import VECTOR_SEARCH_DATAFRAME_QUERIES
from benchbox.core.vector_search.oracle import exact_neighbors
from benchbox.core.vector_search.workload import QUERIES
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WIDTH = 6
EXACT_IDS = [query_id for query_id, query in QUERIES.items() if not query.indexed]


def _corpus() -> list[tuple[int, list[float], str]]:
    rng = random.Random(7)
    rows = [
        (100 + index, [round(rng.uniform(-1, 1), 5) for _ in range(WIDTH)], f"category_{index % 5 + 1:02d}")
        for index in range(400)
    ]
    rows.append((9000, list(rows[3][1]), rows[3][2]))
    return rows


def _probes() -> dict[int, list[float]]:
    rng = random.Random(11)
    return {probe: [round(rng.uniform(-1, 1), 5) for _ in range(WIDTH)] for probe in (1, 2)}


def _vector_text(vector: list[float]) -> str:
    return "[" + ",".join(repr(value) for value in vector) + "]"


@pytest.fixture
def vector_benchmark(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "vectors.csv").write_text(
        "id|embedding|category|doc_id\n"
        + "".join(f"{key}|{_vector_text(vector)}|{category}|doc_{key}\n" for key, vector, category in _corpus()),
        encoding="utf-8",
    )
    (data / "vector_queries.csv").write_text(
        "query_id|query_vector\n" + "".join(f"{key}|{_vector_text(vector)}\n" for key, vector in _probes().items()),
        encoding="utf-8",
    )
    instance = VectorSearchBenchmark(scale_factor=0.01, output_dir=data, dimensions=WIDTH)
    instance.tables = {"vectors": data / "vectors.csv", "vector_queries": data / "vector_queries.csv"}
    return instance


def _load(adapter, platform, benchmark, tmp_path):
    loader = DataFrameDataLoader(platform=platform, cache_dir=tmp_path / "cache")
    prepared = loader.prepare_benchmark_data(benchmark, 0.01, data_dir=tmp_path / "data")
    ctx = adapter.create_context()
    names = {"vectors": ["id", "embedding", "category", "doc_id"], "vector_queries": ["query_id", "query_vector"]}
    for table, paths in prepared.items():
        adapter.load_table(
            ctx, table, paths if isinstance(paths, list) else [paths], column_names=names[table], benchmark=benchmark
        )
    return ctx


@pytest.fixture
def pandas_ctx(vector_benchmark, tmp_path):
    return _load(PandasDataFrameAdapter(working_dir=tmp_path), "pandas", vector_benchmark, tmp_path)


@pytest.fixture
def polars_ctx(vector_benchmark, tmp_path):
    return _load(PolarsDataFrameAdapter(), "polars", vector_benchmark, tmp_path)


def _rows(frame, adapter=None):
    if isinstance(frame, pl.LazyFrame):
        frame = frame.collect()
    if isinstance(frame, pl.DataFrame):
        return [tuple(row) for row in frame.rows()]
    return [tuple(row) for row in frame.itertuples(index=False, name=None)]


def _verify(query_id, rows):
    query = QUERIES[query_id]
    probe = _probes()[query.probe_id]
    exact_neighbors(query, _corpus(), probe).verify(rows)
    assert len(rows) == query.k


def test_registry_exposes_exactly_the_non_indexed_workload_queries():
    assert registry_dataframe_queries("vector_search") == VECTOR_SEARCH_DATAFRAME_QUERIES.get_all_queries()
    assert VECTOR_SEARCH_DATAFRAME_QUERIES.get_query_ids() == sorted(EXACT_IDS)
    assert "Q5" not in VECTOR_SEARCH_DATAFRAME_QUERIES


@pytest.mark.parametrize("query_id", EXACT_IDS)
def test_pandas_results_match_the_exact_oracle(pandas_ctx, query_id):
    query = VECTOR_SEARCH_DATAFRAME_QUERIES.get_or_raise(query_id)
    _verify(query_id, _rows(query.execute(pandas_ctx, "pandas")))


@pytest.mark.parametrize("query_id", EXACT_IDS)
def test_polars_results_match_the_exact_oracle(polars_ctx, query_id):
    query = VECTOR_SEARCH_DATAFRAME_QUERIES.get_or_raise(query_id)
    _verify(query_id, _rows(query.execute(polars_ctx, "expression")))


def test_loaded_columns_keep_ids_categories_width_and_probes(pandas_ctx, polars_ctx):
    pandas_vectors = pandas_ctx.get_native_table("vectors")
    assert str(pandas_vectors["id"].dtype) == "int64[pyarrow]"
    assert list(pandas_vectors["id"].head(2)) == [100, 101]
    assert pandas_vectors["category"].astype(str).iloc[0] == "category_01"
    assert len(pandas_vectors) == len(_corpus())
    schema = polars_ctx.get_native_table("vectors").collect_schema()
    assert schema["embedding"] == pl.List(pl.Float32)
    probes = polars_ctx.get_native_table("vector_queries").collect()
    assert probes["query_id"].to_list() == [1, 2]
    assert [round(value, 5) for value in probes["query_vector"][1].to_list()] == pytest.approx(_probes()[2], abs=1e-6)


def test_adapters_time_materialized_results(pandas_ctx, polars_ctx, tmp_path):
    query = VECTOR_SEARCH_DATAFRAME_QUERIES.get_or_raise("Q4")
    for adapter, ctx in (
        (PandasDataFrameAdapter(working_dir=tmp_path), pandas_ctx),
        (PolarsDataFrameAdapter(), polars_ctx),
    ):
        result = adapter.execute_query(ctx, query)
        assert result["status"] == "SUCCESS"
        assert result["rows_returned"] == QUERIES["Q4"].k


@pytest.mark.parametrize("platform", ["Dask", "cuDF", "DataFusion", "LakeSail"])
def test_unverified_platforms_fail_explicitly(platform):
    class Context:
        pass

    ctx = Context()
    ctx.platform = platform
    query = VECTOR_SEARCH_DATAFRAME_QUERIES.get_or_raise("Q1")
    for family in ("pandas", "expression"):
        with pytest.raises(RuntimeError, match="verified only on pandas, polars, pyspark"):
            query.execute(ctx, family)


def test_untyped_embeddings_are_rejected_not_parsed_at_query_time():
    class Context:
        platform = "Pandas"

        def get_native_table(self, name):
            return pd.DataFrame(
                {"id": [1], "embedding": ["[1,2]"], "category": ["a"], "query_id": [1], "query_vector": ["[1,2]"]}
            )

    with pytest.raises(TypeError, match="typed Parquet"):
        VECTOR_SEARCH_DATAFRAME_QUERIES.get_or_raise("Q1").execute(Context(), "pandas")


def test_float_array_parser_is_strict():
    parsed, width = parse_float_array_column(pa.chunked_array([["[1,2.5]"], ["[3,4]"]]))
    assert width == 2 and parsed.to_pylist() == [[1.0, 2.5], [3.0, 4.0]]
    with pytest.raises(ValueError, match="unequal widths"):
        parse_float_array_column(pa.array(["[1,2]", "[3]"]))
    with pytest.raises(ValueError, match="NULL"):
        parse_float_array_column(pa.array(["[1]", None]))
    with pytest.raises(pa.ArrowInvalid):
        parse_float_array_column(pa.array(["[1,x]"]))


def test_conversion_failure_never_falls_back_to_untyped_source(vector_benchmark, tmp_path):
    (tmp_path / "data" / "vectors.csv").write_text(
        "id|embedding|category|doc_id\n1|[1,2]|category_01|doc_1\n2|[1]|category_01|doc_2\n", encoding="utf-8"
    )
    loader = DataFrameDataLoader(platform="pandas", cache_dir=tmp_path / "cache")
    with pytest.raises(RuntimeError, match="Failed to convert table vectors"):
        loader.prepare_benchmark_data(vector_benchmark, 0.01, data_dir=tmp_path / "data")
