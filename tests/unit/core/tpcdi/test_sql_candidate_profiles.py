from __future__ import annotations

import re
from collections.abc import Callable

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi.etl.apply import shadow_statements
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import IngestStep, prepare_step
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, admitted_keys, profile_for, tpcdi_profiles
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

CANDIDATES = ("postgresql", "cedardb", "starrocks", "doris")
UNIVERSAL = r"\*\s*EXCEPT\b|\bEXCLUDE\b|READ_CSV|INT128"
POSTGRES = UNIVERSAL + r"|IGNORE NULLS|TRY_CAST|CREATE OR REPLACE|\bARG_(?:MAX|MIN)\b|REGEXP_EXTRACT"
REJECTED = {
    "postgresql": POSTGRES,
    "cedardb": POSTGRES.replace(r"|\bARG_(?:MAX|MIN)\b", "") + r"|TO_CHAR\(|TO_TIMESTAMP\(|PG_INPUT_IS_VALID",
    "starrocks": UNIVERSAL + r"|TRY_CAST|CREATE OR REPLACE|\bFILTER\s*\(",
    "doris": UNIVERSAL + r"|CREATE OR REPLACE|\bFILTER\s*\(|AS __s\(__k\)",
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


def test_starrocks_statements_name_every_derived_table():
    exp = sql_expressions()
    offenders = sorted(
        unit
        for unit, render in renderers("starrocks").items()
        if any(
            isinstance(subquery.parent, (exp.From, exp.Join)) and not subquery.alias
            for statement in parse_sql_statements(render(), "starrocks")
            for subquery in statement.find_all(exp.Subquery)
        )
    )

    assert offenders == []


@pytest.mark.parametrize("platform", ["starrocks", "pyspark", "trino"])
def test_shadow_statements_never_name_the_published_table(platform):
    runtime = TPCDIRuntime(profile_for(platform), TPCDIHooks(), visibility_active=True)
    offenders = []
    for step in INCREMENTAL_STEPS:
        targets, statements = shadow_statements(step.path.read_text(encoding="utf-8"), runtime)
        published = "|".join(targets)
        written = re.compile(rf"\b(?:FROM|JOIN|INTO|TABLE|WITH|UPDATE)\s+(?:{published})\b", re.IGNORECASE)
        offenders += [(step.name, statement) for statement in statements if written.search(statement)]

    assert offenders == []


def test_a_rebuild_that_drops_its_own_source_is_detected():
    assert reads_of_dropped_tables("DROP TABLE IF EXISTS t; CREATE TABLE t AS SELECT * FROM t", "duckdb") == ["t"]


@pytest.mark.parametrize("platform", [platform for platform, mode in tpcdi_profiles() if mode == EXECUTION_SQL])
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


def test_adapter_subclasses_do_not_inherit_the_hooks_of_the_engine_they_extend():
    from benchbox.platforms.pg_duckdb import PgDuckDBAdapter
    from benchbox.platforms.timescaledb import TimescaleDBAdapter

    class Extended(PgDuckDBAdapter):
        pass

    assert TimescaleDBAdapter.__new__(TimescaleDBAdapter).tpcdi_hooks() is None
    assert Extended.__new__(Extended).tpcdi_hooks() is None


@pytest.mark.parametrize("step", ["historical:fact_market_history", "incremental:fact_market_history"])
def test_cedardb_frames_the_market_history_year_on_a_numeric_date_key(step):
    sql = render_etl_step(dict(STEPS)[step], "cedardb")()

    assert "EXTRACT(YEAR FROM dm_date) * 372" in sql
    assert "RANGE BETWEEN 371 PRECEDING AND CURRENT ROW" in sql
    assert "__w0" not in sql


@pytest.mark.parametrize("platform", ["postgresql", "starrocks", "doris", "databend"])
@pytest.mark.parametrize("step", ["historical:fact_market_history", "incremental:fact_market_history"])
def test_the_market_history_year_is_computed_from_whole_months(platform, step):
    sql = render_etl_step(dict(STEPS)[step], platform)()

    assert "RANGE BETWEEN" not in sql
    assert "__m0_running" in sql


def test_databend_looks_up_the_security_of_each_distinct_symbol_and_day():
    sql = render_etl_step(dict(STEPS)["historical:dim_trade"], "databend")()

    assert re.search(r"JOIN __bb_lookup AS s ON s\.__bb_k0 = t\.t_s_symb", sql)
