from __future__ import annotations

import gzip
import subprocess
import sys
from pathlib import Path

import pytest

from tests.utilities.paths import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.medium]

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs in the Linux server container")


def record(query_id: str, statement: str, message: str, *, state: str = "ERR", at: str = "01:00:00.000") -> str:
    return (
        f"AuditLogger 2026-12-26 {at} [query] |QueryId={query_id}|Timestamp=2026-12-26 {at}"
        f"|Client=10.9.8.7:5555|User=root|Db=tpcdi_reader|State={state}|ErrorCode=1105"
        f"|ErrorMessage={message}|Time(ms)=5|StmtType=SELECT|StmtId=1|Stmt={statement}\n"
    )


def capture(logs: Path) -> str:
    completed = subprocess.run(
        ["bash", "scripts/tpcdi/doris_failed_reads.sh", str(logs)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


EMPTY = "errCode = 2, detailMessage = "


@posix_only
def test_an_empty_message_read_of_any_table_is_printed_with_its_stack(tmp_path):
    (tmp_path / "fe.audit.log").write_text(
        record("aaa-1", "SELECT count(*), max(batchid) FROM dimtrade", EMPTY)
        + record("bbb-2", "SELECT 1 FROM healthy", "", state="OK"),
        encoding="utf-8",
    )
    with gzip.open(tmp_path / "fe.audit.log.20261226-1.gz", "wt", encoding="utf-8") as rotated:
        rotated.write(record("ccc-3", "SELECT sum(cash) FROM factcashbalances", EMPTY, at="00:00:00.000"))
    (tmp_path / "fe.warn.log").write_text(
        "RuntimeLogger 2026-12-26 01:00:00,000 WARN (pool|1) [StmtExecutor.execute():552] failed stmt[1, aaa-1]\n"
        "java.lang.NullPointerException: null\n\tat org.apache.doris.Planner.plan(Planner.java:12)\n",
        encoding="utf-8",
    )

    output = capture(tmp_path)

    assert "failed statements in audit: 2" in output
    assert "failed with an empty message: 2" in output
    assert "Stmt=SELECT count(*), max(batchid) FROM dimtrade" in output
    assert "Stmt=SELECT sum(cash) FROM factcashbalances" in output
    assert "[StmtExecutor.execute():552]" in output
    assert "java.lang.NullPointerException: <message omitted>" in output
    assert "at org.apache.doris.Planner.plan(Planner.java:12)" in output
    assert "healthy" not in output


@posix_only
def test_planner_error_preceding_the_query_id_is_bounded_redacted_and_thread_specific(tmp_path):
    (tmp_path / "fe.audit.log").write_text(record("aaa-1", "SELECT count(*) FROM exchanged", EMPTY), encoding="utf-8")
    warning = "RuntimeLogger 2026-12-26 01:00:00,000 WARN"
    planner = "[StmtExecutor.executeByNereids():751] Nereids plan query failed: SELECT 'private-sql'"
    frames = "\tat org.apache.doris.Other.step(Other.java:7)\n" * 80
    (tmp_path / "fe.warn.log").write_text(
        f"{warning} (mysql-nio-pool-4|263) {planner}\n"
        "java.lang.IllegalStateException: private-message\n"
        "\tat org.apache.doris.Planner.plan(Planner.java:12) private-suffix\n"
        f"{frames}{warning} (mysql-nio-pool-3|262) {planner}\n"
        "java.lang.UnrelatedException: secret\n"
        f"{warning} (mysql-nio-pool-4|263) [StmtExecutor.execute():552] failed stmt[1, aaa-1]\n"
        f"org.apache.doris.common.NereidsException: {EMPTY}\n",
        encoding="utf-8",
    )

    output = capture(tmp_path)

    assert output.index("java.lang.IllegalStateException: <message omitted>") < output.index("NereidsException")
    assert "Planner.plan(Planner.java:12)" in output
    assert output.count("Other.step") < 40
    assert "UnrelatedException" not in output
    assert "private-" not in output


@posix_only
def test_interleaved_failures_keep_both_planner_and_wrapper_stacks_separate(tmp_path):
    (tmp_path / "fe.audit.log").write_text(
        record("aaa-1", "SELECT x FROM a", EMPTY) + record("bbb-2", "SELECT x FROM b", EMPTY),
        encoding="utf-8",
    )
    prefix = "RuntimeLogger 2026-12-26 01:00:00,000 WARN"
    a = f"{prefix} (mysql-nio-pool-1|101)"
    b = f"{prefix} (mysql-nio-pool-2|102)"
    planner = "[StmtExecutor.executeByNereids():751] Nereids plan query failed:"
    wrapper = "[StmtExecutor.execute():552] failed stmt"
    (tmp_path / "fe.log").write_text(
        f"{a} {planner}\njava.lang.FirstPlannerException\n"
        f"{b} {planner}\njava.lang.SecondPlannerException\n"
        f"{a} {wrapper}[1, aaa-1]\njava.lang.FirstWrapperException\n"
        f"{b} {wrapper}[2, bbb-2]\njava.lang.SecondWrapperException\n",
        encoding="utf-8",
    )

    output = capture(tmp_path)
    for query, own, other in (("aaa-1", "First", "Second"), ("bbb-2", "Second", "First")):
        trace = output.split(f"=== {query}\n")[1].split("=== ")[0]
        assert trace.index(f"{own}PlannerException") < trace.index(f"{own}WrapperException")
        assert other not in trace


@posix_only
def test_reused_worker_does_not_attach_an_earlier_planner_error(tmp_path):
    (tmp_path / "fe.audit.log").write_text(record("bbb-2", "SELECT count(*) FROM exchanged", EMPTY), encoding="utf-8")
    header = "RuntimeLogger 2026-12-26 01:00:00,000 WARN (mysql-nio-pool-4|263)"
    (tmp_path / "fe.log").write_text(
        f"{header} [StmtExecutor.executeByNereids():751] Nereids plan query failed:\n"
        "java.lang.EarlierException\n"
        f"{header} [StmtExecutor.execute():552] failed stmt[1, aaa-1]\n"
        f"{header} [StmtExecutor.execute():552] failed stmt[2, bbb-2]\n"
        "java.lang.CurrentException\n",
        encoding="utf-8",
    )

    output = capture(tmp_path)

    assert "CurrentException" in output
    assert "EarlierException" not in output


@posix_only
def test_literals_client_details_and_long_statements_are_not_printed(tmp_path):
    statement = "SELECT * FROM t WHERE a = 'secret-value' AND b = \"other-secret\" AND c = 918273 " + "x" * 5000
    (tmp_path / "fe.audit.log").write_text(
        record("ddd-4", statement, EMPTY)
        + record("eee-5", "SELECT c1 FROM t", "errCode = 2, detailMessage = near 'message-secret' in " + "z" * 9000)
        + record("fff-6", "SELECT c1 FROM t", "errCode = 2, detailMessage = bad SELECT a FROM t WHERE b = 445566")
        + record("ggg-7", "SELECT c1 FROM t", "errCode = 2, detailMessage = password='two words' then 'paired-secret'"),
        encoding="utf-8",
    )
    (tmp_path / "fe.log").write_text(
        "RuntimeLogger 2026-12-26 01:00:00,000 WARN (pool|1) [A.b():1] failed ddd-4 select k from t where k = 778899\n"
        "SELECT ddd-4\n  665544 AS split_column,\n  unquoted_split_secret\nFROM t\n"
        "org.apache.doris.AnalysisException: errCode = 2, detailMessage = near 554433 password=hunter2\n"
        "  'unterminated-secret\n\tat org.apache.doris.A.b(A.java:1)\n" + "y" * 5000 + "\n",
        encoding="utf-8",
    )

    output = capture(tmp_path)

    for hidden in (
        "secret-value",
        "other-secret",
        "918273",
        "message-secret",
        "445566",
        "two words",
        "words",
        "paired-secret",
        "778899",
        "665544",
        "unquoted_split_secret",
        "554433",
        "unterminated-secret",
        "hunter2",
        "10.9.8.7",
    ):
        assert hidden not in output
    assert "a = ? AND b = ? AND c = ?" in output
    assert "errCode = 2" in output
    assert "org.apache.doris.AnalysisException: <message omitted>" in output
    assert "at org.apache.doris.A.b(A.java:1)" in output
    assert max(len(line) for line in output.splitlines()) < 1400


@posix_only
def test_only_the_latest_failures_and_ten_traces_are_printed(tmp_path):
    (tmp_path / "fe.audit.log").write_text(
        "".join(
            record(f"other-{n:03d}", f"SELECT {n} FROM t", "errCode = 2, detailMessage = boom", at=f"02:00:{n:02d}.000")
            for n in range(60)
        )
        + "".join(record(f"empty-{n:03d}", "SELECT 1 FROM t", EMPTY, at=f"03:00:{n:02d}.000") for n in range(25)),
        encoding="utf-8",
    )
    (tmp_path / "fe.warn.log").write_text("", encoding="utf-8")

    output = capture(tmp_path)

    assert "failed with an empty message: 25" in output
    assert "other-059" in output
    assert "other-019" not in output
    traced = [line.removeprefix("=== ") for line in output.splitlines() if line.startswith("=== ")]
    assert traced == [f"empty-{n:03d}" for n in range(24, 14, -1)]


@posix_only
def test_without_an_empty_message_the_latest_exceptions_are_shown(tmp_path):
    (tmp_path / "fe.audit.log").write_text("", encoding="utf-8")
    (tmp_path / "fe.warn.log").write_text(
        "RuntimeLogger 2026-12-26 01:00:00,000 WARN (pool|1) [A.b():1] query failed\njava.lang.IllegalStateException\n",
        encoding="utf-8",
    )

    output = capture(tmp_path)

    assert "failed statements in audit: 0" in output
    assert "java.lang.IllegalStateException" in output


@posix_only
def test_latest_exceptions_come_from_the_current_log_not_rotated_ones(tmp_path):
    header = "RuntimeLogger 2026-12-26 01:00:00,000 WARN (pool|1) [A.b():1] failed\n"
    (tmp_path / "fe.audit.log").write_text("", encoding="utf-8")
    (tmp_path / "fe.warn.log").write_text(header + "java.lang.CurrentException\n", encoding="utf-8")
    with gzip.open(tmp_path / "fe.warn.log.20261225-1.gz", "wt", encoding="utf-8") as rotated:
        rotated.write((header + "java.lang.RotatedException\n") * 200)

    assert "java.lang.CurrentException" in capture(tmp_path)
