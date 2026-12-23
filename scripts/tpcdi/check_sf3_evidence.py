#!/usr/bin/env python3
from __future__ import annotations

import json
import sys

from check_subscale_result import audited_result

from benchbox.core.tpcdi.crosscheck import admitted_ci_cells
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence

AUDIT_ROWS = 258
TABLES = 20


def main(root: str) -> int:
    sources = []
    for cell in admitted_ci_cells():
        engine = cell.run_platform
        data, block = audited_result(f"{root}/{engine}")
        assert data["summary"]["validation"] == "passed", (engine, data["summary"]["validation"])
        assert block["audit"]["tests_total"] == AUDIT_ROWS, (engine, block["audit"]["tests_total"])
        expected = _etl_evidence(profile_for(cell.platform))["sql_sha256"]
        assert block["etl"]["sql_sha256"] == expected, (engine, block["etl"]["sql_sha256"], expected)
        with open(f"{root}/{engine}/export/manifest.json", encoding="utf-8") as handle:
            assert len(json.load(handle)["tables"]) == TABLES, engine
        sources.append(block["source"])
        print(engine, "PASSED", f"{AUDIT_ROWS}/{AUDIT_ROWS}", "etl sql_sha256", expected)
    assert all(source == sources[0] for source in sources), sources
    print("source", json.dumps(sources[0], sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
