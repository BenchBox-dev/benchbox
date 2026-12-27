import sys
import time
from collections import defaultdict

from distributed import get_task_stream
from distributed.utils import key_split

from benchbox.core.tpcdi.dataframe.family import runner
from benchbox.platforms.dataframe import pandas_family_etl as etl

original_to_arrow = etl.PandasEtlContext.to_arrow
original_from_arrow = etl.PandasEtlContext.from_arrow
original_commit = runner.FamilyRun._commit


def report(line):
    with open("prof.log", "a", encoding="utf-8") as handle:
        handle.write(f"{line}\n")


def to_arrow(self, frame):
    start = time.monotonic()
    with get_task_stream() as stream:
        table = original_to_arrow(self, frame)
    spent = time.monotonic() - start
    if spent > 2:
        tasks = defaultdict(float)
        for record in stream.data:
            for step in record["startstops"]:
                tasks[key_split(record["key"]), step["action"]] += step["stop"] - step["start"]
        top = sorted(tasks.items(), key=lambda item: -item[1])[:8]
        report(f"PROF to_arrow {spent:.1f}s rows={table.num_rows} {table.column_names[:3]} tasks={len(stream.data)}")
        for (prefix, action), seconds in top:
            report(f"PROF    {prefix} {action} {seconds:.1f}")
    return table


def from_arrow(self, table):
    start = time.monotonic()
    result = original_from_arrow(self, table)
    if time.monotonic() - start > 1:
        report(f"PROF from_arrow {time.monotonic() - start:.1f}s rows={table.num_rows} {table.column_names[:3]}")
    return result


def commit(self, staged, inputs):
    start = time.monotonic()
    original_commit(self, staged, inputs)
    report(f"PROF commit {time.monotonic() - start:.1f}s {[change.table for change in staged]}")


if __name__ == "__main__":
    report("PROF installed")
    etl.PandasEtlContext.to_arrow = to_arrow
    etl.PandasEtlContext.from_arrow = from_arrow
    runner.FamilyRun._commit = commit

    from benchbox.cli.app import main

    sys.argv = ["benchbox", *sys.argv[1:]]
    main()
