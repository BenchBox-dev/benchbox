#!/usr/bin/env python3
from __future__ import annotations

import sys
import time
from pathlib import Path

import psutil


def tree_rss(process: psutil.Process) -> int:
    total = 0
    for member in (process, *process.children(recursive=True)):
        try:
            total += member.memory_info().rss
        except psutil.NoSuchProcess:
            continue
    return total


def main(output: str, *command: str) -> int:
    process = psutil.Popen(list(command))
    peak = 0
    while process.poll() is None:
        try:
            peak = max(peak, tree_rss(process))
        except psutil.NoSuchProcess:
            break
        time.sleep(0.2)
    Path(output).write_text(f"client process tree peak MiB {peak / 1048576:.0f}\n", encoding="utf-8")
    return process.wait()


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
