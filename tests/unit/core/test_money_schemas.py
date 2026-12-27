from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids
from benchbox.core.dataframe.data_loader import SchemaMapper
from benchbox.core.dataframe.schema_utils import extract_schema_columns
from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run
from tests.uat import matrix
from tests.uat.compatibility import compatibility_rule_for

pytestmark = [pytest.mark.unit, pytest.mark.medium]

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
_OPEN_SCHEMA_WORK = {
    "exact-money-nyctaxi-20261227": {
        ("nyctaxi", name)
        for name in [
            "fare_amount",
            "extra",
            "mta_tax",
            "tip_amount",
            "tolls_amount",
            "improvement_surcharge",
            "congestion_surcharge",
            "airport_fee",
            "total_amount",
        ]
    },
}
_OPEN_MAPPING_WORK = {
    "dataframe-loads-native-parquet-decimal-20261212": {
        ("POLARS_TYPE_MAP", "DECIMAL(15,2)"),
        ("PYARROW_TYPE_MAP", "DECIMAL(15,2)"),
        *(("_ARROW_TYPE_FAMILIES", name) for name in ("DECIMAL", "NUMERIC", "NUMBER", "MONEY")),
    },
    "exact-money-pandas-dask-modin-20261227": {("PANDAS_TYPE_MAP", "DECIMAL(15,2)")},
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
    assert floating == set().union(*_OPEN_SCHEMA_WORK.values())


def test_decimal_platform_mappings_never_use_floating_point():
    floating = {
        (name, source)
        for name, mapping in vars(SchemaMapper).items()
        if isinstance(mapping, dict)
        for source, target in mapping.items()
        if _DECIMAL.match(str(source)) and _FLOAT.match(str(target))
    }
    root = Path(__file__).resolve().parents[3] / "benchbox" / "platforms"
    for path in root.rglob("*.py"):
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
                        floating.add((str(path.relative_to(root)), str(key.value)))
    assert floating == set().union(*_OPEN_MAPPING_WORK.values())
