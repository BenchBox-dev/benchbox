import pytest

from tests.uat import compatibility, matrix

pytestmark = pytest.mark.medium

_PRUNED_CELLS = {
    ("read_primitives", 0.01): "to_date(text, text)",
    ("read_primitives", 0.1): "IS JSON is not implemented",
    ("write_primitives", 0.01): "current transaction is aborted",
    ("write_primitives", 0.1): "current transaction is aborted",
    ("write_primitives", 1.0): "current transaction is aborted",
    ("transaction_primitives", 0.01): "current transaction is aborted",
    ("transaction_primitives", 0.1): "current transaction is aborted",
    ("transaction_primitives", 1.0): "current transaction is aborted",
    ("vector_search", 0.01): "CREATE EXTENSION not implemented yet",
    ("vector_search", 0.1): "CREATE EXTENSION not implemented yet",
    ("vector_search", 1.0): "CREATE EXTENSION not implemented yet",
}

_PRESTO_ENGINE_LIMIT_CELLS = {
    "tpcds": "QUERY_HAS_TOO_MANY_STAGES",
    "tpcds_obt": "memory.max-data-per-node",
}
_RESTORED_TRINO_PRESTO_CELLS = [
    *(
        ("trino", bench_name)
        for bench_name in (
            "tpcds",
            "tpcds_obt",
            "clickbench",
            "amplab",
            "read_primitives",
            "coffeeshop",
            "tsbs_devops",
            "nyctaxi",
            "flightdata",
            "vector_search",
        )
    ),
    *(
        ("presto", bench_name)
        for bench_name in (
            "clickbench",
            "amplab",
            "coffeeshop",
            "tsbs_devops",
            "nyctaxi",
            "flightdata",
            "datavault",
            "vector_search",
        )
    ),
]


def _rule(platform, bench_name, scale):
    benchmarks = matrix.load_benchmarks()
    return compatibility.compatibility_rule_for(
        platform,
        bench_name,
        benchmarks[bench_name],
        include_release_gate_runtime_envelopes=True,
        scale=scale,
    )


@pytest.mark.parametrize(("bench_name", "scale"), sorted(_PRUNED_CELLS))
def test_cedardb_failing_cells_are_pruned_with_run_evidence(bench_name, scale):
    rule = _rule("cedardb", bench_name, scale)

    assert rule is not None
    assert rule.rule_id == f"uat.compat.cedardb.{bench_name}.sf{scale:g}.release_gate_runtime_envelope"
    assert rule.status == "blocked"
    assert "43154678095" in rule.evidence
    assert "43154678095" in rule.reason
    assert _PRUNED_CELLS[(bench_name, scale)] in rule.reason


def test_cedardb_flightdata_sf1_is_pruned_with_server_side_evidence():
    rule = _rule("cedardb", "flightdata", 1.0)

    assert rule is not None
    assert rule.rule_id == "uat.compat.cedardb.flightdata.sf1.release_gate_runtime_envelope"
    assert rule.status == "blocked"
    assert "45389336355" in rule.evidence
    assert "138429445576" in rule.evidence
    assert "timed out at 1200s" in rule.reason
    assert "transtats.bts.gov" in rule.reason
    assert "oom_kill 0" in rule.reason


@pytest.mark.parametrize(
    ("bench_name", "scale"),
    [
        ("read_primitives", 1.0),
        ("flightdata", 0.01),
        ("flightdata", 0.1),
        ("tpch", 0.01),
        ("datavault", 1.0),
    ],
)
def test_cedardb_passing_cells_stay_in_the_gate(bench_name, scale):
    assert _rule("cedardb", bench_name, scale) is None


@pytest.mark.parametrize("bench_name", sorted({bench_name for bench_name, _ in _PRUNED_CELLS}))
def test_other_platforms_keep_the_benchmark(bench_name):
    assert _rule("duckdb", bench_name, 0.01) is None


def test_stage2_enumeration_keeps_only_the_passing_cedardb_cells():
    from pathlib import Path

    from tests.uat import config
    from tests.uat.phases.enumerate import enumerate_cells_with_pruning

    stage = config.load_config(Path(__file__).parent / "configs" / "release-gate-02-docker-nonoltp.yaml")
    cells = {
        (cell.benchmark, cell.scale) for cell in enumerate_cells_with_pruning(stage).cells if cell.platform == "cedardb"
    }

    assert len(cells) == 34
    assert cells.isdisjoint(_PRUNED_CELLS)
    assert ("flightdata", 1.0) not in cells


@pytest.mark.parametrize(("bench_name", "detail"), sorted(_PRESTO_ENGINE_LIMIT_CELLS.items()))
def test_presto_engine_limit_cells_stay_pruned_with_their_measurement(bench_name, detail):
    rule = _rule("presto", bench_name, 0.01)

    assert rule is not None
    assert rule.rule_id == f"uat.compat.presto.{bench_name}.sf0.01.release_gate_runtime_envelope"
    assert "Presto 0.297" in rule.evidence
    assert detail in rule.reason
    assert _rule("presto", bench_name, 0.1) is None


@pytest.mark.parametrize(("platform", "bench_name"), _RESTORED_TRINO_PRESTO_CELLS)
def test_restored_trino_and_presto_cells_run_in_the_gate(platform, bench_name):
    assert _rule(platform, bench_name, 0.01) is None


@pytest.mark.parametrize("platform", ["trino", "presto"])
def test_trino_and_presto_keep_tpch(platform):
    assert _rule(platform, "tpch", 0.01) is None
