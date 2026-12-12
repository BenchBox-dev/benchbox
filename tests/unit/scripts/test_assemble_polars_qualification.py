from __future__ import annotations

import json
from collections.abc import Set as AbstractSet
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scripts import assemble_polars_qualification as assembler
from scripts.version_matrix_specs import POLARS_22

pytestmark = [pytest.mark.unit, pytest.mark.fast]

COMMIT = "0123456789abcdef0123456789abcdef01234567"
SPEC = replace(
    POLARS_22,
    versions=("1.44.2", "2.2.0"),
    setup_versions=(("A", ("1.44.2", "2.2.0")), ("B", ("2.2.0",))),
    benchmarks=(("tpch", 10.0), ("tpcds", 10.0)),
    expected_queries=(("tpch", 2), ("tpcds", 3)),
)


def _result(
    benchmark: str, queries: dict[str, int], *, stream: int, extra: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    rows = [
        {"id": query, "stream": stream, "iter": 1, "run_type": "measurement", "rows": count, "status": "SUCCESS"}
        for query, count in queries.items()
    ]
    return {
        "benchmark": {"id": benchmark, "scale_factor": 10},
        "platform": {"name": "duckdb"},
        "queries": [*rows, *(extra or [])],
    }


def _write(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _gate_file(tmp_path: Path, failed: AbstractSet[tuple[str, str, str]] = frozenset()) -> Path:
    lines = [
        f"{benchmark}\t{version}\t{setup}\t{1 if (benchmark, version, setup) in failed else 0}"
        for benchmark in ("tpch", "tpcds")
        for setup, versions in SPEC.setup_versions
        for version in versions
    ]
    path = tmp_path / "gate-statuses.tsv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _results(tmp_path: Path, *, tpcds_41: int = 12) -> list[Path]:
    tpch = _write(
        tmp_path / "tpch.json",
        _result(
            "tpch",
            {"1": 4, "2": 5},
            stream=0,
            extra=[{"id": "1", "stream": 0, "iter": 1, "run_type": "warmup", "rows": 99, "status": "SUCCESS"}],
        ),
    )
    tpcds_queries = {"40": 100, "41": tpcds_41, "42": 11}
    tpcds = _write(
        tmp_path / "tpcds.json",
        {
            **_result("tpcds", tpcds_queries, stream=1),
            "queries": [
                *_result("tpcds", tpcds_queries, stream=1)["queries"],
                *_result("tpcds", {"40": 7, "41": 7, "42": 7}, stream=2)["queries"],
            ],
        },
    )
    return [tpch, tpcds]


@pytest.fixture
def clean_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assembler, "_git", lambda repo_root, *arguments: "" if arguments[0] == "status" else COMMIT)


def test_the_file_has_the_qualification_schema_and_the_checkout_commit(tmp_path: Path, clean_checkout: None) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))

    qualification = assembler.assemble(SPEC, statuses, _results(tmp_path), repo_root=tmp_path)

    assert sorted(qualification) == [
        "eligibility",
        "known_divergences",
        "probe",
        "reference",
        "scale_factor",
        "schema_version",
    ]
    assert qualification["schema_version"] == "1"
    assert qualification["scale_factor"] == 10
    assert qualification["probe"]["benchbox_commit"] == COMMIT
    assert "ClickBench" in qualification["probe"]["method"]
    assert qualification["reference"]["engine"] == "duckdb-sql"
    assert qualification["reference"]["row_counts"] == {
        "tpcds": {"1:40": 100, "1:41": 12, "1:42": 11},
        "tpch": {"0:1": 4, "0:2": 5},
    }
    assert len(qualification["eligibility"]) == 6
    assert all(row["clean"] for row in qualification["eligibility"])


def test_a_failed_gate_row_is_not_clean(tmp_path: Path, clean_checkout: None) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path, failed={("tpcds", "2.2.0", "B")}))

    qualification = assembler.assemble(SPEC, statuses, _results(tmp_path), repo_root=tmp_path)

    unclean = [row for row in qualification["eligibility"] if not row["clean"]]
    assert unclean == [{"benchmark": "tpcds", "clean": False, "setup": "B", "version": "2.2.0"}]


def test_tpcds_query_41_is_recorded_as_the_known_divergence(tmp_path: Path, clean_checkout: None) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))

    qualification = assembler.assemble(SPEC, statuses, _results(tmp_path), repo_root=tmp_path)

    assert qualification["known_divergences"] == {"tpcds": {"1:41": {"observed": 10, "reference": 12}}}


def test_no_divergence_is_recorded_when_the_reference_already_returns_ten_rows(
    tmp_path: Path, clean_checkout: None
) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))

    qualification = assembler.assemble(SPEC, statuses, _results(tmp_path, tpcds_41=10), repo_root=tmp_path)

    assert qualification["known_divergences"] == {}


def test_a_dirty_checkout_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        assembler, "_git", lambda repo_root, *arguments: " M scripts/x.py" if arguments[0] == "status" else COMMIT
    )
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))

    with pytest.raises(ValueError, match="uncommitted changes"):
        assembler.assemble(SPEC, statuses, _results(tmp_path), repo_root=tmp_path)


def test_a_missing_or_extra_gate_row_is_refused(tmp_path: Path, clean_checkout: None) -> None:
    gate = _gate_file(tmp_path)
    lines = gate.read_text(encoding="utf-8").splitlines()

    gate.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no gate status for"):
        assembler.assemble(SPEC, assembler.read_gate_statuses(gate), _results(tmp_path), repo_root=tmp_path)

    gate.write_text("\n".join([*lines, "tpch\t2.0.0\tA\t0"]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="outside the spec"):
        assembler.assemble(SPEC, assembler.read_gate_statuses(gate), _results(tmp_path), repo_root=tmp_path)


def test_a_reference_with_the_wrong_query_count_or_a_failed_query_is_refused(
    tmp_path: Path, clean_checkout: None
) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))
    tpch, tpcds = _results(tmp_path)
    _write(tpch, _result("tpch", {"1": 4}, stream=0))

    with pytest.raises(ValueError, match="expected 2"):
        assembler.assemble(SPEC, statuses, [tpch, tpcds], repo_root=tmp_path)

    payload = _result("tpch", {"1": 4, "2": 5}, stream=0)
    payload["queries"][0]["status"] = "FAILED"
    _write(tpch, payload)
    with pytest.raises(ValueError, match="did not succeed"):
        assembler.assemble(SPEC, statuses, [tpch, tpcds], repo_root=tmp_path)


def test_a_benchmark_without_a_result_file_is_refused(tmp_path: Path, clean_checkout: None) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))

    with pytest.raises(ValueError, match="no DuckDB result file for: tpcds"):
        assembler.assemble(SPEC, statuses, _results(tmp_path)[:1], repo_root=tmp_path)


def test_main_writes_the_qualification_file_the_analyzer_loads(
    tmp_path: Path, clean_checkout: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(assembler.POLARS_STUDIES, "polars-22", SPEC)
    output = tmp_path / "out" / "qualification.json"
    tpch, tpcds = _results(tmp_path)

    status = assembler.main(
        [
            "--gate-statuses",
            str(_gate_file(tmp_path)),
            "--duckdb-result",
            str(tpch),
            "--duckdb-result",
            str(tpcds),
            "--output",
            str(output),
        ]
    )

    written = json.loads(output.read_text(encoding="utf-8"))
    assert status == 0
    assert written["probe"]["benchbox_commit"] == COMMIT
    assert output.read_text(encoding="utf-8").endswith("}\n")


def test_a_reference_that_is_not_a_duckdb_result_at_the_spec_scale_is_refused(
    tmp_path: Path, clean_checkout: None
) -> None:
    statuses = assembler.read_gate_statuses(_gate_file(tmp_path))
    tpch, tpcds = _results(tmp_path)
    payload = _result("tpch", {"1": 4, "2": 5}, stream=0)

    _write(tpch, {**payload, "platform": {"name": "polars-df"}})
    with pytest.raises(ValueError, match="not a duckdb result"):
        assembler.assemble(SPEC, statuses, [tpch, tpcds], repo_root=tmp_path)

    _write(tpch, {**payload, "benchmark": {"id": "tpch", "scale_factor": 1}})
    with pytest.raises(ValueError, match="scale factor 1"):
        assembler.assemble(SPEC, statuses, [tpch, tpcds], repo_root=tmp_path)
