import json
import os
import time

from benchbox.cli.app import main
from benchbox.platforms import clickhouse_local_tpcdi as local


def record(entry):
    with open(os.environ["TIMING"], "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


publish = local.ClickHouseLocalTPCDIHooks.publish


def timed_publish(self, connection, swaps):
    start = time.perf_counter()
    publish(self, connection, swaps)
    record({"publish": time.perf_counter() - start, "tables": sorted(swaps)})


local.ClickHouseLocalTPCDIHooks.publish = timed_publish

if hasattr(local, "_as_declared"):
    as_declared = local._as_declared

    def timed_copy(client, table, clone):
        start = time.perf_counter()
        relation = as_declared(client, table, clone)
        seconds = time.perf_counter() - start
        if relation != clone:
            rows = client.execute(f"SELECT count() FROM {relation}")[0][0]
            record({"copy": table, "seconds": seconds, "rows": rows})
        return relation

    local._as_declared = timed_copy

main()
