from __future__ import annotations

import functools
import json
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.integration._cli_e2e_utils import run_cli_command
from tests.utilities.session_isolation import own_environment

pytestmark = [pytest.mark.integration, pytest.mark.medium]

pl = pytest.importorskip("polars")


def _bundles(results_dir: Path) -> list[Path]:
    return sorted(path for path in results_dir.glob("*.json") if not path.name.startswith("_"))


def _only_bundle(results_dir: Path) -> dict[str, Any]:
    bundles = _bundles(results_dir)
    assert len(bundles) == 1, bundles
    return json.loads(bundles[0].read_text(encoding="utf-8"))


def _cli_run(tmp_path: Path, platform: str, *args: str, benchmark: str = "tpch", output: str | None = None) -> Any:
    return run_cli_command(
        [
            "run",
            "--platform",
            platform,
            "--benchmark",
            benchmark,
            "--scale",
            "0.01",
            *args,
            "--ignore-memory-warnings",
            "--non-interactive",
            "--output",
            output or str(tmp_path / "out"),
        ],
        env={"BENCHBOX_OUTPUT_DIR": str(tmp_path)},
        timeout=300,
    )


@pytest.mark.parametrize(
    ("engine_args", "requested", "collect_kwargs", "variant"),
    [
        (("--execution-engine", "streaming"), "streaming", {"engine": "streaming"}, "polars-df+streaming"),
        ((), "default", {}, "polars-df"),
    ],
)
def test_cli_polars_run_records_requested_engine_and_collect_kwargs(
    tmp_path: Path,
    tpch_sf001_data: Callable[[Path], str],
    engine_args: tuple[str, ...],
    requested: str,
    collect_kwargs: dict[str, str],
    variant: str,
) -> None:
    result = _cli_run(
        tmp_path,
        "polars-df",
        *engine_args,
        "--queries",
        "6",
        "--phases",
        "generate,load,power",
        output=tpch_sf001_data(tmp_path / "out"),
    )
    assert result.returncode == 0, result.stdout + result.stderr

    bundle = _only_bundle(tmp_path / "results")
    assert bundle["config"]["execution_engine"] == requested
    assert bundle["platform"]["execution_engine"]["requested"] == requested
    assert bundle["platform"]["execution_engine"]["applied_native"]["collect_kwargs"] == collect_kwargs
    assert bundle["platform"]["variant"] == variant


_DEFAULT_RECEIPT = {
    "requested": "default",
    "applied": None,
    "applied_class": None,
    "resolution": "platform_default",
    "observed": "not_captured",
    "observed_source": "none",
}


@pytest.mark.parametrize(("platform", "variant"), [("duckdb", "duckdb"), ("pandas-df", "pandas-df")])
def test_cli_run_on_a_platform_without_engines_records_the_default_receipt(
    tmp_path: Path, tpch_sf001_data: Callable[[Path], str], platform: str, variant: str
) -> None:
    pytest.importorskip("pandas")
    result = _cli_run(
        tmp_path,
        platform,
        "--queries",
        "6",
        "--phases",
        "generate,load,power",
        output=tpch_sf001_data(tmp_path / "out"),
    )
    assert result.returncode == 0, result.stdout + result.stderr

    bundle = _only_bundle(tmp_path / "results")
    assert bundle["config"]["execution_engine"] == "default"
    assert bundle["platform"]["execution_engine"] == _DEFAULT_RECEIPT
    assert bundle["platform"]["variant"] == variant


def test_cli_tuning_init_streaming_profile_then_run_records_the_default_engine(
    tmp_path: Path, tpch_sf001_data: Callable[[Path], str]
) -> None:
    tuning_file = tmp_path / "streaming.yaml"
    init = run_cli_command(
        ["tuning", "init", "--platform", "polars", "--profile", "streaming", "--output", str(tuning_file)],
        env={"BENCHBOX_OUTPUT_DIR": str(tmp_path)},
        timeout=120,
    )
    assert init.returncode == 0, init.stdout + init.stderr
    assert "--execution-engine" in init.stdout
    assert "engine_affinity" not in tuning_file.read_text(encoding="utf-8")

    result = _cli_run(
        tmp_path,
        "polars-df",
        "--tuning",
        str(tuning_file),
        "--queries",
        "6",
        "--phases",
        "generate,load,power",
        output=tpch_sf001_data(tmp_path / "out"),
    )
    assert result.returncode == 0, result.stdout + result.stderr

    bundle = _only_bundle(tmp_path / "results")
    assert bundle["config"]["execution_engine"] == "default"
    assert bundle["platform"]["execution_engine"]["requested"] == "default"
    assert bundle["platform"]["execution_engine"]["resolution"] == "version_default"
    assert bundle["platform"]["variant"] == "polars-df"


@pytest.mark.parametrize("profile", ["optimized", "memory-constrained"])
def test_cli_tuning_init_profile_then_adapter_resolves_the_default_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    from click.testing import CliRunner
    from rich.console import Console

    from benchbox.cli.main import cli
    from benchbox.cli.tuning_runtime import resolve_dataframe_tuning_config
    from benchbox.core.execution_variant import derive_variant_id
    from benchbox.platforms import get_dataframe_adapter

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    own_environment(monkeypatch, ["POLARS_MAX_THREADS", "POLARS_STREAMING_CHUNK_SIZE", "POLARS_IDEAL_MORSEL_SIZE"])
    tuning_file = tmp_path / f"{profile}.yaml"
    init = CliRunner().invoke(
        cli, ["tuning", "init", "--platform", "polars", "--profile", profile, "--output", str(tuning_file)]
    )
    assert init.exit_code == 0, init.output
    assert "--execution-engine" in init.output
    assert "engine_affinity" not in tuning_file.read_text(encoding="utf-8")

    tuning_config = resolve_dataframe_tuning_config(
        platform_name="polars-df",
        mode_name="dataframe",
        tuning_enabled_flag=True,
        use_auto_tuning_flag=False,
        tuning_config_file_path=str(tuning_file),
        console=Console(quiet=True),
        logger=None,
        quiet=True,
    )
    receipt = get_dataframe_adapter("polars-df", tuning_config=tuning_config).get_platform_info()["execution_engine"]

    assert receipt["requested"] == "default"
    assert receipt["resolution"] == "version_default"
    assert derive_variant_id("polars-df", None, receipt["requested"]) == "polars-df"


@contextmanager
def _collect_calls() -> Iterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    original = pl.LazyFrame.collect

    @functools.wraps(original)
    def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return original(self, *args, **kwargs)

    pl.LazyFrame.collect = spy
    try:
        yield calls
    finally:
        pl.LazyFrame.collect = original


@pytest.mark.usefixtures("ample_available_memory")
@pytest.mark.parametrize(("engine", "expected_engines"), [("streaming", {"streaming"}), ("default", set())])
def test_mcp_run_benchmark_records_requested_engine_and_collect_kwargs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, expected_engines: set[str]
) -> None:
    from benchbox.mcp import create_server
    from tests.unit.mcp.public_api import call_tool

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    server = create_server(results_dir=tmp_path / "results", charts_dir=tmp_path / "charts")
    with _collect_calls() as calls:
        response = call_tool(
            server,
            "run_benchmark",
            platform="polars-df",
            benchmark="tpch",
            scale_factor=0.01,
            queries="6",
            phases="load,power",
            execution_engine=engine,
        )
    assert response["mcp_metadata"]["status"] == "completed", response

    assert calls
    assert {call["engine"] for call in calls if "engine" in call} == expected_engines
    bundle = _only_bundle(tmp_path / "results")
    assert bundle["config"]["execution_engine"] == engine
    assert bundle["platform"]["execution_engine"]["requested"] == engine


def test_mcp_run_benchmark_refuses_a_run_that_exceeds_the_available_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.mcp import create_server
    from tests.unit.mcp.public_api import call_tool

    monkeypatch.setattr("benchbox.core.dataframe.capabilities.get_available_memory_gb", lambda: 0.5)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    server = create_server(results_dir=tmp_path / "results", charts_dir=tmp_path / "charts")
    with _collect_calls() as calls:
        response = call_tool(
            server,
            "run_benchmark",
            platform="polars-df",
            benchmark="tpch",
            scale_factor=0.01,
            queries="6",
            phases="load,power",
        )

    assert "mcp_metadata" not in response or response["mcp_metadata"]["status"] != "completed"
    assert "Insufficient memory: 0.5 GB available" in json.dumps(response)
    assert not calls


_STREAMING_TUNING = """execution:
  engine_affinity: streaming
_metadata:
  version: "1.0"
  format: dataframe_tuning
  platform: polars
"""


@pytest.mark.parametrize("source", ["explicit", "tuning_file"])
def test_cli_write_primitives_with_non_default_engine_fails_before_work(tmp_path: Path, source: str) -> None:
    tuning_file = tmp_path / "streaming.yaml"
    tuning_file.write_text(_STREAMING_TUNING, encoding="utf-8")
    engine_args = {
        "explicit": ("--execution-engine", "streaming"),
        "tuning_file": ("--tuning", str(tuning_file)),
    }[source]
    result = _cli_run(tmp_path, "polars-df", *engine_args, benchmark="write_primitives")
    output = result.stdout + result.stderr

    assert result.returncode != 0, output
    assert "write_primitives benchmark does not run its timed DataFrame operations" in " ".join(output.split())
    generated = [path for path in (tmp_path / "out").rglob("*") if path.is_file()]
    assert generated == []


def test_mcp_write_primitives_with_non_default_engine_fails_before_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.mcp import create_server
    from tests.unit.mcp.public_api import call_tool

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    server = create_server(results_dir=tmp_path / "results", charts_dir=tmp_path / "charts")
    response = call_tool(
        server,
        "run_benchmark",
        platform="polars-df",
        benchmark="write_primitives",
        scale_factor=0.01,
        execution_engine="streaming",
    )

    assert "write_primitives benchmark does not run its timed DataFrame operations" in json.dumps(response)
    assert not any(path.is_file() and path.suffix in {".parquet", ".tbl", ".csv"} for path in tmp_path.rglob("*"))
