from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from benchbox.core.dryrun import DryRunError, DryRunExecutor, tuning_preview_notes
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.system import SystemProfiler
from benchbox.core.tuning.ddl_generator import ColumnDefinition, get_ddl_generator
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]


def _template(platform: str) -> UnifiedTuningConfiguration:
    path = REPO_ROOT / "examples" / "tunings" / platform / "tpch_tuned.yaml"
    return UnifiedTuningConfiguration.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))


def _benchmark_config(unified: UnifiedTuningConfiguration) -> BenchmarkConfig:
    return BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        options={"tuning_enabled": True, "unified_tuning_configuration": unified},
    )


@pytest.mark.parametrize("mode", ["sql", "dataframe"])
def test_missing_schema_refuses_preview(tmp_path: Path, monkeypatch, mode):
    executor = DryRunExecutor(tmp_path)
    monkeypatch.setattr(executor, "_generate_schema_sql", lambda *_: None)
    config = _benchmark_config(_template("duckdb"))
    config.test_execution_type = "load_only"
    platform = "duckdb" if mode == "sql" else "polars-df"
    with pytest.raises(DryRunError, match=f"No {mode} schema"):
        executor.execute_dry_run(
            config,
            SystemProfiler().get_system_profile(),
            DatabaseConfig(type=platform, name="dry", execution_mode=mode),
        )


def test_postgres_vector_preview_uses_pgvector_for_schema_and_queries(tmp_path: Path):
    config = BenchmarkConfig(
        name="vector_search",
        display_name="Vector Search",
        scale_factor=0.01,
        options={"benchmark_options": {"dimensions": 64}},
    )
    result = DryRunExecutor(tmp_path).execute_dry_run(
        config, SystemProfiler().get_system_profile(), DatabaseConfig(type="postgresql", name="dry")
    )

    assert result.schema_sql and result.schema_sql.count("VECTOR(64)") == 2
    assert "<=>" in result.queries["Q1"]
    assert "<->" in result.queries["Q2"]
    assert "vector width" in result.estimated_resources["note"]


def test_tuned_sql_preview_keeps_requested_primary_keys(tmp_path: Path):
    unified = _template("duckdb")
    unified.primary_keys.enabled = True
    result = DryRunExecutor(tmp_path).execute_dry_run(
        _benchmark_config(unified), SystemProfiler().get_system_profile(), DatabaseConfig(type="duckdb", name="dry")
    )

    assert result.schema_sql and "PRIMARY KEY" in result.schema_sql.upper()


def test_data_only_dry_run_has_no_tuning_preview(tmp_path: Path):
    result = DryRunExecutor(output_dir=tmp_path).execute_dry_run(
        _benchmark_config(_template("snowflake")), SystemProfiler().get_system_profile(), None
    )

    assert not result.ddl_preview


def test_generator_lookup_failure_is_reported(tmp_path: Path, monkeypatch):
    import benchbox.core.tuning.ddl_generator as ddl_generator

    def _fail(platform: str):
        raise KeyError(platform)

    monkeypatch.setattr(ddl_generator, "get_ddl_generator", _fail)
    result = DryRunExecutor(output_dir=tmp_path).execute_dry_run(
        _benchmark_config(_template("duckdb")),
        SystemProfiler().get_system_profile(),
        DatabaseConfig(type="duckdb", name="dry"),
    )

    assert result.queries and result.schema_sql
    assert any("no tuning DDL generator for duckdb" in warning for warning in result.warnings)


def test_preview_only_platforms_get_a_banner_and_per_type_notes():
    config = UnifiedTuningConfiguration()
    config.disable_all_constraints()
    config.table_tunings["orders"] = TableTuning(
        table_name="orders", partitioning=[TuningColumn(name="o_orderdate", type="DATE", order=1)]
    )

    notes = tuning_preview_notes("pg-mooncake", config)

    assert any("comes from the tuning generator" in note for note in notes)
    assert any(
        note.startswith("Preview only: partitioning is not applied at execution on pg-mooncake") for note in notes
    )


def test_generator_driven_platforms_get_no_banner():
    notes = tuning_preview_notes("duckdb", _template("duckdb"))

    assert not any("comes from the tuning generator" in note for note in notes)


def test_duckdb_preview_lists_the_index_and_atomic_sort_statements(tmp_path: Path):
    result = DryRunExecutor(output_dir=tmp_path).execute_dry_run(
        _benchmark_config(_template("duckdb")),
        SystemProfiler().get_system_profile(),
        DatabaseConfig(type="duckdb", name="dry"),
    )

    statements = result.post_load_statements["lineitem"]
    assert any(statement.startswith("CREATE INDEX IF NOT EXISTS idx_lineitem_sort") for statement in statements)
    assert "BEGIN TRANSACTION;" in statements and "COMMIT;" in statements
    assert any(statement.startswith('CREATE TEMP TABLE "lineitem__ctas_sort"') for statement in statements)
    assert any(statement.startswith('INSERT INTO "lineitem"') for statement in statements)


def test_athena_preview_has_no_placeholder_comment():
    generator = get_ddl_generator("athena")
    tuning = TableTuning(table_name="orders", partitioning=[TuningColumn(name="o_orderdate", type="DATE", order=1)])
    clauses = generator.generate_tuning_clauses(tuning)
    ddl = generator.generate_create_table_ddl(
        "orders",
        [
            ColumnDefinition(name="o_orderkey", data_type="INTEGER"),
            ColumnDefinition(name="o_orderdate", data_type="DATE"),
        ],
        clauses,
    )

    assert "-- Note:" not in ddl
    assert "PARTITIONED BY" not in ddl
