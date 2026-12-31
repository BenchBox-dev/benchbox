#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from check_subscale_result import audited_result
from compare_cross_engine import cells_for

from benchbox.core.results import corpus_rule
from benchbox.core.tpcdi.ci_cells import CiCell
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence
from benchbox.core.tpcdi.schema import CORE_TABLES

AUDIT_ROWS = 258
AUDIT_LIMIT_SECONDS = 7200
AUDIT_FINISHED = re.compile(r"TPC-DI automated audit finished in ([0-9.]+) seconds")


def check_identity(cell: CiCell, data: dict, block: dict) -> None:
    name = cell.run_platform
    expected = corpus_rule._platform_key(cell.platform)
    for recorded in (block["etl"]["platform"], data["platform"]["name"]):
        assert corpus_rule._platform_key(recorded) == expected, (name, recorded, cell.platform)
    mode = corpus_rule.tpcdi_execution_mode(data)
    assert mode == cell.execution_mode, (name, mode, cell.execution_mode)
    role = corpus_rule.load_data()["tpcdi_audit"]["roles_by_mode"][cell.execution_mode]
    assert block["audit"]["engine"] == role, (name, block["audit"]["engine"], role)
    profile = profile_for(*cell.key)
    if profile.server_engine:
        platform = data["platform"]
        if expected == "velox":
            recorded = platform.get("engine_version")
            source = platform.get("engine_version_source")
            assert source == "gluten_build_info" and recorded == profile.qualified_version, (
                name,
                source,
                recorded,
                profile.qualified_version,
            )
            return
        recorded = str(platform.get("version"))
        qualified = rf"(?<![0-9.]){re.escape(profile.qualified_version)}(?![0-9])"
        assert re.search(qualified, recorded), (name, recorded, profile.qualified_version)


def check_tables(name: str, manifest: dict) -> None:
    exported, expected = set(manifest["tables"]), {table["name"] for table in CORE_TABLES.values()}
    assert exported == expected, (name, "missing", expected - exported, "unexpected", exported - expected)


def check_audit_time(name: str, log: str) -> float:
    found = AUDIT_FINISHED.findall(log)
    assert len(found) == 1, (name, "audit time lines", len(found))
    seconds = float(found[0])
    assert seconds <= AUDIT_LIMIT_SECONDS, (name, "audit seconds", seconds, AUDIT_LIMIT_SECONDS)
    return seconds


def main(root: str, scale: float = 3.0, engine: str | None = None) -> int:
    sources = []
    for cell in cells_for(engine):
        name = cell.run_platform
        data, block = audited_result(f"{root}/{name}")
        check_identity(cell, data, block)
        assert data["summary"]["validation"] == "passed", (name, data["summary"]["validation"])
        assert data["benchmark"]["scale_factor"] == scale, (name, data["benchmark"]["scale_factor"], scale)
        assert block["audit"]["tests_total"] == AUDIT_ROWS, (name, block["audit"]["tests_total"])
        expected = _etl_evidence(profile_for(*cell.key))["sql_sha256"]
        assert block["etl"]["sql_sha256"] == expected, (name, block["etl"]["sql_sha256"], expected)
        check_tables(name, json.loads(Path(f"{root}/{name}/export/manifest.json").read_text(encoding="utf-8")))
        audit_seconds = check_audit_time(name, Path(f"{root}/{name}/run.log").read_text(encoding="utf-8"))
        sources.append(block["source"])
        print(
            name,
            f"scale {scale:g}",
            "PASSED",
            f"{AUDIT_ROWS}/{AUDIT_ROWS} in {audit_seconds:g}s",
            "etl sql_sha256",
            expected,
        )
    assert all(source == sources[0] for source in sources), sources
    print("source", json.dumps(sources[0], sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], *map(float, sys.argv[2:3]), *sys.argv[3:4]))
