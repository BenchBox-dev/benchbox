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
