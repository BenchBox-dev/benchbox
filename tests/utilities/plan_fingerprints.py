from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import Any

import benchbox
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform, get_parser_registry
from benchbox.core.results.query_plan_models import FINGERPRINT_VERSION
from tests.utilities.paths import REPO_ROOT

CASE_ROOT = REPO_ROOT / "tests" / "unit" / "query_plans" / "parser_conformance"
CAPTURED = REPO_ROOT / "tests" / "fixtures" / "query_plans"
RECORDED = REPO_ROOT / "tests" / "unit" / "query_plans" / "recorded_fingerprints.json"
RECORD_COMMAND = "uv run -- python -m tests.utilities.plan_fingerprints"
RAISE_VERSION = (
    "Raise FINGERPRINT_VERSION in benchbox/core/results/query_plan_models.py, then run "
    f"`{RECORD_COMMAND}`. Without a new version, a plan saved by an earlier release looks different "
    "from a new capture of the same query, although only BenchBox changed."
)
CONSTRUCTED = {
    "redshift": (
        "XN Limit  (cost=90.00..90.10 rows=10 width=40)\n"
        "  ->  XN Hash Join DS_DIST_NONE  (cost=25.00..80.00 rows=100 width=40)\n"
        '        Hash Cond: ("outer".l_orderkey = "inner".o_orderkey)\n'
        "        ->  XN Seq Scan on lineitem  (cost=0.00..25.00 rows=1000 width=40)\n"
        "              Filter: (l_quantity > 5)\n"
        "        ->  XN Hash  (cost=20.00..20.00 rows=500 width=8)\n"
        "              ->  XN Seq Scan on orders  (cost=0.00..20.00 rows=500 width=8)"
    ),
    "polars": (
        "AGGREGATE[maintain_order: false]\n"
        '  [col("a").sum()] BY [col("b")]\n'
        "  FROM\n"
        "  Parquet SCAN [orders.parquet]\n"
        "  PROJECT 2/4 COLUMNS\n"
        '  SELECTION: [(col("a")) > (5)]'
    ),
}


def _plan_texts() -> Iterator[tuple[str, str, str]]:
    for case in sorted(CASE_ROOT.glob("*/case.json")):
        platform = json.loads(case.read_text(encoding="utf-8"))["platform"]
        for path in sorted(case.parent.glob("*.txt")):
            yield platform, f"{case.parent.name}/{path.stem}", path.read_text(encoding="utf-8")

    platforms: list[str] = sorted(get_parser_registry().get_all_platforms(), key=len, reverse=True)
    for path in sorted(CAPTURED.iterdir()):
        if path.suffix not in {".json", ".txt", ".xml"} or path.name.endswith(".meta.json"):
            continue
        platform = next(name for name in platforms if path.name.startswith(f"{name.replace('-', '_')}_"))
        text = path.read_text(encoding="utf-8")
        if path.name.endswith("_captured.json"):
            for shape, plan in json.loads(text)["plans"].items():
                yield platform, f"{path.stem}/{shape}", plan
        else:
            yield platform, path.name, text

    for platform, text in CONSTRUCTED.items():
        yield platform, f"{platform}/constructed", text


def current_fingerprints() -> tuple[dict[str, list[str]], set[str]]:
    fingerprints = {}
    parsers = set()
    for platform, name, text in _plan_texts():
        parser = get_parser_for_platform(platform)
        plan = parser.parse_explain_output("q", text)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        fingerprints[f"{name}@{digest}"] = [plan.plan_fingerprint[:16], plan.normalized_fingerprint[:16]]
        parsers.add(type(parser).__name__)
    return fingerprints, parsers


def changed_plans(recorded: dict[str, list[str]], current: dict[str, list[str]]) -> list[str]:
    return sorted(name for name in recorded.keys() & current.keys() if recorded[name] != current[name])


def recorded_fingerprints() -> dict[str, Any]:
    return json.loads(RECORDED.read_text(encoding="utf-8"))


def updated_record(
    recorded: dict[str, Any], current: dict[str, list[str]], version: int, release: str = benchbox.__version__
) -> dict[str, Any]:
    released = recorded["released"]
    new_release = released["benchbox_version"] != release
    used = recorded["fingerprint_version"] if new_release else released["fingerprint_version"]
    changed = changed_plans(recorded["plans"], current)
    if changed and version <= used:
        raise SystemExit(f"{len(changed)} plan fingerprints changed: {', '.join(changed[:5])}. {RAISE_VERSION}")
    if new_release:
        released = {"benchbox_version": release, "fingerprint_version": version}
    return {"fingerprint_version": version, "released": released, "plans": dict(sorted(current.items()))}


def main() -> None:
    record = updated_record(recorded_fingerprints(), current_fingerprints()[0], FINGERPRINT_VERSION)
    rows = ",\n".join(f"  {json.dumps(name)}: {json.dumps(values)}" for name, values in record["plans"].items())
    RECORDED.write_text(
        f'{{\n "fingerprint_version": {record["fingerprint_version"]},\n "released": {json.dumps(record["released"])},\n "plans": {{\n{rows}\n }}\n}}\n',
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
