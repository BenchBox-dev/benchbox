from __future__ import annotations

import ast
import re
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids
from benchbox.core.dataframe.data_loader import SchemaMapper
from benchbox.core.dataframe.schema_utils import extract_schema_columns
from benchbox.core.execution_variant import (
    ENGINE_MONEY_MODES,
    EXACT_MONEY,
    FLOAT_MONEY,
    REFUSED_MONEY,
    engine_money_mode,
)
from benchbox.core.loaded_data import dataframe_money_type
from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run
from benchbox.platforms.dataframe.lakesail_df import LakeSailDataFrameAdapter
from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter
from tests.uat import matrix
from tests.uat.compatibility import compatibility_rule_for
from tests.unit.platforms.dataframe.test_exact_money import _ADAPTERS, _adapter, _Sales
from tests.utilities.optional_engines import pyspark_usable

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_ROOT = Path(__file__).resolve().parents[3] / "benchbox"
_FLOAT = re.compile(r"(?:DOUBLE|REAL|FLOAT|FLOAT32|FLOAT64|FLOAT4|FLOAT8)\b", re.I)
_DECIMAL = re.compile(r"\b(?:DECIMAL|NUMERIC|MONEY|NUMBER)\b", re.I)
_NON_MONETARY = {
    "nyctaxi": {"passenger_count", "rate_code_id", "trip_distance"},
    "flightdata": {
        "actual_elapsed_time",
        "air_time",
        "arr_delay",
        "arr_time",
        "carrier_delay",
        "crs_elapsed_time",
        "dep_delay",
        "dep_time",
        "distance",
        "late_aircraft_delay",
        "latitude",
        "longitude",
        "nas_delay",
        "security_delay",
        "weather_delay",
    },
    "tsbs_devops": {
        "available_percent",
        "usage_guest",
        "usage_guest_nice",
        "usage_idle",
        "usage_iowait",
        "usage_irq",
        "usage_nice",
        "usage_softirq",
        "usage_steal",
        "usage_system",
        "usage_user",
        "used_percent",
    },
}


def test_registered_schemas_and_run_admission_agree(tmp_path):
    info = matrix.load_benchmarks()
    floating = set()
    for key in list_benchmark_ids():
        schema = get_benchmark_class(key)(output_dir=tmp_path).get_schema()
        if isinstance(schema, list):
            schema = {table["name"]: table for table in schema}
        if isinstance(schema, str):
            assert not re.search(r"\b(?:FLOAT|REAL|DOUBLE)\b", schema, re.I), key
            decimal = bool(re.search(r"\b(?:DECIMAL|NUMERIC|MONEY|NUMBER)\b", schema, re.I))
        else:
            tables = extract_schema_columns(schema)
            assert tables, key
            columns = [column for table in tables.values() for column in table]
            floating.update(
                (key, column["name"])
                for column in columns
                if _FLOAT.match(column["type"]) and column["name"] not in _NON_MONETARY.get(key, ())
            )
            decimal = any(_DECIMAL.match(column["type"]) for column in columns)
        for platform in ("sqlite", "cudf-df"):
            rule = compatibility_rule_for(platform, key, info[key], scale=0.01)
            assert bool(rule and "DECIMAL" in rule.reason) == decimal, (platform, key, rule)
            if decimal:
                with pytest.raises(RunRefusedError, match="DECIMAL.*DuckDB"):
                    refuse_unsupported_run(key, platform=platform)
    assert not floating


def test_decimal_platform_mappings_never_use_floating_point():
    floating = {
        (name, source)
        for name, mapping in vars(SchemaMapper).items()
        if isinstance(mapping, dict)
        for source, target in mapping.items()
        if _DECIMAL.match(str(source)) and _FLOAT.match(str(target))
    }
    for path in _ROOT.rglob("*.py"):
        if "_vendor" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if not _DECIMAL.search(text):
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and _DECIMAL.match(str(key.value)):
                    target = value.value if isinstance(value, ast.Constant) else ast.unparse(value)
                    if _FLOAT.match(str(target)):
                        floating.add((str(path.relative_to(_ROOT)), str(key.value)))
    for path in _ROOT.rglob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        if _DECIMAL.search(text):
            floating.update(
                (str(path.relative_to(_ROOT)), key) for key in _decimals_mapped_to_float(yaml.safe_load(text))
            )
    assert not floating


def _decimals_mapped_to_float(node):
    if isinstance(node, list):
        for item in node:
            yield from _decimals_mapped_to_float(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and _DECIMAL.match(str(key)) and _FLOAT.match(value):
                yield str(key)
            yield from _decimals_mapped_to_float(value)


def test_every_dataframe_engine_declares_a_money_mode():
    engines = {path.stem.removesuffix("_df") for path in (_ROOT / "platforms" / "dataframe").glob("*_df.py")}
    assert engines == set(ENGINE_MONEY_MODES) - {"sqlite"}
    shares_pyspark_loading = {"lakesail"}
    refused = {engine for engine in engines if engine_money_mode(engine) == REFUSED_MONEY}
    assert engines - refused == set(_ADAPTERS) | shares_pyspark_loading


def _assert_loads_the_declared_money(engine: str, directory: Path) -> None:
    if engine == "pyspark" and not pyspark_usable():
        pytest.skip("PySpark needs a working Java runtime")
    amounts = {"id": pa.array([1], pa.int64()), "amount": pa.array([Decimal("1.25")], pa.decimal128(16, 2))}
    pq.write_table(pa.table(amounts), directory / "sales.parquet")
    (directory / "sales.tbl").write_text("1|1.25\n", encoding="utf-8")
    expected = "float" if engine_money_mode(engine) == FLOAT_MONEY else "decimal"
    for path in (directory / "sales.parquet", directory / "sales.tbl"):
        adapter = _adapter(engine)
        ctx = adapter.create_context()
        adapter.load_table(ctx, "sales", [path], column_names=["id", "amount"], delimiter="|", benchmark=_Sales())
        assert dataframe_money_type(_Sales(), "sales", ctx) == expected, (engine, path.name)


@pytest.mark.parametrize("engine", sorted(_ADAPTERS))
def test_each_engine_loads_money_as_its_declared_mode(engine, tmp_path):
    _assert_loads_the_declared_money(engine, tmp_path)


@pytest.mark.parametrize("declared", [EXACT_MONEY, FLOAT_MONEY])
def test_the_load_and_its_check_follow_the_declared_mode_alone(declared, monkeypatch, tmp_path):
    monkeypatch.setitem(ENGINE_MONEY_MODES, "dask", declared)
    _assert_loads_the_declared_money("dask", tmp_path)


def test_a_float_engine_declared_exact_fails_the_check(monkeypatch, tmp_path):
    monkeypatch.setitem(ENGINE_MONEY_MODES, "pandas", EXACT_MONEY)
    with pytest.raises(AssertionError, match="sales.tbl"):
        _assert_loads_the_declared_money("pandas", tmp_path)


def test_declaring_an_engine_refused_refuses_its_run(monkeypatch):
    monkeypatch.setitem(ENGINE_MONEY_MODES, "polars", REFUSED_MONEY)
    with pytest.raises(RunRefusedError, match="DECIMAL"):
        refuse_unsupported_run("tpch", platform="polars-df")


def test_lakesail_replaces_only_session_settings_of_the_tested_pyspark_adapter():
    assert issubclass(LakeSailDataFrameAdapter, PySparkDataFrameAdapter)
    replaced = {name for name in vars(LakeSailDataFrameAdapter) if not name.startswith("__")}
    assert replaced & set(dir(PySparkDataFrameAdapter)) - {"_abc_impl"} == {
        "_apply_tuning",
        "_get_or_create_session",
        "_runs_in_local_mode",
        "_staging_root",
        "close",
        "get_platform_info",
        "get_tuning_summary",
        "platform_name",
        "tpcdi_hooks",
    }
