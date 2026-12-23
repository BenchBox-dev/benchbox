from __future__ import annotations

import re
from collections.abc import Callable
from functools import cache
from types import SimpleNamespace

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi import platform_power
from benchbox.core.tpcdi.appendix import RECEIPT_SUPPORT_FILES, load_appendix_sql
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.platform_profile import admitted_platforms, profile_for, tpcdi_profiles
from benchbox.core.tpcdi.run_gate import TPCDI_PLATFORM_REFUSAL, tpcdi_refusal, tpcdi_runtime
from tests.unit.sql_compat.golden_corpus._tpcdi_platform import (
    APPENDIX_NAMES,
    PHASE_STATEMENTS,
    STEPS,
    render_appendix,
    render_etl_step,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

CANDIDATES = (
    "postgresql",
    "cedardb",
    "doris",
    "starrocks",
    "trino",
    "presto",
    "lakesail",
    "pyspark",
)
ADMITTED = {"clickhouse-local", "datafusion", "duckdb", "polars"}
UNIVERSAL = r"\*\s*EXCEPT\b|\bEXCLUDE\b|READ_CSV|INT128"
REJECTED = {
    "postgresql": UNIVERSAL + r"|IGNORE NULLS|TRY_CAST|CREATE OR REPLACE|\bARG_(?:MAX|MIN)\b|REGEXP_EXTRACT",
    "cedardb": UNIVERSAL
    + r"|IGNORE NULLS|TRY_CAST|CREATE OR REPLACE|\bARG_(?:MAX|MIN)\b|REGEXP_EXTRACT|TO_CHAR\(|TO_TIMESTAMP\(",
    "doris": UNIVERSAL + r"|IGNORE NULLS|CREATE OR REPLACE|(?m:^\s*UPDATE\b)",
    "starrocks": UNIVERSAL + r"|TRY_CAST|CREATE OR REPLACE|NULLS (?:FIRST|LAST)\)|(?m:^\s*UPDATE\b)",
    "trino": UNIVERSAL + r"|CREATE TEMPORARY|(?m:^\s*UPDATE\b)",
    "presto": UNIVERSAL + r"|CREATE TEMPORARY|CREATE OR REPLACE|(?m:^\s*UPDATE\b)",
    "lakesail": UNIVERSAL
    + r"|(?m:^\s*UPDATE\b)|(?m:^\s*WITH\b.*\bINSERT INTO\b)|DROP TABLE (?:\w+_(?:changes|staging|flags))",
    "pyspark": UNIVERSAL
    + r"|CREATE OR REPLACE|(?m:^\s*UPDATE\b)|(?m:^\s*WITH\b.*\bINSERT INTO\b)|DROP TABLE (?:\w+_(?:changes|staging|flags))",
}


def render_phase(name: str, sql: str, platform: str) -> str:
    before = (
        [("replace_table_function", {"function": "read_csv", "table": "tpcdi_src_audit"})]
        if "read_csv" in sql.lower()
        else []
    )
    return ";\n".join(render_sql(sql, profile_for(platform), before=before))


@cache
def rendered(platform: str) -> tuple[dict[str, str], dict[str, str]]:
    units: dict[str, str] = {}
    failures: dict[str, str] = {}
    renderers: list[tuple[str, Callable[[], str]]] = [
        (f"etl:{name}", render_etl_step(step, platform)) for name, step in STEPS
    ]
    renderers += [
        (f"phase:{name}", lambda name=name, sql=sql: render_phase(name, sql, platform))
        for name, sql in PHASE_STATEMENTS.items()
        if name != "webbed_loaded"
    ]
    renderers += [(f"appendix:{name}", render_appendix(name, platform)) for name in APPENDIX_NAMES]
    for unit, render in renderers:
        try:
            units[unit] = render()
        except Exception as error:
            failures[unit] = str(error).splitlines()[0]
    return units, failures


def etl(platform: str, name: str) -> str:
    step = next(step for key, step in STEPS if key == name)
    return render_etl_step(step, platform)()


def test_trino_insert_casts_are_reported_only_for_scripts_that_write_messages():
    profile = profile_for("trino")
    assert profile is not None
    assert "insert_select_cast_to_target" not in load_appendix_sql("audit", profile=profile).modifications
    for name in RECEIPT_SUPPORT_FILES:
        script = load_appendix_sql(name, profile=profile)
        assert "insert_select_cast_to_target" in script.modifications
        assert script.modifications == profile.approved_modifications


def test_the_admitted_set_is_exactly_the_four_qualified_engines():
    assert set(admitted_platforms()) == ADMITTED


@pytest.mark.parametrize("platform", CANDIDATES)
def test_candidate_profiles_are_registered_but_not_admitted(platform):
    profile = tpcdi_profiles()[platform]

    assert profile.admitted is False
    assert profile.execution_mode == "sql"
    assert tpcdi_refusal(platform=platform) == TPCDI_PLATFORM_REFUSAL


@pytest.mark.parametrize("platform", CANDIDATES)
def test_every_candidate_renders_the_full_etl_under_strict_rendering(platform):
    assert rendered(platform)[1] == {}


@pytest.mark.parametrize("platform", CANDIDATES)
def test_rendered_statements_carry_no_construct_the_engine_is_known_to_reject(platform):
    pattern = re.compile(REJECTED[platform], re.IGNORECASE)

    offenders = sorted(unit for unit, text in rendered(platform)[0].items() if pattern.search(text))

    assert offenders == []


@pytest.mark.parametrize("platform", ("cedardb",))
def test_last_value_ignoring_nulls_becomes_a_running_group_maximum(platform):
    text = etl(platform, "historical:dim_customer")

    assert "__lv0" in text and "IGNORE NULLS" not in text and "ARRAY_AGG" not in text


def test_doris_replaces_the_ignore_nulls_window_that_its_generator_would_drop():
    text = etl("doris", "historical:dim_customer")

    assert "__lv0" in text and "IGNORE" not in text


@pytest.mark.parametrize("platform", ("trino", "presto"))
def test_temporary_tables_become_ordinary_tables_for_engines_without_them(platform):
    text = etl(platform, "historical:fact_market_history")

    assert "CREATE TABLE market_history_staging" in text and "TEMPORARY" not in text


@pytest.mark.parametrize("platform", ("lakesail", "pyspark"))
def test_temporary_views_are_dropped_as_views_on_spark(platform):
    text = etl(platform, "historical:fact_market_history")

    assert "CREATE TEMPORARY VIEW market_history_staging" in text
    assert "DROP VIEW market_history_staging" in text


@pytest.mark.parametrize("platform", ("doris", "starrocks", "trino", "presto", "lakesail", "pyspark"))
def test_shadow_swap_engines_rebuild_updated_dimensions_into_shadow_tables(platform):
    text = etl(platform, "incremental:dim_customer")

    assert "DimCustomer__shadow" in text or "dimcustomer__shadow" in text.lower()
    assert not re.search(r"(?m)^\s*UPDATE\b", text)


@pytest.mark.parametrize("platform", ("postgresql", "cedardb"))
def test_transaction_engines_keep_row_updates_in_place(platform):
    assert re.search(r"(?m)^\s*UPDATE\b", etl(platform, "incremental:dim_customer"))
    assert profile_for(platform).strategies["apply"] == "update_insert_transaction"


def test_cedardb_and_postgresql_share_the_ingest_and_xml_strategies_but_not_every_rewrite():
    postgres, cedar = profile_for("postgresql"), profile_for("cedardb")

    assert postgres.dialect == cedar.dialect == "postgres"
    assert postgres.strategies == cedar.strategies
    assert {name for name, _ in cedar.etl_rewrites} - {name for name, _ in postgres.etl_rewrites} == {
        "ignore_nulls_to_running_group_max",
        "strftime_to_date_parts",
        "to_timestamp_text_to_cast",
    }


@pytest.mark.parametrize("platform", CANDIDATES)
def test_an_engine_adapter_hands_out_hooks_for_its_own_profile_and_the_gate_still_refuses(platform):
    from benchbox.core.platform_registry import PlatformRegistry

    adapter_class = PlatformRegistry.get_adapter_class(platform)
    adapter = adapter_class.__new__(adapter_class)

    hooks = adapter.tpcdi_hooks()

    assert hooks is not None and hooks.platform == platform
    assert profile_for(hooks.platform) is tpcdi_profiles()[platform]
    with pytest.raises(RunRefusedError, match="TPC-DI is unavailable"):
        tpcdi_runtime(adapter)


@pytest.mark.parametrize("platform", ["trino", "presto", "lakesail", "pyspark"])
def test_a_power_run_refuses_an_engine_without_atomic_table_replacement(platform, monkeypatch):
    runtime = SimpleNamespace(profile=profile_for(platform), hooks=None)
    monkeypatch.setattr(platform_power, "tpcdi_runtime", lambda _adapter: runtime)
    benchmark = SimpleNamespace(take_initialization_record=object)

    with pytest.raises(ValueError, match="no atomic table replacement"):
        platform_power.execute_tpcdi_power_test(None, benchmark, None, {}, console=None)


def test_adapter_subclasses_do_not_inherit_the_hooks_of_the_engine_they_extend():
    from benchbox.platforms.starburst import StarburstAdapter
    from benchbox.platforms.timescaledb import TimescaleDBAdapter

    assert TimescaleDBAdapter.__new__(TimescaleDBAdapter).tpcdi_hooks() is None
    assert StarburstAdapter.__new__(StarburstAdapter).tpcdi_hooks() is None
