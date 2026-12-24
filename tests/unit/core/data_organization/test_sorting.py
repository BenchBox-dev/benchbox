from __future__ import annotations

from pathlib import Path

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.data_organization.validation import resolve_data_organization
from benchbox.utils.native_datagen import NativeLibraryRequest, build_library_layout, write_native_organized_tables

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_build_library_layout_translates_sort_partition_and_row_group_size():
    config = DataOrganizationConfig(
        table_configs={"orders": [SortColumn("o_orderdate", SortOrder.DESC), SortColumn("o_orderkey", SortOrder.ASC)]},
        table_partition_configs={"orders": ["o_orderstatus"]},
        row_group_size=50_000,
    )
    layout = build_library_layout(config, ["orders", "nation"])
    assert layout == {
        "orders": {
            "sort": [
                {"column": "o_orderstatus", "direction": "asc", "nulls": "last"},
                {"column": "o_orderdate", "direction": "desc", "nulls": "last"},
                {"column": "o_orderkey", "direction": "asc", "nulls": "last"},
            ],
            "parquet": {"row_group_rows": 50_000},
        }
    }


def test_build_library_layout_translates_zorder_and_hilbert_clustering():
    z_cfg = DataOrganizationConfig(
        table_cluster_configs={"lineitem": ["l_shipdate", "l_partkey"]},
        clustering_method="z_order",
    )
    assert build_library_layout(z_cfg, ["lineitem"]) == {
        "lineitem": {
            "clustering": {"method": "zorder", "columns": ["l_shipdate", "l_partkey"]},
            "parquet": {"row_group_rows": 122_880},
        }
    }

    h_cfg = DataOrganizationConfig(
        table_cluster_configs={"lineitem": ["l_shipdate", "l_partkey", "l_suppkey"]},
        clustering_method="hilbert",
    )
    assert build_library_layout(h_cfg, ["lineitem"]) == {
        "lineitem": {
            "clustering": {"method": "hilbert", "columns": ["l_shipdate", "l_partkey", "l_suppkey"]},
            "parquet": {"row_group_rows": 122_880},
        }
    }


def test_build_library_layout_forwards_partition_by_with_clustering():
    cfg = DataOrganizationConfig(
        table_partition_configs={"lineitem": ["l_returnflag"]},
        table_cluster_configs={"lineitem": ["l_shipdate", "l_partkey"]},
        clustering_method="z_order",
        output_format="iceberg",
        physical_partitioning=True,
    )
    assert build_library_layout(cfg, ["lineitem"]) == {
        "lineitem": {
            "partition_by": ["l_returnflag"],
            "max_partitions": 1024,
            "clustering": {"method": "zorder", "columns": ["l_shipdate", "l_partkey"]},
            "parquet": {"row_group_rows": 122_880},
        }
    }


def test_build_library_layout_rejects_sort_and_cluster_on_same_table():
    config = DataOrganizationConfig(
        table_configs={"lineitem": [SortColumn("l_orderkey")]},
        table_cluster_configs={"lineitem": ["l_shipdate", "l_partkey"]},
    )
    with pytest.raises(ValueError, match="cannot specify both sort and clustering"):
        build_library_layout(config, ["lineitem"])


def test_validate_organization_config_rejects_sort_and_cluster_on_same_table():
    schemas = {
        "lineitem": {
            "columns": [
                {"name": "l_orderkey", "type": "INTEGER"},
                {"name": "l_partkey", "type": "INTEGER"},
                {"name": "l_shipdate", "type": "DATE"},
            ]
        }
    }
    config = DataOrganizationConfig(
        table_configs={"lineitem": [SortColumn("l_orderkey")]},
        table_cluster_configs={"lineitem": ["l_shipdate", "l_partkey"]},
    )
    with pytest.raises(ValueError, match="cannot specify both sort and clustering"):
        resolve_data_organization(config, schemas)


def test_write_native_organized_tables_applies_explicit_row_group_size(tmp_path: Path):
    pytest.importorskip("benchbox_datagen")
    config = DataOrganizationConfig(
        table_configs={"nation": [SortColumn("n_nationkey", SortOrder.DESC)]},
        compression="none",
        row_group_size=10,
    )
    generation, paths = write_native_organized_tables(
        NativeLibraryRequest("tpch", 0.01),
        tmp_path,
        config=config,
        all_tables=["nation", "region"],
        organization_dir=tmp_path,
    )
    assert isinstance(paths["nation"], Path)
    assert paths["nation"].suffix == ".parquet"
    assert not (tmp_path / "nation.tbl").exists()
    assert (tmp_path / "region.tbl").is_file()
    assert generation.files["nation"].layout_hash is not None
    footer = pq.read_metadata(paths["nation"])
    assert footer.num_rows == 25
    assert footer.num_row_groups == 3
    assert footer.row_group(0).num_rows == 10
    assert pq.read_table(paths["nation"]).column("n_nationkey").to_pylist() == list(range(24, -1, -1))
