from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchbox.core.power_harnesses import resolve_combined_harness
from benchbox.core.results.schema import compute_plan_capture_stats
from benchbox.platforms.base.execution import TestDriversMixin, _CapturedPlan
from benchbox.platforms.base.result_capture import ResultCaptureMixin, _plan_capture_key

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _adapter(scope: str, phase: str | None = None, **extra) -> SimpleNamespace:
    extra.setdefault("_resolve_benchmark_slug", TestDriversMixin._resolve_benchmark_slug)
    adapter = SimpleNamespace(
        capture_plans=True,
        plan_capture_scope=scope,
        _plan_capture_phase=phase,
        _plan_capture_phase_active=False,
        _plan_capture_lock=__import__("threading").Lock(),
        _phase_recorded_queries={},
        normalize_plan_literals=False,
        **extra,
    )
    adapter._plan_capture_in_scope = lambda: ResultCaptureMixin._plan_capture_in_scope(adapter)
    adapter._plan_query_selected = lambda query_id: ResultCaptureMixin._plan_query_selected(adapter, query_id)
    adapter._unsupported_sql_mode = lambda *args: TestDriversMixin._unsupported_sql_mode(adapter, *args)
    adapter._power_generation_context = lambda *args: TestDriversMixin._power_generation_context(adapter, *args)
    adapter._execute_power_fallback = lambda *args: TestDriversMixin._execute_power_fallback(adapter, *args)
    adapter._label_power_rows = TestDriversMixin._label_power_rows
    return adapter


@pytest.mark.parametrize(
    ("benchmark_id", "phases"),
    [
        ("tpch", ["power", "throughput", "maintenance"]),
        ("tpcds", ["power", "throughput", "maintenance", "throughput", "maintenance"]),
    ],
)
@pytest.mark.parametrize(("scope", "only_power"), [("power", True), ("all", False)])
def test_combined_run_scopes_capture_by_phase_identity(
    monkeypatch: pytest.MonkeyPatch, benchmark_id: str, phases: list[str], scope: str, only_power: bool
) -> None:
    monkeypatch.setattr("benchbox.platforms.base.execution.quiet_console", Mock())
    combined = resolve_combined_harness(benchmark_id)
    assert combined is not None
    seen: list[tuple[str, bool]] = []
    adapter = _adapter(scope, _resolve_benchmark_slug=lambda benchmark, run_config: benchmark_id)
    adapter._last_throughput_test_result = None

    def recorder(name: str):
        def run(benchmark, connection, run_config):
            seen.append((name, adapter._plan_capture_in_scope()))
            return []

        return run

    setattr(adapter, combined.power_method, recorder("power"))
    setattr(adapter, combined.throughput_method, recorder("throughput"))
    setattr(adapter, combined.maintenance_method, recorder("maintenance"))

    run_config = {"options": {"requested_phases": {"power", "throughput", "maintenance"}}}
    TestDriversMixin._execute_combined_test(adapter, Mock(), Mock(), run_config)

    assert {name for name, _ in seen} == {"power", "throughput", "maintenance"}
    for name, in_scope in seen:
        assert in_scope is (name == "power" or not only_power)


@pytest.mark.parametrize(
    ("scope", "phase", "captures"),
    [
        ("power", "power", True),
        ("power", "throughput", False),
        ("power", "maintenance", False),
        ("power", "standard", False),
        ("all", "throughput", True),
        ("all", "maintenance", True),
    ],
)
def test_inline_capture_honours_the_scope(scope: str, phase: str, captures: bool) -> None:
    plan = SimpleNamespace(plan_fingerprint="abc")
    adapter = _adapter(scope, phase, capture_query_plan=Mock(return_value=(plan, 2.0)))
    result = {"status": "SUCCESS", "query_id": "1"}

    ResultCaptureMixin._merge_plan_capture_into_result(adapter, result, Mock(), "SELECT 1", "1")

    assert adapter.capture_query_plan.called is captures
    assert ("query_plan" in result) is captures


@pytest.mark.parametrize(("phase", "keyed"), [("power", True), ("throughput", False)])
def test_phase_recording_only_keys_power_rows_under_power_scope(phase: str, keyed: bool) -> None:
    adapter = _adapter("power", phase)
    adapter._plan_capture_phase_active = True
    result = {"status": "SUCCESS", "query_id": "1"}

    ResultCaptureMixin._merge_plan_capture_into_result(adapter, result, Mock(), "SELECT 1", "1")

    assert ("_plan_capture_key" in result) is keyed
    assert bool(adapter._phase_recorded_queries) is keyed


def test_power_scope_never_attaches_a_power_plan_to_a_throughput_row_with_the_same_query_id() -> None:
    key = _plan_capture_key("1", "SELECT 1")
    plan = SimpleNamespace(query_id="1", plan_fingerprint="fp")
    captured = {key: _CapturedPlan(plan=plan, fingerprint="fp", capture_ms=1.0)}
    adapter = SimpleNamespace(plan_capture_scope="power", _ensure_plan_capture_accumulator=lambda: captured)
    power_row = {"query_id": "1", "status": "SUCCESS", "test_type": "power", "_plan_capture_key": key}
    throughput_row = {"query_id": "1", "status": "SUCCESS", "test_type": "throughput"}

    TestDriversMixin._attach_captured_plans(adapter, [power_row, throughput_row])

    assert power_row["query_plan"] is plan
    assert "query_plan" not in throughput_row

    adapter.plan_capture_scope = "all"
    TestDriversMixin._attach_captured_plans(adapter, [throughput_row])
    assert throughput_row["query_plan"] is plan


def test_capture_failure_stats_ignore_phases_outside_the_scope() -> None:
    rows = [
        {"query_id": "1", "status": "SUCCESS", "test_type": "power", "run_type": "measurement", "query_plan": object()},
        {"query_id": "1", "status": "SUCCESS", "test_type": "throughput", "run_type": "measurement"},
        {"query_id": "2", "status": "SUCCESS", "test_type": "maintenance", "run_type": "measurement"},
    ]

    scoped = compute_plan_capture_stats(rows, True, existing_errors=[], scope="power")
    unscoped = compute_plan_capture_stats(rows, True, existing_errors=[])

    assert scoped[:2] == (1, 0)
    assert unscoped[1] == 2


def test_capture_failure_stats_count_unlabeled_rows_under_power_scope() -> None:
    rows = [
        {"query_id": "1", "status": "SUCCESS", "run_type": "measurement"},
        {"query_id": "2", "status": "SUCCESS", "test_type": "throughput", "run_type": "measurement"},
    ]

    assert compute_plan_capture_stats(rows, True, existing_errors=[], scope="power")[1] == 1
    assert compute_plan_capture_stats(rows, True, existing_errors=[])[1] == 2


@pytest.mark.parametrize(("phase", "captures"), [("power", True), ("throughput", False)])
def test_bigquery_inline_capture_honours_the_scope(phase: str, captures: bool) -> None:
    from benchbox.platforms.bigquery import BigQueryAdapter

    adapter = _adapter("power", phase, plan_query_filter=None)
    adapter._record_plan_capture_failure = Mock()
    job = SimpleNamespace(query_plan=[])

    plan, ms = BigQueryAdapter._capture_bq_plan(adapter, job, "1")

    assert plan is None
    assert adapter._record_plan_capture_failure.called is captures


@pytest.mark.parametrize("method", ["_execute_throughput_test", "_execute_maintenance_test", "_execute_combined_test"])
def test_power_fallback_paths_set_the_power_phase(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    monkeypatch.setattr("benchbox.platforms.base.execution.quiet_console", Mock())
    seen: list[bool] = []
    adapter = _adapter("power", method.strip("_"), _resolve_benchmark_slug=lambda benchmark, run_config: "ssb")
    adapter._greybeam_routed = False
    adapter._label_power_rows = TestDriversMixin._label_power_rows

    def run_all(benchmark, connection, run_config, *args):
        seen.append(adapter._plan_capture_in_scope())
        return []

    adapter._execute_all_queries = run_all
    getattr(TestDriversMixin, method)(adapter, Mock(), Mock(), {})

    assert seen == [True]


def test_standard_dispatch_is_the_power_phase() -> None:
    adapter = _adapter("power")
    seen: list[bool] = []
    adapter._execute_all_queries = lambda *args: seen.append(adapter._plan_capture_in_scope()) or []
    adapter._ensure_query_results_run_type = lambda rows: rows
    adapter._label_power_rows = TestDriversMixin._label_power_rows

    TestDriversMixin._dispatch_queries_by_type(adapter, Mock(), Mock(), {"test_execution_type": "standard"})

    assert seen == [True]


def test_capture_failure_stats_count_unexpected_labels_under_power_scope() -> None:
    rows = [{"query_id": "1", "status": "SUCCESS", "test_type": "odd", "run_type": "measurement"}]
    assert compute_plan_capture_stats(rows, True, existing_errors=[], scope="power")[1] == 1


def test_standard_dispatch_rows_are_labeled_power() -> None:
    adapter = _adapter("power")
    adapter._execute_all_queries = lambda *args: [{"query_id": "Q1.1"}, {"query_id": "Q1.2", "test_type": "power"}]
    adapter._ensure_query_results_run_type = lambda rows: rows
    adapter._label_power_rows = TestDriversMixin._label_power_rows

    rows = TestDriversMixin._dispatch_queries_by_type(adapter, Mock(), Mock(), {"test_execution_type": "standard"})

    assert [row["test_type"] for row in rows] == ["power", "power"]


def test_run_flags_carry_the_scope_and_restore_it() -> None:
    from benchbox.platforms.base.adapter import PlatformAdapter

    adapter = SimpleNamespace(
        capture_plans=False,
        show_query_plans=False,
        analyze_plans=False,
        strict_plan_capture=False,
        normalize_plan_literals=False,
        plan_capture_timeout_seconds=30,
        plan_capture_scope="all",
        plan_query_filter=None,
    )

    snapshot = PlatformAdapter._apply_run_plan_flags(adapter, {"capture_plans": True, "plan_capture_scope": "power"})

    assert adapter.plan_capture_scope == "power"
    assert snapshot["plan_capture_scope"] == "all"
    PlatformAdapter._restore_strict_and_scope(adapter, snapshot)
    assert adapter.plan_capture_scope == "all"

    adapter.plan_capture_scope = "power"
    PlatformAdapter._apply_run_plan_flags(adapter, {"capture_plans": True, "plan_capture_scope": None})
    assert adapter.plan_capture_scope == "power"
