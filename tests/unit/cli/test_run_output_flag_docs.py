import pytest

from benchbox.cli.commands.run import _print_results_location

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_results_location_prints_absolute_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("benchbox.cli.commands.run.console.width", 400, raising=False)
    _print_results_location({"json": "benchmark_runs/results/x.json"})
    out = "".join(capsys.readouterr().out.split())
    assert str((tmp_path / "benchmark_runs" / "results").resolve()).replace(" ", "") in out
