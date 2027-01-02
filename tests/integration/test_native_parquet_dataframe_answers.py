from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.platforms.test_native_parquet_default import SCALE, _generate
from tests.utilities.lakesail_server import require_lakesail_server
from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable
from tests.utilities.session_isolation import own_environment

pytestmark = [pytest.mark.integration, pytest.mark.medium]


@pytest.fixture(scope="module")
def datasets(tmp_path_factory):
    root = tmp_path_factory.mktemp("tpch") / "tpch_sf001"
    return SimpleNamespace(native=_generate(root), text=_generate(root, table_format="text"))


@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask", "pyspark", "lakesail"])
def test_dataframe_answers_match_between_text_and_native_parquet(request, monkeypatch, datasets, tmp_path, engine):
    from benchbox.core.equivalence.dataframe_surface import materialize_rows
    from benchbox.core.tpch.dataframe_queries import TPCH_DATAFRAME_QUERIES
    from benchbox.platforms import get_adapter

    own_environment(monkeypatch, ["MALLOC_TRIM_THRESHOLD_", "PYTHONHASHSEED", "__DASK_PARENT_PID", "_RJEM_MALLOC_CONF"])
    if engine == "lakesail":
        require_lakesail_server()
        request.getfixturevalue("local_spark_gateway")
        request.getfixturevalue("spark_runtime_environment")
    else:
        pytest.importorskip(engine)
    if engine == "pyspark":
        if not pyspark_usable():
            pytest.skip(pyspark_skip_reason())
        request.getfixturevalue("local_spark_gateway")
        request.getfixturevalue("spark_runtime_environment")
        request.getfixturevalue("pyspark_test_environment")

    def rows(result):
        if engine not in {"pyspark", "lakesail"}:
            return materialize_rows(result)
        return [tuple(row) for row in getattr(result, "native", result).collect()]

    def answers(benchmark, directory):
        options = {
            "datafusion": {"working_dir": str(tmp_path / directory)},
            "pyspark": {"driver_memory": "1g"},
        }.get(engine, {})
        adapter = get_adapter(engine, mode="dataframe", **options)
        if close := getattr(adapter, "close", None):
            request.addfinalizer(close)
        context = adapter.load_benchmark_into_context(benchmark, Path(benchmark.output_dir), scale_factor=SCALE)
        return {
            query.query_id: sorted(
                repr(tuple(round(value, 4) if isinstance(value, float) else value for value in row))
                for row in rows(query.execute(context, adapter.family))
            )
            for query in TPCH_DATAFRAME_QUERIES.get_all_queries()
        }

    native = answers(datasets.native, "native")

    assert len(native) == 22
    assert answers(datasets.text, "text") == native
