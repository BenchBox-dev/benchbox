from __future__ import annotations

import sys
import tempfile
import traceback
from collections import Counter
from pathlib import Path

import pyarrow as pa

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.dataframe.common import Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.utils.clock import elapsed_seconds, mono_time
from tests.integration.core.test_tpcdi_dataframe_family_scale import BATCHES, adapter_context, canonical, ordered


def report(batch: int, name: str, actual: pa.Table, expected: pa.Table) -> bool:
    if actual.schema.equals(expected.schema) and ordered(actual).equals(ordered(expected)):
        return True
    print(f"MISMATCH batch={batch} table={name} rows={actual.num_rows} expected={expected.num_rows}")
    if not actual.schema.equals(expected.schema):
        print("  schema", actual.schema, "expected", expected.schema, sep="\n")
    for column in expected.column_names:
        if column not in actual.column_names:
            print(f"  missing column {column}")
            continue
        left = sorted(map(repr, actual[column].to_pylist()))
        right = sorted(map(repr, expected[column].to_pylist()))
        if left != right:
            extra = sorted(set(left) - set(right))[:4]
            absent = sorted(set(right) - set(left))[:4]
            print(f"  column {column}: only actual {extra} only expected {absent}")
    key = expected.column_names
    left_rows = {repr(row) for row in actual.to_pylist()}
    right_rows = {repr(row) for row in expected.to_pylist()}
    print(
        f"  rows only actual={len(left_rows - right_rows)} only expected={len(right_rows - left_rows)} of {len(key)} columns"
    )
    for row in sorted(left_rows - right_rows)[:2]:
        print("  actual  ", row)
    for row in sorted(right_rows - left_rows)[:2]:
        print("  expected", row)
    return False


def watch_plans_and_actions(spark) -> Counter:
    actions: Counter = Counter()

    def site() -> str:
        frames = [f for f in traceback.extract_stack() if "tpcdi/dataframe" in f.filename]
        return " < ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(frames[-3:]))

    frame_type = type(spark.range(1))
    for name in ("collect", "toArrow", "toPandas", "count", "take", "toLocalIterator", "foreach", "checkpoint"):
        original = getattr(frame_type, name)

        def counted(self, *args, _name=name, _original=original, **kwargs):
            actions[(_name, site())] += 1
            return _original(self, *args, **kwargs)

        setattr(frame_type, name, counted)

    arrow = FamilyRun._arrow

    def planned(view, frame, table):
        if frame is None:
            return None
        plan = frame.native._jdf.queryExecution().executedPlan().toString()
        kinds = ("Exchange", "Window", "Join", "Union", "Scan", "Python", "InMemory")
        shape = {kind: sum(kind in line for line in plan.splitlines()) for kind in kinds}
        started = mono_time()
        result = arrow(view, frame, table)
        print(
            f"PLAN {table} rows={result.num_rows} seconds={elapsed_seconds(started):.2f} lines={len(plan.splitlines())} {shape}"
        )
        return result

    FamilyRun._arrow = staticmethod(planned)
    return actions


def main(scale: str) -> int:
    with tempfile.TemporaryDirectory() as directory:
        staging = Path(
            TPCDIBenchmark(scale_factor=float(scale), output_dir=Path(directory)).generate_source_data().output_dir
        )
        phases, alerts = canonical.__wrapped__(staging)
        emitted: list[pa.Table] = []
        warehouse = Warehouse(sink=emitted.append, tables={name: empty_table(name) for name in DELTA_TABLES})
        context = adapter_context("pyspark")
        actions = watch_plans_and_actions(context._adapter.spark)
        run = FamilyRun(context, warehouse, staging, lambda tables, pending: None)
        matched = True
        for batch in BATCHES:
            results = run.historical() if batch == 1 else run.incremental(batch)
            for result in results:
                print(f"STEP batch={batch} {result.step.name} rows={result.rows} seconds={result.seconds:.2f}")
            for name in DELTA_TABLES:
                if not report(batch, name, warehouse.tables[name], phases[batch][name]):
                    matched = False
                    warehouse.tables[name] = phases[batch][name]
        produced = sorted(
            (row["BatchID"], row["MessageSource"], row["MessageText"], row["MessageType"], row["MessageData"])
            for table in emitted
            for row in table.to_pylist()
        )
        if produced != alerts:
            matched = False
            print("MISMATCH messages only actual", sorted(set(produced) - set(alerts))[:5])
            print("MISMATCH messages only expected", sorted(set(alerts) - set(produced))[:5])
    for (name, where), times in sorted(actions.items()):
        print("ACTION", name, times, where)
    print("FAMILY-GAPS", "none" if matched else "found")
    return 0 if matched else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "0.01"))
