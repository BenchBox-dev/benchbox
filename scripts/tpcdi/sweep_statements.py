#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import re
import sys
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi import audit, phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl import historical, incremental, staging
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.utils.clock import mono_time

SPEC = importlib.util.spec_from_file_location(
    "reader_tests", Path(__file__).parents[2] / "tests/integration/core/test_tpcdi_concurrent_reader_visibility.py"
)
CREATED = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w\"`.]+)",
    re.IGNORECASE,
)
AUDIT_TEST = re.compile(r"SELECT\s+'([^']+)'")
BATCHES = (2, 3)
AUDIT_STATEMENTS = [lambda profile: audit.audit_statements(replace(profile, split_audit=True))]
ENGINES: dict[str, Any] = {}
PROFILES: dict[str, str] = {}


class Empty:
    def fetchone(self) -> tuple[int, ...]:
        return (0, 0, 0, 0, 0, 0, 0, 0)

    def fetchall(self) -> list[Any]:
        return []


class Sweep:
    def __init__(self) -> None:
        self.unit = "setup"
        self.failures: list[dict[str, str]] = []
        self.units: list[str] = []
        self.schemas: dict[str, list[tuple[str, str]]] = {}

    def enter(self, unit: str) -> None:
        self.unit = unit
        if unit not in self.units:
            self.units.append(unit)

    def record(self, sql: str, error: BaseException) -> None:
        failure = {"unit": self.unit, "sql": sql, "error": f"{type(error).__name__}: {error}"}
        self.failures.append(failure)
        print(f"FAIL [{self.unit}] {' '.join(failure['error'].split())[:300]}", flush=True)

    def attempt(self, call, default: Any = None, sql: str = "") -> Any:
        try:
            return call()
        except Exception as error:
            self.record(sql, error)
            return default


def run_pipeline(sweep: Sweep, hooks: Any, connection: Any, runtime: TPCDIRuntime, source: Path) -> None:
    writer = hooks.writer_session(connection)
    sweep.enter("initialization")
    sweep.attempt(lambda: phases.run_initialization(connection, runtime=runtime))
    for batch in (1, *BATCHES):
        steps = staging.INGEST_STEPS if batch == 1 else incremental.INCREMENTAL_INGEST_STEPS
        sweep.enter("xml_reader")
        sweep.attempt(
            lambda steps=steps: staging.prepare_xml_reader(
                writer, allow_third_party_extensions=True, runtime=runtime, steps=steps
            )
        )
        for step in steps:
            parameters = staging.step_parameters(source, step, batch)
            sweep.enter(f"batch{batch}:ingest:{step.name}")
            sweep.attempt(
                lambda step=step, parameters=parameters: staging.run_step(
                    writer, step, runtime, parameters, table_exists=step.loads_into_existing_table
                )
            )
        transforms = historical.HISTORICAL_STEPS if batch == 1 else incremental.INCREMENTAL_STEPS
        for step in transforms:
            parameters = {} if batch == 1 else {"batch_id": batch}
            sweep.enter(f"batch{batch}:transform:{step.name}")
            sweep.attempt(
                lambda step=step, parameters=parameters: staging.run_step(
                    writer, step, runtime, parameters, table_exists=True
                )
            )
        sweep.enter(f"batch{batch}:completion")
        name = phases.HISTORICAL_PHASE if batch == 1 else phases.INCREMENTAL_PHASES[batch]
        sweep.attempt(lambda name=name, batch=batch: phases.complete_phase(writer, name, batch, runtime, ()))
    sweep.enter("audit:load")
    sweep.attempt(lambda: audit.load_audit_table(writer, source, runtime))
    sweep.enter("audit:statements")
    statements = sweep.attempt(lambda: AUDIT_STATEMENTS[0](runtime.profile), [])
    for statement in statements:
        named = AUDIT_TEST.search(statement)
        sweep.enter(f"audit:{named[1] if named else 'unnamed'}")
        hooks.execute(writer, statement)


def capture_schemas(sweep: Sweep, hooks: Any) -> None:
    execute = hooks.execute

    def recorded(connection: Any, sql: str, parameters: Any = None) -> Any:
        result = execute(connection, sql, parameters)
        created = CREATED.match(sql)
        if created:
            name = created[1].strip('"`')
            columns = execute(connection, f"DESCRIBE {name}").fetchall()
            sweep.schemas[name.lower()] = [(row[0], str(row[1])) for row in columns]
        return result

    hooks.execute = recorded


def keep_going(sweep: Sweep, hooks: Any, type_map: dict[str, str]) -> None:
    execute = hooks.execute
    load_files = hooks.load_files
    load_arrow = hooks.load_arrow

    def engine_type(sql_type: str) -> str:
        upper = sql_type.upper().replace("HUGEINT", "BIGINT")
        return type_map.get(upper, upper)

    def rebuild(connection: Any, name: str, columns: list[tuple[str, str]]) -> None:
        definition = ", ".join(f"{column} {engine_type(sql_type)}" for column, sql_type in columns)
        definition = f"({definition}){getattr(hooks, 'table_using', '')}"
        for statement in (f"DROP TABLE IF EXISTS {name}", f"CREATE TABLE {name} {definition}"):
            try:
                execute(connection, statement)
            except Exception as error:
                print(f"STAND-IN FAILED {name}: {' '.join(str(error).split())[:200]}", flush=True)

    def executed(connection: Any, sql: str, parameters: Any = None) -> Any:
        try:
            return execute(connection, sql, parameters)
        except Exception as error:
            sweep.record(sql, error)
            if "same row multiple times" in str(error):
                for table in ("Prospect", "customer_flags"):
                    key = "AgencyID" if table == "Prospect" else "agencyid"
                    counts = f"SELECT count(*), count(DISTINCT {key}), count({key}) FROM {table}"
                    print("DUPLICATES", table, execute(connection, counts).fetchall(), flush=True)
            try:
                execute(connection, "ROLLBACK")
            except Exception:
                pass
            created = CREATED.match(sql)
            if created:
                name = created[1].strip('"`')
                if name.lower() in sweep.schemas:
                    rebuild(connection, name, sweep.schemas[name.lower()])
            return Empty()

    def loaded(connection: Any, relation: str, spec: Any, paths: Any) -> None:
        try:
            load_files(connection, relation, spec, paths)
        except Exception as error:
            sweep.record(f"load_files {relation} {list(paths)[:1]}", error)
            filename = [("filename", "VARCHAR")] if spec.filename else []
            rebuild(connection, relation, [*((name.lower(), kind) for name, kind in spec.columns), *filename])

    def loaded_arrow(connection: Any, relation: str, table: Any) -> None:
        try:
            load_arrow(connection, relation, table)
        except Exception as error:
            sweep.record(f"load_arrow {relation}", error)
            rebuild(connection, relation, [(name, "VARCHAR") for name in table.column_names])

    hooks.execute = executed
    hooks.load_files = loaded
    hooks.load_arrow = loaded_arrow


def main(platform: str, report: str) -> int:
    tests = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = tests
    SPEC.loader.exec_module(tests)
    with tempfile.TemporaryDirectory() as scratch:
        source = TPCDIBenchmark(scale_factor=0.01, output_dir=Path(scratch) / "data").generate_source_data().output_dir

        reference = Sweep()
        duck_hooks, duck = tests.duckdb_engine(Path(scratch))
        capture_schemas(reference, duck_hooks)
        run_pipeline(reference, duck_hooks, duck, TPCDIRuntime(profile_for("duckdb"), duck_hooks), source)
        assert not reference.failures, reference.failures[:3]

        sweep = Sweep()
        sweep.schemas = reference.schemas
        hooks, connection = (ENGINES.get(platform) or getattr(tests, f"{platform}_engine"))()
        profile = profile_for(PROFILES.get(platform, platform))
        hooks.prepare_session(connection)
        keep_going(sweep, hooks, {"VARCHAR": getattr(hooks, "text_type", "TEXT"), **profile.type_map})
        run_pipeline(sweep, hooks, connection, TPCDIRuntime(profile, hooks), source)

    failed = {failure["unit"] for failure in sweep.failures}
    summary = {"platform": platform, "started": datetime.now().isoformat(), "seconds": mono_time()}
    summary |= {"units": sweep.units, "failed_units": sorted(failed), "failures": sweep.failures}
    Path(report).write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(f"units {len(sweep.units)}, failed {len(failed)}, failing statements {len(sweep.failures)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
