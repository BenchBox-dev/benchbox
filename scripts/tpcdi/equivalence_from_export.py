from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import compare_warehouses as compare

with tempfile.TemporaryDirectory() as directory:
    database = compare.load_export(Path(sys.argv[1]), Path(directory) / "warehouse.duckdb")
    sys.exit(compare.main([str(database), "--audit-only", "--audit-platform", "trino"]))
