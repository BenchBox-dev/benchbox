# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, manifest_backend_name
from benchbox.utils.datagen_manifest import get_table_files, manifest_artifact_path, manifest_matches_compression
from benchbox.utils.datagen_version import describe_datagen_staleness, manifest_datagen_is_current
from benchbox.utils.file_format import detect_compression, get_data_extension, strip_compression_suffix
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER, generation_in_progress
from benchbox.utils.printing import emit
from benchbox.utils.tpcds_row_counts import TPCDS_LINEAR_TABLES, tpcds_spec_row_count, tpcds_subscale_row_count

logger = logging.getLogger(__name__)

_DELIMITED_SUFFIXES = {".dat", ".tbl", ".csv"}
_COUNTABLE_COMPRESSION_SUFFIXES = ("", ".gz", ".zst", ".bz2", ".xz")


def organized_artifact_sha256(path: Path) -> str:
    if path.is_symlink() or not (path.is_file() or path.is_dir()):
        raise ValueError(f"Invalid artifact type: {path}")
    if path.is_file():
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    digest = hashlib.sha256()
    for member in sorted(path.rglob("*")):
        if member.is_symlink() or not (member.is_file() or member.is_dir()):
            raise ValueError(f"Invalid artifact member: {member}")
        if member.is_file():
            digest.update(member.relative_to(path).as_posix().encode("utf-8"))
            digest.update(b"\0")
            with member.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def _invalid_manifest_shards(manifest: dict, table: str, entries: list[dict]) -> bool:
    paths = [Path(entry["path"]) for entry in entries]
    if manifest_backend_name(manifest.get("generator_backend")) != NATIVE_BACKEND_NAME:
        empty = manifest.get("tpcds_empty_shards", {}).get(table, [])
        if empty and any(strip_compression_suffix(path).suffix == ".dat" for path in paths):
            if not isinstance(empty, list) or not all(isinstance(name, str) for name in empty):
                return True
            planned = paths[0]
            total = strip_compression_suffix(planned).stem.rsplit("_", 1)[-1]
            for name in empty:
                child = Path(name)
                index = child.stem.removeprefix(f"{table}_").split("_")[0]
                if not index.isdecimal() or not total.isdecimal() or name != f"{table}_{index}_{total}.dat":
                    return True
                paths.append(child)
    return BenchmarkDataValidator._has_invalid_tpcds_shards(table, paths)


def validate_tpc_artifacts(data_dir: Path, manifest: dict) -> str | None:
    benchmark = manifest.get("benchmark", "").lower()
    layout = manifest.get("data_organization")
    if benchmark == "tpcds":
        for table in manifest["tables"]:
            if _invalid_manifest_shards(manifest, table, get_table_files(manifest, table)):
                return f"Invalid shard set for {table}"
    if not layout:
        return None
    if not layout["tables"].keys() <= manifest["tables"].keys():
        return "Missing organized table in manifest"

    for table in manifest["tables"]:
        entries = get_table_files(manifest, table)
        if not entries or (table in layout["tables"] and entries != get_table_files(manifest, table, layout["format"])):
            return f"Organized artifacts are not selected for {table}"
        for entry in entries:
            rel = entry["path"]
            expected = entry.get("sha256")
            if not expected:
                return f"Missing content digest for organized artifact {rel}"
            try:
                path = manifest_artifact_path(data_dir, rel, benchmark)
            except (OSError, RuntimeError, ValueError):
                return f"Invalid organized artifact path: {rel}"
            try:
                if path.is_dir() != bool(entry.get("is_directory")):
                    return f"Invalid organized artifact type: {rel}"
                if organized_artifact_sha256(path) != expected:
                    return f"Content digest mismatch for organized artifact {rel}"
                if path.is_dir() and entries == get_table_files(manifest, table, "iceberg"):
                    from benchbox.utils.iceberg_layout import validate_local_snapshot

                    validate_local_snapshot(path)
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                return f"Unable to verify organized artifact {rel}: {exc}"
    return None


@dataclass
class DataValidationResult:
    valid: bool
    tables_validated: dict[str, bool]
    missing_tables: list[str]
    row_count_mismatches: dict[str, tuple[int, int]]
    file_size_info: dict[str, int]
    validation_timestamp: datetime
    issues: list[str]


@dataclass
class TableExpectation:
    name: str
    expected_rows: int
    expected_files: list[str]
    min_file_size: int = 0
    allow_zero_rows: bool = False


class BenchmarkDataValidator:
    TPCH_TABLE_EXPECTATIONS = {
        "customer": TableExpectation("customer", 150000, ["customer.tbl"]),
        "lineitem": TableExpectation("lineitem", 6001215, ["lineitem.tbl"]),
        "nation": TableExpectation("nation", 25, ["nation.tbl"]),
        "orders": TableExpectation("orders", 1500000, ["orders.tbl"]),
        "part": TableExpectation("part", 200000, ["part.tbl"]),
        "partsupp": TableExpectation("partsupp", 800000, ["partsupp.tbl"]),
        "region": TableExpectation("region", 5, ["region.tbl"]),
        "supplier": TableExpectation("supplier", 10000, ["supplier.tbl"]),
    }

    TPCDS_TABLE_EXPECTATIONS = {
        "call_center": TableExpectation("call_center", 6, ["call_center.dat"]),
        "catalog_page": TableExpectation("catalog_page", 11718, ["catalog_page.dat"]),
        "catalog_returns": TableExpectation("catalog_returns", 144067, ["catalog_returns.dat"]),
        "catalog_sales": TableExpectation("catalog_sales", 1441548, ["catalog_sales.dat"]),
        "customer": TableExpectation("customer", 100000, ["customer.dat"]),
        "customer_address": TableExpectation("customer_address", 50000, ["customer_address.dat"]),
        "customer_demographics": TableExpectation("customer_demographics", 1920800, ["customer_demographics.dat"]),
        "date_dim": TableExpectation("date_dim", 73049, ["date_dim.dat"]),
        "household_demographics": TableExpectation("household_demographics", 7200, ["household_demographics.dat"]),
        "income_band": TableExpectation("income_band", 20, ["income_band.dat"]),
        "inventory": TableExpectation("inventory", 11745000, ["inventory.dat"]),
        "item": TableExpectation("item", 18000, ["item.dat"]),
        "promotion": TableExpectation("promotion", 300, ["promotion.dat"]),
        "reason": TableExpectation("reason", 75, ["reason.dat"]),
        "ship_mode": TableExpectation("ship_mode", 20, ["ship_mode.dat"]),
        "store": TableExpectation("store", 12, ["store.dat"]),
        "store_returns": TableExpectation("store_returns", 287514, ["store_returns.dat"]),
        "store_sales": TableExpectation("store_sales", 2880404, ["store_sales.dat"]),
        "time_dim": TableExpectation("time_dim", 86400, ["time_dim.dat"]),
        "warehouse": TableExpectation("warehouse", 5, ["warehouse.dat"]),
        "web_page": TableExpectation("web_page", 60, ["web_page.dat"]),
        "web_returns": TableExpectation("web_returns", 71763, ["web_returns.dat"]),
        "web_sales": TableExpectation("web_sales", 719384, ["web_sales.dat"]),
        "web_site": TableExpectation("web_site", 30, ["web_site.dat"]),
    }

    def __init__(self, benchmark_name: str, scale_factor: float = 1.0):
        self.benchmark_name = benchmark_name.lower()
        self.scale_factor = scale_factor

        if self.benchmark_name == "tpch":
            self.table_expectations = self._scale_expectations(self.TPCH_TABLE_EXPECTATIONS)
        elif self.benchmark_name == "tpcds":
            self.table_expectations = self._scale_expectations(self.TPCDS_TABLE_EXPECTATIONS)
        else:
            self.table_expectations = {}

    def _scale_expectations(self, base_expectations: dict[str, TableExpectation]) -> dict[str, TableExpectation]:
        scaled = {}

        tpch_invariant_fixed = {"nation", "region"}

        for table_name, expectation in base_expectations.items():
            if self.benchmark_name == "tpcds":
                scaled_rows = self._tpcds_scaled_rows(table_name, expectation.expected_rows)
            elif table_name in tpch_invariant_fixed:
                scaled_rows = expectation.expected_rows
            else:
                scaled_rows = max(1, int(expectation.expected_rows * self.scale_factor))

            scaled[table_name] = TableExpectation(
                name=expectation.name,
                expected_rows=scaled_rows,
                expected_files=expectation.expected_files,
                min_file_size=expectation.min_file_size,
                allow_zero_rows=(
                    expectation.allow_zero_rows
                    or (self.benchmark_name == "tpcds" and 0 < self.scale_factor < 1 and scaled_rows == 0)
                ),
            )
        return scaled

    def _tpcds_scaled_rows(self, table_name: str, sf1_rows: int) -> int:
        spec_rows = tpcds_spec_row_count(table_name, self.scale_factor)
        if spec_rows is None:
            spec_rows = tpcds_subscale_row_count(table_name, self.scale_factor)
        if spec_rows is not None:
            return spec_rows
        if table_name in TPCDS_LINEAR_TABLES:
            return max(1, int(sf1_rows * self.scale_factor))
        return 0

    @staticmethod
    def _rejected(issue: str) -> DataValidationResult:
        return DataValidationResult(
            valid=False,
            tables_validated={},
            missing_tables=[],
            row_count_mismatches={},
            file_size_info={},
            validation_timestamp=datetime.now(),
            issues=[issue],
        )

    def validate_data_directory(
        self,
        data_dir: Union[str, Path],
        *,
        expected_backend: str | None = None,
        expected_backend_version: str | None = None,
        expected_compression: dict | None = None,
    ) -> DataValidationResult:
        data_path = Path(data_dir)

        if not data_path.exists():
            return self._rejected(f"Data directory does not exist: {data_path}")

        if generation_in_progress(data_path):
            return self._rejected(
                f"Data generation did not finish ({GENERATION_IN_PROGRESS_MARKER} is present); regenerating"
            )

        manifest = self._read_manifest(data_path)
        if (
            expected_compression is not None
            and (manifest or expected_compression["enabled"])
            and not manifest_matches_compression(manifest or {}, expected_compression)
        ):
            return self._rejected("Cached data does not match the requested compression settings")
        if manifest and self._manifest_matches_config(manifest):
            if not manifest_datagen_is_current(
                manifest, expected_backend=expected_backend, expected_backend_version=expected_backend_version
            ):
                reason = describe_datagen_staleness(
                    manifest, expected_backend=expected_backend, expected_backend_version=expected_backend_version
                )
                return self._rejected(f"Datagen manifest is stale ({reason}); regenerating benchmark data")
            if issue := validate_tpc_artifacts(data_path, manifest):
                return self._rejected(issue)
            return self._validate_with_manifest(data_path, manifest)
        return self._validate_from_scan(data_path)

    def _validate_from_scan(self, data_path: Path) -> DataValidationResult:
        tables_validated = {}
        missing_tables = []
        row_count_mismatches = {}
        file_size_info = {}
        issues = []

        resolved_tables: dict[str, list[Path]] | None = None
        scanned_rows: dict[Path, int] = {}
        if self.table_expectations:
            resolved_tables = {}
            for table_name, expectation in self.table_expectations.items():
                paths = self._resolve_table_files(data_path, table_name, expectation.expected_files)
                if paths:
                    resolved_tables[table_name] = paths
                table_valid = self._validate_single_table(
                    paths,
                    table_name,
                    expectation,
                    missing_tables,
                    row_count_mismatches,
                    file_size_info,
                    issues,
                    scanned_rows=scanned_rows,
                )
                tables_validated[table_name] = table_valid
            if self.benchmark_name == "tpcds":
                version_files = self._resolve_table_files(data_path, "dbgen_version", ["dbgen_version.dat"])
                if self._has_invalid_tpcds_shards("dbgen_version", version_files):
                    tables_validated["dbgen_version"] = False
                    issues.append("Invalid shard set for dbgen_version")
                elif version_files:
                    resolved_tables["dbgen_version"] = version_files
        else:
            data_files = (
                list(data_path.glob("*.tbl"))
                + list(data_path.glob("*.dat"))
                + list(data_path.glob("*.csv"))
                + list(data_path.glob("*.parquet"))
            )

            if not data_files:
                issues.append("No data files found in directory")
            else:
                for data_file in data_files:
                    file_size = data_file.stat().st_size
                    file_size_info[data_file.name] = file_size
                    if file_size == 0:
                        issues.append(f"Empty data file: {data_file.name}")

        all_valid = (
            not missing_tables and not row_count_mismatches and all(tables_validated.values())
            if tables_validated
            else len(file_size_info) > 0
        )

        result = DataValidationResult(
            valid=all_valid,
            tables_validated=tables_validated,
            missing_tables=missing_tables,
            row_count_mismatches=row_count_mismatches,
            file_size_info=file_size_info,
            validation_timestamp=datetime.now(),
            issues=issues,
        )

        if result.valid:
            try:
                self._write_manifest_from_scan(data_path, resolved_tables, scanned_rows=scanned_rows)
            except Exception as e:
                logger.debug(f"Skipping manifest write after scan: {e}")

        return result

    def _validate_single_table(
        self,
        resolved_files: list[Path],
        table_name: str,
        expectation: TableExpectation,
        missing_tables: list[str],
        row_count_mismatches: dict[str, tuple[int, int]],
        file_size_info: dict[str, int],
        issues: list[str],
        *,
        scanned_rows: dict[Path, int],
    ) -> bool:
        table_valid = True

        if not resolved_files:
            missing_tables.append(table_name)
            issues.append(f"Missing data files for table {table_name}")
            return False

        if self.benchmark_name == "tpcds" and self._has_invalid_tpcds_shards(table_name, resolved_files):
            issues.append(f"Invalid shard set for {table_name}")
            return False

        for f in resolved_files:
            try:
                size = f.stat().st_size
                file_size_info[f.name] = size
                if size == 0 and not expectation.allow_zero_rows:
                    table_valid = False
                    issues.append(f"File {f.name} is empty")
            except Exception as e:
                table_valid = False
                issues.append(f"Failed to stat {f}: {e}")

        if table_valid and self.benchmark_name in ["tpch", "tpcds"]:
            try:
                actual_rows = 0
                for path in resolved_files:
                    rows = self._count_file_rows(path)
                    scanned_rows[path] = rows
                    actual_rows += rows
                expected_rows = expectation.expected_rows
                if self._row_count_mismatches(expectation, actual_rows):
                    row_count_mismatches[table_name] = (expected_rows, actual_rows)
                    table_valid = False
                    issues.append(f"Table {table_name}: expected ~{expected_rows} rows, found {actual_rows} rows")
            except (OSError, EOFError, UnicodeError) as e:
                table_valid = False
                issues.append(f"Unable to count rows for {table_name}: {e}")

        return table_valid

    @staticmethod
    def _row_count_mismatches(expectation: TableExpectation, actual_rows: int, *, complete: bool = True) -> bool:
        if complete and actual_rows == 0:
            return not expectation.allow_zero_rows
        expected = expectation.expected_rows
        if expected <= 0:
            return False
        tolerance = max(1, int(expected * 0.05))
        return actual_rows > expected + tolerance or (complete and actual_rows < expected - tolerance)

    @staticmethod
    def _has_invalid_tpcds_shards(table_name: str, paths: list[Path]) -> bool:
        indexes: set[int] = set()
        planned_total: int | None = None
        unsharded = False
        for path in paths:
            raw = strip_compression_suffix(path)
            if raw.suffix != ".dat":
                continue
            if raw.stem == table_name:
                if unsharded or indexes:
                    return True
                unsharded = True
                continue
            prefix, _, total = raw.stem.rpartition("_")
            table, _, child = prefix.rpartition("_")
            if table != table_name or not child.isdecimal() or not total.isdecimal():
                continue
            index, shard_total = int(child), int(total)
            if (
                unsharded
                or not 1 <= index <= shard_total
                or index in indexes
                or (planned_total is not None and planned_total != shard_total)
            ):
                return True
            planned_total = shard_total
            indexes.add(index)
        return planned_total is not None and len(indexes) != planned_total

    @staticmethod
    def _count_file_rows(path: Path) -> int:
        if path.suffix == ".parquet":
            import pyarrow.parquet as pq

            return pq.read_metadata(path).num_rows
        compression = detect_compression(path)
        if compression == "gzip":
            import gzip

            with gzip.open(path, "rb") as stream:
                return sum(1 for _ in stream)
        if compression == "zstd":
            import zstandard as zstd

            try:
                with zstd.open(path, "rt") as stream:
                    return sum(1 for _ in stream)
            except zstd.ZstdError as exc:
                raise OSError(f"Invalid zstd data in {path}") from exc
        if compression == "bzip2":
            import bz2

            with bz2.open(path, "rb") as stream:
                return sum(1 for _ in stream)
        if compression == "xz":
            import lzma

            try:
                with lzma.open(path, "rb") as stream:
                    return sum(1 for _ in stream)
            except lzma.LZMAError as exc:
                raise OSError(f"Invalid xz data in {path}") from exc
        with path.open("rb") as stream:
            return sum(1 for _ in stream)

    def _resolve_table_files(self, data_dir: Path, table_name: str, expected_files: list[str]) -> list[Path]:
        candidates = [
            path
            for name in expected_files
            for suffix in _COUNTABLE_COMPRESSION_SUFFIXES
            if (path := data_dir / f"{name}{suffix}").exists()
        ]

        for suffix in _COUNTABLE_COMPRESSION_SUFFIXES:
            for pf in data_dir.glob(f"{table_name}_*.dat{suffix}"):
                name = pf.name
                stripped = strip_compression_suffix(Path(name))
                stem = stripped.stem
                if stem.startswith(f"{table_name}_"):
                    suffix = stem[len(f"{table_name}_") :]
                    parts = suffix.split("_")
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        candidates.append(pf)

        uniq = []
        seen = set()
        for p in candidates:
            if p.exists() and p not in seen:
                uniq.append(p)
                seen.add(p)
        return uniq

    def should_regenerate_data(
        self,
        data_dir: Union[str, Path],
        force_regenerate: bool = False,
        *,
        expected_backend: str | None = None,
        expected_backend_version: str | None = None,
        expected_compression: dict | None = None,
    ) -> tuple[bool, DataValidationResult]:
        if force_regenerate:
            return True, DataValidationResult(
                valid=False,
                tables_validated={},
                missing_tables=[],
                row_count_mismatches={},
                file_size_info={},
                validation_timestamp=datetime.now(),
                issues=["Force regeneration requested"],
            )

        validation_result = self.validate_data_directory(
            data_dir,
            expected_backend=expected_backend,
            expected_backend_version=expected_backend_version,
            expected_compression=expected_compression,
        )
        return not validation_result.valid, validation_result

    def print_validation_report(self, result: DataValidationResult, verbose: bool = True) -> None:
        if result.valid:
            emit("✅ Data validation PASSED")
            if verbose:
                emit(f"   Validated {len(result.tables_validated)} tables")
                total_size = sum(result.file_size_info.values())
                emit(f"   Total data size: {self._format_bytes(total_size)}")
        else:
            emit("❌ Data validation FAILED")

            if result.missing_tables:
                emit(f"   Missing tables: {', '.join(result.missing_tables)}")

            if result.row_count_mismatches:
                emit("   Row count mismatches:")
                for table, (expected, actual) in result.row_count_mismatches.items():
                    emit(f"     {table}: expected {expected:,}, found {actual:,}")

            if result.issues and verbose:
                emit("   Issues:")
                for issue in result.issues[:5]:
                    emit(f"     - {issue}")
                if len(result.issues) > 5:
                    emit(f"     ... and {len(result.issues) - 5} more issues")

    def _format_bytes(self, size_bytes: int) -> str:
        if size_bytes == 0:
            return "0 B"

        size_names = ["B", "KB", "MB", "GB", "TB"]
        import math

        i = int(math.floor(math.log(size_bytes, 1024)))
        p = math.pow(1024, i)
        s = round(size_bytes / p, 2)
        return f"{s} {size_names[i]}"

    def _manifest_path(self, data_dir: Path) -> Path:
        return Path(data_dir) / "_datagen_manifest.json"

    def _read_manifest(self, data_dir: Path) -> Optional[dict]:
        try:
            mp = self._manifest_path(data_dir)
            if not mp.exists():
                return None
            with open(mp, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.debug(f"Failed to read manifest: {e}")
            return None

    def _manifest_matches_config(self, manifest: dict) -> bool:
        try:
            if str(manifest.get("benchmark", "")).lower() != self.benchmark_name:
                return False
            return float(manifest.get("scale_factor", -1)) == float(self.scale_factor)
        except Exception:
            return False

    @staticmethod
    def _validate_manifest_entries(
        entries: list[dict],
        table_name: str,
        data_dir: Path,
        *,
        reject_empty: bool = False,
        row_counts_source: str | None = None,
        benchmark: str | None = None,
    ) -> tuple[bool, list[str], dict[str, int], int, list[Path]]:
        from benchbox.utils.datagen_manifest import compute_entry_size

        ok = True
        issues: list[str] = []
        file_sizes: dict[str, int] = {}
        total_rows = 0
        unmeasured: list[Path] = []

        for e in entries:
            rel = e.get("path")
            size = int(e.get("size_bytes", -1))
            if not rel or size < 0:
                ok = False
                issues.append(f"Invalid manifest entry for {table_name}")
                continue
            try:
                fp = manifest_artifact_path(data_dir, rel, benchmark)
            except (OSError, RuntimeError, ValueError):
                ok = False
                issues.append(f"Invalid manifest path for {table_name}: {rel}")
                continue
            if (not fp.exists()) or compute_entry_size(fp) != size or (reject_empty and size == 0):
                ok = False
                issue_msg = f"Missing/empty file {rel}" if reject_empty else f"File missing or size mismatch: {rel}"
                issues.append(issue_msg)
            file_sizes[rel] = max(size, 0)
            rows = e.get("row_count")
            source = (e.get("metadata") or {}).get("row_counts_source", row_counts_source)
            if rows is None or int(rows) < 0 or source not in (None, "measured"):
                unmeasured.append(fp)
            else:
                total_rows += int(rows)

        return ok, issues, file_sizes, total_rows, unmeasured

    def _validate_with_manifest(self, data_dir: Path, manifest: dict) -> DataValidationResult:
        tables_validated: dict[str, bool] = {}
        missing_tables: list[str] = []
        row_count_mismatches: dict[str, tuple[int, int]] = {}
        file_size_info: dict[str, int] = {}
        issues: list[str] = []

        for table_name in dict.fromkeys((*self.table_expectations, *manifest.get("tables", {}))):
            entries = get_table_files(manifest, table_name)
            if not entries:
                missing_tables.append(table_name)
                issues.append(f"Missing manifest entries for table {table_name}")
                tables_validated[table_name] = False
                continue

            expectation = self.table_expectations.get(table_name)
            table_ok, entry_issues, entry_sizes, actual_rows, unmeasured = self._validate_manifest_entries(
                entries,
                table_name,
                data_dir,
                reject_empty=expectation is None,
                row_counts_source=manifest.get("row_counts_source"),
                benchmark=self.benchmark_name,
            )
            issues.extend(entry_issues)
            file_size_info.update(entry_sizes)
            if (
                table_ok
                and expectation
                and unmeasured
                and not self._row_count_mismatches(expectation, actual_rows, complete=False)
            ):
                try:
                    for path in unmeasured:
                        raw = strip_compression_suffix(path)
                        if path.is_file() and (
                            path.suffix == ".parquet"
                            or (
                                get_data_extension(raw) in _DELIMITED_SUFFIXES
                                and path.name[len(raw.name) :] in _COUNTABLE_COMPRESSION_SUFFIXES
                            )
                        ):
                            actual_rows += self._count_file_rows(path)
                        else:
                            issues.append(f"Missing row-count evidence for {table_name}: {path}")
                            table_ok = False
                except (OSError, EOFError, UnicodeError, ValueError) as exc:
                    table_ok = False
                    issues.append(f"Unable to count rows for {table_name}: {exc}")
            if expectation and self._row_count_mismatches(expectation, actual_rows, complete=table_ok):
                row_count_mismatches[table_name] = (expectation.expected_rows, actual_rows)
                table_ok = False
                issues.append(
                    f"Table {table_name}: expected ~{expectation.expected_rows} rows, manifest has {actual_rows} rows"
                )
            tables_validated[table_name] = table_ok
        if not tables_validated:
            issues.append("No files listed in manifest")

        all_valid = (
            not missing_tables and not row_count_mismatches and all(tables_validated.values())
            if tables_validated
            else False
        )

        return DataValidationResult(
            valid=all_valid,
            tables_validated=tables_validated,
            missing_tables=missing_tables,
            row_count_mismatches=row_count_mismatches,
            file_size_info=file_size_info,
            validation_timestamp=datetime.now(),
            issues=issues,
        )

    def _discover_scan_tables(self, data_dir: Path) -> dict[str, list[Path]]:
        tables: dict[str, list[Path]] = {}
        candidates = []
        for pattern in [
            "*.tbl",
            "*.dat",
            "*.csv",
            "*.tbl.gz",
            "*.tbl.zst",
            "*.dat.gz",
            "*.dat.zst",
        ]:
            candidates.extend(list(Path(data_dir).glob(pattern)))
        for fp in candidates:
            name = fp.name
            stripped = strip_compression_suffix(Path(name))
            stem = stripped.stem
            table = stem
            if "_" in stem:
                prefix, rest = stem.split("_", 1)
                if all(p.isdigit() for p in rest.split("_")):
                    table = prefix
            if "." in name:
                parts = name.split(".")
                if len(parts) >= 3 and parts[-1].isdigit():
                    table = parts[0]
            tables.setdefault(table, []).append(fp)
        return tables

    def _write_manifest_from_scan(
        self,
        data_dir: Path,
        tables: dict[str, list[Path]] | None = None,
        *,
        scanned_rows: dict[Path, int] | None = None,
    ) -> None:
        if tables is None:
            tables = self._discover_scan_tables(data_dir)
        manifest = {
            "benchmark": self.benchmark_name,
            "scale_factor": self.scale_factor,
            "parallel": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "generator_version": "scan-v1",
            "tables": {},
        }
        scanned_rows = scanned_rows or {}
        for table, paths in tables.items():
            for path in sorted(paths):
                rows = scanned_rows[path] if path in scanned_rows else self._count_file_rows(path)
                manifest["tables"].setdefault(table, []).append(
                    {"path": path.name, "size_bytes": path.stat().st_size, "row_count": rows}
                )
        from benchbox.utils.datagen_manifest import require_manifest_files

        require_manifest_files(
            sum(len(entries) for entries in manifest["tables"].values()),
            label=self.benchmark_name,
            output_dir=data_dir,
        )
        mp = self._manifest_path(data_dir)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
