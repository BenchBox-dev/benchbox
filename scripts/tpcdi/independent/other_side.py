from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["DJ"]) / "sequential" / "scripts"))

import run

WAREHOUSE = Path(os.environ["WAREHOUSE_PATH"])
SNAPSHOTS = Path(os.environ["SNAPSHOTS"])
original = run.dbt_run


def dbt_run(batch: int, env: dict) -> None:
    if batch > 1:
        shutil.copytree(WAREHOUSE, SNAPSHOTS / f"s{batch - 1}")
    original(batch, env)


run.dbt_run = dbt_run
try:
    run.main()
finally:
    if WAREHOUSE.is_dir():
        shutil.copytree(WAREHOUSE, SNAPSHOTS / "s3")
