from __future__ import annotations

import json
from contextlib import ExitStack

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.analysis.sampling import analyze_sampling, plan_work
from benchbox.core.read_primitives.sampling_sql import translate_sampling_query
from benchbox.core.results.loader import load_result_file
from tests.integration.validation.test_where_pairs_live import _options
from tests.utilities.optional_engines import pyspark_skip_reason

pytestmark = [pytest.mark.slow, pytest.mark.integration]

_CONTROLS = ("sampling_full_scan", "sampling_limit", "sampling_random_filter", "sampling_random_topn", "sampling_topn")
_METHODS = ("sampling_system", "sampling_system_random", "sampling_system_random_topn", "sampling_bernoulli")


def _engine_options(engine, stack):
    if engine != "spark":
        return _options(engine, stack)
    if reason := pyspark_skip_reason():
        pytest.skip(reason)
    return []


@pytest.mark.usefixtures("local_spark_gateway")
@pytest.mark.parametrize("engine", ["duckdb", "postgresql", "clickhouse:local", "spark", "polars-df", "pandas-df"])
def test_sampling_bundle(engine, tmp_path, monkeypatch, spark_runtime_environment):
    methods = _CONTROLS
    planned = engine in ("duckdb", "postgresql")
    if planned:
        methods += _METHODS
    elif engine == "spark" or engine.endswith("-df"):
        methods += ("sampling_bernoulli",)
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path))
    with ExitStack() as stack:
        args = [
            "run",
            "--platform",
            engine,
            "--benchmark",
            "read_primitives",
            "--scale",
            "0.01",
            "--seed",
            "42",
            "--iterations",
            "3",
            "--non-interactive",
            "--queries",
            ",".join(methods),
            *_engine_options(engine, stack),
            *(("--capture-plans", "--analyze-plans") if planned else ()),
        ]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, (result.exception, result.output[-1500:])
    (path,) = [p for p in tmp_path.glob("*.json") if "execution" in json.loads(p.read_text(encoding="utf-8"))]
    restored, bundle = load_result_file(path)
    assert restored.execution_metadata["sampling"] == bundle["execution"]["sampling"]
    analysis = analyze_sampling(bundle)
    assert set(analysis.methods) == set(methods)
    assert analysis.baseline_rows == 60175
    for summary in analysis.methods.values():
        assert summary.observations == 3, summary
        assert not summary.failed and not summary.rejected
    for query in ("sampling_limit", "sampling_random_topn", "sampling_topn"):
        assert analysis.methods[query].actual_fraction == pytest.approx(100 / analysis.baseline_rows)
    assert analysis.methods["sampling_topn"].fraction_cv == 0
    if planned:
        work = plan_work(restored.query_results)
        assert work["sampling_full_scan"].rows_read == work["sampling_random_topn"].rows_read == 60175
        for query in ("sampling_random_topn", "sampling_topn"):
            assert work[query].operator.lower().startswith(("top_n", "top-n"))
    if engine == "spark":
        rows_read = {query: summary.resources["rows_scanned"] for query, summary in analysis.methods.items()}
        assert rows_read["sampling_full_scan"] == rows_read["sampling_bernoulli"] == rows_read["sampling_topn"] == 60175
        assert rows_read["sampling_limit"] < 60175


@pytest.mark.parametrize("size", [500, 5000])
def test_layout_changes_limit_quality_without_changing_its_size(size):
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect() as con:
        con.execute("SET threads = 1")
        means = []
        for layout in ("i", "i % 2, i"):
            con.execute(
                f"CREATE OR REPLACE TABLE lineitem AS SELECT 1 + i % 2 l_extendedprice, "
                f"CASE WHEN i % 2 = 0 THEN 'A' ELSE 'R' END l_returnflag FROM range({size}) t(i) ORDER BY {layout}"
            )
            assert con.execute(translate_sampling_query("sampling_full_scan", "duckdb")).fetchone() == (
                size,
                1.5,
                size // 2,
                0,
                size // 2,
            )
            count, mean, *_ = con.execute(translate_sampling_query("sampling_limit", "duckdb")).fetchone()
            assert count == 100
            means.append(mean)
        assert means == [1.5, 1.0]
