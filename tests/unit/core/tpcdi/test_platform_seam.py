from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi import run_gate
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit_modifications import AUDIT_MODIFICATIONS
from benchbox.core.tpcdi.etl import apply, rendered, staging
from benchbox.core.tpcdi.etl.historical import TransformStep
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec, resolve_paths
from benchbox.core.tpcdi.etl.render import default_profile
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, STEPS_BY_NAME
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import (
    EXECUTION_SQL,
    TPCDIPlatformProfile,
    admitted_platforms,
    profile_for,
    tpcdi_profiles,
)
from benchbox.core.tpcdi.result_block import _etl_evidence
from benchbox.core.tpcdi.run_gate import TPCDI_PLATFORM_REFUSAL, tpcdi_runtime
from benchbox.core.tpcdi.schema import TPCDISchemaManager, type_map_for_dialect
from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

DUCKDB_STRATEGIES = {
    "ingest": "read_csv",
    "xml": "webbed",
    "apply": "update_insert_transaction",
    "boolean": "schema_emit",
}


class Unprofiled(TPCDIHooks):
    platform = "a-platform-without-a-profile"


class Adapter:
    def __init__(self, hooks: TPCDIHooks | None):
        self._hooks = hooks

    def tpcdi_hooks(self) -> TPCDIHooks | None:
        return self._hooks


class Recorder(TPCDIHooks):
    platform = "recording"

    def __init__(self) -> None:
        self.events: list[Any] = []

    def execute(self, connection, sql, parameters=None):
        self.events.append(("execute", sql))
        return connection

    def load_files(self, connection, relation, spec, paths):
        self.events.append(("load_files", relation, spec.parameter, list(paths)))

    def load_arrow(self, connection, relation, table):
        self.events.append(("load_arrow", relation, table.num_rows, table.column_names))

    def clone_table(self, connection, table, clone):
        self.events.append(("clone", table, clone))

    def publish(self, connection, swaps):
        self.events.append(("publish", dict(swaps)))

    def drop_table(self, connection, table):
        self.events.append(("drop", table))


class Counting:
    def execute(self, sql, *_args):
        return self

    def fetchone(self):
        return (0,)


def foreign_profile(**strategies: str) -> TPCDIPlatformProfile:
    base = default_profile()
    return replace(base, platform="recording", admitted=False, strategies={**base.strategies, **strategies})


def test_duckdb_records_the_strategies_it_always_used():
    profile = profile_for("duckdb")

    assert profile is not None and profile.admitted
    assert profile.strategy_labels() == DUCKDB_STRATEGIES
    assert _etl_evidence(profile, TPCDIHooks())["strategies"] == DUCKDB_STRATEGIES
    assert profile.native_ingest and not profile.client_xml and not profile.shadow_swap
    assert "duckdb" in admitted_platforms()


def test_every_profile_is_keyed_by_the_platform_it_names():
    profiles = tpcdi_profiles()

    assert "duckdb" in profiles
    assert all(key == profile.platform for key, profile in profiles.items())
    assert set(admitted_platforms()) == {key for key, profile in profiles.items() if profile.admitted}


def test_a_profile_must_name_all_four_strategies():
    with pytest.raises(ValueError, match="xml"):
        TPCDIPlatformProfile(
            platform="partial",
            dialect="duckdb",
            admitted=False,
            engine_package="duckdb",
            qualified_version="1",
            strategies={"ingest": "a", "apply": "b", "boolean": "c"},
        )


def test_duckdb_hooks_are_accepted_for_the_duckdb_adapter_class_only():
    from benchbox.platforms.duckdb import DuckDBAdapter
    from benchbox.platforms.ducklake import DuckLakeAdapter

    accepted = DuckDBAdapter.__new__(DuckDBAdapter)
    subclass = DuckLakeAdapter.__new__(DuckLakeAdapter)

    assert tpcdi_runtime(accepted).profile is profile_for("duckdb")
    assert subclass.tpcdi_hooks() is None
    with pytest.raises(RunRefusedError, match="TPC-DI is unavailable"):
        tpcdi_runtime(subclass)


def test_an_adapter_without_hooks_is_refused():
    from benchbox.platforms.sqlite import SQLiteAdapter

    assert SQLiteAdapter.__new__(SQLiteAdapter).tpcdi_hooks() is None
    for adapter in (object(), Adapter(None), SQLiteAdapter.__new__(SQLiteAdapter)):
        with pytest.raises(RunRefusedError) as refused:
            tpcdi_runtime(adapter)
        assert str(refused.value) == TPCDI_PLATFORM_REFUSAL


def test_hooks_for_a_platform_without_a_profile_are_refused():
    with pytest.raises(RunRefusedError):
        tpcdi_runtime(Adapter(Unprofiled()))


def test_a_profile_that_is_not_admitted_is_refused(monkeypatch):
    hidden = replace(default_profile(), admitted=False)
    monkeypatch.setattr(run_gate, "profile_for", lambda _key: hidden)

    with pytest.raises(RunRefusedError):
        tpcdi_runtime(Adapter(DuckDBTPCDIHooks(object())))


def test_the_command_line_gate_follows_the_admitted_profiles(monkeypatch):
    assert run_gate.tpcdi_refusal(platform="duckdb") is None
    assert run_gate.tpcdi_refusal(platform="a-platform-without-a-profile") == TPCDI_PLATFORM_REFUSAL
    monkeypatch.setattr(run_gate, "profile_for", lambda key: None)
    assert run_gate.tpcdi_refusal(platform="duckdb") == TPCDI_PLATFORM_REFUSAL


def test_audit_modifications_are_a_registry_and_duckdb_uses_none():
    assert {"flag_comparisons_to_boolean", "aggregate_correlated_scalar_subqueries", "lowercase_identifiers"} <= set(
        AUDIT_MODIFICATIONS
    )
    assert "type_union_null_batch_column" in AUDIT_MODIFICATIONS
    for platform in admitted_platforms():
        assert set(profile_for(platform).approved_modifications) <= AUDIT_MODIFICATIONS.keys()
    assert load_appendix_sql("audit", "duckdb").modifications == ()


def test_visibility_modifications_apply_only_to_visibility_sql_and_are_recorded():
    profile = profile_for("clickhouse-local")
    assert profile is not None and profile.visibility_modifications
    for name in ("visibility_1", "visibility_2"):
        assert load_appendix_sql(name, profile=profile).modifications == profile.approved_modifications
    assert load_appendix_sql("validation", profile=profile).modifications == profile.appendix_modifications
    assert profile.approved_modifications[-len(profile.visibility_modifications) :] == profile.visibility_modifications


def test_a_profile_naming_an_unregistered_visibility_modification_is_refused():
    unknown = replace(default_profile(), visibility_modifications=("not_registered",))

    with pytest.raises(ValueError, match="not_registered"):
        load_appendix_sql("visibility_1", profile=unknown)


def test_a_profile_naming_an_unregistered_audit_modification_is_refused():
    unknown = replace(default_profile(), appendix_modifications=("not_registered",))

    with pytest.raises(ValueError, match="not_registered"):
        load_appendix_sql("validation", profile=unknown)


def test_schema_maps_come_from_the_profile_when_one_exists():
    profile = replace(
        default_profile(),
        dialect="clickhouse",
        flag_type_map={"BOOLEAN": "Bool"},
        type_map={"TIME": "String"},
        ddl_options={"strip_not_null": True},
    )

    ddl = TPCDISchemaManager().get_create_table_ddl("clickhouse", profile)
    dim_time = next(statement for statement in ddl if "DimTime" in statement)

    assert "Bool" in " ".join(ddl)
    assert "String" in dim_time
    assert "NOT NULL" not in dim_time
    assert type_map_for_dialect("duckdb") == {}
    assert type_map_for_dialect("clickhouse") == {"BOOLEAN": "SMALLINT", "TIME": "String"}


def test_every_file_ingest_statement_describes_one_read_csv():
    names = {step.path: step for step in INGEST_STEPS if not step.requires_xml}
    assert names
    for path, step in names.items():
        spec = parse_ingest_spec(path.read_text(encoding="utf-8"))
        assert spec is not None and spec.parameter == step.parameter
        assert spec.columns and not spec.header
    assert parse_ingest_spec(STEPS_BY_NAME["customer_mgmt"].path.read_text(encoding="utf-8")) is None


def test_ingest_options_are_read_from_the_canonical_sql():
    finwire = parse_ingest_spec(STEPS_BY_NAME["finwire"].path.read_text(encoding="utf-8"))
    trade = parse_ingest_spec(STEPS_BY_NAME["trade"].path.read_text(encoding="utf-8"))

    assert finwire is not None and (finwire.delimiter, finwire.quote, finwire.null_string) == ("\x1f", "", None)
    assert finwire.columns == (("line", "VARCHAR"),)
    assert trade is not None and (trade.delimiter, trade.null_string, trade.filename) == ("|", "", True)
    assert trade.columns[0] == ("t_id", "BIGINT")


def test_a_glob_path_is_expanded_in_python_and_a_list_is_kept(tmp_path):
    for name in ("FINWIRE2020Q2", "FINWIRE2020Q1", "other.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")

    assert resolve_paths(str(tmp_path / "FINWIRE[0-9][0-9][0-9][0-9]Q[1-4]")) == [
        str(tmp_path / "FINWIRE2020Q1"),
        str(tmp_path / "FINWIRE2020Q2"),
    ]
    assert resolve_paths(str(tmp_path / "other.txt")) == [str(tmp_path / "other.txt")]
    assert resolve_paths([str(tmp_path / "a")]) == [str(tmp_path / "a")]


def test_staging_directories_are_literal_even_for_quarter_patterns(tmp_path):
    for directory in ("run[1]", "run1"):
        batch = tmp_path / directory / "Batch1"
        batch.mkdir(parents=True)
        (batch / "Date.txt").touch()
        (batch / "FINWIRE2020Q1").touch()
    literal = tmp_path / "run[1]" / "Batch1"
    assert resolve_paths(str(literal / "Date.txt")) == [str(literal / "Date.txt")]
    assert resolve_paths(str(literal / STEPS_BY_NAME["finwire"].source)) == [str(literal / "FINWIRE2020Q1")]


def test_files_the_platform_cannot_read_are_loaded_inside_the_timed_step(tmp_path, monkeypatch):
    hooks = Recorder()
    runtime = TPCDIRuntime(foreign_profile(ingest="datafusion_csv"), hooks)
    seen: list[Any] = []

    def render(sql, profile, *, before=(), after=()):
        seen.append([name for name, _ in before] + [name for name, _ in after])
        return ["INSERT INTO FinWire SELECT * FROM tpcdi_src_ingest_finwire"]

    monkeypatch.setattr(staging, "render_sql", render)
    for name in ("FINWIRE2020Q1", "FINWIRE2020Q2"):
        (tmp_path / "Batch1").mkdir(exist_ok=True)
        (tmp_path / "Batch1" / name).write_text("x", encoding="utf-8")

    result = staging.run_step(
        Counting(),
        STEPS_BY_NAME["finwire"],
        runtime,
        staging.step_parameters(tmp_path, STEPS_BY_NAME["finwire"], 1),
        table_exists=True,
    )

    assert seen == [[staging.REPLACE_TABLE_FUNCTION]]
    kinds = [event[0] for event in hooks.events]
    assert kinds == ["load_files", "execute", "drop"]
    assert [Path(path).name for path in hooks.events[0][3]] == ["FINWIRE2020Q1", "FINWIRE2020Q2"]
    assert hooks.events[0][1] == hooks.events[2][1] == "tpcdi_src_ingest_finwire"
    assert result.rows == 0 and result.seconds >= 0


def test_historical_and_incremental_ingest_files_stage_into_distinct_relations():
    files = {step.path for step in (*INGEST_STEPS, *INCREMENTAL_INGEST_STEPS)}
    relations = {staging.source_relation(step): step.path for step in (*INGEST_STEPS, *INCREMENTAL_INGEST_STEPS)}

    assert {step.name for step in INGEST_STEPS} & {step.name for step in INCREMENTAL_INGEST_STEPS}
    assert len(relations) == len(files)


def test_a_platform_that_reads_files_natively_never_loads_them(monkeypatch):
    hooks = Recorder()
    runtime = TPCDIRuntime(replace(foreign_profile(), strategies=DUCKDB_STRATEGIES), hooks)

    result = staging.run_step(
        Counting(), STEPS_BY_NAME["finwire"], runtime, {"finwire_path": "/nowhere"}, table_exists=True
    )

    assert [event[0] for event in hooks.events] == ["execute"]
    assert result.rows == 0


def test_client_side_xml_is_parsed_in_python_and_needs_no_extension(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    hooks = Recorder()
    runtime = TPCDIRuntime(foreign_profile(xml="client_python"), hooks)
    document = tmp_path / "CustomerMgmt.xml"
    document.write_text(
        '<TPCDI:Actions xmlns:TPCDI="urn:x"><TPCDI:Action ActionType="NEW" ActionTS="2020-01-01T00:00:00">'
        '<Customer C_ID="7"><Name><C_L_NAME>Doe</C_L_NAME></Name></Customer></TPCDI:Action></TPCDI:Actions>',
        encoding="utf-8",
    )
    monkeypatch.setattr(staging, "render_sql", lambda sql, profile, *, before=(), after=(): ["SELECT 1"])
    staging.prepare_xml_reader(Counting(), allow_third_party_extensions=False, runtime=runtime)

    staging.run_step(
        Counting(),
        STEPS_BY_NAME["customer_mgmt"],
        runtime,
        {"customer_mgmt_path": str(document)},
        table_exists=False,
    )

    load = hooks.events[0]
    assert load[:3] == ("load_arrow", "tpcdi_src_ingest_customer_mgmt", 1)
    assert load[3][:4] == ["actiontype", "actionts", "customerid", "taxid"]
    assert [event[0] for event in hooks.events] == ["load_arrow", "execute", "drop"]


def test_the_native_xml_reader_still_needs_the_extension_option():
    runtime = TPCDIRuntime(default_profile(), Recorder())

    with pytest.raises(staging.ThirdPartyExtensionRequired):
        staging.prepare_xml_reader(Counting(), allow_third_party_extensions=False, runtime=runtime)


def test_written_tables_include_messages_but_leave_out_temporary_tables():
    step = next(step for step in INCREMENTAL_STEPS if step.name == "dim_customer")
    sql = step.path.read_text(encoding="utf-8")

    assert apply.written_tables(sql) == ["DImessages", "DimCustomer"]


def shadow_runtime(*, active: bool) -> tuple[TPCDIRuntime, Recorder]:
    hooks = Recorder()
    profile = foreign_profile(apply="shadow_swap")
    return TPCDIRuntime(profile, hooks, visibility_active=active), hooks


def test_shadow_swap_runs_against_clones_and_publishes_once(monkeypatch):
    runtime, hooks = shadow_runtime(active=True)
    seen: list[Any] = []

    def render(sql, profile, *, before=(), after=()):
        seen.append(list(after))
        return ["INSERT INTO DimCustomer__shadow SELECT 1"]

    monkeypatch.setattr(apply, "render_sql", render)
    step = TransformStep("dim_customer", "DimCustomer", INCREMENTAL_STEPS[0].directory, atomic=True)

    apply.run(Counting(), step.path.read_text(encoding="utf-8"), ["unused"], runtime, {"batch_id": 2})

    assert [event[0] for event in hooks.events] == ["clone", "clone", "execute", "publish"]
    swaps = {"DImessages": "DImessages__shadow", "DimCustomer": "DimCustomer__shadow"}
    assert hooks.events[-1][1] == swaps
    assert seen[0] == [(apply.RETARGET_TABLES, {"tables": swaps})]


def test_a_failed_shadow_swap_drops_its_clones_and_publishes_nothing(monkeypatch):
    class FailingHooks(Recorder):
        def execute(self, connection, sql, parameters=None):
            raise RuntimeError("boom")

    hooks = FailingHooks()
    runtime = TPCDIRuntime(foreign_profile(apply="shadow_swap"), hooks, visibility_active=True)
    monkeypatch.setattr(apply, "render_sql", lambda sql, profile, *, before=(), after=(): ["SELECT 1"])

    with pytest.raises(RuntimeError, match="boom"):
        apply.run(Counting(), "INSERT INTO DimAccount SELECT 1", ["unused"], runtime, {})

    assert [event[0] for event in hooks.events] == ["clone", "drop"]
    assert hooks.events[1][1] == "DimAccount__shadow"


def test_without_a_visibility_session_a_shadow_swap_platform_writes_directly():
    runtime, hooks = shadow_runtime(active=False)

    apply.run(Counting(), "INSERT INTO DimAccount SELECT 1", ["SELECT 1"], runtime, {})

    assert [event[0] for event in hooks.events] == ["execute"]


def test_the_transaction_strategy_wraps_statements_and_rolls_back_on_failure():
    class Hooks(Recorder):
        def execute(self, connection, sql, parameters=None):
            self.events.append(sql)
            if sql == "SELECT boom":
                raise RuntimeError("boom")

    hooks = Hooks()
    runtime = TPCDIRuntime(default_profile(), hooks)

    with pytest.raises(RuntimeError):
        apply.run(Counting(), "", ["SELECT boom"], runtime, {})

    assert hooks.events == ["BEGIN", "SELECT boom", "ROLLBACK"]


def test_an_unknown_apply_strategy_is_refused():
    runtime = TPCDIRuntime(foreign_profile(apply="invented"), Recorder())

    with pytest.raises(ValueError, match="invented"):
        apply.run(Counting(), "", [], runtime, {})


def test_every_admitted_profile_carries_the_version_its_evidence_was_qualified_on():
    import tomllib
    from pathlib import Path

    lock = tomllib.loads((Path(__file__).parents[4] / "uv.lock").read_text(encoding="utf-8"))
    locked = {package["name"]: package["version"] for package in lock["package"]}
    qualified = {key: tpcdi_profiles()[key].qualified_version for key in admitted_platforms()}

    assert qualified == {
        "clickhouse-local": "4.5.0",
        "datafusion": "55.0.0",
        "duckdb": locked["duckdb"],
        "polars": locked["polars"],
    }
    assert all(tpcdi_profiles()[key].engine_package for key in admitted_platforms())
    polars = tpcdi_profiles()["polars"]
    assert polars.companion_packages == {"deltalake": locked["deltalake"], "duckdb": locked["duckdb"]}


def test_rendered_sql_digest_follows_what_the_engine_executes(monkeypatch):
    profile = profile_for("duckdb")
    assert profile is not None
    hooks = TPCDIHooks()
    first = rendered.rendered_sql_sha256(profile, hooks)

    assert rendered.rendered_sql_sha256(profile, hooks) == first
    assert _etl_evidence(profile, hooks)["rendered_sql_sha256"] == first

    original = rendered.step_statements

    def altered(step, step_profile):
        statements = original(step, step_profile)
        return [*statements[:-1], statements[-1] + " "] if step is rendered.EXECUTION_ORDER[-1] else statements

    with monkeypatch.context() as patch:
        patch.setattr(rendered, "step_statements", altered)
        assert rendered.rendered_sql_sha256(profile, hooks) != first

    class Folding(TPCDIHooks):
        def executed_statements(self, sql):
            return [sql.lower()]

    assert rendered.rendered_sql_sha256(profile, Folding()) != first

    original_ddl = TPCDISchemaManager.get_create_table_ddl
    monkeypatch.setattr(
        TPCDISchemaManager,
        "get_create_table_ddl",
        lambda self, dialect="standard", profile=None: [*original_ddl(self, dialect, profile), "SELECT 1"],
    )
    assert rendered.rendered_sql_sha256(profile, hooks) != first


def test_rendered_sql_digest_separates_engines_and_matches_the_executed_statements(tmp_path):
    digests = {}
    for key in admitted_platforms():
        profile = profile_for(key)
        assert profile is not None
        hooks = TPCDIHooks()
        if profile.execution_mode != EXECUTION_SQL:
            assert "rendered_sql_sha256" not in _etl_evidence(profile, hooks)
            continue
        digests[key] = rendered.rendered_sql_sha256(profile, hooks)
        runtime = TPCDIRuntime(profile, hooks)
        for step in rendered.EXECUTION_ORDER:
            parameters = {step.parameter: str(tmp_path / step.source)} if isinstance(step, staging.IngestStep) else {}
            prepared = staging.prepare_step(step, runtime, step.path.read_text(encoding="utf-8"), parameters)
            assert prepared.statements == rendered.step_statements(step, profile)
    assert len(digests) > 1
    assert len(set(digests.values())) == len(digests)


def test_rendered_sql_digest_ignores_the_wheel_and_follows_the_effective_render(monkeypatch):
    from benchbox.core.tpcdi.etl import render

    profile = profile_for("duckdb")
    assert profile is not None
    hooks = TPCDIHooks()
    original = render.translate_sql_query

    def wheel(version, suffix=""):
        def translate(*args, **kwargs):
            translate.reported_version = version
            return original(*args, **kwargs) + suffix

        return translate

    digests = []
    for version in ("30.41.0.1", "30.41.0.2"):
        with monkeypatch.context() as patch:
            patch.setattr(render, "translate_sql_query", wheel(version))
            digests.append(rendered.rendered_sql_sha256(profile, hooks))
    assert digests[0] == digests[1] == rendered.rendered_sql_sha256(profile, hooks)

    with monkeypatch.context() as patch:
        patch.setattr(render, "translate_sql_query", wheel("30.41.0.3", "\n;SELECT 1"))
        assert rendered.rendered_sql_sha256(profile, hooks) != digests[0]


@pytest.mark.parametrize("constant", ["LATEST_BATCH_SQL", "COMPLETION_RECORD_SQL"])
def test_rendered_sql_digest_covers_the_phase_queries(monkeypatch, constant):
    profile = profile_for("duckdb")
    assert profile is not None
    hooks = TPCDIHooks()
    first = rendered.rendered_sql_sha256(profile, hooks)

    monkeypatch.setattr(rendered, constant, getattr(rendered, constant).replace("SELECT", "SELECT 1 AS probe,"))
    assert rendered.rendered_sql_sha256(profile, hooks) != first


def test_rendered_sql_digest_covers_the_audit_support_statements(monkeypatch):
    profile = profile_for("duckdb")
    assert profile is not None
    hooks = TPCDIHooks()
    first = rendered.rendered_sql_sha256(profile, hooks)

    monkeypatch.setattr(
        rendered, "AUDIT_SQL", {**rendered.AUDIT_SQL, "attributes_in_later_batches": "SELECT 1 AS probe"}
    )
    assert rendered.rendered_sql_sha256(profile, hooks) != first
