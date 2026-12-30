from __future__ import annotations

import json
from pathlib import Path

import corpus_compliance_snapshot as snapshot_script
import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import EXPLORER_SEQUENCE_READ_MODEL_VERSION
from _project.scripts.explorer_pipeline.medians import cohort_key_text
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from benchbox.core.results.query_workload_policy import (
    CLICKBENCH_Q43_REVISION_LIMIT_OFFSET,
)
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CLICKBENCH_Q43_REVISED_WORKLOAD_TAG = f"q43-{CLICKBENCH_Q43_REVISION_LIMIT_OFFSET}"


def _clickbench_run(name: str, q43_ms: float, *, revised: bool) -> dict:
    data = scored_minimal_bundle(500.0)
    data["run"]["id"] = name
    data["benchmark"] = {"id": "clickbench", "name": "ClickBench", "scale_factor": 1.0, "test_type": "power"}
    if revised:
        data["benchmark"]["query_revisions"] = {"Q43": CLICKBENCH_Q43_REVISION_LIMIT_OFFSET}
    data["platform"] = {"name": name, "version": "1.2.0"}
    data["execution"] = {}
    data["summary"]["queries"] = {"total": 2, "passed": 2, "failed": 0}
    data["queries"] = [
        {"id": "Q1", "ms": 10.0, "rows": 10, "status": "SUCCESS", "run_type": "measurement", "iter": 1, "stream": 0},
        {"id": "Q43", "ms": q43_ms, "rows": 10, "status": "SUCCESS", "run_type": "measurement", "iter": 1, "stream": 0},
    ]
    return data


def _build(tmp_path: Path, bundles: dict[str, dict], **kwargs: int) -> Path:
    bundles_dir = tmp_path / "data" / "bundles"
    bundles_dir.mkdir(parents=True)
    for name, payload in bundles.items():
        (bundles_dir / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    ExplorerPipeline().run(tmp_path / "data", tmp_path / "out", **kwargs)
    return tmp_path / "out" / "results.duckdb"


MIXED_CLICKBENCH = {
    "legacy-a": (12.0, False),
    "legacy-b": (18.0, False),
    "revised-a": (90.0, True),
    "revised-b": (110.0, True),
    "revised-c": (130.0, True),
}


def _mixed(tmp_path: Path, **kwargs: int) -> Path:
    return _build(
        tmp_path,
        {name: _clickbench_run(name, q43_ms, revised=rev) for name, (q43_ms, rev) in MIXED_CLICKBENCH.items()},
        **kwargs,
    )


def test_revised_and_legacy_clickbench_results_rank_in_separate_cohorts(tmp_path: Path) -> None:
    db = _mixed(tmp_path)

    with duckdb.connect(str(db), read_only=True) as con:
        rows = con.execute(
            "SELECT workload_revision, power_sequence, cohort_key, total_in_cohort, count(*), max(rank) "
            "FROM benchmark_rankings GROUP BY ALL ORDER BY workload_revision NULLS FIRST"
        ).fetchall()
        result_revisions = dict(con.execute("SELECT workload_revision, count(*) FROM results GROUP BY ALL").fetchall())
        medians = dict(con.execute("SELECT cohort_key, count(*) FROM identity_medians GROUP BY ALL").fetchall())

    assert len(rows) == 2
    (
        (leg_rev, leg_seq, leg_key, leg_total, leg_count, leg_max),
        (
            rev,
            rev_seq,
            rev_key,
            rev_total,
            rev_count,
            rev_max,
        ),
    ) = rows
    assert leg_rev is None and rev == CLICKBENCH_Q43_REVISED_WORKLOAD_TAG
    assert leg_seq is None and rev_seq is None
    assert rev_key == f"{leg_key}/{CLICKBENCH_Q43_REVISED_WORKLOAD_TAG}"
    assert (leg_total, leg_count, leg_max) == (2, 2, 2)
    assert (rev_total, rev_count, rev_max) == (3, 3, 3)
    assert result_revisions == {None: 2, CLICKBENCH_Q43_REVISED_WORKLOAD_TAG: 3}
    assert medians == {leg_key: 2, rev_key: 3}


def test_matrix_cells_and_meta_cohorts_carry_workload_revision(tmp_path: Path) -> None:
    db = _mixed(tmp_path)

    with duckdb.connect(str(db), read_only=True) as con:
        cells = {
            row[0]: row[1]
            for row in con.execute(
                "SELECT workload_revision, count(DISTINCT result_id) FROM benchmark_matrix_cells GROUP BY ALL"
            ).fetchall()
        }
        cohorts = con.execute(
            "SELECT cohort_key, cohort_label, cohort_href FROM cohort_metadata GROUP BY ALL ORDER BY 1"
        ).fetchall()

    assert cells == {None: 2, CLICKBENCH_Q43_REVISED_WORKLOAD_TAG: 3}
    assert len(cohorts) == 2
    legacy, revised = sorted(cohorts, key=lambda row: len(row[0]))
    assert revised[0] == f"{legacy[0]}-{CLICKBENCH_Q43_REVISED_WORKLOAD_TAG}"
    assert revised[1] == f"{legacy[1]} ({CLICKBENCH_Q43_REVISED_WORKLOAD_TAG})"
    assert revised[2] == f"{legacy[2]}&workload={CLICKBENCH_Q43_REVISED_WORKLOAD_TAG}"
    assert "workload" not in legacy[0] + legacy[1] + legacy[2]


def test_legacy_only_input_keeps_unsuffixed_cohort_keys_and_null_workload_revision(tmp_path: Path) -> None:
    legacy = {name: _clickbench_run(name, q43_ms, revised=False) for name, (q43_ms, _) in MIXED_CLICKBENCH.items()}
    db = _build(tmp_path, legacy)

    with duckdb.connect(str(db), read_only=True) as con:
        keys = con.execute("SELECT DISTINCT cohort_key, workload_revision FROM benchmark_rankings").fetchall()
        cells = con.execute("SELECT DISTINCT workload_revision FROM benchmark_matrix_cells").fetchall()
        results = con.execute("SELECT DISTINCT workload_revision FROM results").fetchall()

    assert keys == [("clickbench/sf1/power", None)]
    assert cells == [(None,)]
    assert results == [(None,)]


def test_workload_revision_column_is_absent_before_read_model_23(tmp_path: Path) -> None:
    db = _mixed(tmp_path, read_model_version=EXPLORER_SEQUENCE_READ_MODEL_VERSION)

    with duckdb.connect(str(db), read_only=True) as con:
        for table in ("results", "benchmark_rankings", "benchmark_matrix_cells"):
            assert "workload_revision" not in {row[0] for row in con.execute(f"DESCRIBE {table}").fetchall()}


def test_cohort_key_text_and_snapshot_label_append_workload_revision_only_when_set() -> None:
    legacy = ("clickbench", 1.0, "power", None, None, None, None, "native")
    revised = ("clickbench", 1.0, "power", None, None, CLICKBENCH_Q43_REVISED_WORKLOAD_TAG, None, "native")

    assert cohort_key_text(legacy) == "clickbench/sf1/power"
    assert cohort_key_text(revised) == f"clickbench/sf1/power/{CLICKBENCH_Q43_REVISED_WORKLOAD_TAG}"
    assert [snapshot_script.cohort_label(key) for key in (legacy, revised)] == [
        cohort_key_text(key) for key in (legacy, revised)
    ]


def test_cohort_links_keep_a_plus_in_the_workload_tag() -> None:
    from urllib.parse import parse_qs, urlsplit

    from _project.scripts.explorer_pipeline.pipeline import _cohort_href

    tag = "q5-duckdb-hnsw+vector-count-scaled-1536"
    href = _cohort_href("vector_search", 0.1, "power", None, None, tag, None)

    assert parse_qs(urlsplit(href).query)["workload"] == [tag]
