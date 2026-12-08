from __future__ import annotations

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


def data_layout(bundle: Mapping[str, Any]) -> NativeParquetLayout | None:
    benchmark = _mapping(bundle.get("benchmark"))
    benchmark_id = native_parquet_benchmark(benchmark.get("id"))
    if benchmark_id is None:
        return None
    backend = str(benchmark.get("data_generator_backend") or "").strip().lower()
    if backend not in {"benchbox-datagen", "native"}:
        return None
    table_format = benchmark.get("data_generation_format")
    if table_format is None:
        table_format = _mapping(bundle.get("config")).get("table_format")
    physical = benchmark.get("data_generation_layout_hash")
    if (
        benchmark.get("data_generation_format") == "parquet"
        and isinstance(physical, str)
        and _DATAGEN_HASH.fullmatch(physical)
    ):
        return NativeParquetLayout(f"native-parquet-{physical}", proven=True)
    if table_format not in ("parquet", "mixed-parquet"):
        return None
    recorded = benchmark.get("data_generation_hash")
    if not isinstance(recorded, str) or not _DATAGEN_HASH.fullmatch(recorded):
        return None
    if recorded in (_HISTORICAL_BASE_HASH[benchmark_id], benchmark.get("data_generation_base_hash")):
        return None
    return NativeParquetLayout(f"native-parquet-{recorded}", proven=False)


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
