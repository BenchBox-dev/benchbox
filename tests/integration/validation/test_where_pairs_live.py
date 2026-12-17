from __future__ import annotations

import json
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.results.loader import reconstruct_benchmark_results
from tests.utilities.optional_engines import chdb_skip_reason

pytestmark = [pytest.mark.slow, pytest.mark.integration]

_POSITIVE = "optimizer_simplify_redundant_lower"
_EMPTY = "optimizer_simplify_impossible_range"


def _options(engine, stack):
    if engine == "clickhouse:local":
        reason = chdb_skip_reason()
        if reason:
            pytest.skip(reason)
    elif engine == "postgresql":
        pgserver = pytest.importorskip("pgserver")
        psycopg = pytest.importorskip("psycopg")
        directory = stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp" if os.name == "posix" else None))
        server = pgserver.get_server(Path(directory), cleanup_mode="stop")
        stack.callback(server.cleanup)
        params = psycopg.conninfo.conninfo_to_dict(server.get_uri())
        return [
            "--platform-option",
            f"host={params['host']}",
            "--platform-option",
            f"username={params['user']}",
            "--platform-option",
            f"port={params.get('port', '5432')}",
        ]
    else:
        pytest.importorskip("sqlite3" if engine == "sqlite" else engine.removesuffix("-df"))
    return []


def _run_cli(
    engine,
    scale,
    tmp_path,
    monkeypatch,
    *,
    benchmark="read_primitives",
    queries=f"{_POSITIVE},{_EMPTY}",
    options=(),
):
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))
    monkeypatch.setenv("HOME", str(tmp_path))
    with ExitStack() as stack:
        try:
            flags = _options(engine, stack)
        except pytest.skip.Exception as exc:
            if os.environ.get("BENCHBOX_REQUIRE_WHERE_LIVE_ENGINES") == "1":
                pytest.fail(str(exc))
            raise
        if engine in {"duckdb", "postgresql"}:
            flags += ["--capture-plans", "--analyze-plans"]
        result = CliRunner().invoke(
            cli,
            [
                "run",
                "--platform",
                engine,
                "--benchmark",
                benchmark,
                "--scale",
                scale,
                "--queries",
                queries,
                "--phases",
                "load,power",
                "--iterations",
                "1",
                "--benchmark-option",
                "paired=true",
                *options,
                "--non-interactive",
                "--ignore-memory-warnings",
                "--seed",
                "42",
                *flags,
            ],
        )
    bundles = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in (tmp_path / "results").glob("*.json")
        if not p.name.startswith("_")
    ]
    assert bundles, (result.output, result.exception)
    (bundle,) = [item for item in bundles if "execution" in item]
    return result, bundle


@pytest.mark.parametrize(
    "engine", ["duckdb", "sqlite", "postgresql", "clickhouse:local", "datafusion", "polars-df", "pandas-df"]
)
def test_havoc_revenue_pairs(engine, tmp_path, monkeypatch):
    queries = "Q6v1,Q19v1" if engine.endswith("-df") else "6_v1,19_v1"
    result, bundle = _run_cli(engine, "0.01", tmp_path, monkeypatch, benchmark="tpchavoc", queries=queries)
    assert result.exit_code == 0, (result.output, result.exception)
    assert bundle["summary"]["queries"]["passed"] == 2
    report = reconstruct_benchmark_results(bundle).execution_metadata["paired_diagnostics"]
    assert {c["family"] for c in report["cases"]} == {"dashboard_bounds", "repeated_join"}
    revisions = bundle["benchmark"].get("query_revisions", {})
    assert set(revisions) == (set() if engine.endswith("-df") else {"6_v1", "19_v1"})
    from benchbox.core.tpch.dataframe_queries import seeded_parameter_overrides
    from benchbox.core.tpchavoc.revenue import revenue_inputs

    with seeded_parameter_overrides(42, 0.01, 0):
        assert report["parameters"] == revenue_inputs()
    for case in report["cases"]:
        assert case["correctness"] == "match", case
        assert float(case["warm_values"][0]) > 0
        assert case["reference"]["submitted"] != case["challenge"]["submitted"]


@pytest.mark.parametrize(
    "engine", ["duckdb", "sqlite", "postgresql", "clickhouse:local", "datafusion", "polars-df", "pandas-df"]
)
@pytest.mark.parametrize("scale", ["0.01", "0.02"])
def test_pair_widths_run_outside_scored_totals(engine, scale, tmp_path, monkeypatch):
    from benchbox.core.read_primitives.complexity import ANCHORS

    result, bundle = _run_cli(
        engine,
        scale,
        tmp_path,
        monkeypatch,
        queries=",".join(ANCHORS.values()),
        options=("--benchmark-option", "pair_widths=2,4,8,16,32"),
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert bundle["summary"]["queries"]["passed"] == bundle["summary"]["queries"]["total"] == 5
    report = reconstruct_benchmark_results(bundle).execution_metadata["paired_diagnostics"]
    if not engine.endswith("-df"):
        layout = report["settings"]["layout"]
        assert layout["status"] == ("unsupported" if engine in {"clickhouse:local", "datafusion"} else "observed")
    assert len(report["cases"]) == 30
    for case in report["cases"]:
        assert case["correctness"] == "match", case["query_id"]
    assert {(c["family"], c["width"]) for c in report["cases"] if "width" in c} == {
        (family, width) for family in ANCHORS for width in (2, 4, 8, 16, 32)
    }


def test_failed_sql_diagnostics_keep_the_measured_bundle(tmp_path, monkeypatch):
    from benchbox.platforms.paired_sql import _AdapterSource

    def fail_explain(self, probe):
        raise RuntimeError("late EXPLAIN failure")

    monkeypatch.setattr(_AdapterSource, "plans", fail_explain)
    result, bundle = _run_cli("duckdb", "0.01", tmp_path, monkeypatch)
    assert result.exit_code != 0
    assert "Benchmark saved, but paired diagnostics failed" in result.output
    assert bundle["summary"]["queries"]["passed"] == 2
    report = reconstruct_benchmark_results(bundle).execution_metadata["paired_diagnostics"]
    assert report == {"version": 1, "status": "failed", "error_type": "RuntimeError"}


@pytest.mark.parametrize(
    "engine", ["duckdb", "sqlite", "postgresql", "clickhouse:local", "datafusion", "polars-df", "pandas-df"]
)
@pytest.mark.parametrize("scale", ["0.01", "0.02"])
def test_local_where_pairs(engine, scale, tmp_path, monkeypatch):
    result, bundle = _run_cli(engine, scale, tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    assert "Paired diagnostics" in result.output, result.output
    assert bundle["summary"]["queries"]["total"] == 2
    assert bundle["benchmark"]["scale_factor"] == float(scale)
    report = reconstruct_benchmark_results(bundle).execution_metadata["paired_diagnostics"]
    assert report["rounds"] == 1
    cases = {case["query_id"]: case for case in report["cases"]}
    assert set(cases) == {_POSITIVE, _EMPTY}
    assert all(case["correctness"] == "match" for case in cases.values())
    positive = cases[_POSITIVE]
    assert len(positive["challenge"]["samples"]) == 2
    assert positive["challenge"]["samples"][0]["value"] > 1
    assert cases[_EMPTY]["challenge"]["samples"][0]["value"] == 0
    assert "median_ratio" in positive
    plan = positive["challenge"]["plan"]
    if engine in {"duckdb", "postgresql"}:
        assert plan["static_status"] == "complete"
        assert plan["analyzed_status"] == "complete"
        assert plan["residual_predicates"]
        assert plan["runtime_avoidance"] == "executed"
        assert plan["work"]["rows_scanned"] > 0
        if engine == "postgresql":
            assert positive["plan_comparison"].startswith("retained: 1/1")
            comparison = positive["residual_comparison"]
            assert comparison["status"] == "compared"
            assert (comparison["matched"], comparison["reference_total"]) == (1, 1)
            assert isinstance(comparison["challenge_only"], list)
            assert plan["work"]["buffers"]["shared_hit"] > 0
            assert plan["work"]["planning_time_ms"] is not None
        assert positive["reference"]["plan"]["work"]["rows_scanned"] > 0
        assert positive["residual_comparison"]["status"] == "compared"
    else:
        assert plan["runtime_avoidance"] == "unknown"
        assert "residual_comparison" not in positive
