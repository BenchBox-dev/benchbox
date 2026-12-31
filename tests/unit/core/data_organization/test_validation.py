from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.data_organization.validation import resolve_data_organization
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import generate_native_benchmark_tables

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SCHEMAS = {
    "Events": {
        "columns": [
            {"name": "EventDate", "type": "DATE"},
            {"name": "UserID", "type": "BIGINT"},
            {"name": "Flag", "type": "BOOLEAN"},
            {"name": "Score", "type": "DECIMAL(9,2)"},
            {"name": "userid2", "type": "INTEGER"},
            {"name": "USERID2", "type": "INTEGER"},
        ]
    },
    "other": {"columns": {"id": {"type": "INTEGER"}, "name": {"type": "VARCHAR(10)"}}},
}


def _resolve(tables=None, **kwargs):
    return resolve_data_organization(DataOrganizationConfig(**kwargs), SCHEMAS, tables)


def test_references_resolve_to_the_declared_table_and_column_names():
    resolved = _resolve(
        table_configs={"OTHER": [SortColumn("NAME")]},
        table_partition_configs={"OTHER": ["ID"]},
        table_cluster_configs={"events": ["userid", "FLAG"]},
        table_clustering_methods={"events": "hilbert"},
    )

    assert [column.name for column in resolved.get_sort_columns_for_table("other")] == ["name"]
    assert resolved.get_partition_columns_for_table("other") == ["id"]
    assert resolved.get_cluster_columns_for_table("Events") == ["UserID", "Flag"]
    assert resolved.get_clustering_method_for_table("EVENTS") == "hilbert"


def test_global_columns_are_resolved_for_each_table_in_scope():
    resolved = _resolve(tables=["other"], sort_columns=[SortColumn("ID")], partition_by=["NAME"])

    assert [column.name for column in resolved.get_sort_columns_for_table("other")] == ["id"]
    assert resolved.get_partition_columns_for_table("other") == ["name"]
    assert resolved.get_sort_columns_for_table("Events") == []


def test_a_global_column_missing_from_a_table_in_scope_is_refused_but_not_out_of_scope():
    assert _resolve(tables=["Events"], partition_by=["EventDate"]).get_partition_columns_for_table("Events")
    with pytest.raises(ValueError, match="Unknown column 'EventDate'.*'other'"):
        _resolve(partition_by=["EventDate"])


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"table_configs": {"missing": [SortColumn("id")]}}, "Unknown table 'missing'"),
        ({"table_configs": {"other": [SortColumn("nope")]}}, "Unknown column 'nope'"),
        ({"table_configs": {"Events": [SortColumn("UserId2")]}}, "ambiguous"),
        ({"table_configs": {"other": [SortColumn("id")], "OTHER": [SortColumn("id")]}}, "ambiguous"),
        (
            {
                "table_configs": {"Events": [SortColumn("EventDate")]},
                "table_cluster_configs": {"Events": ["UserID", "Flag"]},
            },
            "cannot specify both sort and clustering",
        ),
        ({"table_cluster_configs": {"Events": ["UserID"]}, "clustering_method": "hilbert"}, "at least 2 columns"),
        (
            {"table_cluster_configs": {"Events": ["UserID"]}, "table_clustering_methods": {"Events": "morton"}},
            "Invalid clustering_method: 'morton'",
        ),
        ({"table_clustering_methods": {"other": "hilbert"}}, "has no cluster columns"),
    ],
)
def test_invalid_layouts_fail_before_output(kwargs, message):
    with pytest.raises(ValueError, match=message):
        _resolve(**kwargs)


def test_a_per_table_clustering_method_overrides_the_global_one():
    resolved = _resolve(
        table_cluster_configs={"Events": ["UserID", "Flag"]},
        clustering_method="hilbert",
        table_clustering_methods={"Events": "z_order"},
    )

    assert resolved.get_clustering_method_for_table("Events") == "z_order"


def test_the_input_configuration_is_left_untouched():
    config = DataOrganizationConfig(table_configs={"events": [SortColumn("userid")]}, sort_columns=[])
    resolve_data_organization(config, SCHEMAS)

    assert [column.name for column in config.table_configs["events"]] == ["userid"]


class _Generator:
    scale_factor = 1.0
    native_options_in_identity = False

    def __init__(self, config):
        self._data_organization_config = config
        self.written = False

    validate_native_organization = TPCHDataGenerator.validate_native_organization

    def native_organization_schemas(self):
        return None


def test_shared_native_generation_refuses_an_invalid_layout_before_writing(monkeypatch, tmp_path):
    wrote = []
    monkeypatch.setattr("benchbox.utils.native_datagen.write_native_tables", lambda *a, **k: wrote.append(a))
    generator = _Generator(DataOrganizationConfig(table_configs={"other": [SortColumn("nope")]}))

    with pytest.raises(ValueError, match="Unknown column 'nope'"):
        generate_native_benchmark_tables(generator, "demo", tmp_path, label="Demo", expected_rows={}, schemas=SCHEMAS)

    assert wrote == []


@pytest.mark.parametrize(
    ("generator_type", "table", "bad_layout"),
    [
        (TPCHDataGenerator, "region", {"table_configs": {"region": [{"name": "r_nope"}]}}),
        (
            TPCHDataGenerator,
            "nation",
            {"table_cluster_configs": {"nation": ["n_nationkey"]}, "clustering_method": "hilbert"},
        ),
        (TPCDSDataGenerator, "reason", {"table_configs": {"reason": [{"name": "r_nope"}]}}),
        (
            TPCDSDataGenerator,
            "item",
            {"table_cluster_configs": {"item": ["i_item_desc"]}, "clustering_method": "hilbert"},
        ),
    ],
)
def test_tpc_native_generation_refuses_an_invalid_layout_before_any_output(
    tmp_path, monkeypatch, generator_type, table, bad_layout
):
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "benchbox_datagen",
        SimpleNamespace(__version__="0.3.0", write_tables=lambda *a, **k: calls.append(a)),
    )
    generator = generator_type(scale_factor=0.01, output_dir=tmp_path / "out", data_organization=bad_layout)
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")

    with pytest.raises(ValueError):
        generator.generate()

    assert calls == []
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("generator_type", "table", "column"),
    [(TPCHDataGenerator, "region", "R_NAME"), (TPCDSDataGenerator, "reason", "R_REASON_ID")],
)
def test_tpc_native_layout_uses_declared_names_for_any_reference_case(tmp_path, generator_type, table, column):
    generator = generator_type(
        scale_factor=0.01,
        output_dir=tmp_path,
        data_organization={"table_configs": {table.upper(): [{"name": column}]}},
    )
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")

    generator.validate_native_organization()

    layout = generator._native_layout([table])
    assert layout["tables"][table]["sort"] == [{"name": column.lower(), "order": "asc"}]


def test_plain_generation_never_loads_the_validator(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "benchbox.core.data_organization.validation", raising=False)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path)
    generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")

    generator.validate_native_organization()

    assert "benchbox.core.data_organization.validation" not in sys.modules


def _ssb(directory, layout):
    from benchbox.core.ssb.benchmark import SSBBenchmark
    from benchbox.utils.native_datagen import bind_datagen_backend

    wheel = pytest.importorskip("benchbox_datagen")
    benchmark = SSBBenchmark(scale_factor=0.01, output_dir=directory, data_organization=layout)
    bind_datagen_backend(benchmark, "native", wheel.__version__)
    return benchmark


def test_native_synthetic_benchmark_sorts_by_declared_columns_for_any_reference_case(tmp_path):
    import pyarrow.parquet as pq

    _ssb(tmp_path, {"table_configs": {"CUSTOMER": [{"name": "C_CUSTKEY", "order": "desc"}]}}).generate_data()

    keys = pq.read_table(tmp_path / "customer.parquet").column("c_custkey").to_pylist()
    assert keys == sorted(keys, reverse=True)


def test_native_synthetic_benchmark_refuses_an_invalid_layout_before_any_output(tmp_path):
    benchmark = _ssb(tmp_path / "out", {"table_configs": {"customer": [{"name": "c_missing"}]}})

    with pytest.raises(ValueError, match="Unknown column 'c_missing'"):
        benchmark.generate_data()

    assert not list((tmp_path / "out").glob("*"))


@pytest.mark.parametrize(
    "settings",
    [
        {"table_configs": {"Orders": [], "ORDERS": []}},
        {"table_clustering_methods": {"orders": "liquid_clustering"}},
        {"cluster_by": "orderkey"},
        {"sort_columns": [{"name": "a", "direction": "desc"}]},
        {"sort_columns": [{"name": "a", "order": "up"}]},
        {"partition_by": ["key", "KEY"]},
        {"row_group_size": True},
        {"row_group_size": 0},
        {"parts": 0},
        {"physical_partitioning": "yes"},
        {"compression": "brotli"},
        {"table_config": {"orders": []}},
        {"output_format": "delta", "converted_tables": ["orders"]},
    ],
)
def test_an_invalid_layout_request_is_refused_instead_of_giving_plain_output(settings):
    with pytest.raises(ValueError):
        DataOrganizationConfig.from_dict(settings)


def test_a_layout_request_survives_serialization():
    config = DataOrganizationConfig(
        sort_columns=[SortColumn("a"), SortColumn("b", SortOrder.DESC)],
        partition_by=["p"],
        clustering_method="hilbert",
        output_format="delta",
        row_group_size=50_000,
        compression="snappy",
        physical_partitioning=True,
        parts=3,
        max_partitions=7,
        table_configs={"lineitem": [SortColumn("l_shipdate")]},
        table_partition_configs={"lineitem": ["l_returnflag"]},
        table_cluster_configs={"orders": ["o_orderkey", "o_custkey"]},
        table_clustering_methods={"orders": "z_order"},
    )
    assert DataOrganizationConfig.from_dict(config.to_dict()) == config
