from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from benchbox.cli.commands.run import DATA_ORGANIZATION_ENV, _resolve_data_organization
from benchbox.cli.composite_params import CompressionConfig, TableFormatConfig
from benchbox.cli.config import ConfigManager
from benchbox.cli.run_interactive import _interactive_prompt_output_and_format
from benchbox.cli.run_platform_resolution import (
    _apply_file_layout,
    _build_data_organization_from_tuning,
    _requested_layout_output,
    _resolve_data_organization_payload,
)
from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.mark.parametrize("layout", ["sort=orders.o_orderdate", "cluster=orders.o_orderdate,parts=2"])
def test_sort_and_cluster_file_layouts_are_refused_outside_tpcdi(layout):
    with pytest.raises(ValueError, match="apply to the tpcdi source files only"):
        _apply_file_layout({"table_configs": {}}, layout, "duckdb")


def test_build_data_organization_from_tuning_with_sort_partition_cluster():
    cfg = UnifiedTuningConfiguration()
    cfg.platform_optimizations.sorted_ingestion_method = "hilbert"
    cfg.table_tunings["orders"] = TableTuning(
        table_name="orders",
        sorting=[
            TuningColumn(name="o_orderdate", type="DATE", order=2, sort_order="DESC"),
            TuningColumn(name="o_orderkey", type="BIGINT", order=1, sort_order="ASC"),
        ],
    )
    cfg.table_tunings["lineitem"] = TableTuning(
        table_name="lineitem",
        partitioning=[
            TuningColumn(name="l_returnflag", type="VARCHAR", order=1),
        ],
        clustering=[
            TuningColumn(name="l_partkey", type="BIGINT", order=1),
            TuningColumn(name="l_suppkey", type="BIGINT", order=2),
        ],
    )

    payload = _build_data_organization_from_tuning(cfg)

    assert payload is not None
    assert payload["table_configs"]["orders"] == [
        {"name": "o_orderkey", "order": "asc"},
        {"name": "o_orderdate", "order": "desc"},
    ]
    assert payload["table_partition_configs"]["lineitem"] == ["l_returnflag"]
    assert payload["table_cluster_configs"]["lineitem"] == ["l_partkey", "l_suppkey"]
    assert payload["clustering_method"] == "hilbert"


def test_build_data_organization_from_tuning_rejects_sort_and_file_cluster_on_same_table():
    cfg = UnifiedTuningConfiguration()
    cfg.platform_optimizations.sorted_ingestion_method = "hilbert"
    cfg.table_tunings["lineitem"] = TableTuning(
        table_name="lineitem",
        sorting=[TuningColumn(name="l_shipdate", type="DATE", order=1, sort_order="ASC")],
        clustering=[
            TuningColumn(name="l_partkey", type="BIGINT", order=1),
            TuningColumn(name="l_suppkey", type="BIGINT", order=2),
        ],
    )
    with pytest.raises(ValueError, match="cannot specify both sorting and file clustering"):
        _build_data_organization_from_tuning(cfg)


def test_file_layout_partitions_only_the_named_columns_and_keeps_tuning_hints_as_sort_order():
    tuning = {
        "table_configs": {
            "lineitem": [{"name": "l_orderkey", "order": "desc"}, {"name": "l_shipdate", "order": "desc"}],
        },
        "table_partition_configs": {"lineitem": ["l_shipdate"], "orders": ["O_ORDERSTATUS", "o_orderdate"]},
    }

    merged = _apply_file_layout(tuning, "partition=orders.o_orderstatus,parts=2", "duckdb")

    assert merged is not None
    assert merged["table_partition_configs"] == {"orders": ["o_orderstatus"]}
    assert merged["table_configs"] == {
        "lineitem": [{"name": "l_shipdate", "order": "asc"}, {"name": "l_orderkey", "order": "desc"}],
        "orders": [{"name": "o_orderdate", "order": "asc"}],
    }
    assert (merged["physical_partitioning"], merged["parts"]) == (True, 2)


TEMPLATES = Path(__file__).resolve().parents[3] / "examples" / "tunings"


@pytest.mark.parametrize(
    "template",
    sorted(path for path in TEMPLATES.glob("*/*_tuned.yaml") if path.parent.name != "dataframe"),
    ids=lambda path: f"{path.parent.name}-{path.stem}",
)
def test_every_shipped_tuned_template_yields_a_valid_file_layout(template):
    platform = template.parent.name
    config = ConfigManager().load_unified_tuning_config(template, platform)
    payload = _build_data_organization_from_tuning(config, platform)
    layout = _resolve_data_organization_payload(template.stem.removesuffix("_tuned"), None, payload)
    if template.stem.endswith("_liquid_tuned"):
        assert layout is None
    else:
        assert any(layout[key] for key in ("table_configs", "table_cluster_configs", "table_partition_configs"))


@pytest.mark.parametrize(
    ("synthetic", "layout", "warned"), [(False, {}, True), (True, {}, False), (False, None, False)]
)
def test_downloaded_data_warns_when_a_file_layout_is_ignored(caplog, monkeypatch, synthetic, layout, warned):
    from types import SimpleNamespace

    from benchbox.core.library_synthetic import settle_source_binding

    monkeypatch.delenv("BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON", raising=False)
    settle_source_binding(SimpleNamespace(_data_organization=layout), synthetic=synthetic)
    assert ("requested file layout applies only to synthetic data" in caplog.text) is warned


def test_build_data_organization_from_tuning_empty_returns_none():
    cfg = UnifiedTuningConfiguration()
    assert _build_data_organization_from_tuning(cfg) is None


def test_resolve_payload_uses_tpch_default_for_parquet_sorted():
    payload = _resolve_data_organization_payload("tpch", "parquet-sorted", None)
    assert payload == {
        "table_configs": {"lineitem": [{"name": "l_shipdate", "order": "asc"}]},
        "output_format": "parquet",
    }


def test_resolve_payload_rejects_unsupported_benchmark():
    with pytest.raises(ValueError, match="sorted modes are currently supported"):
        _resolve_data_organization_payload("ssb", "parquet-sorted", None)


def test_resolve_payload_uses_delta_output_format():
    payload = _resolve_data_organization_payload("tpch", "delta-sorted", None)
    assert payload is not None
    assert payload["output_format"] == "delta"


def test_resolve_payload_uses_iceberg_output_format():
    payload = _resolve_data_organization_payload("tpch", "iceberg-sorted", None)
    assert payload is not None
    assert payload["output_format"] == "iceberg"


def _lineitem_tuning(
    *,
    sort_order: str = "ASC",
    table_name: str = "lineitem",
    include_sort: bool = True,
    include_cluster: bool = False,
) -> UnifiedTuningConfiguration:
    cfg = UnifiedTuningConfiguration()
    cfg.table_tunings[table_name] = TableTuning(
        table_name=table_name,
        sorting=[TuningColumn(name="l_shipdate", type="DATE", order=1, sort_order=sort_order)] if include_sort else [],
        clustering=[TuningColumn(name="l_partkey", type="BIGINT", order=1)] if include_cluster else [],
    )
    return cfg


def test_liquid_clustering_hints_are_database_only():
    cfg = _lineitem_tuning(include_sort=True, include_cluster=True)
    cfg.platform_optimizations.liquid_clustering_enabled = True
    cfg.platform_optimizations.databricks_clustering_strategy = "liquid_clustering"

    payload = _build_data_organization_from_tuning(cfg)

    assert payload is not None
    assert payload["table_cluster_configs"] == {}
    assert payload["clustering_method"] == "z_order"
    assert payload["table_configs"]["lineitem"] == [{"name": "l_shipdate", "order": "asc"}]


def test_liquid_clustering_only_produces_no_physical_organization():
    cfg = UnifiedTuningConfiguration()
    cfg.table_tunings["lineitem"] = TableTuning(
        table_name="lineitem",
        clustering=[TuningColumn(name="l_partkey", type="BIGINT", order=1)],
    )
    cfg.platform_optimizations.liquid_clustering_enabled = True
    cfg.platform_optimizations.databricks_clustering_strategy = "liquid_clustering"

    assert _build_data_organization_from_tuning(cfg) is None


@pytest.mark.parametrize("method", ["hilbert", "z_order"])
def test_liquid_clustering_does_not_override_explicit_file_clustering(method):
    cfg = _lineitem_tuning(include_sort=False, include_cluster=True)
    cfg.platform_optimizations.liquid_clustering_enabled = True
    cfg.platform_optimizations.databricks_clustering_strategy = "liquid_clustering"
    cfg.platform_optimizations.sorted_ingestion_mode = "force"
    cfg.platform_optimizations.sorted_ingestion_method = method

    payload = _build_data_organization_from_tuning(cfg)

    assert payload is not None
    assert payload["clustering_method"] == method
    assert payload["table_cluster_configs"] == {"lineitem": ["l_partkey"]}


@pytest.mark.parametrize("method", ["ctas", "vacuum_sort", "liquid_clustering"])
def test_cloud_ingestion_method_does_not_select_a_file_clustering_algorithm(method):
    cfg = _lineitem_tuning(include_sort=True, include_cluster=True)
    cfg.platform_optimizations.sorted_ingestion_mode = "force"
    cfg.platform_optimizations.sorted_ingestion_method = method

    payload = _build_data_organization_from_tuning(cfg)
    assert payload["table_cluster_configs"] == {}
    assert payload["table_configs"]["lineitem"] == [{"name": "l_shipdate", "order": "asc"}]


@pytest.mark.parametrize("method", ["z_order", "hilbert"])
def test_explicit_generation_method_is_used(method):
    cfg = _lineitem_tuning(include_sort=False, include_cluster=True)
    cfg.platform_optimizations.sorted_ingestion_mode = "auto"
    cfg.platform_optimizations.sorted_ingestion_method = method

    payload = _build_data_organization_from_tuning(cfg)

    assert payload is not None
    assert payload["clustering_method"] == method
    assert payload["table_cluster_configs"] == {"lineitem": ["l_partkey"]}


def test_sort_direction_is_normalized_for_each_value():
    for direction in ("ASC", "DESC"):
        payload = _build_data_organization_from_tuning(_lineitem_tuning(sort_order=direction))
        assert payload is not None
        assert payload["table_configs"]["lineitem"][0]["order"] == direction.lower()


def test_unknown_sort_direction_is_rejected():
    cfg = _lineitem_tuning()
    cfg.table_tunings["lineitem"].sorting[0].sort_order = "sideways"

    with pytest.raises(ValueError, match="Invalid sort direction 'sideways'"):
        _build_data_organization_from_tuning(cfg)


def test_table_names_are_lowercased():
    cfg = _lineitem_tuning(table_name="LineItem", include_sort=True, include_cluster=False)
    cfg.table_tunings["Orders"] = TableTuning(
        table_name="Orders",
        clustering=[TuningColumn(name="o_custkey", type="BIGINT", order=1)],
    )
    payload = _build_data_organization_from_tuning(cfg)

    assert payload is not None
    assert list(payload["table_configs"]) == ["lineitem"]
    assert list(payload["table_cluster_configs"]) == ["orders"]


def test_case_colliding_table_names_are_rejected():
    cfg = _lineitem_tuning(table_name="LineItem")
    cfg.table_tunings["lineitem"] = _lineitem_tuning().table_tunings["lineitem"]

    with pytest.raises(ValueError, match="differ only by case"):
        _build_data_organization_from_tuning(cfg)


def test_partition_columns_keep_prefix_semantics_without_physical_folders():
    cfg = UnifiedTuningConfiguration()
    cfg.table_tunings["lineitem"] = TableTuning(
        table_name="lineitem",
        partitioning=[
            TuningColumn(name="l_shipmode", type="VARCHAR", order=2),
            TuningColumn(name="l_returnflag", type="VARCHAR", order=1),
        ],
    )

    payload = _build_data_organization_from_tuning(cfg)

    assert payload is not None
    assert payload["table_partition_configs"] == {"lineitem": ["l_returnflag", "l_shipmode"]}
    assert "partition_folders" not in payload


def test_tuning_payload_takes_precedence_over_presort_default():
    payload = _build_data_organization_from_tuning(_lineitem_tuning(sort_order="DESC"))

    resolved = _resolve_data_organization_payload("tpch", "parquet-sorted", payload)

    assert resolved is payload
    assert resolved["table_configs"]["lineitem"] == [{"name": "l_shipdate", "order": "desc"}]


@pytest.mark.parametrize("table_format", ["parquet", "delta", "iceberg"])
def test_file_layouts_use_the_requested_table_format_and_codec(table_format):
    output = _requested_layout_output(table_format, "gzip", None)
    tuned = _build_data_organization_from_tuning(_lineitem_tuning(sort_order="DESC"))
    for payload in (
        _apply_file_layout(tuned, None, "duckdb", output),
        _apply_file_layout(None, "partition=orders.o_orderstatus", "duckdb", output),
    ):
        assert payload is not None
        assert (payload["output_format"], payload["compression"]) == (table_format, "gzip")
    assert _apply_file_layout(None, None, "duckdb", output) is None


def test_a_hive_layout_in_delta_does_not_need_a_hive_parquet_reader():
    output = _requested_layout_output("delta", "snappy", None)
    assert _apply_file_layout(None, "partition=orders.o_orderstatus", "snowflake", output) is not None


def test_formats_a_file_layout_cannot_use_are_refused():
    with pytest.raises(ValueError, match="name the same format in both"):
        _requested_layout_output("parquet", "snappy", "delta-sorted")
    vortex = _requested_layout_output("vortex", "snappy", None)
    with pytest.raises(ValueError, match="Vortex files cannot be sorted"):
        _apply_file_layout(None, "partition=orders.o_orderstatus", "duckdb", vortex)
    assert _apply_file_layout(None, None, "duckdb", vortex) is None


def _sorted_run(**request: Any) -> SimpleNamespace:
    return SimpleNamespace(
        loaded_unified_config=UnifiedTuningConfiguration(),
        sorted_ingestion_mode=None,
        sorted_ingestion_method=None,
        parsed_platform_options={},
        benchmark="tpch",
        presort="parquet-sorted",
        platform="duckdb",
        platform_key="duckdb",
        file_layout=None,
        datagen_backend=None,
        scale=0.01,
        **request,
    )


def test_a_table_codec_named_with_the_format_reaches_the_sorted_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, "")
    state = _sorted_run(
        table_format=TableFormatConfig(format="parquet", compression="snappy", compression_explicit=True),
        table_format_value="parquet",
    )

    _resolve_data_organization(state, resolve_dataframe=False)

    assert state.data_organization_payload["compression"] == "snappy"

    exported = json.loads(os.environ[DATA_ORGANIZATION_ENV])
    replay = DataOrganizationConfig.from_dict(DataOrganizationConfig.from_dict(exported).to_dict())
    assert replay.output_format_chosen
    assert (replay.output_format, replay.compression) == ("parquet", "snappy")


def test_the_wizards_table_codec_reaches_the_sorted_tables_or_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, "")
    state = _sorted_run(
        output="out",
        table_format=None,
        table_format_value=None,
        table_format_compression="zstd",
        database_config=SimpleNamespace(type="duckdb"),
    )
    _interactive_prompt_output_and_format(state, None, lambda platform: ("parquet", "snappy"))

    _resolve_data_organization(state, resolve_dataframe=False)
    assert state.data_organization_payload["compression"] == state.table_format_compression == "snappy"

    state.requested_compression = CompressionConfig.parse("gzip")
    with pytest.raises(click.BadParameter, match="Conflicting Parquet codecs"):
        _resolve_data_organization(state, resolve_dataframe=False)
