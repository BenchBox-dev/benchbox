from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.publish import publish_run
from benchbox.core.publishing.admission import publish_admission
from benchbox.core.publishing.bundle_publisher import BundlePublisher
from benchbox.core.results.corpus_rule import HELD_GATEWAY_ROUTED, NONSTANDARD_SCALE_LABEL
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.result_outcome import outcome_for_result
from tests.fixtures.tpcdi_result import complete_payload

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


@pytest.fixture(params=["sql", "dataframe"])
def payload(request: pytest.FixtureRequest) -> dict[str, Any]:
    data = complete_payload(10)
    if request.param == "dataframe":
        data["execution"]["mode"] = "dataframe"
        data["config"]["mode"] = "dataframe"
        data["platform"]["config"]["execution_mode"] = "dataframe"
        data["benchmark"]["tpcdi"]["audit"]["engine"] = "duckdb-export"
    return data


def _write(tmp_path: Path, payload: dict[str, Any]) -> Path:
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(("status", "loaded_status"), [("passed", "NOT_VALIDATED"), ("failed", "failed")])
def test_load_preserves_failed_query_evidence(
    tmp_path: Path, payload: dict[str, Any], status: str, loaded_status: str
) -> None:
    payload["summary"]["validation"] = status
    payload["summary"]["queries"]["failed"] = 1
    result, _ = load_result_file(_write(tmp_path, payload))
    assert result.validation_status == loaded_status

    result.failed_queries = 0
    result.validation_status = "passed"
    assert not publish_admission(result, "unofficial-research").allowed


def test_loaded_outcome_follows_live_scale_and_gateway(tmp_path: Path, payload: dict[str, Any]) -> None:
    result, _ = load_result_file(_write(tmp_path, payload))
    assert outcome_for_result(result).ranked

    result.scale_factor = 4
    outcome = outcome_for_result(result)
    assert outcome.public_admission and not outcome.ranked
    assert NONSTANDARD_SCALE_LABEL in outcome.labels

    result.platform_info["gateway"] = {"routed": True}
    assert outcome_for_result(result).held_reason == HELD_GATEWAY_ROUTED
    assert not publish_admission(result, "community-submission").allowed


def test_loaded_routed_bundle_has_no_unofficial_waiver(tmp_path: Path, payload: dict[str, Any]) -> None:
    payload["platform"]["gateway"] = {"routed": True}
    source = _write(tmp_path, payload)
    destination = tmp_path / "published"
    label = "unofficial-research"

    dry_run = CliRunner().invoke(publish_run, [str(source), "--label", label, "--dry-run"])
    assert dry_run.exit_code == 1
    assert HELD_GATEWAY_ROUTED in dry_run.output
    assert "would publish" not in dry_run.output
    write = BundlePublisher(destination, label=label).publish(source)
    assert not write.success
    assert any(HELD_GATEWAY_ROUTED in error for error in write.errors)
    assert not destination.exists()

    loaded, _ = load_result_file(source)
    loaded.platform_info["gateway"]["routed"] = False
    assert not publish_admission(loaded, label).allowed
