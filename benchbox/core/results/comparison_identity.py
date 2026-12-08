from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).with_name("comparison_identity.json")
NOT_RECORDED = "version not recorded"
MAX_VERSION_LENGTH = 120
MINIMUM_NATIVE_LAYOUT_SETTINGS = 3
BELOW_NATIVE_LAYOUT_MINIMUM = "below_native_layout_minimum"
NATIVE_LAYOUT_PROVENANCE_INCOMPLETE = "native_layout_provenance_incomplete"
DATA_GENERATION_FORMAT_UNRECORDED = "data_generation_format_unrecorded"

_TRUST_SUFFIX = re.compile(r"[-_]trust[-_](?:ci|community|local|unknown)", re.IGNORECASE)
_MODE_SUFFIXES = (" (dataframe)", " (sql)")
_DATAGEN_HASH = re.compile(r"[0-9a-f]{64}")
_HISTORICAL_BASE_HASH = {
    "tpch": "a3d4867993df7a580ced7a429356856daff442d282b1d36b1f5ad79e3245d703",
    "tpcds": "6c2327e588ae42b1c2143d42b84085f7ad57db46061637a9dd2aa3b05063095e",
}


@dataclass(frozen=True)
class ComparisonVersion:
    version: str | None
    is_release: bool
    source: str | None

    @property
    def recorded(self) -> bool:
        return self.version is not None

    @property
    def text(self) -> str:
        return self.version if self.version is not None else NOT_RECORDED


@dataclass(frozen=True)
class ComparisonIdentity:
    variant_id: str
    comparison_version: ComparisonVersion

    @property
    def cohort_key(self) -> str:
        return self.variant_id

    @property
    def label(self) -> str:
        version = self.comparison_version
        return f"{self.variant_id} v{version.version}" if version.recorded else f"{self.variant_id} ({NOT_RECORDED})"


@cache
def load_table() -> dict[str, Any]:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def native_parquet_benchmark(raw: object) -> str | None:
    candidate = "".join(character for character in raw.lower() if character.isalnum()) if isinstance(raw, str) else ""
    return candidate if candidate in _HISTORICAL_BASE_HASH else None


@dataclass(frozen=True)
class NativeParquetLayout:
    selector: str
    proven: bool


def native_layout_digest(source: str, tables: Mapping[str, Any]) -> str:
    payload = json.dumps(["benchbox-native-parquet-v2", source, tables], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _layout_receipt_digest(benchmark: Mapping[str, Any], benchmark_id: str) -> str | None:
    receipt = _mapping(benchmark.get("data_generation_layout"))
    source, digest = receipt.get("source"), receipt.get("digest")
    tables = _mapping(receipt.get("tables"))
    if receipt.get("version") != 2 or not isinstance(source, str) or not _DATAGEN_HASH.fullmatch(source):
        return None
    if tables.keys() != NATIVE_PARQUET_TABLES[benchmark_id] or not all(
        _parquet_table_evidence(_mapping(table)) for table in tables.values()
    ):
        return None
    computed = native_layout_digest(source, tables)
    return computed if digest == computed and source == benchmark.get("data_generation_hash") else None


def _parquet_table_evidence(table: Mapping[str, Any]) -> bool:
    writer, rows, files = table.get("writer"), table.get("row_group_size"), table.get("files")
    return (
        table.get("format") == "parquet"
        and isinstance(writer, str)
        and bool(writer)
        and type(rows) is int
        and rows > 0
        and isinstance(files, list)
        and bool(files)
        and all(
            isinstance(columns, list)
            and bool(columns)
            and all(
                isinstance(pair, (list, tuple))
                and len(pair) == 2
                and all(isinstance(part, str) and part for part in pair)
                for pair in columns
            )
            for columns in files
        )
    )


NATIVE_PARQUET_TABLES = {
    "tpch": frozenset(["customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"]),
    "tpcds": frozenset(
        [
            "call_center",
            "catalog_page",
            "catalog_returns",
            "catalog_sales",
            "customer",
            "customer_address",
            "customer_demographics",
            "date_dim",
            "household_demographics",
            "income_band",
            "inventory",
            "item",
            "promotion",
            "reason",
            "ship_mode",
            "store",
            "store_returns",
            "store_sales",
            "time_dim",
            "warehouse",
            "web_page",
            "web_returns",
            "web_sales",
            "web_site",
        ]
    ),
}


def _native_tpc_workload(benchmark: Mapping[str, Any]) -> str | None:
    backend = str(benchmark.get("data_generator_backend") or "").strip().lower()
    return native_parquet_benchmark(benchmark.get("id")) if backend in {"benchbox-datagen", "native"} else None


def _recorded_table_format(bundle: Mapping[str, Any], benchmark: Mapping[str, Any]) -> Any:
    return benchmark.get("data_generation_format") or _mapping(bundle.get("config")).get("table_format")


def native_input_format_unrecorded(bundle: Mapping[str, Any]) -> bool:
    benchmark = _mapping(bundle.get("benchmark"))
    if benchmark.get("data_generation_format") == "unrecorded":
        return native_parquet_benchmark(benchmark.get("id")) is not None
    return _native_tpc_workload(benchmark) is not None and _recorded_table_format(bundle, benchmark) is None


def data_layout(bundle: Mapping[str, Any]) -> NativeParquetLayout | None:
    benchmark = _mapping(bundle.get("benchmark"))
    benchmark_id = _native_tpc_workload(benchmark)
    if benchmark_id is None:
        return None
    effective_format = benchmark.get("data_generation_format")
    if _recorded_table_format(bundle, benchmark) not in ("parquet", "mixed-parquet", "unverified-parquet"):
        return None
    if effective_format == "parquet":
        digest = _layout_receipt_digest(benchmark, benchmark_id)
        if digest is not None:
            return NativeParquetLayout(f"native-parquet-v2-{digest}", proven=True)
    recorded = benchmark.get("data_generation_hash")
    if isinstance(recorded, str) and _DATAGEN_HASH.fullmatch(recorded):
        if recorded not in (_HISTORICAL_BASE_HASH[benchmark_id], benchmark.get("data_generation_base_hash")):
            return NativeParquetLayout(f"native-parquet-{recorded}", proven=False)
        if effective_format is None:
            return None
    return NativeParquetLayout("native-parquet-unverified", proven=False)


def native_layout_setting(variant_id: str, tuning_mode: str | None) -> str:
    return variant_id if not tuning_mode or tuning_mode == "notuning" else f"{variant_id} ({tuning_mode})"


def platform_key(bundle: Mapping[str, Any]) -> str:
    name = _mapping(bundle.get("platform")).get("name")
    token = _TRUST_SUFFIX.sub("", str(name or "")).strip().lower()
    for suffix in _MODE_SUFFIXES:
        token = token.removesuffix(suffix)
    return token.replace(" ", "-")


def _read_field(bundle: Mapping[str, Any], path: str) -> str | None:
    value: Any = bundle
    for part in path.split("."):
        value = _mapping(value).get(part)
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    text = str(value).strip()
    if not text or text.lower() in load_table()["unrecorded_values"]:
        return None
    return text[:MAX_VERSION_LENGTH]


def resolve_comparison_version(bundle: Mapping[str, Any]) -> ComparisonVersion:
    table = load_table()
    entry = {**table["default"], **table["platforms"].get(platform_key(bundle), {})}
    for path in entry["fields"]:
        version = _read_field(bundle, path)
        if version is not None:
            return ComparisonVersion(version, re.search(entry["pre_release"], version) is None, path)
    return ComparisonVersion(None, False, None)


def comparison_identity(bundle: Mapping[str, Any], variant_id: str) -> ComparisonIdentity:
    return ComparisonIdentity(variant_id, resolve_comparison_version(bundle))
