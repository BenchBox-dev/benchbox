from __future__ import annotations

from unittest.mock import Mock

import pytest

from benchbox.core.tpcdi.etl import rendered, staging
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, admitted_platforms, profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.platforms.clickhouse_local_tpcdi import ClickHouseLocalTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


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


def test_clickhouse_file_loader_sql_changes_the_digest():
    profile = profile_for("clickhouse-local")
    assert profile is not None
    step = staging.INGEST_STEPS[0]
    spec = parse_ingest_spec(step.path.read_text(encoding="utf-8"))
    assert spec is not None
    relation = staging.source_relation(step)
    hooks = ClickHouseLocalTPCDIHooks(None)
    original = Mock()
    hooks.load_files(original, relation, spec, ("input.csv",))

    class TrimmingHooks(ClickHouseLocalTPCDIHooks):
        def file_ingest_statements(self, relation, spec, paths):
            for statement in super().file_ingest_statements(relation, spec, paths):
                yield statement.replace(
                    "input_format_csv_trim_whitespaces = 0", "input_format_csv_trim_whitespaces = 1"
                )

    changed_hooks = TrimmingHooks(None)
    changed = Mock()
    changed_hooks.load_files(changed, relation, spec, ("input.csv",))
    assert "input_format_csv_trim_whitespaces = 0" in original.execute.call_args.args[0]
    assert "input_format_csv_trim_whitespaces = 1" in changed.execute.call_args.args[0]
    assert rendered.rendered_sql_sha256(profile, hooks) != rendered.rendered_sql_sha256(profile, changed_hooks)


def test_rendered_sql_digest_ignores_the_wheel_and_follows_the_effective_render(monkeypatch):
    from benchbox import _vendor
    from benchbox.core.tpcdi.etl import render
    from benchbox.utils.dialect_utils import bundled_sqlglot_runtime_identity

    profile = profile_for("duckdb")
    assert profile is not None
    hooks = TPCDIHooks()
    first = rendered.rendered_sql_sha256(profile, hooks)
    version = "99.0.0"
    monkeypatch.setitem(_vendor._runtime_pin, "version", version)
    assert bundled_sqlglot_runtime_identity()["version"] == version
    assert rendered.rendered_sql_sha256(profile, hooks) == first

    original = render.translate_sql_query
    monkeypatch.setattr(
        render, "translate_sql_query", lambda *args, **kwargs: original(*args, **kwargs) + "\n;SELECT 1"
    )
    assert rendered.rendered_sql_sha256(profile, hooks) != first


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
