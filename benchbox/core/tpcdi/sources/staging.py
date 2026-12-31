from __future__ import annotations

import hashlib
import json
import re
import stat
import sys
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from shutil import rmtree
from tempfile import mkdtemp
from typing import Any
from xml.etree import ElementTree

from benchbox.core.tpcdi.compliance import validate_tpcdi_scale
from benchbox.core.tpcdi.etl.ingest_spec import historical_part_table
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    resolve_installed_package_version,
)
from benchbox.utils.datagen_contract import cache_staleness, new_output_stamp
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, DataGenerationManifest, load_manifest
from benchbox.utils.datagen_version import DATA_GENERATION_VERSION
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER, generation_in_progress, track_generation
from benchbox.utils.native_datagen import load_benchbox_datagen, supports_source_parts
from benchbox.utils.run_deadline import current_run_deadline, run_child

BENCHMARK_ID = "tpcdi"
NATIVE_PROVIDER = NATIVE_BACKEND_NAME
NATIVE_DOWNSAMPLED_PROVIDER = f"{NATIVE_BACKEND_NAME}-downsampled"
_OWNING_PROVIDERS = (NATIVE_PROVIDER, NATIVE_DOWNSAMPLED_PROVIDER, "digen", "digen-downsampled")

REPORT_NAME = "digen_report.txt"
BATCH_DATE_FILE = "BatchDate.txt"
_ACTION_TAG = "{http://www.tpc.org/tpc-di}Action"
REQUIRED_ENTRIES = ("Batch1", "Batch2", "Batch3", REPORT_NAME)
OUTPUT_TAIL_CHARACTERS = 4000

_BATCH_ROW_COUNT = re.compile(r"TotalRecords for Batch([123]): (\d+)")
_REPORT_SCALE = re.compile(r"^Scale Factor: (\d+)\s*$", re.MULTILINE)
_REPORT_REFERENCE_VERSION = re.compile(r"^DIGen Version: (\S+)\s*$", re.MULTILINE)
_REPORT_VOLATILE_LINE = re.compile(r"^(Start Time|End Time|Command options used|Java version):")
_NATIVE_GENERATOR_LINE = re.compile(
    r"Generator: benchbox-datagen (\d+\.\d+\.\d+) \(reproduces DIGen 1\.1\.0 with PDGF v2\.5_#1343_b4177\)"
)
_REPORT_THROUGHPUT = re.compile(r"(TotalRecords all Batches: \d+) .*$")
_FINWIRE_QUARTER = re.compile(r"^FINWIRE\d{4}Q[1-4]")
_HASH_CHUNK_BYTES = 1 << 20
_DEADLINE_CHECK_ACTIONS = 4096


class StagingError(RuntimeError):
    pass


class StagingRunError(StagingError):
    pass


class StagingOutputError(StagingError):
    pass


class StagingTamperedError(StagingError):
    pass


@dataclass(frozen=True)
class SourceReport:
    reference_version: str
    scale_factor: int
    historical_rows: int
    incremental_1_rows: int
    incremental_2_rows: int
    normalised: str

    @property
    def row_counts(self) -> dict[str, int]:
        return {
            "historical": self.historical_rows,
            "incremental_1": self.incremental_1_rows,
            "incremental_2": self.incremental_2_rows,
        }


@dataclass(frozen=True)
class StagingResult:
    output_dir: Path
    scale_factor: int | float
    manifest_path: Path
    manifest_hash: str
    row_counts: dict[str, int]
    provider: str
    library_version: str | None
    file_count: int
    size_bytes: int
    seconds: float
    reused: bool

    def as_record(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "scale_factor": self.scale_factor,
            "output_dir": str(self.output_dir),
            "manifest_path": str(self.manifest_path),
            "manifest_hash": self.manifest_hash,
            "row_counts": dict(self.row_counts),
            "file_count": self.file_count,
            "size_bytes": self.size_bytes,
            "seconds": self.seconds,
            "reused": self.reused,
            "library_version": self.library_version,
        }


def parse_report(text: str) -> SourceReport:
    counts = {int(batch): int(rows) for batch, rows in _BATCH_ROW_COUNT.findall(text)}
    scale = _REPORT_SCALE.search(text)
    version = _REPORT_REFERENCE_VERSION.search(text)
    if set(counts) != {1, 2, 3} or scale is None or version is None:
        raise StagingOutputError(
            f"{REPORT_NAME} does not state the reference generator version, the scale factor and the row counts "
            "of Batch1, Batch2 and Batch3"
        )
    return SourceReport(
        reference_version=version.group(1),
        scale_factor=int(scale.group(1)),
        historical_rows=counts[1],
        incremental_1_rows=counts[2],
        incremental_2_rows=counts[3],
        normalised=normalise_report(text),
    )


def normalise_report(text: str) -> str:
    lines = [
        _REPORT_THROUGHPUT.sub(r"\1", line.rstrip())
        for line in text.splitlines()
        if line.strip() and not _REPORT_VOLATILE_LINE.match(line) and not _NATIVE_GENERATOR_LINE.fullmatch(line)
    ]
    return "\n".join(lines)


def _table_name(file_name: str) -> str:
    stem = file_name.removesuffix(".csv") if file_name.endswith("_audit.csv") else Path(file_name).stem
    if _FINWIRE_QUARTER.match(stem):
        return "FINWIRE_audit" if stem.endswith("_audit") else "FINWIRE"
    return stem


def _file_format(file_name: str) -> str:
    return Path(file_name).suffix.lstrip(".") or "text"


def _check_deadline() -> None:
    deadline = current_run_deadline()
    if deadline is not None:
        deadline.check()


def _count_actions(path: Path) -> int:
    count = 0
    root = None
    try:
        for event, element in ElementTree.iterparse(path, events=("start", "end")):
            if root is None:
                root = element
            if event == "end" and element.tag == _ACTION_TAG:
                count += 1
                root.clear()
                if count % _DEADLINE_CHECK_ACTIONS == 0:
                    _check_deadline()
    except ElementTree.ParseError as error:
        raise StagingOutputError(f"{path} is not well-formed XML: {error}") from None
    return count


def check_payload(output_dir: Path, report: SourceReport, records: Mapping[str, int]) -> None:
    expected = {
        "Batch1": report.historical_rows,
        "Batch2": report.incremental_1_rows,
        "Batch3": report.incremental_2_rows,
    }
    for name, rows in expected.items():
        batch_dir = output_dir / name
        payload = (
            [path for path in sorted(batch_dir.iterdir()) if path.is_file() and not path.name.endswith("_audit.csv")]
            if batch_dir.is_dir()
            else []
        )
        if (
            BATCH_DATE_FILE not in {path.name for path in payload}
            or len(payload) < 2
            or any(path.stat().st_size == 0 for path in payload)
        ):
            raise StagingOutputError(f"{name} in {output_dir} does not hold the data files the generator writes")
        total = sum(records[f"{name}/{path.name}"] for path in payload if path.name != BATCH_DATE_FILE)
        if total != rows:
            raise StagingOutputError(f"{name} in {output_dir} holds {total} records but {REPORT_NAME} states {rows}")


def _digest_file(path: Path, *, is_report: bool) -> tuple[str, int, int]:
    _check_deadline()
    if is_report:
        text = path.read_text(encoding="utf-8", errors="replace")
        normalised = normalise_report(text).encode("utf-8")
        return hashlib.sha256(normalised).hexdigest(), path.stat().st_size, len(text.splitlines())
    digest = hashlib.sha256()
    newlines = 0
    size = 0
    last = b"\n"
    with path.open("rb") as stream:
        while chunk := stream.read(_HASH_CHUNK_BYTES):
            _check_deadline()
            digest.update(chunk)
            newlines += chunk.count(b"\n")
            size += len(chunk)
            last = chunk[-1:]
    lines = newlines + (0 if last == b"\n" else 1)
    if path.suffix == ".xml":
        records = _count_actions(path)
    elif path.name.endswith("_audit.csv"):
        records = max(lines - 1, 0)
    else:
        records = lines
    return digest.hexdigest(), size, records


def _staging_files(output_dir: Path) -> list[Path]:
    ignored = {MANIFEST_FILENAME, GENERATION_IN_PROGRESS_MARKER}
    return sorted(
        (path for path in output_dir.rglob("*") if path.is_file() and path.name not in ignored),
        key=lambda path: path.relative_to(output_dir).as_posix(),
    )


def _scale_token(scale_factor: Any) -> int | float:
    value = float(scale_factor)
    return int(value) if value.is_integer() else value


DOWNSAMPLED_IDENTITY_KEYS = (
    "provider",
    "downsampler_version",
    "seed",
    "target_scale",
    "source_scale_factor",
    "source_data_sha256",
)


def source_data_sha256(manifest: Mapping[str, Any]) -> str:
    listed = sorted(
        (str(entry["path"]), int(entry["size_bytes"]), str(entry.get("checksum")), int(entry["row_count"]))
        for table in manifest.get("tables", {}).values()
        for entries in table.get("formats", {}).values()
        for entry in entries
        if entry["path"] != REPORT_NAME
    )
    return hashlib.sha256(json.dumps(listed, separators=(",", ":")).encode("utf-8")).hexdigest()


def _provenance(source: Mapping[str, Any]) -> dict[str, Any]:
    provider = source.get("provider")
    if provider == NATIVE_PROVIDER:
        parts = source.get("requested_parts", 1)
        return {
            "provider": provider,
            "library_version": source.get("library_version"),
            **({"requested_parts": parts} if parts != 1 else {}),
        }
    return {key: source.get(key) for key in DOWNSAMPLED_IDENTITY_KEYS}


def _identity(
    scale_factor: Any,
    files: list[tuple[str, int, str, int]],
    row_counts: Mapping[str, int],
    provenance: Mapping[str, Any],
) -> str:
    payload = {
        "benchmark": BENCHMARK_ID,
        "scale_factor": _scale_token(scale_factor),
        **provenance,
        "row_counts": dict(row_counts),
        "files": [list(entry) for entry in files],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def write_manifest(
    output_dir: Path,
    scale_factor: Any,
    row_counts: Mapping[str, int],
    source: Mapping[str, Any],
    created_at: str | None = None,
    *,
    check: Callable[[Mapping[str, int]], None] | None = None,
) -> tuple[Path, str, int, int]:
    entries: list[tuple[Path, str, int, int]] = []
    listed: list[tuple[str, int, str, int]] = []
    size_bytes = 0
    for path in _staging_files(output_dir):
        relative = path.relative_to(output_dir).as_posix()
        checksum, size, lines = _digest_file(path, is_report=relative == REPORT_NAME)
        entries.append((path, checksum, size, lines))
        listed.append((relative, 0 if relative == REPORT_NAME else size, checksum, lines))
        size_bytes += size
    if check is not None:
        check({path.relative_to(output_dir).as_posix(): rows for path, _, _, rows in entries})
    manifest_hash = _identity(scale_factor, listed, row_counts, _provenance(source))
    native = source.get("provider") == NATIVE_PROVIDER
    manifest = DataGenerationManifest(
        output_dir=output_dir,
        benchmark=BENCHMARK_ID,
        scale_factor=scale_factor,
        formats=["csv"],
        stamp=False,
        generator_backend=NATIVE_BACKEND_NAME if native else None,
        generator_backend_version=source.get("library_version") if native else None,
        extra_metadata={
            "manifest_hash": manifest_hash,
            "source": {**source, "row_counts": dict(row_counts)},
            **({} if created_at is None else {"created_at": created_at}),
        },
    )
    for path, checksum, size, records in entries:
        relative = path.relative_to(output_dir)
        batch = relative.parts[0] if relative.parts[0].startswith("Batch") and len(relative.parts) > 1 else None
        manifest.add_entry(
            historical_part_table(relative) or _table_name(path.name),
            path,
            row_count=records,
            size_bytes=size,
            checksum=checksum,
            format=_file_format(path.name),
            metadata={"batch": batch} if batch else None,
        )
    return Path(manifest.write()), manifest_hash, len(entries), size_bytes


def write_staging_manifest(
    output_dir: Path,
    report: SourceReport,
    *,
    library_version: str,
    requested_parts: int = 1,
) -> tuple[Path, str, int, int]:
    source: dict[str, Any] = {
        "data_generation_version": DATA_GENERATION_VERSION,
        "report_checksum_basis": "normalised",
        "provider": NATIVE_PROVIDER,
        "library_version": library_version,
        "requested_parts": requested_parts,
        **new_output_stamp(BENCHMARK_ID, report.scale_factor),
    }
    return write_manifest(
        output_dir,
        report.scale_factor,
        report.row_counts,
        source,
        check=lambda records: check_payload(output_dir, report, records),
    )


def verify_staging(output_dir: Path | str) -> dict[str, Any]:
    root = Path(output_dir)
    manifest_path = root / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise StagingTamperedError(f"{root} has no {MANIFEST_FILENAME}")
    manifest = load_manifest(manifest_path)
    source = manifest.get("source", {})
    if source.get("provider") not in (NATIVE_PROVIDER, NATIVE_DOWNSAMPLED_PROVIDER):
        raise StagingOutputError(
            f"{manifest_path} has source provider {source.get('provider')!r}, which TPC-DI no longer supports; "
            "regenerate the data with benchbox-datagen"
        )
    if source.get("provider") == NATIVE_PROVIDER and (
        manifest.get("generator_backend") != NATIVE_PROVIDER
        or not source.get("library_version")
        or manifest.get("generator_backend_version") != source["library_version"]
    ):
        raise StagingTamperedError(f"{manifest_path} has inconsistent native generator provenance")
    if source.get("provider") == NATIVE_PROVIDER and (root / REPORT_NAME).is_file():
        versions = [
            match.group(1)
            for line in (root / REPORT_NAME).read_text(encoding="utf-8").splitlines()
            if (match := _NATIVE_GENERATOR_LINE.fullmatch(line))
        ]
        if versions != [source["library_version"]]:
            raise StagingTamperedError(f"{REPORT_NAME} does not match the native generator version in {manifest_path}")
    expected: dict[str, tuple[int, str, int]] = {}
    for table in manifest.get("tables", {}).values():
        for entries in table.get("formats", {}).values():
            for entry in entries:
                expected[entry["path"]] = (
                    int(entry["size_bytes"]),
                    str(entry.get("checksum")),
                    int(entry["row_count"]),
                )
    actual = {path.relative_to(root).as_posix(): path for path in _staging_files(root)}
    problems: list[str] = []
    problems.extend(f"missing {name}" for name in sorted(expected.keys() - actual.keys()))
    problems.extend(f"unlisted {name}" for name in sorted(actual.keys() - expected.keys()))
    for name in sorted(expected.keys() & actual.keys()):
        checksum, size, records = _digest_file(actual[name], is_report=name == REPORT_NAME)
        if (size, checksum, records) != expected[name]:
            problems.append(f"changed {name}")
    if problems:
        raise StagingTamperedError(
            f"TPC-DI staging in {root} differs from its manifest: {', '.join(problems[:10])}"
            + (f" and {len(problems) - 10} more" if len(problems) > 10 else "")
        )
    listed = sorted(
        (name, 0 if name == REPORT_NAME else size, checksum, records)
        for name, (size, checksum, records) in expected.items()
    )
    row_counts = source.get("row_counts", {})
    if _identity(manifest["scale_factor"], listed, row_counts, _provenance(source)) != manifest.get("manifest_hash"):
        raise StagingTamperedError(f"{manifest_path} does not match its manifest_hash")
    return manifest


def source_generator(source: Mapping[str, Any]) -> tuple[str, str | None]:
    provider = source.get("provider")
    if provider == NATIVE_PROVIDER:
        return NATIVE_BACKEND_NAME, source.get("library_version")
    if provider == NATIVE_DOWNSAMPLED_PROVIDER:
        return NATIVE_BACKEND_NAME, source.get("source_library_version")
    raise StagingOutputError(f"unsupported TPC-DI source provider {provider!r}")


def result_from_manifest(
    output_dir: Path, manifest: Mapping[str, Any], seconds: float, *, reused: bool
) -> StagingResult:
    source = manifest.get("source", {})
    _, library_version = source_generator(source)
    sizes = [
        int(entry["size_bytes"])
        for table in manifest.get("tables", {}).values()
        for entries in table.get("formats", {}).values()
        for entry in entries
    ]
    return StagingResult(
        output_dir=output_dir,
        scale_factor=_scale_token(manifest["scale_factor"]),
        manifest_path=output_dir / MANIFEST_FILENAME,
        manifest_hash=str(manifest["manifest_hash"]),
        row_counts=dict(source.get("row_counts", {})),
        provider=str(source.get("provider")),
        library_version=library_version,
        file_count=len(sizes),
        size_bytes=sum(sizes),
        seconds=seconds,
        reused=reused,
    )


def _reusable_staging(output_dir: Path, scale_factor: int, parts: int) -> Mapping[str, Any] | None:
    manifest_path = output_dir / MANIFEST_FILENAME
    if not manifest_path.is_file() or generation_in_progress(output_dir):
        return None
    try:
        manifest = load_manifest(manifest_path)
        if float(manifest.get("scale_factor", -1)) != float(scale_factor):
            return None
        source = manifest.get("source")
        if not isinstance(source, Mapping) or source.get("data_generation_version") != DATA_GENERATION_VERSION:
            return None
        if source.get("requested_parts", 1) != parts:
            return None
        if source.get("provider") != NATIVE_PROVIDER or cache_staleness(
            BENCHMARK_ID,
            {**source, "generator_backend_version": source.get("library_version")},
            scale=scale_factor,
            release=resolve_installed_package_version(NATIVE_BACKEND_NAME),
        ):
            return None
        return verify_staging(output_dir)
    except (OSError, ValueError, KeyError, StagingError):
        return None


def _unprovable(output_dir: Path, reason: str) -> StagingOutputError:
    return StagingOutputError(
        f"{output_dir} {reason}; refusing to write into it. Nothing was deleted. Use a new or empty output "
        "directory, or check this one and clear it manually (an interrupted generation cannot be proven "
        "to be generator output)."
    )


def _is_staging_path(name: Any) -> bool:
    if not isinstance(name, str) or name in ("", ".", MANIFEST_FILENAME, GENERATION_IN_PROGRESS_MARKER):
        return False
    path = PurePosixPath(name)
    return path.as_posix() == name and not path.is_absolute() and ".." not in path.parts


def _recorded_sizes(output_dir: Path) -> dict[str, int]:
    manifest_path = output_dir / MANIFEST_FILENAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise _unprovable(output_dir, f"holds files but no TPC-DI {MANIFEST_FILENAME}")
    try:
        manifest = load_manifest(manifest_path)
        if manifest["benchmark"] != BENCHMARK_ID or manifest["source"]["provider"] not in _OWNING_PROVIDERS:
            raise ValueError("wrong source")
        sizes: dict[str, int] = {}
        for table in manifest["tables"].values():
            for entries in table["formats"].values():
                for entry in entries:
                    name, size = entry["path"], entry["size_bytes"]
                    if not _is_staging_path(name) or name in sizes or type(size) is not int or size < 0:
                        raise ValueError("invalid file record")
                    sizes[name] = size
        if not sizes:
            raise ValueError("no file records")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _unprovable(output_dir, f"has no valid TPC-DI generation evidence in {MANIFEST_FILENAME}") from exc
    return sizes


def staging_directory(output_dir: Path | str) -> Path:
    path = Path(output_dir)
    if path.is_symlink() or (path / GENERATION_IN_PROGRESS_MARKER).is_symlink():
        raise _unprovable(path, "has a linked staging directory or generation marker")
    return path.resolve()


def prepare_output_dir(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    if all(child.name == GENERATION_IN_PROGRESS_MARKER for child in output_dir.iterdir()):
        return
    sizes = _recorded_sizes(output_dir)
    listed_directories = {parent.as_posix() for name in sizes for parent in PurePosixPath(name).parents}
    files: list[Path] = []
    directories: list[Path] = []
    unproven: list[str] = []
    pending = [output_dir]
    while pending:
        for child in pending.pop().iterdir():
            name = child.relative_to(output_dir).as_posix()
            if name in (MANIFEST_FILENAME, GENERATION_IN_PROGRESS_MARKER):
                continue
            status = child.lstat()
            if stat.S_ISDIR(status.st_mode) and name in listed_directories:
                directories.append(child)
                pending.append(child)
            elif stat.S_ISREG(status.st_mode) and sizes.get(name) == status.st_size:
                files.append(child)
            else:
                unproven.append(name)
    if unproven:
        raise _unprovable(
            output_dir,
            f"holds entries its {MANIFEST_FILENAME} does not prove the generator wrote "
            f"({', '.join(sorted(unproven)[:5])})",
        )
    for path in files:
        path.unlink()
    for directory in reversed(directories):
        directory.rmdir()
    (output_dir / MANIFEST_FILENAME).unlink()


def _read_report(output: Path, scale: int) -> SourceReport:
    missing = [name for name in REQUIRED_ENTRIES if not (output / name).exists()]
    if missing:
        raise StagingOutputError(f"{NATIVE_PROVIDER} did not produce {', '.join(missing)} in {output}")
    text = (output / REPORT_NAME).read_text(encoding="utf-8", errors="replace")
    report = parse_report(text)
    if report.scale_factor != scale:
        raise StagingOutputError(f"{REPORT_NAME} states scale factor {report.scale_factor}, but {scale} was requested")
    return report


def generate(scale_factor: Any, output_dir: Path | str, *, parts: int = 1) -> StagingResult:
    started = mono_time()
    scale = validate_tpcdi_scale(scale_factor)
    output = staging_directory(output_dir)
    module = load_benchbox_datagen()
    library_version = str(module.__version__)
    reusable = _reusable_staging(output, scale, parts)
    if reusable is not None:
        return result_from_manifest(output, reusable, elapsed_seconds(started), reused=True)
    native_parts = parts if parts > 1 and supports_source_parts(module) else 1
    with track_generation(output), ExitStack() as cleanup:
        prepare_output_dir(output)
        _check_deadline()
        destination = output
        if native_parts > 1:
            destination = Path(mkdtemp(dir=output))
            cleanup.callback(rmtree, destination, ignore_errors=True)
        deadline = current_run_deadline()
        if deadline is None:
            options = {"parts": native_parts} if native_parts > 1 else {}
            module.write_source_files(BENCHMARK_ID, scale, str(destination), threads=None, **options)
        else:
            assert module.__file__ is not None
            completed = run_child(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import importlib.util, sys\n"
                    "module_path, benchmark, scale, output, version, parts = sys.argv[1:]\n"
                    "spec = importlib.util.spec_from_file_location('benchbox_datagen', module_path)\n"
                    "datagen = importlib.util.module_from_spec(spec)\n"
                    "sys.modules[spec.name] = datagen\n"
                    "spec.loader.exec_module(datagen)\n"
                    "if str(datagen.__version__) != version:\n"
                    "    sys.exit('The native generator version in the child does not match the parent')\n"
                    "options = {'parts': int(parts)} if int(parts) > 1 else {}\n"
                    "datagen.write_source_files(benchmark, int(scale), output, threads=None, **options)",
                    str(Path(module.__file__).resolve()),
                    BENCHMARK_ID,
                    str(scale),
                    str(destination),
                    library_version,
                    str(native_parts),
                ],
                tool=NATIVE_PROVIDER,
                deadline=deadline,
                capture_output=True,
                text=True,
            )
            if completed.returncode != 0:
                tail = f"{completed.stdout or ''}{completed.stderr or ''}"[-OUTPUT_TAIL_CHARACTERS:]
                raise StagingRunError(f"{NATIVE_PROVIDER} exited with status {completed.returncode}: {tail}")
        _check_deadline()
        report = _read_report(destination, scale)
        if destination != output:
            for entry in destination.iterdir():
                entry.rename(output / entry.name)
            destination.rmdir()
        manifest_path, manifest_hash, file_count, size_bytes = write_staging_manifest(
            output, report, library_version=library_version, requested_parts=parts
        )
        verify_staging(output)
        _check_deadline()
    return StagingResult(
        output_dir=output,
        scale_factor=scale,
        manifest_path=manifest_path,
        manifest_hash=manifest_hash,
        row_counts=report.row_counts,
        provider=NATIVE_PROVIDER,
        library_version=library_version,
        file_count=file_count,
        size_bytes=size_bytes,
        seconds=elapsed_seconds(started),
        reused=False,
    )
