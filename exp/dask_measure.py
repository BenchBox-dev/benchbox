import sys
import threading
from collections import Counter

import psutil
from distributed import get_task_stream
from distributed.utils import key_split

from benchbox.platforms.dataframe import pandas_family_etl as etl

joint = hasattr(etl.PandasEtlContext, "to_arrow_all")
method = "to_arrow_all" if joint else "to_arrow"
original = getattr(etl.PandasEtlContext, method)
previous = set()
stop = threading.Event()


def measure(self, frames):
    with get_task_stream() as stream:
        result = original(self, frames)
    names = [(t.column_names[:3], t.num_rows) for t in (result if joint else [result]) if t is not None]
    keys = {item["key"] for item in stream.data}
    groups = Counter(key_split(item["key"]) for item in stream.data)
    print("TASKS", names, len(stream.data), "also_previous", len(previous & keys), "apply", groups["apply"], flush=True)
    previous.clear()
    previous.update(keys)
    return result


def memory():
    process = psutil.Process()
    peak = 0
    while not stop.is_set():
        total = 0
        for child in [process, *process.children(recursive=True)]:
            try:
                total += child.memory_info().rss
            except psutil.NoSuchProcess:
                pass
        peak = max(total, peak)
        stop.wait(0.5)
    print("PEAK_TREE_RSS_BYTES", peak, flush=True)


if __name__ == "__main__":
    from run import info

    from benchbox.cli.app import main
    from benchbox.core.tpcdi import phases

    phases.SLOWEST_STEPS_LOGGED = 100
    phases.logger.info = info
    setattr(etl.PandasEtlContext, method, measure)
    print("MATERIALIZE", method, flush=True)
    thread = threading.Thread(target=memory, daemon=True)
    thread.start()
    sys.argv = ["benchbox", *sys.argv[1:]]
    try:
        main()
    finally:
        stop.set()
        thread.join()
