from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import Any

PROFILE_MODULE_SUFFIX = "_tpcdi_rewrites"
PROFILE_PACKAGE = "benchbox.sql_compat.rules.query_adapter"
PROFILE_ATTRIBUTE = "TPCDI_PROFILE"

INGEST_NATIVE = "read_csv"
XML_NATIVE = "webbed"
XML_CLIENT = "client_python"
APPLY_TRANSACTION = "update_insert_transaction"
APPLY_SHADOW_SWAP = "shadow_swap"
APPLY_DELTA_COMMIT = "delta_commit"
EXECUTION_SQL = "sql"
EXECUTION_DATAFRAME = "dataframe"
SHARED_APPEND_TABLE = "dimessages"
UNSAFE_REBUILD_REFUSAL = (
    "UPDATE has no safe rendering: rebuilding the table needs a build under a new name, and dropping "
    "the table before it is read destroys it"
)
STRATEGY_KEYS = ("ingest", "xml", "apply", "boolean")
NATIVE_INGEST_STRATEGIES = (INGEST_NATIVE,)
NATIVE_XML_STRATEGIES = (XML_NATIVE,)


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
    ddl_options: Mapping[str, Any] = field(default_factory=dict)
    type_map: Mapping[str, str] = field(default_factory=dict)
    flag_type_map: Mapping[str, str] = field(default_factory=dict)
    rule_ids: tuple[str, ...] = ()
    execution_mode: str = EXECUTION_SQL
    atomic_table_replacement: bool = True
    update_refusal: str = ""
    companion_packages: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        missing = [key for key in STRATEGY_KEYS if not self.strategies.get(key)]
        if missing:
            raise ValueError(f"TPC-DI profile {self.platform!r} names no strategy for {', '.join(missing)}")

    @property
    def native_ingest(self) -> bool:
        return self.strategies["ingest"] in NATIVE_INGEST_STRATEGIES

    @property
    def client_xml(self) -> bool:
        return self.strategies["xml"] == XML_CLIENT

    @property
    def shadow_swap(self) -> bool:
        return self.strategies["apply"] == APPLY_SHADOW_SWAP

    @property
    def qualified_requirements(self) -> tuple[str, ...]:
        packages = {self.engine_package: self.qualified_version, **self.companion_packages}
        return tuple(f"{package}=={version}" if version else package for package, version in sorted(packages.items()))

    @property
    def approved_modifications(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys((*self.appendix_modifications, *self.reporting_modifications, *self.visibility_modifications))
        )

    def strategy_labels(self) -> dict[str, str]:
        return {key: self.strategies[key] for key in STRATEGY_KEYS}


@cache
def tpcdi_profiles() -> Mapping[str, TPCDIPlatformProfile]:
    package = importlib.import_module(PROFILE_PACKAGE)
    profiles: dict[str, TPCDIPlatformProfile] = {}
    for module_info in pkgutil.iter_modules(package.__path__):
        if not module_info.name.endswith(PROFILE_MODULE_SUFFIX):
            continue
        module = importlib.import_module(f"{PROFILE_PACKAGE}.{module_info.name}")
        profile = getattr(module, PROFILE_ATTRIBUTE)
        if profile.platform in profiles:
            raise ValueError(f"TPC-DI profile for {profile.platform!r} is registered twice")
        profiles[profile.platform] = profile
    return dict(sorted(profiles.items()))


def profile_for(key: str) -> TPCDIPlatformProfile | None:
    return tpcdi_profiles().get(key.strip().lower())


def admitted_platforms() -> tuple[str, ...]:
    return tuple(key for key, profile in tpcdi_profiles().items() if profile.admitted)
