from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.cli.commands import run as run_command

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("benchmark_id", "scale", "expected", "metric"),
    [
        ("tpch", 0.01, "TPC-H UNOFFICIAL SUBSCALE RUN", "Power@Size"),
        ("tpcds", 0.1, "TPC-DS UNOFFICIAL SUBSCALE RUN", "Power@Size"),
        ("tpcdi", 0.01, "TPC-DI UNOFFICIAL SUBSCALE RUN", "TPC_DI_RPS"),
        ("tpcdi", 1.0, "TPC-DI UNOFFICIAL SUBSCALE RUN", "TPC_DI_RPS"),
        ("tpch", 1.0, None, None),
        ("tpcdi", 3.0, None, None),
        ("tpcdi", 0.5, None, None),
        ("tpcdi", 2.0, None, None),
        ("ssb", 0.01, None, None),
    ],
)
def test_subscale_warning_describes_unofficial_power(monkeypatch, benchmark_id, scale, expected, metric) -> None:
    printed: list[str] = []
    monkeypatch.setattr(run_command.console, "print", lambda message: printed.append(message))

    run_command._warn_unofficial_subscale(SimpleNamespace(benchmark=benchmark_id, scale=scale, quiet=False))

    if expected is None:
        assert printed == []
    else:
        assert expected in printed[0]
        assert f"{metric} is recorded for" in printed[0]
        assert "marked unofficial" in printed[0]
