from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    DatagenBackendError,
    resolve_datagen_backend,
)
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, DataGenerationManifest, file_sha256
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from benchbox.utils.native_datagen import PartRequest, load_benchbox_datagen, write_native_tables

PART_STAMP_VERSION = 1
PART_STAMP_GLOB = "_datagen_manifest.part-*.json"
PART_STAMP_NAME = re.compile(r"^_datagen_manifest\.part-(\d+)(?:-(\d+))?-of-(\d+)\.json$")
PART_SPEC = re.compile(r"^(\d+)(?:-(\d+))?/(\d+)$")
UNSPLITTABLE_BENCHMARKS = frozenset({"tpcdi", "tpcds_obt"})
OUTPUT_STAMP_FIELDS = (ENTRIES_FIELD, EVIDENCE_CLASS_FIELD)
AGREEMENT_FIELDS = (
    "benchmark",
    "scale_factor",
    "seed",
    "options",
    "generator_backend_version",
    "parts",
    "boundary_case",
    *OUTPUT_STAMP_FIELDS,
)


class PartSetError(DatagenBackendError):
    pass


@dataclass(frozen=True)
class PartSelection:
    parts: int
    first: int
    last: int

    @property
    def selected(self) -> tuple[int, ...]:
        return tuple(range(self.first, self.last + 1))

    @property
    def label(self) -> str:
        return str(self.first) if self.first == self.last else f"{self.first}-{self.last}"

    @property
    def stamp_name(self) -> str:
        return f"_datagen_manifest.part-{self.label}-of-{self.parts}.json"


def parse_part_spec(spec: str) -> PartSelection:
    matched = PART_SPEC.match(spec.strip())
    if matched is None:
        raise PartSetError(f"Invalid --datagen-part {spec!r}: expected K/N or A-B/N (for example 2/8 or 1-4/8)")
    first = int(matched.group(1))
    last = int(matched.group(2) or first)
    parts = int(matched.group(3))
    if parts < 2:
        raise PartSetError(f"Invalid --datagen-part {spec!r}: the part count must be at least 2")
    if not 1 <= first <= last <= parts:
        raise PartSetError(f"Invalid --datagen-part {spec!r}: parts must satisfy 1 <= A <= B <= {parts}")
    return PartSelection(parts=parts, first=first, last=last)


def part_stamp_paths(output_dir: Path) -> list[Path]:
    return sorted(output_dir.glob(PART_STAMP_GLOB)) if output_dir.is_dir() else []


def _boundary_case(module: Any, benchmark: str, parts: int, scale_factor: float) -> dict[str, str] | None:
    case = f"parts/{parts}/{scale_factor:g}"
    digest = dict(module.output_contract_manifest(benchmark)).get(case)
    return None if digest is None else {"case": case, "digest": digest}


def _require_splittable(module: Any, benchmark: str, scale_factor: float, parts: int) -> None:
    if benchmark in UNSPLITTABLE_BENCHMARKS:
        raise PartSetError(
            f"--datagen-part cannot split {benchmark}: it is generated as source files, not delimited tables"
        )
    try:
        module.part_ranges(benchmark, scale_factor, parts, {})
    except ValueError as exc:
        raise PartSetError(f"--datagen-part cannot split {benchmark}: {exc}") from exc


def generate_part_slice(
    benchmark: str,
    scale_factor: float,
    output_dir: Path,
    selection: PartSelection,
    *,
    seed: int | None = None,
    requested_backend: str | None = None,
) -> Path:
    key = benchmark.strip().lower()
    backend = resolve_datagen_backend(key, requested_backend, scale_factor=scale_factor).backend
    if backend != "native":
        raise PartSetError(
            f"--datagen-part requires the native datagen backend, but {key} resolves to {backend}; "
            "omit --datagen-backend or pass --datagen-backend native"
        )
    module = load_benchbox_datagen()
    _require_splittable(module, key, float(scale_factor), selection.parts)
    output_dir.mkdir(parents=True, exist_ok=True)
    _remove_overlapping_stamps(output_dir, selection)
    try:
        generation = write_native_tables(
            key,
            scale_factor,
            output_dir,
            seed=seed,
            parts=PartRequest(selection.parts, selection.selected),
        )
    except DatagenBackendError:
        raise
    except ValueError as exc:
        raise PartSetError(f"--datagen-part {selection.label}/{selection.parts} failed: {exc}") from exc
    files = [
        {
            "table": table,
            "file": segment.path.name,
            "part": shard or 1,
            "rows": segment.rows,
            "bytes": segment.size_bytes,
            "sha256": file_sha256(segment.path),
        }
        for table, entries in generation.part_files.items()
        for shard, segment in entries
    ]
    stamp = {
        "stamp_version": PART_STAMP_VERSION,
        "benchmark": key,
        "scale_factor": float(scale_factor),
        "seed": seed,
        "options": {},
        "generator_backend": NATIVE_BACKEND_NAME,
        "generator_backend_version": generation.version,
        "parts": selection.parts,
        "selected_parts": list(selection.selected),
        "boundary_case": _boundary_case(module, key, selection.parts, float(scale_factor)),
        **generation.output_stamp,
        "files": files,
    }
    target = output_dir / selection.stamp_name
    staging = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    staging.write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
    staging.replace(target)
    return target


def _remove_overlapping_stamps(output_dir: Path, selection: PartSelection) -> None:
    wanted = set(selection.selected)
    for path in part_stamp_paths(output_dir):
        matched = PART_STAMP_NAME.match(path.name)
        if matched is None or int(matched.group(3)) != selection.parts:
            continue
        first = int(matched.group(1))
        if wanted & set(range(first, int(matched.group(2) or first) + 1)):
            path.unlink()


def part_stamps_digest(output_dir: Path) -> str:
    return _stamps_digest(_stamp_bytes(output_dir))


def _stamp_bytes(output_dir: Path) -> list[tuple[str, bytes]]:
    return [(path.name, path.read_bytes()) for path in part_stamp_paths(output_dir)]


def _stamps_digest(stamps: list[tuple[str, bytes]]) -> str:
    digest = hashlib.sha256()
    for name, raw in stamps:
        digest.update(name.encode("utf-8"))
        digest.update(raw)
    return digest.hexdigest()


def require_verified_part_set(output_dir: Path) -> None:
    stamps = part_stamp_paths(output_dir)
    if not stamps:
        return
    manifest_path = output_dir / MANIFEST_FILENAME
    recorded = None
    if manifest_path.is_file():
        recorded = (json.loads(manifest_path.read_text(encoding="utf-8")).get("part_set") or {}).get("stamps_digest")
    if recorded != part_stamps_digest(output_dir):
        raise PartSetError(
            f"{output_dir} holds datagen part stamps ({len(stamps)} files) but no verified full manifest for them; "
            f"run `benchbox datagen --verify-parts {output_dir}` once every part is present"
        )


def _read_stamps(
    output_dir: Path, problems: list[str]
) -> tuple[list[tuple[Path, dict[str, Any]]], list[tuple[str, bytes]]]:
    stamps = []
    raw_stamps = []
    for path in part_stamp_paths(output_dir):
        try:
            raw = path.read_bytes()
            stamp = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name} is unreadable: {exc}")
            continue
        raw_stamps.append((path.name, raw))
        if stamp.get("stamp_version") != PART_STAMP_VERSION or PART_STAMP_NAME.match(path.name) is None:
            problems.append(f"{path.name} is not a part stamp this release understands")
            continue
        stamps.append((path, stamp))
    return stamps, raw_stamps


def _agreement_problems(stamps: list[tuple[Path, dict[str, Any]]]) -> list[str]:
    problems = []
    for name in AGREEMENT_FIELDS:
        seen: dict[str, list[str]] = defaultdict(list)
        for path, stamp in stamps:
            seen[json.dumps(stamp.get(name), sort_keys=True)].append(path.name)
        if len(seen) > 1:
            detail = "; ".join(f"{value} in {', '.join(names)}" for value, names in sorted(seen.items()))
            problems.append(f"stamps disagree on {name}: {detail}")
    return problems


def _coverage_problems(stamps: list[tuple[Path, dict[str, Any]]], parts: int) -> list[str]:
    owners: dict[int, list[str]] = defaultdict(list)
    for path, stamp in stamps:
        for part in stamp["selected_parts"]:
            owners[part].append(path.name)
    problems = [f"part {part} of {parts} is missing" for part in range(1, parts + 1) if part not in owners]
    problems += [f"part {part} is stamped by {', '.join(names)}" for part, names in owners.items() if len(names) > 1]
    problems += [f"part {part} is outside 1..{parts}" for part in owners if not 1 <= part <= parts]
    return problems


def _file_problems(output_dir: Path, stamps: list[tuple[Path, dict[str, Any]]]) -> list[str]:
    problems = []
    for path, stamp in stamps:
        for entry in stamp["files"]:
            target = output_dir / entry["file"]
            if not target.is_file():
                problems.append(f"{entry['file']} listed by {path.name} is missing")
            elif target.stat().st_size != entry["bytes"]:
                problems.append(
                    f"{entry['file']} has {target.stat().st_size} bytes but {path.name} recorded {entry['bytes']}"
                )
            elif (actual := file_sha256(target)) != entry["sha256"]:
                problems.append(
                    f"{entry['file']} content mismatch: sha256 {actual[:12]} but {path.name} recorded "
                    f"{entry['sha256'][:12]}"
                )
    return problems


def _row_problems(module: Any, reference: dict[str, Any], stamps: list[tuple[Path, dict[str, Any]]]) -> list[str]:
    summed: dict[str, int] = defaultdict(int)
    for _, stamp in stamps:
        for entry in stamp["files"]:
            summed[entry["table"]] += entry["rows"]
    expected = dict(module.row_counts(reference["benchmark"], reference["scale_factor"], options=reference["options"]))
    problems = [
        f"{table} parts sum to {summed.get(table, 0)} rows but the library defines {rows}"
        for table, rows in expected.items()
        if summed.get(table, 0) != rows
    ]
    problems += [f"{table} is not a table of {reference['benchmark']}" for table in summed if table not in expected]
    return problems


def _boundary_problems(module: Any, reference: dict[str, Any]) -> list[str]:
    parts, scale = reference["parts"], reference["scale_factor"]
    installed = _boundary_case(module, reference["benchmark"], parts, scale)
    if installed == reference["boundary_case"]:
        return []
    return [
        f"boundary case {installed['case'] if installed else f'parts/{parts}/{scale:g}'} differs: "
        f"stamped {reference['boundary_case']}, installed benchbox-datagen {module.__version__} has {installed}"
    ]


def verify_part_set(output_dir: Path) -> Path:
    problems: list[str] = []
    stamps, raw_stamps = _read_stamps(output_dir, problems)
    if not stamps and not problems:
        raise PartSetError(f"No datagen part stamps found in {output_dir}")
    if stamps:
        module = load_benchbox_datagen()
        reference = stamps[0][1]
        problems += _agreement_problems(stamps)
        problems += _coverage_problems(stamps, reference["parts"])
        problems += _file_problems(output_dir, stamps)
        if not problems:
            problems += _row_problems(module, reference, stamps)
            problems += _boundary_problems(module, reference)
    if not problems and _stamp_bytes(output_dir) != raw_stamps:
        problems.append("part stamps changed while verifying; run --verify-parts again once every node has finished")
    if problems:
        raise PartSetError(f"Part set in {output_dir} failed verification:\n  - " + "\n  - ".join(problems))
    return _write_full_manifest(output_dir, stamps, _stamps_digest(raw_stamps))


def _write_full_manifest(output_dir: Path, stamps: list[tuple[Path, dict[str, Any]]], stamps_digest: str) -> Path:
    reference = stamps[0][1]
    benchmark, scale, seed, parts = (reference[name] for name in ("benchmark", "scale_factor", "seed", "parts"))
    version = reference["generator_backend_version"]
    output_stamp = {name: reference[name] for name in OUTPUT_STAMP_FIELDS if name in reference}
    entries = sorted(
        (entry for _, stamp in stamps for entry in stamp["files"]),
        key=lambda entry: (entry["table"], entry["part"]),
    )
    configuration = {"seed": seed} if seed is not None else None
    manifest = DataGenerationManifest(
        output_dir=output_dir,
        benchmark=benchmark,
        scale_factor=scale,
        parallel=parts,
        seed=seed,
        extra_metadata={
            "row_counts_source": "measured",
            "native_parts": parts,
            "part_set": {"parts": parts, "stamps_digest": stamps_digest},
            **_benchmark_metadata(benchmark, scale, entries),
            **output_stamp,
            **(
                {
                    "native_seed": seed,
                    "data_generation_configuration": configuration,
                    "data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        configuration,
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=version,
                        scale_factor=scale,
                        output_stamp=output_stamp or None,
                    ),
                }
                if seed is not None
                else {}
            ),
        },
        formats=["tbl"],
        generator_backend=NATIVE_BACKEND_NAME,
        generator_backend_version=version,
    )
    for entry in entries:
        manifest.add_entry(
            entry["table"],
            output_dir / entry["file"],
            row_count=entry["rows"],
            size_bytes=entry["bytes"],
            sha256=entry["sha256"],
        )
    return manifest.write()


def _benchmark_metadata(benchmark: str, scale: float, files: list[dict[str, Any]]) -> dict[str, Any]:
    if benchmark != "tpcds":
        return {}
    from benchbox.core.tpcds.compliance import validate_tpcds_scale

    compliance = validate_tpcds_scale(scale)
    return {
        "compliance_class": getattr(compliance, "value", str(compliance)),
        "table_count": len({entry["table"] for entry in files}),
        "excluded_tables": ["dbgen_version"],
    }


__all__ = [
    "PartSelection",
    "PartSetError",
    "generate_part_slice",
    "parse_part_spec",
    "part_stamp_paths",
    "require_verified_part_set",
    "verify_part_set",
]
