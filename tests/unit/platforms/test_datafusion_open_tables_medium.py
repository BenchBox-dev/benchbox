from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.format_converters import ConversionOptions, DeltaConverter, IcebergConverter

pytest.importorskip("datafusion")
wheel = pytest.importorskip("benchbox_datagen")
pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

from benchbox.platforms.datafusion import DataFusionAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

COLUMNS = {"columns": [{"name": "Id", "type": "BIGINT"}, {"name": "label", "type": "VARCHAR(10)"}]}


def _rows(directory: Path, table_format: str | None) -> dict[str, list[dict]]:
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        options={
            "datagen_backend": "native",
            "datagen_backend_version": wheel.__version__,
            **({"table_format": table_format} if table_format else {}),
        },
    )
    benchmark = get_benchmark_instance(config, benchmark_class=get_core_benchmark_class("tpch"), output_dir=directory)
    _ensure_data_generated(benchmark, config)
    adapter = DataFusionAdapter(working_dir=str(directory / "work"), requested_table_format=table_format)
    connection = adapter.create_connection()
    adapter.create_schema(benchmark, connection)
    counts, *_ = adapter.load_data(benchmark, connection, directory)
    return {
        "counts": counts,
        "lineitem": connection.sql(
            "SELECT count(*) AS n, sum(l_quantity) AS q, min(l_shipdate) AS d, max(l_comment) AS c FROM lineitem"
        ).to_pylist(),
    }


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_directly_written_tables_load_the_same_rows_as_delimited_files(tmp_path: Path, table_format: str) -> None:
    assert _rows(tmp_path / table_format, table_format) == _rows(tmp_path / "delimited", None)


@pytest.mark.parametrize(
    ("converter", "load"),
    [(DeltaConverter, "_load_table_delta"), (IcebergConverter, "_load_table_iceberg")],
)
@pytest.mark.parametrize("ids", [[1, 2, 3], []])
def test_converted_tables_load_with_lower_case_columns_even_when_empty(
    tmp_path: Path, converter: type, load: str, ids: list[int]
) -> None:
    source = tmp_path / "items.parquet"
    pq.write_table(
        pa.table({"Id": pa.array(ids, pa.int64()), "label": pa.array(["x"] * len(ids), pa.string())}), source
    )
    result = converter().convert([source], "items", COLUMNS, ConversionOptions(validate_row_count=False))
    adapter = DataFusionAdapter(working_dir=str(tmp_path / "work"))
    connection = adapter.create_connection()

    assert getattr(adapter, load)(connection, "items", Path(result.output_files[0])) == len(ids)

    assert sorted(row["id"] for row in connection.sql("SELECT id, label FROM items").to_pylist()) == ids
