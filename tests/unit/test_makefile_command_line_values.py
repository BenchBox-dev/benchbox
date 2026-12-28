from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(os.name == "nt", reason="the make recipes run through a POSIX shell"),
]

ROOT = Path(__file__).resolve().parents[2]
PR_STATUS_VALUES = [
    ("ALL_OPEN", ()),
    ("PR_STATUS_LIMIT", ()),
    ("PR_STATUS_ALL_OPEN_LIMIT", ("ALL_OPEN=1",)),
]


def _make(*args: str, fake_bin: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GH_WAIT_", "MAKE", "PR_STATUS_"))}
    if fake_bin is not None:
        env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    return subprocess.run(["make", "-s", *args], cwd=ROOT, capture_output=True, text=True, check=False, env=env)


def _fake_commands(directory: Path, body: str = "exit 0") -> Path:
    directory.mkdir()
    for name in ("gh", "uv"):
        command = directory / name
        command.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        command.chmod(0o755)
    return directory


@pytest.mark.parametrize(
    ("target", "args", "switch", "flag"),
    [
        ("uat-docker-cleanup", (), "APPLY", "--apply"),
        ("uat-bring-up", ("PLATFORM=doris",), "DOWN", "--down"),
        ("uat-bring-up", ("PLATFORM=doris", "DOWN=1"), "REMOVE_VOLUMES", "--remove-volumes"),
        ("uat-bring-up", ("PLATFORM=doris",), "DRY_RUN", "--dry-run"),
        ("uat-prepull", ("PLATFORM=doris",), "DRY_RUN", "--dry-run"),
        ("uat-sweep", ("CONFIG=x",), "DRY_RUN", "--dry-run"),
        ("uat-execute", ("CONFIG=x",), "NO_CLEANUP", "--no-cleanup"),
    ],
)
def test_uat_switches_require_an_explicit_one(target, args, switch, flag, tmp_path, monkeypatch):
    fake_bin = _fake_commands(tmp_path / "bin", 'printf "%s\\n" "$@"')
    monkeypatch.delenv(switch, raising=False)
    for value in (None, "", "false", "0", "1"):
        variables = [] if value is None else [f"{switch}={value}"]
        result = _make(target, *args, *variables, fake_bin=fake_bin)
        assert result.returncode == 0, result.stderr
        assert (flag in result.stdout.splitlines()) == (value == "1"), (value, result.stdout)
    for invalid in ("yes", "1 false"):
        result = _make(target, *args, f"{switch}={invalid}", fake_bin=fake_bin)
        assert result.returncode != 0 and switch in result.stderr
        assert not result.stdout


def test_max_confirmation_cannot_be_inherited(tmp_path, monkeypatch):
    fake_bin = _fake_commands(tmp_path / "bin", 'printf "%s\\n" "$@"')
    monkeypatch.setenv("CONFIRM_MAX", "1")
    args = ("ENGINE=container", "MODE=max", "APPLY=1", "PREFIX=benchbox-uat-test")
    ordinary = _make("uat-docker-cleanup", *args, fake_bin=fake_bin)
    confirmed = _make("uat-docker-cleanup-confirm-max", *args, fake_bin=fake_bin)
    assert ordinary.returncode == confirmed.returncode == 0
    assert "--apply" in ordinary.stdout and "--prefix\nbenchbox-uat-test" in ordinary.stdout
    assert "--confirm-max" not in ordinary.stdout
    assert "--confirm-max" in confirmed.stdout


@pytest.mark.parametrize("name", ["ZZZ", "PR", "TITLE", "name", "MAKEFILE_LIST", "MAKEOVERRIDES"])
def test_make_syntax_in_a_variable_the_target_ignores_never_runs(name: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"

    result = _make("help", f"{name}=$(shell touch {ran})")

    assert result.returncode == 0, result.stderr
    assert not ran.exists()


@pytest.mark.parametrize("text", ["$(shell touch {ran})", "$$(touch {ran})", '"; touch {ran}; echo "'])
def test_shell_text_in_a_variable_the_target_prints_never_runs(text: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"

    result = _make("help", f"PR_FANOUT_JOBS={text.format(ran=ran)}")

    assert result.returncode == 0, result.stderr
    assert f"touch {ran}" in result.stdout
    assert not ran.exists()


@pytest.mark.parametrize(("name", "others"), PR_STATUS_VALUES)
@pytest.mark.parametrize("text", ['1" ]; touch {ran}; [ "1', "$(shell touch {ran})", "$$(touch {ran})"])
def test_a_pr_status_value_cannot_add_a_command(name: str, others: tuple[str, ...], text: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    value = text.format(ran=ran)

    planned = _make("-n", "pr-status", f"{name}={value}", *others)
    result = _make("pr-status", f"{name}={value}", *others, fake_bin=_fake_commands(tmp_path / "bin"))

    assert planned.returncode == 0, planned.stderr
    assert str(ran) not in planned.stdout
    assert result.returncode == 0, result.stderr
    assert not ran.exists()


@pytest.mark.parametrize(
    ("args", "limit"),
    [
        ((), "20"),
        (("PR_STATUS_LIMIT=5",), "5"),
        (("ALL_OPEN=1",), "1000"),
        (("ALL_OPEN=yes", "PR_STATUS_ALL_OPEN_LIMIT=7"), "7"),
    ],
)
def test_pr_status_limits_still_reach_gh(args: tuple[str, ...], limit: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    result = _make(
        "pr-status", f"ZZZ=$(shell touch {ran})", *args, fake_bin=_fake_commands(tmp_path / "bin", 'printf "[%s]" "$@"')
    )

    assert result.returncode == 0, result.stderr
    assert f"[--limit][{limit}]" in result.stdout
    assert not ran.exists()


@pytest.mark.parametrize(
    ("target", "name", "others"),
    [
        ("pr-preflight", "BASE", ()),
        ("pr-ready", "URL", ("HEAD=a",)),
        ("pr-conflict-scan", "BRANCH", ()),
        ("pr-conflict-scan", "BASE", ()),
        ("trunk-revert", "REPO", ("PR=1",)),
        ("trunk-status", "REPO", ()),
        ("pr-review-followups", "PR_REVIEW_REPO", ()),
        ("review-backoff-reset", "REASON", ("PR=1", "HEAD=a")),
        ("docs-contract-diff", "BASE_REF", ()),
        ("audit-sha-check", "FILE", ()),
        ("corpus-stage-local", "OUT", ("RESULT=a",)),
        ("release-prep", "SECTION_FILE", ("VERSION=1.0.0",)),
        ("row-count-references-regen", "WORK_DIR", ("BENCHMARK=tpch", "SCALE=1")),
        ("site-inputs", "SITE_INPUTS_OUT", ()),
        ("uat-package", "RESULTS", ("CONFIG=a", "SUBMISSIONS_DIR=b")),
        ("uat-report", "OUTPUT_TSV", ("CELLS_JSONL=a",)),
        ("uat-sweep", "CONFIG", ()),
        ("uat-gate-check", "STAGE1", ("STAGE2=b", "STAGE3=c")),
        ("release-check", "VERSION", ()),
        ("cross-surface-update-baseline", "BENCHMARK", ()),
        ("make-timings-report", "MAKE_TIMINGS_DAYS", ()),
        ("worktree-audit", "FORMAT", ()),
    ],
)
def test_a_value_is_never_pasted_into_a_recipe_line(target: str, name: str, others: tuple[str, ...]) -> None:
    result = _make("-n", target, f"{name}=pasted-value", *others)

    assert result.returncode == 0, result.stderr
    assert "pasted-value" not in result.stdout


@pytest.mark.parametrize(
    ("target", "name", "others"),
    [
        ("pr-landing-start", "BRANCH", ()),
        ("pr-landing-start", "REPO", ()),
        ("pr-landing-withdraw", "WORKTREE_ID", ("PR=1",)),
        ("pr-landing-ready", "EVIDENCE", ("PR=1", "HEAD=a")),
        ("uat-stress", "PLATFORM", ()),
        ("complexity-check", "BASE_REF", ()),
        ("uat-docker-cleanup", "PREFIX", ()),
    ],
)
@pytest.mark.parametrize(
    "text", ["\"; touch {ran}; 'x $(shell touch {ran})", '"$(shell touch {ran})', "a' \ntouch {ran}\n'"]
)
def test_a_value_shown_by_a_dry_run_is_quoted_as_one_word(
    target: str, name: str, others: tuple[str, ...], text: str, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    value = text.format(ran=ran)

    result = _make("-n", target, f"{name}={value}", *others)

    assert result.returncode == 0, result.stderr
    words = shlex.split(result.stdout.replace("\\\n", " "))
    assert value.replace("\n", " ").replace("$", "\\$") in words


@pytest.mark.parametrize(
    ("value", "received"),
    [
        ("two words", "two words"),
        ('it\'s "quoted" # kept', 'it\'s "quoted" # kept'),
        ("$$HOME/x", "$HOME/x"),
        ("$HOME ${X} $(date) $@", "$HOME ${X} $(date) $@"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_a_value_reaches_recipes_and_other_makefiles_as_data(
    value: str, received: str, nested: bool, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    recipe = "show:\n\t@printf '%s' \"$$ZZZ\"\n"
    foreign = tmp_path / "foreign.mk"
    foreign.write_text(recipe, encoding="utf-8")
    entry = tmp_path / "entry.mk"
    entry.write_text(
        f"include {ROOT}/Makefile\n{recipe}nested:\n\t@$(MAKE) -s --no-print-directory -f {foreign} show\n",
        encoding="utf-8",
    )

    result = _make("-f", str(entry), "nested" if nested else "show", f"ZZZ={value}", f"YYY=$(shell touch {ran})")

    assert result.returncode == 0, result.stderr
    assert result.stdout == received
    assert not ran.exists()


@pytest.mark.parametrize("text", ['" in *) touch {ran}; exit 0 ;; esac; : "', "`touch {ran}`"])
def test_ci_lint_never_runs_text_from_the_make_flags(text: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"

    result = _make("-n", "ci-lint", f"ZZZ={text.format(ran=ran)}")

    assert result.returncode == 0, result.stderr
    assert "skipping ci-lint" in result.stdout
    assert not ran.exists()


def test_the_landing_file_keeps_its_defaults_and_safety_under_an_older_makefile(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    older = tmp_path / "older.mk"
    older.write_text(f"PR_STATUS_LIMIT ?= 20\ninclude {ROOT}/make/pr-landing.mk\n", encoding="utf-8")
    fake_bin = _fake_commands(tmp_path / "bin", 'printf "[%s]" "$@"')

    status = _make("-f", str(older), "pr-status", f"ZZZ=$(shell touch {ran})", fake_bin=fake_bin)
    planned = _make("-n", "-f", str(older), "pr-landing-start", "BRANCH=feat/x")

    assert "[--limit][20]" in status.stdout
    assert '--branch "feat/x"' in planned.stdout
    assert not ran.exists()


@pytest.mark.parametrize("value", ["fix: keep $HOME", "a $$ b $(date) $$$HOME", "plain $$HOME"])
def test_a_sub_make_of_the_same_makefile_reads_the_exact_value(value: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    entry = tmp_path / "entry.mk"
    entry.write_text(
        f"include {ROOT}/Makefile\n"
        "inner: export RECEIVED = $(value TITLE)\n"
        "inner:\n\t@printf '%s' \"$$RECEIVED\"\n"
        f"outer:\n\t@$(MAKE) -s --no-print-directory -f {entry} inner\n",
        encoding="utf-8",
    )

    result = _make("-f", str(entry), "outer", f"TITLE={value}", f"ZZZ=$(shell touch {ran})")

    assert result.returncode == 0, result.stderr
    assert result.stdout == value
    assert not ran.exists()


def test_an_older_makefile_keeps_its_own_treatment_of_values_outside_the_landing_goals(tmp_path: Path) -> None:
    ran, landing_ran = tmp_path / "ran", tmp_path / "landing-ran"
    older = tmp_path / "older.mk"
    older.write_text(
        f'include {ROOT}/make/pr-landing.mk\nolder-check:\n\t@echo "version=$(VERSION)"\n', encoding="utf-8"
    )
    fake_bin = _fake_commands(tmp_path / "bin")

    check = _make("-f", str(older), "older-check", f"VERSION=$(touch {ran})")
    _make("-f", str(older), "pr-status", f"ZZZ=$(shell touch {landing_ran})", fake_bin=fake_bin)

    assert check.stdout == "version=\n"
    assert not ran.exists()
    assert not landing_ran.exists()


def test_a_nested_run_derives_its_own_default_output(tmp_path: Path) -> None:
    fake_bin = _fake_commands(tmp_path / "bin", 'printf "[%s]" "$@"')
    entry = tmp_path / "entry.mk"
    entry.write_text(
        f"include {ROOT}/Makefile\nouter:\n\t@env > {tmp_path}/env\n"
        f"\t@$(MAKE) -s -C {ROOT} site-inputs-candidate SITE_INPUTS_CANDIDATE=candidate5\n",
        encoding="utf-8",
    )

    result = _make("-f", str(entry), "outer", f"ZZZ=$(shell touch {tmp_path}/ran)", fake_bin=fake_bin)

    assert "[--out][site-inputs-candidate5]" in result.stdout
    assert "site-inputs-candidate6" not in (tmp_path / "env").read_text(encoding="utf-8")
    assert not (tmp_path / "ran").exists()
