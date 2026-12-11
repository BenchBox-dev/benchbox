#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ARTIFACT_PREFIX = "seed-bundle--"
SEGMENT = re.compile(r"[a-z0-9][a-z0-9_-]*")
SCALE = re.compile(r"sf[0-9][0-9.]*")


def destination(root: Path, artifact: str) -> Path:
    parts = artifact.split("--")
    if len(parts) != 4 or parts[0] != "seed-bundle":
        raise ValueError(f"{artifact}: expected seed-bundle--<benchmark>--<platform>--sf<scale>")
    _, benchmark, platform, scale = parts
    if not (SEGMENT.fullmatch(benchmark) and SEGMENT.fullmatch(platform) and SCALE.fullmatch(scale)):
        raise ValueError(f"{artifact}: malformed benchmark, platform or scale segment")
    return root / benchmark / platform / scale


def gh_artifact_names(repository: str, run_id: str) -> list[str]:
    pages = json.loads(
        subprocess.run(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/actions/runs/{run_id}/artifacts"],
            check=True,
            capture_output=True,
            encoding="utf-8",
        ).stdout
    )
    return [
        a["name"]
        for page in pages
        for a in page["artifacts"]
        if not a["expired"] and a["name"].startswith(ARTIFACT_PREFIX)
    ]


def gh_download(repository: str, run_id: str, name: str, target: Path) -> None:
    subprocess.run(
        ["gh", "run", "download", run_id, "--repo", repository, "--name", name, "--dir", str(target)],
        check=True,
    )


def stage(
    names: Sequence[str],
    root: Path,
    download: Callable[[str, Path], None],
) -> list[Path]:
    staged = []
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise RuntimeError(f"duplicate bundle artifacts in one run: {duplicated}")
    for name in names:
        target = destination(root, name)
        target.mkdir(parents=True, exist_ok=True)
        before = set(target.glob("*.json"))
        download(name, target)
        if set(target.glob("*.json")) == before:
            raise RuntimeError(f"{name}: no bundle landed in {target}")
        staged.append(target)
    return staged


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download seed bundle artifacts into the nested corpus layout.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--root", type=Path, default=Path("results-data/bundles"))
    args = parser.parse_args(argv)
    names = gh_artifact_names(args.repository, args.run_id)
    staged = stage(names, args.root, lambda name, target: gh_download(args.repository, args.run_id, name, target))
    print(f"Staged {len(staged)} bundle artifact(s) under {args.root}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
