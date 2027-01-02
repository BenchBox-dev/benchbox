#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

CHECKOUT_ROOT = Path(__file__).resolve().parents[1]
if str(CHECKOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(CHECKOUT_ROOT))

from benchbox.core.benchmark_registry import get_benchmark_support_status, get_scale_factor_rule, list_benchmark_ids
from benchbox.core.expected_results import has_row_count_reference
from benchbox.core.expected_results.row_count_references import REFERENCE_BENCHMARKS, reference_scales
from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.results.tpcdi_audit import TPCDI_AUDIT_ROLE_EXPORT, TPCDI_AUDIT_ROLE_SUT
from benchbox.core.schemas import MIN_THROUGHPUT_STREAMS
from benchbox.core.tpc_spec import min_streams_for_scale
from benchbox.core.tpcdi.appendix import load_appendix_sql, receipt_sha256
from benchbox.core.tpcdi.audit import audit_inventory, audit_statements
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME, admitted_keys, tpcdi_profiles
from benchbox.core.tpcdi.reference_counts import DOWNSAMPLE_REFERENCES, NATIVE_SOURCE_DATA_SHA256, REFERENCE_SOURCES
from benchbox.core.tpcdi.result_block import _etl_evidence, _ETLInputs
from benchbox.core.tpcdi.sources.downsample import DOWNSAMPLER_VERSION, SOURCE_SCALE, TARGET_SCALES
from benchbox.core.tpcdi.sources.recount import CLAUSES, DATA_SET
from benchbox.core.tpcdi.sources.staging import NATIVE_DOWNSAMPLED_PROVIDER, NATIVE_PROVIDER
from benchbox.core.tpcdi.visibility import ALLOWED_LATENESS_SECONDS, VISIBILITY_INTERVAL_SECONDS

DATA_PATH = CHECKOUT_ROOT / "benchbox" / "core" / "results" / "corpus_rule_data.json"
REGENERATE_COMMAND = "uv run -- python scripts/generate_corpus_rule_data.py --write"
SCHEMA_VERSION = 1
HISTORICAL_TPCDI_PROVIDER = "digen"
HISTORICAL_TPCDI_TOOLS_SHA256 = "d9c10de5dafa781ddd4df72453f50af2f0c9c7ccfa0cbae99ed0be70a2ede22b"
HISTORICAL_TPCDI_TOOLS_DIGEN_VERSION = "1.1.0"
HISTORICAL_TPCDI_TOOLS_PDGF_VERSION = "PDGF v2.5_#1343_b4177"
TPC_BENCHMARKS = ("tpch", "tpcds")
TPC_DERIVED_BENCHMARKS = {"datavault": "tpch", "tpch_skew": "tpch", "tpchavoc": "tpch", "tpcds_obt": "tpcds"}


PER_PLATFORM_ETL_KEYS = ("platform", "strategies", "sql_sha256")


def _history(history: Any, platform: str) -> list[Any]:
    earlier = history.get(platform) if isinstance(history, dict) else None
    return list(earlier) if isinstance(earlier, list) else []


def _accepted(history: Any, platform: str, current: Any) -> list[Any]:
    accepted = _history(history, platform)
    return accepted if current in accepted else [*accepted, current]


def _audit_receipts(history: Any) -> dict[str, list[Any]]:
    digests = {}
    receipts = {}
    for key in admitted_keys():
        profile = tpcdi_profiles()[key]
        render = (
            profile.dialect,
            profile.appendix_modifications,
            profile.reporting_modifications,
            profile.visibility_modifications,
            repr(profile.validation_rewrites),
            profile.split_audit,
        )
        if render not in digests:
            digests[render] = receipt_sha256(audit_statements(profile), profile)
        name = tpcdi_evidence_key(*key)
        current = {"sql_sha256": digests[render], "modifications": list(profile.approved_modifications)}
        receipts[name] = _accepted(history, name, current)
    return receipts


def _previous(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _shipped_etl_evidence(previous: dict[str, Any], accept: bool) -> dict[str, object]:
    history, labels = previous.get("accepted_sql_sha256"), previous.get("accepted_strategies")
    modes = {tpcdi_evidence_key(*key): key[1] for key in admitted_keys()}
    inputs = _ETLInputs()
    evidence = {tpcdi_evidence_key(*key): _etl_evidence(tpcdi_profiles()[key], inputs) for key in admitted_keys()}
    first = next(iter(evidence.values()))
    shared = {key: value for key, value in first.items() if key not in PER_PLATFORM_ETL_KEYS}
    for platform, row in evidence.items():
        assert {key: value for key, value in row.items() if key not in PER_PLATFORM_ETL_KEYS} == shared, platform
    return {
        **shared,
        "accepted_sql_sha256": {
            platform: _accepted(history, platform, row["sql_sha256"])
            if accept or modes[platform] != EXECUTION_DATAFRAME
            else _history(history, platform)
            for platform, row in evidence.items()
        },
        "accepted_strategies": {
            platform: _accepted(labels, platform, row["strategies"]) for platform, row in evidence.items()
        },
        "minimum_native_scan_percent": {
            tpcdi_evidence_key(*key): percent
            for key in admitted_keys()
            if (percent := tpcdi_profiles()[key].minimum_native_scan_percent) is not None
        },
        "statement_share_required": {
            tpcdi_evidence_key(*key): True for key in admitted_keys() if tpcdi_profiles()[key].requires_statement_share
        },
    }


def _scale_key(scale: float) -> str:
    return repr(float(scale))


def row_count_reference_scales() -> dict[str, list[float]]:
    candidates = {benchmark: set(reference_scales(benchmark)) for benchmark in REFERENCE_BENCHMARKS}
    candidates["tpch"].add(1.0)
    return {
        benchmark: sorted(scale for scale in scales if has_row_count_reference(benchmark, scale))
        for benchmark, scales in sorted(candidates.items())
    }


def build_data(previous_path: Path = DATA_PATH, *, accept: bool = False) -> dict[str, Any]:
    previous = _previous(previous_path)
    previous_audit = previous.get("tpcdi_audit", {})
    scales: dict[str, dict[str, Any]] = {}
    for benchmark_id in sorted(list_benchmark_ids()):
        rule = get_scale_factor_rule(benchmark_id)
        scales[benchmark_id] = {"minimum": rule.minimum, "standard": sorted(rule.standard)}
        if rule.test:
            scales[benchmark_id]["test"] = sorted(rule.test)
    stream_minimum: dict[str, dict[str, int]] = {}
    for benchmark_id in TPC_BENCHMARKS:
        minima: dict[str, int] = {}
        for scale in scales[benchmark_id]["standard"]:
            if scale < 1.0:
                continue
            minimum = min_streams_for_scale(benchmark_id, scale)
            if minimum is not None:
                minima[_scale_key(scale)] = minimum
        stream_minimum[benchmark_id] = minima
    audit_appendix = load_appendix_sql("audit")
    return {
        "schema_version": SCHEMA_VERSION,
        "min_throughput_streams": MIN_THROUGHPUT_STREAMS,
        "row_count_reference_scales": row_count_reference_scales(),
        "scales": scales,
        "stream_minimum": stream_minimum,
        "support_status": {
            benchmark_id: get_benchmark_support_status(benchmark_id) for benchmark_id in sorted(list_benchmark_ids())
        },
        "tpc_benchmarks": list(TPC_BENCHMARKS),
        "tpc_derived_benchmarks": dict(sorted(TPC_DERIVED_BENCHMARKS.items())),
        "tpcdi_answer_key": {
            "data_set": DATA_SET,
            "clauses": {str(batch): clauses for batch, clauses in CLAUSES.items()},
        },
        "tpcdi_audit": {
            "accepted_audit_receipts": _audit_receipts(previous_audit.get("accepted_audit_receipts")),
            "approved_modifications": {
                tpcdi_evidence_key(*key): list(tpcdi_profiles()[key].approved_modifications) for key in admitted_keys()
            },
            "roles_by_mode": {"sql": TPCDI_AUDIT_ROLE_SUT, "dataframe": TPCDI_AUDIT_ROLE_EXPORT},
            "sql_sha256": audit_appendix.stored_sha256,
            "substitutions": [asdict(step) for step in audit_appendix.pre_steps],
            "tests": audit_inventory(),
        },
        "tpcdi_etl": _shipped_etl_evidence(previous.get("tpcdi_etl", {}), accept),
        "tpcdi_source": {
            "providers": [HISTORICAL_TPCDI_PROVIDER, NATIVE_PROVIDER, NATIVE_DOWNSAMPLED_PROVIDER],
            "downsample": {
                "provider": NATIVE_DOWNSAMPLED_PROVIDER,
                "source_provider": NATIVE_PROVIDER,
                "source_scale_factor": SOURCE_SCALE,
                "downsampler_versions": [DOWNSAMPLER_VERSION],
                "target_scales": list(TARGET_SCALES),
                "references": {
                    sampler: {_scale_key(scale): reference for scale, reference in sorted(scales.items())}
                    for sampler, scales in sorted(DOWNSAMPLE_REFERENCES.items())
                },
                "source_data_sha256": NATIVE_SOURCE_DATA_SHA256[SOURCE_SCALE],
            },
            "references": {
                provider: {_scale_key(scale): reference for scale, reference in sorted(references.items())}
                for provider, references in sorted(REFERENCE_SOURCES.items())
            },
            "tools": {
                "provider": HISTORICAL_TPCDI_PROVIDER,
                "digen_version": HISTORICAL_TPCDI_TOOLS_DIGEN_VERSION,
                "pdgf_version": HISTORICAL_TPCDI_TOOLS_PDGF_VERSION,
                "sha256": HISTORICAL_TPCDI_TOOLS_SHA256,
            },
        },
        "tpcdi_visibility": {
            "allowed_lateness_seconds": ALLOWED_LATENESS_SECONDS,
            "interval_seconds": VISIBILITY_INTERVAL_SECONDS,
        },
    }


def render(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def drift(path: Path = DATA_PATH) -> str | None:
    if not path.exists():
        return f"{path} does not exist. Run: {REGENERATE_COMMAND}"
    expected = render(build_data(path))
    if path.read_text(encoding="utf-8") != expected:
        return f"{path} differs from the scale registry, tpc_spec.py or TPC-DI provenance inputs. Run: {REGENERATE_COMMAND}"
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate or check the stdlib-only data file the corpus outcome rule reads."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Fail if the data file differs from its sources.")
    mode.add_argument("--write", action="store_true", help="Write the regenerated data file.")
    mode.add_argument(
        "--accept",
        action="store_true",
        help="Write the data file and accept the current TPC-DI DataFrame ETL digests.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.write or args.accept:
        DATA_PATH.write_text(render(build_data(accept=args.accept)), encoding="utf-8")
        print(f"Wrote {DATA_PATH}")
        return 0
    problem = drift(DATA_PATH)
    if problem:
        print(f"FAIL: {problem}", file=sys.stderr)
        return 1
    print(f"OK: {DATA_PATH.name} matches the scale registry, tpc_spec.py and TPC-DI provenance inputs")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
