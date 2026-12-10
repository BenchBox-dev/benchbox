#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import duckdb

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit import FINAL_BATCH, AuditOutcome, evaluate_audit
from benchbox.core.tpcdi.audit_modifications import AUDIT_MODIFICATIONS
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for

ORIGINAL = "original"
SOURCE_PLATFORM = "duckdb"


@dataclass(frozen=True)
class Variant:
    label: str
    modifications: tuple[str, ...]


@dataclass(frozen=True)
class VariantRun:
    variant: Variant
    sql_sha256: str
    outcome: AuditOutcome

    @property
    def tests(self) -> dict[tuple[str, int | None], tuple[str, bool]]:
        return {(row.test, row.batch): (row.result, row.evaluable) for row in self.outcome.results}


def variants(profile_names: Sequence[str]) -> list[Variant]:
    chosen = [Variant(ORIGINAL, ())]
    chosen.extend(Variant(name, (name,)) for name in sorted(AUDIT_MODIFICATIONS))
    for name in profile_names:
        profile = profile_for(name)
        if profile is None:
            raise SystemExit(f"No TPC-DI profile for {name}")
        if profile.appendix_modifications:
            chosen.append(Variant(f"profile:{name}", tuple(profile.appendix_modifications)))
    return chosen


def run_variant(connection: duckdb.DuckDBPyConnection, variant: Variant, latest_batch: int) -> VariantRun:
    profile = replace(profile_for(SOURCE_PLATFORM), appendix_modifications=variant.modifications)
    runtime = TPCDIRuntime(profile, TPCDIHooks())
    sql = load_appendix_sql("audit", profile=profile).sql
    outcome = evaluate_audit(connection, runtime, latest_batch)
    return VariantRun(variant, hashlib.sha256(sql.encode()).hexdigest(), outcome)


def compare(baseline: VariantRun, other: VariantRun) -> list[str]:
    left, right = baseline.tests, other.tests
    differences = [f"missing from {other.variant.label}: {key}" for key in sorted(set(left) - set(right), key=str)]
    differences += [f"extra in {other.variant.label}: {key}" for key in sorted(set(right) - set(left), key=str)]
    differences += [
        f"{key}: {left[key]} != {right[key]}"
        for key in sorted(set(left) & set(right), key=str)
        if left[key] != right[key]
    ]
    return differences


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the original TPC-DI audit with each approved modification")
    parser.add_argument("database", type=Path, help="Audited DuckDB warehouse")
    parser.add_argument("--latest-batch", type=int, default=FINAL_BATCH)
    parser.add_argument(
        "--profile", action="append", help="Platform profile whose modification set is also run (default: datafusion)"
    )
    args = parser.parse_args(argv)
    profiles = args.profile or ["datafusion"]

    connection = duckdb.connect(str(args.database), read_only=True)
    try:
        runs = [run_variant(connection, variant, args.latest_batch) for variant in variants(profiles)]
    finally:
        connection.close()

    baseline = runs[0]
    evaluable = [key for key, (_, is_evaluable) in baseline.tests.items() if is_evaluable]
    failing = [key for key in evaluable if baseline.tests[key][0] != "OK"]
    print(f"database={args.database} latest_batch={args.latest_batch}")
    print(f"original: {len(baseline.tests)} rows, {len(evaluable)} evaluable, {len(failing)} not OK")
    unequal = 0
    for run in runs[1:]:
        differences = compare(baseline, run)
        changed = run.sql_sha256 != baseline.sql_sha256
        status = "EQUAL" if not differences else "DIFFERENT"
        print(f"{run.variant.label}: {status} sql_changed={changed} modifications={list(run.variant.modifications)}")
        for line in differences:
            print(f"  {line}")
        unequal += bool(differences)
    return 1 if unequal or failing else 0


if __name__ == "__main__":
    sys.exit(main())
