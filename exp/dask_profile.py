import sys
import threading
import time
from collections import defaultdict

from benchbox.core.tpcdi.dataframe.family import runner
from benchbox.platforms.dataframe import pandas_family_etl as etl, pandas_family_expr as ex
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

lock = threading.Lock()
totals = defaultdict(float)
calls = defaultdict(int)


def wrap(owner, name, label):
    original = getattr(owner, name)

    def wrapped(*args, **kwargs):
        start = time.monotonic()
        try:
            return original(*args, **kwargs)
        finally:
            spent = time.monotonic() - start
            with lock:
                totals[label] += spent
                calls[label] += 1
            if spent > 2:
                rows = len(args[1]) if label in ("from_arrow",) else ""
                print(f"PROF {label} {spent:.2f}s {rows}", flush=True)

    setattr(owner, name, wrapped)


wrap(etl.PandasEtlContext, "to_arrow", "to_arrow")
wrap(etl.PandasEtlContext, "from_arrow", "from_arrow")
wrap(DaskDataFrameAdapter, "compute", "compute")
wrap(ex, "calendar_window", "calendar_window(sum over partitions)")
wrap(runner.FamilyRun, "_commit", "commit")

original_to_arrow = etl.PandasEtlContext.to_arrow


def reported(self, frame):
    start = time.monotonic()
    table = original_to_arrow(self, frame)
    if "SK_FiftyTwoWeekHighDate" in table.column_names or "MessageSource" in table.column_names:
        print(
            f"PROF market_or_message {table.num_rows} rows {time.monotonic() - start:.2f}s {table.column_names[:3]}",
            flush=True,
        )
    return table


etl.PandasEtlContext.to_arrow = reported

from benchbox.cli.app import main

try:
    sys.argv = ["benchbox", *sys.argv[1:]]
    main()
finally:
    for label in sorted(totals):
        print(f"PROFTOTAL {label} {totals[label]:.2f}s calls={calls[label]}", flush=True)
