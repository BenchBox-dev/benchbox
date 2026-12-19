from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def datagen_requirement() -> Requirement:
    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    (requirement,) = [Requirement(item) for item in dependencies if item.startswith("benchbox-datagen")]
    return requirement


def floor_release() -> str:
    (floor,) = [spec.version for spec in datagen_requirement().specifier if spec.operator == ">="]
    return floor


def main() -> None:
    parser = argparse.ArgumentParser(description="Print the benchbox-datagen floor release or range from pyproject.")
    parser.add_argument("part", choices=("floor", "range"))
    part = parser.parse_args().part
    print(floor_release() if part == "floor" else datagen_requirement().specifier)


if __name__ == "__main__":
    main()
