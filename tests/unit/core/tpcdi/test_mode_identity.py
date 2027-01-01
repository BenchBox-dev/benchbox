from __future__ import annotations

import copy
import json
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.cli.run_refusal import exit_if_run_refused
from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.platform_manifest import get_all_platform_aliases
from benchbox.core.results import corpus_rule
from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run, resolve_mode_with_registry
from benchbox.core.tpcdi import result_block, run_gate
from benchbox.core.tpcdi.platform_profile import (
    APPLY_DELTA_COMMIT,
    APPLY_SHADOW_SWAP,
    index_profiles,
    profile_for,
)
from benchbox.mcp.tools.benchmark import _run_refusal_response

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

BUNDLES = Path(__file__).resolve().parents[4] / "results-data" / "bundles" / "tpcdi"
PUBLISHED = sorted(path for path in BUNDLES.rglob("*.json") if not path.name.endswith(".manifest.json"))
SELECTORS = sorted({*get_all_platform_aliases(), "duckdb", "datafusion", "polars", "pyspark", "clickhouse-local"})


def _profile(mode: str, *, admitted: bool = True):
    base = profile_for("duckdb", "sql")
    return replace(base, platform="datafusion", execution_mode=mode, admitted=admitted)


@pytest.mark.parametrize(
    ("declared", "refused"),
    [
        (("sql",), ("dataframe",)),
        (("dataframe",), ("sql",)),
        (("sql", "dataframe"), ()),
        ((), ("sql", "dataframe")),
    ],
    ids=["sql-only", "dataframe-only", "both", "neither"],
)
def test_a_platform_is_admitted_only_in_the_modes_it_declares(monkeypatch, declared, refused):
    profiles = index_profiles(_profile(mode) for mode in declared)
    monkeypatch.setattr(run_gate, "profile_for", lambda platform, mode: profiles.get((platform, mode)))

    for mode in ("sql", "dataframe"):
        message = run_gate.platform_refusal("datafusion", mode)
        assert (message is not None) == (mode in refused)
        if message and declared:
            assert "mode only" in message
        elif message:
            assert message == run_gate.TPCDI_PLATFORM_REFUSAL


@pytest.mark.parametrize("mode", ["sql", "dataframe"])
def test_two_declarations_of_one_platform_and_mode_are_refused(mode):
    with pytest.raises(ValueError, match="registered twice"):
        index_profiles([_profile(mode), _profile(mode, admitted=False)])


def test_an_unknown_execution_mode_is_refused():
    with pytest.raises(ValueError, match="unknown execution mode"):
        _profile("data_only")


@pytest.mark.parametrize("name", SELECTORS)
def test_every_surface_resolves_the_same_platform_and_mode(monkeypatch, name):
    seen: list[tuple[str, str]] = []
    resolve = run_gate.tpcdi_selector

    def record(platform, mode=None):
        seen.append(resolve(platform, mode))
        return seen[-1]

    monkeypatch.setattr(run_gate, "tpcdi_selector", record)

    with suppress(SystemExit):
        exit_if_run_refused("tpcdi", platform=name)
    _run_refusal_response("tpcdi", name, None, None, None)
    with suppress(RunRefusedError):
        refuse_unsupported_run("tpcdi", platform=name)
    dry_run_mode = DryRunExecutor._resolve_execution_mode(SimpleNamespace(type=name, execution_mode=None))
    with suppress(RunRefusedError):
        refuse_unsupported_run("tpcdi", platform=name, mode=dry_run_mode)

    assert len(seen) == 4
    assert len(set(seen)) == 1, seen
    assert seen[0][1] == resolve_mode_with_registry(name, None)[0]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("pyspark", ("pyspark", "dataframe")),
        ("pyspark-df", ("pyspark", "dataframe")),
        ("datafusion", ("datafusion", "sql")),
        ("datafusion-df", ("datafusion", "dataframe")),
        ("polars", ("polars", "dataframe")),
    ],
)
def test_selectors_resolve_to_their_default_or_implied_mode(name, expected):
    assert run_gate.tpcdi_selector(name) == expected


def test_datafusion_admits_each_mode_under_its_own_profile():
    dataframe, sql = profile_for("datafusion", "dataframe"), profile_for("datafusion", "sql")

    assert dataframe is not None and sql is not None
    assert (dataframe.execution_mode, dataframe.strategies["apply"], dataframe.admitted) == (
        "dataframe",
        APPLY_DELTA_COMMIT,
        True,
    )
    assert (sql.execution_mode, sql.strategies["apply"], sql.admitted) == ("sql", APPLY_SHADOW_SWAP, True)
    assert run_gate.tpcdi_refusal(platform="datafusion") is None
    assert run_gate.tpcdi_refusal(platform="datafusion-df") is None


def _two_mode_rule() -> dict:
    rule = copy.deepcopy(corpus_rule.load_data())
    for section, key in (
        ("tpcdi_etl", "accepted_sql_sha256"),
        ("tpcdi_etl", "accepted_strategies"),
        ("tpcdi_audit", "accepted_audit_receipts"),
        ("tpcdi_audit", "approved_modifications"),
    ):
        table = rule[section][key]
        table["datafusion:dataframe"] = copy.deepcopy(table["datafusion:sql"])
    rule["tpcdi_etl"]["accepted_sql_sha256"]["datafusion:dataframe"] = ["1" * 64]
    rule["tpcdi_audit"]["accepted_audit_receipts"]["datafusion:dataframe"][-1]["sql_sha256"] = "2" * 64
    return rule


def _published(platform: str) -> dict:
    path = next(path for path in PUBLISHED if path.parts[-3] == platform)
    return json.loads(path.read_bytes())


def _as_dataframe(bundle: dict) -> dict:
    payload = copy.deepcopy(bundle)
    for section in (payload["config"], payload["execution"]):
        section["mode"] = "dataframe"
    payload["platform"]["config"]["execution_mode"] = "dataframe"
    block = payload["benchmark"]["tpcdi"]
    block["audit"]["engine"] = "duckdb-export"
    block["audit"]["executed_sql_sha256"] = "2" * 64
    block["etl"]["sql_sha256"] = "1" * 64
    return payload


def test_each_mode_accepts_its_own_evidence():
    rule = _two_mode_rule()
    sql = _published("datafusion")

    assert corpus_rule.tpcdi_evidence_problems(sql, rule) == ()
    assert corpus_rule.tpcdi_evidence_problems(_as_dataframe(sql), rule) == ()


@pytest.mark.parametrize("source", ["sql", "dataframe"])
@pytest.mark.parametrize(
    ("block", "field", "problem"),
    [
        ("etl", "sql_sha256", "ETL provenance digest is not accepted"),
        ("audit", "executed_sql_sha256", "executed audit SQL receipt"),
        ("audit", "engine", "audit engine role does not match"),
    ],
)
def test_digests_and_roles_from_the_other_mode_are_refused(source, block, field, problem):
    rule = _two_mode_rule()
    sql = _published("datafusion")
    bundles = {"sql": sql, "dataframe": _as_dataframe(sql)}
    target = "dataframe" if source == "sql" else "sql"
    swapped = copy.deepcopy(bundles[target])
    swapped["benchmark"]["tpcdi"][block][field] = bundles[source]["benchmark"]["tpcdi"][block][field]

    problems = corpus_rule.tpcdi_evidence_problems(swapped, rule)

    assert any(problem in item for item in problems), problems


@pytest.mark.parametrize("path", PUBLISHED, ids=lambda path: path.stem)
def test_every_published_bundle_validates_unchanged(path):
    bundle = json.loads(path.read_bytes())

    assert corpus_rule.tpcdi_execution_mode(bundle) in ("sql", "dataframe")
    assert corpus_rule.tpcdi_evidence_problems(bundle) == ()


def test_the_published_bundles_are_present():
    assert {path.parts[-3] for path in PUBLISHED} >= {"clickhouse-local", "datafusion", "duckdb", "polars-df"}


@pytest.mark.parametrize("key", [("duckdb", "sql"), ("polars", "dataframe")])
def test_the_etl_digest_changes_with_a_declared_column_type(monkeypatch, tmp_path, key):
    profile = profile_for(*key)
    before = result_block._etl_evidence(profile)["sql_sha256"]
    declared = result_block.SCHEMA_SPECS_FILE.read_text(encoding="utf-8")
    changed = tmp_path / result_block.SCHEMA_SPECS_FILE.name
    changed.write_text(declared.replace("BIGINT", "INTEGER", 1), encoding="utf-8")
    assert changed.read_text(encoding="utf-8") != declared
    monkeypatch.setattr(result_block, "SCHEMA_SPECS_FILE", changed)

    assert result_block._etl_evidence(profile)["sql_sha256"] != before
