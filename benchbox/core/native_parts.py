from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from benchbox.core.native_dialects import native_entry_metadata
from benchbox.core.native_organization import pop_data_organization_config
from benchbox.core.native_table_parts import (
    PartSetError,
    PartUsageError,
    check_staged_file,
    check_table_request,
    check_table_types,
    commit_part_tables,
    committed_tables,
    stage_table_part,
    staged_file_is_healthy,
)
from benchbox.core.part_source import check_generator_settings, resolve_generator_settings, source_metadata
from benchbox.utils.compression import (
    DEFAULT_OUTPUT_COMPRESSION_TYPE,
    BaseCompressor,
    CompressionError,
    CompressionManager,
)
from benchbox.utils.datagen_backend import (
    FLIGHTDATA_SYNTHETIC_BELOW_SCALE_FACTOR,
    NATIVE_BACKEND_NAME,
    resolve_datagen_backend,
)
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD, cache_staleness, new_output_stamp
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    DataGenerationManifest,
    compute_entry_size,
    file_sha256,
    manifest_entry_path,
    recorded_sha256,
    verify_file_digests,
)
from benchbox.utils.native_datagen import (
    DELIMITED_EXTENSIONS,
    NativeLibraryRequest,
    NativeTableFile,
    PartRequest,
    add_native_file_entry,
    load_benchbox_datagen,
    native_source_metadata,
    write_native_tables,
)
from benchbox.utils.part_publication import (
    part_manifest,
    part_stamp_paths,
    pending_replacement,
    publication_lock,
    publish_json,
)

PART_STAMP_VERSION = 1
PART_STAMP_NAME = re.compile(r"^_datagen_manifest\.part-(\d+)-of-(\d+)\.json$")
PART_SPEC = re.compile(r"^(\d+)(?:-(\d+))?/(\d+)$")
SUPPORTED_PART_SETS = frozenset(
    {
        "tpch",
        "tpcds",
        "ssb",
        "tpch_skew",
        "h2odb",
        "vector_search",
        "coffeeshop",
        "clickbench",
        "joinorder_synthetic",
        "amplab",
        "tsbs_devops",
        "flightdata",
    }
)
OUTPUT_STAMP_FIELDS = (ENTRIES_FIELD, EVIDENCE_CLASS_FIELD)
TABLE_STAMP_FIELDS = ("table_format", "compression")
OPTIONAL_STAMP_FIELDS = (*OUTPUT_STAMP_FIELDS, *TABLE_STAMP_FIELDS)
AGREEMENT_FIELDS = (
    "benchmark",
    "scale_factor",
    "seed",
    "options",
    "generator_backend_version",
    "parts",
    "boundary_case",
    *OPTIONAL_STAMP_FIELDS,
)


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

    def stamp_name(self, part: int) -> str:
        return f"_datagen_manifest.part-{part}-of-{self.parts}.json"


def parse_part_spec(spec: str) -> PartSelection:
    matched = PART_SPEC.match(spec.strip())
    if matched is None:
        raise PartUsageError(f"Invalid --datagen-part {spec!r}: expected K/N or A-B/N (for example 2/8 or 1-4/8)")
    first = int(matched.group(1))
    last = int(matched.group(2) or first)
    parts = int(matched.group(3))
    if parts < 2:
        raise PartUsageError(f"Invalid --datagen-part {spec!r}: the part count must be at least 2")
    if not 1 <= first <= last <= parts:
        raise PartUsageError(f"Invalid --datagen-part {spec!r}: parts must satisfy 1 <= A <= B <= {parts}")
    return PartSelection(parts=parts, first=first, last=last)


def _boundary_case(module: Any, benchmark: str, parts: int, scale_factor: float) -> dict[str, str] | None:
    case = f"parts/{parts}/{scale_factor:g}"
    digest = dict(module.output_contract_manifest(benchmark)).get(case)
    return None if digest is None else {"case": case, "digest": digest}


def _refuse_unsupported_set(key: str, scale: float) -> None:
    if key == "nyctaxi":
        raise PartUsageError(
            "--datagen-part cannot split nyctaxi: it downloads source files; generate it in one run instead"
        )
    if key not in SUPPORTED_PART_SETS:
        raise PartUsageError(f"--datagen-part cannot split {key}: verified loading is not supported")
    if key == "flightdata" and scale >= FLIGHTDATA_SYNTHETIC_BELOW_SCALE_FACTOR:
        raise PartUsageError("--datagen-part requires synthetic FlightData below scale 0.1, not BTS downloads")


def _text_compression(codec: str | None, level: int | None) -> dict[str, Any] | None:
    if codec in (None, "none"):
        return None
    compression = {"enabled": True, "type": codec, "level": level}
    _text_compressor(compression)
    return compression


def _text_compressor(compression: Any) -> BaseCompressor:
    codec = compression.get("type") if isinstance(compression, Mapping) else compression
    if codec != "zstd":
        raise PartUsageError(f"--datagen-part writes delimited files uncompressed or with zstd, not {codec}")
    try:
        return CompressionManager().get_compressor(codec, level=compression["level"])
    except (CompressionError, KeyError, TypeError, ValueError) as exc:
        raise PartUsageError(f"Unsupported compression for delimited parts: {exc}") from exc


def _identity(
    module: Any,
    key: str,
    scale: float,
    parts: int,
    seed: int | None,
    options: dict[str, Any],
    table_format: str | None = None,
    compression: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "stamp_version": PART_STAMP_VERSION,
        "benchmark": key,
        "scale_factor": scale,
        "seed": seed,
        "options": options,
        "generator_backend": NATIVE_BACKEND_NAME,
        "generator_backend_version": str(module.__version__),
        "parts": parts,
        "boundary_case": _boundary_case(module, key, parts, scale),
        **new_output_stamp(key, scale),
        **({"table_format": table_format} if table_format else {}),
        **({"compression": compression} if compression else {}),
    }


def _file_plan(module: Any, identity: dict[str, Any]) -> dict[int, dict[str, dict[str, Any]]]:
    key, count, table_format = identity["benchmark"], identity["parts"], identity.get("table_format")
    try:
        ranges = module.part_ranges(key, identity["scale_factor"], count, identity["options"])
    except (ValueError, OverflowError) as exc:
        raise PartUsageError(f"--datagen-part cannot split {key}: {exc}") from exc
    compression = None if table_format else identity.get("compression")
    suffix = _text_compressor(compression).get_file_extension() if compression else ""
    plan: dict[int, dict[str, dict[str, Any]]] = {part: {} for part in range(1, count + 1)}
    for table, bounds in ranges.items():
        split = any(end for _, end in bounds[1:])
        for part, (start, end) in enumerate(bounds, 1):
            if not split and part != 1:
                continue
            name = table if table_format else table + DELIMITED_EXTENSIONS[key] + (f".{part}" if split else "") + suffix
            plan[part][name] = {"table": table, "part": part, "range": [start, end]}
    return plan


def _entry_name(entry: dict[str, Any], table_format: str | None) -> str:
    return entry["table"] if table_format else entry["file"]


def _without_paths(stamp: dict[str, Any]) -> dict[str, Any]:
    return {**stamp, "files": [{k: v for k, v in entry.items() if k != "file"} for entry in stamp["files"]]}


def _check_directory(directory: Path, identity: dict[str, Any]) -> dict[int, dict[str, Any]]:
    problems: list[str] = []
    stamps, _ = _read_stamps(directory, problems)
    if problems:
        raise PartSetError("; ".join(problems))
    fields = identity.keys() | set(TABLE_STAMP_FIELDS)
    if any(any(stamp.get(k) != identity.get(k) for k in fields) for _, stamp in stamps):
        raise PartSetError(f"Conflicting part-set identity in {directory}; use a fresh directory")
    manifest = directory / MANIFEST_FILENAME
    if manifest.exists() or manifest.is_symlink():
        if not stamps or manifest.is_symlink() or not part_manifest(manifest):
            raise PartSetError(f"Refusing to overwrite existing dataset in {directory}")
    return {stamp["selected_parts"][0]: stamp for _, stamp in stamps}


def _matching(path: Path, entry: dict[str, Any]) -> bool:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise PartSetError(f"Unsafe part file: {path}")
    return path.is_file() and path.stat().st_size == entry["bytes"] and file_sha256(path) == entry["sha256"]


def _missing_files(directory: Path, expected: dict[str, Any], stamp: dict[str, Any] | None) -> list[str]:
    if stamp is None:
        return list(expected)
    _check_ownership(stamp, expected)
    if table_format := stamp.get("table_format"):
        return [_entry_name(e, table_format) for e in stamp["files"] if not staged_file_is_healthy(directory, e)]
    return [entry["file"] for entry in stamp["files"] if not _matching(directory / entry["file"], entry)]


def _stage_missing_tables(
    directory: Path, identity: dict[str, Any], missing: dict[int, list[str]], plan: dict[int, dict[str, Any]]
) -> dict[tuple[int, str], dict[str, Any]]:
    owners: dict[str, int] = defaultdict(int)
    for tables in plan.values():
        for table in tables:
            owners[table] += 1
    return {
        (part, table): stage_table_part(directory, identity, plan[part][table], split=owners[table] > 1)
        for part, tables in missing.items()
        for table in tables
    }


def _publish_table_part(directory: Path, target: Path, previous: dict[str, Any] | None, stamp: dict[str, Any]) -> None:
    if previous is not None:
        if _without_paths(previous) != _without_paths(stamp):
            raise PartSetError(f"Regenerated output differs from {target.name}; refusing replacement")
        files = [
            old if staged_file_is_healthy(directory, old) else new
            for old, new in zip(previous["files"], stamp["files"], strict=True)
        ]
        stamp = {**stamp, "files": files}
    if stamp != previous:
        publish_json(target, stamp)


def _generate_missing(
    staging: Path, identity: dict[str, Any], missing: dict[int, list[str]], plan: dict[int, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    groups: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for part, names in missing.items():
        if names:
            groups[tuple(sorted(plan[part][name]["table"] for name in names))].append(part)
    compression = identity.get("compression")
    codec = {"codec": compression["type"], "level": _text_compressor(compression).level} if compression else None
    result = {}
    for tables, selected in groups.items():
        generation = write_native_tables(
            NativeLibraryRequest(
                identity["benchmark"],
                identity["scale_factor"],
                identity["options"],
                identity["seed"],
                compression=codec,
            ),
            staging,
            tables=tables,
            parts=PartRequest(identity["parts"], selected),
        )
        for table, entries in generation.part_files.items():
            for shard, segment in entries:
                name, part = segment.path.name, shard or 1
                if name not in missing.get(part, ()) or plan[part][name]["table"] != table:
                    raise PartSetError(f"Unexpected part file {name}")
                if not segment.sha256:
                    raise PartSetError(f"Generator did not report a digest for {name}")
                result[name] = {
                    **plan[part][name],
                    "file": name,
                    "rows": segment.rows,
                    "bytes": segment.size_bytes,
                    "sha256": segment.sha256,
                }
    if set(result) != {name for names in missing.values() for name in names}:
        raise PartSetError("Generator did not produce the requested part files")
    return result


def _publish_part(
    directory: Path,
    staging: Path,
    target: Path,
    previous: dict[str, Any] | None,
    stamp: dict[str, Any],
    generated: dict[str, Any],
) -> None:
    if previous is not None and previous != stamp:
        raise PartSetError(f"Regenerated output differs from {target.name}; refusing replacement")
    if previous is None:
        for entry in stamp["files"]:
            path = directory / entry["file"]
            if path.exists() or path.is_symlink():
                raise PartSetError(f"Refusing to overwrite unstamped file {path}")
        publish_json(target, stamp)
    for entry in stamp["files"]:
        name = entry["file"]
        if name in generated and not _matching(directory / name, entry):
            (staging / name).replace(directory / name)


def generate_part_slice(
    benchmark: str,
    scale_factor: float,
    output_dir: Path,
    selection: PartSelection,
    *,
    seed: int | None = None,
    options: Mapping[str, Any] | None = None,
    requested_backend: str | None = None,
    table_format: str | None = None,
    compression: str | None = None,
    compression_level: int | None = None,
) -> Path:
    if pop_data_organization_config({}, __name__) is not None:
        raise PartUsageError("--datagen-part cannot guarantee global order; generate the full organized table instead")
    codec: str | dict[str, Any] | None
    if table_format is None:
        codec = _text_compression(compression, compression_level)
    else:
        codec = compression or DEFAULT_OUTPUT_COMPRESSION_TYPE
        check_table_request(table_format, codec, compression_level)
    key = benchmark.strip().lower()
    _refuse_unsupported_set(key, scale_factor)
    seed, native_options = resolve_generator_settings(key, float(scale_factor), seed, options or {})
    backend = resolve_datagen_backend(key, requested_backend, scale_factor=scale_factor).backend
    if backend != "native":
        raise PartUsageError(f"--datagen-part requires the native datagen backend, but {key} resolves to {backend}")
    module = load_benchbox_datagen()
    identity = _identity(module, key, float(scale_factor), selection.parts, seed, native_options, table_format, codec)
    plan = _file_plan(module, identity)
    if table_format is not None:
        check_table_types(identity, sorted({table for part in plan.values() for table in part}))
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with publication_lock(output_dir, wait=True):
        if pending_replacement(output_dir):
            raise PartSetError("Interrupted part replacement: run replace-part-set --recover first")
        output_dir.mkdir(exist_ok=True)
        prior = _check_directory(output_dir, identity)
        attempt = TemporaryDirectory(dir=output_dir, prefix=".part-attempt-")
    with attempt as work:
        staging = Path(work)
        missing = {p: _missing_files(output_dir, plan[p], prior.get(p)) for p in selection.selected}
        staged = _stage_missing_tables(output_dir, identity, missing, plan) if table_format else {}
        generated = {} if table_format else _generate_missing(staging, identity, missing, plan)
        with publication_lock(output_dir, wait=True):
            current = _check_directory(output_dir, identity)
            for p in selection.selected:
                files = {_entry_name(e, table_format): e for e in prior.get(p, {}).get("files", [])}
                files.update((name, staged[p, name] if table_format else generated[name]) for name in missing[p])
                stamp = {**identity, "selected_parts": [p], "files": [files[name] for name in sorted(files)]}
                target = output_dir / selection.stamp_name(p)
                if table_format:
                    _publish_table_part(output_dir, target, current.get(p), stamp)
                else:
                    _publish_part(output_dir, staging, target, current.get(p), stamp, generated)
    return output_dir / selection.stamp_name(selection.first)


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


def require_verified_part_set(
    output_dir: Path, *, manifest: dict[str, Any] | None = None, verify_digests: bool = False
) -> bool:
    if pending_replacement(output_dir):
        raise PartSetError("Interrupted part replacement: run replace-part-set --recover first")
    target = output_dir / MANIFEST_FILENAME
    if manifest is None:
        manifest = part_manifest(target)
    elif "part_set" not in manifest:
        manifest = None
    problems: list[str] = []
    records, raw = _read_stamps(output_dir, problems)
    if not records and not problems and not manifest and not next(output_dir.glob(".part-attempt-*"), None):
        return False
    record = manifest.get("part_set") if manifest else None
    if (
        problems
        or not records
        or not isinstance(record, dict)
        or target.is_symlink()
        or record.get("stamps_digest") != _stamps_digest(raw)
    ):
        raise PartSetError(
            f"{output_dir} holds datagen part stamps ({len(records) + len(problems)} files) "
            "but no verified full manifest for them; "
            f"run `benchbox datagen --verify-parts {output_dir}` once every part is present"
        )
    if damaged := _file_problems(output_dir, records, hash_contents=False):
        raise PartSetError(
            f"Part-set files changed: {'; '.join(damaged)}; retry the affected parts and run --verify-parts"
        )
    expected = _manifest_document(output_dir, records, record["stamps_digest"])
    if manifest != {**expected, "created_at": manifest.get("created_at")}:
        raise PartSetError("The stored manifest no longer matches its stamps; run --verify-parts")
    if verify_digests:
        _verify_stamped_digests(output_dir, records)
    return True


def _check_stamp(path: Path, stamp: Any) -> None:
    match = PART_STAMP_NAME.fullmatch(path.name)
    if not match or not isinstance(stamp, dict) or stamp.get("stamp_version") != PART_STAMP_VERSION:
        raise ValueError("not a part stamp this release understands")
    index, count = map(int, match.groups())
    if not 1 <= index <= count or count < 2 or stamp.get("selected_parts") != [index]:
        raise ValueError("invalid part ownership")
    if type(stamp.get("parts")) is not int or stamp["parts"] != count:
        raise ValueError("stamps disagree on parts with filename")
    scale = stamp.get("scale_factor")
    if type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0:
        raise ValueError("invalid scale factor")
    if not set(AGREEMENT_FIELDS).difference(OPTIONAL_STAMP_FIELDS).issubset(stamp):
        raise ValueError("missing part identity")
    if not isinstance(stamp.get("benchmark"), str) or not isinstance(stamp.get("files"), list):
        raise ValueError("invalid benchmark or files")
    if not isinstance(stamp["options"], dict) or type(stamp["seed"]) not in (int, type(None)):
        raise ValueError("invalid generator options or seed")
    for entry in stamp["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            raise ValueError("invalid file entry")
        if not recorded_sha256(entry) or any(type(entry.get(k)) is not int or entry[k] < 0 for k in ("bytes", "rows")):
            raise ValueError("invalid file digest, size or row count")


def _check_ownership(stamp: dict[str, Any], expected: dict[str, Any]) -> None:
    entries, table_format = stamp["files"], stamp.get("table_format")
    if table_format and any(not isinstance(entry.get("table"), str) for entry in entries):
        raise PartSetError(f"Missing, duplicate or unexpected files for part {stamp['selected_parts'][0]}")
    if len(entries) != len(expected) or {_entry_name(e, table_format) for e in entries} != set(expected):
        raise PartSetError(f"Missing, duplicate or unexpected files for part {stamp['selected_parts'][0]}")
    for entry in entries:
        if any(entry.get(k) != v for k, v in expected[_entry_name(entry, table_format)].items()):
            raise PartSetError(f"Invalid table, owner or boundary for {entry['file']}")
        if table_format:
            check_staged_file(entry)


def _read_stamps(
    output_dir: Path, problems: list[str]
) -> tuple[list[tuple[Path, dict[str, Any]]], list[tuple[str, bytes]]]:
    stamps = []
    raw_stamps = []
    for path in part_stamp_paths(output_dir):
        try:
            if path.is_symlink():
                raise ValueError("symlinked part stamp")
            raw = path.read_bytes()
            stamp = json.loads(raw.decode("utf-8"))
            _check_stamp(path, stamp)
        except (OSError, ValueError, OverflowError) as exc:
            problems.append(f"{path.name} is unreadable: {exc}")
            continue
        raw_stamps.append((path.name, raw))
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
    owners = {stamp["selected_parts"][0] for _, stamp in stamps}
    if len(owners) != parts:
        missing = next((p for p in range(1, parts + 1) if p not in owners), None)
        return [f"part {missing} of {parts} is missing" if missing else "Duplicate parts"]
    return [] if len(stamps) == parts else ["Duplicate parts"]


def _verify_stamped_digests(output_dir: Path, stamps: list[tuple[Path, dict[str, Any]]]) -> None:
    entries = [{"path": entry["file"], "sha256": entry["sha256"]} for _, stamp in stamps for entry in stamp["files"]]
    verify_file_digests({"tables": {"parts": entries}}, output_dir)


def _file_problems(
    output_dir: Path, stamps: list[tuple[Path, dict[str, Any]]], *, hash_contents: bool = True
) -> list[str]:
    problems = []
    for path, stamp in stamps:
        for entry in stamp["files"]:
            try:
                target = manifest_entry_path(output_dir, {"path": entry["file"]})
                size = target.stat().st_size
            except (ValueError, OSError):
                problems.append(f"{entry['file']} listed by {path.name} is missing or unsafe")
                continue
            if size != entry["bytes"]:
                problems.append(f"{entry['file']} has {size} bytes but {path.name} recorded {entry['bytes']}")
            elif stamp.get("table_format") and not staged_file_is_healthy(
                output_dir, entry, hash_contents=hash_contents
            ):
                problems.append(f"content mismatch: {entry['file']} no longer matches its write receipt")
    if hash_contents and not problems and not any(stamp.get("table_format") for _, stamp in stamps):
        try:
            _verify_stamped_digests(output_dir, stamps)
        except (OSError, ValueError) as exc:
            problems.append(f"content mismatch: {exc}")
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
    if reference["benchmark"] not in SUPPORTED_PART_SETS:
        return ["unsupported benchmark"]
    installed = _boundary_case(module, reference["benchmark"], parts, scale)
    if installed == reference["boundary_case"]:
        return []
    return [
        f"boundary case {installed['case'] if installed else f'parts/{parts}/{scale:g}'} differs: "
        f"stamped {reference['boundary_case']}, installed benchbox-datagen {module.__version__} has {installed}"
    ]


def verify_part_set(output_dir: Path, *, locked: bool = False) -> Path:
    with nullcontext() if locked else publication_lock(output_dir):
        if not locked and pending_replacement(output_dir):
            raise PartSetError("Interrupted part replacement: run replace-part-set --recover first")
        return _verify_locked(output_dir, publish=not locked)


def _verification_identity(module: Any, reference: dict[str, Any]) -> dict[str, Any]:
    benchmark, scale = reference["benchmark"], reference["scale_factor"]
    _refuse_unsupported_set(benchmark, scale)
    check_generator_settings(benchmark, reference["seed"], reference["options"])
    expected = _identity(
        module,
        benchmark,
        scale,
        reference["parts"],
        reference["seed"],
        reference["options"],
        reference.get("table_format"),
        reference.get("compression"),
    )
    writer = reference["generator_backend_version"]
    installed = expected["generator_backend_version"]
    if writer != installed:
        if (
            not isinstance(writer, str)
            or not re.fullmatch(r"\d+\.\d+\.\d+", installed)
            or not re.fullmatch(r"\d+\.\d+\.\d+", writer)
            or writer.rpartition(".")[0] != installed.rpartition(".")[0]
            or cache_staleness(benchmark, reference, scale=scale, release=installed)
        ):
            raise PartSetError(f"Cannot verify parts from benchbox-datagen {writer} with {installed}")
        expected["generator_backend_version"] = writer
        expected[EVIDENCE_CLASS_FIELD] = reference[EVIDENCE_CLASS_FIELD]
    return expected


def _verify_locked(output_dir: Path, *, publish: bool) -> Path:
    problems: list[str] = []
    stamps, raw_stamps = _read_stamps(output_dir, problems)
    if not stamps and not problems:
        raise PartSetError(f"No datagen part stamps found in {output_dir}")
    if stamps:
        module = load_benchbox_datagen()
        reference = stamps[0][1]
        problems += _agreement_problems(stamps)
        problems += _coverage_problems(stamps, reference["parts"])
        if not problems:
            problems += _boundary_problems(module, reference)
        if not problems:
            expected = _verification_identity(module, reference)
            if table_format := reference.get("table_format"):
                check_table_request(table_format, reference["compression"])
            if any(any(s.get(k) != v or k not in s for k, v in expected.items()) for _, s in stamps):
                raise PartSetError("Part identity differs from installed contract or generator")
            plan = _file_plan(module, expected)
            for _, stamp in stamps:
                _check_ownership(stamp, plan[stamp["selected_parts"][0]])
            problems += _file_problems(output_dir, stamps)
        if not problems:
            problems += _row_problems(module, reference, stamps)
    if not problems and _stamp_bytes(output_dir) != raw_stamps:
        problems.append("part stamps changed while verifying; run --verify-parts again once every node has finished")
    if problems:
        raise PartSetError(f"Part set in {output_dir} failed verification:\n  - " + "\n  - ".join(problems))
    target = output_dir / MANIFEST_FILENAME
    existing = part_manifest(target)
    if target.is_symlink() or (target.exists() and not existing):
        raise PartSetError(f"Refusing to overwrite unrelated manifest: {target}")
    if table_format := stamps[0][1].get("table_format"):
        if not publish:
            raise PartSetError(
                f"{output_dir} holds {table_format} tables, which record their location and cannot be moved; "
                "rerun the affected --datagen-part in place and then --verify-parts"
            )
        commit_part_tables(output_dir, table_format, [entry for _, stamp in stamps for entry in stamp["files"]])
    document = _manifest_document(output_dir, stamps, _stamps_digest(raw_stamps))
    if existing and existing == {**document, "created_at": existing.get("created_at")}:
        return target
    if not publish:
        raise PartSetError(f"Offline replacement requires a verified manifest; run --verify-parts {output_dir} first")
    return publish_json(target, document)


def _manifest_document(
    output_dir: Path, stamps: list[tuple[Path, dict[str, Any]]], stamps_digest: str
) -> dict[str, Any]:
    reference = stamps[0][1]
    benchmark, scale, seed, parts = (reference[name] for name in ("benchmark", "scale_factor", "seed", "parts"))
    version = reference["generator_backend_version"]
    output_stamp = {name: reference[name] for name in OUTPUT_STAMP_FIELDS if name in reference}
    table_format = reference.get("table_format")
    entries = sorted(
        (entry for _, stamp in stamps for entry in stamp["files"]),
        key=lambda entry: (entry["table"], entry["part"]),
    )
    tables = committed_tables(output_dir, table_format, entries) if table_format else {}
    options = reference["options"]
    configuration = {"seed": seed} if seed is not None else {}
    if options:
        configuration["options"] = options
    manifest = DataGenerationManifest(
        output_dir=output_dir,
        benchmark=benchmark,
        scale_factor=scale,
        compression=None if table_format else reference.get("compression"),
        parallel=parts,
        seed=seed,
        extra_metadata={
            "row_counts_source": "measured",
            "native_parts": parts,
            "part_set": {
                "parts": parts,
                "stamps_digest": stamps_digest,
                **({"table_format": table_format, "tables": tables} if table_format else {}),
            },
            **_benchmark_metadata(benchmark, scale, entries),
            **source_metadata(benchmark, scale, options, version, output_stamp),
            **native_source_metadata(
                benchmark, scale, version, output_stamp, configuration, options_in_identity=benchmark != "tpch_skew"
            ),
        },
        formats=[table_format or "tbl"],
        generator_backend=NATIVE_BACKEND_NAME,
        generator_backend_version=version,
    )
    for table in tables:
        manifest.add_entry(
            table,
            output_dir / table,
            row_count=sum(entry["rows"] for entry in entries if entry["table"] == table),
            size_bytes=compute_entry_size(output_dir / table),
            format=table_format or "tbl",
            metadata={"compression": reference["compression"]},
        )
    if not table_format:
        for entry in entries:
            add_native_file_entry(
                manifest,
                entry["table"],
                NativeTableFile(output_dir / entry["file"], entry["rows"], entry["bytes"], sha256=entry["sha256"]),
                metadata=native_entry_metadata(benchmark, entry["part"]),
            )
    return manifest.to_dict()


def _benchmark_metadata(benchmark: str, scale: float, files: list[dict[str, Any]]) -> dict[str, Any]:
    if benchmark != "tpcds":
        return {}
    from benchbox.core.tpcds.compliance import native_tpcds_metadata, validate_tpcds_scale

    return native_tpcds_metadata(validate_tpcds_scale(scale), len({entry["table"] for entry in files}))


__all__ = [
    "PartSelection",
    "PartSetError",
    "PartUsageError",
    "generate_part_slice",
    "parse_part_spec",
    "part_stamp_paths",
    "require_verified_part_set",
    "verify_part_set",
]
