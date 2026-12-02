from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.results.exporter import ResultExporter
from tests.unit.core.results.test_anonymization_compute_resource import (
    SECRET,
    _clickhouse_cloud,
    _databricks,
    _firebolt,
    _redshift,
    _result_with_normalized_metadata,
    _result_with_raw_platform_metadata,
    _snowflake,
    vendor_sdks,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


READABLE_COMPUTE_FIELDS = {
    "snowflake": {"size": "LARGE", "warehouse_size": "LARGE"},
    "redshift": {"rpu": 128, "service_model": "serverless"},
    "databricks": {"size": "2X-Small", "warehouse_size": "2X-Small"},
    "firebolt": {"size": "large", "engine_type": "GENERAL_PURPOSE"},
    "clickhouse-cloud": {"size": "large", "service_model": "managed"},
}

BUILDERS: dict[str, Callable[[], tuple[dict[str, Any], str]]] = {
    "snowflake": _snowflake,
    "redshift": _redshift,
    "databricks": _databricks,
    "firebolt": _firebolt,
    "clickhouse-cloud": _clickhouse_cloud,
}


RESULT_CARRIERS = {
    "normalized-blocks": _result_with_normalized_metadata,
    "raw-platform-metadata": _result_with_raw_platform_metadata,
}


@pytest.mark.parametrize("carrier", sorted(RESULT_CARRIERS))
@pytest.mark.parametrize("platform", sorted(BUILDERS))
def test_public_export_drops_the_compute_resource_name(
    tmp_path: Path, vendor_sdks: None, platform: str, carrier: str
) -> None:
    built, expected_kind = BUILDERS[platform]()
    assert built["metadata"]["platform_compute"]["resource"] == SECRET
    result = RESULT_CARRIERS[carrier](platform, built)

    exported = ResultExporter(output_dir=tmp_path, anonymize=True).export_result(result, formats=["json"])
    payload = json.loads(exported["json"].read_text(encoding="utf-8"))

    leaks = _paths_containing(payload, SECRET)
    assert not leaks, leaks
    if carrier == "normalized-blocks":
        compute = payload["platform"]["compute"]
    else:
        compute = payload["platform"]["raw_metadata"]["platform_compute"]
    assert "resource" not in compute
    assert compute["resource_kind"] == expected_kind
    assert READABLE_COMPUTE_FIELDS[platform].items() <= compute.items()


def _paths_containing(node: Any, needle: str, path: str = "$") -> list[str]:
    if isinstance(node, dict):
        return [hit for key, child in node.items() for hit in _paths_containing(child, needle, f"{path}.{key}")]
    if isinstance(node, list):
        return [hit for index, child in enumerate(node) for hit in _paths_containing(child, needle, f"{path}[{index}]")]
    return [path] if needle in str(node) else []
