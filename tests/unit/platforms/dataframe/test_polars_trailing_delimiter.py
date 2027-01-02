from __future__ import annotations

import gzip
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

pl = pytest.importorskip("polars")

from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_COLUMNS = ["id", "name"]
_LATE_ROWS = 500


class _Sales:
    def get_schema(self) -> dict[str, Any]:
        return {"sales": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "amount", "type": "DECIMAL(18,2)"}]}}


def _write(path: Path, text: str) -> Path:
    path.write_bytes(gzip.compress(text.encode()) if path.suffix == ".gz" else text.encode())
    return path


def _load(tmp_path: Path, paths: list[Path], columns: list[str] = _COLUMNS, benchmark: Any = None) -> Any:
    adapter = PolarsDataFrameAdapter(working_dir=str(tmp_path / "work"))
    ctx = adapter.create_context()
    rows = adapter.load_table(ctx, "sales", paths, column_names=columns, benchmark=benchmark)
    frame = ctx.get_table("sales").native.collect()
    assert frame.height == rows
    assert frame.columns == columns
    return frame


@pytest.mark.parametrize("names", [("sales.tbl",), ("sales.tbl.1", "sales.tbl.2"), ("sales.tbl.1.gz",)])
def test_rows_ending_with_the_delimiter_load_without_an_extra_column(names: tuple[str, ...], tmp_path: Path) -> None:
    paths = [_write(tmp_path / name, f"{index}|a|\n{index}||\n") for index, name in enumerate(names)]

    frame = _load(tmp_path, paths)

    assert frame.rows() == [row for index in range(len(names)) for row in ((index, "a"), (index, None))]


def test_reading_a_trailing_delimiter_file_directly_hides_the_empty_column(tmp_path: Path) -> None:
    adapter = PolarsDataFrameAdapter(working_dir=str(tmp_path / "work"))
    path = _write(tmp_path / "sales.tbl", "1|a|\n")

    frame = adapter.read_csv(path, delimiter="|", has_header=False, column_names=_COLUMNS)

    assert frame.collect().columns == _COLUMNS


@pytest.mark.parametrize(
    "lines",
    [
        ["1|a|x", "2|b|"],
        ["1|a|", "2|b|x"],
        ["1|a|"] * _LATE_ROWS + ["2|b|x"],
        ["1|a|"] * _LATE_ROWS + ["2|b||x"],
        ["1|a||x"],
        ["1|a||"],
    ],
    ids=[
        "first-row",
        "second-row",
        "late-row",
        "late-row-two-extra-fields",
        "first-row-two-extra-fields",
        "first-row-two-empty-extra-fields",
    ],
)
def test_a_value_beyond_the_declared_columns_stops_the_load(lines: list[str], tmp_path: Path) -> None:
    path = _write(tmp_path / "sales.tbl", "".join(f"{line}\n" for line in lines))

    refusals = (ValueError, pl.exceptions.ComputeError, pl.exceptions.SchemaError)
    with pytest.raises(refusals, match="declared columns|more fields|number of columns"):
        _load(tmp_path, [path])


def test_amounts_are_still_checked_in_a_trailing_delimiter_file(tmp_path: Path) -> None:
    good = _write(tmp_path / "sales.tbl.1", "1|1.50|\n")
    bad = _write(tmp_path / "sales.tbl.2", "2|1.005|\n")

    assert _load(tmp_path, [good], ["id", "amount"], _Sales()).rows() == [(1, Decimal("1.50"))]
    with pytest.raises(pl.exceptions.InvalidOperationError, match="invalid decimal: 1.005"):
        _load(tmp_path, [good, bad], ["id", "amount"], _Sales())


def test_trailing_delimiter_rows_match_datafusion(tmp_path: Path) -> None:
    pytest.importorskip("datafusion")
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    path = _write(tmp_path / "sales.tbl", "1|a|\n2||\n")
    datafusion = DataFusionDataFrameAdapter(working_dir=str(tmp_path / "datafusion"))
    ctx = datafusion.create_context()
    datafusion.load_table(ctx, "sales", [path], column_names=_COLUMNS)
    expected = datafusion.collect(ctx.get_table("sales").native).to_pylist()

    assert _load(tmp_path, [path]).to_dicts() == expected
