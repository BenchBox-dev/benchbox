#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_version_matrix import _git
from scripts.version_matrix_specs import POLARS_STUDIES, MatrixSpec

CLI_DESCRIPTION = (
    "Assemble the qualification file for a Polars version-matrix study from cross-surface gate exit "
    "statuses and DuckDB SQL power-run result files, at the commit of this clean checkout."
)
PROBE_METHOD = (
    "Cross-surface value gate (benchbox.core.equivalence.cross_surface) per benchmark, Polars version and "
    "execution engine, at each gate's own scale factor, with the expression backend only except ClickBench, "
    "which uses the gate's default backends. A row is clean when the gate exits 0."
)
REFERENCE_PLATFORM = "duckdb"
TPCDS_DIVERGENT_QUERY = "41"
TPCDS_DIVERGENT_OBSERVED_ROWS = 10

GateKey = tuple[str, str, str]


def read_gate_statuses(path: Path) -> dict[GateKey, int]:
    statuses: dict[GateKey, int] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != 4 or not fields[3].lstrip("-").isdigit():
            raise ValueError(f"{path}:{number}: expected benchmark, version, setup and exit status separated by tabs")
        key = (fields[0], fields[1], fields[2])
        if key in statuses:
            raise ValueError(f"{path}:{number}: duplicate gate status for {'/'.join(key)}")
        statuses[key] = int(fields[3])
    return statuses


def eligibility(spec: MatrixSpec, statuses: dict[GateKey, int]) -> list[dict[str, Any]]:
    cells = {(cell.benchmark, cell.version, cell.setup) for cell in spec.cells()}
    missing = sorted(cells - set(statuses))
    unexpected = sorted(set(statuses) - cells)
    if missing:
        raise ValueError(f"no gate status for: {', '.join('/'.join(key) for key in missing)}")
    if unexpected:
        raise ValueError(f"gate status for cells outside the spec: {', '.join('/'.join(key) for key in unexpected)}")
    return [
        {
            "benchmark": benchmark,
            "clean": statuses[(benchmark, version, setup)] == 0,
            "setup": setup,
            "version": version,
        }
        for benchmark, version, setup in sorted(cells)
    ]


def reference_row_counts(payload: dict[str, Any], path: Path, scale: float) -> tuple[str, dict[str, int]]:
    benchmark = payload.get("benchmark") if isinstance(payload.get("benchmark"), dict) else {}
    platform = payload.get("platform") if isinstance(payload.get("platform"), dict) else {}
    benchmark_id = benchmark.get("id")
    if not isinstance(benchmark_id, str):
        raise ValueError(f"{path} does not name its benchmark")
    if str(platform.get("name", "")).lower() != REFERENCE_PLATFORM:
        raise ValueError(f"{path} is a {platform.get('name')} result, not a {REFERENCE_PLATFORM} result")
    if benchmark.get("scale_factor") != scale:
        raise ValueError(f"{path} ran at scale factor {benchmark.get('scale_factor')}, expected {scale}")
    measured = [
        query
        for query in payload.get("queries", ())
        if isinstance(query, dict) and query.get("run_type") == "measurement"
    ]
    if not measured:
        raise ValueError(f"{path} has no measured queries")
    stream = min(int(query["stream"]) for query in measured)
    counts: dict[str, int] = {}
    for query in measured:
        if int(query["stream"]) != stream:
            continue
        key = f"{stream}:{query['id']}"
        if str(query.get("status", "")).upper() not in {"SUCCESS", "PASS", "PASSED"}:
            raise ValueError(f"{path}: query {key} did not succeed")
        if not isinstance(query.get("rows"), int):
            raise ValueError(f"{path}: query {key} has no row count")
        if counts.setdefault(key, query["rows"]) != query["rows"]:
            raise ValueError(f"{path}: query {key} returned different row counts across iterations")
    return benchmark_id, dict(sorted(counts.items()))


def reference_section(spec: MatrixSpec, result_paths: list[Path]) -> dict[str, dict[str, int]]:
    row_counts: dict[str, dict[str, int]] = {}
    for path in result_paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        named = payload.get("benchmark", {}).get("id")
        if named not in spec.benchmark_ids:
            raise ValueError(f"{path} is a {named} result, which is not in the {spec.key} spec")
        benchmark_id, counts = reference_row_counts(payload, path, spec.scales[named])
        if benchmark_id in row_counts:
            raise ValueError(f"more than one result file for {benchmark_id}")
        row_counts[benchmark_id] = counts
    absent = sorted(set(spec.benchmark_ids) - set(row_counts))
    if absent:
        raise ValueError(f"no DuckDB result file for: {', '.join(absent)}")
    for benchmark_id, expected in spec.query_counts.items():
        if len(row_counts[benchmark_id]) != expected:
            raise ValueError(
                f"{benchmark_id} has {len(row_counts[benchmark_id])} reference queries, expected {expected}"
            )
    return dict(sorted(row_counts.items()))


def known_divergences(row_counts: dict[str, dict[str, int]]) -> dict[str, dict[str, dict[str, int]]]:
    divergences: dict[str, dict[str, dict[str, int]]] = {}
    for key, rows in row_counts.get("tpcds", {}).items():
        if key.split(":", 1)[1] == TPCDS_DIVERGENT_QUERY and rows != TPCDS_DIVERGENT_OBSERVED_ROWS:
            divergences["tpcds"] = {key: {"observed": TPCDS_DIVERGENT_OBSERVED_ROWS, "reference": rows}}
    return divergences


def checkout_commit(repo_root: Path) -> str:
    if _git(repo_root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("the checkout has uncommitted changes")
    return _git(repo_root, "rev-parse", "HEAD")


def assemble(
    spec: MatrixSpec, statuses: dict[GateKey, int], result_paths: list[Path], *, repo_root: Path
) -> dict[str, Any]:
    commit = checkout_commit(repo_root)
    scales = set(spec.scales.values())
    if len(scales) != 1:
        raise ValueError("the spec mixes scale factors")
    row_counts = reference_section(spec, result_paths)
    return {
        "schema_version": "1",
        "scale_factor": int(scales.pop()),
        "probe": {"benchbox_commit": commit, "method": PROBE_METHOD},
        "eligibility": eligibility(spec, statuses),
        "reference": {"engine": "duckdb-sql", "row_counts": row_counts},
        "known_divergences": known_divergences(row_counts),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--study", choices=sorted(POLARS_STUDIES), default="polars-22", help="Study spec to qualify")
    parser.add_argument(
        "--gate-statuses",
        type=Path,
        required=True,
        help="Tab-separated lines of benchmark, Polars version, setup and gate exit status",
    )
    parser.add_argument(
        "--duckdb-result",
        type=Path,
        action="append",
        required=True,
        help="DuckDB SQL power-run result file; repeat once per benchmark",
    )
    parser.add_argument("--output", type=Path, required=True, help="Qualification file to write")
    args = parser.parse_args(argv)
    try:
        qualification = assemble(
            POLARS_STUDIES[args.study],
            read_gate_statuses(args.gate_statuses),
            args.duckdb_result,
            repo_root=REPO_ROOT,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(qualification, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    unclean = sum(1 for row in qualification["eligibility"] if not row["clean"])
    print(f"Wrote {args.output}: {len(qualification['eligibility'])} gate rows, {unclean} not clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
