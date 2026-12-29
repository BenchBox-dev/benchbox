from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.tpcdi import phases, step_timings
from scripts.tpcdi import compare_cross_engine

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_nested_parts_are_not_counted_twice_and_carry_their_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter((0.0, 1.0, 4.0, 10.0))
    monkeypatch.setattr(step_timings, "mono_time", lambda: next(ticks))
    monkeypatch.setattr(step_timings, "elapsed_seconds", lambda started: next(ticks) - started)
    step_timings.reset()

    with step_timings.step("dim_trade"), step_timings.timed("execution"):
        with step_timings.timed("publication"):
            pass
    step_timings.close_phase("historical_load")
    step_timings.write(tmp_path)

    entries = json.loads((tmp_path / step_timings.TIMINGS_FILE).read_text(encoding="utf-8"))
    assert [(entry["phase"], entry["step"], entry["part"], entry["seconds"]) for entry in entries] == [
        ("historical_load", "dim_trade", "execution", 7.0),
        ("historical_load", "dim_trade", "publication", 3.0),
    ]


def test_comparison_time_joins_the_engines_timings_only_when_it_has_them(tmp_path: Path) -> None:
    compare_cross_engine.record_comparison(tmp_path, 2.0)
    assert not (tmp_path / step_timings.TIMINGS_FILE).exists()

    step_timings.reset()
    step_timings.write(tmp_path)
    compare_cross_engine.record_comparison(tmp_path, 2.0)

    assert json.loads((tmp_path / step_timings.TIMINGS_FILE).read_text(encoding="utf-8")) == [
        {"phase": "comparison", "step": "warehouse", "part": "comparison", "seconds": 2.0}
    ]


def test_completing_initialization_starts_a_new_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    step_timings.reset()
    step_timings.add("conversion", 5.0, "an earlier run")
    monkeypatch.setattr(phases, "latest_batch", lambda connection, runtime: -1)

    with pytest.raises(phases.PhaseOrderError):
        phases.complete_phase(None, phases.INITIALIZATION_PHASE, phases.INITIALIZATION_BATCH, runtime=object())
    step_timings.write(tmp_path)

    assert json.loads((tmp_path / step_timings.TIMINGS_FILE).read_text(encoding="utf-8")) == []
