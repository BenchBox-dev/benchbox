from __future__ import annotations

import ast
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest as benchbox_conftest
from tests.duration_policy import validate_markers

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TESTS_ROOT = _REPO_ROOT / "tests"
_FAST_MEDIUM_DECORATOR_RE = re.compile(r"(?m)^\s*@pytest\.mark\.(fast|medium)\b")
_SPEED_MARKERS = {"fast", "medium", "slow"}
_E2E_QUICK_INCOMPATIBLE = {"stress", "resource_heavy", "live_integration"}
_INVENTORIED_PER_TEST_EXCLUSIONS = frozenset(
    {
        "tests/integration/test_nyctaxi_duckdb.py::TestNYCTaxiDataGeneration@slow",
        "tests/integration/test_plan_capture_combined_divergence.py::test_combined_power_then_throughput_same_public_id_different_sql@slow",
        "tests/integration/test_plan_capture_combined_divergence.py::test_real_combined_power_maintenance_checkpoint_captures_pre_mutation_plan@slow",
        "tests/integration/test_plan_capture_combined_divergence.py::test_real_tpch_power_capture_attaches_plans@slow",
        "tests/integration/test_throughput_session_isolation.py::TestPostgreSQLIndependentConnectionIsolatesSessions@slow",
        "tests/integration/test_throughput_session_isolation.py::TestMySQLWireIndependentConnections::test_doris_streams_are_independent_sessions@slow",
        "tests/integration/test_throughput_session_isolation.py::TestMySQLWireIndependentConnections::test_singlestore_streams_are_independent_sessions@slow",
        "tests/integration/test_tpch_skew_duckdb.py::TestTPCHSkewDataGeneration@slow",
        "tests/integration/test_tpch_skew_duckdb.py::TestTPCHSkewQueryExecution@slow",
        "tests/integration/test_tsbs_devops_duckdb.py::TestTSBSDevOpsDataGeneration@slow",
        "tests/test_tpcds_direct.py::test_tpcds_queries@slow",
        "tests/uat/test_cli_dispatch.py::test_completeness_gate_digest_provenance@slow",
        "tests/unit/benchmarks/test_write_primitives_generator.py::TestConcurrentGeneration@slow",
        "tests/unit/benchmarks/test_write_primitives_generator.py::TestFileLocking@slow",
        "tests/unit/benchmarks/test_write_primitives_generator.py::TestScaleFactorValidation@slow",
        "tests/unit/benchmarks/test_write_primitives_generator.py::TestSmallDatasetHandling@slow",
        "tests/unit/cli/test_run_timeout_remote_cleanup.py::test_a_cleanup_that_never_returns_starts_the_hard_stop_at_limit_plus_30_and_exits_within_the_stated_bound@slow",
        "tests/unit/generators/test_sf1_measurement.py::test_measure_one_runs_a_lightweight_generator_end_to_end@slow",
        "tests/unit/generators/test_sf1_measurement.py::test_tpchavoc_aliases_tpch_without_regeneration@slow",
        "tests/unit/monitoring/test_profiler.py::TestEnhancedResourceProfiler::test_collects_cpu_memory@slow",
        "tests/unit/monitoring/test_profiler.py::TestEnhancedResourceProfiler::test_start_stop_cycle@slow",
        "tests/unit/monitoring/test_profiler.py::TestEnhancedResourceProfiler::test_updates_monitor@slow",
        "tests/unit/platforms/dataframe/test_unified_frame.py::TestFrameAggIdiomsPySpark@slow",
        "tests/unit/platforms/test_prepare_local_load_file.py::test_zstd_decompresses_correctly@slow",
        "tests/unit/sql_compat/test_vendored_sqlglot_bypass.py::test_prefiltered_repository_scans_match_unfiltered_scans@slow",
        "tests/unit/test_release_infrastructure.py::TestBetaReleaseSurface::test_ty_clean_on_beta_critical_entrypoints@slow",
        "tests/unit/test_release_infrastructure.py::TestReleaseInfrastructure::test_package_build_succeeds@slow",
        "tests/unit/utils/format_converters/test_parquet_converter.py::TestParquetValueSemantics::test_output_bytes_do_not_depend_on_input_chunk_boundaries@slow",
        "tests/unit/utils/format_converters/test_parquet_converter.py::TestParquetValueSemantics::test_partitioned_output_bytes_do_not_depend_on_input_chunk_boundaries@slow",
        "tests/unit/utils/test_process_group_term_ignoring_children.py::test_the_hard_stop_starts_at_limit_plus_grace_and_exits_in_bound_with_a_term_ignoring_child@slow",
    }
)
_PERSISTENT_DATABASE_FIXTURES = {
    "basic_test_db",
    "tpch_test_db",
    "tpcds_test_db",
    "ssb_test_db",
    "primitives_test_db",
}


class _ModuleData:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        tree = ast.parse(self.text)
        self.has_real_tests = _has_real_tests(tree)
        self.top_level_markers = _pytestmark_assignment_names(tree.body)
        self.test_marker_sets_with_fixtures: list[tuple[str, set[str], set[str]]] = []
        if self.has_real_tests:
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                    ("test_", "benchmark_")
                ):
                    self.test_marker_sets_with_fixtures.append(
                        (node.name, self.top_level_markers | _decorator_marker_names(node), _function_arg_names(node))
                    )
                if isinstance(node, ast.ClassDef) and (node.name.startswith("Test") or node.name.endswith("Tests")):
                    class_markers = (
                        self.top_level_markers | _decorator_marker_names(node) | _pytestmark_assignment_names(node.body)
                    )
                    for child in node.body:
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith(
                            ("test_", "benchmark_")
                        ):
                            self.test_marker_sets_with_fixtures.append(
                                (
                                    f"{node.name}::{child.name}",
                                    class_markers | _decorator_marker_names(child),
                                    _function_arg_names(child),
                                )
                            )


_module_cache: dict[Path, _ModuleData] | None = None


def _get_module_cache() -> dict[Path, _ModuleData]:
    global _module_cache
    if _module_cache is not None:
        return _module_cache
    cache: dict[Path, _ModuleData] = {}
    for path in sorted(_TESTS_ROOT.rglob("test_*.py")):
        data = _ModuleData(path)
        if data.has_real_tests:
            cache[path] = data
    _module_cache = cache
    return cache


def _iter_test_modules() -> list[Path]:
    return list(_get_module_cache().keys())


def _has_real_tests(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(("test_", "benchmark_")):
            return True
        if isinstance(node, ast.ClassDef) and (node.name.startswith("Test") or node.name.endswith("Tests")):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith(
                    ("test_", "benchmark_")
                ):
                    return True
    return False


def _top_level_marker_names(path: Path) -> set[str]:
    return _get_module_cache()[path].top_level_markers


def _pytestmark_assignment_names(nodes: list[ast.stmt]) -> set[str]:
    for node in nodes:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
        ):
            value = node.value
            elements = list(value.elts) if isinstance(value, (ast.List, ast.Tuple)) else [value]
            return {name for name in (_marker_name(element) for element in elements) if name is not None}
    return set()


def _marker_name(node: ast.AST) -> str | None:
    target = node.func if isinstance(node, ast.Call) else node
    if not isinstance(target, ast.Attribute):
        return None
    mark_attr = target.value
    if not isinstance(mark_attr, ast.Attribute):
        return None
    if mark_attr.attr != "mark":
        return None
    if not isinstance(mark_attr.value, ast.Name) or mark_attr.value.id != "pytest":
        return None
    return target.attr


def _decorator_marker_names(node: ast.AST) -> set[str]:
    return {name for name in (_marker_name(decorator) for decorator in getattr(node, "decorator_list", [])) if name}


def _iter_test_marker_sets_with_fixtures(path: Path) -> list[tuple[str, set[str], set[str]]]:
    return _get_module_cache()[path].test_marker_sets_with_fixtures


def _function_arg_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    return {arg.arg for arg in args}


class _FakeCollectedItem:
    def __init__(self, markers: set[str]) -> None:
        self._markers = markers
        self.nodeid = "tests/unit/test_marker_strategy.py::fake"

    def get_closest_marker(self, name: str) -> object | None:
        return object() if name in self._markers else None


def test_conftest_has_no_collection_time_speed_marker_rewrite():

    text = (_TESTS_ROOT / "conftest.py").read_text(encoding="utf-8")

    assert "test_speed_buckets.json" not in text
    assert "_get_measured_speed_marker" not in text
    assert "Expression.compile" not in text


def test_quarantine_requires_owner_expiry_and_issue():
    marker = SimpleNamespace(
        kwargs={"owner": "", "expiry": "2020-01-01", "issue": ""},
    )
    item = SimpleNamespace(
        nodeid="tests/unit/test_example.py::test_case",
        get_closest_marker=lambda name: marker if name == "quarantine" else None,
    )

    errors = validate_markers(item, today=date(2026, 9, 28))

    assert any("owner" in error for error in errors)
    assert any("issue" in error for error in errors)
    assert any("expired" in error for error in errors)


def test_conftest_database_setup_gate_uses_collected_item_markers(monkeypatch: pytest.MonkeyPatch):
    calls = []

    monkeypatch.setattr(benchbox_conftest, "_create_test_databases", lambda: calls.append("created"))
    run = SimpleNamespace(option=SimpleNamespace(collectonly=False))
    collect_only = SimpleNamespace(option=SimpleNamespace(collectonly=True))

    benchbox_conftest.pytest_collection_modifyitems(None, run, [_FakeCollectedItem({"unit", "fast"})])
    assert calls == []

    for markers in ({"database", "fast"}, {"integration", "medium"}):
        calls.clear()
        benchbox_conftest.pytest_collection_modifyitems(None, collect_only, [_FakeCollectedItem(markers)])
        assert calls == []

        benchbox_conftest.pytest_collection_modifyitems(None, run, [_FakeCollectedItem(markers)])
        assert calls == ["created"]


@pytest.mark.parametrize("created", [False, True])
def test_session_removes_only_the_databases_it_created(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, created: bool):
    database = tmp_path / "databases" / "tpch_test.duckdb"
    database.parent.mkdir()
    database.touch()
    monkeypatch.setattr(benchbox_conftest, "__file__", str(tmp_path / "conftest.py"))
    monkeypatch.setattr(benchbox_conftest, "_test_databases_created", created)

    benchbox_conftest.pytest_sessionfinish(None, 0)

    assert database.exists() is not created


def test_unit_integration_and_performance_modules_have_explicit_scope_markers():
    missing: list[str] = []

    for path in _iter_test_modules():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        markers = _top_level_marker_names(path)

        if (
            (rel.startswith("tests/unit/") and "unit" not in markers)
            or (rel.startswith("tests/integration/") and "integration" not in markers)
            or (rel.startswith("tests/performance/") and "performance" not in markers)
        ):
            missing.append(rel)

    assert missing == []


def test_routine_test_modules_have_a_single_top_level_speed_marker():
    missing: list[str] = []
    conflicting: list[tuple[str, list[str]]] = []

    for path in _iter_test_modules():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        markers = _top_level_marker_names(path)
        speed_markers = sorted(markers & _SPEED_MARKERS)

        if len(speed_markers) > 1:
            conflicting.append((rel, speed_markers))
            continue

        if not speed_markers and not {"stress", "live_integration"} & markers:
            missing.append(rel)

    assert missing == []
    assert conflicting == []


def test_persistent_database_fixtures_require_database_or_integration_marker():
    offenders: list[str] = []

    for path in _iter_test_modules():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for test_name, markers, fixture_args in _iter_test_marker_sets_with_fixtures(path):
            persistent_fixtures = sorted(fixture_args & _PERSISTENT_DATABASE_FIXTURES)
            if persistent_fixtures and not {"database", "integration"} & markers:
                offenders.append(f"{rel}::{test_name}: {', '.join(persistent_fixtures)}")

    assert offenders == []


def test_tree_has_no_fast_or_medium_decorators():
    offenders = []
    cache = _get_module_cache()

    for path, data in cache.items():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        if _FAST_MEDIUM_DECORATOR_RE.search(data.text):
            offenders.append(rel)

    assert offenders == []


def test_starrocks_resource_heavy_smoke_stays_in_integration_smoke_lane():
    path = _TESTS_ROOT / "integration" / "platforms" / "test_starrocks_smoke_resource_heavy.py"

    assert path.exists()
    assert "platform_smoke" in _top_level_marker_names(path)


_EXCLUSION_MARKERS = {"slow", "resource_heavy"}


def _exclusion_markers_in(rel: str, text: str) -> set[str]:
    found: set[str] = set()

    def walk(nodes: list[ast.stmt], prefix: tuple[str, ...]) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualified = (*prefix, node.name)
                markers = _decorator_marker_names(node)
                if isinstance(node, ast.ClassDef):
                    markers |= _pytestmark_assignment_names(node.body)
                for marker in sorted(markers & _EXCLUSION_MARKERS):
                    found.add(f"{rel}::{'::'.join(qualified)}@{marker}")
                walk(node.body, qualified)

    walk(ast.parse(text).body, ())
    return found


def _per_test_exclusion_decorators() -> set[str]:
    found: set[str] = set()
    for path, data in _get_module_cache().items():
        if data.top_level_markers & {"fast", "medium"}:
            found |= _exclusion_markers_in(path.relative_to(_REPO_ROOT).as_posix(), data.text)
    return found


def test_class_body_pytestmark_slow_and_resource_heavy_are_caught():
    text = (
        "import pytest\n"
        "class TestA:\n    pytestmark = pytest.mark.slow\n"
        "class TestB:\n    pytestmark = [pytest.mark.unit, pytest.mark.resource_heavy]\n"
        "class TestC:\n    pytestmark = pytest.mark.unit\n"
    )

    assert _exclusion_markers_in("m.py", text) == {"m.py::TestA@slow", "m.py::TestB@resource_heavy"}


def test_no_new_per_test_slow_or_resource_heavy_decorators_in_fast_or_medium_modules():
    found = _per_test_exclusion_decorators()

    assert sorted(found - _INVENTORIED_PER_TEST_EXCLUSIONS) == []
