from __future__ import annotations

import re
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi import platform_power
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import IngestStep, prepare_step
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import admitted_platforms, profile_for, tpcdi_profiles
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.utils.dialect_utils import parse_sql_statements, sql_expressions
from tests.unit.sql_compat.golden_corpus._tpcdi_platform import (
    APPENDIX_NAMES,
    PHASE_STATEMENTS,
    STEPS,
    render_appendix,
    render_etl_step,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

CANDIDATES = ("postgresql", "cedardb", "trino")
UNADMITTED = ("trino",)
UNIVERSAL = r"\*\s*EXCEPT\b|\bEXCLUDE\b|READ_CSV|INT128"
POSTGRES = UNIVERSAL + r"|IGNORE NULLS|TRY_CAST|CREATE OR REPLACE|\bARG_(?:MAX|MIN)\b|REGEXP_EXTRACT"
REJECTED = {
    "postgresql": POSTGRES,
    "cedardb": POSTGRES.replace(r"|\bARG_(?:MAX|MIN)\b", "") + r"|TO_CHAR\(|TO_TIMESTAMP\(|PG_INPUT_IS_VALID",
    "trino": UNIVERSAL + r"|CREATE TEMPORARY|(?m:^\s*UPDATE\b)",
}


def renderers(platform: str) -> dict[str, Callable[[], str]]:
    profile = profile_for(platform)
    found: dict[str, Callable[[], str]] = {}
    for name, step in STEPS:
        found[f"etl:{name}"] = render_etl_step(step, platform)
        parameters = {step.parameter: step.source} if isinstance(step, IngestStep) else {}
        runtime = TPCDIRuntime(profile, TPCDIHooks(), visibility_active=False)
        found[f"etl-without-visibility:{name}"] = lambda step=step, runtime=runtime, parameters=parameters: ";\n".join(
            prepare_step(step, runtime, step.path.read_text(encoding="utf-8"), parameters).statements
        )
    for name, sql in PHASE_STATEMENTS.items():
        if name != "webbed_loaded":
            before = [("replace_table_function", {"function": "read_csv", "table": "tpcdi_src_audit"})]
            found[f"phase:{name}"] = lambda sql=sql, before=before: ";\n".join(
                render_sql(sql, profile, before=before if "read_csv" in sql.lower() else [])
            )
    for name in APPENDIX_NAMES:
        found[f"appendix:{name}"] = render_appendix(name, platform)
    return found


def reads_of_dropped_tables(sql: str, dialect: str) -> list[str]:
    exp = sql_expressions()
    dropped: set[str] = set()
    found: list[str] = []
    for statement in parse_sql_statements(sql, dialect):
        if isinstance(statement, exp.Drop):
            dropped.update(table.name.lower() for table in statement.find_all(exp.Table))
            continue
        created = None
        if isinstance(statement, exp.Create):
            target = statement.this
            created = target.this if isinstance(target, exp.Schema) else target
        read = {table.name.lower() for table in statement.find_all(exp.Table) if table is not created}
        found.extend(sorted(read & dropped))
        if created is not None:
            dropped.discard(created.name.lower())
    return found


def test_a_rebuild_that_drops_its_own_source_is_detected():
    assert reads_of_dropped_tables("DROP TABLE IF EXISTS t; CREATE TABLE t AS SELECT * FROM t", "duckdb") == ["t"]


@pytest.mark.parametrize("platform", sorted(tpcdi_profiles()))
def test_no_statement_reads_a_table_that_an_earlier_one_dropped(platform):
    dialect = profile_for(platform).dialect
    offenders = {
        unit: tables
        for unit, render in renderers(platform).items()
        if (tables := reads_of_dropped_tables(render(), dialect))
    }

    assert offenders == {}


@pytest.mark.parametrize("platform", CANDIDATES)
def test_every_candidate_renders_under_strict_rendering_without_rejected_constructs(platform):
    pattern = re.compile(REJECTED[platform], re.IGNORECASE)

    offenders = sorted(unit for unit, render in renderers(platform).items() if pattern.search(render()))

    assert offenders == []


@pytest.mark.parametrize("platform", UNADMITTED)
def test_candidate_profiles_hand_out_hooks_and_stay_refused(platform):
    from benchbox.core.platform_registry import PlatformRegistry

    adapter_class = PlatformRegistry.get_adapter_class(platform)
    adapter = adapter_class.__new__(adapter_class)

    assert adapter.tpcdi_hooks().platform == platform
    assert platform not in admitted_platforms()
    with pytest.raises(RunRefusedError, match="TPC-DI is unavailable"):
        tpcdi_runtime(adapter)


def test_trino_insert_casts_are_reported_only_for_scripts_that_write_messages():
    profile = profile_for("trino")

    assert "insert_select_cast_to_target" not in load_appendix_sql("audit", profile=profile).modifications
    assert "insert_select_cast_to_target" in load_appendix_sql("validation", profile=profile).modifications


def test_a_power_run_refuses_trino_without_atomic_table_replacement(monkeypatch):
    runtime = SimpleNamespace(profile=profile_for("trino"), hooks=None)
    monkeypatch.setattr(platform_power, "tpcdi_runtime", lambda _adapter: runtime)
    benchmark = SimpleNamespace(take_initialization_record=object)

    with pytest.raises(ValueError, match="no atomic table replacement"):
        platform_power.execute_tpcdi_power_test(None, benchmark, None, {}, console=None)


def test_adapter_subclasses_do_not_inherit_the_hooks_of_the_engine_they_extend():
    from benchbox.platforms.starburst import StarburstAdapter
    from benchbox.platforms.timescaledb import TimescaleDBAdapter

    assert TimescaleDBAdapter.__new__(TimescaleDBAdapter).tpcdi_hooks() is None
    assert StarburstAdapter.__new__(StarburstAdapter).tpcdi_hooks() is None
