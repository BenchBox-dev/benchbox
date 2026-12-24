#!/usr/bin/env python3
from __future__ import annotations

import json
import sys

from check_subscale_result import audited_result
from compare_cross_engine import cells_for

from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence

AUDIT_ROWS = 258
TABLES = 20


def main(root: str, scale: float = 3.0, engine: str | None = None) -> int:
    sources = []
    for cell in cells_for(engine):
        name = cell.run_platform
        data, block = audited_result(f"{root}/{name}")
        assert data["summary"]["validation"] == "passed", (name, data["summary"]["validation"])
        assert data["benchmark"]["scale_factor"] == scale, (name, data["benchmark"]["scale_factor"], scale)
        assert block["audit"]["tests_total"] == AUDIT_ROWS, (name, block["audit"]["tests_total"])
        expected = _etl_evidence(profile_for(*cell.key))["sql_sha256"]
        assert block["etl"]["sql_sha256"] == expected, (name, block["etl"]["sql_sha256"], expected)
        with open(f"{root}/{name}/export/manifest.json", encoding="utf-8") as handle:
            assert len(json.load(handle)["tables"]) == TABLES, name
        sources.append(block["source"])
        print(name, f"scale {scale:g}", "PASSED", f"{AUDIT_ROWS}/{AUDIT_ROWS}", "etl sql_sha256", expected)
    assert all(source == sources[0] for source in sources), sources
    print("source", json.dumps(sources[0], sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], *map(float, sys.argv[2:3]), *sys.argv[3:4]))
