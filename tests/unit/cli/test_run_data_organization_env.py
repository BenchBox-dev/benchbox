from __future__ import annotations

import os

import pytest

from benchbox.cli.commands import run as run_module
from benchbox.cli.main import cli
from benchbox.utils import config_interface

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture(autouse=True)
def _keep_config_provider(monkeypatch) -> None:
    monkeypatch.setattr(config_interface, "_config_provider", config_interface._config_provider)


@pytest.mark.parametrize("before", [None, '{"owner": true}'])
def test_a_run_does_not_leave_its_data_organization_in_the_process_environment(monkeypatch, before) -> None:
    if before is None:
        monkeypatch.delenv(run_module.DATA_ORGANIZATION_ENV, raising=False)
    else:
        monkeypatch.setenv(run_module.DATA_ORGANIZATION_ENV, before)

    def prepare(_state) -> None:
        os.environ[run_module.DATA_ORGANIZATION_ENV] = '{"tables": {}}'

    monkeypatch.setattr(run_module, "_prepare_run_state", prepare)
    monkeypatch.setattr(run_module.run_time_limit, "run_within_time_limit", lambda _state: None)

    cli.main(
        ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"],
        standalone_mode=False,
    )

    assert os.environ.get(run_module.DATA_ORGANIZATION_ENV) == before


def test_a_failed_run_restores_the_process_environment_too(monkeypatch) -> None:
    monkeypatch.delenv(run_module.DATA_ORGANIZATION_ENV, raising=False)

    def prepare(_state) -> None:
        os.environ[run_module.DATA_ORGANIZATION_ENV] = '{"tables": {}}'
        raise RuntimeError("run failed")

    monkeypatch.setattr(run_module, "_prepare_run_state", prepare)

    with pytest.raises(RuntimeError, match="run failed"):
        cli.main(
            ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"],
            standalone_mode=False,
        )

    assert run_module.DATA_ORGANIZATION_ENV not in os.environ


@pytest.mark.parametrize("before", [None, "false"])
def test_a_run_does_not_leave_non_interactive_mode_in_the_process_environment(monkeypatch, before) -> None:
    if before is None:
        monkeypatch.delenv("BENCHBOX_NON_INTERACTIVE", raising=False)
    else:
        monkeypatch.setenv("BENCHBOX_NON_INTERACTIVE", before)
    monkeypatch.setattr(run_module.run_time_limit, "run_within_time_limit", lambda _state: None)

    cli.main(
        ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"],
        standalone_mode=False,
    )

    assert os.environ.get("BENCHBOX_NON_INTERACTIVE") == before
