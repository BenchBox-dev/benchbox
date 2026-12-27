from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.platform_profile import profile_for

pytestmark = [pytest.mark.fast, pytest.mark.unit, pytest.mark.tpcdi]

ROOT = Path(__file__).resolve().parents[4]


def _refuse(found: str | None) -> None:
    run = SimpleNamespace(_profile=profile_for("lakesail", "dataframe"), _server_version=found)
    TPCDIBenchmark._refuse_an_older_server(run)


def test_an_older_sail_server_is_refused_with_both_versions():
    with pytest.raises(RunRefusedError, match=r"needs server version 0\.8\.0 or newer; found 0\.7\.3"):
        _refuse("0.7.3")


@pytest.mark.parametrize("found", ["0.8.0", "0.8.1", "0.10.0", None])
def test_the_tested_or_a_newer_server_is_accepted(found):
    _refuse(found)


@pytest.mark.parametrize("name", ["Dockerfile", "docker-compose.yml"])
def test_the_docker_server_is_the_tested_version(name):
    text = (ROOT / "docker" / "lakesail" / name).read_text(encoding="utf-8")

    (default,) = re.findall(r"PYSAIL_VERSION(?:=|:-)([0-9.]+)", text)
    assert default == profile_for("lakesail", "dataframe").qualified_version
