from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import Any

PROFILE_MODULE_SUFFIX = "_tpcdi_rewrites"
PROFILE_PACKAGE = "benchbox.sql_compat.rules.query_adapter"
PROFILE_ATTRIBUTE = "TPCDI_PROFILE"

INGEST_NATIVE = "read_csv"
XML_CLIENT = "client_python"
APPLY_TRANSACTION = "update_insert_transaction"
APPLY_SHADOW_SWAP = "shadow_swap"
APPLY_INSERT_OVERWRITE = "insert_overwrite"
SHADOW_APPLY_STRATEGIES = (APPLY_SHADOW_SWAP, APPLY_INSERT_OVERWRITE)
APPLY_DELTA_COMMIT = "delta_commit"
EXECUTION_SQL = "sql"
EXECUTION_DATAFRAME = "dataframe"
EXECUTION_MODES = (EXECUTION_SQL, EXECUTION_DATAFRAME)
SHARED_APPEND_TABLE = "dimessages"
SPLIT_AUDIT_MODIFICATION = "split_audit_union_branches"
STRATEGY_KEYS = ("ingest", "xml", "apply", "boolean")
NATIVE_INGEST_STRATEGIES = (INGEST_NATIVE,)


@dataclass(frozen=True)
class TPCDIPlatformProfile:
    platform: str
    dialect: str
    admitted: bool
    engine_package: str
    qualified_version: str
    strategies: Mapping[str, str]
    etl_rewrites: tuple[tuple[str, dict[str, Any]], ...] = ()
    appendix_modifications: tuple[str, ...] = ()
    visibility_modifications: tuple[str, ...] = ()
    reporting_modifications: tuple[str, ...] = ()
    validation_rewrites: tuple[tuple[str, dict[str, Any]], ...] = ()
    ddl_options: Mapping[str, Any] = field(default_factory=dict)
    type_map: Mapping[str, str] = field(default_factory=dict)
    flag_type_map: Mapping[str, str] = field(default_factory=dict)
    rule_ids: tuple[str, ...] = ()
    execution_mode: str = EXECUTION_SQL
    companion_packages: Mapping[str, str] = field(default_factory=dict)
    largest_scale_passed: float | None = None
    server_engine: bool = False
    split_audit: bool = False
    table_format: str = ""
    sql_engine: str | None = None

    def __post_init__(self) -> None:
        missing = [key for key in STRATEGY_KEYS if not self.strategies.get(key)]
        if missing:
            raise ValueError(f"TPC-DI profile {self.platform!r} names no strategy for {', '.join(missing)}")
        if self.strategies["xml"] != XML_CLIENT:
            raise ValueError(
                f"TPC-DI profile {self.platform!r} names XML reader {self.strategies['xml']!r}; "
                f"the only reader is {XML_CLIENT!r}"
            )
        if self.execution_mode not in EXECUTION_MODES:
            raise ValueError(f"TPC-DI profile {self.platform!r} names unknown execution mode {self.execution_mode!r}")

    @property
    def native_ingest(self) -> bool:
        return self.strategies["ingest"] in NATIVE_INGEST_STRATEGIES

    @property
    def shadow_swap(self) -> bool:
        return self.strategies["apply"] in SHADOW_APPLY_STRATEGIES

    @property
    def qualified_packages(self) -> dict[str, str]:
        engine = {} if self.server_engine else {self.engine_package: self.qualified_version}
        return {**engine, **self.companion_packages}

    @property
    def qualified_requirements(self) -> tuple[str, ...]:
        packages = self.qualified_packages
        return tuple(f"{package}=={version}" if version else package for package, version in sorted(packages.items()))

    @property
    def approved_modifications(self) -> tuple[str, ...]:
        split = (SPLIT_AUDIT_MODIFICATION,) if self.split_audit else ()
        modifications = (*self.appendix_modifications, *self.reporting_modifications, *self.visibility_modifications)
        return tuple(dict.fromkeys((*modifications, *split)))

    def strategy_labels(self) -> dict[str, str]:
        return {key: self.strategies[key] for key in STRATEGY_KEYS}


def index_profiles(profiles: Iterable[TPCDIPlatformProfile]) -> Mapping[tuple[str, str], TPCDIPlatformProfile]:
    indexed: dict[tuple[str, str], TPCDIPlatformProfile] = {}
    for profile in profiles:
        key = (profile.platform, profile.execution_mode)
        if key in indexed:
            raise ValueError(f"TPC-DI {key[1]} profile for {key[0]!r} is registered twice")
        indexed[key] = profile
    return dict(sorted(indexed.items()))


@cache
def tpcdi_profiles() -> Mapping[tuple[str, str], TPCDIPlatformProfile]:
    package = importlib.import_module(PROFILE_PACKAGE)
    return index_profiles(
        getattr(importlib.import_module(f"{PROFILE_PACKAGE}.{module_info.name}"), PROFILE_ATTRIBUTE)
        for module_info in pkgutil.iter_modules(package.__path__)
        if module_info.name.endswith(PROFILE_MODULE_SUFFIX)
    )


def profile_for(platform: str, execution_mode: str = EXECUTION_SQL) -> TPCDIPlatformProfile | None:
    return tpcdi_profiles().get((platform.strip().lower(), execution_mode))


def admitted_keys() -> tuple[tuple[str, str], ...]:
    return tuple(key for key, profile in tpcdi_profiles().items() if profile.admitted)
