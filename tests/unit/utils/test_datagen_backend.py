from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.datagen import datagen
from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.main import cli
from benchbox.utils import datagen_backend as datagen_backend_module
from benchbox.utils.datagen_backend import (
    DEFAULT_DATAGEN_BACKENDS,
    LAST_RELEASE_WITH_PYTHON_TPCDI,
    NATIVE_BACKEND_NAME,
    NATIVE_BACKEND_SPECS,
    NATIVE_ONLY_BENCHMARKS,
    NATIVE_SYNTHETIC_BENCHMARKS,
    NATIVE_WHEEL_PLATFORMS,
    TPCDS_DERIVED_BENCHMARKS,
    TPCH_DERIVED_BENCHMARKS,
    VALID_DATAGEN_BACKENDS,
    DatagenBackendError,
    NativeBackendSpec,
    get_default_datagen_backend,
    is_native_module_available,
    manifest_backend_name,
    normalize_datagen_backend,
    resolve_backend_output_dir,
    resolve_datagen_backend,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_valid_backends_exclude_auto() -> None:
    assert VALID_DATAGEN_BACKENDS == ("legacy", "native")
    assert "auto" not in VALID_DATAGEN_BACKENDS


def test_normalize_rejects_auto_and_unknown() -> None:
    assert normalize_datagen_backend("legacy") == "legacy"
    assert normalize_datagen_backend("NATIVE") == "native"
    with pytest.raises(DatagenBackendError, match="not supported"):
        normalize_datagen_backend("auto")
    with pytest.raises(DatagenBackendError, match="Invalid --datagen-backend"):
        normalize_datagen_backend("rust")


def test_tpc_default_backend_is_native_on_wheel_platforms_and_ignores_installed_extras() -> None:
    assert dict(DEFAULT_DATAGEN_BACKENDS) == {
        "tpch": "native",
        "tpcds": "native",
        "tpcdi": "native",
        "ssb": "native",
        "tpch_skew": "native",
        "h2odb": "native",
        "vector_search": "native",
        "flightdata": "native",
        **dict.fromkeys(NATIVE_SYNTHETIC_BENCHMARKS, "native"),
        **dict.fromkeys(DERIVED_TPC_BENCHMARKS, "native"),
    }
    checker = MagicMock(side_effect=AssertionError("default resolution must not probe installed extras"))
    for benchmark in ("tpch", "tpcds", "ssb", "tpch_skew", "h2odb", "vector_search", *NATIVE_SYNTHETIC_BENCHMARKS):
        for system, machine in (("Darwin", "arm64"), ("Linux", "x86_64"), ("Windows", "AMD64")):
            assert get_default_datagen_backend(benchmark, platform_system=system, platform_machine=machine) == "native"
            selection = resolve_datagen_backend(
                benchmark,
                requested=None,
                scale_factor=1.0,
                platform_system=system,
                platform_machine=machine,
                extra_checker=lambda _: True,
                version_resolver=lambda _: "0.1.0",
            )
            assert selection.backend == "native"
            assert selection.source == "default"
    for benchmark in ("nyctaxi", "unknown_bench"):
        assert get_default_datagen_backend(benchmark) == "legacy"
        selection = resolve_datagen_backend(benchmark, requested=None, scale_factor=1.0, extra_checker=checker)
        assert selection.backend == "legacy"
        assert selection.source == "default"
    checker.assert_not_called()


def test_default_backend_stays_legacy_where_no_wheel_exists_and_explicit_native_fails() -> None:
    for system, machine in (("FreeBSD", "arm64"), ("Linux", "riscv64"), ("Linux", "ppc64le"), ("Windows", "x86")):
        for requested in (None, "native"):
            with pytest.raises(DatagenBackendError, match="needs the benchbox-datagen native wheel.*not available"):
                resolve_datagen_backend(
                    "vector_search",
                    requested=requested,
                    scale_factor=1.0,
                    platform_system=system,
                    platform_machine=machine,
                    extra_checker=lambda _: True,
                )
        for benchmark in ("tpch", "tpcds", "ssb", "tpch_skew", "h2odb", *NATIVE_SYNTHETIC_BENCHMARKS):
            assert get_default_datagen_backend(benchmark, platform_system=system, platform_machine=machine) == "legacy"
            selection = resolve_datagen_backend(
                benchmark,
                requested=None,
                scale_factor=1.0,
                platform_system=system,
                platform_machine=machine,
                extra_checker=lambda _: False,
            )
            assert (selection.backend, selection.source) == ("legacy", "default")
            with pytest.raises(DatagenBackendError, match="no published native wheel.*--datagen-backend legacy"):
                resolve_datagen_backend(
                    benchmark,
                    requested="native",
                    scale_factor=1.0,
                    platform_system=system,
                    platform_machine=machine,
                    extra_checker=lambda _: True,
                )


def test_default_backend_stays_legacy_for_tpcds_below_the_floor() -> None:
    kwargs = {"platform_system": "Linux", "platform_machine": "x86_64"}
    assert get_default_datagen_backend("tpcds", scale_factor=0.005, **kwargs) == "legacy"
    assert get_default_datagen_backend("tpcds", scale_factor=0.009, **kwargs) == "native"
    assert get_default_datagen_backend("tpcds", scale_factor=0.01, **kwargs) == "native"
    assert get_default_datagen_backend("tpcds", scale_factor=1.0, **kwargs) == "native"
    with pytest.raises(DatagenBackendError, match="scale_factor >= 0.009"):
        resolve_datagen_backend("tpcds", requested="native", scale_factor=0.005, **kwargs)


def test_core_tpc_backend_stays_native_with_data_organization() -> None:
    kwargs = {"platform_system": "Linux", "platform_machine": "x86_64"}
    for benchmark in ("tpch", "tpcds"):
        selection = resolve_datagen_backend(
            benchmark,
            requested=None,
            scale_factor=1.0,
            data_organization=True,
            extra_checker=lambda _: True,
            **kwargs,
        )
        assert (selection.backend, selection.source) == ("native", "default")


@pytest.mark.parametrize("requested", [None, "native"])
def test_organized_tpcdi_fails_naming_plain_generation_as_the_alternative(requested: str | None) -> None:
    kwargs = {"platform_system": "Linux", "platform_machine": "x86_64", "extra_checker": lambda _: True}
    with pytest.raises(
        DatagenBackendError, match=r"does not support data organization for tpcdi .*plain tpcdi data"
    ) as raised:
        resolve_datagen_backend("tpcdi", requested=requested, scale_factor=3, data_organization=True, **kwargs)
    assert "legacy" not in str(raised.value)
    plain = resolve_datagen_backend("tpcdi", requested=requested, scale_factor=3, **kwargs)
    assert plain.backend == "native"


@pytest.mark.parametrize("scale_factor", [3, 5, 0.01, 0.1, 1.0])
def test_explicit_legacy_tpcdi_is_refused_with_the_last_release_at_every_scale_before_any_package_check(
    scale_factor: float,
) -> None:
    def probe(_module: str) -> bool:
        raise AssertionError("the legacy refusal must come before package checks")

    for organized in (False, True):
        with pytest.raises(
            DatagenBackendError, match=rf"generated by benchbox-datagen only.*{LAST_RELEASE_WITH_PYTHON_TPCDI}"
        ) as raised:
            resolve_datagen_backend(
                "tpcdi",
                requested="legacy",
                scale_factor=scale_factor,
                data_organization=organized,
                extra_checker=probe,
            )
        assert "--datagen-backend native" in str(raised.value)
    assert LAST_RELEASE_WITH_PYTHON_TPCDI == "0.5.1"


def test_tpcdi_never_falls_back_to_legacy_on_an_unsupported_host() -> None:
    for system, machine in (("FreeBSD", "arm64"), ("Linux", "riscv64"), ("Windows", "x86")):
        assert get_default_datagen_backend("tpcdi", platform_system=system, platform_machine=machine) == "native"
        with pytest.raises(DatagenBackendError, match="Run on a supported platform"):
            resolve_datagen_backend(
                "tpcdi",
                requested=None,
                scale_factor=3,
                platform_system=system,
                platform_machine=machine,
                extra_checker=lambda _: True,
            )


@pytest.mark.parametrize("requested", [None, "native", "legacy"])
@pytest.mark.parametrize("width", [0, 65_537, 1_048_576])
def test_vector_widths_outside_the_limit_fail_by_name_on_every_backend(requested: str | None, width: int) -> None:
    with pytest.raises(DatagenBackendError, match=f"supports 1 to 65,536 dimensions, got {width};"):
        resolve_datagen_backend(
            "vector_search",
            requested=requested,
            scale_factor=0.01,
            benchmark_options={"dimensions": width},
            platform_system="Linux",
            platform_machine="x86_64",
            extra_checker=lambda _: True,
        )


@pytest.mark.parametrize("width", [1, 128, 65_536])
def test_vector_widths_within_the_limit_reach_backend_selection(width: int) -> None:
    kwargs = {
        "scale_factor": 0.01,
        "benchmark_options": {"dimensions": width},
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "extra_checker": lambda _: True,
    }
    assert resolve_datagen_backend("vector_search", **kwargs).backend == "native"
    with pytest.raises(DatagenBackendError, match=r"generated by benchbox-datagen only.*after BenchBox 0\.5\.1"):
        resolve_datagen_backend("vector_search", requested="legacy", **kwargs)


def test_official_follows_the_same_default_and_accepts_either_explicit_backend() -> None:
    kwargs = {
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "extra_checker": lambda _: True,
        "version_resolver": lambda _: "0.1.0",
    }
    for benchmark in ("tpch", "tpcds"):
        selection = resolve_datagen_backend(benchmark, requested=None, scale_factor=1.0, **kwargs)
        assert (selection.backend, selection.source) == ("native", "default")
        for backend in ("native", "legacy"):
            explicit = resolve_datagen_backend(benchmark, requested=backend, scale_factor=1.0, **kwargs)
            assert (explicit.backend, explicit.source) == (backend, "explicit")


def test_pyproject_requires_the_library_on_exactly_the_wheel_platforms() -> None:
    import tomllib

    from packaging.markers import Marker
    from packaging.requirements import Requirement

    root = Path(__file__).resolve().parents[3]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert "native-datagen" not in project["project"]["optional-dependencies"]
    requirements = [Requirement(item) for item in project["project"]["dependencies"]]
    (requirement,) = [item for item in requirements if item.name == "benchbox-datagen"]
    assert requirement.marker is not None
    machines = {
        ("darwin", "arm64"): "arm64",
        ("darwin", "x86_64"): "x86_64",
        ("linux", "x86_64"): "x86_64",
        ("linux", "aarch64"): "aarch64",
        ("windows", "amd64"): "AMD64",
        ("windows", "arm64"): "ARM64",
    }
    systems = {"darwin": "darwin", "linux": "linux", "windows": "win32"}
    for system, machine in sorted(machines):
        environment = {
            "sys_platform": systems[system],
            "platform_machine": machines[(system, machine)],
            "platform_python_implementation": "CPython",
        }
        assert requirement.marker.evaluate(environment) is True
    assert set(machines) == set(NATIVE_WHEEL_PLATFORMS)
    for environment in (
        {"sys_platform": "linux", "platform_machine": "riscv64", "platform_python_implementation": "CPython"},
        {"sys_platform": "linux", "platform_machine": "ppc64le", "platform_python_implementation": "CPython"},
        {"sys_platform": "freebsd14", "platform_machine": "amd64", "platform_python_implementation": "CPython"},
        {"sys_platform": "darwin", "platform_machine": "arm64", "platform_python_implementation": "PyPy"},
    ):
        assert Marker(str(requirement.marker)).evaluate(environment) is False


def test_explicit_legacy_always_resolves() -> None:
    selection = resolve_datagen_backend("tpch", requested="legacy", scale_factor=0.01)
    assert selection.backend == "legacy"
    assert selection.source == "explicit"


def test_explicit_native_fails_loudly_for_unsupported_benchmark() -> None:
    with pytest.raises(
        DatagenBackendError, match="does not support --datagen-backend native.*--datagen-backend legacy"
    ):
        resolve_datagen_backend("joinorder", requested="native", scale_factor=1.0)


def test_explicit_native_accepts_tpcds_subscales_down_to_the_floor() -> None:
    for scale in (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 1.5):
        selection = resolve_datagen_backend(
            "tpcds",
            requested="native",
            scale_factor=scale,
            platform_system="Linux",
            platform_machine="x86_64",
            extra_checker=lambda _: True,
            version_resolver=lambda _: "0.1.0",
        )
        assert selection.backend == "native"


def test_explicit_native_fails_loudly_for_tpcds_below_the_floor() -> None:
    with pytest.raises(DatagenBackendError, match="scale_factor >= 0.009.*--datagen-backend legacy"):
        resolve_datagen_backend(
            "tpcds", requested="native", scale_factor=0.005, platform_system="Linux", platform_machine="x86_64"
        )


def test_explicit_native_resolves_on_every_wheel_platform() -> None:
    for system, machine in (
        ("Darwin", "arm64"),
        ("Darwin", "x86_64"),
        ("Linux", "x86_64"),
        ("Linux", "aarch64"),
        ("Windows", "AMD64"),
        ("Windows", "ARM64"),
    ):
        selection = resolve_datagen_backend(
            "tpch",
            requested="native",
            scale_factor=1.0,
            platform_system=system,
            platform_machine=machine,
            extra_checker=lambda _: True,
            version_resolver=lambda _: "0.1.0",
        )
        assert selection.backend == "native"
        assert selection.mechanism == NATIVE_BACKEND_NAME


def test_explicit_native_fails_loudly_on_unsupported_platform() -> None:
    with pytest.raises(DatagenBackendError, match="not supported on freebsd.*--datagen-backend legacy"):
        resolve_datagen_backend(
            "tpch",
            requested="native",
            scale_factor=1.0,
            platform_system="FreeBSD",
            platform_machine="arm64",
            extra_checker=lambda _: True,
        )


def test_explicit_native_fails_loudly_on_a_platform_with_a_windows_system_and_linux_machine() -> None:
    with pytest.raises(DatagenBackendError, match="not supported on windows aarch64"):
        resolve_datagen_backend(
            "tpch",
            requested="native",
            scale_factor=1.0,
            platform_system="Windows",
            platform_machine="aarch64",
            extra_checker=lambda _: True,
        )


def test_tpcdi_is_native_only() -> None:
    for system, machine in (("Darwin", "arm64"), ("Linux", "x86_64"), ("Windows", "AMD64")):
        assert get_default_datagen_backend("tpcdi", platform_system=system, platform_machine=machine) == "native"
    spec = NATIVE_BACKEND_SPECS["tpcdi"]
    assert spec.implemented is True and spec.required_package == "benchbox-datagen"
    assert "tpcdi" in NATIVE_ONLY_BENCHMARKS


def test_unimplemented_adapter_errors_before_suggesting_a_reinstall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        datagen_backend_module,
        "NATIVE_BACKEND_SPECS",
        MappingProxyType(
            {
                "tpch": NativeBackendSpec(
                    benchmark="tpch",
                    mechanism="benchbox-datagen",
                    implemented=False,
                    required_module="benchbox_datagen",
                    required_package="benchbox-datagen",
                    wheel_platforms=NATIVE_WHEEL_PLATFORMS,
                )
            }
        ),
    )
    with pytest.raises(
        DatagenBackendError, match="not enabled in this build yet.*--datagen-backend legacy"
    ) as exc_info:
        resolve_datagen_backend(
            "tpch",
            requested="native",
            scale_factor=1.0,
            platform_system="Linux",
            platform_machine="x86_64",
            extra_checker=lambda _: False,
        )
    assert "Reinstall" not in str(exc_info.value)


def test_tpc_benchmarks_are_implemented_on_the_benchbox_datagen_library() -> None:
    for benchmark in ("tpch", "tpcds"):
        spec = NATIVE_BACKEND_SPECS[benchmark]
        assert spec.implemented is True
        assert spec.mechanism == NATIVE_BACKEND_NAME == "benchbox-datagen"
        assert spec.required_module == "benchbox_datagen"
        assert spec.required_package == "benchbox-datagen"
        assert spec.wheel_platforms == NATIVE_WHEEL_PLATFORMS
    assert NATIVE_BACKEND_SPECS["tpch"].min_scale_factor is None
    from benchbox.core.tpcds.compliance import TPCDS_MIN_SUBSCALE

    assert NATIVE_BACKEND_SPECS["tpcds"].min_scale_factor == TPCDS_MIN_SUBSCALE


def test_native_fails_loudly_when_package_missing_and_succeeds_when_present() -> None:
    with pytest.raises(
        DatagenBackendError, match="requires the 'benchbox-datagen' package.*--datagen-backend legacy"
    ) as exc_info:
        resolve_datagen_backend(
            "tpch",
            requested="native",
            scale_factor=1.0,
            platform_system="Linux",
            platform_machine="x86_64",
            extra_checker=lambda _: False,
        )
    assert "extra" not in str(exc_info.value)

    selection = resolve_datagen_backend(
        "tpch",
        requested="native",
        scale_factor=1.0,
        platform_system="Darwin",
        platform_machine="arm64",
        extra_checker=lambda module: module == "benchbox_datagen",
        version_resolver=lambda package: "0.1.0" if package == "benchbox-datagen" else None,
    )
    assert selection.backend == "native"
    assert selection.source == "explicit"
    assert selection.mechanism == "benchbox-datagen"
    assert selection.backend_version == "0.1.0"


def test_native_module_availability_requires_module_and_installed_package() -> None:
    assert is_native_module_available("json") is True
    assert is_native_module_available("no_such_module_for_benchbox") is False
    assert is_native_module_available("json", package_name="no-such-distribution-for-benchbox") is False


def test_manifest_backend_name_maps_native_to_the_library_name() -> None:
    assert manifest_backend_name("native") == "benchbox-datagen"
    assert manifest_backend_name("NATIVE") == "benchbox-datagen"
    assert manifest_backend_name("benchbox-datagen") == "benchbox-datagen"
    assert manifest_backend_name("legacy") == "legacy"
    assert manifest_backend_name(None) is None


def test_resolve_backend_output_dir_isolates_non_identical_backends(tmp_path: Path) -> None:
    from benchbox.utils.datagen_contract import registry_output_stamp
    from benchbox.utils.datagen_version import current_datagen_stamp, manifest_datagen_is_current

    shared = tmp_path / "datagen" / "tpch_sf1"
    assert resolve_backend_output_dir(shared, "tpch", backend="legacy", scale_factor=1.0) == shared

    cases = [
        ("tpch", 0.1, None, True),
        ("tpch", 0.1, "benchbox-pyarrow-streaming-v2", True),
        ("tpch", 0.1, "benchbox-duckdb-streaming+benchbox-pyarrow-streaming", True),
        ("tpch", 0.1, "benchbox-datagen-0", False),
        ("tpch", 100.0, None, False),
        ("tpch", 0.015, None, False),
        ("tpcds", 1.0, None, True),
        ("tpcds", 100.0, None, False),
        ("tpch_skew", 0.01, None, False),
        ("h2odb", 0.01, None, False),
    ]
    for benchmark, sf, parquet_writer, expect_shared in cases:
        base = tmp_path / "datagen" / f"{benchmark}_sf{sf:g}"
        resolved = resolve_backend_output_dir(
            base,
            benchmark,
            backend="native",
            scale_factor=sf,
            parquet_writer=parquet_writer,
        )
        assert (resolved == base) is expect_shared
        if not expect_shared:
            assert resolved == tmp_path / "datagen" / f"{benchmark}_sf{sf:g}__backend_native"

        manifest: dict[str, object] = {
            "benchmark": benchmark,
            "scale_factor": sf,
            "formats": ["tbl", "parquet"] if parquet_writer else ["tbl"],
            **current_datagen_stamp(
                benchmark,
                backend="native",
                backend_version="1.0.0",
                output_stamp=registry_output_stamp(benchmark, sf, "1.0.0"),
            ),
        }
        if parquet_writer is not None:
            manifest["parquet_writer"] = parquet_writer
        assert manifest_datagen_is_current(manifest, benchmark=benchmark, expected_backend="legacy") is expect_shared


def test_orchestrator_output_root_isolates_non_identical_native_backend(tmp_path: Path) -> None:
    from benchbox.cli.benchmarks import BenchmarkConfig
    from benchbox.cli.orchestrator import BenchmarkOrchestrator

    orchestrator = BenchmarkOrchestrator(base_dir=str(tmp_path))

    class _FakeBenchmark:
        output_dir = None

    native_sf100 = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=100.0,
        options={"datagen_backend": "native"},
    )
    local_root = orchestrator._resolve_output_root(native_sf100, _FakeBenchmark(), None)
    assert isinstance(local_root, str)
    assert Path(local_root).name.endswith("__backend_native")

    native_sf1 = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.1,
        options={"datagen_backend": "native"},
    )
    shared_root = orchestrator._resolve_output_root(native_sf1, _FakeBenchmark(), None)
    assert isinstance(shared_root, str)
    assert not Path(shared_root).name.endswith("__backend_native")

    orchestrator.set_custom_output_dir("s3://example-bucket/benchbox-staging")
    cloud_root = orchestrator._resolve_custom_output_root(native_sf100, _FakeBenchmark(), {})
    assert cloud_root.name.endswith("__backend_native")


def test_cli_datagen_rejects_auto_and_forwards_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    import click

    from benchbox.cli.commands import datagen as datagen_module

    runner = CliRunner()
    bad = runner.invoke(datagen, ["--benchmark", "tpch", "--scale", "0.01", "--datagen-backend", "auto"])
    assert bad.exit_code == ExitCode.USAGE
    assert "auto" in bad.output

    captured: dict[str, object] = {}

    @click.command("run")
    def _stub_run(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(datagen_module, "run", _stub_run)
    good = runner.invoke(datagen, ["--benchmark", "tpch", "--scale", "0.01", "--datagen-backend", "legacy"])
    assert good.exit_code == 0, good.output
    assert captured["datagen_backend"] == "legacy"


def test_dryrun_preview_preserves_explicit_datagen_backend_and_omits_default() -> None:
    from io import StringIO

    from rich.console import Console

    from benchbox.cli.benchmarks import BenchmarkConfig
    from benchbox.cli.dryrun import display_interactive_preview
    from benchbox.core.config import DatabaseConfig

    db_cfg = DatabaseConfig(type="duckdb", name="duckdb")

    explicit_buf = StringIO()
    display_interactive_preview(
        database_config=db_cfg,
        benchmark_config=BenchmarkConfig(
            name="tpch",
            display_name="TPC-H",
            scale_factor=0.01,
            options={"datagen_backend": "legacy", "datagen_backend_explicit": True},
        ),
        phases=["generate"],
        tuning="notuning",
        console_obj=Console(file=explicit_buf, force_terminal=False, width=160),
    )
    assert "--datagen-backend legacy" in explicit_buf.getvalue()

    default_buf = StringIO()
    display_interactive_preview(
        database_config=db_cfg,
        benchmark_config=BenchmarkConfig(
            name="tpch",
            display_name="TPC-H",
            scale_factor=0.01,
            options={"datagen_backend": "legacy"},
        ),
        phases=["generate"],
        tuning="notuning",
        console_obj=Console(file=default_buf, force_terminal=False, width=160),
    )
    assert "--datagen-backend" not in default_buf.getvalue()


def test_cli_run_rejects_unsupported_native_backend() -> None:
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "run",
            "--benchmark",
            "joinorder",
            "--scale",
            "0.01",
            "--phases",
            "generate",
            "--datagen-backend",
            "native",
            "--non-interactive",
            "--no-progress",
        ],
    )
    assert result.exit_code == ExitCode.USAGE
    assert "does not support --datagen-backend native" in result.output


@pytest.mark.parametrize(
    ("system", "libc", "expected"),
    [
        ("Linux", ("glibc", "2.17"), "legacy"),
        ("Linux", ("glibc", "2.27"), "legacy"),
        ("Linux", ("glibc", "2.28"), "native"),
        ("Linux", ("glibc", "2.39"), "native"),
        ("Linux", ("", ""), "native"),
        ("Darwin", ("", ""), "native"),
    ],
)
def test_default_backend_stays_legacy_on_glibc_older_than_the_wheel_baseline(
    system: str, libc: tuple[str, str], expected: str
) -> None:
    machine = "x86_64" if system == "Linux" else "arm64"
    assert (
        get_default_datagen_backend("tpch", platform_system=system, platform_machine=machine, platform_libc=libc)
        == expected
    )


DERIVED_TPC_BENCHMARKS = (*TPCH_DERIVED_BENCHMARKS, *TPCDS_DERIVED_BENCHMARKS)


def test_derived_tpc_consumers_share_the_tpc_specs() -> None:
    assert set(DERIVED_TPC_BENCHMARKS) == {
        "tpchavoc",
        "read_primitives",
        "write_primitives",
        "transaction_primitives",
        "datavault",
        "ai_primitives",
        "tpcds_obt",
    }
    for benchmark in TPCH_DERIVED_BENCHMARKS:
        assert NATIVE_BACKEND_SPECS[benchmark].min_scale_factor == NATIVE_BACKEND_SPECS["tpch"].min_scale_factor
    for benchmark in TPCDS_DERIVED_BENCHMARKS:
        assert NATIVE_BACKEND_SPECS[benchmark].min_scale_factor == NATIVE_BACKEND_SPECS["tpcds"].min_scale_factor
    for benchmark in DERIVED_TPC_BENCHMARKS:
        assert NATIVE_BACKEND_SPECS[benchmark].implemented is True
        assert get_default_datagen_backend(benchmark, platform_system="Linux", platform_machine="x86_64") == "native"
        assert (
            resolve_datagen_backend(
                benchmark,
                requested="native",
                scale_factor=1.0,
                platform_system="Linux",
                platform_machine="x86_64",
                extra_checker=lambda _: True,
                version_resolver=lambda _: "0.1.0",
            ).backend
            == "native"
        )
        if benchmark in NATIVE_ONLY_BENCHMARKS:
            with pytest.raises(DatagenBackendError, match="generated by benchbox-datagen only"):
                resolve_datagen_backend(benchmark, requested="legacy", scale_factor=1.0)
        else:
            assert resolve_datagen_backend(benchmark, requested="legacy", scale_factor=1.0).backend == "legacy"


@pytest.mark.parametrize(("scale", "expected"), [(0.01, "native"), (0.09, "native"), (0.1, "legacy"), (1.0, "legacy")])
def test_flightdata_defaults_to_native_only_where_the_corpus_is_synthetic(scale: float, expected: str) -> None:
    backend = get_default_datagen_backend(
        "flightdata", scale_factor=scale, platform_system="Linux", platform_machine="x86_64", platform_libc=("", "")
    )
    assert backend == expected


def test_nyctaxi_never_defaults_to_native_because_its_source_is_the_tlc_download() -> None:
    assert get_default_datagen_backend("nyctaxi", scale_factor=0.01) == "legacy"
    assert resolve_datagen_backend("nyctaxi", requested=None, scale_factor=0.01).backend == "legacy"


def test_explicit_native_is_refused_where_nyctaxi_and_flightdata_download_real_data() -> None:
    with pytest.raises(DatagenBackendError, match="downloads real data"):
        resolve_datagen_backend("nyctaxi", requested="native", scale_factor=0.01)
    with pytest.raises(DatagenBackendError, match="downloads real data"):
        resolve_datagen_backend("flightdata", requested="native", scale_factor=1.0)
