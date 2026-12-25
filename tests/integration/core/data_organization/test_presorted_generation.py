from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend

pytestmark = [
    pytest.mark.integration,
    pytest.mark.medium,
    pytest.mark.resource_heavy,
]


DELTALAKE_AVAILABLE = importlib.util.find_spec("deltalake") is not None
PYICEBERG_AVAILABLE = importlib.util.find_spec("pyiceberg") is not None


def _count_descending_transitions(values: list[date]) -> int:
    return sum(1 for i in range(1, len(values)) if values[i - 1] > values[i])


def _native_tpch(tmp_path: Path, config: DataOrganizationConfig) -> dict[str, Path | list[Path]]:
    wheel = pytest.importorskip("benchbox_datagen")
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("native", wheel.__version__)
    return generator.generate()


def test_row_count_and_sort_key_monotonic(tmp_path: Path):
    config = DataOrganizationConfig(
        table_configs={"lineitem": [SortColumn(name="l_shipdate", order=SortOrder.ASC)]},
        compression="none",
    )
    outputs = _native_tpch(tmp_path, config)
    output = outputs["lineitem"]
    assert isinstance(output, Path)
    sorted_table = pq.read_table(output)

    assert sorted_table.num_rows == 60175
    assert _count_descending_transitions(sorted_table.column("l_shipdate").to_pylist()) == 0


@pytest.mark.requires_table_formats
@pytest.mark.skipif(not DELTALAKE_AVAILABLE, reason="deltalake package not installed")
def test_delta_sorted_output_writes_readable_delta_table(tmp_path: Path):
    from deltalake import DeltaTable

    config = DataOrganizationConfig(
        table_configs={"region": [SortColumn(name="r_regionkey", order=SortOrder.DESC)]},
        table_partition_configs={"region": ["r_name"]},
        physical_partitioning=True,
        output_format="delta",
        compression="none",
    )
    output = _native_tpch(tmp_path, config)["region"]
    assert isinstance(output, Path)

    assert (output / "_delta_log").exists()
    table = DeltaTable(str(output))
    assert table.metadata().partition_columns == ["r_name"]
    assert table.to_pyarrow_table().num_rows == 5


@pytest.mark.requires_table_formats
@pytest.mark.skipif(not PYICEBERG_AVAILABLE, reason="pyiceberg package not installed")
@pytest.mark.skipif(sys.platform == "win32", reason="pyiceberg generates Unix-style paths incompatible with Windows")
def test_iceberg_sorted_output_writes_iceberg_layout(tmp_path: Path):
    from pyiceberg.table import StaticTable

    from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

    config = DataOrganizationConfig(
        table_configs={"region": [SortColumn(name="r_regionkey", order=SortOrder.DESC)]},
        table_partition_configs={"region": ["r_name"]},
        physical_partitioning=True,
        output_format="iceberg",
        compression="none",
    )
    output = _native_tpch(tmp_path, config)["region"]
    assert isinstance(output, Path)

    assert (output / "metadata").exists()
    metadata = resolve_iceberg_metadata_file(output)
    assert metadata is not None
    static = StaticTable.from_metadata(str(metadata))
    assert len(static.spec().fields) == 1
    assert static.spec().fields[0].name == "r_name"
    assert static.scan().to_arrow().num_rows == 5
