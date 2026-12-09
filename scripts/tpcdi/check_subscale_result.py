#!/usr/bin/env python3
from __future__ import annotations

import glob
import json
import sys


def main(output_dir: str) -> int:
    (path,) = glob.glob(f"{output_dir}/results/*.json")
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    block = data["benchmark"]["tpcdi"]
    audit = block["audit"]
    assert data["benchmark"]["compliance_class"] == "unofficial_subscale"
    assert block["source"]["provider"] == "benchbox-datagen-downsampled"
    assert audit["tests_ok"] == audit["tests_total"] and not audit["excluded"] and not audit["failed"]
    assert block["validity"]["valid"] is True
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
