#!/usr/bin/env python3
from __future__ import annotations

import glob
import json
import sys

from benchbox.core.results import corpus_rule
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence

ENGINES = ("duckdb", "polars")


def load(root: str, engine: str) -> dict:
    (path,) = glob.glob(f"{root}/{engine}/results/*.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(root: str) -> int:
    results = {engine: load(root, engine) for engine in ENGINES}
    blocks = {engine: data["benchmark"]["tpcdi"] for engine, data in results.items()}
    for engine, data in results.items():
        block = blocks[engine]
        audit = block["audit"]
        assert audit["status"] == "OK" and audit["tests_ok"] == audit["tests_total"] == 258, engine
        assert not audit["excluded"] and not audit["failed"], engine
        assert block["validity"]["valid"] is True, engine
        assert data["summary"]["validation"] == "passed", (engine, data["summary"]["validation"])
        assert corpus_rule.tpcdi_evidence_problems(data) == (), engine
        outcome = corpus_rule.derive_outcome(corpus_rule.facts_from_result(data))
        print(engine, outcome.class_name, outcome.lanes, outcome.labels)
    assert blocks["duckdb"]["source"] == blocks["polars"]["source"]
    expected = _etl_evidence(profile_for("polars"))["sql_sha256"]
    assert blocks["polars"]["etl"]["sql_sha256"] == expected, (blocks["polars"]["etl"]["sql_sha256"], expected)
    print("source", json.dumps(blocks["polars"]["source"], sort_keys=True))
    print("polars etl sql_sha256", expected)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
