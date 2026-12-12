from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from _project.scripts import measure_datagen_and_parquet as measure

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("backend", ["benchbox-datagen", "legacy"])
def test_worker_checks_backend_specific_tpcds_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], backend: str
) -> None:
    from benchbox.core.tpcds.benchmark import TPCDSBenchmark
    from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES

    def write_tables(self):
        tables = {}
        for name in TPCDS_TABLE_NAMES:
            path = tmp_path / f"{name}.dat"
            path.write_bytes(b"1|\n")
            tables[name] = [{"path": path.name, "size_bytes": path.stat().st_size}]
        manifest = {"generator_backend": backend, "tables": tables}
        (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(TPCDSBenchmark, "generate_data", write_tables)
    if backend == "legacy":
        with pytest.raises(ValueError, match="Generated tables differ"):
            measure._run_worker("generate", "tpcds", 1.0, tmp_path, tmp_path, 122880, "legacy")
    else:
        measure._run_worker("generate", "tpcds", 1.0, tmp_path, tmp_path, 122880, None)
        result = json.loads(capsys.readouterr().out.split("RESULT:")[-1])
        assert result["file_count"] == 24 and "dbgen_version" not in result["tables"]


def test_sidecars_do_not_count_as_generated_tables(tmp_path: Path) -> None:
    (tmp_path / "tpcds.idx").write_bytes(b"distribution")
    source = tmp_path / "customer.dat"
    source.write_bytes(b"1|\n")
    manifest = {"tables": {"customer": [{"path": source.name, "size_bytes": 3}]}}
    assert measure._table_sizes(tmp_path, manifest, {"customer"}) == {source.resolve(): 3}
    with pytest.raises(ValueError, match="differ"):
        measure._table_sizes(tmp_path, manifest, {"customer", "store_sales"})
    source.write_bytes(b"")
    with pytest.raises(ValueError, match="incomplete"):
        measure._table_sizes(tmp_path, manifest, {"customer"})


@pytest.mark.parametrize("verdict", [{}, {"passed": False}, {"reference_error": {"status": "error"}}])
def test_requested_parity_must_pass_even_if_both_workers_succeed(verdict: dict) -> None:
    args = argparse.Namespace(skip_convert=False, verify_except_all=True)
    cell = {"generate": {"status": "ok"}, "convert": {"status": "ok"}, "except_all": verdict}
    with pytest.raises(SystemExit, match="tpch sf1"):
        measure._require_success({"sf1": {"tpch": cell}}, args)
