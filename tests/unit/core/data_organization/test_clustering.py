from __future__ import annotations

from pathlib import Path

import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.data_organization.validation import resolve_data_organization
from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_organized_tables

pytestmark = [pytest.mark.unit, pytest.mark.fast]


_WIDENED_SCHEMA = {
    "events": {
        "columns": [
            {"name": "id", "type": "BIGINT"},
            {"name": "flag", "type": "BOOLEAN"},
            {"name": "amount", "type": "DECIMAL(12, 2)"},
            {"name": "day", "type": "DATE"},
            {"name": "ts", "type": "TIMESTAMP"},
            {"name": "region", "type": "VARCHAR(16)"},
            {"name": "score", "type": "DOUBLE"},
        ]
    }
}


@pytest.mark.parametrize("method", ["z_order", "hilbert"])
def test_validation_accepts_widened_clustering_types(method: str):
    config = DataOrganizationConfig(
        table_cluster_configs={"events": ["id", "flag", "amount", "day", "ts", "region"]},
        clustering_method=method,
    )
    resolved = resolve_data_organization(config, _WIDENED_SCHEMA)
    assert resolved.table_cluster_configs["events"] == ["id", "flag", "amount", "day", "ts", "region"]


def test_validation_accepts_single_column_zorder_and_rejects_single_column_hilbert():
    z_cfg = DataOrganizationConfig(table_cluster_configs={"events": ["id"]}, clustering_method="z_order")
    assert resolve_data_organization(z_cfg, _WIDENED_SCHEMA).table_cluster_configs["events"] == ["id"]

    h_cfg = DataOrganizationConfig(table_cluster_configs={"events": ["id"]}, clustering_method="hilbert")
    with pytest.raises(ValueError, match="at least 2 columns"):
        resolve_data_organization(h_cfg, _WIDENED_SCHEMA)


@pytest.mark.parametrize("method", ["z_order", "hilbert"])
def test_validation_rejects_float_cluster_column(method: str):
    config = DataOrganizationConfig(
        table_cluster_configs={"events": ["id", "score"]},
        clustering_method=method,
    )
    with pytest.raises(ValueError, match="unsupported:"):
        resolve_data_organization(config, _WIDENED_SCHEMA)


@pytest.mark.parametrize("method", ["z_order", "hilbert"])
def test_validation_rejects_more_than_16_cluster_columns(method: str):
    schema = {"wide": {"columns": [{"name": f"c{i}", "type": "INTEGER"} for i in range(17)]}}
    config = DataOrganizationConfig(
        table_cluster_configs={"wide": [f"c{i}" for i in range(17)]},
        clustering_method=method,
    )
    with pytest.raises(ValueError, match="at most 16 columns"):
        resolve_data_organization(config, schema)
