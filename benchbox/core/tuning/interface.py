# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import difflib
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, Literal, Optional

from benchbox.core.tuning.hnsw_settings import canonicalize_hnsw_settings, hnsw_settings_errors


class TuningType(Enum):
    PARTITIONING = "partitioning"
    CLUSTERING = "clustering"
    DISTRIBUTION = "distribution"
    SORTING = "sorting"

    PRIMARY_KEYS = "primary_keys"
    FOREIGN_KEYS = "foreign_keys"
    UNIQUE_CONSTRAINTS = "unique_constraints"
    CHECK_CONSTRAINTS = "check_constraints"

    Z_ORDERING = "z_ordering"
    LIQUID_CLUSTERING = "liquid_clustering"
    AUTO_OPTIMIZE = "auto_optimize"
    AUTO_COMPACT = "auto_compact"
    BLOOM_FILTERS = "bloom_filters"
    MATERIALIZED_VIEWS = "materialized_views"

    def __str__(self) -> str:
        return self.value

    @classmethod
    def from_string(cls, value: str) -> "TuningType":
        value_lower = value.lower()
        for tuning_type in cls:
            if tuning_type.value == value_lower:
                return tuning_type
        raise ValueError(f"Invalid tuning type: {value}")

    def is_compatible_with_platform(self, platform: str) -> bool:
        return self in _PLATFORM_COMPATIBILITY_MAP.get(_base_platform_name(platform), frozenset())

    @classmethod
    def is_known_platform(cls, platform: str) -> bool:
        return _base_platform_name(platform) in _KNOWN_COMPATIBILITY_PLATFORMS


def _base_platform_name(platform: str) -> str:
    return platform.split(":", 1)[0].strip().lower()


def _platform_compatibility_map() -> dict[str, frozenset[TuningType]]:
    from benchbox.core.tuning.capability_registry import interface_compatibility_map

    return interface_compatibility_map()


_PLATFORM_COMPATIBILITY_MAP: dict[str, frozenset[TuningType]] = _platform_compatibility_map()


_KNOWN_COMPATIBILITY_PLATFORMS = frozenset(_PLATFORM_COMPATIBILITY_MAP)


_CONSTRAINT_TUNING_TYPES = frozenset(
    {
        TuningType.PRIMARY_KEYS,
        TuningType.FOREIGN_KEYS,
        TuningType.UNIQUE_CONSTRAINTS,
        TuningType.CHECK_CONSTRAINTS,
    }
)


SortOrderType = Literal["ASC", "DESC"]
NullsPositionType = Literal["FIRST", "LAST", "DEFAULT"]


def _reject_unknown_keys(data: Mapping[str, Any], allowed: Sequence[str], context: str) -> None:
    if not isinstance(data, Mapping):
        raise ValueError(f"{context} must be a mapping, got {type(data).__name__}")
    valid = sorted(allowed)
    unknown = [key for key in data if key not in valid]
    if not unknown:
        return
    details: list[str] = []
    for key in unknown:
        matches = difflib.get_close_matches(str(key), valid, n=1)
        details.append(f"'{key}' (did you mean '{matches[0]}'?)" if matches else f"'{key}'")
    raise ValueError(f"Unknown key(s) in {context}: {', '.join(details)}. Valid keys: {', '.join(valid)}")


@dataclass
class TuningColumn:
    name: str
    type: str
    order: int

    sort_order: SortOrderType = "ASC"
    nulls_position: NullsPositionType = "DEFAULT"
    compression: Optional[str] = None

    def __post_init__(self) -> None:
        self._validate_name()
        self._validate_order()
        self._validate_sort_order()
        self._validate_nulls_position()

    def _validate_name(self) -> None:
        if not self.name:
            raise ValueError("Column name cannot be empty")

        if not isinstance(self.name, str):
            raise ValueError("Column name must be a string")

        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", self.name):
            raise ValueError(
                f"Invalid column name format: '{self.name}'. "
                "Column names must start with a letter or underscore and "
                "contain only letters, numbers, and underscores."
            )

    def _validate_order(self) -> None:
        if not isinstance(self.order, int):
            raise ValueError("Column order must be an integer")

        if self.order <= 0:
            raise ValueError("Column order must be a positive integer")

    def _validate_sort_order(self) -> None:
        if self.sort_order not in ("ASC", "DESC"):
            raise ValueError(f"Invalid sort_order: '{self.sort_order}'. Must be 'ASC' or 'DESC'.")

    def _validate_nulls_position(self) -> None:
        if self.nulls_position not in ("FIRST", "LAST", "DEFAULT"):
            raise ValueError(f"Invalid nulls_position: '{self.nulls_position}'. Must be 'FIRST', 'LAST', or 'DEFAULT'.")

    def to_dict(self) -> dict[str, Any]:
        result = {
            "name": self.name,
            "type": self.type,
            "order": self.order,
        }

        if self.sort_order != "ASC":
            result["sort_order"] = self.sort_order
        if self.nulls_position != "DEFAULT":
            result["nulls_position"] = self.nulls_position
        if self.compression is not None:
            result["compression"] = self.compression

        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TuningColumn":
        _reject_unknown_keys(
            data, ("name", "type", "order", "sort_order", "nulls_position", "compression"), "tuning column"
        )
        required_fields = {"name", "type", "order"}
        missing_fields = required_fields - data.keys()
        if missing_fields:
            raise ValueError(f"Missing required fields: {missing_fields}")

        return cls(
            name=data["name"],
            type=data["type"],
            order=data["order"],
            sort_order=data.get("sort_order", "ASC"),
            nulls_position=data.get("nulls_position", "DEFAULT"),
            compression=data.get("compression"),
        )


PartitionStrategyType = Literal["RANGE", "LIST", "HASH", "DATE"]
PartitionGranularityType = Literal["HOURLY", "DAILY", "MONTHLY", "YEARLY"]
SortKeyStyleType = Literal["COMPOUND", "INTERLEAVED", "AUTO"]
SortedIngestionModeType = Literal["off", "auto", "force"]
SortedIngestionMethodType = Literal["auto", "ctas", "z_order", "hilbert", "liquid_clustering", "vacuum_sort"]
DatabricksClusteringStrategyType = Literal["z_order", "liquid_clustering", "liquid_clustering_auto", "none"]
DatabricksPhysicalRenderingType = Literal[
    "databricks_z_order",
    "databricks_liquid_manual",
    "databricks_liquid_auto",
]


@dataclass
class PartitioningConfig:
    columns: list[TuningColumn]
    strategy: PartitionStrategyType = "RANGE"
    granularity: Optional[PartitionGranularityType] = None
    bucket_count: Optional[int] = None
    range_boundaries: Optional[list[Any]] = None

    def __post_init__(self) -> None:
        self._validate_strategy()
        self._validate_bucket_count()

    def _validate_strategy(self) -> None:
        valid_strategies = ("RANGE", "LIST", "HASH", "DATE")
        if self.strategy not in valid_strategies:
            raise ValueError(f"Invalid strategy: '{self.strategy}'. Must be one of {valid_strategies}.")

    def _validate_bucket_count(self) -> None:
        if (
            self.strategy == "HASH"
            and self.bucket_count is not None
            and (not isinstance(self.bucket_count, int) or self.bucket_count <= 0)
        ):
            raise ValueError("bucket_count must be a positive integer for HASH strategy")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "columns": [col.to_dict() for col in self.columns],
        }

        if self.strategy != "RANGE":
            result["strategy"] = self.strategy
        if self.granularity is not None:
            result["granularity"] = self.granularity
        if self.bucket_count is not None:
            result["bucket_count"] = self.bucket_count
        if self.range_boundaries is not None:
            result["range_boundaries"] = self.range_boundaries

        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PartitioningConfig":
        _reject_unknown_keys(
            data, ("columns", "strategy", "granularity", "bucket_count", "range_boundaries"), "partitioning config"
        )
        columns = [TuningColumn.from_dict(col) for col in data.get("columns", [])]
        return cls(
            columns=columns,
            strategy=data.get("strategy", "RANGE"),
            granularity=data.get("granularity"),
            bucket_count=data.get("bucket_count"),
            range_boundaries=data.get("range_boundaries"),
        )


@dataclass
class SortKeyConfig:
    columns: list[TuningColumn]
    style: SortKeyStyleType = "COMPOUND"

    def __post_init__(self) -> None:
        self._validate_style()

    def _validate_style(self) -> None:
        valid_styles = ("COMPOUND", "INTERLEAVED", "AUTO")
        if self.style not in valid_styles:
            raise ValueError(f"Invalid style: '{self.style}'. Must be one of {valid_styles}.")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "columns": [col.to_dict() for col in self.columns],
        }

        if self.style != "COMPOUND":
            result["style"] = self.style

        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SortKeyConfig":
        _reject_unknown_keys(data, ("columns", "style"), "sort key config")
        columns = [TuningColumn.from_dict(col) for col in data.get("columns", [])]
        return cls(
            columns=columns,
            style=data.get("style", "COMPOUND"),
        )


@dataclass
class ClusteringConfig:
    columns: list[TuningColumn]
    bucket_count: Optional[int] = None

    def __post_init__(self) -> None:
        if self.bucket_count is not None and (not isinstance(self.bucket_count, int) or self.bucket_count <= 0):
            raise ValueError("bucket_count must be a positive integer")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "columns": [col.to_dict() for col in self.columns],
        }

        if self.bucket_count is not None:
            result["bucket_count"] = self.bucket_count

        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClusteringConfig":
        _reject_unknown_keys(data, ("columns", "bucket_count"), "clustering config")
        columns = [TuningColumn.from_dict(col) for col in data.get("columns", [])]
        return cls(
            columns=columns,
            bucket_count=data.get("bucket_count"),
        )


@dataclass
class TableTuning:
    table_name: str
    partitioning: Optional[list[TuningColumn]] = None
    clustering: Optional[list[TuningColumn]] = None
    distribution: Optional[list[TuningColumn]] = None
    sorting: Optional[list[TuningColumn]] = None
    reference: bool = False
    columnar: bool = False

    def __post_init__(self) -> None:
        self._validate_table_name()
        self._validate_column_lists()
        self._validate_placement_flags()
        self.validate()

    def _validate_table_name(self) -> None:
        if not self.table_name:
            raise ValueError("Table name cannot be empty")

        if not isinstance(self.table_name, str):
            raise ValueError("Table name must be a string")

        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", self.table_name):
            raise ValueError(
                f"Invalid table name format: '{self.table_name}'. "
                "Table names must start with a letter or underscore and "
                "contain only letters, numbers, and underscores."
            )

    def _validate_column_lists(self) -> None:
        for tuning_type, columns in self._get_tuning_columns().items():
            if columns is not None:
                for i, column in enumerate(columns):
                    if not isinstance(column, TuningColumn):
                        raise ValueError(f"{tuning_type} column at index {i} must be a TuningColumn instance")

    def _validate_placement_flags(self) -> None:
        for flag in ("reference", "columnar"):
            if not isinstance(getattr(self, flag), bool):
                raise ValueError(f"Table tuning '{flag}' must be a boolean")

    def _get_tuning_columns(self) -> dict[str, Optional[list[TuningColumn]]]:
        return {
            "partitioning": self.partitioning,
            "clustering": self.clustering,
            "distribution": self.distribution,
            "sorting": self.sorting,
        }

    def validate(self) -> list[str]:
        errors = []

        if not self.has_any_tuning():
            errors.append("Table tuning must specify at least one tuning configuration")

        errors.extend(self._validate_column_orders())

        errors.extend(self._detect_column_conflicts())

        if self.reference and self.distribution:
            errors.append("A reference table is replicated to every node and cannot also have distribution columns")

        return errors

    def has_any_tuning(self) -> bool:
        return (
            any(columns is not None and len(columns) > 0 for columns in self._get_tuning_columns().values())
            or self.reference
            or self.columnar
        )

    def _validate_column_orders(self) -> list[str]:
        errors = []

        for tuning_type, columns in self._get_tuning_columns().items():
            if columns is not None and len(columns) > 1:
                orders = [col.order for col in columns]
                if len(set(orders)) != len(orders):
                    duplicates = [order for order in set(orders) if orders.count(order) > 1]
                    errors.append(f"{tuning_type} has duplicate column orders: {duplicates}")

        return errors

    def _detect_column_conflicts(self) -> list[str]:
        errors = []

        tuning_columns = {}
        for tuning_type, columns in self._get_tuning_columns().items():
            if columns is not None:
                tuning_columns[tuning_type] = {col.name for col in columns}

        all_columns = {}
        for tuning_type, column_names in tuning_columns.items():
            for col_name in column_names:
                if col_name not in all_columns:
                    all_columns[col_name] = []
                all_columns[col_name].append(tuning_type)

        for col_name, tuning_types in all_columns.items():
            if len(tuning_types) > 1:
                errors.append(f"Column '{col_name}' is used in multiple tuning types: {tuning_types}")

        return errors

    def get_columns_by_type(self, tuning_type: TuningType) -> list[TuningColumn]:
        type_mapping = {
            TuningType.PARTITIONING: self.partitioning,
            TuningType.CLUSTERING: self.clustering,
            TuningType.DISTRIBUTION: self.distribution,
            TuningType.SORTING: self.sorting,
        }

        columns = type_mapping.get(tuning_type)
        return columns if columns is not None else []

    def get_all_columns(self) -> set[str]:
        all_columns = set()
        for columns in self._get_tuning_columns().values():
            if columns is not None:
                all_columns.update(col.name for col in columns)
        return all_columns

    def to_dict(self) -> dict[str, Any]:
        result = {"table_name": self.table_name}

        for tuning_type, columns in self._get_tuning_columns().items():
            if columns is not None:
                result[tuning_type] = [col.to_dict() for col in columns]

        if self.reference:
            result["reference"] = True
        if self.columnar:
            result["columnar"] = True

        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TableTuning":
        _reject_unknown_keys(
            data,
            ("table_name", "partitioning", "clustering", "distribution", "sorting", "reference", "columnar"),
            "table tuning",
        )
        if "table_name" not in data:
            raise ValueError("Missing required field: table_name")

        kwargs = {"table_name": data["table_name"]}

        for tuning_type in ["partitioning", "clustering", "distribution", "sorting"]:
            if tuning_type in data:
                kwargs[tuning_type] = [TuningColumn.from_dict(col_data) for col_data in data[tuning_type]]

        for flag in ("reference", "columnar"):
            if flag in data:
                kwargs[flag] = data[flag]

        return cls(**kwargs)


@dataclass
class BenchmarkTunings:
    benchmark_name: str
    table_tunings: dict[str, TableTuning] = field(default_factory=dict)
    enable_primary_keys: bool = True
    enable_foreign_keys: bool = True

    def __post_init__(self) -> None:
        self._validate_benchmark_name()

    def _validate_benchmark_name(self) -> None:
        if not self.benchmark_name:
            raise ValueError("Benchmark name cannot be empty")

        if not isinstance(self.benchmark_name, str):
            raise ValueError("Benchmark name must be a string")

    def add_table_tuning(self, table_tuning: TableTuning) -> None:
        if not isinstance(table_tuning, TableTuning):
            raise ValueError("table_tuning must be a TableTuning instance")

        errors = table_tuning.validate()
        if errors:
            raise ValueError(f"Invalid table tuning for '{table_tuning.table_name}': {errors}")

        if table_tuning.table_name in self.table_tunings:
            raise ValueError(
                f"Table tuning already exists for '{table_tuning.table_name}'. "
                "Use update_table_tuning() to modify existing tunings."
            )

        self.table_tunings[table_tuning.table_name] = table_tuning

    def update_table_tuning(self, table_tuning: TableTuning) -> None:
        if not isinstance(table_tuning, TableTuning):
            raise ValueError("table_tuning must be a TableTuning instance")

        errors = table_tuning.validate()
        if errors:
            raise ValueError(f"Invalid table tuning for '{table_tuning.table_name}': {errors}")

        self.table_tunings[table_tuning.table_name] = table_tuning

    def get_table_tuning(self, table_name: str) -> Optional[TableTuning]:
        return self.table_tunings.get(table_name)

    def remove_table_tuning(self, table_name: str) -> bool:
        if table_name in self.table_tunings:
            del self.table_tunings[table_name]
            return True
        return False

    def get_table_names(self) -> list[str]:
        return sorted(self.table_tunings.keys())

    def disable_primary_keys(self) -> None:
        self.enable_primary_keys = False

    def disable_foreign_keys(self) -> None:
        self.enable_foreign_keys = False

    def enable_all_constraints(self) -> None:
        self.enable_primary_keys = True
        self.enable_foreign_keys = True

    def disable_all_constraints(self) -> None:
        self.enable_primary_keys = False
        self.enable_foreign_keys = False

    def get_constraint_status(self) -> dict[str, bool]:
        return {
            "primary_keys": self.enable_primary_keys,
            "foreign_keys": self.enable_foreign_keys,
        }

    def validate_all(self) -> dict[str, list[str]]:
        validation_results = {}

        for table_name, table_tuning in self.table_tunings.items():
            validation_results[table_name] = table_tuning.validate()

        return validation_results

    def has_valid_tunings(self) -> bool:
        validation_results = self.validate_all()
        return all(len(errors) == 0 for errors in validation_results.values())

    def get_configuration_hash(self) -> str:
        config_dict = self.to_dict()

        import json

        config_json = json.dumps(config_dict, sort_keys=True, separators=(",", ":"))

        return hashlib.sha256(config_json.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark_name": self.benchmark_name,
            "table_tunings": {
                table_name: table_tuning.to_dict() for table_name, table_tuning in self.table_tunings.items()
            },
            "enable_primary_keys": self.enable_primary_keys,
            "enable_foreign_keys": self.enable_foreign_keys,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BenchmarkTunings":
        _reject_unknown_keys(
            data, ("benchmark_name", "enable_primary_keys", "enable_foreign_keys", "table_tunings"), "benchmark tunings"
        )
        if "benchmark_name" not in data:
            raise ValueError("Missing required field: benchmark_name")

        enable_primary_keys = data.get("enable_primary_keys", True)
        enable_foreign_keys = data.get("enable_foreign_keys", True)

        benchmark_tunings = cls(
            benchmark_name=data["benchmark_name"],
            enable_primary_keys=enable_primary_keys,
            enable_foreign_keys=enable_foreign_keys,
        )

        if "table_tunings" in data:
            for _table_name, table_data in data["table_tunings"].items():
                table_tuning = TableTuning.from_dict(table_data)
                benchmark_tunings.add_table_tuning(table_tuning)

        return benchmark_tunings

    def __len__(self) -> int:
        return len(self.table_tunings)

    def __contains__(self, table_name: str) -> bool:
        return table_name in self.table_tunings

    def __iter__(self):
        return iter(self.table_tunings)


@dataclass
class ConstraintConfiguration:
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConstraintConfiguration":
        _reject_unknown_keys(data, ("enabled",), "constraint configuration")
        return cls(enabled=data.get("enabled", True))


@dataclass
class PrimaryKeyConfiguration(ConstraintConfiguration):
    enforce_uniqueness: bool = True
    nullable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "enforce_uniqueness": self.enforce_uniqueness,
            "nullable": self.nullable,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PrimaryKeyConfiguration":
        _reject_unknown_keys(data, ("enabled", "enforce_uniqueness", "nullable"), "primary_keys")
        return cls(
            enabled=data.get("enabled", True),
            enforce_uniqueness=data.get("enforce_uniqueness", True),
            nullable=data.get("nullable", False),
        )


@dataclass
class ForeignKeyConfiguration(ConstraintConfiguration):
    enforce_referential_integrity: bool = True
    on_delete_action: str = "RESTRICT"
    on_update_action: str = "RESTRICT"

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "enforce_referential_integrity": self.enforce_referential_integrity,
            "on_delete_action": self.on_delete_action,
            "on_update_action": self.on_update_action,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ForeignKeyConfiguration":
        _reject_unknown_keys(
            data,
            ("enabled", "enforce_referential_integrity", "on_delete_action", "on_update_action"),
            "foreign_keys",
        )
        return cls(
            enabled=data.get("enabled", True),
            enforce_referential_integrity=data.get("enforce_referential_integrity", True),
            on_delete_action=data.get("on_delete_action", "RESTRICT"),
            on_update_action=data.get("on_update_action", "RESTRICT"),
        )


@dataclass
class UniqueConstraintConfiguration(ConstraintConfiguration):
    ignore_nulls: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "ignore_nulls": self.ignore_nulls}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UniqueConstraintConfiguration":
        _reject_unknown_keys(data, ("enabled", "ignore_nulls"), "unique_constraints")
        return cls(
            enabled=data.get("enabled", True),
            ignore_nulls=data.get("ignore_nulls", False),
        )


@dataclass
class CheckConstraintConfiguration(ConstraintConfiguration):
    enforce_on_insert: bool = True
    enforce_on_update: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "enforce_on_insert": self.enforce_on_insert,
            "enforce_on_update": self.enforce_on_update,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CheckConstraintConfiguration":
        _reject_unknown_keys(data, ("enabled", "enforce_on_insert", "enforce_on_update"), "check_constraints")
        return cls(
            enabled=data.get("enabled", True),
            enforce_on_insert=data.get("enforce_on_insert", True),
            enforce_on_update=data.get("enforce_on_update", True),
        )


_SPARK_STATIC_KEYS = frozenset(
    {
        "spark.sql.extensions",
        "spark.sql.warehouse.dir",
    }
)
_SPARK_STATIC_PREFIXES = ("spark.sql.catalog.",)
_SPARK_CORE_PREFIXES = ("spark.driver.", "spark.executor.")
_SPARK_ADAPTER_OWNED_KEYS = frozenset(
    {
        "spark.app.name",
        "spark.plugins",
        "spark.memory.offheap.enabled",
        "spark.memory.offheap.size",
        "spark.shuffle.manager",
    }
)
_SPARK_CREDENTIAL_SUBSTRINGS = (
    "secret",
    "password",
    "passwd",
    "token",
    "credential",
    "access.key",
    "accesskey",
    "account.key",
    "accountkey",
    "private.key",
    "privatekey",
    "api.key",
    "apikey",
    "keyfile",
    "key.file",
)
_SPARK_CREDENTIAL_SEGMENT_PREFIXES = ("sas",)
_SPARK_FILESYSTEM_PREFIXES = ("spark.hadoop.", "spark.fs.")
SPARK_SESSION_CONFIG_ALLOWED_PREFIXES = ("spark.gluten.",)
SPARK_SESSION_CONFIG_ALLOWED_KEYS = frozenset(
    {
        "spark.sql.adaptive.advisoryPartitionSizeInBytes",
        "spark.sql.adaptive.autoBroadcastJoinThreshold",
        "spark.sql.adaptive.coalescePartitions.enabled",
        "spark.sql.adaptive.coalescePartitions.initialPartitionNum",
        "spark.sql.adaptive.coalescePartitions.minPartitionSize",
        "spark.sql.adaptive.coalescePartitions.parallelismFirst",
        "spark.sql.adaptive.enabled",
        "spark.sql.adaptive.forceOptimizeSkewedJoin",
        "spark.sql.adaptive.localShuffleReader.enabled",
        "spark.sql.adaptive.maxShuffledHashJoinLocalMapThreshold",
        "spark.sql.adaptive.nonEmptyPartitionRatioForBroadcastJoin",
        "spark.sql.adaptive.optimizeSkewsInRebalancePartitions.enabled",
        "spark.sql.adaptive.rebalancePartitionsSmallPartitionFactor",
        "spark.sql.adaptive.skewJoin.enabled",
        "spark.sql.adaptive.skewJoin.skewedPartitionFactor",
        "spark.sql.adaptive.skewJoin.skewedPartitionThresholdInBytes",
        "spark.sql.ansi.enabled",
        "spark.sql.autoBroadcastJoinThreshold",
        "spark.sql.broadcastTimeout",
        "spark.sql.cbo.enabled",
        "spark.sql.cbo.joinReorder.dp.threshold",
        "spark.sql.cbo.joinReorder.enabled",
        "spark.sql.cbo.planStats.enabled",
        "spark.sql.codegen.hugeMethodLimit",
        "spark.sql.codegen.maxFields",
        "spark.sql.codegen.wholeStage",
        "spark.sql.constraintPropagation.enabled",
        "spark.sql.crossJoin.enabled",
        "spark.sql.execution.arrow.pyspark.enabled",
        "spark.sql.execution.rangeExchange.sampleSizePerPartition",
        "spark.sql.execution.reuseSubquery",
        "spark.sql.execution.sortBeforeRepartition",
        "spark.sql.files.ignoreCorruptFiles",
        "spark.sql.files.ignoreMissingFiles",
        "spark.sql.files.maxPartitionBytes",
        "spark.sql.files.maxPartitionNum",
        "spark.sql.files.maxRecordsPerFile",
        "spark.sql.files.minPartitionNum",
        "spark.sql.files.openCostInBytes",
        "spark.sql.inMemoryColumnarStorage.batchSize",
        "spark.sql.inMemoryColumnarStorage.compressed",
        "spark.sql.join.preferSortMergeJoin",
        "spark.sql.limit.initialNumPartitions",
        "spark.sql.limit.scaleUpFactor",
        "spark.sql.optimizer.dynamicPartitionPruning.enabled",
        "spark.sql.optimizer.dynamicPartitionPruning.useStats",
        "spark.sql.optimizer.excludedRules",
        "spark.sql.optimizer.inSetConversionThreshold",
        "spark.sql.optimizer.maxIterations",
        "spark.sql.optimizer.nestedSchemaPruning.enabled",
        "spark.sql.optimizer.runtime.bloomFilter.applicationSideScanSizeThreshold",
        "spark.sql.optimizer.runtime.bloomFilter.creationSideThreshold",
        "spark.sql.optimizer.runtime.bloomFilter.enabled",
        "spark.sql.optimizer.runtime.bloomFilter.expectedNumItems",
        "spark.sql.optimizer.runtime.bloomFilter.maxNumBits",
        "spark.sql.optimizer.runtime.bloomFilter.maxNumItems",
        "spark.sql.optimizer.runtime.bloomFilter.numBits",
        "spark.sql.optimizer.runtime.rowLevelOperationGroupFilter.enabled",
        "spark.sql.orc.compression.codec",
        "spark.sql.orc.enableVectorizedReader",
        "spark.sql.orc.filterPushdown",
        "spark.sql.parquet.aggregatePushdown",
        "spark.sql.parquet.columnarReaderBatchSize",
        "spark.sql.parquet.compression.codec",
        "spark.sql.parquet.enableVectorizedReader",
        "spark.sql.parquet.filterPushdown",
        "spark.sql.session.timeZone",
        "spark.sql.shuffle.partitions",
        "spark.sql.sort.enableRadixSort",
        "spark.sql.sortMergeJoinExec.buffer.in.memory.threshold",
        "spark.sql.sortMergeJoinExec.buffer.spill.threshold",
        "spark.sql.sources.bucketing.enabled",
        "spark.sql.sources.parallelPartitionDiscovery.threshold",
        "spark.sql.statistics.fallBackToHdfs",
        "spark.sql.statistics.histogram.enabled",
        "spark.sql.windowExec.buffer.in.memory.threshold",
        "spark.sql.windowExec.buffer.spill.threshold",
    }
)


def is_known_spark_session_key(qualified: str) -> bool:
    return qualified in SPARK_SESSION_CONFIG_ALLOWED_KEYS or qualified.startswith(SPARK_SESSION_CONFIG_ALLOWED_PREFIXES)


def _canonicalize_spark_config(raw: Any, allow_unknown_keys: bool = False) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Invalid 'spark' session-config map: expected a mapping of Spark key to value")
    canonical: dict[str, str] = {}
    seen: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Invalid 'spark' session-config map: every key must be a non-empty string")
        bare = key.strip()
        qualified = bare if bare.startswith("spark.") else f"spark.{bare}"
        if qualified in canonical:
            raise ValueError(
                f"Invalid 'spark' session-config map: duplicate key '{qualified}' "
                f"(from '{seen[qualified]}' and '{key}'); use only the fully-qualified 'spark.*' form"
            )
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, int | float):
            text = str(value)
        elif isinstance(value, str):
            text = value
        else:
            raise ValueError(
                f"Invalid 'spark' session-config map: key '{qualified}' has unsupported value type "
                f"{type(value).__name__}; use only bool, int, float, or str"
            )
        seen[qualified] = key
        canonical[qualified] = text
    for qualified in canonical:
        lowered = qualified.lower()
        if lowered in _SPARK_STATIC_KEYS or lowered.startswith(_SPARK_STATIC_PREFIXES):
            raise ValueError(
                f"Invalid 'spark' session-config map: key '{qualified}' is static and cannot be changed "
                "with spark.conf.set; configure it through the adapter table-format or warehouse options instead"
            )
        if lowered.startswith(_SPARK_CORE_PREFIXES):
            raise ValueError(
                f"Invalid 'spark' session-config map: key '{qualified}' is a core deploy setting; "
                "set it through the adapter resource options instead"
            )
        if lowered in _SPARK_ADAPTER_OWNED_KEYS:
            raise ValueError(
                f"Invalid 'spark' session-config map: key '{qualified}' is owned by the adapter; "
                "configure it through the adapter options instead"
            )
        if (
            lowered.startswith(_SPARK_FILESYSTEM_PREFIXES)
            or any(marker in lowered for marker in _SPARK_CREDENTIAL_SUBSTRINGS)
            or any(segment.startswith(_SPARK_CREDENTIAL_SEGMENT_PREFIXES) for segment in lowered.split("."))
        ):
            raise ValueError(
                f"Invalid 'spark' session-config map: key '{qualified}' is a filesystem or "
                "credential setting; these are not accepted in the spark session-config map"
            )
        if not allow_unknown_keys and not is_known_spark_session_key(qualified):
            suggestions = difflib.get_close_matches(qualified, sorted(SPARK_SESSION_CONFIG_ALLOWED_KEYS), n=1)
            hint = f"; did you mean '{suggestions[0]}'?" if suggestions else ""
            raise ValueError(
                f"Invalid 'spark' session-config map: key '{qualified}' is not a known runtime-modifiable "
                f"Spark SQL setting{hint}. Set 'spark_allow_unknown_keys: true' in platform_optimizations "
                "to apply keys outside the known list"
            )
    return dict(sorted(canonical.items()))


_CLICKHOUSE_SETTING_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CLICKHOUSE_HARNESS_CACHE_SETTINGS = frozenset(
    {"use_query_cache", "enable_reads_from_query_cache", "enable_writes_to_query_cache", "use_uncompressed_cache"}
)
_CLICKHOUSE_BUDGET_SETTINGS = frozenset({"max_memory_usage", "max_execution_time"})
CLICKHOUSE_PERFORMANCE_SETTINGS = frozenset(
    {
        "compile_aggregate_expressions",
        "compile_expressions",
        "distributed_aggregation_memory_efficient",
        "enable_optimize_predicate_expression",
        "grace_hash_join_initial_buckets",
        "grace_hash_join_max_buckets",
        "group_by_two_level_threshold",
        "group_by_two_level_threshold_bytes",
        "join_algorithm",
        "max_block_size",
        "max_bytes_before_external_group_by",
        "max_bytes_before_external_sort",
        "max_bytes_in_join",
        "max_bytes_ratio_before_external_group_by",
        "max_bytes_ratio_before_external_sort",
        "max_insert_threads",
        "max_rows_in_join",
        "max_streams_to_max_threads_ratio",
        "max_threads",
        "min_count_to_compile_expression",
        "optimize_aggregation_in_order",
        "optimize_move_to_prewhere",
        "optimize_read_in_order",
        "optimize_use_projections",
        "preferred_block_size_bytes",
        "query_plan_enable_optimizations",
        "query_plan_join_swap_table",
        "query_plan_optimize_join_order_limit",
        "use_skip_indexes",
    }
)


def clickhouse_benchmark_key(benchmark: object) -> str:
    return "".join(character for character in str(benchmark).lower() if character.isalnum())


def clickhouse_query_key(query_id: object) -> str:
    return str(query_id).strip().lower().removeprefix("q")


def _canonicalize_clickhouse_settings(raw: Any, label: str) -> dict[str, str | int | float]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid '{label}' map: expected a mapping of ClickHouse setting name to value")
    canonical: dict[str, str | int | float] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not _CLICKHOUSE_SETTING_NAME.fullmatch(key.strip()):
            raise ValueError(f"Invalid '{label}' map: '{key}' is not a ClickHouse setting name")
        name = key.strip()
        lowered = name.lower()
        if lowered in _CLICKHOUSE_HARNESS_CACHE_SETTINGS:
            raise ValueError(
                f"Invalid '{label}' map: '{name}' is a cache control that BenchBox sets so cached results "
                "never enter timings, and a tuning file cannot change it"
            )
        if lowered in _CLICKHOUSE_BUDGET_SETTINGS:
            raise ValueError(
                f"Invalid '{label}' map: '{name}' is part of the run budget; set it with "
                f"--platform-option {lowered}=VALUE instead"
            )
        if name not in CLICKHOUSE_PERFORMANCE_SETTINGS:
            suggestions = difflib.get_close_matches(lowered, sorted(CLICKHOUSE_PERFORMANCE_SETTINGS), n=1)
            hint = f"; did you mean '{suggestions[0]}'?" if suggestions else ""
            raise ValueError(
                f"Invalid '{label}' map: '{name}' is not one of the ClickHouse performance settings a tuning "
                f"file may set{hint}. Settings that can change query results are not accepted"
            )
        if name in canonical:
            raise ValueError(f"Invalid '{label}' map: duplicate setting '{name}'")
        if isinstance(value, bool):
            canonical[name] = int(value)
        elif isinstance(value, int | float | str):
            canonical[name] = value
        else:
            raise ValueError(
                f"Invalid '{label}' map: setting '{name}' has unsupported value type {type(value).__name__}; "
                "use only bool, int, float, or str"
            )
    return dict(sorted(canonical.items()))


def _canonicalize_clickhouse_query_settings(raw: Any) -> dict[str, dict[str, dict[str, str | int | float]]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            "Invalid 'clickhouse_query_settings' map: expected a mapping of benchmark to query id to settings"
        )
    from benchbox.core.benchmark_registry import get_all_benchmarks

    known = {clickhouse_benchmark_key(benchmark_id): benchmark_id for benchmark_id in get_all_benchmarks()}
    canonical: dict[str, dict[str, dict[str, str | int | float]]] = {}
    for benchmark, queries in raw.items():
        benchmark_key = clickhouse_benchmark_key(benchmark)
        if benchmark_key not in known:
            suggestions = difflib.get_close_matches(benchmark_key, sorted(known), n=1)
            hint = f"; did you mean '{known[suggestions[0]]}'?" if suggestions else ""
            raise ValueError(
                f"Invalid 'clickhouse_query_settings' map: '{benchmark}' is not a BenchBox benchmark{hint}"
            )
        if not isinstance(queries, dict):
            raise ValueError(
                f"Invalid 'clickhouse_query_settings' map: benchmark '{benchmark}' must map query ids to settings"
            )
        by_query = canonical.setdefault(benchmark_key, {})
        for query_id, settings in queries.items():
            query_key = clickhouse_query_key(query_id)
            if not query_key:
                raise ValueError(
                    f"Invalid 'clickhouse_query_settings' map: benchmark '{benchmark}' has an empty query id"
                )
            if query_key in by_query:
                raise ValueError(
                    f"Invalid 'clickhouse_query_settings' map: duplicate query '{query_id}' for benchmark '{benchmark}'"
                )
            by_query[query_key] = _canonicalize_clickhouse_settings(
                settings, f"clickhouse_query_settings.{benchmark}.{query_id}"
            )
    return {benchmark: dict(sorted(queries.items())) for benchmark, queries in sorted(canonical.items())}


@dataclass
class PlatformOptimizationConfiguration:
    z_ordering_enabled: bool = False
    z_ordering_columns: list[str] = field(default_factory=list)
    liquid_clustering_enabled: bool = False
    liquid_clustering_columns: list[str] = field(default_factory=list)
    databricks_clustering_strategy: DatabricksClusteringStrategyType = "none"
    physical_rendering_id: Optional[DatabricksPhysicalRenderingType] = None
    sorted_ingestion_mode: SortedIngestionModeType = "off"
    sorted_ingestion_method: SortedIngestionMethodType = "auto"
    auto_optimize_enabled: bool = False
    auto_compact_enabled: bool = False
    bloom_filters_enabled: bool = False
    bloom_filter_columns: list[str] = field(default_factory=list)
    materialized_views_enabled: bool = False
    spark: dict[str, str] = field(default_factory=dict)
    spark_allow_unknown_keys: bool = False
    clickhouse_settings: dict[str, str | int | float] = field(default_factory=dict)
    clickhouse_query_settings: dict[str, dict[str, dict[str, str | int | float]]] = field(default_factory=dict)
    hnsw_settings: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.spark_allow_unknown_keys, bool):
            raise ValueError("Invalid 'spark_allow_unknown_keys': expected true or false")
        self.spark = _canonicalize_spark_config(self.spark, self.spark_allow_unknown_keys)
        self.clickhouse_settings = _canonicalize_clickhouse_settings(self.clickhouse_settings, "clickhouse_settings")
        self.clickhouse_query_settings = _canonicalize_clickhouse_query_settings(self.clickhouse_query_settings)
        self.hnsw_settings = canonicalize_hnsw_settings(self.hnsw_settings)
        valid_modes = {"off", "auto", "force"}
        valid_methods = {"auto", "ctas", "z_order", "hilbert", "liquid_clustering", "vacuum_sort"}
        valid_dbx_strategies = {"z_order", "liquid_clustering", "liquid_clustering_auto", "none"}
        valid_dbx_renderings = {"databricks_z_order", "databricks_liquid_manual", "databricks_liquid_auto"}
        if self.sorted_ingestion_mode not in valid_modes:
            raise ValueError(
                f"Invalid sorted_ingestion_mode: '{self.sorted_ingestion_mode}'. Must be one of {sorted(valid_modes)}."
            )
        if self.sorted_ingestion_method not in valid_methods:
            raise ValueError(
                f"Invalid sorted_ingestion_method: '{self.sorted_ingestion_method}'. "
                f"Must be one of {sorted(valid_methods)}."
            )
        if self.databricks_clustering_strategy not in valid_dbx_strategies:
            raise ValueError(
                f"Invalid databricks_clustering_strategy: '{self.databricks_clustering_strategy}'. "
                f"Must be one of {sorted(valid_dbx_strategies)}."
            )
        if self.physical_rendering_id is not None and self.physical_rendering_id not in valid_dbx_renderings:
            raise ValueError(
                f"Invalid physical_rendering_id: '{self.physical_rendering_id}'. "
                f"Must be one of {sorted(valid_dbx_renderings)}."
            )
        if self.sorted_ingestion_mode == "off" and self.sorted_ingestion_method != "auto":
            raise ValueError("sorted_ingestion_method must be 'auto' when sorted_ingestion_mode is 'off'")
        if self.liquid_clustering_columns and not self.liquid_clustering_enabled:
            raise ValueError("liquid_clustering_columns requires liquid_clustering_enabled=true")
        liquid_strategy = self.databricks_clustering_strategy in {"liquid_clustering", "liquid_clustering_auto"}
        liquid_requested = liquid_strategy or self.liquid_clustering_enabled or bool(self.liquid_clustering_columns)
        z_order_requested = self.z_ordering_enabled or bool(self.z_ordering_columns)
        if self.databricks_clustering_strategy == "none" and (
            self.liquid_clustering_enabled or self.liquid_clustering_columns or z_order_requested
        ):
            raise ValueError(
                "databricks_clustering_strategy='none' cannot be combined with liquid_clustering_enabled, "
                "liquid_clustering_columns, z_ordering_enabled, or z_ordering_columns"
            )
        if liquid_requested and z_order_requested:
            raise ValueError(
                "Databricks Liquid Clustering cannot be combined with z_ordering_enabled or z_ordering_columns; "
                "set z_ordering_enabled=false and remove z_ordering_columns, or use databricks_z_order."
            )
        if self.databricks_clustering_strategy == "liquid_clustering_auto" and self.liquid_clustering_columns:
            raise ValueError(
                "liquid_clustering_columns cannot be set with databricks_clustering_strategy='liquid_clustering_auto'; "
                "automatic Liquid Clustering uses CLUSTER BY AUTO and Databricks selects keys asynchronously."
            )
        if self.physical_rendering_id == "databricks_z_order" and liquid_requested:
            raise ValueError(
                "physical_rendering_id=databricks_z_order cannot be combined with Liquid Clustering fields"
            )
        if self.physical_rendering_id in {"databricks_liquid_manual", "databricks_liquid_auto"} and z_order_requested:
            raise ValueError(
                f"physical_rendering_id={self.physical_rendering_id} cannot be combined with ZORDER fields"
            )
        if self.databricks_clustering_strategy == "z_order" and (
            self.liquid_clustering_enabled or self.liquid_clustering_columns
        ):
            raise ValueError(
                "databricks_clustering_strategy='z_order' cannot be combined with liquid_clustering_enabled or "
                "liquid_clustering_columns; set databricks_clustering_strategy='liquid_clustering' for explicit keys "
                "or 'liquid_clustering_auto' for CLUSTER BY AUTO."
            )
        if self.physical_rendering_id == "databricks_liquid_auto" and (
            self.databricks_clustering_strategy != "liquid_clustering_auto"
        ):
            raise ValueError(
                "physical_rendering_id=databricks_liquid_auto requires "
                "databricks_clustering_strategy='liquid_clustering_auto'"
            )
        if self.physical_rendering_id == "databricks_liquid_manual" and (
            self.databricks_clustering_strategy == "liquid_clustering_auto" or not liquid_requested
        ):
            raise ValueError(
                "physical_rendering_id=databricks_liquid_manual requires manual Liquid Clustering "
                "(databricks_clustering_strategy='liquid_clustering' or liquid_clustering_enabled/columns)"
            )
        if self.physical_rendering_id == "databricks_z_order" and self.databricks_clustering_strategy != "z_order":
            raise ValueError(
                "physical_rendering_id=databricks_z_order requires databricks_clustering_strategy='z_order'"
            )

    def to_dict(self) -> dict[str, Any]:
        result = {
            "z_ordering_enabled": self.z_ordering_enabled,
            "z_ordering_columns": self.z_ordering_columns,
            "liquid_clustering_enabled": self.liquid_clustering_enabled,
            "liquid_clustering_columns": self.liquid_clustering_columns,
            "databricks_clustering_strategy": self.databricks_clustering_strategy,
            "sorted_ingestion_mode": self.sorted_ingestion_mode,
            "sorted_ingestion_method": self.sorted_ingestion_method,
            "auto_optimize_enabled": self.auto_optimize_enabled,
            "auto_compact_enabled": self.auto_compact_enabled,
            "bloom_filters_enabled": self.bloom_filters_enabled,
            "bloom_filter_columns": self.bloom_filter_columns,
            "materialized_views_enabled": self.materialized_views_enabled,
        }
        if self.physical_rendering_id is not None:
            result["physical_rendering_id"] = self.physical_rendering_id
        if self.spark:
            result["spark"] = dict(sorted(self.spark.items()))
        if self.spark_allow_unknown_keys:
            result["spark_allow_unknown_keys"] = True
        if self.clickhouse_settings:
            result["clickhouse_settings"] = dict(sorted(self.clickhouse_settings.items()))
        if self.clickhouse_query_settings:
            result["clickhouse_query_settings"] = {
                benchmark: {query: dict(sorted(settings.items())) for query, settings in sorted(queries.items())}
                for benchmark, queries in sorted(self.clickhouse_query_settings.items())
            }
        if self.hnsw_settings:
            result["hnsw_settings"] = dict(self.hnsw_settings)
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlatformOptimizationConfiguration":
        _reject_unknown_keys(
            data,
            (*(f.name for f in fields(cls)), "deep_sort_mode", "deep_sort_method"),
            "platform_optimizations",
        )
        sorted_ingestion_mode = data.get("sorted_ingestion_mode", data.get("deep_sort_mode", "off"))
        sorted_ingestion_method = data.get("sorted_ingestion_method", data.get("deep_sort_method", "auto"))
        strategy = data.get("databricks_clustering_strategy")
        if strategy is None and data.get("physical_rendering_id") == "databricks_z_order":
            strategy = "z_order"
        if strategy is None and (data.get("liquid_clustering_enabled", False) or data.get("liquid_clustering_columns")):
            strategy = "liquid_clustering"
        if strategy is None and (data.get("z_ordering_enabled", False) or data.get("z_ordering_columns")):
            strategy = "z_order"
        if strategy is None:
            strategy = "none"
        return cls(
            z_ordering_enabled=data.get("z_ordering_enabled", False),
            z_ordering_columns=data.get("z_ordering_columns", []),
            liquid_clustering_enabled=data.get("liquid_clustering_enabled", False),
            liquid_clustering_columns=data.get("liquid_clustering_columns", []),
            databricks_clustering_strategy=strategy,
            physical_rendering_id=data.get("physical_rendering_id"),
            sorted_ingestion_mode=sorted_ingestion_mode,
            sorted_ingestion_method=sorted_ingestion_method,
            auto_optimize_enabled=data.get("auto_optimize_enabled", False),
            auto_compact_enabled=data.get("auto_compact_enabled", False),
            bloom_filters_enabled=data.get("bloom_filters_enabled", False),
            bloom_filter_columns=data.get("bloom_filter_columns", []),
            materialized_views_enabled=data.get("materialized_views_enabled", False),
            spark=data.get("spark"),
            spark_allow_unknown_keys=data.get("spark_allow_unknown_keys", False),
            clickhouse_settings=data.get("clickhouse_settings"),
            clickhouse_query_settings=data.get("clickhouse_query_settings"),
            hnsw_settings=data.get("hnsw_settings"),
        )


_PLATFORM_EFFECTIVE_LAYOUT_VALIDATORS: dict[str, str] = {
    "databricks": "benchbox.platforms.databricks.tuning_validation:validate_effective_layout",
}


def _get_effective_layout_validator(platform_key: str):
    target = _PLATFORM_EFFECTIVE_LAYOUT_VALIDATORS.get(platform_key)
    if target is None:
        return None

    import importlib

    module_path, _, func_name = target.partition(":")
    module = importlib.import_module(module_path)
    return getattr(module, func_name)


def _clickhouse_primary_key_prefix_errors(
    config: "UnifiedTuningConfiguration",
    schema_primary_keys: Mapping[str, Sequence[str]],
) -> list[str]:
    if not config.primary_keys.enabled:
        return []

    from benchbox.core.tuning.generators.clickhouse import clickhouse_sort_key_columns, primary_key_prefix_violation

    primary_keys_by_table = {str(name).upper(): columns for name, columns in schema_primary_keys.items()}
    errors: list[str] = []
    for table_name, table_tuning in config.table_tunings.items():
        primary_key_columns = primary_keys_by_table.get(str(table_name).upper())
        if not primary_key_columns:
            continue
        violation = primary_key_prefix_violation(
            table_name, primary_key_columns, clickhouse_sort_key_columns(table_tuning)
        )
        if violation:
            errors.append(violation)
    return errors


_UNIFIED_TUNING_KEYS = (
    "primary_keys",
    "foreign_keys",
    "unique_constraints",
    "check_constraints",
    "platform_optimizations",
    "table_tunings",
)


@dataclass
class UnifiedTuningConfiguration:
    primary_keys: PrimaryKeyConfiguration = field(default_factory=PrimaryKeyConfiguration)
    foreign_keys: ForeignKeyConfiguration = field(default_factory=ForeignKeyConfiguration)
    unique_constraints: UniqueConstraintConfiguration = field(default_factory=UniqueConstraintConfiguration)
    check_constraints: CheckConstraintConfiguration = field(default_factory=CheckConstraintConfiguration)

    platform_optimizations: PlatformOptimizationConfiguration = field(default_factory=PlatformOptimizationConfiguration)

    table_tunings: dict[str, TableTuning] = field(default_factory=dict)

    def enable_all_constraints(self) -> None:
        self.primary_keys.enabled = True
        self.foreign_keys.enabled = True
        self.unique_constraints.enabled = True
        self.check_constraints.enabled = True

    def disable_all_constraints(self) -> None:
        self.primary_keys.enabled = False
        self.foreign_keys.enabled = False
        self.unique_constraints.enabled = False
        self.check_constraints.enabled = False

    def enable_primary_keys(self) -> None:
        self.primary_keys.enabled = True

    def disable_primary_keys(self) -> None:
        self.primary_keys.enabled = False

    def enable_foreign_keys(self) -> None:
        self.foreign_keys.enabled = True

    def disable_foreign_keys(self) -> None:
        self.foreign_keys.enabled = False

    _TABLE_LAYOUT_TYPES = frozenset(
        {
            TuningType.PARTITIONING,
            TuningType.CLUSTERING,
            TuningType.DISTRIBUTION,
            TuningType.SORTING,
        }
    )

    def enable_platform_optimization(
        self,
        optimization_type: TuningType,
        benchmark: str = "tpch",
        columns: Optional[list[Any]] = None,
        table_name: Optional[str] = None,
        platform: Optional[str] = None,
        **kwargs,
    ) -> bool:
        if optimization_type in self._TABLE_LAYOUT_TYPES:
            return self._enable_table_layout(
                optimization_type, benchmark=benchmark, columns=columns, table_name=table_name, platform=platform
            )
        column_values = columns if columns is not None else kwargs.get("columns")
        if optimization_type == TuningType.Z_ORDERING:
            self.platform_optimizations.z_ordering_enabled = True
            self.platform_optimizations.databricks_clustering_strategy = "z_order"
            if column_values is not None:
                self.platform_optimizations.z_ordering_columns = column_values
        elif optimization_type == TuningType.LIQUID_CLUSTERING:
            self.platform_optimizations.liquid_clustering_enabled = True
            self.platform_optimizations.databricks_clustering_strategy = "liquid_clustering"
            if column_values is not None:
                self.platform_optimizations.liquid_clustering_columns = column_values
        elif optimization_type == TuningType.AUTO_OPTIMIZE:
            self.platform_optimizations.auto_optimize_enabled = True
        elif optimization_type == TuningType.AUTO_COMPACT:
            self.platform_optimizations.auto_compact_enabled = True
        elif optimization_type == TuningType.BLOOM_FILTERS:
            self.platform_optimizations.bloom_filters_enabled = True
            if column_values is not None:
                self.platform_optimizations.bloom_filter_columns = column_values
        elif optimization_type == TuningType.MATERIALIZED_VIEWS:
            self.platform_optimizations.materialized_views_enabled = True
        return True

    def _enable_table_layout(
        self,
        layout_type: TuningType,
        benchmark: str = "tpch",
        columns: Optional[list[Any]] = None,
        table_name: Optional[str] = None,
        platform: Optional[str] = None,
    ) -> bool:
        if platform is not None and self.layout_unapplied_reason(platform, layout_type) is not None:
            return False
        platform = platform or "duckdb"
        slot = layout_type.value
        resolved_columns = self._resolve_layout_columns(columns)
        if resolved_columns:
            target = self._explicit_layout_table(benchmark, table_name, platform)
            self._record_layout_slot(target, slot, resolved_columns)
            return True
        targets = self._default_layout_targets(layout_type, benchmark, table_name, platform)
        if not targets:
            return False
        for target_table, entry_columns in targets.items():
            self._record_layout_slot(target_table, slot, list(entry_columns))
        return True

    @staticmethod
    def applies_constraint(platform: str, constraint_type: TuningType) -> bool:
        from benchbox.core.tuning.capability_registry import get_capability, unapplied_reason

        capability = get_capability(platform, constraint_type)
        if capability is None:
            return constraint_type.is_compatible_with_platform(platform)
        return unapplied_reason(capability, None) is None

    def disable_unapplied_constraints(self, platform: str) -> list[str]:
        disabled: list[str] = []
        for attr, constraint_type in self._CONSTRAINT_CHECKS:
            constraint = getattr(self, attr)
            if constraint.enabled and not self.applies_constraint(platform, constraint_type):
                constraint.enabled = False
                disabled.append(constraint_type.value)
        return disabled

    @staticmethod
    def layout_unapplied_reason(platform: str, layout_type: TuningType) -> Optional[str]:
        from benchbox.core.tuning.capability_registry import (
            get_capability,
            is_not_rendered_at_execution,
            not_rendered_reason,
        )

        capability = get_capability(platform, layout_type)
        if is_not_rendered_at_execution(capability):
            return not_rendered_reason(capability)
        return None

    @staticmethod
    def _resolve_layout_columns(columns: Optional[list[Any]]) -> list[TuningColumn]:
        if not columns:
            return []
        resolved: list[TuningColumn] = []
        for position, column in enumerate(columns, start=1):
            if isinstance(column, TuningColumn):
                resolved.append(column)
            elif isinstance(column, dict):
                payload = dict(column)
                payload.setdefault("order", position)
                payload.setdefault("type", "UNKNOWN")
                resolved.append(TuningColumn.from_dict(payload))
            else:
                resolved.append(TuningColumn(name=str(column), type="UNKNOWN", order=position))
        return resolved

    @staticmethod
    def _read_template_table_tunings(benchmark: str, platform: str = "duckdb") -> dict[str, Any]:
        from benchbox.core.tuning.packaged_templates import packaged_template_path

        template = packaged_template_path(platform, benchmark.lower())
        if not template.exists():
            return {}
        try:
            import yaml
        except ImportError:
            return {}
        try:
            payload = yaml.safe_load(template.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        table_tunings = payload.get("table_tunings") or {}
        return dict(table_tunings) if isinstance(table_tunings, dict) else {}

    @staticmethod
    def _first_template_column(entry: Any) -> list[TuningColumn]:
        if isinstance(entry, dict):
            for slot in ("partitioning", "clustering", "distribution", "sorting"):
                raw = entry.get(slot) or []
                if isinstance(raw, list) and raw:
                    first = dict(raw[0])
                    first["order"] = 1
                    return [TuningColumn.from_dict(first)]
        return []

    def _record_layout_slot(self, target_table: str, slot: str, entry_columns: list[TuningColumn]) -> None:
        existing = self.table_tunings.get(target_table)
        if existing is not None:
            setattr(existing, slot, list(entry_columns))
            return
        kwargs: dict[str, Any] = {"table_name": target_table, slot: list(entry_columns)}
        self.table_tunings[target_table] = TableTuning(**kwargs)

    @staticmethod
    def _explicit_layout_table(benchmark: str, table_name: Optional[str], platform: str = "duckdb") -> str:
        table_tunings = UnifiedTuningConfiguration._read_template_table_tunings(benchmark, platform)
        ordered = sorted(table_tunings) if table_tunings else []
        if table_name is not None:
            match = next((name for name in ordered if name.lower() == table_name.lower()), None)
            return match if match is not None else table_name
        if ordered:
            return ordered[0]
        return "LINEITEM"

    @staticmethod
    def _default_layout_targets(
        layout_type: TuningType,
        benchmark: str,
        table_name: Optional[str],
        platform: str = "duckdb",
    ) -> dict[str, list[TuningColumn]]:
        if layout_type == TuningType.PARTITIONING:
            table_tunings = UnifiedTuningConfiguration._read_default_partitioning(benchmark)
        else:
            table_tunings = UnifiedTuningConfiguration._read_template_table_tunings(benchmark.lower(), platform)
        return UnifiedTuningConfiguration._layout_targets_from(table_tunings, layout_type, table_name)

    @staticmethod
    def _read_default_partitioning(benchmark: str) -> dict[str, Any]:
        from pathlib import Path

        try:
            import yaml
        except ImportError:
            return {}
        path = Path(__file__).resolve().parent / "profiles" / "default_partitioning.yaml"
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        tables = payload.get(benchmark.lower())
        if not isinstance(tables, dict):
            return {}
        return {name: {"partitioning": columns} for name, columns in tables.items()}

    @staticmethod
    def _layout_targets_from(
        table_tunings: dict[str, Any],
        layout_type: TuningType,
        table_name: Optional[str],
    ) -> dict[str, list[TuningColumn]]:
        if not table_tunings:
            return {}
        ordered_tables = sorted(table_tunings)
        if table_name is not None:
            match = next(
                (name for name in ordered_tables if name.lower() == table_name.lower()),
                None,
            )
            target = match if match is not None else table_name
            entry = table_tunings.get(target)
            raw_columns: list[dict[str, Any]] = []
            if isinstance(entry, dict):
                raw_entry = entry.get(layout_type.value) or []
                raw_columns = list(raw_entry) if isinstance(raw_entry, list) else []
            if raw_columns:
                return {target: [TuningColumn.from_dict(col) for col in raw_columns]}
            return {}
        targets: dict[str, list[TuningColumn]] = {}
        for name in ordered_tables:
            entry = table_tunings.get(name)
            raw_columns = []
            if isinstance(entry, dict):
                raw_entry = entry.get(layout_type.value) or []
                raw_columns = list(raw_entry) if isinstance(raw_entry, list) else []
            if raw_columns:
                targets[name] = [TuningColumn.from_dict(col) for col in raw_columns]
        return targets

    def disable_platform_optimization(self, optimization_type: TuningType) -> None:
        if optimization_type in self._TABLE_LAYOUT_TYPES:
            slot = optimization_type.value
            for table_name in list(self.table_tunings):
                entry = self.table_tunings[table_name]
                setattr(entry, slot, None)
                if not entry.has_any_tuning():
                    del self.table_tunings[table_name]
            return
        if optimization_type == TuningType.Z_ORDERING:
            self.platform_optimizations.z_ordering_enabled = False
            self.platform_optimizations.z_ordering_columns = []
            if self.platform_optimizations.databricks_clustering_strategy == "z_order":
                self.platform_optimizations.databricks_clustering_strategy = "none"
        elif optimization_type == TuningType.LIQUID_CLUSTERING:
            self.platform_optimizations.liquid_clustering_enabled = False
        elif optimization_type == TuningType.AUTO_OPTIMIZE:
            self.platform_optimizations.auto_optimize_enabled = False
        elif optimization_type == TuningType.AUTO_COMPACT:
            self.platform_optimizations.auto_compact_enabled = False
        elif optimization_type == TuningType.BLOOM_FILTERS:
            self.platform_optimizations.bloom_filters_enabled = False
        elif optimization_type == TuningType.MATERIALIZED_VIEWS:
            self.platform_optimizations.materialized_views_enabled = False

    def disable_tuning_type(self, tuning_type: TuningType) -> None:
        for attr, checked_type in self._CONSTRAINT_CHECKS:
            if checked_type == tuning_type:
                getattr(self, attr).enabled = False
                return
        self.disable_platform_optimization(tuning_type)

    _CONSTRAINT_CHECKS = [
        ("primary_keys", TuningType.PRIMARY_KEYS),
        ("foreign_keys", TuningType.FOREIGN_KEYS),
        ("unique_constraints", TuningType.UNIQUE_CONSTRAINTS),
        ("check_constraints", TuningType.CHECK_CONSTRAINTS),
    ]
    _OPT_CHECKS = [
        ("z_ordering_enabled", TuningType.Z_ORDERING),
        ("liquid_clustering_enabled", TuningType.LIQUID_CLUSTERING),
        ("auto_optimize_enabled", TuningType.AUTO_OPTIMIZE),
        ("auto_compact_enabled", TuningType.AUTO_COMPACT),
        ("bloom_filters_enabled", TuningType.BLOOM_FILTERS),
        ("materialized_views_enabled", TuningType.MATERIALIZED_VIEWS),
    ]
    _TABLE_TUNING_CHECKS = [
        ("partitioning", TuningType.PARTITIONING),
        ("clustering", TuningType.CLUSTERING),
        ("distribution", TuningType.DISTRIBUTION),
        ("sorting", TuningType.SORTING),
    ]
    _SPARK_SESSION_CONFIG_PLATFORMS = frozenset({"spark", "velox"})

    def get_enabled_tuning_types(self) -> set[TuningType]:
        enabled_types: set[TuningType] = set()

        for attr, tt in self._CONSTRAINT_CHECKS:
            if getattr(self, attr).enabled:
                enabled_types.add(tt)
        for attr, tt in self._OPT_CHECKS:
            if getattr(self.platform_optimizations, attr):
                enabled_types.add(tt)
        for table_tuning in self.table_tunings.values():
            for attr, tt in self._TABLE_TUNING_CHECKS:
                if getattr(table_tuning, attr):
                    enabled_types.add(tt)

        return enabled_types

    def validate_for_platform(self, platform: str) -> list[str]:
        errors, _warnings = self.validate_for_platform_detailed(platform)
        return errors

    def validate_for_platform_detailed(
        self,
        platform: str,
        schema_primary_keys: Mapping[str, Sequence[str]] | None = None,
        benchmark_id: str | None = None,
    ) -> tuple[list[str], list[str]]:
        errors: list[str] = []
        warnings: list[str] = []
        enabled_types = self.get_enabled_tuning_types()

        from benchbox.core.tuning.capability_registry import (
            get_capability,
            resolve_platform_key,
            unapplied_reason,
        )

        for tuning_type in enabled_types:
            capability = get_capability(platform, tuning_type)
            if capability is not None:
                reason = unapplied_reason(capability, self.platform_optimizations.sorted_ingestion_mode)
                if reason is not None:
                    errors.append(f"requested {tuning_type.value} is not applied at execution on {platform}: {reason}")
                continue
            if tuning_type.is_compatible_with_platform(platform):
                continue
            message = f"Tuning type '{tuning_type.value}' is not supported by platform '{platform}'"
            if tuning_type in _CONSTRAINT_TUNING_TYPES:
                warnings.append(message)
            else:
                errors.append(message)

        platform_key = platform.split(":", 1)[0].strip().lower().replace("_", "-")
        if self.platform_optimizations.spark and platform_key == "lakesail":
            warnings.append(
                f"'spark' session-config map is not applied by platform '{platform}': LakeSail ignores some "
                "Spark keys without reporting it, so BenchBox records the map as dropped"
            )
        elif self.platform_optimizations.spark and platform_key not in self._SPARK_SESSION_CONFIG_PLATFORMS:
            warnings.append(
                f"'spark' session-config map is not applied by platform '{platform}'; run on spark or velox to apply it"
            )
        errors.extend(hnsw_settings_errors(self.platform_optimizations.hnsw_settings, platform_key, benchmark_id))
        resolved_key = resolve_platform_key(platform_key)
        if (
            self.platform_optimizations.clickhouse_settings or self.platform_optimizations.clickhouse_query_settings
        ) and resolved_key != "clickhouse":
            warnings.append(
                f"'clickhouse_settings' and 'clickhouse_query_settings' are not applied by platform '{platform}'; "
                "run on a ClickHouse platform to apply them"
            )
        if resolved_key != "citus":
            for flag in ("reference", "columnar"):
                tables = sorted(name for name, tuning in self.table_tunings.items() if getattr(tuning, flag))
                if tables:
                    errors.append(
                        f"requested {flag} table placement on {', '.join(tables)} is not applied at execution on "
                        f"{platform}: only citus applies it"
                    )
        validator = _get_effective_layout_validator(resolved_key)
        if validator is not None:
            errors.extend(validator(self))
        if schema_primary_keys:
            if resolved_key == "clickhouse":
                errors.extend(_clickhouse_primary_key_prefix_errors(self, schema_primary_keys))
        return errors, warnings

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary_keys": self.primary_keys.to_dict(),
            "foreign_keys": self.foreign_keys.to_dict(),
            "unique_constraints": self.unique_constraints.to_dict(),
            "check_constraints": self.check_constraints.to_dict(),
            "platform_optimizations": self.platform_optimizations.to_dict(),
            "table_tunings": {
                table_name: table_tuning.to_dict() for table_name, table_tuning in self.table_tunings.items()
            },
        }

    def get_configuration_hash(self) -> str:
        canonical_json = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UnifiedTuningConfiguration":
        _reject_unknown_keys(data, (*_UNIFIED_TUNING_KEYS, "_metadata"), "tuning configuration")
        instance = cls()

        if "primary_keys" in data:
            instance.primary_keys = PrimaryKeyConfiguration.from_dict(data["primary_keys"])
        if "foreign_keys" in data:
            instance.foreign_keys = ForeignKeyConfiguration.from_dict(data["foreign_keys"])
        instance.unique_constraints = UniqueConstraintConfiguration.from_dict(
            data.get("unique_constraints", {"enabled": False})
        )
        instance.check_constraints = CheckConstraintConfiguration.from_dict(
            data.get("check_constraints", {"enabled": False})
        )

        if "platform_optimizations" in data:
            instance.platform_optimizations = PlatformOptimizationConfiguration.from_dict(
                data["platform_optimizations"]
            )

        if "table_tunings" in data:
            for table_name, table_data in data["table_tunings"].items():
                instance.table_tunings[table_name] = TableTuning.from_dict(table_data)

        platform_data = data.get("platform_optimizations", {})
        if (
            "databricks_clustering_strategy" not in platform_data
            and instance.platform_optimizations.databricks_clustering_strategy == "none"
            and any(
                table_tuning.clustering or table_tuning.distribution for table_tuning in instance.table_tunings.values()
            )
        ):
            instance.platform_optimizations.databricks_clustering_strategy = "z_order"

        return instance
