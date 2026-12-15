from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from benchbox import SemiStructured
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.schema import SchemaV2Validator, build_result_payload
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.semi_structured.report import build_comparison_report

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _run(root: Path, mode: str, *, subset: list[str] | None = None) -> dict[str, Any]:
    db_path = str(root / f"{mode}.duckdb")
    data = root / "source"
    config = {"platform": "duckdb", "database_path": db_path, "benchmark": "semi_structured", "scale_factor": 0.01}
    benchmark = SemiStructured(layout="mixed", output_dir=data, evolution=True)
    result = run_benchmark_lifecycle(
        BenchmarkConfig(
            name="semi_structured",
            display_name="Semi-Structured",
            scale_factor=0.01,
            queries=subset or [],
            concurrency=1,
            test_execution_type="power",
            options={"power_iterations": 1, "power_warmup_iterations": 0, "table_mode": mode},
        ),
        DatabaseConfig(type="duckdb", name=f"duckdb_ss_{mode}", options={"database_path": db_path}),
        None,
        platform_config=config,
        platform_adapter=PlatformRegistry.create_adapter("duckdb", config),
        benchmark_instance=benchmark,
        output_root=str(data),
        enable_resource_monitoring=False,
    )
    payload = json.loads(json.dumps(build_result_payload(result)))
    SchemaV2Validator().validate(payload)
    failures = [q for q in payload["queries"] if q["status"] != "SUCCESS"]
    assert not failures, payload.get("errors", failures)
    evidence = payload["semi_structured"]
    assert evidence["column_type"] == "VARIANT"
    assert evidence["table_mode"] == mode
    assert evidence["row_count"] == 10000
    assert evidence["promoted_paths"][0] == [] and "payload.text" in evidence["promoted_paths"][1]
    assert set(evidence["validated_queries"]) == set(subset or benchmark.get_queries())
    return payload


def test_identical_mixed_files_validate_on_both_storage_paths(tmp_path: Path) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    external = _run(tmp_path, "external")
    native = _run(tmp_path, "native")
    assert external["semi_structured"]["sha256"] == native["semi_structured"]["sha256"]
    assert native["semi_structured"]["native_segments"]
    assert external["semi_structured"]["registration_seconds"] >= 0
    report = build_comparison_report(external, native)
    assert report["fixed_mix"]["baseline_seconds"] == external["semi_structured"]["fixed_mix_seconds"] > 0
    assert report["fixed_mix"]["candidate_seconds"] == native["semi_structured"]["fixed_mix_seconds"] > 0


def test_subset_never_receives_a_fixed_mix_score(tmp_path: Path) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    payload = _run(tmp_path, "external", subset=["SS09", "SS10"])
    assert payload["semi_structured"]["fixed_mix_seconds"] is None
