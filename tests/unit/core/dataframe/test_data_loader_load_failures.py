from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.dataframe.data_loader import DataFrameDataLoader

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Benchmark:
    name = "load_failure"

    def __init__(self, tables: dict[str, Path]) -> None:
        self.tables = tables

    def get_schema(self) -> dict:
        return {"lineitem": {"columns": [{"name": "id", "type": "INTEGER"}]}}


@pytest.mark.parametrize("name", ["lineitem.tbl", "lineitem.csv"])
def test_failed_conversion_stops_and_names_the_table(tmp_path: Path, name: str) -> None:
    source = tmp_path / name
    source.write_text("not_a_number\n")
    loader = DataFrameDataLoader(platform="polars", cache_dir=tmp_path / "cache")

    with pytest.raises(RuntimeError, match=f"Failed to convert table lineitem from {name} to Parquet: .*not_a_number"):
        loader.prepare_benchmark_data(_Benchmark({"lineitem": source}), scale_factor=0.01, data_dir=tmp_path)
