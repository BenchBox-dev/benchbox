#!/usr/bin/env python3
from __future__ import annotations

import json
import sys

from check_subscale_result import audited_result


def main(directories: list[str]) -> int:
    for directory in directories:
        data, block = audited_result(directory)
        audit = block["audit"]
        summary = {key: value for key, value in audit.items() if key != "tests"}
        print(directory, data["summary"]["validation"], summary)
        print([test for test in audit.get("tests", []) if test["result"] != "OK"][:20])
        print(json.dumps(data.get("platform"), default=str)[:1500])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
