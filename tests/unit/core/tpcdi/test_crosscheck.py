from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from benchbox.core.tpcdi import crosscheck
from benchbox.utils import host_lock
from scripts import check_tpcdi_crosscheck_receipts as ci_check
from scripts.tpcdi import crosscheck as runner

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

ENGINE = "postgresql"
COMPOSE = f"docker/{ENGINE}/docker-compose.yml"
CORPUS = f"{crosscheck.CORPUS_ROOT}/frozen/area_tpcdi_etl.json"
OTHER_CORPUS = f"{crosscheck.CORPUS_ROOT}/frozen/area_tpcdi_phases.json"


@dataclass
class Tree:
    contents: dict[str, str] = field(default_factory=dict)

    def files(self, prefix: str) -> list[str]:
        return sorted(name for name in self.contents if name.rsplit("/", 1)[0] == prefix)

    def read(self, path: str) -> str | None:
        return self.contents.get(path)


PROFILE = f"{crosscheck.PROFILE_DIRECTORY}/{ENGINE}{crosscheck.PROFILE_SUFFIX}"


def tree(
    sql: str = "SELECT 1", image: str = "postgres:18@sha256:aa", receipt: dict | None = None, admitted: bool = True
) -> Tree:
    contents = {
        PROFILE: f'TPCDI_PROFILE = TPCDIPlatformProfile(platform="{ENGINE}", admitted={admitted})',
        CORPUS: json.dumps({f"tpcdi-etl:{ENGINE}:dim_date": sql, "tpcdi-etl:duckdb:dim_date": "unrelated"}),
        COMPOSE: f"services:\n  {ENGINE}:\n    image: ${{POSTGRES_IMAGE:-{image}}}\n",
    }
    if receipt is not None:
        contents[crosscheck.receipt_path(ENGINE)] = json.dumps(receipt)
    return Tree(contents)


def receipt_for(source: Tree, **overrides: object) -> dict[str, object]:
    details = dict.fromkeys(crosscheck.PROVENANCE_FIELDS, "recorded")
    receipt = crosscheck.build_receipt(ENGINE, crosscheck.engine_state(source, ENGINE), passed=True, details=details)
    receipt.update(overrides)
    return receipt


def check(head: Tree, base: Tree | None = None) -> list[str]:
    return crosscheck.check_receipts(head, base, (ENGINE,))


def test_matching_passing_receipt_passes() -> None:
    head = tree()
    head.contents[crosscheck.receipt_path(ENGINE)] = json.dumps(receipt_for(head))
    assert check(head) == []


def test_missing_receipt_fails_with_the_command_to_run() -> None:
    (failure,) = check(tree())
    assert "no receipt" in failure
    assert f"make heavy-run HEAVY_ADMIT_WAIT=60 CMD='make tpcdi-crosscheck PLATFORM={ENGINE}'" in failure


def test_receipt_for_an_older_render_is_stale() -> None:
    old = tree("SELECT 1")
    head = tree("SELECT 2", receipt=receipt_for(old))
    (failure,) = check(head)
    assert "render digest differs" in failure


def test_receipt_for_an_older_image_is_stale() -> None:
    old = tree(image="postgres:17@sha256:bb")
    head = tree(receipt=receipt_for(old))
    (failure,) = check(head)
    assert "image reference differs" in failure


def test_failing_receipt_fails() -> None:
    head = tree()
    head.contents[crosscheck.receipt_path(ENGINE)] = json.dumps(receipt_for(head, result="failed"))
    (failure,) = check(head)
    assert "'failed'" in failure


def test_image_line_with_a_trailing_comment_is_read() -> None:
    head = tree()
    head.contents[COMPOSE] = f"services:\n  {ENGINE}:\n    image: postgres:18@sha256:aa  # pinned\n"
    assert crosscheck.image_reference(head, ENGINE) == "postgres:18@sha256:aa"


def test_image_line_the_parser_cannot_read_fails_closed() -> None:
    head = tree()
    head.contents[COMPOSE] = f"services:\n  {ENGINE}:\n    image:\n      postgres:18\n"
    with pytest.raises(ValueError, match="cannot parse"):
        crosscheck.image_reference(head, ENGINE)


def test_receipt_without_run_provenance_fails() -> None:
    head = tree()
    receipt = receipt_for(head)
    del receipt["benchbox_commit"]
    head.contents[crosscheck.receipt_path(ENGINE)] = json.dumps(receipt)
    (failure,) = check(head)
    assert "benchbox_commit" in failure


def test_other_platform_entries_do_not_change_the_digest() -> None:
    first, second = tree(), tree()
    second.contents[CORPUS] = json.dumps(
        {f"tpcdi-etl:{ENGINE}:dim_date": "SELECT 1", "tpcdi-etl:duckdb:dim_date": "changed"}
    )
    assert crosscheck.render_digest(first, ENGINE) == crosscheck.render_digest(second, ENGINE)


def test_unchanged_engine_needs_no_receipt_against_the_base() -> None:
    assert check(tree(), base=tree()) == []


@pytest.mark.parametrize("changed", ["render", "image"])
def test_changed_engine_needs_a_receipt_against_the_base(changed: str) -> None:
    head = tree("SELECT 2") if changed == "render" else tree(image="postgres:19@sha256:cc")
    assert len(check(head, base=tree())) == 1


def test_newly_admitted_engine_needs_a_receipt_even_with_an_unchanged_render() -> None:
    (failure,) = check(tree(), base=tree(admitted=False))
    assert "no receipt" in failure


def test_admitted_engine_without_corpus_entries_cannot_be_keyed() -> None:
    head = tree()
    head.contents[CORPUS] = json.dumps({"tpcdi-etl:duckdb:dim_date": "unrelated"})
    (failure,) = check(head)
    assert "no golden-corpus TPC-DI entries" in failure


def test_git_revision_source_reads_the_base_tree(tmp_path: Path) -> None:
    base = tree()
    for name, text in base.contents.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    revision = crosscheck.GitRevision(tmp_path, "HEAD")
    assert crosscheck.engine_state(revision, ENGINE) == crosscheck.engine_state(base, ENGINE)


def test_ci_script_passes_when_no_container_engine_is_admitted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ci_check, "admitted_receipt_engines", lambda: ())
    assert ci_check.main([]) == 0
    assert "0 admitted container engine(s)" in capsys.readouterr().out


def test_ci_script_fails_for_an_admitted_engine_without_a_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ci_check, "admitted_receipt_engines", lambda: (ENGINE,))
    monkeypatch.setattr(
        ci_check, "check_receipts", lambda head, base, engines: crosscheck.check_receipts(tree(), None, engines)
    )
    assert ci_check.main([]) == 1
    assert f"PLATFORM={ENGINE}" in capsys.readouterr().err


def test_runner_refuses_outside_the_heavy_lock(tmp_path: Path) -> None:
    lock = tmp_path / "test.lock"
    refusal = runner.preflight(ENGINE, {}, lock)
    assert refusal is not None
    assert "make heavy-run" in refusal


def test_runner_accepts_the_lock_holder_and_rejects_a_scrubbed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "profile_for", lambda platform, mode: object())
    lock = tmp_path / "test.lock"
    with host_lock.hold(lock, phase="test"):
        owner = host_lock.holder_owner(lock)
        assert runner.preflight(ENGINE, {host_lock.OWNER_ENV: owner or ""}, lock) is None
        assert runner.preflight(ENGINE, {}, lock) is not None


@pytest.mark.parametrize(
    "extra",
    [
        ["--scale=3"],
        ["--phases", "load"],
        ["--queries", "1"],
        ["--platform-option", "host=elsewhere"],
        ["--platform-option=PORT=1"],
        ["--platform-option", "noequals"],
    ],
)
def test_extra_arguments_cannot_change_what_the_receipt_certifies(extra: list[str]) -> None:
    assert runner.extra_problem(extra) is not None


def test_extra_arguments_allow_a_plain_platform_option() -> None:
    assert runner.extra_problem(["--platform-option", "memory=4g", "--platform-option=threads=2"]) is None


def test_runner_refuses_arguments_that_change_the_fixed_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "profile_for", lambda platform, mode: object())
    monkeypatch.setattr(runner, "corpus_entries", lambda source, platform: [object()])
    lock = tmp_path / "test.lock"
    with host_lock.hold(lock, phase="test"):
        environ = {host_lock.OWNER_ENV: host_lock.holder_owner(lock) or ""}
        assert runner.preflight(ENGINE, environ, lock, ["--platform-option", "a=b"]) is None
        assert "--scale" in (runner.preflight(ENGINE, environ, lock, ["--scale=3"]) or "")
        assert "--phases" in (runner.preflight(ENGINE, environ, lock, ["--phases", "load"]) or "")


def test_runner_refuses_an_image_override_and_missing_corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "profile_for", lambda platform, mode: object())
    lock = tmp_path / "test.lock"
    with host_lock.hold(lock, phase="test"):
        environ = {host_lock.OWNER_ENV: host_lock.holder_owner(lock) or ""}
        monkeypatch.setattr(runner, "corpus_entries", lambda source, platform: [])
        assert "no golden-corpus" in (runner.preflight(ENGINE, environ, lock) or "")
        monkeypatch.setattr(runner, "corpus_entries", lambda source, platform: [object()])
        assert runner.preflight(ENGINE, {**environ, "POSTGRES_IMAGE": "other"}, lock) is not None
        assert "POSTGRES_IMAGE" in (runner.preflight(ENGINE, {**environ, "POSTGRES_IMAGE": "other"}, lock) or "")


def test_receipt_command_records_the_extra_arguments() -> None:
    assert runner.command_line(ENGINE, []) == f"make tpcdi-crosscheck PLATFORM={ENGINE}"
    assert "--platform-option a=b" in runner.command_line(ENGINE, ["--platform-option", "a=b"])


def test_runner_refuses_an_engine_that_is_not_a_container_engine(tmp_path: Path) -> None:
    lock = tmp_path / "test.lock"
    with host_lock.hold(lock, phase="test"):
        environ = {host_lock.OWNER_ENV: host_lock.holder_owner(lock) or ""}
        assert "not a container engine" in (runner.preflight("duckdb", environ, lock) or "")
