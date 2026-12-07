from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path


def main() -> int:
    project = Path(__file__).with_name("pyproject.toml")
    with project.open("rb") as manifest:
        wheel = tomllib.load(manifest)["tool"]["uv"]["sources"]["tractable"]["path"]
    sys.path.insert(0, str(project.parent / wheel))

    from tractable.batch_evidence import develop_exclusions, final_changed_files
    from tractable.errors import TodoError

    request = json.load(sys.stdin)
    repo = Path.cwd()
    head, log, receipts = request["head"], request["integration_log"], request["receipts"]
    start = request["start_head"]
    try:
        if start is None:
            paths = develop_exclusions(repo, head, log, receipts)
        else:
            paths = final_changed_files(repo, start, head, log, receipts)
    except TodoError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(sorted(paths)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
