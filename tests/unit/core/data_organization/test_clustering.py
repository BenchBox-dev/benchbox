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


def _zorder_2d_key(a: int, b: int) -> int:
    x = (a ^ (1 << 63)) & ((1 << 64) - 1)
    y = (b ^ (1 << 63)) & ((1 << 64) - 1)
    out = 0
    for bit in range(63, -1, -1):
        out = (out << 2) | (((y >> bit) & 1) << 1) | ((x >> bit) & 1)
    return out


def _hilbert_2d_key(a: int, b: int) -> int:
    x = [(a ^ (1 << 63)) & ((1 << 64) - 1), (b ^ (1 << 63)) & ((1 << 64) - 1)]
    q = 1 << 63
    while q > 1:
        p = q - 1
        for i in range(2):
            if x[i] & q:
                x[0] ^= p
            else:
                t = (x[0] ^ x[i]) & p
                x[0] ^= t
                x[i] ^= t
        q >>= 1
    x[1] ^= x[0]
    t = 0
    q = 1 << 63
    while q > 1:
        if x[1] & q:
            t ^= q - 1
        q >>= 1
    x[0] ^= t
    x[1] ^= t
    out = 0
    for bit in range(63, -1, -1):
        out = (out << 2) | (((x[0] >> bit) & 1) << 1) | ((x[1] >> bit) & 1)
    return out


def test_native_wheel_executes_distinct_zorder_and_hilbert_clustering(tmp_path: Path):
    from collections import Counter

    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_tables

    pytest.importorskip("benchbox_datagen")
    plain_gen = write_native_tables(
        NativeLibraryRequest("tpch", 0.01, table_format="parquet"), tmp_path / "plain", tables=["orders"]
    )
    plain_table = pq.read_table(plain_gen.files["orders"].path)
    plain_rows = Counter(tuple(row.values()) for row in plain_table.to_pylist())
    plain_pairs = list(
        zip(
            plain_table.column("o_custkey").to_pylist(),
            plain_table.column("o_orderkey").to_pylist(),
            strict=True,
        )
    )
    expected_zorder = [
        orderkey for _, orderkey in sorted(plain_pairs, key=lambda pair: (_zorder_2d_key(pair[0], pair[1]), pair[1]))
    ]
    expected_hilbert = [
        orderkey for _, orderkey in sorted(plain_pairs, key=lambda pair: (_hilbert_2d_key(pair[0], pair[1]), pair[1]))
    ]
    assert expected_zorder != expected_hilbert

    for method, expected_order in (("z_order", expected_zorder), ("hilbert", expected_hilbert)):
        config = DataOrganizationConfig(
            table_cluster_configs={"orders": ["o_custkey", "o_orderkey"]},
            clustering_method=method,
            compression="none",
            row_group_size=500,
        )
        out_dir = tmp_path / method
        out_dir.mkdir()
        generation, paths = write_native_organized_tables(
            NativeLibraryRequest("tpch", 0.01), out_dir, config=config, all_tables=["orders"], organization_dir=out_dir
        )
        path = paths["orders"]
        assert isinstance(path, Path)
        assert path.is_file()
        assert generation.files["orders"].layout_hash is not None
        table = pq.read_table(path)
        assert table.num_rows == 15000
        assert pq.read_metadata(path).num_row_groups == 30
        assert Counter(tuple(row.values()) for row in table.to_pylist()) == plain_rows
        assert table.column("o_orderkey").to_pylist() == expected_order
