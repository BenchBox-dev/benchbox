from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.sources.staging import StagingTamperedError
from benchbox.platforms.dataframe.lakesail_df_tpcdi import LakeSailDataFrameTPCDIHooks

pytestmark = [pytest.mark.medium, pytest.mark.unit, pytest.mark.tpcdi]

ROOT = Path(__file__).resolve().parents[4]


def _start(directory: Path, found: str | None) -> None:
    run = TPCDIBenchmark(scale_factor=0.01, output_dir=directory)
    adapter = SimpleNamespace(tpcdi_hooks=LakeSailDataFrameTPCDIHooks, server_version=lambda: found)
    run.execute_dataframe_workload(ctx=None, adapter=adapter, benchmark_config=None)


def test_an_older_sail_server_is_refused_with_both_versions(tmp_path: Path):
    with pytest.raises(RunRefusedError, match=r"needs server version 0\.8\.0 or newer; found 0\.7\.3"):
        _start(tmp_path, "0.7.3")


@pytest.mark.parametrize("found", [None, "", "unknown"])
def test_an_unverifiable_server_is_refused_before_staging(tmp_path: Path, found: str | None):
    with pytest.raises(RunRefusedError, match="Cannot verify .*lakesail"):
        _start(tmp_path, found)


@pytest.mark.parametrize("found", ["0.8.0", "0.8.1", "0.10.0"])
def test_the_tested_or_a_newer_server_reaches_staging(tmp_path: Path, found: str):
    with pytest.raises(StagingTamperedError):
        _start(tmp_path, found)


@pytest.mark.parametrize("name", ["Dockerfile", "docker-compose.yml"])
def test_the_docker_server_is_the_tested_version(name):
    text = (ROOT / "docker" / "lakesail" / name).read_text(encoding="utf-8")

    (default,) = re.findall(r"PYSAIL_VERSION(?:=|:-)([0-9.]+)", text)
    assert default == profile_for("lakesail", "dataframe").qualified_version
