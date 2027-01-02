from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.results.comparison_modes import IncomparableModesError, require_comparable_modes
from benchbox.core.results.loader import load_result_file

pytestmark = [pytest.mark.integration, pytest.mark.medium, pytest.mark.tpch]


def _run(monkeypatch: pytest.MonkeyPatch, output_dir: Path, platform: str, *flags: str) -> tuple[Any, dict[str, Any]]:
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(output_dir))
    monkeypatch.setenv("BENCHBOX_MIN_FREE_DISK_PERCENT", "0")
    monkeypatch.delenv("BENCHBOX_RESULTS_DIR", raising=False)
    monkeypatch.delenv("BENCHBOX_FETCH_MODE", raising=False)
    invocation = CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            platform,
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--queries",
            "1,6",
            "--phases",
            "power",
            "--non-interactive",
            *flags,
        ],
    )
    assert invocation.exit_code == 0, invocation.output
    (bundle_path,) = [path for path in (output_dir / "results").glob("*.json") if not path.name.endswith(".plans.json")]
    return load_result_file(bundle_path)


def test_duckdb_cli_fetch_modes_survive_export_and_reload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundles = {}
    for mode in ("rows", "arrow"):
        restored, bundle = _run(monkeypatch, tmp_path / mode, "duckdb", "--platform-option", f"fetch_mode={mode}")
        assert bundle["run"]["fetch_mode"] == mode
        assert {query["fetch_mode"] for query in bundle["queries"]} == {mode}
        assert {query["fetch_mode"] for query in restored.query_results} == {mode}
        bundles[mode] = bundle

    require_comparable_modes(bundles["rows"], bundles["rows"])
    with pytest.raises(IncomparableModesError, match="fetch mode differs"):
        require_comparable_modes(bundles["rows"], bundles["arrow"])


@pytest.mark.parametrize("flags", [(), ("--capture-plans",)], ids=["ordinary", "profiled"])
def test_polars_cli_execution_engine_survives_export_and_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: tuple[str, ...]
) -> None:
    pytest.importorskip("polars")
    restored, bundle = _run(monkeypatch, tmp_path, "polars-df", "--execution-engine", "streaming", *flags)

    assert {query["execution_engine"] for query in bundle["queries"]} == {"streaming"}
    assert {query["execution_engine"] for query in restored.query_results} == {"streaming"}
