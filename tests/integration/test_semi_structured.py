from __future__ import annotations

import hashlib
import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest

from benchbox import SemiStructured
from benchbox.core.constants import (
    GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
    GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
)
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.schema import SchemaV2Validator, build_result_payload
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.semi_structured.answers import validate
from benchbox.core.semi_structured.engines import engine_version, query_gaps, read_external
from benchbox.core.semi_structured.events import EventSpec
from benchbox.core.semi_structured.layouts import generate
from benchbox.core.semi_structured.queries import external_queries
from benchbox.core.semi_structured.report import build_comparison_report

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _run(
    root: Path,
    mode: str,
    *,
    subset: list[str] | None = None,
    layout: str = "mixed",
    threads: int | None = None,
    iterations: int = 1,
    warmups: int = 0,
) -> dict[str, Any]:
    db_path = str(root / f"{mode}.duckdb")
    data = root / "source"
    config = {
        "platform": "duckdb",
        "database_path": db_path,
        "benchmark": "semi_structured",
        "scale_factor": 0.01,
        "thread_limit": threads,
    }
    benchmark = SemiStructured(layout=layout, output_dir=data, events={"evolution": layout == "mixed"})
    result = run_benchmark_lifecycle(
        BenchmarkConfig(
            name="semi_structured",
            display_name="Semi-Structured",
            scale_factor=0.01,
            queries=subset or [],
            concurrency=1,
            test_execution_type="power",
            options={"power_iterations": iterations, "power_warmup_iterations": warmups, "table_mode": mode},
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
    evidence = payload["benchmark"]["semi_structured"]
    assert evidence["column_type"] == "VARIANT"
    assert evidence["table_mode"] == mode
    assert evidence["row_count"] == 10000
    if layout == "mixed":
        assert evidence["promoted_paths"][0] == [] and "payload.text" in evidence["promoted_paths"][1]
    assert set(evidence["validated_queries"]) == set(subset or benchmark.get_queries())
    return payload


def test_identical_mixed_files_validate_on_both_storage_paths(tmp_path: Path) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    external = _run(tmp_path, "external")
    native = _run(tmp_path, "native")
    external_evidence = external["benchmark"]["semi_structured"]
    native_evidence = native["benchmark"]["semi_structured"]
    assert external_evidence["sha256"] == native_evidence["sha256"]
    assert native_evidence["native_segments"]
    assert external_evidence["registration_seconds"] >= 0
    report = build_comparison_report(external, native)
    assert report["fixed_mix"]["baseline_seconds"] == external_evidence["fixed_mix_seconds"] > 0
    assert report["fixed_mix"]["candidate_seconds"] == native_evidence["fixed_mix_seconds"] > 0


def test_subset_never_receives_a_fixed_mix_score(tmp_path: Path) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    payload = _run(tmp_path, "external", subset=["SS09", "SS10"])
    assert payload["benchmark"]["semi_structured"]["fixed_mix_seconds"] is None


_EXTERNAL = pytest.mark.skipif(
    os.getenv("BENCHBOX_RUN_VARIANT_EXTERNAL") != "1", reason="requires external Variant engine"
)


@_EXTERNAL
@pytest.mark.parametrize("engine", ["datafusion", "spark"])
@pytest.mark.parametrize("layout", ["unshredded", "deep", "mixed"])
def test_external_reader_runs_every_supported_query(tmp_path: Path, engine: str, layout: str) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    pytest.importorskip("benchbox_datafusion_variant" if engine == "datafusion" else "pyspark")
    workload = SemiStructured(output_dir=tmp_path / "source", layout=layout, events={"evolution": layout == "mixed"})
    workload.generate_data()
    gaps = query_gaps(engine, len(workload.verified_files()))
    if len(gaps) == len(external_queries()):
        with pytest.raises(ValueError, match=f"{engine} cannot run any query"):
            workload.read_external(engine)
        return
    result = workload.read_external(engine)
    payload = json.loads(json.dumps(build_result_payload(result)))
    SchemaV2Validator().validate(payload)
    evidence = payload["benchmark"]["semi_structured"]
    supported = [key for key in external_queries() if key not in gaps]
    assert evidence["validated_queries"] == supported
    assert evidence["unsupported_queries"] == sorted(gaps)
    assert (evidence["fixed_mix_seconds"] is not None) == (len(supported) == 20)
    assert payload["platform"]["version"] == engine_version(engine)
    rounds = GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS + GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS
    assert [item["status"] for item in payload["queries"]] == ["SUCCESS"] * len(supported) * rounds
    assert all(item["ms"] > 0 for item in payload["queries"])
    assert payload["run"]["timing_method"] == 2
    duckdb = _run(
        tmp_path,
        "external",
        subset=supported,
        layout=layout,
        threads=1,
        iterations=GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
        warmups=GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
    )
    assert build_comparison_report(duckdb, payload)["changed_axis"] == "platform"


@_EXTERNAL
@pytest.mark.parametrize("engine", ["datafusion", "spark"])
@pytest.mark.parametrize("layout", ["unshredded", "deep", "envelope"])
def test_external_reader_matches_oracle_and_preserves_parquet(tmp_path: Path, engine: str, layout: str) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    pytest.importorskip("benchbox_datafusion_variant" if engine == "datafusion" else "pyspark")
    receipt = generate(tmp_path, EventSpec(rows=100), layout)
    files = [tmp_path / name for name in receipt["files"]]
    gaps = query_gaps(engine, len(files))
    query_ids = [key for key in external_queries() if key not in gaps]
    assert query_ids
    timings: dict[str, float] = {}
    with pytest.raises(ValueError, match="Read 100 events; expected 101"):
        read_external(engine, files, query_ids[:1], 1, expected_rows=101)
    interrupt_handler = signal.getsignal(signal.SIGINT)
    actual = read_external(engine, files, query_ids, 1, expected_rows=100, timings=timings)
    assert signal.getsignal(signal.SIGINT) is interrupt_handler
    assert set(actual) == set(query_ids)
    assert all(validate(key, actual[key], receipt["answers"][key]) for key in query_ids)
    assert [hashlib.sha256(path.read_bytes()).hexdigest() for path in files] == receipt["sha256"]
    assert set(timings) == set(query_ids)
    assert all(len(samples) == 1 and samples[0] >= 0 for samples in timings.values())
    if gaps:
        blocked = sorted(gaps)[0]
        with pytest.raises(ValueError, match=f"{engine} cannot run {blocked}"):
            read_external(engine, files, [blocked], 1, expected_rows=100)
