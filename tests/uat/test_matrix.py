from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.benchmark_registry import CATEGORY_ORDER
from benchbox.core.platform_registry import PlatformRegistry
from tests.uat import compatibility, matrix
from tests.uat.config import load_config, validate_config
from tests.uat.phases import enumerate as enum_phase

pytestmark = pytest.mark.medium

_RELEASE_GATE_CONFIGS_DIR = Path(__file__).parent / "configs"


def _release_gate_config_names() -> tuple[str, ...]:
    return tuple(sorted(path.name for path in _RELEASE_GATE_CONFIGS_DIR.glob("release-gate-*.yaml")))


def test_resolve_platforms_groups_dedupe():
    out = matrix.resolve_platforms(groups=["fast", "sql"])
    assert "duckdb" in out
    assert out.count("duckdb") == 1


def test_resolve_platforms_include_then_exclude():
    out = matrix.resolve_platforms(
        groups=["fast"],
        include=["sqlite"],
        exclude=["duckdb"],
    )
    assert "duckdb" not in out
    assert "sqlite" in out
    assert "datafusion" in out


def test_resolve_platforms_unknown_group():
    with pytest.raises(ValueError, match="Unknown platform group"):
        matrix.resolve_platforms(groups=["nope"])


def test_platform_groups_are_registry_backed():
    assert matrix.PLATFORM_GROUPS["sql"] == matrix.SQL_PLATFORMS
    assert matrix.PLATFORM_GROUPS["native-sql"] == matrix.FAST_NATIVE_PLATFORMS + matrix.SLOW_NATIVE_PLATFORMS
    assert matrix.PLATFORM_GROUPS["docker"] == matrix.DOCKER_PLATFORMS
    assert matrix.PLATFORM_GROUPS["dataframe"] == matrix.DATAFRAME_PLATFORMS
    assert set(matrix.SQL_PLATFORMS).issubset(PlatformRegistry.get_sql_platforms())
    assert set(matrix.PLATFORM_GROUPS["native-sql"]).issubset(PlatformRegistry.get_sql_platforms())
    assert set(matrix.PLATFORM_GROUPS["native-sql"]).isdisjoint(matrix.DOCKER_PLATFORMS)
    assert set(matrix.DOCKER_PLATFORMS).issubset(PlatformRegistry.get_self_hosted_platforms())
    assert tuple(f"{platform}-df" for platform in matrix.UAT_DATAFRAME_PLATFORM_BASES) == matrix.DATAFRAME_PLATFORMS


def test_dataframe_mutation_compatibility_rules_cover_dataframe_group():
    benchmarks = matrix.load_benchmarks()

    for platform in matrix.DATAFRAME_PLATFORMS:
        for benchmark in ("transaction_primitives",):
            rule = compatibility.compatibility_rule_for(platform, benchmark, benchmarks[benchmark])
            assert rule is not None
            assert rule.rule_id == f"uat.compat.{platform}.{benchmark}.benchmark_gate"


def test_native_model_compatibility_rules_cover_fast_native_targets():
    benchmarks = matrix.load_benchmarks()

    for platform in ("datafusion", "clickhouse-local"):
        assert platform in matrix.PLATFORM_GROUPS["fast"]
        for benchmark in ("write_primitives", "transaction_primitives", "ai_primitives"):
            rule = compatibility.compatibility_rule_for(platform, benchmark, benchmarks[benchmark])
            assert rule is not None
            assert rule.rule_id == f"uat.compat.{platform}.{benchmark}.benchmark_gate"


@pytest.mark.parametrize(
    "platform", ["clickhouse-local", "doris", "presto", "singlestore", "spark", "starrocks", "trino", "velox"]
)
def test_vector_search_is_scheduled_on_sql_platforms_without_a_known_failure(platform):
    rule = compatibility.compatibility_rule_for(
        platform,
        "vector_search",
        matrix.load_benchmarks()["vector_search"],
        include_release_gate_runtime_envelopes=True,
        scale=0.01,
    )
    assert rule is None


@pytest.mark.parametrize("platform", ["cedardb", "dask-df"])
@pytest.mark.parametrize("scale", [0.01, 1.0])
def test_unsupported_vector_search_is_not_scheduled(platform, scale):
    rule = compatibility.compatibility_rule_for(
        platform,
        "vector_search",
        matrix.load_benchmarks()["vector_search"],
        include_release_gate_runtime_envelopes=True,
        scale=scale,
    )
    assert rule is not None
    assert rule.rule_id == f"uat.compat.{platform}.vector_search.benchmark_gate"


def test_sqlite_vector_search_is_explicitly_pruned():
    benchmarks = matrix.load_benchmarks()

    rule = compatibility.compatibility_rule_for("sqlite", "vector_search", benchmarks["vector_search"])

    assert rule is not None
    assert rule.rule_id == "uat.compat.sqlite.vector_search.benchmark_gate"
    assert "no SQLite query variant" in rule.reason


def test_clickhouse_local_metadata_acl_is_fail_closed():
    benchmarks = matrix.load_benchmarks()

    rule = compatibility.compatibility_rule_for(
        "clickhouse-local", "metadata_primitives", benchmarks["metadata_primitives"]
    )

    assert rule is not None
    assert rule.rule_id == "uat.compat.clickhouse-local.metadata_primitives.benchmark_gate"
    assert "SHOW USERS" in rule.reason
    assert "clickhouse-local-mode.md" in rule.evidence or "benchmark_gate" in rule.evidence


def test_clickhouse_server_transaction_primitives_is_gated_and_write_primitives_runs():
    benchmarks = matrix.load_benchmarks()

    gated = compatibility.compatibility_rule_for(
        "clickhouse-server", "transaction_primitives", benchmarks["transaction_primitives"]
    )
    assert gated is not None
    assert gated.rule_id == "uat.compat.clickhouse-server.transaction_primitives.benchmark_gate"
    assert "Code 48" in gated.reason

    assert (
        compatibility.compatibility_rule_for("clickhouse-server", "write_primitives", benchmarks["write_primitives"])
        is None
    )


def test_postgresql_write_primitives_is_a_supported_uat_cell():
    benchmarks = matrix.load_benchmarks()
    assert "postgresql" in matrix.DOCKER_PLATFORMS
    rule = compatibility.compatibility_rule_for("postgresql", "write_primitives", benchmarks["write_primitives"])
    assert rule is None, f"postgresql x write_primitives unexpectedly pruned: {rule}"


def test_resolve_benchmarks_categories():
    out = matrix.resolve_benchmarks(groups=["tpc"])
    assert "tpch" in out
    assert "tpcds" in out


def test_resolve_benchmarks_unknown_group():
    with pytest.raises(ValueError, match="Unknown benchmark group"):
        matrix.resolve_benchmarks(groups=["nope"])


def test_category_groups_are_derived_from_registry_order():
    expected = {matrix.category_group_slug(category): (category,) for category in CATEGORY_ORDER}
    expected["all"] = tuple(CATEGORY_ORDER)

    assert expected == matrix.CATEGORY_GROUPS


def test_platform_is_reachable_no_port_assumes_reachable():
    assert matrix.platform_is_reachable("duckdb") is True


def test_platform_is_reachable_uses_cache():
    with patch.object(matrix, "tcp_probe", return_value=False) as probe:
        assert matrix.platform_is_reachable("postgresql") is False
        assert matrix.platform_is_reachable("postgresql") is False
    assert probe.call_count == 1


def test_tcp_probe_unreachable():
    assert matrix.tcp_probe("127.0.0.1", 1, timeout_s=0.5) is False


def test_smoke_scale_for_tpch_uses_min():
    assert matrix.smoke_scale_for("tpch") == 0.01


def test_smoke_scale_for_tpcds_overrides_to_subscale():
    assert matrix.smoke_scale_for("tpcds") == 0.01


def test_filter_scales_by_registry_drops_above_max():
    info = matrix.BenchmarkInfo(
        benchmark_id="x",
        category="X",
        default_scale=1.0,
        min_scale=0.01,
        scale_options=(0.01, 0.1, 1.0),
        supports_dataframe=True,
    )
    out = matrix.filter_scales_by_registry("x", [0.01, 0.1, 1.0, 10.0], info=info)
    assert out == [0.01, 0.1, 1.0]


def test_filter_scales_by_registry_drops_below_min():
    info = matrix.BenchmarkInfo(
        benchmark_id="x",
        category="X",
        default_scale=1.0,
        min_scale=1.0,
        scale_options=(1.0,),
        supports_dataframe=True,
    )
    out = matrix.filter_scales_by_registry("x", [0.01, 0.1, 1.0], info=info)
    assert out == [1.0]


def test_filter_scales_by_registry_empty_options_passes_through():
    info = matrix.BenchmarkInfo(
        benchmark_id="x",
        category="X",
        default_scale=1.0,
        min_scale=None,
        scale_options=(),
        supports_dataframe=True,
    )
    out = matrix.filter_scales_by_registry("x", [0.5, 2.0], info=info)
    assert out == [0.5, 2.0]


def test_missing_benchmarks_from_include_flags_unknown_ids():
    benchmarks = matrix.load_benchmarks()
    out = matrix.missing_benchmarks_from_include(["tpch", "totally_bogus_benchmark_xyz"], benchmarks)
    assert out == ["totally_bogus_benchmark_xyz"]


def test_missing_benchmarks_from_include_dedupes_and_preserves_order():
    benchmarks = matrix.load_benchmarks()
    out = matrix.missing_benchmarks_from_include(["bogus_a", "tpch", "bogus_b", "bogus_a"], benchmarks)
    assert out == ["bogus_a", "bogus_b"]


def test_missing_benchmarks_from_include_empty_when_all_known():
    benchmarks = matrix.load_benchmarks()
    assert matrix.missing_benchmarks_from_include(["tpch", "tpcds"], benchmarks) == []


def test_missing_benchmarks_from_include_matches_resolve_benchmarks_drop():
    benchmarks = matrix.load_benchmarks()
    include = ["tpch", "tpcdi", "totally_bogus_benchmark_xyz"]
    resolved = matrix.resolve_benchmarks(include=include, benchmarks=benchmarks)
    missing = matrix.missing_benchmarks_from_include(include, benchmarks)
    assert set(include) == set(resolved) | set(missing)
    assert set(resolved) & set(missing) == set()
    assert "tpcdi" in resolved


def test_known_platform_ids_covers_curated_groups():
    known = matrix.known_platform_ids()
    assert set(matrix.SQL_PLATFORMS).issubset(known)
    assert set(matrix.DATAFRAME_PLATFORMS).issubset(known)
    assert "duckdb" in known
    assert "polars-df" in known


def test_missing_platforms_from_include_flags_unknown_ids():
    out = matrix.missing_platforms_from_include(["duckdb", "totally_bogus_platform_xyz"])
    assert out == ["totally_bogus_platform_xyz"]


def test_missing_platforms_from_include_dedupes_and_preserves_order():
    out = matrix.missing_platforms_from_include(["bogus_a", "duckdb", "bogus_b", "bogus_a"])
    assert out == ["bogus_a", "bogus_b"]


def test_missing_platforms_from_include_empty_when_all_known():
    assert matrix.missing_platforms_from_include(["duckdb", "polars-df"]) == []


def test_missing_platforms_from_include_matches_resolve_platforms_drop():
    include = ["duckdb", "totally_bogus_platform_xyz"]
    resolved = matrix.resolve_platforms(include=include)
    missing = matrix.missing_platforms_from_include(include)
    assert set(include) == set(resolved) | set(missing)
    assert set(resolved) & set(missing) == set()


def _registry_cfg(payload: dict):
    return validate_config({"name": "matrix-registry-test", **payload})


def test_enumerate_with_pruning_records_registry_missing_benchmark():
    raw = {
        "platforms": {"include": ["duckdb", "sqlite"]},
        "benchmarks": {"include": ["tpch", "totally_bogus_benchmark_xyz"]},
        "scales": {"rungs": [0.01, 0.1]},
    }

    result = enum_phase.enumerate_cells_with_pruning(_registry_cfg(raw))

    assert {c.benchmark for c in result.cells} == {"tpch"}
    missing_rows = [c for c in result.compatibility_pruned if c.rule_id == "benchmark-not-in-registry"]
    assert {(c.platform, c.benchmark, c.scale) for c in missing_rows} == {
        ("duckdb", "totally_bogus_benchmark_xyz", 0.01),
        ("duckdb", "totally_bogus_benchmark_xyz", 0.1),
        ("sqlite", "totally_bogus_benchmark_xyz", 0.01),
        ("sqlite", "totally_bogus_benchmark_xyz", 0.1),
    }
    assert all(c.status == enum_phase.REGISTRY_PRUNE_STATUS for c in missing_rows)
    assert result.candidate_count == len(result.cells) + len(result.compatibility_pruned)


def test_enumerate_with_pruning_records_registry_missing_platform():
    raw = {
        "platforms": {"include": ["duckdb", "totally_bogus_platform_xyz"]},
        "benchmarks": {"include": ["tpch", "tpcds"]},
        "scales": {"rungs": [0.01, 0.1]},
    }

    result = enum_phase.enumerate_cells_with_pruning(_registry_cfg(raw))

    assert {c.platform for c in result.cells} == {"duckdb"}
    missing_rows = [c for c in result.compatibility_pruned if c.rule_id == "platform-not-in-registry"]
    assert {(c.platform, c.benchmark, c.scale) for c in missing_rows} == {
        ("totally_bogus_platform_xyz", "tpch", 0.01),
        ("totally_bogus_platform_xyz", "tpch", 0.1),
        ("totally_bogus_platform_xyz", "tpcds", 0.01),
        ("totally_bogus_platform_xyz", "tpcds", 0.1),
    }
    assert all(c.status == enum_phase.REGISTRY_PRUNE_STATUS for c in missing_rows)
    assert result.candidate_count == len(result.cells) + len(result.compatibility_pruned)


def test_enumerate_with_pruning_records_both_unknown_include_dimensions():
    raw = {
        "platforms": {"include": ["totally_bogus_platform_xyz"]},
        "benchmarks": {"include": ["totally_bogus_benchmark_xyz"]},
        "scales": {"rungs": [0.01]},
    }

    result = enum_phase.enumerate_cells_with_pruning(_registry_cfg(raw))

    assert result.cells == ()
    assert {(row.rule_id, row.platform, row.benchmark, row.scale) for row in result.compatibility_pruned} == {
        ("platform-not-in-registry", "totally_bogus_platform_xyz", "totally_bogus_benchmark_xyz", 0.01),
        ("benchmark-not-in-registry", "totally_bogus_platform_xyz", "totally_bogus_benchmark_xyz", 0.01),
    }


def test_enumerate_with_pruning_records_ladder_pruned_scales():
    raw = {
        "platforms": {"include": ["duckdb"]},
        "benchmarks": {"include": ["tpch"]},
        "scales": {"rungs": [0.01, 50.0]},
    }

    result = enum_phase.enumerate_cells_with_pruning(_registry_cfg(raw))

    assert {c.scale for c in result.cells} == {0.01}
    ladder_rows = [c for c in result.compatibility_pruned if c.rule_id.startswith("uat.ladder.")]
    assert len(ladder_rows) == 1
    row = ladder_rows[0]
    assert (row.platform, row.benchmark, row.scale) == ("duckdb", "tpch", 50.0)
    assert row.status == enum_phase.REGISTRY_PRUNE_STATUS
    assert result.candidate_count == len(result.cells) + len(result.compatibility_pruned)


def test_enumerate_with_pruning_ladder_scale_survives_when_in_registry():
    raw = {
        "platforms": {"include": ["duckdb"]},
        "benchmarks": {"include": ["tpch"]},
        "scales": {"rungs": [0.01, 0.1]},
    }

    result = enum_phase.enumerate_cells_with_pruning(_registry_cfg(raw))

    assert {c.scale for c in result.cells} == {0.01, 0.1}
    assert result.compatibility_pruned == ()


@pytest.mark.parametrize(("benchmark_id", "uncertified"), sorted(matrix.UAT_UNCERTIFIED_SCALES.items()))
def test_load_benchmarks_omits_uat_uncertified_scales(benchmark_id, uncertified):
    from benchbox.core.benchmark_registry import BENCHMARK_METADATA

    registered = {float(s) for s in BENCHMARK_METADATA[benchmark_id]["scale_options"]}
    offered = set(matrix.load_benchmarks()[benchmark_id].scale_options)

    assert offered
    assert offered == registered - set(uncertified)
    assert not offered & set(uncertified)


def test_uat_uncertified_scales_are_registered_scale_options():
    from benchbox.core.benchmark_registry import BENCHMARK_METADATA

    for benchmark, uncertified in matrix.UAT_UNCERTIFIED_SCALES.items():
        assert benchmark in BENCHMARK_METADATA
        registered = {float(s) for s in BENCHMARK_METADATA[benchmark]["scale_options"]}
        assert set(uncertified) <= registered, f"{benchmark} names scales absent from scale_options"


@pytest.mark.parametrize(("benchmark_id", "uncertified"), sorted(matrix.UAT_UNCERTIFIED_SCALES.items()))
def test_enumerate_with_pruning_reports_uat_uncertified_scales_as_not_certified(benchmark_id, uncertified):
    certified = [scale for scale in matrix.load_benchmarks()[benchmark_id].scale_options if scale <= 1.0][:1]
    raw = {
        "platforms": {"include": ["duckdb"]},
        "benchmarks": {"include": [benchmark_id]},
        "scales": {"rungs": [*certified, *uncertified, 50000.0]},
    }

    result = enum_phase.enumerate_cells_with_pruning(_registry_cfg(raw))

    assert {c.scale for c in result.cells} == set(certified)
    ladder_rows = {c.scale: c for c in result.compatibility_pruned if c.rule_id.startswith("uat.ladder.")}
    assert set(ladder_rows) == {*uncertified, 50000.0}
    for scale in uncertified:
        row = ladder_rows[scale]
        assert row.rule_id == f"uat.ladder.{benchmark_id}.scale-not-certified"
        assert row.status == enum_phase.REGISTRY_PRUNE_STATUS
        assert row.reason == (
            f"scale {scale} is a registered scale_option of {benchmark_id} that no UAT run certifies "
            "and was dropped by the UAT uncertified-scale exclusion."
        )
        assert row.evidence == "tests.uat.matrix.UAT_UNCERTIFIED_SCALES"
    unregistered = ladder_rows[50000.0]
    assert unregistered.rule_id == f"uat.ladder.{benchmark_id}.scale-not-in-registry"
    assert "outside" in unregistered.reason


def test_uv_run_argv_native_uses_no_sync():
    assert matrix.uv_run_argv("duckdb") == ["uv", "run", "--no-sync", "--"]


def test_uv_run_argv_extra_uses_extra_flag():
    assert matrix.uv_run_argv("singlestore") == [
        "uv",
        "run",
        "--extra",
        "singlestore",
        "--",
    ]


def test_uv_run_argv_clickhouse_server_uses_canonical_extra():
    assert matrix.uv_run_argv("clickhouse-server") == [
        "uv",
        "run",
        "--extra",
        "clickhouse-server",
        "--",
    ]


def test_benchbox_run_argv_includes_platform_extras():
    argv = matrix.benchbox_run_argv("starrocks", "tpch", 0.01)
    assert "--quiet" in argv
    assert "--platform" in argv and "starrocks" in argv
    assert "--platform-option" in argv
    assert "port=19030" in argv


def test_benchbox_run_argv_can_omit_quiet_for_diagnostics():
    argv = matrix.benchbox_run_argv("duckdb", "tpch", 0.01, quiet=False)
    assert "--quiet" not in argv
    assert argv[argv.index("--phases") + 1] == "load,power"


@pytest.mark.parametrize(
    "platform",
    ["pg-duckdb", "pg-mooncake", "timescaledb", "postgresql"],
)
def test_benchbox_run_argv_defaults_to_external_postgres_credentials(platform):
    argv = matrix.benchbox_run_argv(platform, "tpch", 0.01)
    assert "password=benchbox" not in argv


@pytest.mark.parametrize(
    "platform",
    ["pg-duckdb", "pg-mooncake", "timescaledb", "postgresql"],
)
def test_benchbox_run_argv_includes_local_managed_postgres_password_when_requested(platform):
    argv = matrix.benchbox_run_argv(platform, "tpch", 0.01, local_managed_platform=True)
    assert "--platform-option" in argv
    assert "password=benchbox" in argv


def test_benchbox_run_argv_appends_extra_args():
    argv = matrix.benchbox_run_argv("duckdb", "tpch", 0.01, extra_args=["--tuning", "tuned"])
    assert argv[-2:] == ["--tuning", "tuned"]


def test_benchbox_run_argv_passes_the_cell_limit_as_timeout():
    argv = matrix.benchbox_run_argv("duckdb", "tpch", 0.01, timeout_s=600)
    assert argv[argv.index("--timeout") + 1] == "600"
    assert "--timeout" not in matrix.benchbox_run_argv("duckdb", "tpch", 0.01)


def test_benchbox_run_official_argv_passes_the_cell_limit_as_timeout():
    argv = matrix.benchbox_run_official_argv("duckdb", "tpch", 1.0, phases="power", streams=3, timeout_s=900)
    assert argv[argv.index("--timeout") + 1] == "900"
    assert "--timeout" not in matrix.benchbox_run_official_argv("duckdb", "tpch", 1.0, phases="power", streams=3)


def test_benchbox_run_argv_velox_iterations_one():
    argv = matrix.benchbox_run_argv("velox", "tpch", 0.01)
    iter_idx = argv.index("--iterations")
    opt_idx = argv.index("--platform-option")
    assert iter_idx < opt_idx


def test_benchbox_run_official_argv_includes_quiet_by_default():
    argv = matrix.benchbox_run_official_argv("duckdb", "tpch", 1, phases="throughput", streams=3)
    assert "--quiet" in argv
    assert "--streams" in argv and argv[argv.index("--streams") + 1] == "3"


def test_benchbox_run_official_argv_can_omit_quiet_for_diagnostics():
    argv = matrix.benchbox_run_official_argv(
        "duckdb",
        "tpch",
        1,
        phases="throughput",
        streams=3,
        quiet=False,
    )
    assert "--quiet" not in argv


def _release_gate_platforms() -> set[str]:
    platforms: set[str] = set()
    for name in _release_gate_config_names():
        cfg = load_config(_RELEASE_GATE_CONFIGS_DIR / name)
        platforms.update(matrix.resolve_platforms(groups=cfg.platforms.groups or ()))
    return platforms


def _registry_driver_module(platform: str) -> str | None:
    base = platform[:-3] if platform.endswith("-df") else platform
    meta = PlatformRegistry.get_all_platform_metadata().get(base)
    if not meta:
        return None
    required = [lib for lib in meta.get("libraries", []) if lib.get("required", True)]
    if not required:
        return None
    lib = required[0]
    return lib.get("import_name", lib["name"])


def test_release_gate_platforms_resolve_from_dev_venv_or_have_uv_extra():
    platforms = _release_gate_platforms()
    assert platforms, "release-gate configs resolved to zero platforms; test fixture is broken"

    unresolved = []
    for platform in sorted(platforms):
        if platform in matrix.PLATFORM_UV_EXTRA:
            continue
        module = _registry_driver_module(platform)
        if module is None:
            continue
        if importlib.util.find_spec(module) is None:
            unresolved.append((platform, module))

    assert not unresolved, (
        f"platform(s) have no PLATFORM_UV_EXTRA entry and their driver module is not "
        f"importable from the dev venv: {unresolved} -- add a PLATFORM_UV_EXTRA entry "
        f"(tests/uat/matrix.py) or a dev dependency-group requirement (pyproject.toml)"
    )


def test_probe_platform_reachability_never_touches_the_cache():
    matrix._REACHABILITY_CACHE["postgresql"] = True
    with patch.object(matrix, "tcp_probe", return_value=False) as probe:
        assert matrix.probe_platform_reachability("postgresql") is False
    assert probe.called
    assert matrix._REACHABILITY_CACHE == {"postgresql": True}


def test_platform_is_reachable_still_caches():
    with patch.object(matrix, "tcp_probe", return_value=False) as probe:
        assert matrix.platform_is_reachable("postgresql") is False
        assert matrix.platform_is_reachable("postgresql") is False
    assert probe.call_count == 1
