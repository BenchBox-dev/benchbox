from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pyarrow as pa

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.dataframe.common import Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES
from benchbox.core.tpcdi.dataframe.family import steps
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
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


def watch_market_history() -> None:
    original = steps._with_quarterly_earnings

    def counted(ctx, priced):
        print("FMH priced", priced.native.count())
        staged = original(ctx, priced)
        print("FMH staged", staged.native.count())
        col = ctx.col
        epoch = ctx.lit(steps.EPOCH_1800)
        placed = staged.with_columns(
            epoch.dt.offset_days(col("high_days")).alias("high_date"),
            epoch.dt.offset_days(col("low_days")).alias("low_date"),
        )
        staged.native.select("dm_date", "high_days", "low_days").show(3, False)
        dates = ctx.get_table("DimDate")
        print("FMH DimDate", dates.native.count())
        for day, key in (("dm_date", "trade_sk"), ("high_date", "high_sk"), ("low_date", "low_sk")):
            placed = placed.join(dates.select(col("SK_DateID").alias(key), col("DateValue").alias(day)), on=day)
            print("FMH after", day, placed.native.count())
        return staged

    steps._with_quarterly_earnings = counted


def main(scale: str) -> int:
    with tempfile.TemporaryDirectory() as directory:
        staging = Path(
            TPCDIBenchmark(scale_factor=float(scale), output_dir=Path(directory)).generate_source_data().output_dir
        )
        phases, alerts = canonical.__wrapped__(staging)
        emitted: list[pa.Table] = []
        warehouse = Warehouse(sink=emitted.append, tables={name: empty_table(name) for name in DELTA_TABLES})
        context = adapter_context("pyspark")
        watch_market_history()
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
    print("FAMILY-GAPS", "none" if matched else "found")
    return 0 if matched else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "0.01"))
