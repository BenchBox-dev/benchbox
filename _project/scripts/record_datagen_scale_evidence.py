from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Mapping

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchbox.utils import datagen_scale_evidence
from benchbox.utils.datagen_contract_registry import covered_scales
from tests.native_parity_scales import TPCDS_PARITY_SCALES, TPCH_PARITY_SCALES

PARITY_SCALES = {"tpch": TPCH_PARITY_SCALES, "tpcds": TPCDS_PARITY_SCALES}

EVIDENCE_PATH = Path(datagen_scale_evidence.__file__)
HEADER = "from __future__ import annotations\n\nfrom types import MappingProxyType\nfrom typing import Mapping\n\n"


def merged(
    current: Mapping[tuple[str, str], frozenset[float]], release: str, benchmarks: list[str], scales: list[float]
) -> dict[tuple[str, str], frozenset[float]]:
    table = dict(current)
    for benchmark in benchmarks:
        uncovered = frozenset(scales) - covered_scales(benchmark)
        if uncovered:
            table[(benchmark, release)] = table.get((benchmark, release), frozenset()) | uncovered
    return table


def _unchanged_source_block() -> str:
    source = Path(datagen_scale_evidence.__file__).read_text(encoding="utf-8")
    return source[source.index("UNCHANGED_SOURCE_EVIDENCE") :]


def render(table: Mapping[tuple[str, str], frozenset[float]]) -> str:
    return render_release_table(table) + "\n" + _unchanged_source_block()


def render_release_table(table: Mapping[tuple[str, str], frozenset[float]]) -> str:
    rows = "".join(
        f"        ({benchmark!r}, {release!r}): frozenset({{{', '.join(repr(scale) for scale in sorted(scales))}}}),\n"
        for (benchmark, release), scales in sorted(table.items())
    )
    body = f"{{\n{rows}    }}" if rows else "{}"
    return (
        f"{HEADER}RELEASE_SCALE_EVIDENCE: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType({body})\n"
        if not rows
        else f"{HEADER}RELEASE_SCALE_EVIDENCE: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType(\n    {body}\n)\n"
    )


def missing_evidence(release: str) -> list[str]:
    required: dict[str, set[float | None]] = {}
    recorded: dict[str, set[float | None]] = {}
    for table in (datagen_scale_evidence.RELEASE_SCALE_EVIDENCE, datagen_scale_evidence.UNCHANGED_SOURCE_EVIDENCE):
        for (benchmark, found), scales in table.items():
            required.setdefault(benchmark, set()).update(scales)
            if found == release:
                recorded.setdefault(benchmark, set()).update(scales)
    return [
        f"{benchmark} ({'all scales' if scale is None else f'SF {scale:g}'})"
        for benchmark, scales in sorted(required.items())
        for scale in sorted(scales - recorded.get(benchmark, set()), key=lambda value: value or 0)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record the scales a passing parity run verified for a benchbox-datagen release."
    )
    parser.add_argument("--release", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Write the rows into the evidence table.")
    mode.add_argument(
        "--check", action="store_true", help="Fail if the release lacks evidence that another release has."
    )
    args = parser.parse_args(argv)
    if args.check:
        missing = missing_evidence(args.release)
        if missing:
            print(f"benchbox-datagen {args.release} has no scale evidence for: {', '.join(missing)}", file=sys.stderr)
        return int(bool(missing))
    table = dict(datagen_scale_evidence.RELEASE_SCALE_EVIDENCE)
    for benchmark, scales in PARITY_SCALES.items():
        table = merged(table, args.release, [benchmark], list(scales))
    if args.apply:
        EVIDENCE_PATH.write_text(render(table), encoding="utf-8")
    json.dump(
        {f"{benchmark}@{release}": sorted(found) for (benchmark, release), found in sorted(table.items())},
        sys.stdout,
        indent=2,
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
