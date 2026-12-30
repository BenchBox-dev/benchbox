from __future__ import annotations

import json
from pathlib import Path

import corpus_compliance_snapshot as snapshot_script
import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import EXPLORER_CORPUS_READ_MODEL_VERSION
from _project.scripts.explorer_pipeline.medians import cohort_key_text
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SEQUENCE = "spec-sequence"


def _run(name: str, power: float, *, sequence: bool) -> dict:
    data = scored_minimal_bundle(power)
    data["run"]["id"] = name
    data["platform"] = {"name": name, "version": "1.2.0"}
    data["execution"] = {}
    if sequence:
        data["benchmark"]["power_stream_policy"] = SEQUENCE
    return data


def _build(tmp_path: Path, bundles: dict[str, dict], **kwargs: int) -> Path:
    bundles_dir = tmp_path / "data" / "bundles"
    bundles_dir.mkdir(parents=True)
    for name, payload in bundles.items():
        (bundles_dir / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    ExplorerPipeline().run(tmp_path / "data", tmp_path / "out", **kwargs)
    return tmp_path / "out" / "results.duckdb"


MIXED = {
    "warm-a": (1000.0, False),
    "warm-b": (900.0, False),
    "cold-a": (800.0, True),
    "cold-b": (700.0, True),
    "cold-c": (600.0, True),
}


def _mixed(tmp_path: Path, **kwargs: int) -> Path:
    return _build(tmp_path, {name: _run(name, power, sequence=seq) for name, (power, seq) in MIXED.items()}, **kwargs)


def test_sequence_and_warm_results_are_ranked_in_separate_cohorts(tmp_path: Path) -> None:
    db = _mixed(tmp_path)

    with duckdb.connect(str(db), read_only=True) as con:
        rows = con.execute(
            "SELECT power_sequence, cohort_key, total_in_cohort, count(*), max(rank) FROM benchmark_rankings "
            "GROUP BY ALL ORDER BY power_sequence NULLS FIRST"
        ).fetchall()

    assert len(rows) == 2
    (warm_sequence, warm_key, warm_total, warm_count, warm_max), (seq, seq_key, seq_total, seq_count, seq_max) = rows
    assert warm_sequence is None and seq == SEQUENCE
    assert seq_key == f"{warm_key}/{SEQUENCE}"
    assert (warm_total, warm_count, warm_max) == (2, 2, 2)
    assert (seq_total, seq_count, seq_max) == (3, 3, 3)


def test_matrix_cells_and_meta_cohorts_carry_the_sequence(tmp_path: Path) -> None:
    db = _mixed(tmp_path)

    with duckdb.connect(str(db), read_only=True) as con:
        cells = {
            row[0]: row[1]
            for row in con.execute(
                "SELECT power_sequence, count(DISTINCT result_id) FROM benchmark_matrix_cells GROUP BY ALL"
            ).fetchall()
        }
        cohorts = con.execute(
            "SELECT cohort_key, cohort_label, cohort_href FROM cohort_metadata GROUP BY ALL ORDER BY 1"
        ).fetchall()

    assert cells == {None: 2, SEQUENCE: 3}
    assert len(cohorts) == 2
    warm, sequence = sorted(cohorts, key=lambda row: len(row[0]))
    assert sequence[0] == f"{warm[0]}-{SEQUENCE}"
    assert sequence[1] == f"{warm[1]} ({SEQUENCE.replace('-', ' ')})"
    assert sequence[2] == f"{warm[2]}&sequence={SEQUENCE}"
    assert "sequence" not in warm[0] + warm[1] + warm[2]


def test_warm_only_input_keeps_unsuffixed_cohort_keys_and_a_null_column(tmp_path: Path) -> None:
    warm = {name: _run(name, power, sequence=False) for name, (power, _) in MIXED.items()}
    db = _build(tmp_path, warm)

    with duckdb.connect(str(db), read_only=True) as con:
        keys = con.execute("SELECT DISTINCT cohort_key, power_sequence FROM benchmark_rankings").fetchall()
        cells = con.execute("SELECT DISTINCT power_sequence FROM benchmark_matrix_cells").fetchall()
        total = con.execute("SELECT DISTINCT total_in_cohort FROM benchmark_rankings").fetchall()

    assert len(keys) == 1 and keys[0][1] is None and "/" in keys[0][0]
    assert SEQUENCE not in keys[0][0]
    assert cells == [(None,)]
    assert total == [(5,)]


def test_the_sequence_column_is_absent_before_its_read_model(tmp_path: Path) -> None:
    db = _mixed(tmp_path, read_model_version=EXPLORER_CORPUS_READ_MODEL_VERSION)

    with duckdb.connect(str(db), read_only=True) as con:
        for table in ("benchmark_rankings", "benchmark_matrix_cells"):
            assert "power_sequence" not in {row[0] for row in con.execute(f"DESCRIBE {table}").fetchall()}


def test_cohort_key_text_and_snapshot_label_append_the_sequence_only_when_set() -> None:
    warm = ("tpch", 1.0, "power", None, None, None, None, "native")
    cold = ("tpch", 1.0, "power", None, SEQUENCE, None, None, "native")
    throughput = ("tpch", 1.0, "throughput", 2, SEQUENCE, None, None, "native")

    assert cohort_key_text(warm) == "tpch/sf1/power"
    assert cohort_key_text(cold) == "tpch/sf1/power/spec-sequence"
    assert cohort_key_text(throughput) == "tpch/sf1/throughput/streams=2/spec-sequence"
    assert [snapshot_script.cohort_label(key) for key in (warm, cold, throughput)] == [
        cohort_key_text(key) for key in (warm, cold, throughput)
    ]
