from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.tpcdi.ci_cells import admitted_ci_cells
from scripts.publication.check_tpcdi_digest_acceptance import CHECKOUT_ROOT, DATA_PATH, review_problems
from scripts.tpcdi.compare_cross_engine import compared_engines
from scripts.tpcdi.select_evidence_engines import select_engines

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

ADAPTER = "benchbox/platforms/dataframe/polars_df.py"
CELLS = admitted_ci_cells()
EVERYTHING = compared_engines(CELLS)
KEYS = [tpcdi_evidence_key(*cell.key) for cell in CELLS]
CURRENT = {key: f"current-{key}" for key in KEYS}
THREE_DATAFRAME = ["datafusion:dataframe", "polars:dataframe", "pyspark:dataframe"]


def data(*added: str) -> dict[str, Any]:
    accepted = {key: ["old"] for key in KEYS}
    for key in added:
        accepted[key] = [*accepted[key], CURRENT[key]]
    strategies = {key: [["old"]] for key in KEYS}
    return {"tpcdi_etl": {"accepted_sql_sha256": accepted, "accepted_strategies": strategies}}


def digests(document: dict[str, Any]) -> dict[str, list[str]]:
    return document["tpcdi_etl"]["accepted_sql_sha256"]


def select(
    head: dict[str, Any] | str | None,
    *other_files: str,
    before: dict[str, Any] | None = None,
    advisory: bool = False,
) -> list[str]:
    catalogue = None
    if head is not None:
        after = head if isinstance(head, str) else json.dumps(head)
        catalogue = (json.dumps(before or data()), after)
    changed = sorted([*other_files, *([DATA_PATH] if catalogue else [])])
    return select_engines(changed, catalogue, advisory=advisory, cells=CELLS, current=CURRENT, published=set())


def test_dataframe_digests_run_only_their_engines() -> None:
    assert select(data(*THREE_DATAFRAME)) == ["datafusion-df", "polars-df", "pyspark-df"]


def test_pandas_and_dask_digests_run_both() -> None:
    assert select(data("dask:dataframe", "pandas:dataframe")) == ["dask-df", "pandas-df"]


def test_a_change_without_the_catalogue_runs_every_engine() -> None:
    assert select(None, ADAPTER) == EVERYTHING
    assert {"datafusion", "polars-df", "trino"} <= set(EVERYTHING)
    assert "duckdb" not in EVERYTHING


def changed_data(change: str) -> dict[str, Any]:
    document = data("polars:dataframe")
    accepted = digests(document)
    if change == "strategy":
        document["tpcdi_etl"]["accepted_strategies"]["polars:dataframe"].append(["new"])
    elif change == "removed":
        accepted["pandas:dataframe"] = []
    elif change == "reordered":
        accepted["polars:dataframe"].reverse()
    elif change == "key-removed":
        del accepted["pandas:dataframe"]
    elif change == "another-engine":
        accepted["pandas:dataframe"].append(CURRENT["polars:dataframe"])
    elif change == "twice":
        accepted["polars:dataframe"].append(CURRENT["polars:dataframe"])
    elif change == "sql":
        return data("datafusion:sql")
    else:
        return data("polars:dataframe", "trino:sql")
    return document


@pytest.mark.parametrize(
    "change",
    ["strategy", "removed", "reordered", "key-removed", "another-engine", "twice", "sql", "dataframe-and-sql"],
)
def test_any_other_data_change_runs_every_engine(change: str) -> None:
    assert select(changed_data(change)) == EVERYTHING


def test_a_digest_already_in_the_history_runs_every_engine() -> None:
    before = data("polars:dataframe")
    head = data("polars:dataframe")
    digests(head)["polars:dataframe"].append(CURRENT["polars:dataframe"])

    assert select(head, before=before) == EVERYTHING


@pytest.mark.parametrize("head", [data("polars:dataframe"), "{not json"], ids=["digest", "invalid-json"])
def test_the_catalogue_is_not_classified_beside_another_file(head: Any) -> None:
    assert select(head, ADAPTER) == EVERYTHING


def with_unknown_key() -> dict[str, Any]:
    document = data()
    digests(document)["newengine:dataframe"] = ["new"]
    return document


@pytest.mark.parametrize(
    ("head", "message"),
    [
        ("{not json", "malformed"),
        ('{"tpcdi_etl": {}}', "malformed"),
        ('{"tpcdi_etl": {"accepted_sql_sha256": {"polars:dataframe": "new"}}}', "malformed"),
        (with_unknown_key(), "no admitted TPC-DI engine for newengine:dataframe"),
        (data(), "no engine is selected"),
    ],
    ids=["invalid-json", "no-digests", "digest-not-a-list", "unknown-key", "empty-selection"],
)
def test_bad_data_fails_instead_of_selecting(head: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        select(head)


@pytest.mark.parametrize("other_files", [(), (ADAPTER,)], ids=["digest-only", "digest-and-evidence-path"])
def test_a_new_digest_is_left_to_the_required_run(other_files: tuple[str, ...]) -> None:
    head = data("polars:dataframe")

    assert select(head, *other_files, advisory=True) == []
    assert select(head, *other_files) == (EVERYTHING if other_files else ["polars-df"])


def test_an_evidence_path_without_a_digest_runs_the_advisory_matrix() -> None:
    assert select(None, ADAPTER, advisory=True) == EVERYTHING


def test_a_wrong_digest_fails_the_acceptance_rules_and_the_advisory_run() -> None:
    head = changed_data("another-engine")

    assert review_problems(digests(data()), digests(head), CURRENT, set())
    with pytest.raises(ValueError, match="pandas:dataframe: added digest"):
        select(head, advisory=True)
    with pytest.raises(ValueError, match="malformed"):
        select("{not json", advisory=True)


def test_only_the_run_its_own_paths_started_is_advisory() -> None:
    text = (CHECKOUT_ROOT / ".github/workflows/tpcdi-sf3-evidence.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    (step,) = [step for step in workflow["jobs"]["engines"]["steps"] if step.get("id") == "list"]

    assert workflow[True]["workflow_call"]["inputs"]["called"]["default"] is True
    assert "called" not in workflow[True]["workflow_dispatch"]["inputs"]
    assert step["env"]["ADVISORY"] == "${{ github.event_name == 'pull_request' && inputs.called != true }}"
    assert workflow["jobs"]["sf3-evidence"]["if"] == "needs.engines.outputs.engines != '[]'"
