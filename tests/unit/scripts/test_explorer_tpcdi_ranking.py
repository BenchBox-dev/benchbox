from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.models import get_ranking_config, primary_metric_value
from _project.scripts.explorer_pipeline.pipeline import (
    DuplicateResultIdError,
    ExplorerPipeline,
    PrivacyRejectionError,
    _public_bundle_data,
)
from _project.scripts.explorer_pipeline.transformer import _tpc_di_rps
from benchbox.core.results import corpus_rule
from benchbox.core.results.anonymization import PUBLIC_REDACTED_VALUE, AnonymizationConfig, AnonymizationManager
from benchbox.core.results.corpus_rule import tpcdi_evidence_problems
from benchbox.core.tpcdi.metric import compute_metric
from benchbox.validation import bundle as validation_bundle
from tests.fixtures.tpcdi_result import build_complete_payload, complete_payload, open_tpcdi_status

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


class Row:
    tpc_di_rps = 2501.0
    display_geomean_ms = 9.0


def test_tpcdi_ranks_by_tpc_di_rps_descending() -> None:
    config = get_ranking_config("tpcdi", "power")

    assert (config.primary_metric, config.primary_order) == ("tpc_di_rps", "desc")
    assert primary_metric_value(Row(), config.primary_metric) == 2501.0


def test_the_metric_comes_from_the_tpc_metrics_of_the_bundle() -> None:
    payload = complete_payload()

    assert _tpc_di_rps(payload) == float(payload["summary"]["tpc_metrics"]["tpc_di_rps"])
    assert _tpc_di_rps({"summary": {}}) is None
    assert _tpc_di_rps({"summary": {"tpc_metrics": {"tpc_di_rps": True}}}) is None


def test_other_benchmarks_keep_their_metrics() -> None:
    assert get_ranking_config("tpch", "power").primary_metric == "power_score"
    assert get_ranking_config("clickbench", "power").primary_metric == "display_geomean_ms"


def _platform_run(name: str, historical_seconds: float) -> dict:
    payload = build_complete_payload(3, eh=historical_seconds)
    payload["platform"].update(name=name, variant=name, version="1.2.0")
    payload["run"]["id"] = f"tpcdi-{name}"
    block = payload["benchmark"]["tpcdi"]
    measured = block["timing"]["monotonic_seconds"]
    metric = compute_metric(
        (block["row_counts"]["rh"], block["row_counts"]["ri1"], block["row_counts"]["ri2"]),
        measured["eh"],
        measured["ei1"],
        measured["ei2"],
    )
    payload["summary"]["tpc_metrics"].update(th=metric.th, ti1=metric.ti1, ti2=metric.ti2, tpc_di_rps=metric.tpc_di_rps)
    return payload


def _tpcdi_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: dict[str, dict]) -> Path:
    open_tpcdi_status(monkeypatch)
    bundles = tmp_path / "data" / "bundles"
    bundles.mkdir(parents=True)
    for name, payload in runs.items():
        (bundles / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    ExplorerPipeline().run(tmp_path / "data", tmp_path / "out")
    return tmp_path / "out" / "results.duckdb"


def _ranking_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: dict[str, dict]) -> Path:
    monkeypatch.setattr(corpus_rule, "tpcdi_evidence_problems", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(validation_bundle._corpus_rule, "tpcdi_evidence_problems", lambda *_args, **_kwargs: ())
    return _tpcdi_database(tmp_path, monkeypatch, runs)


def test_the_lane_score_and_identity_median_are_tpc_di_rps_and_rank_higher_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = {
        name: _platform_run(name, factor)
        for name, factor in {"engine-a": 4.0, "engine-b": 25.0, "engine-c": 9.0, "engine-d": 1.0}.items()
    }
    runs["engine-a"]["benchmark"]["id"] = "tpc_di"
    rates = {name: payload["summary"]["tpc_metrics"]["tpc_di_rps"] for name, payload in runs.items()}
    db = _ranking_database(tmp_path, monkeypatch, runs)

    with duckdb.connect(str(db), read_only=True) as con:
        lane_scores = con.execute("SELECT lane, score, score_source FROM result_lane_scores ORDER BY score").fetchall()
        medians = con.execute("SELECT platform_id, median_score, rank FROM identity_medians ORDER BY rank").fetchall()

    assert len(set(rates.values())) == len(rates)
    assert lane_scores == [("own", float(rps), "tpc_di_rps") for rps in sorted(rates.values())]
    assert [(median, rank) for _, median, rank in medians] == [
        (float(rps), rank) for rank, rps in enumerate(sorted(rates.values(), reverse=True), start=1)
    ]


def test_tpcdi_alias_copy_does_not_add_a_vote_to_the_identity_median(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = {
        name: _platform_run(name, factor)
        for name, factor in {"engine-a": 1.0, "engine-b": 4.0, "engine-c": 9.0, "engine-d": 16.0}.items()
    }
    slow = _platform_run("engine-a", 25.0)
    slow["run"]["id"] += "-slow"
    alias = deepcopy(runs["engine-a"])
    alias["benchmark"]["id"] = "tpc_di"
    db = _ranking_database(tmp_path, monkeypatch, {**runs, "engine-a-alias": alias, "engine-a-slow": slow})

    scores = [bundle["summary"]["tpc_metrics"]["tpc_di_rps"] for bundle in (runs["engine-a"], slow)]
    with duckdb.connect(str(db), read_only=True) as con:
        row = con.execute(
            "SELECT run_count, median_score FROM identity_medians WHERE platform_id = 'engine-a'"
        ).fetchone()
    assert row == (2, sum(scores) / 2)


def test_tpcdi_alias_with_conflicting_evidence_refuses_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _platform_run("engine-a", 1.0)
    conflict = _platform_run("engine-a", 25.0)
    conflict["benchmark"]["id"] = "tpc_di"

    with pytest.raises(DuplicateResultIdError, match=r"duplicate TPC-DI run\.id .* with differing evidence"):
        _ranking_database(tmp_path, monkeypatch, {"first": first, "conflict": conflict})
    assert not (tmp_path / "out" / "results.duckdb").exists()


def test_explorer_bundle_keeps_complete_tpcdi_audit_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _tpcdi_database(tmp_path, monkeypatch, {"tpcdi": complete_payload()})

    (artifact,) = (database.parent / "bundles").glob("*.json")
    public = json.loads(artifact.read_text(encoding="utf-8"))

    assert tpcdi_evidence_problems(public) == ()


def test_explorer_only_publishes_the_admitted_unranked_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    valid = complete_payload(4)
    invalid = complete_payload()
    invalid["benchmark"]["tpcdi"]["audit"]["substitutions"][0]["occurrences"] -= 1
    invalid["benchmark"]["id"] = "tpc_di"
    private = complete_payload()
    private["benchmark"]["tpcdi"]["audit"]["substitutions"][0]["path"] = "/tmp/private"
    private["benchmark"]["id"] = "h2odb"
    database = _tpcdi_database(tmp_path, monkeypatch, {"valid": valid, "invalid": invalid, "private": private})
    (artifact,) = (database.parent / "bundles").glob("*.json")
    assert json.loads(artifact.read_bytes())["benchmark"]["scale_factor"] == 4
    with duckdb.connect(str(database), read_only=True) as con:
        assert con.execute("SELECT scale_factor FROM results").fetchall() == [(4,)]
        assert con.execute("SELECT score FROM result_lane_scores").fetchall() == []


def test_an_engine_key_anywhere_else_is_still_refused() -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["source"]["engine"] = "sut"

    with pytest.raises(PrivacyRejectionError):
        _public_bundle_data(Path("bundle.json"), payload, AnonymizationManager.for_public_only_bundles())

    other = complete_payload()
    other["benchmark"]["tpcdi"]["audit"]["tests"][0]["engine"] = "sut"
    with pytest.raises(PrivacyRejectionError):
        _public_bundle_data(Path("bundle.json"), other, AnonymizationManager.for_public_only_bundles())


def test_an_audit_engine_that_is_not_a_known_role_is_refused() -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["audit"]["engine"] = "my-private-engine"

    with pytest.raises(PrivacyRejectionError):
        _public_bundle_data(Path("bundle.json"), payload, AnonymizationManager.for_public_only_bundles())


@pytest.mark.parametrize("role", ["sut", "duckdb-export"])
def test_anonymization_keeps_known_values_only_at_exact_audit_paths(role: str) -> None:
    token = "FROM DUMMY TABLE"
    payload = complete_payload()
    audit = payload["benchmark"]["tpcdi"]["audit"]
    audit["engine"] = role
    audit["substitutions"].extend([{"token": "private-token"}, [{"token": token}]])
    audit["tests"][0].update(engine=role, token=token)
    manager = AnonymizationManager(AnonymizationConfig(machine_id_salt="tpcdi-test-salt"))

    public = manager.anonymize_result_payload(payload)["benchmark"]["tpcdi"]["audit"]
    assert public["engine"] == role
    assert public["substitutions"][0]["token"] == token
    assert public["substitutions"][1]["token"] == PUBLIC_REDACTED_VALUE
    assert public["substitutions"][2][0]["token"] == PUBLIC_REDACTED_VALUE
    assert public["tests"][0]["engine"].startswith("engine_")
    assert public["tests"][0]["token"] == PUBLIC_REDACTED_VALUE

    audit["engine"] = "private-engine"
    audit["substitutions"] = {"token": token}
    public = manager.anonymize_result_payload(payload)["benchmark"]["tpcdi"]["audit"]
    assert public["engine"].startswith("engine_")
    assert public["substitutions"]["token"] == PUBLIC_REDACTED_VALUE
