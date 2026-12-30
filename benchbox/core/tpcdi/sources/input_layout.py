from __future__ import annotations

import os
import re
import shutil
import tempfile
import weakref
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, parse_file_layout
from benchbox.core.data_organization.validation import resolve_data_organization
from benchbox.core.tpcdi.dataframe.common import arrow_type
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import (
    FINWIRE_PATTERN,
    HISTORICAL_PART_TABLES,
    IngestSpec,
    historical_text_paths,
    parse_ingest_spec,
    resolve_paths,
)
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, IngestStep
from benchbox.utils.clock import elapsed_seconds, mono_time

SORTABLE = HISTORICAL_PART_TABLES
CUSTOMER_MGMT = "CustomerMgmt.xml"
OFFERED = (
    "TPC-DI input layouts offer sort=TABLE.COLUMN, cluster=TABLE.COLUMN (two or more columns, Z-order) "
    f"and parts=N, where TABLE is one of {', '.join(SORTABLE)}, as text, Zstandard text (--compression zstd) "
    "or Parquet (--table-format parquet, snappy, zstd or none)"
)
_CODECS = {"text": ("none", "zstd"), "parquet": ("none", "snappy", "zstd")}
_LAYOUT_PLATFORMS = ("duckdb", "datafusion", "clickhouse-local", "polars", "pandas")
_SETTING_NAMES = {
    "partition_by": "partition=",
    "table_partition_configs": "partition=",
    "physical_partitioning": "partition=",
}
_LINES = pacsv.ParseOptions(delimiter="\x1f", quote_char=False, escape_char=False)
_ACTION = re.compile(rb"<TPCDI:Action ")
_ACTION_END = b"</TPCDI:Action>"


@dataclass(frozen=True)
class LayoutRequest:
    sort: dict[str, list[SortColumn]]
    cluster: dict[str, list[str]]
    parts: int
    file_format: str = "text"
    codec: str = "none"

    @property
    def converts(self) -> bool:
        return self.file_format != "text" or self.codec != "none"

    @property
    def native_parts(self) -> int:
        return self.parts if not (self.sort or self.cluster or self.converts) else 1

    def __str__(self) -> str:
        items = [
            f"sort={table}.{column.name}" + (" desc" if column.order.value == "desc" else "")
            for table, columns in self.sort.items()
            for column in columns
        ]
        items += [f"cluster={table}.{column}" for table, columns in self.cluster.items() for column in columns]
        if self.parts > 1:
            items.append(f"parts={self.parts}")
        if self.file_format != "text":
            items.append(f"format={self.file_format}")
        if self.codec != "none":
            items.append(f"compression={self.codec}")
        return ",".join(items)


@dataclass(frozen=True)
class InputLayout:
    directory: Path
    request: LayoutRequest
    seconds: float
    size_bytes: int

    def as_dict(self) -> dict[str, Any]:
        return {"request": str(self.request), "preparation_seconds": self.seconds, "size_bytes": self.size_bytes}

    def remove(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


def refuse_unused_settings(*, compression: bool, table_format: str | None) -> None:
    names = ["--compression (compress_data)"] if compression else []
    if str(table_format or "").lower() in {"parquet", "vortex", "delta", "iceberg"}:
        names.append(f"--table-format {str(table_format).lower()}")
    if names:
        raise ValueError(
            f"TPC-DI does not take {' or '.join(names)} here. Ask for Parquet or Zstandard inputs with "
            "'benchbox run --table-format parquet' or '--compression zstd', or with data_organization= from Python."
        )


def refuse_untested_platform(platform: str | None) -> None:
    if str(platform).split(":")[0].removesuffix("-df") not in _LAYOUT_PLATFORMS:
        raise ValueError(
            f"TPC-DI input layouts and formats are not offered on {platform}; "
            f"they are offered on {', '.join(_LAYOUT_PLATFORMS)}."
        )


def cli_payload(
    tuning: dict[str, Any] | None,
    file_layout: str | None,
    presort: str | None,
    *,
    platform: str | None,
    table_format: str | None,
    codec: str | None,
    level: int | None,
) -> dict[str, Any] | None:
    if presort is not None:
        raise ValueError(f"TPC-DI does not take --presort. {OFFERED}.")
    if table_format is not None and table_format != "parquet":
        refuse_unused_settings(compression=False, table_format=table_format)
    if level is not None:
        raise ValueError(f"TPC-DI does not take a compression level. {OFFERED}.")
    if tuning is None and file_layout is None and table_format is None and codec in (None, "none"):
        return None
    settings = parse_file_layout(file_layout) if file_layout is not None else {}
    output = {"output_format": table_format or "text", "compression": codec or "none"}
    payload = {**(tuning or {}), **settings, **output}
    request_from(DataOrganizationConfig.from_dict(payload))
    if platform is not None:
        refuse_untested_platform(platform)
    return payload


def request_from(config: DataOrganizationConfig) -> LayoutRequest:
    if not config.output_format_chosen:
        raise ValueError(f'A TPC-DI DataOrganizationConfig needs output_format="text" or "parquet". {OFFERED}.')
    output_format = config.output_format if config.output_format in _CODECS else "text"
    codec = config.compression if config.compression in _CODECS.get(config.output_format, ()) else "none"
    offered = replace(
        DataOrganizationConfig(output_format=output_format, compression=codec),
        parts=config.parts,
        table_configs=config.table_configs,
        table_cluster_configs=config.table_cluster_configs,
        table_clustering_methods=config.table_clustering_methods,
    )
    refused = [
        _SETTING_NAMES.get(field.name, f"{field.name}={getattr(config, field.name)!r}")
        for field in fields(config)
        if field.name != "clustering_method" and getattr(config, field.name) != getattr(offered, field.name)
    ]
    if "hilbert" in {config.clustering_method, *config.table_clustering_methods.values()}:
        refused.append("Hilbert clustering")
    if refused:
        raise ValueError(f"TPC-DI input layouts do not offer {', '.join(dict.fromkeys(refused))}. {OFFERED}.")
    steps = {Path(step.source).stem: step for step in INGEST_STEPS}
    schemas = {name: {"columns": {n: {"type": t} for n, t in _spec(steps[name]).columns}} for name in SORTABLE}
    try:
        resolved = resolve_data_organization(config, schemas)
    except ValueError as exc:
        raise ValueError(f"{exc}. {OFFERED}.") from exc
    names = {name.casefold(): name for name in SORTABLE}
    sort = {names[table]: columns for table, columns in resolved.table_configs.items() if columns}
    cluster = {names[table]: columns for table, columns in resolved.table_cluster_configs.items() if columns}
    if single := [f"cluster={table}.{columns[0]}" for table, columns in cluster.items() if len(columns) < 2]:
        raise ValueError(f"{', '.join(single)} names one column; use sort= for one column. {OFFERED}.")
    request = LayoutRequest(sort, cluster, config.parts, output_format, codec)
    if not (sort or cluster or config.parts > 1 or request.converts):
        raise ValueError(f"The data organization settings name no layout. {OFFERED}.")
    return request


def prepare(staging: Path, parent: Path, request: LayoutRequest) -> InputLayout:
    started = mono_time()
    target = Path(tempfile.mkdtemp(prefix="layout-", dir=parent))
    try:
        _copy(staging, target, request)
        size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    layout = InputLayout(target, request, elapsed_seconds(started), size)
    weakref.finalize(layout, shutil.rmtree, target, True)
    return layout


def _copy(staging: Path, target: Path, request: LayoutRequest) -> None:
    native_parts = request.native_parts > 1
    for batch in (1, 2, 3):
        source_dir, target_dir = staging / f"Batch{batch}", target / f"Batch{batch}"
        target_dir.mkdir(parents=True)
        for step in INGEST_STEPS if batch == 1 else INCREMENTAL_INGEST_STEPS:
            source, name = source_dir / step.source, Path(step.source).stem
            parts = request.parts if batch == 1 else 1
            sort, cluster = request.sort.get(name, []), request.cluster.get(name, [])
            members = historical_text_paths(source) if batch == 1 and native_parts and name in SORTABLE else []
            if members and members != [source]:
                for member in members:
                    _link(member, target_dir / member.name)
            elif step.source == FINWIRE_PATTERN and parts > 1:
                tables = [_lines(Path(path)) for path in resolve_paths(str(source))]
                _write_text(pa.concat_tables(tables), target_dir, "FINWIRE", "", parts, "none")
            elif step.source == CUSTOMER_MGMT and parts > 1:
                _split_xml(source, target_dir, parts)
            elif sort or cluster or (name in SORTABLE and (parts > 1 or request.converts)):
                parquet = request.file_format == "parquet"
                typed = _typed(source, _spec(step)) if sort or cluster or parquet else None
                rows = typed if parquet else _lines(source)
                if sort or cluster:
                    rows = rows.take(_order(typed, sort, cluster))
                if parquet:
                    for path, start, length in _part_files(target_dir, name, ".parquet", rows.num_rows, parts):
                        with path.open("xb") as handle:
                            pq.write_table(rows.slice(start, length), handle, compression=request.codec)
                else:
                    suffix = ".txt.zst" if request.codec == "zstd" else ".txt"
                    _write_text(rows, target_dir, name, suffix, parts, request.codec)
            else:
                for path in resolve_paths(str(source)):
                    _link(Path(path), target_dir / Path(path).name)


def _spec(step: IngestStep) -> IngestSpec:
    spec = parse_ingest_spec(step.path.read_text(encoding="utf-8"))
    assert spec is not None
    return spec


def _link(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def _typed(source: Path, spec: IngestSpec) -> pa.Table:
    return pacsv.read_csv(
        source,
        read_options=pacsv.ReadOptions(column_names=[name for name, _ in spec.columns]),
        parse_options=pacsv.ParseOptions(delimiter=spec.delimiter, quote_char=False, escape_char=False),
        convert_options=pacsv.ConvertOptions(
            column_types={name: arrow_type(sql_type) for name, sql_type in spec.columns},
            null_values=[""],
            strings_can_be_null=True,
        ),
    )


def _lines(source: Path) -> pa.Table:
    return pacsv.read_csv(
        source,
        read_options=pacsv.ReadOptions(column_names=["line"]),
        parse_options=_LINES,
        convert_options=pacsv.ConvertOptions(column_types={"line": pa.large_string()}),
    )


def _order(table: pa.Table, sort: list[SortColumn], cluster: list[str]) -> pa.Array:
    if sort:
        return pc.sort_indices(table, sort_keys=[(column.name, f"{column.order.value}ending") for column in sort])
    bits = 63 // len(cluster)
    key = np.zeros(table.num_rows, dtype=np.uint64)
    for position, name in enumerate(cluster):
        rank = pc.rank(table[name], tiebreaker="dense").to_numpy(zero_copy_only=False).astype(np.uint64) - np.uint64(1)
        width = int(rank.max(initial=0)).bit_length()
        rank = rank << np.uint64(max(bits - width, 0)) >> np.uint64(max(width - bits, 0))
        for bit in range(bits):
            key |= ((rank >> np.uint64(bit)) & np.uint64(1)) << np.uint64(bit * len(cluster) + position)
    return pa.array(np.argsort(key, kind="stable"))


def _part_files(directory: Path, stem: str, suffix: str, rows: int, parts: int) -> Iterator[tuple[Path, int, int]]:
    count = max(min(parts, rows), 1)
    edges = [index * rows // count for index in range(count + 1)]
    for index, (start, end) in enumerate(zip(edges, edges[1:])):
        part = f"_{index:0{max(len(str(count - 1)), 2)}d}" if parts > 1 else ""
        yield directory / f"{stem}{part}{suffix}", start, end - start


def _write_text(table: pa.Table, directory: Path, stem: str, suffix: str, parts: int, codec: str) -> None:
    for path, start, length in _part_files(directory, stem, suffix, table.num_rows, parts):
        values = table["line"].slice(start, length).combine_chunks()
        with path.open("xb") as handle:
            with pa.CompressedOutputStream(handle, codec) if codec == "zstd" else nullcontext(handle) as sink:
                if len(values):
                    whole = pa.LargeListArray.from_arrays(pa.array([0, len(values)], pa.int64()), values)
                    sink.write(pc.binary_join(whole, pa.scalar("\n", pa.large_string()))[0].as_buffer())
                    sink.write(b"\n")


def _split_xml(source: Path, directory: Path, parts: int) -> None:
    raw = source.read_bytes()
    starts = [match.start() for match in _ACTION.finditer(raw)]
    end = raw.rindex(_ACTION_END) + len(_ACTION_END)
    for path, first, count in _part_files(directory, source.stem, source.suffix, len(starts), parts):
        stop = starts[first + count] if first + count < len(starts) else end
        with path.open("xb") as handle:
            handle.write(raw[: starts[0]] + raw[starts[first] : stop] + raw[end:])
