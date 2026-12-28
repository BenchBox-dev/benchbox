from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.tpcdi.ci_cells import admitted_ci_cells
from scripts.publication.check_tpcdi_digest_acceptance import DATA_PATH
from scripts.tpcdi import select_evidence_engines
from scripts.tpcdi.compare_cross_engine import compared_engines
from scripts.tpcdi.evidence_rules import changed_paths, may_select

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout.strip()


def test_the_command_reads_the_change_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    current = {tpcdi_evidence_key(*cell.key): "new" for cell in admitted_ci_cells()}
    monkeypatch.setattr(select_evidence_engines, "current_digests", lambda: current)
    catalogue = tmp_path / DATA_PATH
    catalogue.parent.mkdir(parents=True)
    accepted = {key: ["old"] for key in current}
    catalogue.write_text(json.dumps({"tpcdi_etl": {"accepted_sql_sha256": accepted}}), encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    accepted["polars:dataframe"].append("new")
    catalogue.write_text(json.dumps({"tpcdi_etl": {"accepted_sql_sha256": accepted}}), encoding="utf-8")
    git(tmp_path, "commit", "-qam", "accept")

    def selected(*arguments: str) -> list[str]:
        assert select_evidence_engines.main(["--root", str(tmp_path), *arguments]) == 0
        return json.loads(capsys.readouterr().out)

    assert selected("--base", base) == ["polars-df"]
    assert selected("--base", base, "--advisory") == []
    assert selected("--base", "") == compared_engines()
    catalogue.write_text("{not json", encoding="utf-8")
    assert select_evidence_engines.main(["--root", str(tmp_path), "--base", base]) == 1


@pytest.mark.parametrize(
    ("source", "target", "engines"),
    [
        ("benchbox/platforms/gizmosql.py", "benchbox/platforms/hardcharger.py", ["gizmosql", "hardcharger"]),
        ("benchbox/core/tpcdi/phases.py", "benchbox/core/elsewhere/phases.py", None),
        ("benchbox/core/tpcdi/phases.py", None, None),
        ("scripts/publication/check_tpcdi_digest_acceptance.py", None, None),
        ("benchbox/core/config.py", "benchbox/core/renamed.py", None),
    ],
    ids=["both-names", "shared-renamed", "shared-deleted", "digest-check-deleted", "config-renamed"],
)
def test_a_rename_or_delete_counts_every_path_it_touches(
    tmp_path: Path, source: str, target: str | None, engines: list[str] | None, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / source).parent.mkdir(parents=True)
    (tmp_path / source).write_text("module\n", encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    if target is None:
        git(tmp_path, "rm", "-q", source)
    else:
        (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
        git(tmp_path, "mv", source, target)
    git(tmp_path, "commit", "-qm", "change")
    changed = changed_paths(base, str(tmp_path))

    assert may_select(changed)
    assert select_evidence_engines.main(["--root", str(tmp_path), "--base", base, "--advisory"]) == 0
    assert json.loads(capsys.readouterr().out) == (engines or compared_engines())
