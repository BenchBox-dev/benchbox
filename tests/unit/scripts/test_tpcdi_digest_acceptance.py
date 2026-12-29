from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import scripts.generate_corpus_rule_data as generator
import scripts.publication.check_tpcdi_digest_acceptance as guard
import scripts.release_flow as release_flow
from benchbox.core.publishing.admission import publish_admission
from benchbox.core.results import corpus_rule
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.result_outcome import outcome_for_result
from benchbox.core.tpcdi import result_block
from tests.fixtures.tpcdi_result import as_polars_dataframe, complete_payload, open_tpcdi_status

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

REPO_ROOT = Path(__file__).resolve().parents[3]
KEY = "polars:dataframe"
ACCEPT_FLAG = re.compile(r"--accept(?![\w-])")


def _loaded(tmp_path: Path, payload: dict):
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return load_result_file(path)[0]


def test_changed_dataframe_etl_needs_no_data_edit_and_its_runs_are_refused(tmp_path, monkeypatch):
    open_tpcdi_status(monkeypatch)
    accepted = as_polars_dataframe(complete_payload(10))
    changed_sources = tmp_path / "dataframe"
    shutil.copytree(result_block.DATAFRAME_DIR, changed_sources, ignore=shutil.ignore_patterns("__pycache__"))
    with (changed_sources / "common.py").open("a", encoding="utf-8") as handle:
        handle.write("\nCHANGED = True\n")
    monkeypatch.setattr(result_block, "DATAFRAME_DIR", changed_sources)
    digest = guard.current_digests()[KEY]

    assert generator.drift() is None
    etl = corpus_rule.load_data()["tpcdi_etl"]
    assert digest not in etl["accepted_sql_sha256"][KEY]
    assert digest in generator._shipped_etl_evidence(etl, accept=True)["accepted_sql_sha256"][KEY]

    before = _loaded(tmp_path, accepted)
    assert publish_admission(before, "community").allowed
    assert outcome_for_result(before).ranked
    accepted["benchmark"]["tpcdi"]["etl"]["sql_sha256"] = digest
    after = _loaded(tmp_path, accepted)
    assert after.validation_status.upper() == "NOT_VALIDATED"
    assert not publish_admission(after, "community").allowed
    assert not outcome_for_result(after).ranked
    assert corpus_rule.tpcdi_evidence_problems(accepted)


def test_only_a_digest_of_this_tree_can_be_added():
    before = {KEY: ["old"]}

    assert guard.review_problems(before, {KEY: ["old", "new"]}, {KEY: "new"}, set()) == []
    (problem,) = guard.review_problems(before, {KEY: ["old", "other"]}, {KEY: "new"}, set())
    assert "other" in problem and KEY in problem


def test_only_a_digest_no_published_bundle_uses_can_be_removed():
    before = {KEY: ["used", "unused"]}

    assert guard.review_problems(before, {KEY: ["used"]}, {}, {"used"}) == []
    (problem,) = guard.review_problems(before, {KEY: ["unused"]}, {}, {"used"})
    assert "used by a published bundle" in problem


def test_every_published_digest_is_found():
    published = guard.published_digests(REPO_ROOT)
    accepted = {digest for digests in guard.head_accepted(REPO_ROOT).values() for digest in digests}

    assert published and published <= accepted


def test_release_names_the_platform_and_mode_without_an_accepted_digest():
    current = {KEY: "new", "duckdb:sql": "old"}

    (problem,) = guard.release_problems({KEY: ["old"], "duckdb:sql": ["old"]}, current)

    assert "polars in dataframe mode" in problem
    assert guard.release_problems({KEY: ["new"], "duckdb:sql": ["old"]}, current) == []


@pytest.mark.parametrize("pre_tag", [False, True])
def test_only_the_pre_tag_release_check_requires_accepted_digests(pre_tag):
    commands: list[str] = []

    def record(argv, root):
        commands.append(" ".join(argv))
        return 0, ""

    release_flow.run_checks(REPO_ROOT, "0.0.0", record, skip_upstream_freshness=True, pre_tag=pre_tag)

    assert any("check_tpcdi_digest_acceptance.py --release" in command for command in commands) is pre_tag


def test_the_evidence_run_is_requested_only_when_a_digest_is_added(tmp_path, capsys):
    data = tmp_path / guard.DATA_PATH
    data.parent.mkdir(parents=True)

    def commit(digests: list[str], note: str) -> str:
        data.write_text(json.dumps({"tpcdi_etl": {"accepted_sql_sha256": {KEY: digests}}, "note": note}))
        for command in (["add", "-A"], ["commit", "-qm", note]):
            subprocess.run(["git", "-C", str(tmp_path), *command], check=True)
        return subprocess.run(
            ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True, encoding="utf-8"
        ).stdout.strip()

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, value in (("user.name", "Test"), ("user.email", "test@example.com")):
        subprocess.run(["git", "-C", str(tmp_path), "config", name, value], check=True)
    base = commit(["a", "b"], "base")

    for digests, expected in ((["a", "b"], "false"), (["a"], "false"), (["a", "c"], "true")):
        commit(digests, f"head {digests}")
        assert guard.main(["--root", str(tmp_path), "--added", base]) == 0
        assert capsys.readouterr().out.strip() == expected


def test_the_publishing_seed_run_never_accepts_a_digest():
    workflow = (REPO_ROOT / ".github" / "workflows" / "seed-corpus.yml").read_text(encoding="utf-8")
    called = set(re.findall(r"(?<![\w./-])((?:scripts|_project/scripts|results-data)/[\w/]+\.(?:py|sh))", workflow))
    actions = [REPO_ROOT / path / "action.yml" for path in re.findall(r"uses: \./(\.github/actions/[\w-]+)", workflow)]

    assert "scripts/stage_seed_corpus_bundle.py" in called
    for source in [workflow, *((REPO_ROOT / path).read_text(encoding="utf-8") for path in sorted(called))]:
        assert not ACCEPT_FLAG.search(source)
    assert not any(ACCEPT_FLAG.search(action.read_text(encoding="utf-8")) for action in actions)
