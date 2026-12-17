from pathlib import Path

import pytest

from benchbox.core.semi_structured.events import EventSpec
from benchbox.core.semi_structured.writes import run_writes

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("rows", [1, 3])
def test_write_suite_reopens_outputs_without_changing_existing_files(tmp_path: Path, rows: int) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")

    existing = tmp_path / "native.db"
    existing.write_bytes(b"user-owned input")
    spec = EventSpec(rows=rows, profile="metadata", drift=0.5, evolution=True)
    results = run_writes(tmp_path, spec, codec="snappy", row_group_size=2048)

    assert {name: result["physical_layout"]["layout"] for name, result in results.items()} == {
        "ndjson_to_native": "native",
        "native_to_unshredded": "unshredded",
        "native_to_shredded": "envelope",
        "shredded_to_shredded": "envelope",
        "parquet_to_native_checkpoint": "native",
        "heterogeneous_append": "mixed",
        "new_shredding_layout_rewrite": "deep",
        "nested_update": "native",
    }
    append = results["heterogeneous_append"]["physical_layout"]
    assert [member["rows"] for member in append["members"]] == [rows, 1]
    assert results["nested_update"]["rows"] == 1
    assert results["nested_update"]["physical_layout"]["rows"] == rows
    assert results["parquet_to_native_checkpoint"]["durability"] == "checkpoint_reopened"
    assert all(result["output_bytes"] > 0 and result["input_bytes"] > 0 for result in results.values())
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"user-owned input"


def test_empty_write_workload_leaves_destination_uncreated(tmp_path: Path) -> None:
    directory = tmp_path / "writes"
    with pytest.raises(ValueError, match="at least one event"):
        run_writes(directory, EventSpec(rows=0))
    assert not directory.exists()
