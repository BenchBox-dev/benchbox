from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from _project.scripts import measure_datagen_and_parquet as measure

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
