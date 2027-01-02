from __future__ import annotations

import os
from unittest.mock import Mock

import pytest

from benchbox.core.tpcdi.dataframe import export_session, power

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

pytest.importorskip("deltalake")

SETTING = "BENCHBOX_TEST_ENGINE_SETTING"


class Connection:
    def __init__(self, fail_on: str | None) -> None:
        self.fail_on = fail_on
        self.closed = False

    def execute(self, statement: str):
        if self.fail_on and self.fail_on in statement:
            raise RuntimeError(f"injected at {self.fail_on}")
        return self

    def fetchall(self):
        return []

    def close(self) -> None:
        self.closed = True
        if self.fail_on == "close()":
            raise RuntimeError("injected at close")


def fail(*_args, **_kwargs):
    raise RuntimeError("injected")


@pytest.fixture
def environment(monkeypatch):
    monkeypatch.setenv(SETTING, "before")
    return {SETTING: "during"}


@pytest.mark.parametrize("fail_on", ["connect", "INSTALL delta", "CREATE TABLE", "delta_scan"])
def test_a_failed_export_session_restores_the_environment_and_closes(monkeypatch, tmp_path, environment, fail_on):
    connection = Connection(fail_on)
    monkeypatch.setattr(export_session, "open_connection", fail if fail_on == "connect" else lambda: connection)
    warehouse = export_session.DeltaWarehouse(tmp_path)

    with pytest.raises(RuntimeError, match="injected"):
        export_session.DuckDBExportSession(warehouse, environment)

    assert os.environ[SETTING] == "before"
    assert connection.closed is (fail_on != "connect")


def test_a_failing_close_still_restores_the_environment(monkeypatch, tmp_path, environment):
    monkeypatch.setattr(export_session, "open_connection", lambda: Connection("close()"))
    session = export_session.DuckDBExportSession(export_session.DeltaWarehouse(tmp_path), environment)

    with pytest.raises(RuntimeError, match="injected at close"):
        session.close()

    assert os.environ[SETTING] == "before"


@pytest.mark.parametrize("step", ["DeltaWarehouse", "DuckDBExportSession", "FamilyRun"])
def test_a_failed_run_start_leaves_no_files_and_no_environment(monkeypatch, tmp_path, environment, step):
    connection = Connection(None)
    monkeypatch.setattr(export_session, "open_connection", lambda: connection)
    monkeypatch.setattr(power, step, fail)
    root = tmp_path / "delta"

    with pytest.raises(RuntimeError, match="injected"):
        power.PowerRun(None, tmp_path, root, environment)

    assert not root.exists()
    assert os.environ[SETTING] == "before"
    assert connection.closed is (step == "FamilyRun")


@pytest.mark.parametrize("failing", ["begin_dataframe_run", "PowerRun", "close"])
def test_the_input_layout_is_released_when_a_run_fails_to_start_or_close(monkeypatch, tmp_path, failing):
    benchmark = Mock()
    benchmark.config.warehouse_dir = str(tmp_path)
    run = Mock()
    run.initialize.side_effect = RuntimeError("injected")
    monkeypatch.setattr(power, "require_dependencies", lambda: None)
    monkeypatch.setattr(power, "tpcdi_runtime", lambda _adapter: Mock())
    monkeypatch.setattr(power, "PowerRun", fail if failing == "PowerRun" else lambda *_: run)
    if failing == "begin_dataframe_run":
        benchmark.begin_dataframe_run.side_effect = RuntimeError("injected")
    if failing == "close":
        run.close.side_effect = RuntimeError("injected")

    with pytest.raises(RuntimeError, match="injected"):
        power.execute_dataframe_power_test(benchmark, object(), None)

    benchmark.release_input_layout.assert_called_once_with()
