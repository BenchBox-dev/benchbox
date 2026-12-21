from __future__ import annotations

import pytest

from benchbox.core.tpcdi.etl import rendered, staging
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import EXECUTION_SQL, admitted_platforms, profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence
from benchbox.core.tpcdi.schema import TPCDISchemaManager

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
