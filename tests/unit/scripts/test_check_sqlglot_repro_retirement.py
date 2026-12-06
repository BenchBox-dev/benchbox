from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.check_sqlglot_repro_retirement import (
    BASELINE,
    EXECUTORS,
    REPO_ROOT,
    _execute_questdb,
    check,
    load_baseline,
    main,
    observe_case,
)
from scripts.sync_sqlglot_runtime import check_runtime

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def questdb_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(EXECUTORS, "questdb", lambda sql: [[1]])


@pytest.fixture
def guarded_repository(tmp_path: Path) -> Path:
    runtime = tmp_path / "benchbox/_vendor"
    runtime.mkdir(parents=True)
    for path in (REPO_ROOT / "benchbox/_vendor").iterdir():
        if path.suffix in {".zip", ".json", ".txt"}:
            shutil.copyfile(path, runtime / path.name)
    baseline = json.loads((REPO_ROOT / BASELINE).read_text(encoding="utf-8"))
    for case in baseline["cases"]:
        document = tmp_path / case["workaround"]["path"]
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text("Recorded workaround decision", encoding="utf-8")
    (tmp_path / BASELINE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / BASELINE).write_text(json.dumps(baseline), encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="fixture"\ndependencies=[]\n', encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Fixture"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "commit.gpgsign", "false"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "benchbox", "pyproject.toml", "scripts"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "--quiet", "-m", "Fixture baseline"], check=True)
    return tmp_path


def change_baseline(root: Path, transform) -> None:
    path = root / BASELINE
    data = json.loads(path.read_text(encoding="utf-8"))
    transform(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_acknowledged_passes_do_not_repeat_retirement_failure(guarded_repository: Path) -> None:
    check(guarded_repository, "HEAD")
    check(guarded_repository, "HEAD")


def test_same_version_changed_source_requires_baseline_review(guarded_repository: Path) -> None:
    identity = check_runtime(guarded_repository / "benchbox/_vendor")
    identity["fork_sha"] = "0" * 40
    with pytest.raises(ValueError, match="identity"):
        load_baseline(guarded_repository, identity)


@pytest.mark.parametrize("field", ["source", "target", "entry", "expected", "workaround"])
def test_incomplete_baseline_fails_closed(guarded_repository: Path, field: str) -> None:
    change_baseline(guarded_repository, lambda data: data["cases"][0].pop(field))
    with pytest.raises((ValueError, KeyError)):
        check(guarded_repository, "HEAD")


def test_missing_case_fails_closed(guarded_repository: Path) -> None:
    change_baseline(guarded_repository, lambda data: data["cases"].pop())
    with pytest.raises(ValueError, match="every named case"):
        check(guarded_repository, "HEAD")


def test_wrong_execution_result_requires_retirement_review(guarded_repository: Path) -> None:
    def alter(data):
        case = next(case for case in data["cases"] if case["id"] == "postgres-integer-division")
        case["expected"] = {"outcome": "pass", "rows": [[1]]}

    change_baseline(guarded_repository, alter)
    with pytest.raises(ValueError, match="postgres-integer-division"):
        check(guarded_repository, "HEAD")


def test_changed_executable_result_requires_review(guarded_repository: Path) -> None:
    def alter(data):
        case = next(case for case in data["cases"] if case["id"] == "sqlite-month-interval")
        case["sql"] = "SELECT DATE '2024-02-27' + INTERVAL '1' DAY"

    change_baseline(guarded_repository, alter)
    with pytest.raises(ValueError, match="sqlite-month-interval"):
        check(guarded_repository, "HEAD")


def test_external_dependency_cannot_replace_bundled_runtime(guarded_repository: Path) -> None:
    (guarded_repository / "pyproject.toml").write_text(
        '[project]\nname="fixture"\ndependencies=["sqlglot>=30"]\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="external SQLGlot"):
        check(guarded_repository, "HEAD")


def baseline_case(case_id: str) -> dict:
    baseline = json.loads((REPO_ROOT / BASELINE).read_text(encoding="utf-8"))
    return next(case for case in baseline["cases"] if case["id"] == case_id)


def test_wrapper_output_change_fails_while_direct_transpile_passes(
    guarded_repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchbox.utils.dialect_utils as dialect_utils

    direct = baseline_case("postgres-extract-fractional-division")
    wrapped = baseline_case("wrapper-sqlite-fractional-extract")
    assert observe_case(direct) == direct["expected"]
    assert observe_case(wrapped) == wrapped["expected"]

    from benchbox._vendor import sqlglot

    monkeypatch.setattr(
        dialect_utils, "apply_rewrite", lambda name, expression, dialect, **args: sqlglot.parse_one("SELECT 0")
    )
    assert observe_case(direct) == direct["expected"]
    assert observe_case(wrapped) == {"outcome": "pass", "rows": [[0]]}
    with pytest.raises(ValueError, match="wrapper-sqlite-fractional-extract"):
        check(guarded_repository, "HEAD")


def test_wrapper_failure_reports_underlying_error_type() -> None:
    case = {**baseline_case("questdb-dialect"), "target": "not_a_dialect"}
    assert case["entry"] == "wrapper"
    assert observe_case(case) == {"outcome": "unsupported", "error_type": "UnknownSqlDialectError"}


def test_unknown_entry_fails_closed(guarded_repository: Path) -> None:
    change_baseline(guarded_repository, lambda data: data["cases"][0].update(entry="translate_ddl"))
    with pytest.raises(ValueError, match="Malformed"):
        check(guarded_repository, "HEAD")


def test_platform_requires_wrapper_entry(guarded_repository: Path) -> None:
    change_baseline(guarded_repository, lambda data: data["cases"][0].update(platform="sqlite"))
    with pytest.raises(ValueError, match="Malformed"):
        check(guarded_repository, "HEAD")


def flip_questdb(data: dict, *, drop_path: bool) -> None:
    case = next(case for case in data["cases"] if case["id"] == "questdb-dialect")
    case.update(target="postgres", platform="questdb", entry="wrapper", expected={"outcome": "pass", "rows": [[1]]})
    case["workaround"] = {"decision": "fork-covered", "reason": "Covered by the fork under QuestDB execution."}
    if not drop_path:
        case["workaround"]["path"] = "benchbox/utils/dialect_utils.py"


@pytest.mark.parametrize("drop_path", [True, False])
def test_questdb_case_flips_to_fork_covered_under_executor(guarded_repository: Path, drop_path: bool) -> None:
    change_baseline(guarded_repository, lambda data: flip_questdb(data, drop_path=drop_path))
    seen: list[str] = []

    def questdb(sql: str) -> list[list[int]]:
        seen.append(sql)
        return [[1]]

    check(guarded_repository, "HEAD", {**EXECUTORS, "questdb": questdb})
    assert seen == ["SELECT 1"]


def test_questdb_rows_must_match_executor_output(guarded_repository: Path) -> None:
    change_baseline(guarded_repository, lambda data: flip_questdb(data, drop_path=True))
    with pytest.raises(ValueError, match="questdb-dialect"):
        check(guarded_repository, "HEAD", {**EXECUTORS, "questdb": lambda sql: [[2]]})


def test_questdb_without_endpoint_fails_closed(guarded_repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BENCHBOX_QUESTDB_DSN", raising=False)
    monkeypatch.setitem(EXECUTORS, "questdb", _execute_questdb)
    with pytest.raises(RuntimeError, match="BENCHBOX_QUESTDB_DSN"):
        check(guarded_repository, "HEAD")


def test_local_opt_out_skips_only_questdb_cases_and_says_so(
    guarded_repository: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[str] = []

    def recording(sql: str) -> list[list[object]]:
        seen.append(sql)
        raise AssertionError("QuestDB must not be executed")

    monkeypatch.setitem(EXECUTORS, "questdb", recording)
    check(guarded_repository, "HEAD", skip_platforms=frozenset({"questdb"}))
    output = capsys.readouterr().out
    assert not seen
    assert "questdb-dialect: NOT RUN locally" in output
    assert "adoption CI runs this case" in output
    assert output.count("NOT RUN") == 1
    assert "sqlite-month-interval: pass" in output
    assert "duckdb-group-by-all: pass" in output


def test_main_without_opt_out_or_dsn_names_both_variables(
    guarded_repository: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("BENCHBOX_QUESTDB_DSN", raising=False)
    monkeypatch.delenv("SKIP_LOCAL_QUESTDB", raising=False)
    monkeypatch.setitem(EXECUTORS, "questdb", _execute_questdb)
    monkeypatch.setattr(
        "scripts.check_sqlglot_repro_retirement.check", lambda **kwargs: check(guarded_repository, **kwargs)
    )
    assert main(["--check", "--base-ref", "HEAD"]) == 1
    error = capsys.readouterr().err
    assert "BENCHBOX_QUESTDB_DSN" in error
    assert "SKIP_LOCAL_QUESTDB" in error


@pytest.mark.parametrize("ci_variable", ["GITHUB_ACTIONS", "CI"])
def test_opt_out_is_refused_in_ci(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ci_variable: str
) -> None:
    monkeypatch.setenv("SKIP_LOCAL_QUESTDB", "1")
    monkeypatch.setenv(ci_variable, "true")
    monkeypatch.setattr("scripts.check_sqlglot_repro_retirement.check", lambda **_: pytest.fail("ran the check"))
    assert main(["--check"]) == 1
    assert "refused in CI" in capsys.readouterr().err


def test_fork_covered_without_executor_is_rejected(guarded_repository: Path) -> None:
    change_baseline(guarded_repository, lambda data: flip_questdb(data, drop_path=True))
    executors = {name: executor for name, executor in EXECUTORS.items() if name != "questdb"}
    with pytest.raises(ValueError, match="Passing cases require"):
        check(guarded_repository, "HEAD", executors)


def test_retained_workaround_requires_existing_path(guarded_repository: Path) -> None:
    def drop_path(data):
        case = next(case for case in data["cases"] if case["id"] == "mysql-percentile-decorator")
        case["workaround"].pop("path")

    change_baseline(guarded_repository, drop_path)
    with pytest.raises(ValueError, match="Malformed"):
        check(guarded_repository, "HEAD")


def test_missing_declared_path_is_malformed_even_when_fork_covered(guarded_repository: Path) -> None:
    change_baseline(guarded_repository, lambda data: data["cases"][0]["workaround"].update(path="gone.py"))
    with pytest.raises(ValueError, match="Malformed"):
        check(guarded_repository, "HEAD")


def test_mysql_pass_without_execution_cannot_be_acknowledged(guarded_repository: Path) -> None:
    def alter(data):
        case = next(case for case in data["cases"] if case["id"] == "mysql-percentile-decorator")
        case["expected"] = {"outcome": "pass", "native_percentile": True}

    change_baseline(guarded_repository, alter)
    with pytest.raises(ValueError, match="retire the MySQL workaround manually"):
        check(guarded_repository, "HEAD")


def test_mysql_executor_bypasses_manual_guard_and_observation_is_still_compared(guarded_repository: Path) -> None:
    def alter(data):
        case = next(case for case in data["cases"] if case["id"] == "mysql-percentile-decorator")
        case["expected"] = {"outcome": "pass", "rows": [[1]]}
        case["workaround"] = {"decision": "fork-covered", "reason": "Covered under MySQL execution."}

    change_baseline(guarded_repository, alter)
    with pytest.raises(ValueError, match="mysql-percentile-decorator"):
        check(guarded_repository, "HEAD", {**EXECUTORS, "mysql": lambda sql: [[1]]})


def test_mysql_workaround_path_names_real_code() -> None:
    path = baseline_case("mysql-percentile-decorator")["workaround"]["path"]
    assert "PERCENTILE_CONT" in (REPO_ROOT / path).read_text(encoding="utf-8")


class _FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def execute(self, sql: str):
        return self

    def fetchall(self) -> list[tuple[int]]:
        return [(1,)]


def test_questdb_executor_waits_for_the_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg

    attempts: list[int] = []

    def connect(dsn: str, **options):
        attempts.append(1)
        if len(attempts) < 3:
            raise psycopg.OperationalError("connection refused")
        return _FakeConnection()

    monkeypatch.setenv("BENCHBOX_QUESTDB_DSN", "postgresql://fixture")
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr("scripts.check_sqlglot_repro_retirement.time.sleep", lambda seconds: None)
    assert _execute_questdb("SELECT 1") == [[1]]
    assert len(attempts) == 3


def test_questdb_executor_gives_up_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg

    def connect(dsn: str, **options):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setenv("BENCHBOX_QUESTDB_DSN", "postgresql://fixture")
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr("scripts.check_sqlglot_repro_retirement.time.sleep", lambda seconds: None)
    monkeypatch.setattr("scripts.check_sqlglot_repro_retirement.QUESTDB_READY_SECONDS", -1)
    with pytest.raises(RuntimeError, match="endpoint unavailable"):
        _execute_questdb("SELECT 1")


def test_baseline_refuses_a_sqlite_engine_older_than_the_minimum(
    guarded_repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.check_sqlglot_repro_retirement as retirement

    monkeypatch.setattr(retirement.sqlite3, "sqlite_version_info", (3, 45, 3))
    monkeypatch.setattr(retirement.sqlite3, "sqlite_version", "3.45.3")
    with pytest.raises(ValueError, match="SQLite 3.46"):
        check(guarded_repository, "HEAD")
