from __future__ import annotations

import hashlib
from unittest.mock import Mock

import pytest

from benchbox.core.results.corpus_rule import load_data
from benchbox.core.tpcdi import audit
from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


@pytest.mark.parametrize("platform", ["datafusion", "clickhouse-local"])
def test_audit_receipt_hashes_the_statements_sent_to_the_execution_hook(platform, tmp_path, monkeypatch):
    profile = profile_for(platform)
    assert profile is not None
    hooks = Mock(spec=TPCDIHooks)
    hooks.execute.return_value.fetchall.return_value = []
    monkeypatch.setattr(audit, "load_audit_table", lambda *_: ([], []))
    monkeypatch.setattr(audit, "execute_sql", lambda *_: hooks.execute.return_value)
    outcome = audit.run_audit(object(), tmp_path, latest_batch=3, runtime=TPCDIRuntime(profile, hooks))

    sent = [call.args[1] for call in hooks.execute.call_args_list]
    supporting = [
        statement
        for name in ("validation", "visibility_1", "visibility_2")
        for statement in load_appendix_sql(name, profile=profile).statements()
    ]
    digest = hashlib.sha256(b"".join(statement.encode("utf-8") + b"\0" for statement in [*sent, *supporting]))
    pins = load_data()["tpcdi_audit"]
    assert outcome.executed_sql_sha256 == digest.hexdigest() == pins["executed_sql_sha256_by_platform"][platform]
    assert outcome.appendix_sha256 == pins["sql_sha256"] != digest.hexdigest()
    assert outcome.modifications == profile.approved_modifications
