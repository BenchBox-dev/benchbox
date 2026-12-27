#!/usr/bin/env python3
from __future__ import annotations

import glob
import json
import sys

from benchbox.core.results import corpus_rule


def audited_result(output_dir: str) -> tuple[dict, dict]:
    (path,) = glob.glob(f"{output_dir}/results/*.json")
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    block = data["benchmark"]["tpcdi"]
    audit = block["audit"]
    assert audit["tests_ok"] == audit["tests_total"] and not audit["excluded"] and not audit["failed"], (path, audit)
    assert block["validity"]["valid"] is True, (path, block["validity"])
    if data["platform"]["name"] == "Velox":
        engine = data["platform"]["execution_engine"]
        assert engine["observed_source"] == "runtime_state" and engine["observed"] != "standard", (path, engine)
        assert engine["observed_native_share"].get("table_scans", 0) >= 0.9, (path, engine)
    return data, block


def main(output_dir: str) -> int:
    data, block = audited_result(output_dir)
    assert block["source"]["provider"] == "benchbox-datagen-downsampled"
    problems = corpus_rule.tpcdi_evidence_problems(data)
    assert problems == (), problems
    outcome = corpus_rule.derive_outcome(corpus_rule.facts_from_result(data))
    assert outcome.class_name == corpus_rule.CLASS_SUBSCALE
    assert outcome.lanes == (corpus_rule.LANE_SUBSCALE,)
    assert outcome.labels[-1] == "Subscale"
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
