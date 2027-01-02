from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS
from benchbox.core.results.result_digest import EMIT_RESULT_DIGEST_ENV, LEGACY_RESULT_DIGEST_VERSION
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TYPE_MATRIX_SQL = """
SELECT
    1::TINYINT AS tiny, 2::BIGINT AS big, 3::HUGEINT AS huge, 4::UHUGEINT AS uhuge,
    1.5::DECIMAL(10,2) AS dec, 2.5::DOUBLE AS dbl, 'text' AS str, TRUE AS flag,
    DATE '2024-01-02' AS day, TIME '10:11:12.5' AS tod, TIMESTAMP '2024-01-02 03:04:05.123456' AS ts,
    INTERVAL '1 month 2 days 3 seconds 4 microseconds' AS span, UUID '11111111-2222-3333-4444-555555555555' AS id,
    MAP {'k': 1} AS kv, [1, 2] AS items, {'a': 1} AS rec, 'ab'::BLOB AS raw, NULL::INTEGER AS missing,
    TIMESTAMP_NS '2024-01-01 00:00:00' AS ts_ns
"""


@pytest.fixture
def digest_env(monkeypatch):
    monkeypatch.setenv(EMIT_RESULT_DIGEST_ENV, "1")


def _adapter(mode: str | None = None) -> DuckDBAdapter:
    config = {"database_path": ":memory:"}
    if mode is not None:
        config["fetch_mode"] = mode
    return DuckDBAdapter(**config)


class TestFetchModeConfiguration:
    def test_arrow_is_the_default(self):
        assert _adapter().fetch_mode == FETCH_MODE_ARROW

    def test_config_switches_back_to_rows(self):
        assert _adapter(FETCH_MODE_ROWS).fetch_mode == FETCH_MODE_ROWS

    def test_invalid_mode_is_rejected(self):
        with pytest.raises(ValueError, match="fetch_mode must be one of"):
            _adapter("pandas")

    def test_from_config_forwards_the_switch(self):
        adapter = DuckDBAdapter.from_config(
            {"database_path": ":memory:", "benchmark": "tpch", "scale_factor": 0.01, "fetch_mode": "rows"}
        )
        assert adapter.fetch_mode == FETCH_MODE_ROWS

    def test_subclasses_without_a_parity_run_default_to_rows(self):
        class Variant(DuckDBAdapter):
            pass

        assert Variant(database_path=":memory:").fetch_mode == FETCH_MODE_ROWS


class TestDigestParity:
    @pytest.mark.parametrize("mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
    def test_result_records_the_mode_actually_used(self, mode, digest_env):
        connection = duckdb.connect()
        result = _adapter(mode).execute_query(connection, "SELECT 1 AS a", "q", validate_row_count=False)
        assert result["fetch_mode"] == mode
        assert result["rows_returned"] == 1
        assert result["first_row"] == (1,)

    def test_type_matrix_rows_are_identical(self, digest_env):
        connection = duckdb.connect()
        rows = _adapter(FETCH_MODE_ROWS).execute_query(connection, TYPE_MATRIX_SQL, "types", validate_row_count=False)
        arrow = _adapter(FETCH_MODE_ARROW).execute_query(connection, TYPE_MATRIX_SQL, "types", validate_row_count=False)
        assert arrow["fetch_mode"] == FETCH_MODE_ARROW
        assert arrow["first_row"] == rows["first_row"]
        assert arrow["result_digest"] == rows["result_digest"]

    def test_stream_zero_distinguishes_adjacent_decimal_cents_in_both_fetch_modes(self, digest_env):
        with duckdb.connect() as connection:
            digests = {
                mode: [
                    _adapter(mode).execute_query(
                        connection,
                        f"SELECT CAST('9007199254740992.{cents}' AS DECIMAL(20,2))",
                        "money",
                        stream_id=0,
                        validate_row_count=False,
                    )["result_digest"]
                    for cents in ("01", "02")
                ]
                for mode in (FETCH_MODE_ROWS, FETCH_MODE_ARROW)
            }
        assert digests[FETCH_MODE_ROWS] == digests[FETCH_MODE_ARROW]
        first, adjacent = digests[FETCH_MODE_ARROW]
        assert first != adjacent

    def test_frozen_legacy_digest_requires_explicit_emission_setting(self, monkeypatch, digest_env):
        with duckdb.connect() as connection:
            adapter = _adapter(FETCH_MODE_ARROW)
            sql = "SELECT CAST('9007199254740992.01' AS DECIMAL(20,2)), NULL, 7"
            exact = adapter.execute_query(connection, sql, "money", validate_row_count=False)["result_digest"]
            monkeypatch.setenv(EMIT_RESULT_DIGEST_ENV, LEGACY_RESULT_DIGEST_VERSION)
            legacy = adapter.execute_query(connection, sql, "money", validate_row_count=False)["result_digest"]

        assert legacy == "cf8c978f43eaa3a0a878809637258c62"
        assert exact.startswith("v2:md5:")

    def test_arrow_failure_is_reported_as_failed_query(self):
        connection = duckdb.connect()
        result = _adapter(FETCH_MODE_ARROW).execute_query(
            connection, "SELECT * FROM missing_table", "q", validate_row_count=False
        )
        assert result["status"] == "FAILED"


class TestEnvironmentSwitch:
    def test_environment_selects_the_mode_when_config_is_silent(self, monkeypatch):
        monkeypatch.setenv("BENCHBOX_FETCH_MODE", "rows")
        assert _adapter().fetch_mode == FETCH_MODE_ROWS

    def test_config_wins_over_the_environment(self, monkeypatch):
        monkeypatch.setenv("BENCHBOX_FETCH_MODE", "rows")
        assert _adapter(FETCH_MODE_ARROW).fetch_mode == FETCH_MODE_ARROW

    def test_rankings_honour_the_environment(self, monkeypatch, tmp_path):
        from datetime import datetime, timezone

        from click.testing import CliRunner

        from benchbox.cli.commands.report import report
        from benchbox.core.results.database import ResultDatabase
        from tests.unit.core.results.test_fetch_mode import _stored

        db = ResultDatabase(tmp_path / "r.db")
        now = datetime.now(timezone.utc)
        db.store_result(_stored("a", "DuckDB", "arrow", 100.0, now))
        db.store_result(_stored("b", "Snowflake", "rows", 200.0, now))
        args = ["rankings", "-b", "TPC-H", "-s", "1", "--db-path", str(tmp_path / "r.db")]
        refused = CliRunner().invoke(report, args)
        assert refused.exit_code != 0
        assert "--fetch-mode" in refused.output
        chosen = CliRunner().invoke(report, args, env={"BENCHBOX_FETCH_MODE": "arrow"})
        assert chosen.exit_code == 0
        assert "DuckDB" in chosen.output
        assert "Snowflake" not in chosen.output

    def test_rankings_fetch_mode_option_selects_the_mode(self, tmp_path):
        from datetime import datetime, timezone

        from click.testing import CliRunner

        from benchbox.cli.commands.report import rankings
        from benchbox.core.results.database import ResultDatabase
        from tests.unit.core.results.test_fetch_mode import _stored

        db = ResultDatabase(tmp_path / "r.db")
        now = datetime.now(timezone.utc)
        db.store_result(_stored("a", "DuckDB", "arrow", 100.0, now))
        db.store_result(_stored("b", "Snowflake", "rows", 200.0, now))
        args = ["-b", "TPC-H", "-s", "1", "--db-path", str(tmp_path / "r.db")]
        arrow = CliRunner().invoke(rankings, [*args, "--fetch-mode", "arrow"])
        rows = CliRunner().invoke(rankings, [*args, "--fetch-mode", "rows"])
        assert arrow.exit_code == 0 and "DuckDB" in arrow.output and "Snowflake" not in arrow.output
        assert rows.exit_code == 0 and "Snowflake" in rows.output and "DuckDB" not in rows.output
        assert "--fetch-mode" in CliRunner().invoke(rankings, ["--help"]).output

    def test_compare_help_names_fetch_mode_and_rejects_files(self, tmp_path):
        from click.testing import CliRunner

        from benchbox.cli.commands.compare import compare

        assert "--fetch-mode" in CliRunner().invoke(compare, ["--help"]).output
        result_file = tmp_path / "a.json"
        result_file.write_text("{}")
        refused = CliRunner().invoke(compare, [str(result_file), str(result_file), "--fetch-mode", "rows"])
        assert refused.exit_code != 0
        assert "platform runs" in refused.output

    def test_compare_runner_forwards_fetch_mode_to_supported_platforms(self, monkeypatch):
        from unittest.mock import MagicMock

        from benchbox.cli import database as cli_database, orchestrator as cli_orchestrator
        from benchbox.cli.commands.compare import _build_platform_runner

        manager = MagicMock()
        monkeypatch.setattr(cli_database, "DatabaseManager", lambda: manager)
        monkeypatch.setattr(cli_orchestrator, "BenchmarkOrchestrator", MagicMock)
        monkeypatch.setattr("benchbox.core.results.comparison_modes.results_mode_differences", lambda results: [])
        runner = _build_platform_runner("arrow")
        for platform in ("duckdb", "sqlite"):
            runner(
                platform=platform,
                benchmark="tpch",
                scale_factor=0.01,
                query_ids=None,
                iterations=1,
                warmup_iterations=0,
                data_dir=None,
            )
        calls = {call.args[0]: call.args[1] for call in manager.create_config.call_args_list}
        assert calls["duckdb"] == {"fetch_mode": "arrow"}
        assert calls["sqlite"] is None
