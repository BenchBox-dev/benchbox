from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox import TPCDS, TPCDSOBT, TPCH, DataVault, ReadPrimitives, TPCHavoc, TransactionPrimitives, WritePrimitives
from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark
from benchbox.core.datavault.benchmark import DataVaultBenchmark
from benchbox.core.run_service import resolve_configured_compression
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.utils.datagen_backend import get_default_datagen_backend, resolve_bound_backend, resolve_datagen_backend
from benchbox.utils.native_datagen import bind_datagen_backend

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.mark.parametrize(("benchmark_class", "name", "scale"), [(TPCH, "tpch", 0.01), (TPCDS, "tpcds", 1.0)])
def test_python_api_default_matches_the_cli_default(benchmark_class, name: str, scale: float) -> None:
    cli = resolve_datagen_backend(name, requested=None, scale_factor=scale)
    api = benchmark_class(scale_factor=scale)
    bound = resolve_bound_backend(api)
    assert cli.backend == "native"
    assert bound.is_native
    assert bound.version == cli.backend_version


@pytest.mark.parametrize(("benchmark_class", "name"), [(TPCH, "tpch"), (TPCDS, "tpcds")])
def test_python_api_official_default_is_native_like_the_cli(benchmark_class, name: str) -> None:
    official = benchmark_class(scale_factor=1.0, official=True)
    assert resolve_bound_backend(official).is_native
    assert resolve_datagen_backend(name, requested=None, scale_factor=1.0).backend == "native"


@pytest.mark.parametrize(("benchmark_class", "name"), [(TPCH, "tpch"), (TPCDS, "tpcds")])
def test_python_api_stays_legacy_with_compression(benchmark_class, name: str) -> None:
    compressed = benchmark_class(scale_factor=1.0, compress_data=True, compression_type="zstd")
    assert not resolve_bound_backend(compressed).is_native
    assert resolve_datagen_backend(name, requested=None, scale_factor=1.0, compression=True).backend == "legacy"


@pytest.mark.parametrize(("benchmark_class", "name"), [(TPCH, "tpch"), (TPCDS, "tpcds")])
def test_python_api_default_stays_legacy_with_data_organization(benchmark_class, name: str) -> None:
    organized = benchmark_class(scale_factor=1.0, data_organization=object())
    assert not resolve_bound_backend(organized).is_native
    assert resolve_datagen_backend(name, requested=None, scale_factor=1.0, data_organization=True).backend == "legacy"


def test_tpcds_maintenance_with_the_default_backend_is_native() -> None:
    tpcds = TPCDS(scale_factor=1.0)
    assert resolve_bound_backend(tpcds._impl).is_native
    assert (
        get_default_datagen_backend("tpcds", scale_factor=1.0, platform_system="Linux", platform_machine="x86_64")
        == "native"
    )


@pytest.mark.parametrize(("benchmark_class", "name", "scale"), [(TPCH, "tpch", 0.01), (TPCDS, "tpcds", 1.0)])
def test_mcp_run_uses_the_cli_default_and_drops_configured_compression(
    benchmark_class, name: str, scale: float, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core import run_service
    from benchbox.mcp.tools import benchmark as mcp_benchmark

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("BENCHBOX_NO_COMPRESSION", raising=False)
    assert resolve_configured_compression()[0] is True

    captured: dict[str, object] = {}

    class _Stop(Exception):
        pass

    def fake_execute_run(**kwargs: object) -> None:
        captured.update(kwargs)
        raise _Stop

    monkeypatch.setattr(run_service, "execute_run", fake_execute_run)
    with pytest.raises(_Stop):
        mcp_benchmark._execute_mcp_run_via_core(
            mcp_benchmark.MCPRunRequest(
                platform="duckdb",
                benchmark=name,
                scale_factor=scale,
                results_dir=tmp_path / "results",
                anonymize=False,
            ),
            mcp_benchmark.MCPResolvedRun(
                benchmark_class=benchmark_class,
                phases=["generate"],
                resolved_mode="data_only",
                platform_options={},
                execution_id="test",
                start_time=0.0,
            ),
        )
    instance = captured["benchmark_instance"]
    cli = resolve_datagen_backend(name, requested=None, scale_factor=scale)
    assert cli.backend == "native"
    bound = resolve_bound_backend(instance, captured["config"].options)
    assert bound.is_native
    assert bound.version == cli.backend_version
    assert captured["config"].compress_data is False


DERIVED = [
    (TPCHavoc, "tpchavoc", 0.01),
    (ReadPrimitives, "read_primitives", 0.01),
    (WritePrimitives, "write_primitives", 0.01),
    (TransactionPrimitives, "transaction_primitives", 0.01),
    (DataVault, "datavault", 0.01),
    (TPCDSOBT, "tpcds_obt", 1.0),
]


@pytest.mark.parametrize(("benchmark_class", "name", "scale"), DERIVED)
def test_derived_consumers_resolve_the_cli_default_on_the_python_api(benchmark_class, name: str, scale: float) -> None:
    cli = resolve_datagen_backend(name, requested=None, scale_factor=scale)
    api = benchmark_class(scale_factor=scale)
    bound = resolve_bound_backend(api)
    assert cli.backend == "native"
    assert bound.is_native
    assert bound.version == cli.backend_version
    assert resolve_bound_backend(api._impl).is_native


@pytest.mark.parametrize(("benchmark_class", "name", "scale"), [row for row in DERIVED if row[1] != "tpcds_obt"])
def test_derived_consumers_stay_legacy_with_compression_like_the_cli(benchmark_class, name: str, scale: float) -> None:
    compressed = benchmark_class(scale_factor=scale, compress_data=True, compression_type="zstd")
    assert not resolve_bound_backend(compressed).is_native
    assert resolve_datagen_backend(name, requested=None, scale_factor=scale, compression=True).backend == "legacy"


@pytest.mark.parametrize(
    ("benchmark_class", "scale"), [(ReadPrimitives, 0.01), (WritePrimitives, 0.01), (TransactionPrimitives, 0.01)]
)
def test_explicit_legacy_binding_reaches_the_nested_tpch_generator(benchmark_class, scale: float) -> None:
    benchmark = benchmark_class(scale_factor=scale)
    assert benchmark._impl.data_generator.tpch_generator.uses_native_datagen
    bind_datagen_backend(benchmark, "legacy", None)
    generator = benchmark._impl.data_generator.tpch_generator
    assert not generator.uses_native_datagen
    assert resolve_bound_backend(generator).name == "legacy"


def test_datavault_source_generator_and_query_manager_follow_the_binding() -> None:
    default = DataVaultBenchmark(scale_factor=0.01)
    assert default.tpch_generator.uses_native_datagen
    assert default.query_manager._param_generator.uses_native_datagen
    legacy = DataVaultBenchmark(scale_factor=0.01)
    bind_datagen_backend(legacy, "legacy", None)
    assert not legacy.tpch_generator.uses_native_datagen
    assert not legacy.query_manager._param_generator.uses_native_datagen


def test_ai_primitives_binds_the_tpch_data_it_writes_to_its_own_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []

    def fake_generate(self: TPCHBenchmark) -> list[Path]:
        seen.append(resolve_bound_backend(self).name)
        self.tables = {}
        return []

    monkeypatch.setattr(TPCHBenchmark, "generate_data", fake_generate)
    default = AIPrimitivesBenchmark(scale_factor=0.01)
    assert resolve_bound_backend(default).is_native
    default.generate_data()
    legacy = AIPrimitivesBenchmark(scale_factor=0.01)
    bind_datagen_backend(legacy, "legacy", None)
    legacy.generate_data()
    assert seen == ["native", "legacy"]


def test_tpch_skew_keeps_the_legacy_default_and_base_generator() -> None:
    from benchbox.core.tpch_skew.benchmark import TPCHSkewBenchmark

    skew = TPCHSkewBenchmark(scale_factor=0.01)
    assert not resolve_bound_backend(skew).is_native
    assert not skew.query_manager.uses_native_datagen


def test_tpcds_obt_query_manager_follows_the_bound_backend_and_records_native_provenance() -> None:
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpcds_obt.queries import TPCDSOBTQueryManager
    from benchbox.utils.query_generation import resolve_query_generator_provenance

    assert not TPCDSOBTQueryManager().uses_native_datagen
    native = TPCDSOBTBenchmark(scale_factor=1.0)
    assert native.query_manager.uses_native_datagen
    assert resolve_query_generator_provenance(native) is None
    native.query_manager.drawn_parameters(1, seed=3, scale_factor=1.0)
    provenance = resolve_query_generator_provenance(native)
    assert provenance is not None and provenance["name"] == "benchbox-datagen"
    legacy = TPCDSOBTBenchmark(scale_factor=1.0)
    bind_datagen_backend(legacy, "legacy", None)
    assert not legacy.query_manager.uses_native_datagen
    assert resolve_query_generator_provenance(legacy) is None


def test_datavault_query_manager_receives_the_run_seed() -> None:
    seeded = DataVaultBenchmark(scale_factor=0.01, seed=11)
    assert seeded.query_manager._param_generator.seed == 11
    assert DataVaultBenchmark(scale_factor=0.01).query_manager._param_generator.seed is None


def test_tpch_dataframe_overrides_follow_the_bound_backend_not_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from benchbox.platforms.dataframe.benchmark_mixin import BenchmarkExecutionMixin

    seen: list[str | None] = []

    def fake_overrides(seed, scale_factor, stream_id, backend=None, *, qgen=None):
        seen.append(backend)
        from contextlib import nullcontext

        return nullcontext()

    monkeypatch.setattr("benchbox.core.tpch.dataframe_queries.seeded_parameter_overrides", fake_overrides)
    config = SimpleNamespace(name="tpchavoc", options={}, scale_factor=0.01)
    BenchmarkExecutionMixin._stream_parameter_scope(config, 0, None)
    legacy = TPCHBenchmark(scale_factor=0.01)
    bind_datagen_backend(legacy, "legacy", None)
    BenchmarkExecutionMixin._stream_parameter_scope(config, 0, legacy)
    native = TPCHBenchmark(scale_factor=0.01)
    BenchmarkExecutionMixin._stream_parameter_scope(config, 0, native)
    assert seen == ["legacy", "legacy", "native"]
