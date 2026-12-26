#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def tested_base(repo: Path, head: str) -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8"
        ).stdout.strip()

    commit, *parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()
    if len(parents) != 2 or parents[1] != head:
        raise ValueError(f"{commit} is not the merge of pull request head {head} into its base")
    git("cat-file", "-e", f"{parents[0]}^{{commit}}")
    return parents[0]


def main() -> int:
    try:
        base = tested_base(Path.cwd(), os.environ["HEAD_SHA"])
    except ValueError as error:
        print(f"::error::No tested base: {error}.", file=sys.stderr)
        return 1
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"sha={base}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
