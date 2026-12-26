from __future__ import annotations

import collections
import sys
import threading
import time

from pyspark.sql import SparkSession

spark = SparkSession.builder.master(sys.argv[1]).appName("block-race").getOrCreate()
sc = spark.sparkContext
sc.setLogLevel("OFF")
level = sc._jvm.org.apache.spark.storage.StorageLevel.MEMORY_AND_DISK_SER()
current = [None]
outcomes, stop = collections.Counter(), threading.Event()


def fresh():
    rdd = sc._jsc.sc().range(0, 5000, 1, 50)
    rdd.persist(level)
    rdd.count()
    return rdd


current[0] = fresh()


def read():
    while not stop.is_set():
        rdd = current[0]
        try:
            found = rdd.count()
            outcomes["ok" if found == 5000 else "wrong"] += 1
        except Exception as error:
            outcomes["block_missing" if "does not exist" in str(error) else "other " + str(error)[:120]] += 1
        outcomes["reads"] += 1


def churn():
    while not stop.is_set():
        time.sleep(0.01)
        old, current[0] = current[0], fresh()
        old.unpersist(False)
        outcomes["evictions"] += 1


threads = [threading.Thread(target=f, daemon=True) for f in (churn, *[read] * 8)]
for thread in threads:
    thread.start()
time.sleep(int(sys.argv[2]))
stop.set()
time.sleep(5)
print(
    "RESULT",
    sys.argv[1],
    {key: outcomes[key] for key in ("reads", "ok", "block_missing", "wrong", "evictions")},
    {key: value for key, value in outcomes.items() if key.startswith("other")},
    flush=True,
)
