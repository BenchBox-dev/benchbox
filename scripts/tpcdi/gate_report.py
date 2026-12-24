#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path


def main(path: Path) -> int:
    report = json.loads(path.read_text(encoding="utf-8"))
    cell = report.get("cell") or {}
    compare = report.get("compare") or {}
    audits = [record for record in cell.get("evidence", []) if record.get("kind") == "audit"]
    validation = [result["summary"].get("validation") for result in cell.get("results", [])]
    verdict = {
        "cell_exit": cell.get("exit"),
        "audit_total": audits[-1]["total"] if audits else None,
        "audit_not_ok": len(audits[-1]["not_ok"]) if audits else None,
        "compare_exit": compare.get("exit"),
        "validation": validation,
    }
    print("GATE", json.dumps(verdict))
    passed = verdict == {
        "cell_exit": 0,
        "audit_total": 258,
        "audit_not_ok": 0,
        "compare_exit": 0,
        "validation": ["passed"],
    }
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
