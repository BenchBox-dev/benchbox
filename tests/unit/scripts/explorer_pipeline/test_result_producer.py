from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import (
    EXPLORER_PRODUCER_READ_MODEL_VERSION,
    EXPLORER_READ_MODEL_VERSION,
    EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION,
)
from _project.scripts.explorer_pipeline.pipeline import DuplicateResultIdError, ExplorerPipeline, _is_duplicate_bundle
from tests.unit.scripts.explorer_pipeline.conftest import MINIMAL_BUNDLE

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MANIFESTS = {
    "ci-run": {"producer": "ci"},
    "manual-run": {"producer": " Manual "},
    "unknown-run": {"producer": "somebody"},
    "bare-run": {"result_source": "internal"},
}


def _build(base: Path, read_model_version: int) -> Path:
    bundles_dir = base / "data" / "bundles"
    bundles_dir.mkdir(parents=True)
    for run_id in (*MANIFESTS, "absent-run"):
        payload = copy.deepcopy(MINIMAL_BUNDLE)
        payload["run"]["id"] = run_id
        (bundles_dir / f"{run_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    for run_id, manifest in MANIFESTS.items():
        (bundles_dir / f"{run_id}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    output = base / "out"
    ExplorerPipeline().run(
        base / "data", output, bundle_url_prefix="/results/data/bundles", read_model_version=read_model_version
    )
    return output / "results.duckdb"


def test_each_result_carries_its_recorded_producer_and_everything_else_reads_not_recorded(tmp_path: Path) -> None:
    db_path = _build(tmp_path, EXPLORER_PRODUCER_READ_MODEL_VERSION)

    with duckdb.connect(str(db_path), read_only=True) as con:
        rows = con.execute(
            "SELECT producer, count(*) FROM result_producer GROUP BY producer ORDER BY producer"
        ).fetchall()
        total = con.execute("SELECT count(*) FROM results").fetchone()
        version = con.execute("SELECT read_model_version FROM metadata").fetchone()

    assert rows == [("ci", 1), ("manual", 1), ("not_recorded", 3)]
    assert total == (5,)
    assert version == (EXPLORER_PRODUCER_READ_MODEL_VERSION,)


def test_read_model_24_has_no_producer_table_and_25_is_the_default(tmp_path: Path) -> None:
    db_path = _build(tmp_path, EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION)

    with duckdb.connect(str(db_path), read_only=True) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}

    assert "result_producer" not in tables
    assert EXPLORER_READ_MODEL_VERSION == EXPLORER_PRODUCER_READ_MODEL_VERSION


@pytest.mark.parametrize(("second", "conflict"), [("manual", True), ("ci", False)])
def test_identical_duplicates_that_record_different_producers_are_refused(
    tmp_path: Path, second: str, conflict: bool
) -> None:
    bundles_dir = tmp_path / "data" / "bundles"
    for directory, producer in (("a", "ci"), ("b", second)):
        (bundles_dir / directory).mkdir(parents=True)
        (bundles_dir / directory / "dup.json").write_text(json.dumps(MINIMAL_BUNDLE), encoding="utf-8")
        (bundles_dir / directory / "dup.manifest.json").write_text(json.dumps({"producer": producer}), encoding="utf-8")

    def run() -> None:
        ExplorerPipeline().run(
            tmp_path / "data",
            tmp_path / "out",
            bundle_url_prefix="/results/data/bundles",
            read_model_version=EXPLORER_PRODUCER_READ_MODEL_VERSION,
        )

    if conflict:
        with pytest.raises(DuplicateResultIdError):
            run()
    else:
        run()


@pytest.mark.parametrize(("second", "conflict"), [("manual", True), ("ci", False)])
def test_tpcdi_duplicates_by_run_id_must_agree_on_the_producer(tmp_path: Path, second: str, conflict: bool) -> None:
    seen: dict = {}
    published = []
    for index, (spelling, producer) in enumerate((("tpcdi", "ci"), ("TPC-DI", second))):
        bundle = copy.deepcopy(MINIMAL_BUNDLE)
        bundle["benchmark"] = {**bundle["benchmark"], "id": spelling}
        bundle["run"]["id"] = "shared-run"
        path = tmp_path / f"bundle{index}.json"
        entry = SimpleNamespace(
            result_id=f"result-{index}", trust_label="community", visibility="public", producer=producer
        )

        def check(path: Path = path, bundle: dict = bundle, entry: SimpleNamespace = entry):
            return _is_duplicate_bundle(path, bundle, json.dumps(bundle).encode() + str(index).encode(), entry, seen)

        if index == 1 and conflict:
            with pytest.raises(DuplicateResultIdError):
                check()
        else:
            published.append(check())

    assert published == ([False] if conflict else [False, True])
