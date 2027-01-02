from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from benchbox.core.platform_manifest import (
    DEFAULT_EXECUTION_ENGINE,
    PLATFORM_MANIFEST,
    get_all_platform_aliases,
    get_platform_manifest_entry,
)

_PLATFORM_QUALIFIER = re.compile(r"(?P<name>.+?)(?: \((?P<label>[^()]+)\)|:(?P<selector>[\w-]+))")
_MODE_SUFFIXES = {"sql": "-sql", "dataframe": "-df"}

VARIANT_SEPARATORS = ("~", "+", "@", "!", "^", "=")
NO_GATEWAY = "native"
NATIVE_EXECUTION_CLASS = "native"
NATIVE_TABLE_MODE = "native"
MONEY_TYPE_KEY = "money_type"
FLOAT_MONEY = "float"
EXACT_MONEY = "exact"
NO_MONEY = "none"
UNKNOWN_MONEY = "unknown"
REFUSED_MONEY = "refused"
ENGINE_MONEY_MODES = {
    "cudf": REFUSED_MONEY,
    "dask": FLOAT_MONEY,
    "datafusion": EXACT_MONEY,
    "lakesail": EXACT_MONEY,
    "pandas": FLOAT_MONEY,
    "polars": EXACT_MONEY,
    "pyspark": EXACT_MONEY,
    "sqlite": REFUSED_MONEY,
}
MONEY_SEPARATOR = "="
_EXTERNAL_FORMAT_LABELS = {
    "csv": "CSV",
    "dat": "DAT",
    "delta": "Delta Lake",
    "ducklake": "DuckLake",
    "mixed": "mixed formats",
    "orc": "ORC",
    "tbl": "TBL",
}


class VariantIdError(ValueError):
    pass


def engine_money_mode(platform: str | None) -> str | None:
    engine = str(platform or "").lower().removesuffix("-df")
    return ENGINE_MONEY_MODES.get("sqlite" if engine == "sqlite3" else engine)


def _variant_part(label: str, value: str) -> str:
    if not value or any(separator in value for separator in VARIANT_SEPARATORS):
        raise VariantIdError(
            f"Variant {label} {value!r} must be non-empty and must not contain '~', '+', '@', '!', '^' or '='"
        )
    return value


def table_mode_tag(table_mode: str | None, external_format: str | None = None) -> str | None:
    if not table_mode or table_mode == NATIVE_TABLE_MODE:
        return None
    return f"{table_mode}-{external_format}" if external_format else table_mode


def table_mode_label(tag: str | None) -> str:
    if not tag:
        return NATIVE_TABLE_MODE
    table_mode, _, external_format = tag.partition("-")
    if not external_format:
        return table_mode
    return f"{table_mode} {_EXTERNAL_FORMAT_LABELS.get(external_format, external_format.capitalize())}"


def manifest_default_deployment(platform: str | None) -> str | None:
    entry = get_platform_manifest_entry(get_all_platform_aliases().get(platform, platform)) if platform else None
    default = entry.capabilities.get("default_deployment") if entry else None
    return str(default) if default else None


def append_variant_suffix(
    base: str,
    platform: str | None,
    deployment: str | None = None,
    requested_engine: str | None = DEFAULT_EXECUTION_ENGINE,
    gateway: str | None = None,
    execution_class: str | None = None,
    table_tag: str | None = None,
    money_arithmetic: str | None = None,
) -> str:
    variant = _variant_part("platform", base)
    default = manifest_default_deployment(platform)
    if deployment and deployment != default:
        variant += "~" + _variant_part("deployment", deployment)
    if requested_engine and requested_engine != DEFAULT_EXECUTION_ENGINE:
        variant += "+" + _variant_part("execution engine", requested_engine)
    if gateway and gateway != NO_GATEWAY:
        variant += "@" + _variant_part("gateway", gateway)
    if table_tag:
        variant += "!" + _variant_part("table mode", table_tag)
    if execution_class and execution_class != NATIVE_EXECUTION_CLASS:
        variant += "^" + _variant_part("execution class", execution_class)
    if money_arithmetic in (FLOAT_MONEY, UNKNOWN_MONEY):
        variant += MONEY_SEPARATOR + money_arithmetic
    return variant


def derive_variant_id(
    platform: str,
    deployment: str | None = None,
    requested_engine: str | None = DEFAULT_EXECUTION_ENGINE,
    gateway: str | None = None,
    execution_class: str | None = None,
) -> str:
    return append_variant_suffix(platform, platform, deployment, requested_engine, gateway, execution_class)


def _manifest_entry(token: str) -> Any:
    entry = get_platform_manifest_entry(get_all_platform_aliases().get(token, token))
    if entry is not None:
        return entry
    return next(
        (
            item
            for item in PLATFORM_MANIFEST
            if str(item.metadata.get("display_name", "")).lower().replace(" ", "-") == token
        ),
        None,
    )


def without_sql_mode_suffix(token: str) -> str:
    base = token.removesuffix("-sql")
    if base == token or _manifest_entry(token) is not None or _manifest_entry(base) is None:
        return token
    return base


def platform_name_without_sql_mode(name: str) -> str:
    slug = name.lower().replace(" ", "-")
    return name[: -len(" SQL")] if without_sql_mode_suffix(slug) != slug else name


def _adapter_class_entry(token: str) -> Any:
    wanted = re.sub(r"[^a-z0-9]", "", token).removesuffix("adapter")
    return next(
        (
            item
            for item in PLATFORM_MANIFEST
            if item.adapter and item.adapter.class_name.removesuffix("Adapter").lower() == wanted
        ),
        None,
    )


def _named_platform(token: str) -> tuple[Any, str | None]:
    slug = token.replace(" ", "-")
    entry = _manifest_entry(slug)
    if entry is not None:
        implied = next((alias.implied_mode for alias in entry.aliases if alias.name == slug), None)
        return entry, implied
    for mode, suffix in _MODE_SUFFIXES.items():
        base = _manifest_entry(slug.removesuffix(suffix)) if slug.endswith(suffix) else None
        if base is not None:
            return base, mode
    return _adapter_class_entry(slug), None


def execution_modes_of(name: str) -> tuple[str, ...]:
    entry, named_mode = _named_platform(name.strip().lower())
    if named_mode:
        return (named_mode,)
    if entry is None:
        return ()
    if entry.key.endswith(_MODE_SUFFIXES["dataframe"]):
        return ("dataframe",)
    return tuple(mode for mode in _MODE_SUFFIXES if entry.capabilities.get(f"supports_{mode}"))


def deployment_choices_of(name: str) -> tuple[str, ...]:
    entry, _ = _named_platform(name.strip().lower())
    return tuple(entry.capabilities.get("deployment_modes") or ()) if entry is not None else ()


def values_named_by(selector: str) -> tuple[bool, bool]:
    token = selector.strip().lower()
    entry, named_mode = _named_platform(token)
    if entry is None and (match := _PLATFORM_QUALIFIER.fullmatch(token)):
        qualifier = match["label"] or match["selector"]
        if qualifier not in _MODE_SUFFIXES:
            return _named_platform(match["name"])[1] is not None, True
        return True, False
    return named_mode is not None, False


def selectable_platform_id(name: str, execution_mode: str | None = None, deployment: str | None = None) -> str:
    token = name.strip().lower()
    recorded_deployment, deployment = deployment, None
    entry, named_mode = _named_platform(token)
    if entry is None and (match := _PLATFORM_QUALIFIER.fullmatch(token)):
        qualifier = match["label"] or match["selector"]
        if qualifier in _MODE_SUFFIXES:
            execution_mode = qualifier
        else:
            deployment = qualifier
        entry, named_mode = _named_platform(match["name"])
    if entry is None:
        return token
    if deployment is None and recorded_deployment in (entry.capabilities.get("deployment_modes") or ()):
        deployment = recorded_deployment
    default_deployment = manifest_default_deployment(entry.key)
    dedicated = get_platform_manifest_entry(f"{entry.key}-{deployment or default_deployment}")
    if dedicated is not None:
        entry, deployment = dedicated, None
    selected = entry.key
    mode = named_mode or execution_mode
    if mode in _MODE_SUFFIXES and mode != entry.capabilities.get("default_mode"):
        selected += _MODE_SUFFIXES[mode]
    if deployment and deployment != default_deployment:
        selected += f":{deployment}"
    return selected


def resolve_variant_platform_id(candidates: Iterable[str | None], execution_mode: str | None = None) -> str | None:
    tokens = [
        candidate.strip().lower().removesuffix(" (dataframe)").removesuffix(" (sql)").replace(" ", "-")
        for candidate in candidates
        if candidate
    ]
    for token in map(without_sql_mode_suffix, tokens):
        entry = _manifest_entry(token)
        if entry is not None:
            for alias in entry.aliases:
                if alias.implied_mode and (
                    alias.implied_mode == execution_mode or (execution_mode is None and alias.name == token)
                ):
                    return alias.name
            return entry.key
    return tokens[0] if tokens else None
