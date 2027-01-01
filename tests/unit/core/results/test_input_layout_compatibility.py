from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.compare import compare
from benchbox.cli.exit_codes import ExitCode
from tests.fixtures.result_dict_fixtures import make_v2_result_dict

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SOURCE_HASH = "a" * 64
PARQUET_HASH = "b" * 64


def _bundle(*, parquet: bool, ms: float = 10.0, money: str = "decimal", **benchmark) -> dict:
    bundle = make_v2_result_dict(queries=[{"id": "1", "ms": ms, "rows": 1, "status": "SUCCESS"}])
    bundle["benchmark"].update(data_generation_version=1, data_generation_hash=SOURCE_HASH)
    if parquet:
        bundle["benchmark"].update(data_generation_hash=PARQUET_HASH, data_generation_source_hash=SOURCE_HASH)
    bundle["benchmark"].update(benchmark)
    bundle.setdefault("config", {}).update(money_type=money, **({"table_format": "parquet"} if parquet else {}))
    return bundle


def _compare(tmp_path, baseline: dict, current: dict, *arguments: str):
    paths = []
    for name, bundle in (("baseline.json", baseline), ("current.json", current)):
        paths.append(tmp_path / name)
        paths[-1].write_text(json.dumps(bundle), encoding="utf-8")
    return CliRunner().invoke(compare, [*map(str, paths), *arguments])


def test_text_against_parquet_compares_and_names_the_difference(tmp_path):
    text, native = _bundle(parquet=False), _bundle(parquet=True)

    as_json = _compare(tmp_path, text, native, "--format", "json")
    as_text = _compare(tmp_path, text, native)

    assert as_json.exit_code == 0, as_json.output
    outcome = json.loads(as_json.stdout)["generation_compatibility"]
    assert outcome["status"] == "compatible"
    assert [outcome["input_layout"][side]["input_format"] for side in ("baseline", "current")] == ["text", "Parquet"]
    assert "input text against Parquet" in outcome["warning"]
    assert as_text.exit_code == 0, as_text.output
    assert "input text against Parquet" in " ".join(as_text.output.split())


def test_a_regression_between_text_and_parquet_fails_the_gate(tmp_path):
    result = _compare(tmp_path, _bundle(parquet=False), _bundle(parquet=True, ms=100.0), "--fail-on-regression", "10%")

    assert result.exit_code == ExitCode.REGRESSION, result.output


@pytest.mark.parametrize(
    "difference",
    [
        {"scale_factor": 10},
        {"id": "ssb"},
        {"data_generation_version": 2},
        {"data_generation_source_hash": "c" * 64},
    ],
)
def test_text_against_parquet_from_different_data_stays_incompatible(tmp_path, difference):
    result = _compare(tmp_path, _bundle(parquet=False), _bundle(parquet=True, **difference), "--format", "json")

    assert json.loads(result.stdout)["generation_compatibility"]["status"] == "incompatible"


def test_text_against_parquet_with_different_money_arithmetic_is_refused(tmp_path):
    result = _compare(tmp_path, _bundle(parquet=False), _bundle(parquet=True, money="float"))

    assert result.exit_code == ExitCode.NOT_COMPARABLE
    assert "money arithmetic differs" in " ".join(result.output.split())
