from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox import TPCDS, TPCH
from benchbox.core.run_service import resolve_configured_compression
from benchbox.utils.datagen_backend import get_default_datagen_backend, resolve_bound_backend, resolve_datagen_backend

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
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
def test_python_api_default_stays_legacy_where_the_cli_default_does(benchmark_class, name: str) -> None:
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
            platform="duckdb",
            benchmark=name,
            benchmark_class=benchmark_class,
            scale_factor=scale,
            queries=None,
            phases=["generate"],
            resolved_mode="data_only",
            capture_plans=False,
            normalized_platform_options={},
            results_dir=tmp_path / "results",
            execution_id="test",
            start_time=0.0,
            anonymize=False,
        )
    instance = captured["benchmark_instance"]
    cli = resolve_datagen_backend(name, requested=None, scale_factor=scale)
    assert cli.backend == "native"
    bound = resolve_bound_backend(instance, captured["config"].options)
    assert bound.is_native
    assert bound.version == cli.backend_version
    assert captured["config"].compress_data is False
