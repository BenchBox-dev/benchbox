# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Mapping
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any, Union

import numpy as np
import yaml

from benchbox.core.data_fetch.errors import ChecksumMismatchError
from benchbox.core.nyctaxi.schema import (
    MONEY_TYPE,
    NYC_TAXI_SCHEMA,
    get_fhv_trips_columns,
    get_green_trips_columns,
    get_hvfhv_trips_columns,
    get_trips_columns,
)
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_manifest import file_entries, file_sha256, read_source_manifest, recorded_sha256
from benchbox.utils.datagen_version import PARQUET_WRITER
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.native_datagen import PARQUET_ROW_GROUP_ROWS, PARQUET_WRITER_METADATA_KEY
from benchbox.utils.organized_publication import (
    owned_table_paths,
    publishing_files,
    recover_staged_moves,
    refuse_unlisted_files,
)
from benchbox.utils.part_publication import publish_json
from benchbox.utils.tls import download_to_file
from benchbox.utils.verbosity import VerbosityMixin, compute_verbosity


def _load_downloader_specs() -> dict[str, Any]:
    with (Path(__file__).with_name("downloader_specs.yaml")).open(encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


_DOWNLOADER_SPECS = _load_downloader_specs()

TLC_BASE_URL = _DOWNLOADER_SPECS["tlc_base_url"]
SCALE_FACTOR_SAMPLE_DIVISOR = float(_DOWNLOADER_SPECS["scale_factor_sample_divisor"])
PARQUET_SLICE_ROWS = 16_384

_PINNED_SOURCE = _DOWNLOADER_SPECS.get("pinned_source") or {}
PINNED_SOURCE_YEAR = int(_PINNED_SOURCE.get("year", 2019))
PINNED_SOURCE_MONTHS = [int(month) for month in _PINNED_SOURCE.get("months", list(range(1, 13)))]
PINNED_SOURCE_SHA256 = {str(url): str(digest) for url, digest in (_PINNED_SOURCE.get("sha256") or {}).items()}

TAXI_ZONES_DATA = [tuple(row) for row in _DOWNLOADER_SPECS["taxi_zones"]]


class TripSourceUnavailable(RuntimeError):
    pass


class _TripDataDownloader(CompressionMixin, VerbosityMixin):
    _COLUMN_ALIASES: dict[str, tuple[str, ...]] = {}
    _COLUMN_DEFAULTS: dict[str, Any] = {}
    _STATS_TAXI_TYPE: str | None = None

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Union[str, Path] | None = None,
        year: int | None = None,
        months: list[int] | None = None,
        seed: int | None = None,
        verbose: int | bool = 0,
        quiet: bool = False,
        force_redownload: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)

        self.scale_factor = scale_factor
        self.output_dir = Path(output_dir) if output_dir else Path.cwd() / "nyctaxi_data"
        self.year = PINNED_SOURCE_YEAR if year is None else year
        self.months = months or self._default_months(self.year)
        self.seed = seed
        self.force_redownload = force_redownload

        self.apply_verbosity(compute_verbosity(verbose, quiet))
        self.logger = logging.getLogger(self._LOGGER_NAME)

        self.sample_rate = min(1.0, scale_factor / SCALE_FACTOR_SAMPLE_DIVISOR)
        if self.sample_rate >= 1.0 and scale_factor >= SCALE_FACTOR_SAMPLE_DIVISOR:
            self.logger.warning(
                "NYC Taxi (%s): sample_rate saturated at 1.0 (SF=%.1f). "
                "Full dataset is in use; no additional scaling beyond SF=%.0f.",
                self._TAXI_LABEL,
                scale_factor,
                SCALE_FACTOR_SAMPLE_DIVISOR,
            )
        self._table_row_counts: dict[str, int] = {}
        self._content_hashes: dict[str, str] = {}
        self.parquet_codec: str | None = None

    def output_filename(self, filename: str) -> str:
        if self.parquet_codec:
            return f"{filename.removesuffix('.csv')}.parquet"
        return self.get_compressed_filename(filename)

    def _has_requested_layout(self, path: Path) -> bool:
        if not self.parquet_codec:
            return True
        import pyarrow as pa
        import pyarrow.parquet as pq

        try:
            metadata = pq.ParquetFile(path).metadata
        except (OSError, pa.ArrowInvalid):
            return False
        if (metadata.metadata or {}).get(PARQUET_WRITER_METADATA_KEY) != PARQUET_WRITER.encode():
            return False
        if not metadata.num_row_groups:
            return True
        codec = metadata.row_group(0).column(0).compression.lower()
        return ("none" if codec == "uncompressed" else codec) == self.parquet_codec

    def _arrow_table(self, table_name: str, columns: list[Any]) -> Any:
        import pyarrow as pa

        schema = self._arrow_schema(table_name)
        arrays = [
            pa.array([None if value is None or value == "" else str(value) for value in values], pa.string()).cast(
                field.type
            )
            for field, values in zip(schema, columns)
        ]
        return pa.Table.from_arrays(arrays, schema=schema)

    @staticmethod
    def _arrow_schema(table_name: str) -> Any:
        from benchbox.utils.format_converters.base import ArrowTypeMapper

        return ArrowTypeMapper.build_arrow_schema(NYC_TAXI_SCHEMA[table_name])

    def _write_parquet(self, path: Path, table_name: str, batches: Any) -> int:
        import pyarrow.parquet as pq

        from benchbox.utils.format_converters.parquet_converter import iter_row_groups

        schema = self._arrow_schema(table_name)
        rows = 0
        with pq.ParquetWriter(
            path, schema, compression=self.parquet_codec, use_dictionary=True, store_decimal_as_integer=True
        ) as writer:
            writer.add_key_value_metadata({PARQUET_WRITER_METADATA_KEY: PARQUET_WRITER.encode()})
            for group in iter_row_groups(batches, schema, PARQUET_ROW_GROUP_ROWS):
                writer.write_table(group, row_group_size=PARQUET_ROW_GROUP_ROWS)
                rows += group.num_rows
        return rows

    def _default_months(self, year: int) -> list[int]:
        return list(PINNED_SOURCE_MONTHS)

    def source_contract(self) -> dict[str, Any]:
        urls = [f"{TLC_BASE_URL}/{self._URL_PREFIX}_{self.year}-{month:02d}.parquet" for month in self.months]
        return {
            "source": "nyc-tlc",
            "base_url": TLC_BASE_URL,
            "year": self.year,
            "months": list(self.months),
            "urls": urls,
            "money_type": MONEY_TYPE,
            "expected_sha256": {url: PINNED_SOURCE_SHA256[url] for url in urls if url in PINNED_SOURCE_SHA256},
            "taxi_zones_url": _DOWNLOADER_SPECS["taxi_zones_url"],
        }

    def source_contract_id(self) -> str:
        canonical = json.dumps(self.source_contract(), sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _contract_sidecar_path(self, output_path: Path) -> Path:
        return output_path.with_name(f"_{output_path.name.removesuffix('.csv')}_source_contract.json")

    def _pending_download_path(self, output_path: Path) -> Path:
        sidecar = self._contract_sidecar_path(output_path)
        return sidecar.with_suffix(".pending.json")

    @staticmethod
    def _file_identity(path: Path, *, across_rename: bool = False) -> list[int]:
        stat = path.stat()
        identity = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
        if not across_rename:
            identity.append(stat.st_ctime_ns)
        return identity

    def _read_pending_download(self, output_path: Path) -> dict[str, Any]:
        pending = self._read_receipt(output_path, self._pending_download_path(output_path))
        identity = pending.get("incoming_identity")
        if (
            pending.get("replacement_pending") is True
            and isinstance(identity, list)
            and len(identity) == 4
            and all(type(value) is int for value in identity)
        ):
            return pending
        return {}

    def check_pending_download(self, output_path: Path) -> None:
        path = self._pending_download_path(output_path)
        refuse_unlisted_files(
            output_path.parent, [path.name], {path.name} if self._read_pending_download(output_path) else ()
        )

    def record_pending_download(
        self, output_path: Path, staged: Path, digest: str, previous: str | None = None
    ) -> dict[str, Any]:
        self.check_pending_download(output_path)
        pending = {
            "output_name": output_path.name,
            "output_sha256": digest,
            "previous_sha256": previous,
            "previous_identity": self._file_identity(output_path) if previous else None,
            "incoming_identity": self._file_identity(staged, across_rename=True),
            "replacement_pending": True,
        }
        publish_json(self._pending_download_path(output_path), pending)
        return pending

    def _refresh_pending_download(self, name: str, original: list[Any]) -> None:
        output_path = self.output_dir / name
        pending = self._read_pending_download(output_path)
        previous = pending.get("previous_identity")
        if isinstance(previous, list) and previous[1:] == [int(original[1]), *original[2:5]]:
            publish_json(
                self._pending_download_path(output_path),
                {**pending, "previous_identity": self._file_identity(output_path)},
            )

    def clear_pending_download(self, output_path: Path, pending: dict[str, Any]) -> None:
        if self._read_pending_download(output_path) == pending:
            self._pending_download_path(output_path).unlink()

    def _read_receipt(self, output_path: Path, sidecar: Path | None = None) -> dict[str, Any]:
        if sidecar is None:
            sidecar = self._contract_sidecar_path(output_path)
        if sidecar.is_symlink():
            return {}
        try:
            persisted = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(persisted, dict) or persisted.get("output_name") != output_path.name:
            return {}
        try:
            digest = recorded_sha256({"path": sidecar.name, "sha256": persisted.get("output_sha256")})
        except ValueError:
            return {}
        if not digest:
            return {}
        if persisted.get("replacement_pending") is True:
            return persisted
        if (
            isinstance(persisted.get("source_contract_id"), str)
            and isinstance(persisted.get("source_contract"), dict)
            and isinstance(persisted.get("content_hashes"), dict)
            and isinstance(persisted.get("output_size"), int)
            and isinstance(persisted.get("output_mtime_ns"), int)
        ):
            return persisted
        return {}

    def output_digest(self, output_path: Path) -> str | None:
        return self._read_receipt(output_path).get("output_sha256")

    def verified_output_digest(self, output_path: Path, manifest: dict[str, Any]) -> str | None:
        if output_path.is_symlink() or not output_path.is_file():
            return None
        pending = self._read_pending_download(output_path)
        receipt = self._read_receipt(output_path)
        digests: set[str] = set()
        if pending:
            identity = self._file_identity(output_path)
            if identity == pending.get("previous_identity") and isinstance(
                previous := pending.get("previous_sha256"), str
            ):
                digests.add(previous)
            if identity[:-1] == pending["incoming_identity"]:
                digests.add(pending["output_sha256"])
        elif receipt.get("replacement_pending") is True:
            if self._file_identity(output_path) == receipt.get("previous_identity"):
                digests.add(receipt["output_sha256"])
        else:
            digests.update(
                digest
                for entry in file_entries(manifest, None)
                if entry.get("path") == output_path.name and (digest := recorded_sha256(entry))
            )
            if digest := receipt.get("output_sha256"):
                digests.add(digest)
        if digests and (actual := file_sha256(output_path)) in digests:
            return actual
        return None

    def check_contract_sidecar(self, output_path: Path) -> bool:
        sidecar = self._contract_sidecar_path(output_path)
        owned = bool(self._read_receipt(output_path))
        refuse_unlisted_files(output_path.parent, [sidecar.name], {sidecar.name} if owned else ())
        return owned

    def invalidate_contract_sidecar(self, output_path: Path, digest: str) -> None:
        self.check_contract_sidecar(output_path)
        publish_json(
            self._contract_sidecar_path(output_path),
            {
                "output_name": output_path.name,
                "output_sha256": digest,
                "previous_identity": self._file_identity(output_path),
                "replacement_pending": True,
            },
        )

    def discard_replaced_contract(self, output_path: Path, digest: str) -> None:
        receipt = self._read_receipt(output_path)
        if receipt.get("replacement_pending") is True and receipt["output_sha256"] == digest:
            self._contract_sidecar_path(output_path).unlink()

    def _owned_outputs(self) -> dict[str, set[str]]:
        return owned_table_paths(self.output_dir, read_source_manifest(self.output_dir))

    def _read_persisted_contract_id(self, output_path: Path) -> str | None:
        persisted = self._read_receipt(output_path)
        if (
            not persisted
            or persisted.get("replacement_pending")
            or persisted.get("synthetic_months")
            or output_path.is_symlink()
            or not output_path.is_file()
        ):
            return None
        stat = output_path.stat()
        if (stat.st_size, stat.st_mtime_ns) != (persisted.get("output_size"), persisted.get("output_mtime_ns")):
            return None
        return persisted["source_contract_id"]

    def _restore_persisted_provenance(self, output_path: Path) -> None:
        hashes = self._read_receipt(output_path).get("content_hashes")
        if isinstance(hashes, dict):
            self._content_hashes = {str(url): str(digest) for url, digest in hashes.items()}

    def _write_contract_sidecar(self, output_path: Path) -> None:
        stat = output_path.stat()
        sidecar = {
            "output_name": output_path.name,
            "output_sha256": file_sha256(output_path),
            "output_size": stat.st_size,
            "output_mtime_ns": stat.st_mtime_ns,
            "source_contract": self.source_contract(),
            "source_contract_id": self.source_contract_id(),
            "content_hashes": dict(self._content_hashes),
            "source_provenance": self.source_provenance(),
        }
        self._contract_sidecar_path(output_path).write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")

    def _prepare_output_dir(self) -> None:
        if generation_in_progress(self.output_dir):
            self.force_redownload = True
        self.output_dir.mkdir(parents=True, exist_ok=True)
        recover_staged_moves(self.output_dir, self._refresh_pending_download)

    def download(self) -> Path:
        self._prepare_output_dir()
        return self._download_and_process_trips()

    def _download_and_process_trips(self) -> Path:
        output_path = self.output_dir / self.output_filename(self._OUTPUT_FILENAME)

        self.check_pending_download(output_path)
        if output_path.exists() and not self.force_redownload and not self._read_pending_download(output_path):
            persisted_id = self._read_persisted_contract_id(output_path)
            if persisted_id is None:
                self.logger.warning("Existing %s has no source-contract evidence; regenerating.", output_path.name)
            elif persisted_id != self.source_contract_id():
                self.logger.warning(
                    "Existing %s was generated under a different source contract "
                    "(%s...); regenerating for the current pin (%s...).",
                    output_path.name,
                    persisted_id[:12],
                    self.source_contract_id()[:12],
                )
            elif self._has_requested_layout(output_path):
                self._restore_persisted_provenance(output_path)
                if self.parquet_codec:
                    import pyarrow.parquet as pq

                    self._table_row_counts[self._TABLE_NAME] = pq.ParquetFile(output_path).metadata.num_rows
                self.log_verbose(self._SKIP_EXISTING_MESSAGE)
                return output_path

        self.log_verbose(f"Downloading {self._DOWNLOAD_LOG_LABEL} data for {self.year}")
        self.log_verbose(f"  Months: {self.months}")
        self.log_verbose(f"  Sample rate: {self.sample_rate:.4f}")

        total_rows = 0
        sidecar = self._contract_sidecar_path(output_path).name
        manifest = read_source_manifest(self.output_dir)
        owned: dict[str, set[str]] = {}
        if self.verified_output_digest(output_path, manifest):
            owned.setdefault(self._TABLE_NAME, set()).add(output_path.name)
        if self.check_contract_sidecar(output_path):
            owned.setdefault(self._TABLE_NAME, set()).add(sidecar)

        pending = {}

        def record_replacement(moves: Mapping[str, Path]) -> None:
            nonlocal pending
            staged = moves[output_path.name]
            previous = (
                self.verified_output_digest(output_path, manifest)
                if output_path.name in owned.get(self._TABLE_NAME, ())
                else None
            )
            refuse_unlisted_files(self.output_dir, [output_path.name], {output_path.name} if previous else ())
            self.check_contract_sidecar(output_path)
            pending = self.record_pending_download(
                output_path, staged, self.output_digest(staged) or file_sha256(staged), previous
            )

        with publishing_files(
            self.output_dir, owned, [output_path.name], companions=[sidecar], before_publish=record_replacement
        ) as work:
            staged = work / output_path.name
            if self.parquet_codec:
                total_rows = self._write_parquet(staged, self._TABLE_NAME, self._month_batches())
            else:
                with self.open_output_file(staged, "wt") as outf:
                    writer = csv.writer(outf)
                    writer.writerow(["trip_id"] + type(self)._COLUMN_PROVIDER())

                    for month in self.months:
                        total_rows += self._process_parquet_file(self._month_url(month), writer, total_rows)
            self._write_contract_sidecar(staged)

        self.clear_pending_download(output_path, pending)
        self._table_row_counts[self._TABLE_NAME] = total_rows
        self.log_verbose(f"  {self._TABLE_NAME}: {total_rows} rows total")
        return output_path

    def _fetch_month_frame(self, url: str) -> tuple[Any, str]:
        import pyarrow.parquet as pq

        fd, tmp_name = tempfile.mkstemp(suffix=".parquet")
        os.close(fd)
        try:
            download_to_file(url, tmp_name, timeout=120)
            with open(tmp_name, "rb") as handle:
                actual_sha256 = hashlib.sha256(handle.read()).hexdigest()
            expected_sha256 = PINNED_SOURCE_SHA256.get(url)
            if expected_sha256 is not None and actual_sha256 != expected_sha256:
                raise ChecksumMismatchError(path=url, expected_sha256=expected_sha256, actual_sha256=actual_sha256)
            return pq.read_table(tmp_name).to_pandas(), actual_sha256
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)

    def _month_url(self, month: int) -> str:
        url = f"{TLC_BASE_URL}/{self._URL_PREFIX}_{self.year}-{month:02d}.parquet"
        self.log_verbose(f"  Processing {self.year}-{month:02d}...")
        return url

    def _month_batches(self) -> Any:
        total = 0
        for month in self.months:
            df = self._read_month(self._month_url(month))
            rows = self._map_frame_to_rows(df, total)
            total += len(df)
            del df
            while chunk := list(islice(rows, PARQUET_SLICE_ROWS)):
                yield from self._arrow_table(self._TABLE_NAME, list(zip(*chunk))).to_batches()
            del rows

    def _process_parquet_file(self, url: str, writer: csv.writer, start_trip_id: int) -> int:
        df = self._read_month(url)
        writer.writerows(self._map_frame_to_rows(df, start_trip_id))
        return len(df)

    def _read_month(self, url: str) -> Any:
        try:
            df, actual_sha256 = self._fetch_month_frame(url)
        except ChecksumMismatchError:
            raise
        except Exception as e:
            raise TripSourceUnavailable(
                f"NYC TLC {self._TAXI_LABEL} trip data {url} could not be retrieved ({type(e).__name__}: {e}). "
                "Retry once the TLC source is reachable, or set allow_synthetic_fallback=true to generate "
                "synthetic data with benchbox-datagen instead."
            ) from e
        self._content_hashes[url] = actual_sha256

        if self.sample_rate < 1.0:
            sample_size = max(1, int(len(df) * self.sample_rate))
            df = df.sample(n=sample_size, random_state=self.seed)
        return df

    @staticmethod
    def _clean_csv_value(value: Any, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, float):
            if value != value:
                return default
            if value.is_integer():
                return int(value)
            return value
        value_type = type(value).__name__
        if value_type == "NaTType":
            return default
        if value_type == "Timestamp" or isinstance(value, datetime):
            try:
                return value.strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, AttributeError):
                return default
        if isinstance(value, (np.integer,)):
            return int(value)
        if isinstance(value, (np.floating,)):
            rounded = float(value)
            if rounded != rounded:
                return default
            return int(rounded) if rounded.is_integer() else rounded
        if isinstance(value, (np.bool_,)):
            return int(value)
        return value

    @staticmethod
    def _normalize_sr_flag(value: Any) -> str:
        if value is None:
            return "N"
        if isinstance(value, float) and value != value:
            return "N"
        text = str(value).strip().lower()
        return "Y" if text in ("1", "1.0", "y", "yes", "true") else "N"

    def _source_series(self, df: Any, column: str) -> Any | None:
        present = [name for name in self._COLUMN_ALIASES.get(column, (column,)) if name in df.columns]
        if not present:
            return None
        series = df[present[0]]
        for name in present[1:]:
            if series.dtype == object:
                missing = np.fromiter((value is None for value in series), dtype=bool, count=len(series))
                if missing.any():
                    series = series.where(~missing, df[name])
        return series

    def _clean_series(self, series: Any, default: Any) -> list:
        dtype = series.dtype
        kind = dtype.kind
        if kind == "M":
            text = series.dt.strftime("%Y-%m-%d %H:%M:%S")
            return text.where(series.notna(), default).tolist()
        if kind == "f":
            values = series.to_numpy(dtype="float64", na_value=np.nan)
            missing = np.isnan(values)
            integral = np.isfinite(values) & (values == np.floor(values))
            cleaned = values.astype(object)
            cleaned[integral] = values[integral].astype(np.int64).astype(object)
            cleaned[missing] = default
            return cleaned.tolist()
        if isinstance(dtype, np.dtype) and kind in "iu":
            return series.tolist()
        if isinstance(dtype, np.dtype) and kind == "b":
            return series.astype(np.int64).tolist()
        return [self._clean_csv_value(value, default) for value in series.astype(object).tolist()]

    @staticmethod
    def _cent_series(series: Any, count: int) -> list[str]:
        if series is None:
            return ["0.00"] * count
        values = series.to_numpy(dtype="float64", na_value=np.nan)
        return [f"{value:.2f}" for value in np.where(np.isnan(values), 0.0, values).tolist()]

    def _map_frame_to_rows(self, df: Any, start_trip_id: int) -> Any:
        count = len(df)
        schema = NYC_TAXI_SCHEMA[self._TABLE_NAME]["columns"]
        columns: list[Any] = [range(start_trip_id, start_trip_id + count)]
        for column in type(self)._COLUMN_PROVIDER():
            default = self._COLUMN_DEFAULTS.get(column, 0)
            series = self._source_series(df, column)
            if schema[column]["type"] == MONEY_TYPE:
                columns.append(self._cent_series(series, count))
                continue
            if series is None:
                values = [self._clean_csv_value(default, default)] * count
            else:
                values = self._clean_series(series, default)
            if column == "sr_flag":
                values = [self._normalize_sr_flag(value) for value in values]
            columns.append(values)
        return zip(*columns)

    def get_download_stats(self) -> dict:
        stats = {
            "source": "nyc-tlc",
            "scale_factor": self.scale_factor,
            "sample_rate": self.sample_rate,
            "year": self.year,
            "months": self.months,
            "seed": self.seed,
            "row_counts": dict(self._table_row_counts),
            "source_provenance": self.source_provenance(),
        }
        return {"taxi_type": self._STATS_TAXI_TYPE, **stats} if self._STATS_TAXI_TYPE is not None else stats

    def source_provenance(self) -> dict[str, Any]:
        urls = set(self.source_contract()["urls"])
        expected = {url: PINNED_SOURCE_SHA256[url] for url in urls if url in PINNED_SOURCE_SHA256}
        observed = {url: self._content_hashes[url] for url in urls if url in self._content_hashes}
        eligible = bool(urls) and set(expected) == urls == set(observed) and expected == observed
        return {
            "source": "remote" if observed else "unknown",
            "expected_sha256": expected,
            "observed_sha256": observed,
            "promotion_eligible": eligible,
        }


class NYCTaxiDataDownloader(_TripDataDownloader):
    _TABLE_NAME = "trips"
    _OUTPUT_FILENAME = "trips.csv"
    _URL_PREFIX = "yellow_tripdata"
    _LOGGER_NAME = "benchbox.core.nyctaxi.downloader"
    _TAXI_LABEL = "Yellow"
    _DOWNLOAD_LOG_LABEL = "NYC Taxi"
    _SKIP_EXISTING_MESSAGE = "Trips data already exists, skipping"
    _COLUMN_PROVIDER = get_trips_columns
    _COLUMN_ALIASES = {
        "vendor_id": ("VendorID", "vendorid"),
        "pickup_datetime": ("tpep_pickup_datetime", "pickup_datetime"),
        "dropoff_datetime": ("tpep_dropoff_datetime", "dropoff_datetime"),
        "pickup_location_id": ("PULocationID", "pulocationid"),
        "dropoff_location_id": ("DOLocationID", "dolocationid"),
        "rate_code_id": ("RatecodeID", "ratecodeid"),
        "airport_fee": ("airport_fee", "Airport_fee"),
    }
    _COLUMN_DEFAULTS = {
        "vendor_id": 1,
        "pickup_datetime": "",
        "dropoff_datetime": "",
        "passenger_count": 1,
        "rate_code_id": 1,
        "store_and_fwd_flag": "N",
        "payment_type": 1,
    }

    def download(self) -> dict[str, Path]:
        self._prepare_output_dir()
        tables = {"taxi_zones": self._generate_taxi_zones(), "trips": self._download_and_process_trips()}
        listed = {name for names in self._owned_outputs().values() for name in names}
        refuse_unlisted_files(self.output_dir, [tables["taxi_zones"].name], listed)
        return tables

    def _generate_taxi_zones(self) -> Path:
        output_path = self.output_dir / self.output_filename("taxi_zones.csv")

        if output_path.exists() and not self.force_redownload and self._has_requested_layout(output_path):
            if self.parquet_codec:
                self._table_row_counts["taxi_zones"] = len(TAXI_ZONES_DATA)
            self.log_verbose("Taxi zones already exist, skipping")
            return output_path

        self.log_verbose("Generating taxi zones table")

        header = ["location_id", "borough", "zone", "service_zone"]
        with publishing_files(self.output_dir, self._owned_outputs(), [output_path.name]) as work:
            if self.parquet_codec:
                table = self._arrow_table("taxi_zones", list(zip(*TAXI_ZONES_DATA)))
                self._write_parquet(work / output_path.name, "taxi_zones", table.to_batches())
            else:
                with self.open_output_file(work / output_path.name, "wt") as f:
                    writer = csv.writer(f)
                    writer.writerow(header)
                    writer.writerows(TAXI_ZONES_DATA)

        self._table_row_counts["taxi_zones"] = len(TAXI_ZONES_DATA)
        self.log_verbose(f"  taxi_zones: {len(TAXI_ZONES_DATA)} rows")
        return output_path


class GreenTaxiDataDownloader(_TripDataDownloader):
    _TABLE_NAME = "green_trips"
    _OUTPUT_FILENAME = "green_trips.csv"
    _URL_PREFIX = "green_tripdata"
    _LOGGER_NAME = "benchbox.core.nyctaxi.downloader.green"
    _TAXI_LABEL = "Green"
    _DOWNLOAD_LOG_LABEL = "Green Taxi"
    _SKIP_EXISTING_MESSAGE = "Green trips data already exists, skipping"
    _COLUMN_PROVIDER = get_green_trips_columns
    _STATS_TAXI_TYPE = "green"
    _COLUMN_ALIASES = {
        "vendor_id": ("VendorID", "vendorid"),
        "pickup_datetime": ("lpep_pickup_datetime", "pickup_datetime"),
        "dropoff_datetime": ("lpep_dropoff_datetime", "dropoff_datetime"),
        "rate_code_id": ("RatecodeID", "ratecodeid"),
        "pickup_location_id": ("PULocationID", "pulocationid"),
        "dropoff_location_id": ("DOLocationID", "dolocationid"),
    }
    _COLUMN_DEFAULTS = {
        "vendor_id": 1,
        "pickup_datetime": "",
        "dropoff_datetime": "",
        "store_and_fwd_flag": "N",
        "rate_code_id": 1,
        "passenger_count": 1,
        "payment_type": 1,
        "trip_type": 1,
    }


class HVFHVDataDownloader(_TripDataDownloader):
    HVFHV_START_YEAR, HVFHV_START_MONTH = 2019, 2

    _TABLE_NAME = "hvfhv_trips"
    _OUTPUT_FILENAME = "hvfhv_trips.csv"
    _URL_PREFIX = "fhvhv_tripdata"
    _LOGGER_NAME = "benchbox.core.nyctaxi.downloader.hvfhv"
    _TAXI_LABEL = "HVFHV"
    _DOWNLOAD_LOG_LABEL = "HVFHV"
    _SKIP_EXISTING_MESSAGE = "HVFHV trips data already exists, skipping"
    _COLUMN_PROVIDER = get_hvfhv_trips_columns
    _STATS_TAXI_TYPE = "hvfhv"
    _COLUMN_ALIASES = {
        "pickup_location_id": ("PULocationID", "pulocationid"),
        "dropoff_location_id": ("DOLocationID", "dolocationid"),
    }
    _COLUMN_DEFAULTS = {
        "hvfhs_license_num": "HV0003",
        "dispatching_base_num": "",
        "originating_base_num": "",
        "request_datetime": "",
        "on_scene_datetime": "",
        "pickup_datetime": "",
        "dropoff_datetime": "",
        "shared_request_flag": "N",
        "shared_match_flag": "N",
        "access_a_ride_flag": "N",
        "wav_request_flag": "N",
        "wav_match_flag": "N",
    }

    def _default_months(self, year: int) -> list[int]:
        return list(range(self.HVFHV_START_MONTH if year == self.HVFHV_START_YEAR else 1, 13))


class FHVDataDownloader(_TripDataDownloader):
    _TABLE_NAME = "fhv_trips"
    _OUTPUT_FILENAME = "fhv_trips.csv"
    _URL_PREFIX = "fhv_tripdata"
    _LOGGER_NAME = "benchbox.core.nyctaxi.downloader.fhv"
    _TAXI_LABEL = "FHV"
    _DOWNLOAD_LOG_LABEL = "FHV"
    _SKIP_EXISTING_MESSAGE = "FHV trips data already exists, skipping"
    _COLUMN_PROVIDER = get_fhv_trips_columns
    _STATS_TAXI_TYPE = "fhv"
    _COLUMN_ALIASES = {
        "dispatching_base_num": ("dispatching_base_num", "dispatching_base_number", "Dispatching_base_num"),
        "affiliated_base_number": ("Affiliated_base_number", "affiliated_base_num"),
        "pickup_datetime": ("pickup_datetime", "Pickup_datetime"),
        "dropoff_datetime": ("dropOff_datetime", "dropoff_datetime", "Dropoff_datetime"),
        "pickup_location_id": ("PUlocationID", "PULocationID", "pulocationid"),
        "dropoff_location_id": ("DOlocationID", "DOLocationID", "dolocationid"),
        "sr_flag": ("SR_Flag", "sr_flag"),
    }
    _COLUMN_DEFAULTS = {
        "dispatching_base_num": "",
        "affiliated_base_number": "",
        "pickup_datetime": "",
        "dropoff_datetime": "",
        "sr_flag": "N",
    }
