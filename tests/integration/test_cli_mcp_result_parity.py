from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.integration._cli_e2e_utils import run_cli_command

pytestmark = [pytest.mark.integration, pytest.mark.medium, pytest.mark.timeout(300)]

SEED = 7
QUERY = "6"


def _only_bundle(results_dir: Path) -> dict[str, Any]:
    bundles = sorted(path for path in results_dir.glob("*.json") if not path.name.startswith("_"))
    assert len(bundles) == 1, bundles
    return json.loads(bundles[0].read_text(encoding="utf-8"))


def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str | None) -> None:
    home = tmp_path / "home"
    (home / ".benchbox").mkdir(parents=True)
    if config is not None:
        (home / ".benchbox" / "config.yaml").write_text(config, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("BENCHBOX_NO_COMPRESSION", raising=False)


def _cli_bundle(tmp_path: Path, platform: str) -> dict[str, Any]:
    dataframe_flags = ["--ignore-memory-warnings"] if platform.endswith("-df") else []
    result = run_cli_command(
        [
            "run",
            "--platform",
            platform,
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--phases",
            "load,power",
            "--queries",
            QUERY,
            "--seed",
            str(SEED),
            *dataframe_flags,
            "--non-interactive",
            "--output",
            str(tmp_path / "cli_out"),
        ],
        env={"BENCHBOX_OUTPUT_DIR": str(tmp_path / "cli_runs")},
        home=tmp_path / "home",
        timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return _only_bundle(tmp_path / "cli_runs" / "results")


def _mcp_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str) -> dict[str, Any]:
    from benchbox.mcp.tools import benchmark as benchmark_tools

    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "mcp_runs"))
    results_dir = tmp_path / "mcp_results"
    response = benchmark_tools._run_benchmark_impl(
        benchmark_tools.MCPRunRequest(
            platform=platform,
            benchmark="tpch",
            scale_factor=0.01,
            queries=QUERY,
            phases="load,power",
            mode="sql" if platform == "duckdb" else None,
            seed=SEED,
            results_dir=results_dir,
            anonymize=False,
        )
    )
    assert response.get("mcp_metadata", {}).get("status") == "completed", response
    return _only_bundle(results_dir)


@pytest.mark.parametrize(
    ("saved_config", "expected_compression"),
    [
        (None, {"type": "zstd", "level": None}),
        ("output:\n  compression:\n    enabled: false\n", {"type": "none", "level": None}),
    ],
    ids=["shipped-defaults", "compression-disabled-in-saved-config"],
)
def test_cli_and_mcp_record_the_same_config_block_for_the_same_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_config: str | None, expected_compression: dict[str, Any]
) -> None:
    _isolated_home(tmp_path, monkeypatch, saved_config)
    cli = _cli_bundle(tmp_path, "duckdb")
    mcp = _mcp_bundle(tmp_path, monkeypatch, "duckdb")

    assert cli["config"]["compression"] == expected_compression
    assert mcp["config"] == cli["config"]
    assert mcp["platform"]["config"]["memory_limit"] == cli["platform"]["config"]["memory_limit"]


@pytest.mark.usefixtures("ample_available_memory")
@pytest.mark.parametrize("platform", ["polars-df"])
def test_dataframe_runs_record_host_load_samples_from_both_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    pytest.importorskip("psutil")
    pytest.importorskip("polars")
    _isolated_home(tmp_path, monkeypatch, None)

    for bundle in (_cli_bundle(tmp_path, platform), _mcp_bundle(tmp_path, monkeypatch, platform)):
        host_load = bundle["environment"]["host_load"]
        for point in ("start", "end"):
            assert host_load[point]["load_average"] is not None
            assert host_load[point]["memory_available_mb"] is not None
            assert host_load[point]["sampled_at"] is not None
        assert host_load["start"]["sampled_at"] <= host_load["end"]["sampled_at"]


@pytest.mark.usefixtures("ample_available_memory")
@pytest.mark.parametrize("platform", ["duckdb", "polars-df"])
def test_current_cli_and_mcp_bundles_with_compression_disabled_compare_as_the_same_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    if platform == "polars-df":
        pytest.importorskip("polars")
    _isolated_home(tmp_path, monkeypatch, "output:\n  compression:\n    enabled: false\n")
    cli_path = _write_bundle(tmp_path / "cli.json", _cli_bundle(tmp_path, platform))
    mcp_path = _write_bundle(tmp_path / "mcp.json", _mcp_bundle(tmp_path, monkeypatch, platform))

    result = run_cli_command(["compare", str(cli_path), str(mcp_path)], home=tmp_path / "home")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "run configuration capture" not in " ".join((result.stdout + result.stderr).split())


def test_mcp_bundle_with_no_recorded_config_and_no_capture_marker_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated_home(tmp_path, monkeypatch, "output:\n  compression:\n    enabled: false\n")
    cli = _cli_bundle(tmp_path, "duckdb")
    mcp = _mcp_bundle(tmp_path, monkeypatch, "duckdb")
    mcp["config"].pop("compression", None)
    mcp["config"].pop("platform_options", None)
    del mcp["execution"]["config_capture"]

    result = run_cli_command(
        [
            "compare",
            str(_write_bundle(tmp_path / "cli.json", cli)),
            str(_write_bundle(tmp_path / "mcp.json", mcp)),
        ],
        home=tmp_path / "home",
    )

    assert result.returncode == 4, result.stdout + result.stderr
    assert "run configuration capture differs" in " ".join((result.stdout + result.stderr).split())


def _write_bundle(path: Path, bundle: dict[str, Any]) -> Path:
    path.write_text(json.dumps(bundle), encoding="utf-8")
    return path
