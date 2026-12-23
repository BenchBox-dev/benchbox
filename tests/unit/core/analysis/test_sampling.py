import pytest

from benchbox.core.analysis.sampling import analyze_sampling

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _row(qid, i, rows, price, flags, ms=100.0, **extra):
    row = {"query_id": qid, "iteration": i, "status": "SUCCESS", "elapsed_ms": ms, "sampled_rows": rows}
    row.update({"avg_price": price, **dict(zip(("flag_a", "flag_n", "flag_r"), flags))})
    return {**row, **extra}


def _bundle(rows, platform="duckdb", benchmark="read_primitives"):
    return {"benchmark": {"id": benchmark}, "platform": {"name": platform}, "execution": {"sampling": rows}}


def _full(**extra):
    return [_row("sampling_full_scan", i, 1000, 100.0, (250, 500, 250), ms=100.0, **extra) for i in (1, 2, 3)]


def _system(n=3, rows=100, price=110.0, flags=(25, 50, 25), **extra):
    return [_row("sampling_system", i, rows, price, flags, ms=10.0, **extra) for i in range(1, n + 1)]


def _summary(rows, method="sampling_system", **kw):
    return analyze_sampling(_bundle(rows, **kw)).methods[method]


def test_fraction_error_distance_and_speedup():
    s = _summary(_full() + _system())
    assert s.actual_fraction == pytest.approx(0.1)
    assert s.absolute_relative_price_error == pytest.approx(0.1)
    assert s.flag_distance == pytest.approx(0.0)
    assert s.fraction_cv == pytest.approx(0.0)
    assert s.speedup == pytest.approx(10.0)


def test_baseline_has_no_self_comparison_warning():
    report = analyze_sampling(_bundle(_full() + _system()))
    full = report.methods["sampling_full_scan"]
    assert full.notes == () and full.speedup is None and full.resource_ratios == {}
    assert report.methods["sampling_system"].speedup == 10
    partial = analyze_sampling(_bundle(_full()[:1])).methods["sampling_full_scan"]
    assert "single_observation" in partial.notes


def test_saved_measurements_must_account_for_every_iteration():
    rows = _full(bytes_billed=100) + _system(bytes_billed=10)
    rows += [{**row, "iteration": 4} for row in rows if row["iteration"] == 3]
    bundle = _bundle(rows)
    bundle["run"] = {"iterations": 4}
    queries = [
        {"id": r["query_id"], "iter": r["iteration"], "stream": 0, "run_type": "measurement", "status": "SUCCESS"}
        for r in rows
    ]
    bundle["queries"] = [*queries, {**queries[0], "iter": 0, "run_type": "warmup"}]
    clean = analyze_sampling(bundle).methods["sampling_system"]
    assert clean.speedup == 10 and clean.resource_ratios == {"bytes_billed": 0.1}
    bundle["execution"]["sampling"] = [r for r in rows if r["iteration"] != 2]
    shortened = [q for q in queries if q["iter"] != 2]
    for evidence in (
        bundle,
        {**bundle, "run": {}},
        {**bundle, "queries": shortened},
        {**bundle, "run": {}, "queries": shortened},
    ):
        report = analyze_sampling(evidence)
        sample = report.methods["sampling_system"]
        assert sample.actual_fraction == 0.1 and sample.observations == 3
        assert sample.speedup is None and sample.resource_ratios == {}
        assert "baseline_incomplete" in report.notes


def test_query_timings_allow_export_rounding_but_not_a_conflicting_speedup():
    rows = _full() + _system()
    for row in rows:
        row["elapsed_ms"] += 0.000002
    bundle = _bundle(rows)
    bundle["queries"] = [
        {
            "id": r["query_id"],
            "iter": r["iteration"],
            "run_type": "measurement",
            "status": "SUCCESS",
            "ms": round(r["elapsed_ms"]),
        }
        for r in rows
    ]
    assert analyze_sampling(bundle).methods["sampling_system"].speedup == pytest.approx(10)
    bundle["queries"][-1]["ms"] = 100
    conflict = analyze_sampling(bundle).methods["sampling_system"]
    assert conflict.speedup is None and conflict.observations == 3
    bundle["execution"]["sampling"] = _full()
    missing = analyze_sampling(bundle).methods["sampling_system"]
    assert missing.observations == 0 and "incomplete_measurement_evidence" in missing.notes


def test_ambiguous_or_failed_query_evidence_disables_savings():
    rows = _full(bytes_scanned=100) + _system(bytes_scanned=10)
    bundle = _bundle(rows)
    queries = [
        {"id": r["query_id"], "iter": r["iteration"], "run_type": "measurement", "status": "SUCCESS"} for r in rows
    ]
    for records in (
        queries[:-1],
        queries + [{**queries[-1], "stream": 2}],
        queries[:-1] + [{**queries[-1], "status": "FAILED"}],
    ):
        sample = analyze_sampling({**bundle, "queries": records}).methods["sampling_system"]
        assert "incomplete_measurement_evidence" in sample.notes
        assert sample.speedup is None and sample.resource_ratios == {}
    assert _summary(rows + [{}]).speedup is None


def test_opposing_price_errors_do_not_cancel():
    draws = _system()
    for draw, price in zip(draws, (95, 100, 105)):
        draw["avg_price"] = price
    assert _summary(_full() + draws).absolute_relative_price_error == pytest.approx(0.05)


def test_cached_draws_do_not_lower_the_rows_read():
    draws = _system(rows_scanned=6000)
    for draw in draws[1:]:
        draw.update(rows_scanned=0, cache_hit=True)
    assert _summary(_full() + draws).resources == {"rows_scanned": 6000}
    draws[0].update(rows_scanned=0, cache_hit=True)
    assert _summary(_full() + draws).resources == {}


def test_combined_cap_and_empty_draw():
    qid = "sampling_system_random_topn"
    draws = [{**row, "query_id": qid} for row in _system(bytes_processed=20)]
    full = _full(bytes_processed=100)
    complete = _summary(full + draws, qid)
    assert complete.nominal_fraction is None and complete.median_rows == 100
    assert complete.resource_ratios == {"bytes_processed": 0.2}
    draws[1] = _row(qid, 2, 0, None, (0, 0, 0))
    mixed = _summary(full + draws, qid)
    assert (mixed.observations, mixed.empty_draws, mixed.median_rows) == (3, 1, 100)
    assert mixed.speedup is None and mixed.resource_ratios == {}
    assert mixed.absolute_relative_price_error == pytest.approx(0.1)


@pytest.mark.parametrize("platform", ["Snowflake", "Redshift", "Databricks"])
def test_result_cache_platforms_require_verified_session_or_draw_evidence(platform):
    bundle = _bundle(_full() + _system(), platform=platform)
    assert analyze_sampling(bundle).methods["sampling_system"].speedup is None
    receipt = {"validated": False, "cache_disabled": True}
    bundle["platform"]["compute"] = {"cache_control": receipt}
    assert analyze_sampling(bundle).methods["sampling_system"].speedup is None
    receipt["validated"] = True
    assert analyze_sampling(bundle).methods["sampling_system"].speedup == 10
    bundle["platform"]["gateway"] = {"name": "proxy"}
    assert analyze_sampling(bundle).methods["sampling_system"].speedup is None
    bundle["platform"].pop("gateway")
    bundle["execution"]["sampling"][0]["cache_hit"] = True
    assert analyze_sampling(bundle).methods["sampling_system"].speedup is None


def test_bundle_identity_is_required():
    with pytest.raises(ValueError):
        analyze_sampling(_bundle(_full(), benchmark="tpch"))
    with pytest.raises(ValueError):
        analyze_sampling(_full())
    with pytest.raises(ValueError):
        analyze_sampling({"benchmark": {"id": "read_primitives"}, "execution": {}})


def test_single_observation_has_no_variation_or_speedup():
    s = _summary(_full() + _system(1, rows=10, price=90.0, flags=(5, 5, 0)))
    assert s.actual_fraction == pytest.approx(0.01)
    assert s.flag_distance == pytest.approx(0.25)
    assert s.fraction_cv is None and s.speedup is None
    assert "single_observation" in s.notes


def test_cache_hits_and_unknown_cache_give_no_savings():
    assert _summary(_full() + _system(cache_hit=True)).speedup is None
    s = _summary(_full(cache_hit=False) + _system(), platform="Snowflake")
    assert s.speedup is None and "cache_state_unknown" in s.notes
    assert _summary(_full(cache_hit=False) + _system(cache_hit=False), platform="Snowflake").speedup == pytest.approx(
        10
    )


def test_failed_malformed_and_empty_are_not_estimates():
    rows = _full() + [
        _row("sampling_system", 1, 0, None, (0, 0, 0)),
        {**_row("sampling_system", 2, 5, 1.0, (1, 1, 3)), "status": "FAILED"},
        _row("sampling_system", 3, 5, 1.0, (2, 2, 1)),
        _row("sampling_system", 0, 5, 1.0, (2, 2, 1)),
        _row("sampling_system", 4, 5, float("nan"), (1, 2, 2)),
        _row("sampling_system", 5, 5, 1.0, (1, 1, 1)),
        _row("sampling_system", 6, 2000, 1.0, (1000, 500, 500)),
    ]
    s = _summary(rows)
    assert (s.observations, s.failed, s.rejected) == (2, 1, 4)
    assert s.absolute_relative_price_error == pytest.approx(0.99)
    assert s.speedup is None and s.fraction_cv is None


def test_caps_and_all_empty_samples():
    capped = _full() + [_row("sampling_limit", i, 101, 100.0, (101, 0, 0)) for i in (1, 2, 3)]
    assert _summary(capped, "sampling_limit").observations == 0
    empty = _summary(_full() + _system(rows=0, price=None, flags=(0, 0, 0)))
    assert empty.fraction_cv is None and empty.actual_fraction == 0 and empty.flag_distance is None


def test_zero_baseline_price_has_no_relative_error():
    rows = [{**r, "avg_price": 0.0} for r in _full()] + _system()
    assert _summary(rows).absolute_relative_price_error is None


def test_unstable_missing_or_incomplete_baseline_disables_comparison():
    varying = [_row("sampling_full_scan", i, 1000 + i, 100.0, (250, 500, 250 + i)) for i in (1, 2, 3)]
    for rows in (_system(), varying + _system()):
        a = analyze_sampling(_bundle(rows))
        assert a.baseline_rows is None and a.methods["sampling_system"].actual_fraction is None
    failed = _full()[:2] + [{**_row("sampling_full_scan", 3, 1, 1.0, (1, 0, 0)), "status": "FAILED"}]
    assert _summary(failed + _system()).speedup is None


def test_resource_ratios_require_matching_complete_data():
    full = [{**r, "bytes_scanned": 1000} for r in _full()]
    s = _summary(full + _system(bytes_scanned=100))
    assert s.resource_ratios == {"bytes_scanned": pytest.approx(0.1)}
    assert _summary(full + _system()).resource_ratios == {}
    assert _summary(full + _system(4)[1:]).resource_ratios == {}
