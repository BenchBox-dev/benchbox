from __future__ import annotations

import math
from typing import Any

from benchbox.core.dataframe.context import DataFrameContext
from benchbox.core.dataframe.query import DataFrameQuery, QueryCategory, QueryRegistry
from benchbox.core.vector_search.workload import QUERIES, VectorQuery

VERIFIED_PLATFORMS = ("pandas", "polars", "pyspark")

_SCORE_COLUMNS = {"cosine": "similarity", "l2": "distance"}
_BLOCK_VALUES = 4_000_000


def _verified_platform(ctx: DataFrameContext, query: VectorQuery) -> str:
    platform = ctx.platform.lower()
    if platform not in VERIFIED_PLATFORMS:
        raise RuntimeError(
            f"Vector Search {query.query_id} DataFrame execution is verified only on "
            f"{', '.join(VERIFIED_PLATFORMS)}; {ctx.platform} is not supported"
        )
    return platform


def _norm(vector: list[float]) -> float:
    return math.sqrt(math.fsum(value * value for value in vector))


def _float_matrix(series: Any, label: str) -> Any:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc

    arrow_type = getattr(getattr(series, "dtype", None), "pyarrow_dtype", None)
    if arrow_type is None or not (pa.types.is_list(arrow_type) or pa.types.is_fixed_size_list(arrow_type)):
        raise TypeError(
            f"Vector Search column '{label}' must be loaded as a float array, got {series.dtype}; "
            "load it through typed Parquet conversion"
        )
    if not pa.types.is_floating(arrow_type.value_type):
        raise TypeError(f"Vector Search column '{label}' must hold floats, got {arrow_type.value_type}")
    data = series.array.__arrow_array__().combine_chunks()
    if data.null_count:
        raise ValueError(f"Vector Search column '{label}' contains NULL vectors")
    if not len(data):
        return np.empty((0, 0), dtype=np.float32)
    if pa.types.is_fixed_size_list(arrow_type):
        width = arrow_type.list_size
    else:
        spread = pc.min_max(pc.list_value_length(data)).as_py()
        if spread["min"] != spread["max"]:
            raise ValueError(f"Vector Search column '{label}' has unequal vector widths")
        width = spread["min"]
    values = data.flatten()
    if values.null_count:
        raise ValueError(f"Vector Search column '{label}' contains NULL elements")
    return values.to_numpy(zero_copy_only=False).reshape(len(data), width)


def _pandas_probe(ctx: DataFrameContext, query: VectorQuery) -> list[float]:
    probes = ctx.get_native_table("vector_queries")
    selected = probes[probes["query_id"] == query.probe_id]
    if len(selected) != 1:
        raise ValueError(f"Probe {query.probe_id} matched {len(selected)} rows in vector_queries")
    return [float(value) for value in _float_matrix(selected["query_vector"], "query_vector")[0]]


def _pandas_scores(matrix: Any, probe: list[float], metric: str) -> Any:
    import numpy as np

    target = np.asarray(probe, dtype=np.float64)
    if matrix.shape[0] and matrix.shape[1] != len(target):
        raise ValueError(f"Vector width {matrix.shape[1]} does not match probe width {len(target)}")
    scores = np.empty(matrix.shape[0], dtype=np.float64)
    rows = max(1, _BLOCK_VALUES // max(len(target), 1))
    probe_norm = _norm(probe)
    for start in range(0, matrix.shape[0], rows):
        block = matrix[start : start + rows].astype(np.float64)
        if metric == "cosine":
            denominator = np.sqrt(np.einsum("ij,ij->i", block, block)) * probe_norm
            with np.errstate(divide="ignore", invalid="ignore"):
                scores[start : start + rows] = np.where(denominator > 0, (block @ target) / denominator, np.nan)
        else:
            block -= target
            scores[start : start + rows] = np.sqrt(np.einsum("ij,ij->i", block, block))
    return scores


def _pandas_top_k(ids: Any, scores: Any, query: VectorQuery) -> Any:
    import numpy as np

    descending = query.metric == "cosine"
    key = -scores if descending else scores
    valid = np.flatnonzero(~np.isnan(key))
    if len(valid) > query.k:
        cutoff = np.partition(key[valid], query.k - 1)[query.k - 1]
        valid = valid[key[valid] <= cutoff]
    chosen = valid[np.lexsort((ids[valid], key[valid]))[: query.k]]
    if len(chosen) < query.k:
        missing = np.flatnonzero(np.isnan(key))
        chosen = np.concatenate([chosen, missing[np.argsort(ids[missing], kind="stable")][: query.k - len(chosen)]])
    return chosen


def pandas_impl(query: VectorQuery, ctx: DataFrameContext) -> Any:
    import numpy as np
    import pandas as pd

    _verified_platform(ctx, query)
    corpus = ctx.get_native_table("vectors")
    if query.categories:
        corpus = corpus[corpus["category"].isin(list(query.categories))]
    probe = _pandas_probe(ctx, query)
    ids = corpus["id"].to_numpy(dtype=np.int64)
    scores = _pandas_scores(_float_matrix(corpus["embedding"], "embedding"), probe, query.metric)
    chosen = _pandas_top_k(ids, scores, query)
    return pd.DataFrame({"id": ids[chosen], _SCORE_COLUMNS[query.metric]: scores[chosen]})


def _polars_probe(ctx: DataFrameContext, query: VectorQuery) -> list[float]:
    import polars as pl

    probes = (
        ctx.get_native_table("vector_queries")
        .filter(pl.col("query_id") == query.probe_id)
        .select("query_vector")
        .collect()
    )
    if probes.height != 1:
        raise ValueError(f"Probe {query.probe_id} matched {probes.height} rows in vector_queries")
    return [float(value) for value in probes.item()]


def polars_impl(query: VectorQuery, ctx: DataFrameContext) -> Any:
    import polars as pl

    corpus = ctx.get_native_table("vectors")
    embedding_type = corpus.collect_schema()["embedding"]
    if not isinstance(embedding_type, (pl.Array, pl.List)) or not embedding_type.inner.is_float():
        raise TypeError(
            f"Vector Search column 'embedding' must be loaded as a float array, got {embedding_type}; "
            "load it through typed Parquet conversion"
        )
    probe = _polars_probe(ctx, query)
    if query.categories:
        corpus = corpus.filter(pl.col("category").cast(pl.String).is_in(list(query.categories)))
    vector_type = pl.Array(pl.Float64, len(probe))
    embedding = pl.col("embedding").cast(vector_type)
    target = pl.lit(pl.Series([probe], dtype=vector_type))
    column = _SCORE_COLUMNS[query.metric]
    if query.metric == "cosine":
        denominator = embedding.arr.dot(embedding).sqrt() * _norm(probe)
        score = pl.when(denominator > 0).then(embedding.arr.dot(target) / denominator).otherwise(None)
    else:
        difference = embedding - target
        score = difference.arr.dot(difference).sqrt()
    return (
        corpus.select(pl.col("id"), score.alias(column))
        .sort([column, "id"], descending=[query.metric == "cosine", False], nulls_last=True)
        .head(query.k)
    )


def _spark_probe(ctx: DataFrameContext, query: VectorQuery) -> list[float]:
    from pyspark.sql.functions import col

    rows = (
        ctx.get_native_table("vector_queries")
        .filter(col("query_id") == query.probe_id)
        .select("query_vector")
        .limit(2)
        .collect()
    )
    if len(rows) != 1:
        raise ValueError(f"Probe {query.probe_id} matched {len(rows)} rows in vector_queries")
    return [float(value) for value in rows[0]["query_vector"]]


def pyspark_impl(query: VectorQuery, ctx: DataFrameContext) -> Any:
    from pyspark.sql import functions as sf
    from pyspark.sql.types import ArrayType, FloatType

    corpus = ctx.get_native_table("vectors")
    embedding_type = corpus.schema["embedding"].dataType
    if not isinstance(embedding_type, ArrayType) or not isinstance(embedding_type.elementType, FloatType):
        raise TypeError(
            f"Vector Search column 'embedding' must be loaded as array<float>, got {embedding_type.simpleString()}; "
            "load it through typed Parquet conversion"
        )
    probe = _spark_probe(ctx, query)
    if query.categories:
        corpus = corpus.filter(sf.col("category").isin(list(query.categories)))
    embedding = sf.col("embedding")
    target = sf.array(*[sf.lit(value) for value in probe])
    column = _SCORE_COLUMNS[query.metric]
    if query.metric == "cosine":
        dot = sf.aggregate(sf.zip_with(embedding, target, lambda x, y: x * y), sf.lit(0.0), lambda acc, z: acc + z)
        norm = sf.sqrt(sf.aggregate(embedding, sf.lit(0.0), lambda acc, x: acc + x * x))
        denominator = norm * sf.lit(_norm(probe))
        score = sf.when(denominator > 0, dot / denominator)
    else:
        score = sf.sqrt(
            sf.aggregate(
                sf.zip_with(embedding, target, lambda x, y: (x - y) * (x - y)), sf.lit(0.0), lambda acc, z: acc + z
            )
        )
    width_checked = sf.when(
        sf.size(embedding) == sf.lit(len(probe)),
        score,
    ).otherwise(sf.raise_error(sf.lit(f"Vector width does not match probe width {len(probe)}")))
    ordering = sf.col(column).desc_nulls_last() if query.metric == "cosine" else sf.col(column).asc_nulls_last()
    top = corpus.select(sf.col("id"), width_checked.alias(column)).orderBy(ordering, sf.col("id").asc()).limit(query.k)
    return corpus.sparkSession.createDataFrame(top.collect(), top.schema)


def expression_impl(query: VectorQuery, ctx: DataFrameContext) -> Any:
    platform = _verified_platform(ctx, query)
    return polars_impl(query, ctx) if platform == "polars" else pyspark_impl(query, ctx)


def _build(query: VectorQuery) -> DataFrameQuery:
    scope = f"categories {', '.join(query.categories)}" if query.categories else "all categories"
    return DataFrameQuery(
        query_id=query.query_id,
        query_name=f"Exact {query.metric} top-{query.k}",
        description=f"Exact {query.metric} nearest {query.k} to probe {query.probe_id} over {scope}",
        categories=[QueryCategory.FILTER if query.categories else QueryCategory.SORT, QueryCategory.ANALYTICAL],
        pandas_impl=lambda ctx, query=query: pandas_impl(query, ctx),
        expression_impl=lambda ctx, query=query: expression_impl(query, ctx),
    )


VECTOR_SEARCH_DATAFRAME_QUERIES = QueryRegistry(
    "Vector Search DataFrame",
    loader=lambda: [_build(query) for query in QUERIES.values() if not query.indexed],
)
