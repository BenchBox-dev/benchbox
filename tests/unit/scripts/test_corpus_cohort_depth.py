from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from _project.scripts.explorer_pipeline import transformer as explorer_transformer
from _project.scripts.explorer_pipeline.models import (
    _PHASE_ALIASES,
    APPLIED_TUNING_STATUSES,
    COMBINED_PHASE,
    RANKING_METRIC_BY_FAMILY,
    RANKING_METRIC_BY_FAMILY_PHASE,
    THROUGHPUT_PHASE,
    canonical_phase,
    ranking_exclusion_reason,
)
from _project.scripts.explorer_pipeline.transformer import BundleTransformer
from benchbox.core.results.status import NON_CLEAN_TRANSLATION_STATUSES, NON_CLEAN_VALIDATION_STATUSES
from benchbox.core.tuning.modes import MODES

try:
    from tests.unit.scripts.explorer_pipeline.conftest import (
        MINIMAL_BUNDLE,
        combined_bundle,
        scored_minimal_bundle,
        throughput_bundle,
        verified_parquet_receipt,
    )

    _EXPLORER_FIXTURES_PRESENT = True
except ImportError:
    _EXPLORER_FIXTURES_PRESENT = False

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        not _EXPLORER_FIXTURES_PRESENT, reason="Explorer pipeline test fixtures are not in this checkout (release tree)"
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[3]
COMBINED_EVIDENCE_REASONS = frozenset({"combined_throughput_not_clean", "combined_refresh_not_clean"})
VALIDATOR = REPO_ROOT / "results-data" / "validate_corpus.py"
BUNDLES = REPO_ROOT / "results-data" / "bundles"


def _load_validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("validate_corpus", VALIDATOR)
    assert spec and spec.loader, f"cannot load {VALIDATOR}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TPC_QUERY_COUNTS = {"tpch": 22, "tpcds": 99}


def _rankable_body(benchmark: str = "tpch") -> dict:
    count = TPC_QUERY_COUNTS.get(benchmark)
    if count is None:
        queries = [
            {"id": "Q1", "ms": 10.0, "run_type": "measurement", "status": "SUCCESS"},
            {"id": "Q2", "ms": 12.0, "run_type": "measurement", "status": "SUCCESS"},
        ]
    else:
        queries = [
            {"id": str(number), "iter": 1, "ms": 10.0, "run_type": "measurement", "status": "SUCCESS"}
            for number in range(1, count + 1)
        ]
    return {
        "summary": {
            "queries": {"total": len(queries), "passed": len(queries), "failed": 0},
            "validation": "passed",
            "tpc_metrics": {"power_at_size": 1.0},
        },
        "queries": queries,
        "phases": {"power_test": {"status": "COMPLETED"}},
    }


def _write_bundle(
    directory: Path,
    name: str,
    *,
    benchmark: str,
    scale: float,
    platform: str,
    platform_version: str | None = None,
    execution_version: str | None = None,
    requested_engine: str | None = None,
    stored_variant: str | None = None,
    run_timestamp: str = "2026-08-01T12:00:00",
    test_type: str | None = "power",
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    platform_payload = {"name": platform}
    if platform_version is not None:
        platform_payload["version"] = platform_version
    if requested_engine is not None:
        platform_payload["execution_engine"] = {"requested": requested_engine}
    if stored_variant is not None:
        platform_payload["variant"] = stored_variant
    payload = {
        "benchmark": {"id": benchmark, "scale_factor": scale},
        "platform": platform_payload,
        "run": {"timestamp": run_timestamp},
        "export": {"anonymized": True},
        **_rankable_body(benchmark),
    }
    if test_type is not None:
        payload["benchmark"]["test_type"] = test_type
    if execution_version is not None:
        payload["execution"] = {"driver_version_resolved": execution_version}
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


KNOWN_DEFECTIVE_SHALLOW_COHORTS = {
    ("clickbench", "0.1"): {"bigquery", "snowflake"},
    ("datavault", "0.01"): {"clickhouse-local^container"},
    ("datavault", "0.1"): {"clickhouse-local^container"},
    ("read_primitives", "0.01"): {"clickhouse-local^container", "datafusion"},
    ("read_primitives", "0.1"): {"clickhouse-local^container", "datafusion"},
    ("tpcds_obt", "1.0"): {"datafusion", "duckdb"},
    ("tpchavoc", "0.01"): {"datafusion"},
    ("tpchavoc", "0.1"): {"datafusion"},
    ("tpchavoc", "1.0"): {"datafusion"},
}


def test_every_committed_cohort_meets_the_platform_floor() -> None:
    validator = _load_validator()
    cohorts = validator.cohort_platforms(validator.discover_bundles(BUNDLES))

    assert cohorts, "no cohorts found - this gate would be vacuous"
    assert {key: set(value) for key, value in validator.DOCUMENTED_SHALLOW_COHORTS.items()} == (
        KNOWN_DEFECTIVE_SHALLOW_COHORTS
    )
    shallow = validator.shallow_cohorts(cohorts)
    references = validator.native_reference_cohorts(cohorts)
    shallow = {key: settings for key, settings in shallow.items() if key not in references}
    assert shallow == KNOWN_DEFECTIVE_SHALLOW_COHORTS, (
        f"{len(shallow)} cohort(s) below {validator.MINIMUM_PLATFORMS_PER_COHORT} identities; excluding "
        "known-defective bundles leaves only the named TPC-H cohorts below the floor until replacement "
        "bundles are ingested, and any other shallow cohort is a regression. "
        "See results-data/SEED_CORPUS_SPEC.md:\n  "
        + "\n  ".join(
            f"{benchmark} SF={scale}: {sorted(platforms)}" for (benchmark, scale), platforms in shallow.items()
        )
    )
    if references:
        from scripts import corpus_compliance_snapshot

        snapshot = corpus_compliance_snapshot.compute_snapshot(BUNDLES)
        for name, run in snapshot.items():
            if run["identity"] is None:
                continue
            payload = validator._load_bundle(BUNDLES / name)
            for producer in ("today", "rule"):
                for lane, rank in run[producer]["ranks"].items():
                    if validator.lane_cohort_key(payload, lane) in references:
                        assert rank["rank"] is None, (name, producer, lane)


def test_the_gate_detects_a_one_platform_cohort(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "a.json", benchmark="tpcds", scale=10.0, platform="DuckDB")

    shallow = validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path)))

    assert shallow == {("tpcds", "10.0"): {"duckdb"}}


def test_engine_variants_count_as_distinct_cohort_identities(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(
        tmp_path,
        "default.json",
        benchmark="tpch",
        scale=1.0,
        platform="Polars",
        requested_engine="default",
        stored_variant="polars-df",
    )
    _write_bundle(
        tmp_path,
        "streaming.json",
        benchmark="tpch",
        scale=1.0,
        platform="Polars",
        requested_engine="streaming",
        stored_variant="polars-df+streaming",
    )
    _write_bundle(tmp_path, "duckdb.json", benchmark="tpch", scale=1.0, platform="DuckDB")

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))

    assert cohorts == {("tpch", "1.0"): {"polars", "polars+streaming", "duckdb"}}
    assert validator.shallow_cohorts(cohorts) == {}


def test_reruns_with_a_stored_variant_join_the_legacy_identity(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "legacy.json", benchmark="tpch", scale=1.0, platform="DuckDB")
    _write_bundle(tmp_path, "rerun.json", benchmark="tpch", scale=1.0, platform="DuckDB", stored_variant="duckdb")
    _write_bundle(
        tmp_path,
        "polars-legacy.json",
        benchmark="tpch",
        scale=1.0,
        platform="Polars",
    )
    _write_bundle(
        tmp_path,
        "polars-rerun.json",
        benchmark="tpch",
        scale=1.0,
        platform="Polars",
        requested_engine="default",
        stored_variant="polars-df",
    )

    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {
        ("tpch", "1.0"): {"duckdb", "polars"}
    }


def test_repeated_variant_bundles_do_not_pad_cohort_depth(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(
        tmp_path,
        "a.json",
        benchmark="tpch",
        scale=1.0,
        platform="Polars",
        requested_engine="streaming",
        stored_variant="polars-df+streaming",
    )
    _write_bundle(
        tmp_path,
        "b.json",
        benchmark="tpch",
        scale=1.0,
        platform="Polars",
        requested_engine="streaming",
    )

    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {
        ("tpch", "1.0"): {"polars+streaming"}
    }


def test_gateway_routed_bundles_contribute_no_identity(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power"},
        "platform": {
            "name": "Snowflake",
            "variant": "snowflake@greybeam",
            "gateway": {"name": "greybeam", "routed": True},
        },
        "run": {"timestamp": "2026-08-01T12:00:00"},
        **_rankable_body(),
    }
    (tmp_path / "gateway.json").write_text(json.dumps(payload), encoding="utf-8")

    assert validator.exclusion_reason(payload) == "gateway_routed"
    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {("tpch", "1.0"): set()}


def _write_sidecar(bundle_path: Path, payload: object) -> None:
    sidecar = bundle_path.parent / f"{bundle_path.stem}.manifest.json"
    if isinstance(payload, str):
        sidecar.write_text(payload, encoding="utf-8")
    else:
        sidecar.write_text(json.dumps(payload), encoding="utf-8")


def test_sidecar_known_defects_exclude_a_bundle_from_cohort_identity_counts(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "duckdb.json", benchmark="tpch", scale=1.0, platform="DuckDB")
    _write_bundle(tmp_path, "datafusion.json", benchmark="tpch", scale=1.0, platform="DataFusion")
    _write_bundle(tmp_path, "spark.json", benchmark="tpch", scale=1.0, platform="Spark")
    spark_path = tmp_path / "spark.json"
    _write_sidecar(spark_path, {"known_defects": ["defective-macdbgen-addresses"]})
    payload = json.loads(spark_path.read_text(encoding="utf-8"))

    assert validator.sidecar_known_defects(spark_path) == ["defective-macdbgen-addresses"]
    assert validator.exclusion_reason(payload, spark_path) == "known_defective_data"
    assert validator.bundle_rankable(payload, spark_path) is False
    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {
        ("tpch", "1.0"): {"duckdb", "datafusion"}
    }


def test_sidecar_known_defects_take_precedence_over_other_exclusion_reasons(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "spark.json", benchmark="tpch", scale=1.0, platform="Spark")
    spark_path = tmp_path / "spark.json"
    payload = json.loads(spark_path.read_text(encoding="utf-8"))
    payload["summary"]["queries"]["failed"] = 1
    spark_path.write_text(json.dumps(payload), encoding="utf-8")
    _write_sidecar(spark_path, {"known_defects": ["defective-macdbgen-addresses"]})

    assert validator.exclusion_reason(payload) == "failed_queries"
    assert validator.exclusion_reason(payload, spark_path) == "known_defective_data"


@pytest.mark.parametrize(
    "sidecar",
    [
        {"result_source": "internal"},
        {"known_defects": []},
        "{not json",
        [1, 2, 3],
        {"known_defects": "defective-macdbgen-addresses"},
        {"known_defects": [123, None]},
    ],
)
def test_sidecar_without_known_defects_preserves_rankability(tmp_path: Path, sidecar: object) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "duckdb.json", benchmark="tpch", scale=1.0, platform="DuckDB")
    bundle_path = tmp_path / "duckdb.json"
    _write_sidecar(bundle_path, sidecar)
    payload = json.loads(bundle_path.read_text(encoding="utf-8"))

    assert validator.sidecar_known_defects(bundle_path) == []
    assert validator.exclusion_reason(payload, bundle_path) is None
    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {("tpch", "1.0"): {"duckdb"}}


def test_validator_and_explorer_agree_on_the_tpch_sf01_cohort() -> None:
    validator = _load_validator()
    bundles = []
    for path in validator.discover_bundles(BUNDLES):
        payload = json.loads(path.read_text(encoding="utf-8"))
        benchmark = payload.get("benchmark")
        if (
            isinstance(benchmark, dict)
            and benchmark.get("id") == "tpch"
            and str(benchmark.get("scale_factor")) == "0.1"
        ):
            bundles.append(path)

    assert bundles, "no committed TPC-H SF0.1 bundles found"
    transformer = BundleTransformer()
    explorer_identities = set()
    defective = 0
    for path in bundles:
        payload = json.loads(path.read_text(encoding="utf-8"))
        entry = transformer.to_manifest_entry(path)
        assert validator.exclusion_reason(payload, path) == entry.ranking_exclusion_reason
        if entry.ranking_exclusion_reason == "known_defective_data":
            defective += 1
        if entry.ranking_exclusion_reason is None:
            explorer_identities.add(entry.variant_id)

    assert defective > 0
    assert validator.cohort_platforms(bundles) == {("tpch", "0.1"): explorer_identities}
    assert explorer_identities == {"clickhouse-local^container", "datafusion", "duckdb", "polars", "sqlite"}


def test_requested_engine_without_variant_string_matches_pipeline(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power"},
        "platform": {"name": "Polars", "execution_engine": {"requested": "streaming"}},
        "run": {"timestamp": "2026-08-01T12:00:00"},
        **_rankable_body(),
    }
    (tmp_path / "constructed.json").write_text(json.dumps(payload), encoding="utf-8")

    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {("tpch", "1.0"): {"polars+streaming"}}


def test_blank_variant_falls_through_to_requested_engine(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power"},
        "platform": {"name": "Polars", "variant": "  ", "execution_engine": {"requested": "streaming"}},
        "run": {"timestamp": "2026-08-01T12:00:00"},
        **_rankable_body(),
    }
    (tmp_path / "blank.json").write_text(json.dumps(payload), encoding="utf-8")

    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {("tpch", "1.0"): {"polars+streaming"}}


def test_stored_variant_string_never_sets_identity(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power"},
        "platform": {"name": "Polars", "variant": "Polars", "execution_engine": {"requested": "streaming"}},
        "run": {"timestamp": "2026-08-01T12:00:00"},
        **_rankable_body(),
    }
    (tmp_path / "same.json").write_text(json.dumps(payload), encoding="utf-8")

    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {("tpch", "1.0"): {"polars+streaming"}}


def test_legacy_streaming_option_reads_through_the_core_legacy_reader(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "matrix.json", benchmark="tpch", scale=1.0, platform="Polars")
    payload = json.loads((tmp_path / "matrix.json").read_text(encoding="utf-8"))
    payload["platform"]["config"] = {"engine_requested": "streaming"}
    (tmp_path / "matrix.json").write_text(json.dumps(payload), encoding="utf-8")
    _write_bundle(tmp_path, "option.json", benchmark="tpch", scale=1.0, platform="Polars")
    payload = json.loads((tmp_path / "option.json").read_text(encoding="utf-8"))
    payload["config"] = {"mode": "dataframe", "platform_options": {"streaming": True}}
    (tmp_path / "option.json").write_text(json.dumps(payload), encoding="utf-8")

    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {("tpch", "1.0"): {"polars+streaming"}}


def test_validator_runs_without_the_benchbox_package_until_an_identity_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_bundle(tmp_path, "unranked.json", benchmark="tpch", scale=1.0, platform="DuckDB")
    payload = json.loads((tmp_path / "unranked.json").read_text(encoding="utf-8"))
    payload["summary"]["validation"] = "not_run"
    (tmp_path / "unranked.json").write_text(json.dumps(payload), encoding="utf-8")
    for name in [name for name in sys.modules if name == "benchbox" or name.startswith("benchbox.")]:
        monkeypatch.setitem(sys.modules, name, None)

    validator = _load_validator()

    assert validator.main(tmp_path) == 0
    assert "tpch SF=1.0: 0 identities ([]) [UNRANKED" in capsys.readouterr().out


_FULL_QUERY_COUNTS = {"tpch": 22, "tpcds": 99}


def _write_phase_bundle(
    directory: Path,
    name: str,
    *,
    platform: str,
    power: str,
    throughput: str,
    streams: int = 3,
    test_type: str | None = None,
    benchmark_id: str = "tpch",
    power_score: float | None = 1.0,
    throughput_score: float | None = 1.0,
) -> None:
    benchmark: dict = {"id": benchmark_id, "scale_factor": 1.0}
    if test_type is not None:
        benchmark["test_type"] = test_type
    throughput_phase: dict = {"status": throughput}
    if throughput != "NOT_RUN":
        if throughput_score is not None:
            throughput_phase["duration_ms"] = 60000
        throughput_phase["stream_results"] = [{"stream_id": index, "success": True} for index in range(1, streams + 1)]
    tpc_metrics = {}
    if power_score is not None:
        tpc_metrics["power_at_size"] = power_score
    if throughput_score is not None and throughput != "NOT_RUN":
        tpc_metrics["throughput_at_size"] = throughput_score
    query_count = _FULL_QUERY_COUNTS.get(benchmark_id)
    if query_count is None:
        queries = [
            {"id": "Q1", "ms": 10.0, "run_type": "measurement", "status": "SUCCESS"},
            {"id": "Q2", "ms": 12.0, "run_type": "measurement", "status": "SUCCESS"},
        ]
    else:
        variant_bases = {14, 23, 24, 39} if benchmark_id == "tpcds" else set()
        query_ids = [
            f"{number}{suffix}"
            for number in range(1, query_count + 1)
            for suffix in (("a", "b") if number in variant_bases else ("",))
        ]
        if throughput == "NOT_RUN":
            queries = [
                {"id": query_id, "iter": 1, "ms": 10.0 + index, "run_type": "measurement", "status": "SUCCESS"}
                for index, query_id in enumerate(query_ids)
            ]
        else:
            queries = [
                {
                    "id": query_id,
                    "ms": 10.0 + index,
                    "run_type": "measurement",
                    "status": "SUCCESS",
                    "stream": stream,
                    "test_type": "throughput",
                }
                for stream in range(1, streams + 1)
                for index, query_id in enumerate(query_ids)
            ]
    payload = {
        "benchmark": benchmark,
        "platform": {"name": platform},
        "run": {"timestamp": "2026-08-01T12:00:00", "streams": streams},
        "phases": {"power_test": {"status": power}, "throughput_test": throughput_phase},
        "summary": {
            "queries": {"total": len(queries), "passed": len(queries), "failed": 0},
            "validation": "passed",
            "tpc_metrics": tpc_metrics,
        },
        "queries": queries,
        "export": {"anonymized": True},
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def _throughput_cohort(validator: ModuleType, directory: Path) -> dict:
    return {
        key: platforms
        for key, platforms in validator.cohort_platforms(validator.discover_bundles(directory)).items()
        if "#throughput" in key[1]
    }


@pytest.mark.parametrize("test_type", [None, "throughput", "Throughput"])
def test_throughput_bundles_form_their_own_cohort(tmp_path: Path, test_type: str | None) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "DataFusion", "Spark"):
        _write_phase_bundle(
            tmp_path, f"{platform}-power.json", platform=platform, power="COMPLETED", throughput="NOT_RUN"
        )
    _write_phase_bundle(
        tmp_path, "duckdb-tp.json", platform="DuckDB", power="NOT_RUN", throughput="COMPLETED", test_type=test_type
    )

    shallow = validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path)))

    assert shallow == {("tpch", "1.0#throughput#3streams"): {"duckdb"}}
    assert validator.main(tmp_path) == 1


def test_a_one_engine_throughput_cohort_fails_without_any_power_bundles(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_phase_bundle(
        tmp_path, "duckdb.json", platform="DuckDB", power="NOT_RUN", throughput="COMPLETED", test_type="throughput"
    )

    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {
        ("tpch", "1.0#throughput#3streams"): {"duckdb"}
    }
    assert validator.main(tmp_path) == 1


def test_three_throughput_engines_pass_the_gate(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "Spark", "Doris"):
        _write_phase_bundle(
            tmp_path,
            f"{platform}.json",
            platform=platform,
            power="NOT_RUN",
            throughput="COMPLETED",
            test_type="throughput",
            power_score=None,
        )

    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {}
    assert validator.main(tmp_path) == 0


def test_throughput_stream_counts_do_not_pad_each_other(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform, streams in (("DuckDB", 2), ("Spark", 3), ("Doris", 3)):
        _write_phase_bundle(
            tmp_path,
            f"{platform}.json",
            platform=platform,
            power="NOT_RUN",
            throughput="COMPLETED",
            streams=streams,
            test_type="throughput",
        )

    assert _throughput_cohort(validator, tmp_path) == {
        ("tpch", "1.0#throughput#2streams"): {"duckdb"},
        ("tpch", "1.0#throughput#3streams"): {"spark", "doris"},
    }


@pytest.mark.parametrize("count_source", ["run", "config"])
def test_corpus_validator_rejects_configured_stream_count_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], count_source: str
) -> None:
    validator = _load_validator()
    _write_phase_bundle(
        tmp_path,
        "bad-stream-count.json",
        platform="DuckDB",
        power="NOT_RUN",
        throughput="COMPLETED",
        test_type="throughput",
    )
    path = tmp_path / "bad-stream-count.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if count_source == "run":
        payload["run"]["streams"] = 4
    else:
        payload["run"].pop("streams")
        payload["config"] = {"streams": 4}
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert validator.main(tmp_path) == 1
    output = capsys.readouterr().out
    assert "bad-stream-count.json" in output
    assert "configured=4" in output
    assert "stream_results=3" in output


@pytest.mark.parametrize("phase_status", ["FAILED", "PARTIAL"])
@pytest.mark.parametrize("count_source", ["run", "config"])
def test_truncated_incomplete_throughput_phase_does_not_fail_corpus_validation(
    tmp_path: Path, phase_status: str, count_source: str
) -> None:
    validator = _load_validator()
    _write_phase_bundle(
        tmp_path,
        "incomplete.json",
        platform="DuckDB",
        power="NOT_RUN",
        throughput="COMPLETED",
        test_type="throughput",
    )
    path = tmp_path / "incomplete.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    phase = payload["phases"]["throughput_test"]
    phase["status"] = phase_status
    phase["stream_results"] = phase["stream_results"][:2]
    phase["errors"] = ["Stream 3 timed out"]
    if count_source == "config":
        payload["run"].pop("streams")
        payload["config"] = {"streams": 3}
    path.write_text(json.dumps(payload), encoding="utf-8")

    cohorts = validator.cohort_platforms([path])

    assert cohorts == {("tpch", "1.0#throughput#2streams"): set()}


def test_corpus_validator_skips_stream_count_check_without_a_configured_count(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_phase_bundle(
        tmp_path,
        "older.json",
        platform="DuckDB",
        power="NOT_RUN",
        throughput="COMPLETED",
        test_type="throughput",
    )
    path = tmp_path / "older.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["run"].pop("streams")
    payload["config"] = {}
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert validator._throughput_stream_count_mismatch(payload) is None
    validator.cohort_platforms([path])


def _complete_throughput_payload(directory: Path, benchmark_id: str = "tpch", streams: int = 3) -> dict:
    _write_phase_bundle(
        directory,
        "complete.json",
        platform="DuckDB",
        power="NOT_RUN",
        throughput="COMPLETED",
        test_type="throughput",
        benchmark_id=benchmark_id if benchmark_id in _FULL_QUERY_COUNTS else "tpch",
        streams=streams,
    )
    payload = json.loads((directory / "complete.json").read_text(encoding="utf-8"))
    payload["benchmark"]["id"] = benchmark_id
    return payload


def _shift_stream_ids(payload: dict, offset: int) -> None:
    for entry in payload["phases"]["throughput_test"]["stream_results"]:
        entry["stream_id"] += offset
    for query in payload["queries"]:
        query["stream"] += offset


def _duplicate_stream_id(payload: dict) -> None:
    payload["phases"]["throughput_test"]["stream_results"][1]["stream_id"] = 1


def _query_number(query: dict) -> int:
    return int("".join(character for character in query["id"] if character.isdigit()))


def _drop_first_queries_of_stream_one(payload: dict) -> None:
    payload["queries"] = [
        query for query in payload["queries"] if not (query["stream"] == 1 and _query_number(query) <= 5)
    ]


def _drop_every_query_of_last_stream(payload: dict) -> None:
    payload["queries"] = [query for query in payload["queries"] if query["stream"] != 3]


def _add_query_from_unknown_stream(payload: dict) -> None:
    payload["queries"].append({**payload["queries"][0], "stream": 9})


def _keep_one_stream(payload: dict) -> None:
    phase = payload["phases"]["throughput_test"]
    phase["stream_results"] = phase["stream_results"][:1]
    payload["run"]["streams"] = 1
    payload["queries"] = [query for query in payload["queries"] if query["stream"] == 1]


def _make_one_query_untimed(payload: dict) -> None:
    payload["queries"][0].pop("ms", None)


INCOMPLETE_STREAM_MUTATIONS = {
    "zero-based-ids": lambda payload: _shift_stream_ids(payload, -1),
    "ids-start-at-five": lambda payload: _shift_stream_ids(payload, 4),
    "duplicate-id": _duplicate_stream_id,
    "five-queries-missing": _drop_first_queries_of_stream_one,
    "last-stream-has-no-queries": _drop_every_query_of_last_stream,
    "query-from-unknown-stream": _add_query_from_unknown_stream,
    "single-stream": _keep_one_stream,
    "usable-timing-missing": _make_one_query_untimed,
}


@pytest.mark.parametrize("mutation", INCOMPLETE_STREAM_MUTATIONS)
def test_incomplete_throughput_streams_are_not_clean_and_are_named(tmp_path: Path, mutation: str) -> None:
    validator = _load_validator()
    payload = _complete_throughput_payload(tmp_path)
    assert validator._throughput_phase_clean(payload) is True
    assert validator.exclusion_reason(payload) is None

    INCOMPLETE_STREAM_MUTATIONS[mutation](payload)

    assert validator._throughput_phase_clean(payload) is False
    assert validator.exclusion_reason(payload) == "incomplete_throughput_streams"


def _rename_stream_key(payload: dict) -> None:
    for query in payload["queries"]:
        query["stream_id"] = query.pop("stream")


def _numeric_query_ids(payload: dict) -> None:
    for query in payload["queries"]:
        if query["id"].isdigit():
            query["id"] = int(query["id"])


def _drop_query_status(payload: dict) -> None:
    for query in payload["queries"]:
        query.pop("status")


PARITY_ONLY_MUTATIONS = {
    "stream-id-key": _rename_stream_key,
    "numeric-query-ids": _numeric_query_ids,
    "missing-query-status": _drop_query_status,
}


@pytest.mark.parametrize("benchmark_id", ["tpch", "tpcds", "ssb"])
@pytest.mark.parametrize("mutation", [None, *INCOMPLETE_STREAM_MUTATIONS, *PARITY_ONLY_MUTATIONS])
def test_corpus_and_submission_validators_agree_on_stream_completeness(
    tmp_path: Path, benchmark_id: str, mutation: str | None
) -> None:
    from benchbox.validation.bundle import throughput_stream_defects

    validator = _load_validator()
    payload = _complete_throughput_payload(tmp_path, benchmark_id)
    if mutation is not None:
        {**INCOMPLETE_STREAM_MUTATIONS, **PARITY_ONLY_MUTATIONS}[mutation](payload)

    assert validator._throughput_streams_incomplete(payload) == bool(throughput_stream_defects(payload))


def test_non_tpc_throughput_streams_need_contiguous_ids_but_not_a_fixed_query_set(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = _complete_throughput_payload(tmp_path, "ssb")
    payload["queries"] = payload["queries"][:4]
    assert validator._throughput_streams_incomplete(payload) is False

    _shift_stream_ids(payload, -1)

    assert validator._throughput_streams_incomplete(payload) is True


def test_tpcds_variant_pairs_cover_their_base_query(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = _complete_throughput_payload(tmp_path, "tpcds")
    assert {query["id"] for query in payload["queries"]} >= {"14a", "14b", "23a", "39b"}
    assert validator._throughput_streams_incomplete(payload) is False

    payload["queries"] = [query for query in payload["queries"] if query["id"] != "14b"]

    assert validator._throughput_streams_incomplete(payload) is True


def test_query_identifiers_are_normalized_like_the_submission_validator(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = _complete_throughput_payload(tmp_path)
    for query in payload["queries"]:
        query["id"] = f"Q{query['id']}.sql"

    assert validator._throughput_streams_incomplete(payload) is False


def test_not_run_power_phase_does_not_make_a_throughput_bundle_power(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_phase_bundle(tmp_path, "tp.json", platform="DuckDB", power="NOT_RUN", throughput="COMPLETED")

    assert set(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {
        ("tpch", "1.0#throughput#3streams")
    }


def test_phase_names_are_case_normalized_and_standard_is_power(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "upper.json", benchmark="tpch", scale=1.0, platform="DuckDB", test_type="POWER")
    _write_bundle(tmp_path, "standard.json", benchmark="tpch", scale=1.0, platform="Spark", test_type="Standard")
    (tmp_path / "combined.json").write_text(json.dumps(combined_bundle("Doris")), encoding="utf-8")
    _write_bundle(tmp_path, "none.json", benchmark="tpch", scale=1.0, platform="Polars", test_type=None)
    _write_bundle(tmp_path, "unknown.json", benchmark="tpch", scale=1.0, platform="Trino", test_type=None)
    unknown = json.loads((tmp_path / "unknown.json").read_text(encoding="utf-8"))
    unknown["phases"] = {}
    (tmp_path / "unknown.json").write_text(json.dumps(unknown), encoding="utf-8")

    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {
        ("tpch", "1.0"): {"duckdb", "spark", "polars"},
        ("tpch", "1.0#combined"): {"doris"},
        ("tpch", "1.0#unknown"): set(),
    }


def _rankable_bundle(directory: Path, name: str, platform: str, **overrides: object) -> None:
    payload: dict = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power", "compliance_class": "official"},
        "platform": {"name": platform},
        "run": {"timestamp": "2026-08-01T12:00:00"},
        "export": {"anonymized": True},
        **_rankable_body(),
    }
    payload.update(overrides)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


UNRANKABLE_OVERRIDES = {
    "failed-queries": {"summary": {"queries": {"total": 2, "passed": 1, "failed": 1}, "validation": "passed"}},
    "partial-validation": {"summary": {"queries": {"total": 2, "passed": 2, "failed": 0}, "validation": "partial"}},
    "failed-validation": {"summary": {"queries": {"total": 2, "passed": 2, "failed": 0}, "validation": "FAILED"}},
    "translation-fallback": {
        "summary": {"queries": {"total": 2, "passed": 2, "failed": 0}, "validation": "passed"},
        "execution": {"translation": "fallback"},
    },
}


@pytest.mark.parametrize("reason", sorted(UNRANKABLE_OVERRIDES))
def test_an_unrankable_bundle_does_not_count_toward_depth(tmp_path: Path, reason: str) -> None:
    validator = _load_validator()
    _rankable_bundle(tmp_path, "a.json", "DuckDB")
    _rankable_bundle(tmp_path, "b.json", "DataFusion")
    _rankable_bundle(tmp_path, "c.json", "Spark", **UNRANKABLE_OVERRIDES[reason])

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))

    assert cohorts == {("tpch", "1.0"): {"duckdb", "datafusion"}}
    assert validator.shallow_cohorts(cohorts) == cohorts
    assert validator.main(tmp_path) == 1


def test_native_reference_depth_never_borrows_other_layouts_or_invalid_runs(tmp_path: Path, capsys) -> None:
    validator = _load_validator()

    def write_native(name: str, platform: str, stamp: str, *, failed: bool = False) -> None:
        _rankable_bundle(
            tmp_path,
            name,
            platform,
            benchmark={
                "id": "tpch",
                "scale_factor": 1.0,
                "test_type": "power",
                "data_generator_backend": "benchbox-datagen",
                "data_generation_format": "parquet",
                "data_generation_hash": stamp,
                "data_generation_layout": verified_parquet_receipt(stamp),
            },
            **(UNRANKABLE_OVERRIDES["failed-validation"] if failed else {}),
        )

    a, b = "a" * 64, "b" * 64
    key_a = validator.NativeLayoutCohortKey(
        "tpch", "1.0", f"native-parquet-v2-{verified_parquet_receipt(a)['digest']}", "", True
    )
    key_b = validator.NativeLayoutCohortKey(
        "tpch", "1.0", f"native-parquet-v2-{verified_parquet_receipt(b)['digest']}", "", True
    )
    write_native("a.json", "DuckDB", a)
    write_native("repeat.json", "DuckDB", a)
    write_native("bad.json", "PostgreSQL", a, failed=True)
    write_native("other.json", "Spark", b)
    assert validator.main(tmp_path) == 0
    assert "REFERENCE ONLY" in capsys.readouterr().out
    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {
        key_a: {"duckdb"},
        key_b: {"spark"},
    }
    write_native("second.json", "DataFusion", a)
    assert validator.main(tmp_path) == 0
    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {
        key_a: {"duckdb", "datafusion"},
        key_b: {"spark"},
    }
    write_native("third.json", "PostgreSQL", a)
    assert validator.main(tmp_path) == 0
    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {
        key_b: {"spark"},
    }


def test_native_throughput_depth_uses_the_scored_round_streams_and_sequence(tmp_path: Path) -> None:
    from scripts import corpus_compliance_snapshot
    from tests.unit.scripts.explorer_pipeline.conftest import TPCDS_QUERY_IDS

    validator = _load_validator()
    stamp = "d" * 64
    source = tmp_path / "bundles"
    source.mkdir()

    def write(
        engine: str,
        streams: int,
        sequence: str | None,
        errors: bool = False,
        second_round: bool = False,
        name: str | None = None,
    ) -> None:
        payload = throughput_bundle(engine, benchmark="tpcds", streams=streams)
        payload["queries"] = [
            {**payload["queries"][0], "id": query_id, "stream": stream}
            for stream in range(1, streams + 1)
            for query_id in TPCDS_QUERY_IDS
        ]
        if second_round:
            phases = payload["phases"]
            phases["maintenance_test"] = {}
            phases["maintenance_test_2"] = {}
            phases["throughput_test_2"] = {
                **phases["throughput_test"],
                "stream_results": [
                    {**stream, "stream_id": stream["stream_id"] + streams}
                    for stream in phases["throughput_test"]["stream_results"]
                ],
            }
            payload["queries"] += [
                {**query, "stream": query["stream"] + streams, "run": 2} for query in payload["queries"]
            ]
        total = len(payload["queries"])
        payload["summary"]["queries"] = {"total": total, "passed": total, "failed": 0}
        payload["benchmark"].update(
            id="TPC-DS",
            data_generator_backend="benchbox-datagen",
            data_generation_format="parquet",
            data_generation_hash=stamp,
            data_generation_layout=verified_parquet_receipt(stamp, benchmark="tpcds"),
            power_stream_policy=sequence,
        )
        payload["run"]["id"] = name or engine
        if errors:
            phase = "throughput_test_2" if second_round else "throughput_test"
            payload["phases"][phase]["errors"] = ["recorded failure"]
        (source / f"{name or engine}.json").write_text(json.dumps(payload), encoding="utf-8")

    for engine, streams, sequence in (("duckdb", 2, None), ("datafusion", 3, None), ("spark", 2, "spec-sequence")):
        write(engine, streams, sequence)
    cohorts = validator.cohort_platforms(validator.discover_bundles(source))
    assert set(map(frozenset, validator.native_reference_cohorts(cohorts).values())) == {
        frozenset({"duckdb"}),
        frozenset({"datafusion"}),
        frozenset({"spark"}),
    }
    snapshot = corpus_compliance_snapshot.compute_snapshot(source)
    for producer in ("today", "rule"):
        ranks = [next(iter(run[producer]["ranks"].values())) for run in snapshot.values()]
        assert len({rank["cohort"] for rank in ranks}) == 3
        assert {rank["exclusion_reason"] for rank in ranks} == {"below_native_layout_minimum"}

    write("datafusion", 2, None)
    write("spark", 2, None, errors=True, second_round=True)
    settings = validator.cohort_platforms(validator.discover_bundles(source))
    assert all(len(group) < 3 for group in settings.values())
    for producer in ("today", "rule"):
        snapshot = corpus_compliance_snapshot.compute_snapshot(source)
        assert all(rank["rank"] is None for run in snapshot.values() for rank in run[producer]["ranks"].values())
    import duckdb

    from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline

    out = tmp_path / "out"
    ExplorerPipeline().run(tmp_path, out)
    with duckdb.connect(str(out / "results.duckdb"), read_only=True) as db:
        for relation in ("results", "result_detail_metrics"):
            assert db.execute(f"SELECT throughput_at_size FROM {relation} WHERE platform_id = 'spark'").fetchall() == [
                (None,)
            ]
    write("spark", 2, None, second_round=True)
    settings = validator.cohort_platforms(validator.discover_bundles(source))
    assert {"duckdb", "datafusion", "spark"} in settings.values()
    snapshot = corpus_compliance_snapshot.compute_snapshot(source)
    for producer in ("today", "rule"):
        assert all(rank["rank"] is not None for run in snapshot.values() for rank in run[producer]["ranks"].values())

    write("spark", 2, None, name="aaa-repeat")
    first = corpus_compliance_snapshot.compute_identity_medians(source)
    (source / "aaa-repeat.json").rename(source / "zzz-repeat.json")
    second = corpus_compliance_snapshot.compute_identity_medians(source)
    assert second == first
    for rows in second.values():
        spark = [row for row in rows if row["variant_id"] == "spark"]
        assert [(row["run_count"], row["median_score"], row["rank"]) for row in spark] == [
            (2, pytest.approx(3741.26), 1)
        ]


def test_declared_phase_cannot_grant_native_reference_admission() -> None:
    validator = _load_validator()
    payload = {"benchmark": {"id": "clickbench", "scale_factor": 1.0, "test_type": "power#native-parquet-fake"}}
    key = validator.lane_cohort_key(payload, validator.CORPUS_RULE.LANE_OWN)
    assert not validator.native_reference_cohorts({key: {"duckdb"}})


def test_throughput_bundles_without_a_primary_metric_leave_the_cohort_unranked(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "Spark", "Doris"):
        _write_phase_bundle(
            tmp_path,
            f"{platform}.json",
            platform=platform,
            power="NOT_RUN",
            throughput="COMPLETED",
            test_type="throughput",
            throughput_score=None,
        )

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))

    assert cohorts == {("tpch", "1.0#throughput#3streams"): set()}
    assert validator.unranked_cohorts(cohorts) == [("tpch", "1.0#throughput#3streams")]


def test_throughput_bundles_on_a_geomean_benchmark_are_rankable(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "Spark", "Doris"):
        _write_phase_bundle(
            tmp_path,
            f"{platform}.json",
            platform=platform,
            power="NOT_RUN",
            throughput="COMPLETED",
            test_type="throughput",
            benchmark_id="ssb",
            power_score=None,
            throughput_score=None,
        )

    assert validator.main(tmp_path) == 0
    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {
        ("ssb", "1.0#throughput#3streams"): {"duckdb", "spark", "doris"}
    }


def test_a_failed_throughput_bundle_cannot_complete_a_throughput_cohort(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "Spark"):
        _write_phase_bundle(
            tmp_path,
            f"{platform}.json",
            platform=platform,
            power="NOT_RUN",
            throughput="COMPLETED",
            test_type="throughput",
        )
    sqlite = json.loads((tmp_path / "Spark.json").read_text(encoding="utf-8"))
    sqlite["platform"]["name"] = "SQLite"
    sqlite["phases"]["throughput_test"]["status"] = "FAILED"
    sqlite["summary"] = {"queries": {"total": 66, "passed": 21, "failed": 45}, "validation": "partial"}
    (tmp_path / "SQLite.json").write_text(json.dumps(sqlite), encoding="utf-8")

    assert _throughput_cohort(validator, tmp_path) == {("tpch", "1.0#throughput#3streams"): {"duckdb", "spark"}}
    assert validator.main(tmp_path) == 1


def test_a_cohort_with_only_unrankable_bundles_is_reported_unranked_and_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    validator = _load_validator()
    for platform in ("BigQuery", "Databricks", "Snowflake"):
        _rankable_bundle(tmp_path, f"{platform}.json", platform, **UNRANKABLE_OVERRIDES["failed-queries"])
    for platform in ("DuckDB", "DataFusion", "Spark"):
        _write_bundle(tmp_path, f"{platform}.json", benchmark="tpcds", scale=1.0, platform=platform)

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))

    assert cohorts[("tpch", "1.0")] == set()
    assert validator.shallow_cohorts(cohorts) == {}
    assert validator.unranked_cohorts(cohorts) == [("tpch", "1.0")]
    assert validator.main(tmp_path) == 0
    captured = capsys.readouterr().out
    assert "tpch SF=1.0: 0 identities ([]) [UNRANKED" in captured
    assert "UNRANKED: 1 cohort(s)" in captured
    assert "All 1 ranked cohort(s) meet" in captured


@pytest.mark.parametrize("rankable", [1, 2])
def test_a_cohort_with_one_or_two_rankable_identities_still_fails(tmp_path: Path, rankable: int) -> None:
    validator = _load_validator()
    for index, platform in enumerate(("DuckDB", "DataFusion")[:rankable]):
        _rankable_bundle(tmp_path, f"ok{index}.json", platform)
    for platform in ("BigQuery", "Snowflake"):
        _rankable_bundle(tmp_path, f"{platform}.json", platform, **UNRANKABLE_OVERRIDES["failed-queries"])

    shallow = validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path)))

    assert len(shallow[("tpch", "1.0")]) == rankable
    assert validator.main(tmp_path) == 1


def test_the_gate_accepts_a_full_cohort(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "DataFusion", "Spark"):
        _write_bundle(tmp_path, f"{platform}.json", benchmark="tpcds", scale=10.0, platform=platform)

    assert validator.shallow_cohorts(validator.cohort_platforms(validator.discover_bundles(tmp_path))) == {}


def test_versions_of_one_platform_do_not_count_as_distinct_identities(tmp_path: Path) -> None:
    validator = _load_validator()
    for index, version in enumerate(("1.0.0", "1.5.5", "1.6.0.dev365")):
        _write_bundle(
            tmp_path,
            f"duckdb-{index}.json",
            benchmark="tpch",
            scale=10.0,
            platform="DuckDB",
            platform_version=version,
        )

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))
    assert cohorts == {("tpch", "10.0"): {"duckdb"}}
    assert validator.shallow_cohorts(cohorts) == cohorts


def test_versions_do_not_pad_an_ordinary_cross_platform_cohort(tmp_path: Path) -> None:
    validator = _load_validator()
    for index, version in enumerate(("1.0", "2.0", "3.0")):
        _write_bundle(
            tmp_path,
            f"datafusion-{index}.json",
            benchmark="tpch",
            scale=10.0,
            platform="DataFusion",
            platform_version=version,
        )

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))
    assert cohorts == {("tpch", "10.0"): {"datafusion"}}
    assert validator.shallow_cohorts(cohorts) == cohorts


def test_the_folder_a_result_sits_in_does_not_change_its_identity(tmp_path: Path) -> None:
    validator = _load_validator()
    for folder in ("flat", "duckdb-version-matrix"):
        for index, version in enumerate(("1.4.4", "1.5.5")):
            _write_bundle(
                tmp_path / folder,
                f"duckdb-{index}.json",
                benchmark="tpch",
                scale=10.0,
                platform="DuckDB",
                platform_version=version,
            )

    by_folder = {
        folder: validator.cohort_platforms(validator.discover_bundles(tmp_path / folder))
        for folder in ("flat", "duckdb-version-matrix")
    }

    assert by_folder["flat"] == by_folder["duckdb-version-matrix"] == {("tpch", "10.0"): {"duckdb"}}


def test_duckdb_dev_wheel_resolves_to_a_pre_release_package_version(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(
        tmp_path,
        "duckdb-dev.json",
        benchmark="tpch",
        scale=10.0,
        platform="DuckDB",
        platform_version="2.0.0-alpha38615",
        execution_version="1.6.0.dev365",
    )
    path = tmp_path / "duckdb-dev.json"

    identity = validator._comparison_identity(path, validator._load_bundle(path))

    assert identity.comparison_version.version == "1.6.0.dev365"
    assert identity.comparison_version.is_release is False
    assert identity.cohort_key == "duckdb"
    assert validator.cohort_platforms([path]) == {("tpch", "10.0"): {"duckdb"}}


def test_companion_files_are_not_counted_as_bundles(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_bundle(tmp_path, "a.json", benchmark="tpch", scale=1.0, platform="DuckDB")
    for companion in ("a.manifest.json", "a.plans.json", "a.tuning.json", "a.applied.json"):
        (tmp_path / companion).write_text("{}", encoding="utf-8")
    (tmp_path / "submission-manifest.json").write_text("{}", encoding="utf-8")

    assert [path.name for path in validator.discover_bundles(tmp_path)] == ["a.json"]


def test_an_unreadable_bundle_fails_closed(tmp_path: Path) -> None:
    validator = _load_validator()
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(validator.CorpusReadError):
        validator.cohort_platforms(validator.discover_bundles(tmp_path))


@pytest.mark.parametrize(
    ("platforms", "expected_exit"),
    [(("DuckDB",), 1), (("DuckDB", "DataFusion", "Spark"), 0)],
)
def test_the_entry_point_returns_the_right_exit_code(
    tmp_path: Path, platforms: tuple[str, ...], expected_exit: int
) -> None:
    validator = _load_validator()
    for platform in platforms:
        _write_bundle(tmp_path, f"{platform}.json", benchmark="tpcds", scale=10.0, platform=platform)

    assert validator.main(tmp_path) == expected_exit


def test_recency_report_uses_bundle_timestamps(tmp_path: Path) -> None:
    validator = _load_validator()
    as_of = dt.date(2026, 9, 4)
    _write_bundle(
        tmp_path,
        "old.json",
        benchmark="tpch",
        scale=1.0,
        platform="DuckDB",
        run_timestamp="2026-05-02T10:00:00",
    )
    _write_bundle(
        tmp_path,
        "new.json",
        benchmark="tpch",
        scale=1.0,
        platform="DataFusion",
        run_timestamp="2026-08-26T10:00:00",
    )
    _write_bundle(
        tmp_path,
        "other.json",
        benchmark="tpcds",
        scale=10.0,
        platform="Spark",
        run_timestamp="2026-07-01T10:00:00",
    )

    overall, per_cohort, warnings = validator.cohort_recency(validator.discover_bundles(tmp_path), as_of=as_of)

    assert warnings == []
    assert overall is not None
    assert overall.oldest == dt.date(2026, 5, 2)
    assert overall.newest == dt.date(2026, 8, 26)
    assert overall.oldest_age_days == 125
    assert overall.newest_age_days == 9
    assert overall.bundle_count == 3
    assert per_cohort[("tpch", "1.0")].oldest_age_days == 125
    assert per_cohort[("tpch", "1.0")].newest_age_days == 9
    assert per_cohort[("tpcds", "10.0")].oldest_age_days == 65


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        ("2026-09-05", dt.date(2026, 9, 5)),
        ("2026-09-04T23:59:59-12:00", dt.date(2026, 9, 5)),
        ("2026-09-05T00:15:00+14:00", dt.date(2026, 9, 4)),
        ("2026-09-05T12:00:00Z", dt.date(2026, 9, 5)),
        ("2026-09-05T12:00:00", dt.date(2026, 9, 5)),
    ],
)
def test_run_timestamp_contract_uses_utc_calendar_days(timestamp: str, expected: dt.date) -> None:
    validator = _load_validator()
    assert validator.parse_run_date({"run": {"timestamp": timestamp}}) == expected


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-09-05Tnot-a-time",
        "2026-09-05T12:00",
        "2026-09-05T12:00:00Z trailing",
        "2026-02-30",
        "2026-09-05 12:00:00",
        "2026-09-05T12:00:00+24:00",
    ],
)
def test_run_timestamp_contract_rejects_malformed_or_trailing_text(timestamp: str) -> None:
    validator = _load_validator()
    with pytest.raises(validator.CorpusReadError, match="unparseable run.timestamp"):
        validator.parse_run_date({"run": {"timestamp": timestamp}})


def test_recency_defaults_to_the_utc_current_day(monkeypatch: pytest.MonkeyPatch) -> None:
    validator = _load_validator()
    monkeypatch.setattr(validator, "utc_today", lambda: dt.date(2026, 9, 5))
    assert validator.age_days(dt.date(2026, 9, 4)) == 1


def test_age_does_not_fail_a_deep_enough_cohort(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    validator = _load_validator()
    as_of = dt.date(2026, 9, 4)
    for platform in ("DuckDB", "DataFusion", "Spark"):
        _write_bundle(
            tmp_path,
            f"{platform}.json",
            benchmark="tpch",
            scale=1.0,
            platform=platform,
            run_timestamp="2026-01-01T00:00:00",
        )

    assert validator.main(tmp_path, as_of=as_of) == 0
    captured = capsys.readouterr().out
    assert "Recency" in captured
    assert "oldest=2026-01-01 (246 days)" in captured
    assert "informational only" in captured
    assert "does not affect ranking eligibility" in captured


def test_missing_run_timestamp_is_omitted_from_recency(tmp_path: Path) -> None:
    validator = _load_validator()
    as_of = dt.date(2026, 9, 4)
    _write_bundle(
        tmp_path,
        "ok.json",
        benchmark="tpch",
        scale=1.0,
        platform="DuckDB",
        run_timestamp="2026-05-02T10:00:00",
    )
    bare = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power"},
        "platform": {"name": "DataFusion"},
    }
    (tmp_path / "bare.json").write_text(json.dumps(bare), encoding="utf-8")

    overall, per_cohort, warnings = validator.cohort_recency(validator.discover_bundles(tmp_path), as_of=as_of)

    assert len(warnings) == 1
    assert "run.timestamp" in warnings[0]
    assert warnings[0].startswith("WARN")
    assert overall is not None
    assert overall.bundle_count == 1
    assert overall.oldest == dt.date(2026, 5, 2)
    assert per_cohort[("tpch", "1.0")].bundle_count == 1


def test_recency_names_missing_parseable_timestamps_when_bundles_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "DataFusion", "Spark"):
        _write_bundle(
            tmp_path,
            f"{platform}.json",
            benchmark="tpch",
            scale=1.0,
            platform=platform,
            run_timestamp="2026-09-05Tnot-a-time",
        )

    assert validator.main(tmp_path, as_of=dt.date(2026, 9, 5)) == 0
    captured = capsys.readouterr().out
    assert "Overall: no parseable run timestamps" in captured
    assert "Overall: no bundles" not in captured


def test_timestamp_less_bundle_does_not_fail_depth_exit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    validator = _load_validator()
    as_of = dt.date(2026, 9, 4)
    for platform in ("DuckDB", "DataFusion", "Spark"):
        _write_bundle(
            tmp_path,
            f"{platform}.json",
            benchmark="tpch",
            scale=1.0,
            platform=platform,
            run_timestamp="2026-08-01T00:00:00",
        )
    bare = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "test_type": "power"},
        "platform": {"name": "ClickHouse"},
        "export": {"anonymized": True},
    }
    (tmp_path / "bare.json").write_text(json.dumps(bare), encoding="utf-8")

    assert validator.main(tmp_path, as_of=as_of) == 0
    captured = capsys.readouterr().out
    assert "WARN" in captured
    assert "run.timestamp" in captured
    assert "Recency" in captured
    assert "oldest=2026-08-01" in captured
    assert "3 bundles" in captured
    assert "All 1 ranked cohort(s) meet" in captured


def test_override_companions_are_not_read_as_bundles(tmp_path: Path) -> None:
    validator = _load_validator()
    (tmp_path / "x_sf1_duckdb_sql_20261001_000000_aaaa.json").write_text("{}")
    (tmp_path / "x_sf1_duckdb_sql_20261001_000000_aaaa.override.json").write_text("{}")
    (tmp_path / "x_sf1_duckdb_sql_20261001_000000_aaaa.manifest.json").write_text("{}")

    names = [path.name for path in validator.discover_bundles(tmp_path)]

    assert names == ["x_sf1_duckdb_sql_20261001_000000_aaaa.json"]


def _explorer_view(path: Path) -> tuple[str, str | None]:
    entry = BundleTransformer().to_manifest_entry(path)
    return canonical_phase(entry.test_type), ranking_exclusion_reason(entry)


def _explorer_pipeline_view(path: Path) -> tuple[str, str | None]:
    entry = BundleTransformer().to_manifest_entry(path)
    return canonical_phase(entry.test_type), entry.ranking_exclusion_reason


def _mutated_combined(benchmark: str, mutate: Callable[[dict], object]) -> dict:
    data = combined_bundle(benchmark=benchmark)
    mutate(data)
    return data


def _parity_variants() -> dict[str, dict]:
    if not _EXPLORER_FIXTURES_PRESENT:
        return {}

    def variant(**changes: object) -> dict:
        import copy

        data = copy.deepcopy(MINIMAL_BUNDLE)
        for key, value in changes.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        return data

    def with_benchmark(**changes: object) -> dict:
        data = variant()
        data["benchmark"].update(changes)
        return data

    def without_test_type(phases: dict) -> dict:
        data = variant(phases=phases)
        del data["benchmark"]["test_type"]
        return data

    clean_queries = {"total": 2, "passed": 2, "failed": 0}

    def query(query_id: str, ms: object = 100.0, run_type: str | None = "measurement", **extra: object) -> dict:
        row: dict = {"id": query_id, "ms": ms, "status": "SUCCESS"}
        if run_type is not None:
            row["run_type"] = run_type
        row.update(extra)
        return row

    def with_queries(rows: list, total: int, **changes: object) -> dict:
        data = variant(queries=rows, **changes)
        data["summary"] = {**data["summary"], "queries": {"total": total, "passed": total, "failed": 0}}
        return data

    def with_tpc_metrics(metrics: dict, benchmark_id: str = "tpch", test_type: str = "power") -> dict:
        data = with_benchmark(id=benchmark_id, test_type=test_type)
        data["summary"] = {**data["summary"], "tpc_metrics": metrics}
        return data

    def with_sections(**sections: dict) -> dict:
        data = variant()
        for name, content in sections.items():
            data[name] = content
        return data

    def throughput_variant(**changes: object) -> dict:
        data = throughput_bundle(**{k: v for k, v in changes.items() if k != "summary"})
        if "summary" in changes:
            data["summary"] = {**data["summary"], **changes["summary"]}
        return data

    def throughput_phase_variant(**phase_changes: object) -> dict:
        data = throughput_variant(throughput_at_size=500.0, streams=3)
        phase = data["phases"]["throughput_test"]
        phase.update(phase_changes)
        return data

    def timed_out_stream() -> dict:
        data = throughput_variant(throughput_at_size=500.0, streams=3)
        phase = data["phases"]["throughput_test"]
        phase["status"] = "FAILED"
        phase["stream_results"] = phase["stream_results"][:2]
        phase["errors"] = ["Stream 3 timed out after 600s"]
        return data

    return {
        "throughput-timed-out-stream-with-score": timed_out_stream(),
        "throughput-phase-failed-with-score": throughput_phase_variant(status="FAILED"),
        "throughput-stream-unsuccessful-with-score": throughput_phase_variant(
            stream_results=[
                {"stream_id": 1, "success": True},
                {"stream_id": 2, "success": True},
                {"stream_id": 3, "success": False},
            ]
        ),
        "throughput-stream-success-not-boolean": throughput_phase_variant(
            stream_results=[{"stream_id": 1, "success": "true"}]
        ),
        "throughput-phase-errors-with-score": throughput_phase_variant(errors=["stream 2 reported an error"]),
        "throughput-outstanding-work-with-score": throughput_phase_variant(
            outstanding_work={"stream_ids": [3], "cleanup_state": "outstanding"}
        ),
        "throughput-empty-stream-results-with-score": throughput_phase_variant(stream_results=[]),
        "throughput-phase-block-missing-with-score": with_tpc_metrics(
            {"throughput_at_size": 500.0}, test_type="throughput"
        ),
        "throughput-clean-empty-errors": throughput_phase_variant(errors=[], outstanding_work=None),
        "throughput-without-power-score": with_tpc_metrics({"throughput_at_size": 3741.0}, test_type="throughput"),
        "throughput-clean": throughput_variant(),
        "throughput-clean-tpcds": throughput_variant(benchmark="tpcds"),
        "throughput-clean-two-streams": throughput_variant(streams=2),
        "throughput-power-score-only": throughput_variant(throughput_at_size=None, power_at_size=1234.0),
        "throughput-score-and-power-score": throughput_variant(power_at_size=1234.0),
        "throughput-no-score": throughput_variant(throughput_at_size=None),
        "throughput-zero-score": throughput_variant(throughput_at_size=0.0),
        "throughput-negative-score": throughput_variant(throughput_at_size=-1.0),
        "throughput-nan-score": throughput_variant(throughput_at_size=float("nan")),
        "throughput-unparseable-score": throughput_variant(throughput_at_size="abc"),
        "throughput-failed-queries": throughput_variant(
            summary={"queries": {"total": 66, "passed": 21, "failed": 45}, "validation": "partial"}
        ),
        "throughput-unofficial": throughput_variant(compliance_class="unofficial_subscale"),
        "throughput-geomean-benchmark": throughput_variant(benchmark="ssb", throughput_at_size=None),
        "power-with-throughput-score-only": with_tpc_metrics({"throughput_at_size": 3741.0}),
        "combined-phase-with-power-score-only": with_tpc_metrics({"power_at_size": 10.0}, test_type="combined"),
        "combined-tpch-clean": combined_bundle(),
        "combined-tpcds-clean": combined_bundle(benchmark="tpcds"),
        "combined-tpch-non-transactional-refresh": combined_bundle(transactional=False),
        "combined-tpcds-non-transactional-maintenance": combined_bundle(benchmark="tpcds", transactional=False),
        "combined-tpch-without-qph": combined_bundle(qph=None),
        "combined-tpcds-without-qph": combined_bundle(benchmark="tpcds", qph=None),
        "combined-tpch-failed-throughput-stream": _mutated_combined(
            "tpch", lambda data: data["phases"]["throughput_test"]["stream_results"][1].update(success=False)
        ),
        "combined-tpch-throughput-phase-failed": _mutated_combined(
            "tpch", lambda data: data["phases"]["throughput_test"].update(status="FAILED")
        ),
        "combined-tpch-failed-power-refresh": _mutated_combined(
            "tpch", lambda data: data["phases"]["power_test"]["refresh_functions"][1].update(status="FAILED")
        ),
        "combined-tpch-failed-refresh-stream": _mutated_combined(
            "tpch", lambda data: data["phases"]["throughput_test"]["refresh_stream"].update(status="FAILED")
        ),
        "combined-tpch-failed-refresh-pair": _mutated_combined(
            "tpch",
            lambda data: data["phases"]["throughput_test"]["refresh_stream"]["pairs"][0].update(status="FAILED"),
        ),
        "combined-tpch-refresh-not-included": _mutated_combined(
            "tpch", lambda data: data["phases"]["throughput_test"]["refresh_stream"].pop("start_time")
        ),
        "combined-tpch-no-refresh-evidence": _mutated_combined(
            "tpch", lambda data: data["phases"]["power_test"].pop("refresh_functions")
        ),
        "combined-tpcds-second-throughput-failed": _mutated_combined(
            "tpcds", lambda data: data["phases"]["throughput_test_2"]["stream_results"][0].update(success=False)
        ),
        "combined-tpcds-failed-maintenance-operation": _mutated_combined(
            "tpcds", lambda data: data["phases"]["maintenance_test_2"]["operations"][0].update(status="FAILED")
        ),
        "combined-tpcds-maintenance-phase-failed": _mutated_combined(
            "tpcds", lambda data: data["phases"]["maintenance_test"].update(status="FAILED")
        ),
        "combined-tpcds-second-round-missing": _mutated_combined(
            "tpcds",
            lambda data: (data["phases"].pop("throughput_test_2"), data["phases"].pop("maintenance_test_2")),
        ),
        "combined-phase-with-throughput-score-only": with_tpc_metrics(
            {"throughput_at_size": 3741.0}, test_type="combined"
        ),
        "geomean-benchmark-without-power-score": with_tpc_metrics({}, benchmark_id="ssb"),
        "tpch-without-power-score": with_tpc_metrics({}),
        "power-score-zero": with_tpc_metrics({"power_at_size": 0}),
        "power-score-unparseable-then-qphh": with_tpc_metrics({"power_at_size": "abc", "qphh_at_size": 5.0}),
        "power-score-nan": with_tpc_metrics({"power_at_size": float("nan")}),
        "tpcds-qphds": with_tpc_metrics({"qphds_at_size": 12.0}, benchmark_id="tpcds"),
        "custom-tuning-unverified": with_sections(config={"tuning_mode": "custom"}),
        "custom-tuning-applied": with_sections(
            config={"tuning_mode": "custom"},
            platform={"name": "duckdb", "tuning": {"validation_status": "applied_verified"}},
        ),
        "custom-tuning-noop": with_sections(
            config={"tuning_mode": "custom"}, platform={"name": "duckdb", "tuning": {"validation_status": "noop"}}
        ),
        "custom-tuning-from-execution": with_sections(execution={"tuning_mode": "custom"}),
        "legacy-tuning-mode": with_sections(config={"tuning_mode": "balanced"}),
        "single-valid-query": with_queries([query("Q1")], 2),
        "zero-timings": with_queries([query("Q1", 0.0), query("Q2", 0)], 2),
        "negative-timing": with_queries([query("Q1", -5.0), query("Q2")], 2),
        "no-queries": with_queries([], 2),
        "warmup-only": with_queries([query("Q1", 5.0, "warmup"), query("Q2", 5.0, "warmup")], 2),
        "legacy-unlabelled-runs": with_queries([query("Q1", 5.0, None), query("Q2", 7.0, None)], 2),
        "pseudo-rows-ignored": with_queries(
            [query("Q1"), query("Q2"), query("summary", 0.0, "summary"), query("meta", 0.0, "metadata")], 2
        ),
        "query-id-key": with_queries([{"query_id": "Q1", "ms": 5.0}, {"query_id": "Q2", "ms": 6.0}], 2),
        "execution-time-fallback": with_queries(
            [{"id": "Q1", "execution_time_ms": 5.0}, {"id": "Q2", "execution_time_ms": 6.0}], 2
        ),
        "unparseable-ms": with_queries([query("Q1", "abc"), query("Q2")], 2),
        "null-status": with_queries([query("Q1", status=None), query("Q2")], 2),
        "repeated-samples": with_queries([query(q) for q in ("Q1", "Q2") for _ in range(4)], 8),
        "coverage-below-half": with_queries([query("Q1"), query("Q2")], 22),
        "dataframe-skip-summary": with_queries(
            [query("Q1", dataframe_skip_summary={"executed_total": 2, "skipped_total": 20}), query("Q2")], 2
        ),
        "dataframe-skip-summary-full": with_queries(
            [query("Q1", dataframe_skip_summary={"executed_total": 2, "skipped_total": 0}), query("Q2")], 2
        ),
        "non-dict-query-row": with_queries(["not-a-row", query("Q2")], 2),
        "clean": variant(),
        "failed-count": variant(summary={"queries": {"total": 2, "passed": 1, "failed": 1}, "validation": "passed"}),
        "passed-short": variant(summary={"queries": {"total": 3, "passed": 2}, "validation": "passed"}),
        "partial": variant(summary={"queries": clean_queries, "validation": "partial"}),
        "dict-status": variant(summary={"queries": clean_queries, "validation": {"status": "FAILED"}}),
        "no-validation": variant(summary={"queries": clean_queries}),
        "unvalidated-failure": variant(summary={"queries": {"total": 2, "passed": 1, "failed": 1}}),
        "translation-fallback": variant(
            summary={"queries": clean_queries, "validation": "passed"}, execution={"translation": "fallback"}
        ),
        "translation-fallback-no-validation": variant(
            summary={"queries": clean_queries}, execution={"translation": "failed"}
        ),
        "subscale-recorded-official": with_benchmark(compliance_class="official"),
        "official": with_benchmark(compliance_class="official"),
        "phase-upper": with_benchmark(test_type="POWER"),
        "phase-standard": with_benchmark(test_type="standard"),
        "phase-throughput": with_benchmark(test_type="throughput"),
        "phase-from-power": without_test_type({"power_test": {"status": "COMPLETED"}}),
        "phase-from-throughput": without_test_type({"throughput_test": {"status": "COMPLETED"}}),
        "phase-not-run-power": without_test_type(
            {"power_test": {"status": "NOT_RUN"}, "throughput_test": {"status": "COMPLETED"}}
        ),
        "phase-all-not-run": without_test_type(
            {"power_test": {"status": "NOT_RUN"}, "throughput_test": {"status": "NOT_RUN"}}
        ),
        "phase-empty": without_test_type({"power_test": {}}),
        "phase-none": without_test_type({}),
    }


@pytest.mark.parametrize("name", sorted(_parity_variants()))
def test_validator_agrees_with_the_explorer_on_phase_and_rankability(tmp_path: Path, name: str) -> None:
    validator = _load_validator()
    path = tmp_path / "bundle.json"
    payload = _parity_variants()[name]
    path.write_text(json.dumps(payload), encoding="utf-8")

    explorer_phase, explorer_reason = _explorer_pipeline_view(path)

    assert validator.bundle_phase(payload) == explorer_phase
    validator_reason = validator.exclusion_reason(payload)
    assert validator_reason == explorer_reason
    assert validator.bundle_rankable(payload) is (explorer_reason is None)


@pytest.mark.parametrize("name", sorted(_parity_variants()))
def test_validator_agrees_with_the_explorer_on_the_throughput_stream_count(tmp_path: Path, name: str) -> None:
    validator = _load_validator()
    path = tmp_path / "bundle.json"
    payload = _parity_variants()[name]
    path.write_text(json.dumps(payload), encoding="utf-8")

    entry = BundleTransformer().to_manifest_entry(path)
    validator_streams = validator._stream_count(payload) if validator.bundle_phase(payload) == "throughput" else None

    assert entry.stream_count == validator_streams
    if entry.stream_count is not None:
        assert validator.cohort_phase_suffix(payload) == f"#throughput#{entry.stream_count}streams"


def _load_inventory_generator() -> ModuleType:
    path = REPO_ROOT / "scripts" / "generate_corpus_inventory.py"
    spec = importlib.util.spec_from_file_location("generate_corpus_inventory", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", sorted(_parity_variants()))
def test_inventory_validator_and_explorer_agree_on_the_cohort_phase(tmp_path: Path, name: str) -> None:
    validator = _load_validator()
    inventory = _load_inventory_generator()
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    payload = _parity_variants()[name]
    (bundles / "bundle.json").write_text(json.dumps(payload), encoding="utf-8")

    benchmark_id, scale = validator._cohort_key(payload)
    explorer_phase, _ = _explorer_view(bundles / "bundle.json")
    cohorts = inventory.generate_inventory(bundles)["cohorts"]

    assert list(cohorts) == [f"{benchmark_id}@sf{scale}"]
    assert validator.bundle_phase(payload) == explorer_phase
    assert (scale.split("#")[1] if "#" in scale else "power") == explorer_phase


def test_validator_and_explorer_agree_on_every_committed_bundle() -> None:
    validator = _load_validator()
    bundles = validator.discover_bundles(BUNDLES)
    assert bundles

    disagreements = set()
    for path in bundles:
        payload = json.loads(path.read_text(encoding="utf-8"))
        explorer_phase, explorer_reason = _explorer_pipeline_view(path)
        assert validator.bundle_phase(payload) == explorer_phase, path.name
        if validator.bundle_rankable(payload, path) is not (explorer_reason is None):
            disagreements.add(path.relative_to(BUNDLES).as_posix())

    assert disagreements == set()


def test_every_committed_bundle_declares_a_phase() -> None:
    validator = _load_validator()
    undeclared = [
        path.name
        for path in validator.discover_bundles(BUNDLES)
        if validator.bundle_phase(json.loads(path.read_text(encoding="utf-8"))) == "unknown"
    ]

    assert not undeclared


def test_copied_constants_match_their_explorer_sources() -> None:
    validator = _load_validator()

    assert {
        name for name, config in RANKING_METRIC_BY_FAMILY.items() if config.primary_metric == "power_score"
    } == validator.POWER_SCORE_BENCHMARKS
    assert {
        family
        for (family, phase), config in RANKING_METRIC_BY_FAMILY_PHASE.items()
        if phase == THROUGHPUT_PHASE and config.primary_metric == "throughput_at_size"
    } == validator.THROUGHPUT_SCORE_BENCHMARKS
    assert {phase for _, phase in RANKING_METRIC_BY_FAMILY_PHASE} == {
        validator.THROUGHPUT_PHASE,
        validator.COMBINED_PHASE,
    }
    assert COMBINED_PHASE == validator.COMBINED_PHASE
    assert {
        family: config.primary_metric
        for (family, phase), config in RANKING_METRIC_BY_FAMILY_PHASE.items()
        if phase == COMBINED_PHASE
    } == validator.COMBINED_QPH_METRICS
    assert THROUGHPUT_PHASE == validator.THROUGHPUT_PHASE
    assert set(MODES) == validator.CANONICAL_TUNING_MODES
    assert set(APPLIED_TUNING_STATUSES) == validator.APPLIED_TUNING_STATUSES
    assert validator.KNOWN_LOGICAL_QUERY_COUNTS == explorer_transformer._KNOWN_LOGICAL_QUERY_COUNTS
    assert validator.PASS_STATUSES == explorer_transformer._PASS_STATUSES
    assert validator.EXECUTION_RUN_TYPES == explorer_transformer._ALLOWED_EXECUTION_RUN_TYPES
    assert validator.NON_CLEAN_VALIDATION_STATUSES == NON_CLEAN_VALIDATION_STATUSES
    assert validator.NON_CLEAN_TRANSLATION_STATUSES == NON_CLEAN_TRANSLATION_STATUSES
    assert validator.PHASE_ALIASES == _PHASE_ALIASES


@pytest.mark.parametrize(
    ("name", "expected_reason"),
    [
        ("throughput-timed-out-stream-with-score", "missing_primary_metric"),
        ("throughput-phase-failed-with-score", "missing_primary_metric"),
        ("throughput-stream-unsuccessful-with-score", "missing_primary_metric"),
        ("throughput-stream-success-not-boolean", "stream_count_mismatch"),
        ("throughput-phase-errors-with-score", "missing_primary_metric"),
        ("throughput-outstanding-work-with-score", "missing_primary_metric"),
        ("throughput-empty-stream-results-with-score", "stream_count_mismatch"),
        ("throughput-phase-block-missing-with-score", "missing_primary_metric"),
    ],
)
def test_an_unvalidated_throughput_phase_is_not_ranked_even_with_a_score(
    tmp_path: Path, name: str, expected_reason: str
) -> None:
    validator = _load_validator()
    path = tmp_path / "bundle.json"
    payload = _parity_variants()[name]
    path.write_text(json.dumps(payload), encoding="utf-8")

    explorer_phase, explorer_reason = _explorer_pipeline_view(path)

    assert validator.exclusion_reason(payload) == expected_reason
    assert explorer_reason == expected_reason
    assert explorer_phase == "throughput"
    assert BundleTransformer().to_manifest_entry(path).throughput_at_size is None


def test_a_timed_out_stream_cannot_form_a_throughput_identity(tmp_path: Path) -> None:
    validator = _load_validator()
    for platform in ("DuckDB", "Spark"):
        _write_phase_bundle(
            tmp_path,
            f"{platform}.json",
            platform=platform,
            power="NOT_RUN",
            throughput="COMPLETED",
            test_type="throughput",
        )
    timed_out = json.loads((tmp_path / "Spark.json").read_text(encoding="utf-8"))
    timed_out["platform"]["name"] = "Doris"
    phase = timed_out["phases"]["throughput_test"]
    phase["status"] = "FAILED"
    phase["stream_results"] = phase["stream_results"][:2]
    phase["errors"] = ["Stream 3 timed out"]
    timed_out["summary"]["tpc_metrics"]["throughput_at_size"] = 500.0
    (tmp_path / "Doris.json").write_text(json.dumps(timed_out), encoding="utf-8")

    cohorts = validator.cohort_platforms(validator.discover_bundles(tmp_path))

    assert cohorts[("tpch", "1.0#throughput#3streams")] == {"duckdb", "spark"}
    assert cohorts[("tpch", "1.0#throughput#2streams")] == set()
    assert validator.main(tmp_path) == 1


@pytest.mark.parametrize("benchmark_id", ["tpch", "TPC-H"])
def test_tpc_power_lane_requires_all_query_timings_regardless_of_id_spelling(benchmark_id: str) -> None:
    validator = _load_validator()
    payload = {
        "benchmark": {"id": benchmark_id, "scale_factor": 1.0, "test_type": "power"},
        "platform": {"name": "example"},
        "summary": {"queries": {"total": 2, "passed": 2, "failed": 0}, "validation": "passed"},
        "queries": [
            {"id": str(query), "ms": 20.0, "iter": 1, "run_type": "measurement", "status": "SUCCESS"}
            for query in (1, 2)
        ],
        "phases": {"power_test": {"status": "COMPLETED"}},
    }

    assert validator.admission_reason(payload) == "missing_primary_metric"
    assert validator.bundle_lanes(payload) == ()


def _subscale_bundle(directory: Path, name: str, platform: str, tpc_metrics: dict, **benchmark: object) -> Path:
    payload: dict = {
        "benchmark": {"id": "tpch", "scale_factor": 0.01, "test_type": "power", **benchmark},
        "platform": {"name": platform},
        "run": {"timestamp": "2026-08-01T12:00:00"},
        "export": {"anonymized": True},
        "result_schema_version": "2.3",
        "phases": {"power_test": {"status": "COMPLETED"}},
        "summary": {
            "queries": {"total": 22, "passed": 22, "failed": 0},
            "validation": "passed",
            "tpc_metrics": tpc_metrics,
        },
        "queries": [
            {"id": "1", "ms": 50.0, "iter": 0, "run_type": "warmup", "status": "SUCCESS"},
            *(
                {"id": str(query), "ms": 20.0, "iter": 1, "run_type": "measurement", "status": "SUCCESS"}
                for query in range(1, 23)
            ),
        ],
    }
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("tpc_metrics", "benchmark_fields"),
    [
        ({"power_at_size": 1820.0, "unofficial": True}, {"compliance_class": "unofficial_subscale"}),
        ({"power_at_size": 1820.0}, {}),
        ({"suppressed": True}, {"compliance_class": "unofficial_subscale"}),
        ({"suppressed": True}, {"id": "TPC-H", "compliance_class": "official"}),
    ],
    ids=["recorded-unofficial", "legacy-null-class", "suppressed-marker", "id-variant-recorded-official"],
)
def test_subscale_tpc_bundles_rank_on_power_recomputed_from_timings(
    tmp_path: Path, tpc_metrics: dict, benchmark_fields: dict
) -> None:
    expected_power = 0.01 * 3600 / 0.02
    validator = _load_validator()
    path = _subscale_bundle(tmp_path, "duckdb.json", "DuckDB", tpc_metrics, **benchmark_fields)
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert validator.exclusion_reason(payload) is None
    assert validator._power_score(payload) == pytest.approx(expected_power)
    entry = BundleTransformer().to_manifest_entry(path, result_id="r")
    assert entry.ranking_exclusion_reason is None
    assert entry.corpus_class == "subscale"
    assert entry.corpus_lanes == ["subscale"]
    assert entry.power_score == pytest.approx(expected_power)
    assert entry.power_score_source == "derived_from_timings"


def test_modern_subscale_bundle_without_iteration_numbers_has_no_primary_metric(tmp_path: Path) -> None:
    validator = _load_validator()
    path = _subscale_bundle(
        tmp_path, "duckdb.json", "DuckDB", {"suppressed": True}, compliance_class="unofficial_subscale"
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["result_schema_version"] = "2.4"
    for query in payload["queries"]:
        query.pop("iter")
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert validator.exclusion_reason(payload) == "missing_primary_metric"
    assert BundleTransformer().to_manifest_entry(path, result_id="r").ranking_exclusion_reason == (
        "missing_primary_metric"
    )


def test_a_stamp_at_a_standard_scale_does_not_stop_the_validator_ranking_the_bundle(tmp_path: Path) -> None:
    validator = _load_validator()
    path = _subscale_bundle(
        tmp_path,
        "duckdb.json",
        "DuckDB",
        {"suppressed": True},
        compliance_class="unofficial_nonstandard",
        scale_factor=1.0,
    )
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert validator.exclusion_reason(payload) is None
    assert validator._power_score(payload) == pytest.approx(1.0 * 3600 / 0.02)
    entry = BundleTransformer().to_manifest_entry(path, result_id="r")
    assert entry.ranking_exclusion_reason is None
    assert entry.corpus_class == "power_only"
    assert entry.power_score == pytest.approx(1.0 * 3600 / 0.02)


def test_a_recorded_official_class_below_sf1_is_classed_subscale_by_the_rule(tmp_path: Path) -> None:
    path = _subscale_bundle(tmp_path, "duckdb.json", "DuckDB", {"power_at_size": 1800.0}, compliance_class="official")

    entry = BundleTransformer().to_manifest_entry(path, result_id="r")
    assert entry.corpus_class == "subscale"
    assert entry.compliance_class == "unofficial_subscale"


def test_recorded_subscale_power_that_disagrees_with_timings_is_ignored(tmp_path: Path) -> None:
    validator = _load_validator()
    path = _subscale_bundle(
        tmp_path,
        "duckdb.json",
        "DuckDB",
        {"power_at_size": 1e12, "unofficial": True},
        compliance_class="unofficial_subscale",
    )
    payload = json.loads(path.read_text(encoding="utf-8"))

    expected_power = 0.01 * 3600 / 0.02
    assert validator.exclusion_reason(payload) is None
    entry = BundleTransformer().to_manifest_entry(path, result_id="r")
    assert entry.ranking_exclusion_reason is None
    assert entry.power_score == pytest.approx(expected_power)


def test_partial_final_iteration_is_not_back_filled(tmp_path: Path) -> None:
    validator = _load_validator()
    path = _subscale_bundle(
        tmp_path, "duckdb.json", "DuckDB", {"suppressed": True}, compliance_class="unofficial_subscale"
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["queries"].append({"id": "1", "ms": 20.0, "iter": 2, "run_type": "measurement", "status": "SUCCESS"})
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert validator._power_score(payload) is None
    assert BundleTransformer().to_manifest_entry(path, result_id="r").power_score is None


def _combined_ranking_value(validator: ModuleType, payload: dict) -> float | None:
    return validator._primary_metric_value(payload, validator._display_timings(payload))


@pytest.mark.parametrize(("benchmark_id", "qph"), [("tpch", 250.0), ("tpcds", 410.0)])
def test_combined_cohorts_rank_on_the_composite_qph_not_the_power_score(benchmark_id: str, qph: float) -> None:
    validator = _load_validator()
    payload = combined_bundle(benchmark=benchmark_id, qph=qph)

    assert validator.bundle_phase(payload) == "combined"
    assert validator._power_score(payload) == pytest.approx(1234.5)
    assert _combined_ranking_value(validator, payload) == pytest.approx(qph, abs=1.0)
    assert validator.exclusion_reason(payload) is None


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("combined-tpch-failed-throughput-stream", "combined_throughput_not_clean"),
        ("combined-tpch-throughput-phase-failed", "combined_throughput_not_clean"),
        ("combined-tpch-failed-power-refresh", "combined_refresh_not_clean"),
        ("combined-tpch-failed-refresh-stream", "combined_refresh_not_clean"),
        ("combined-tpch-failed-refresh-pair", "combined_refresh_not_clean"),
        ("combined-tpch-no-refresh-evidence", "combined_refresh_not_clean"),
        ("combined-tpch-refresh-not-included", "missing_primary_metric"),
        ("combined-tpch-without-qph", "missing_primary_metric"),
        ("combined-tpcds-without-qph", "missing_primary_metric"),
        ("combined-tpcds-second-throughput-failed", "combined_throughput_not_clean"),
        ("combined-tpcds-failed-maintenance-operation", "combined_refresh_not_clean"),
        ("combined-tpcds-maintenance-phase-failed", "combined_refresh_not_clean"),
        ("combined-tpcds-second-round-missing", "combined_throughput_not_clean"),
        ("combined-phase-with-power-score-only", "combined_throughput_not_clean"),
    ],
)
def test_combined_bundles_without_clean_throughput_and_refresh_evidence_are_not_ranked(name: str, reason: str) -> None:
    validator = _load_validator()
    payload = _parity_variants()[name]

    assert "combined" not in validator.bundle_lanes(payload)


@pytest.mark.parametrize(
    "name", ["combined-tpch-non-transactional-refresh", "combined-tpcds-non-transactional-maintenance"]
)
def test_non_transactional_refresh_does_not_stop_a_combined_bundle_ranking(name: str) -> None:
    validator = _load_validator()

    assert validator.bundle_rankable(_parity_variants()[name]) is True


def test_power_cohorts_keep_ranking_on_the_power_score() -> None:
    validator = _load_validator()
    payload = scored_minimal_bundle()
    payload["summary"]["tpc_metrics"]["qphh_at_size"] = 5.0

    assert validator.bundle_phase(payload) == "power"
    assert _combined_ranking_value(validator, payload) == pytest.approx(1234.56)
    assert validator.cohort_phase_suffix(payload) == ""


def test_combined_cohort_keys_stay_separate_from_the_power_cohort() -> None:
    validator = _load_validator()

    assert validator.cohort_phase_suffix(combined_bundle()) == "#combined"
    assert validator.cohort_phase_suffix(combined_bundle(benchmark="tpcds")) == "#combined"


def _phase_bundle(*, throughput: bool, refresh: bool) -> dict:
    payload = combined_bundle()
    payload["phases"]["power_test"] = {
        "status": "COMPLETED",
        "query_count": 22,
        **(
            {
                "refresh_first_set": 5,
                "refresh_functions": [
                    {"function": name, "update_set": 5, "duration_ms": 15, "status": "SUCCESS"}
                    for name in ("RF1", "RF2")
                ],
            }
            if refresh
            else {}
        ),
    }
    if not throughput:
        payload["phases"]["throughput_test"] = {"status": "NOT_RUN"}
        payload["queries"] = [query for query in payload["queries"] if query.get("test_type") != "throughput"]
    elif not refresh:
        payload["phases"]["throughput_test"].pop("refresh_stream", None)
    payload["benchmark"].pop("test_type", None)
    return payload


def test_a_partial_power_and_throughput_bundle_ranks_in_both_cohorts(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = _phase_bundle(throughput=True, refresh=False)
    path = tmp_path / "partial.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert validator.bundle_lanes(payload, path) == ("power_only", "throughput")
    cohorts = validator.cohort_platforms([path])
    assert sorted(cohorts) == [("tpch", "1.0"), ("tpch", "1.0#throughput#2streams")]
    assert all(len(identities) == 1 for identities in cohorts.values())


def test_a_power_and_refresh_bundle_without_throughput_ranks_power_only(tmp_path: Path) -> None:
    validator = _load_validator()
    payload = _phase_bundle(throughput=False, refresh=True)
    path = tmp_path / "refresh.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert validator.bundle_lanes(payload, path) == ("power_only",)
    cohorts = validator.cohort_platforms([path])
    assert {key: len(identities) for key, identities in cohorts.items()} == {("tpch", "1.0"): 1}


def test_a_combined_lane_run_with_unclean_evidence_is_not_ranked_in_the_combined_cohort(tmp_path: Path) -> None:
    validator = _load_validator()
    for name, payload in _parity_variants().items():
        if not name.startswith("combined"):
            continue
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        lanes = validator.rule_outcome(payload, path).lanes
        defects = validator._combined_evidence_defects(payload)
        if "combined" in lanes and defects:
            assert validator.lane_reasons(payload, path)["combined"] == defects[0], name
            assert "combined" not in validator.bundle_lanes(payload, path), name


@pytest.mark.parametrize("mutation", ["stream-failed", "errors", "outstanding-work"])
@pytest.mark.parametrize("suite", ["tpch", "tpcds"])
def test_unclean_throughput_evidence_keeps_a_full_spec_run_out_of_the_combined_lane(
    tmp_path: Path, suite: str, mutation: str
) -> None:
    validator = _load_validator()
    payload = combined_bundle(benchmark=suite)
    block = payload["phases"]["throughput_test"]
    if mutation == "stream-failed":
        block["stream_results"][-1]["success"] = False
    elif mutation == "errors":
        block["errors"] = ["stream 1 died"]
    else:
        block["outstanding_work"] = {"stream_ids": [1], "cleanup_state": "unknown"}
    path = tmp_path / "unclean.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert "combined" not in validator.bundle_lanes(payload, path)
    assert validator._combined_score(payload) is None


def test_the_depth_gate_counts_the_rankings_the_rule_assigns() -> None:
    validator = _load_validator()
    cohorts = validator.cohort_platforms(validator.discover_bundles(BUNDLES))

    assert len(cohorts[("tpch", "1.0")]) == 4
    assert ("tpch", "1.0") not in validator.shallow_cohorts(cohorts)


def test_formatless_native_runs_do_not_supply_historical_corpus_depth(tmp_path: Path) -> None:
    validator = _load_validator()
    for engine, fmt in (("DuckDB", "tbl"), ("DataFusion", "tbl"), ("PostgreSQL", None)):
        benchmark = {
            "id": "tpch",
            "scale_factor": 1.0,
            "test_type": "power",
            "data_generator_backend": "benchbox-datagen",
            "data_generation_hash": "b" * 64,
        }
        if fmt is not None:
            benchmark["data_generation_format"] = fmt
        _rankable_bundle(tmp_path, f"{engine}.json", engine, benchmark=benchmark)
    unknown = json.loads((tmp_path / "PostgreSQL.json").read_text(encoding="utf-8"))
    assert validator.exclusion_reason(unknown) == "data_generation_format_unrecorded"
    assert validator.cohort_platforms(validator.discover_bundles(tmp_path)) == {
        ("tpch", "1.0"): {"duckdb", "datafusion"},
    }
