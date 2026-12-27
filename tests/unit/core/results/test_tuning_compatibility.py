from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.analysis.comparison import PlatformComparison
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.tuning_compatibility import check_tuning_compatibility
from scripts import compare_pg_duckdb
from tests.fixtures.result_dict_fixtures import make_v2_result_dict

pytestmark = [pytest.mark.unit, pytest.mark.fast]

UNTUNED = {"mode": "notuning", "validation_status": "not_applicable"}
TUNED = {"mode": "tuned", "requested_config_hash": "aaaa1111", "applied_ledger_hash": "aa11"}
OTHER_FILE = {"mode": "custom", "requested_config_hash": "bbbb2222", "applied_ledger_hash": "bb22"}
REUSED = {**TUNED, "applied_ledger_hash": None, "validation_status": "noop", "database_reused": True}
UNRECORDED = {**TUNED, "applied_ledger_hash": None}
NOTHING_APPLIED = {**UNRECORDED, "validation_status": "noop"}
UNTUNED_RECORDED = {**UNTUNED, "applied_ledger_hash": "cc"}
UNTUNED_REUSED = {**UNTUNED, "database_reused": True}
OLD: dict[str, str] = {}


def _sides(baseline: dict, current: dict, platforms: tuple[str, str] = ("DuckDB", "DuckDB")) -> list[dict]:
    bundles = []
    for side, name in zip((baseline, current), platforms):
        tuning = {key: value for key, value in side.items() if key not in ("mode", "database_reused")}
        bundles.append(
            {
                "platform": {"name": name, **({"tuning": tuning} if tuning else {})},
                "execution": {"tuning_mode": side["mode"]} if "mode" in side else {},
                "phases": {"data_loading": {"database_reused": side.get("database_reused", False)}},
            }
        )
    return bundles


@pytest.mark.parametrize(
    ("baseline", "current", "status"),
    [
        (UNTUNED, UNTUNED, "same"),
        (TUNED, TUNED, "same"),
        (TUNED, {**TUNED, "mode": "custom"}, "same"),
        (UNTUNED_RECORDED, UNTUNED_RECORDED, "same"),
        (UNTUNED, UNTUNED_REUSED, "same"),
        (UNTUNED_REUSED, UNTUNED_REUSED, "same"),
        (UNTUNED_RECORDED, UNTUNED, "unknown"),
        (UNTUNED_RECORDED, {**UNTUNED_RECORDED, "validation_status": "failed"}, "unknown"),
        (UNTUNED_RECORDED, {**UNTUNED_RECORDED, "database_reused": True}, "unknown"),
        (UNTUNED, TUNED, "different"),
        (UNTUNED, {**UNTUNED, "mode": "tuned"}, "different"),
        (TUNED, OTHER_FILE, "different"),
        (OTHER_FILE, {**OTHER_FILE, "requested_config_hash": "cccc3333"}, "different"),
        (TUNED, {**TUNED, "applied_ledger_hash": "dd44"}, "different"),
        (TUNED, NOTHING_APPLIED, "different"),
        (TUNED, UNRECORDED, "unknown"),
        (TUNED, REUSED, "unknown"),
        (TUNED, {**REUSED, "applied_ledger_hash": "session-only"}, "unknown"),
        (TUNED, {**REUSED, "applied_ledger_hash": TUNED["applied_ledger_hash"]}, "unknown"),
        ({**TUNED, "database_reused": True}, {**TUNED, "database_reused": True}, "unknown"),
        ({**TUNED, "database_reused": None}, {**TUNED, "database_reused": None}, "unknown"),
        (TUNED, {**TUNED, "validation_status": "failed"}, "unknown"),
        (REUSED, REUSED, "unknown"),
        (UNRECORDED, UNRECORDED, "unknown"),
        (NOTHING_APPLIED, NOTHING_APPLIED, "same"),
        (UNTUNED_RECORDED, UNTUNED_REUSED, "unknown"),
        (UNTUNED_RECORDED, {**UNTUNED, "applied_ledger_hash": "dd"}, "different"),
        (TUNED, {**REUSED, "database_reused": None}, "unknown"),
        (OTHER_FILE, REUSED, "different"),
        ({"mode": "tuned", "applied_ledger_hash": "ee"}, {"mode": "custom", "applied_ledger_hash": "ee"}, "unknown"),
        ({"mode": "tuned", "applied_ledger_hash": "ee"}, {"mode": "tuned", "applied_ledger_hash": "ff"}, "different"),
        ({"mode": "tuned"}, {"mode": "tuned"}, "unknown"),
        ({"mode": "tuned"}, {"mode": "custom"}, "unknown"),
        (OLD, UNTUNED, "unknown"),
        (OLD, TUNED, "unknown"),
        (OLD, OLD, "unknown"),
    ],
)
def test_tuning_is_compared_by_what_was_requested_and_applied(baseline: dict, current: dict, status: str) -> None:
    for first, second in ((baseline, current), (current, baseline)):
        check = check_tuning_compatibility(*_sides(first, second))
        assert check["status"] == status
        assert (check["warning"] is None) == (status == "same")


@pytest.mark.parametrize(
    ("current", "status"),
    [
        ({**TUNED, "applied_ledger_hash": "dd44"}, "same"),
        ({**TUNED, "applied_ledger_hash": "dd44", "database_reused": True}, "unknown"),
        (REUSED, "unknown"),
        (UNRECORDED, "unknown"),
        (NOTHING_APPLIED, "different"),
        (OTHER_FILE, "different"),
    ],
)
def test_engines_may_render_one_file_differently_but_must_both_apply_it(current: dict, status: str) -> None:
    sides = _sides(TUNED, current, platforms=("DuckDB", "PostgreSQL"))
    assert check_tuning_compatibility(*sides)["status"] == status


def _write(path: Path, side: dict) -> str:
    bundle = make_v2_result_dict(
        queries=[{"id": "1", "ms": 100.0, "rows": 1, "status": "SUCCESS", "run_type": "measurement"}]
    )
    recorded = _sides(side, side)[0]
    bundle["platform"].pop("tuning", None)
    if "tuning" in recorded["platform"]:
        bundle["platform"]["tuning"] = recorded["platform"]["tuning"]
    bundle["execution"] = recorded["execution"]
    bundle["phases"] = recorded["phases"]
    path.write_text(json.dumps(bundle), encoding="utf-8")
    return str(path)


def _compare(tmp_path: Path, baseline: dict, current: dict, output_format: str) -> str:
    report = tmp_path / f"report.{output_format}"
    paths = [_write(tmp_path / "b.json", baseline), _write(tmp_path / "c.json", current)]
    result = CliRunner().invoke(
        cli, ["compare", *paths, "--format", output_format, "--output", str(report), "--fail-on-regression", "10%"]
    )
    assert result.exit_code == 0, result.output
    return report.read_text(encoding="utf-8")


@pytest.mark.parametrize("output_format", ["text", "markdown", "html", "json"])
def test_every_format_names_both_sides_of_a_tuning_difference(output_format: str, tmp_path: Path) -> None:
    report = _compare(tmp_path, UNTUNED, TUNED, output_format)
    assert "baseline: notuning; current: tuned, config aaaa1111, applied statements aa11" in report

    unknown = _compare(tmp_path, OLD, TUNED, output_format)
    assert "baseline: not recorded; current: tuned" in unknown

    if output_format != "json":
        assert "tuning" not in _compare(tmp_path, TUNED, TUNED, output_format).lower()


def test_tuning_check_changes_nothing_else_in_the_comparison(tmp_path: Path) -> None:
    same = json.loads(_compare(tmp_path, TUNED, TUNED, "json"))
    different = json.loads(_compare(tmp_path, UNTUNED, TUNED, "json"))
    assert same.pop("tuning_compatibility")["warning"] is None
    check = different.pop("tuning_compatibility")
    assert (check["status"], check["baseline"]["mode"], check["current"]["mode"]) == ("different", "notuning", "tuned")
    assert same == different


@pytest.mark.parametrize(
    ("baseline", "current"),
    [(UNTUNED, TUNED), (OLD, TUNED), (UNTUNED_RECORDED, UNTUNED_REUSED), (UNTUNED, UNTUNED), (TUNED, TUNED)],
)
def test_platform_comparison_gives_the_same_tuning_warning_as_compare(
    baseline: dict, current: dict, tmp_path: Path
) -> None:
    paths = [Path(_write(tmp_path / "b.json", baseline)), Path(_write(tmp_path / "c.json", current))]
    warning = ResultExporter(output_dir=tmp_path).compare_results(*paths)["tuning_compatibility"]["warning"]
    report = PlatformComparison.from_files(paths).compare()
    reported = [entry.split(": ", 1)[1] for entry in report.warnings if "tuning" in entry]
    assert reported == ([warning] if warning else [])


def test_pg_duckdb_report_prints_the_comparison_and_the_tuning_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = [_write(tmp_path / "pg.json", UNTUNED), _write(tmp_path / "duck.json", TUNED)]
    for path, name in zip(paths, ("pg_duckdb", "DuckDB")):
        bundle = json.loads(Path(path).read_text(encoding="utf-8"))
        bundle["platform"]["name"] = name
        Path(path).write_text(json.dumps(bundle), encoding="utf-8")
    assert compare_pg_duckdb.main(["--pg-duckdb-results", paths[0], "--duckdb-results", paths[1]]) == 0
    output = capsys.readouterr().out
    assert "Geometric mean overhead: 1.000x" in output
    assert "Results used different tuning (baseline: notuning; current: tuned" in output


def test_pg_duckdb_overhead_requires_a_timing_on_both_sides(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pg = tmp_path / "pg.json"
    duck = tmp_path / "duck.json"
    args = ["--pg-duckdb-results", str(pg), "--duckdb-results", str(duck), "--format", "json"]
    for path, name, times in ((pg, "pg_duckdb", [None, 150, 120]), (duck, "DuckDB", [10, None, 100])):
        queries = [{"id": str(i), "ms": ms, "status": "SUCCESS"} for i, ms in enumerate(times, 1)]
        bundle = make_v2_result_dict(queries=queries)
        bundle["platform"]["name"] = name
        path.write_text(json.dumps(bundle), encoding="utf-8")

    assert compare_pg_duckdb.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    overhead = output["overhead_analysis"]
    assert [row["query_id"] for row in overhead["per_query"]] == ["3"]
    assert overhead["geometric_mean_overhead"] == 1.2
    assert any("Only 1/3 queries" in warning for warning in output["report"]["warnings"])

    data = json.loads(pg.read_text(encoding="utf-8"))
    del data["queries"][2]["ms"]
    pg.write_text(json.dumps(data), encoding="utf-8")
    assert compare_pg_duckdb.main(args) == 1
    assert "No common queries" in capsys.readouterr().err


def test_saved_html_report_carries_the_tuning_warning(tmp_path: Path) -> None:
    exporter = ResultExporter(output_dir=tmp_path)
    comparison = exporter.compare_results(
        Path(_write(tmp_path / "b.json", UNTUNED)), Path(_write(tmp_path / "c.json", OTHER_FILE))
    )
    html = Path(exporter.export_comparison_report(comparison, tmp_path / "r.html")).read_text(encoding="utf-8")
    assert "Tuning warning" in html and "current: custom, config bbbb2222" in html
