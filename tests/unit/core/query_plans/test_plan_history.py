from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from benchbox.cli.commands.plan_history import plan_history
from benchbox.core.query_plans.history import (
    PlanHistory,
    PlanHistoryEntry,
    _parse_history_timestamp,
)
from benchbox.core.query_plans.parsers.spark import SparkQueryPlanParser
from benchbox.core.results.query_plan_models import (
    FINGERPRINT_VERSION,
    LEGACY_FINGERPRINT_VERSION,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _qr(query_id: str, execution_time_ms: float = 100.0, query_plan: QueryPlanDAG | None = None) -> dict:
    return {"query_id": query_id, "execution_time_ms": execution_time_ms, "query_plan": query_plan}


def _create_plan_with_fingerprint(query_id: str, fingerprint: str) -> QueryPlanDAG:
    root = LogicalOperator(
        operator_id="1",
        operator_type=LogicalOperatorType.SCAN,
        table_name="test",
        children=[],
    )
    return QueryPlanDAG(
        query_id=query_id,
        platform="test",
        logical_root=root,
        plan_fingerprint=fingerprint,
        raw_explain_output="test",
    )


_STORED_PLATFORMS = [
    ("DuckDB", "sql"),
    ("ClickHouse Local", "sql"),
    ("ClickHouse Server", "sql"),
    ("ClickHouse Cloud", "sql"),
    ("ClickHouse (Local)", None),
    ("pg_duckdb", "sql"),
    ("Polars", "dataframe"),
    ("DataFusion", "sql"),
    ("DataFusion", "dataframe"),
    ("LakeSail", "sql"),
    ("LakeSail", "dataframe"),
    ("PySpark SQL", None),
    ("PySpark", None),
    ("Firebolt (Core)", None),
    ("Firebolt (Cloud)", None),
    ("Fabric Warehouse", "sql"),
    ("AWSGlueAdapter", "sql"),
]


def test_platform_filter_selects_one_platform_in_every_history_method(tmp_path: Path) -> None:
    for index, (name, mode) in enumerate(_STORED_PLATFORMS):
        for run in range(3):
            stored = {
                "run_id": f"run-{index:02d}-{run}",
                "timestamp": f"2026-01-01T00:00:{run:02d}+00:00",
                "platform": name,
                "plan_fingerprints": {
                    "q1": {"fingerprint": f"{index}-{run}", "execution_time_ms": 1.0, "fingerprint_version": 4}
                },
            }
            if mode:
                stored["execution_mode"] = mode
            (tmp_path / f"{stored['run_id']}.json").write_text(json.dumps(stored), encoding="utf-8")
    history = PlanHistory(tmp_path)
    cases = {
        "duckdb": {0},
        "DuckDB": {0},
        "DUCKDB": {0},
        "clickhouse-local": {1, 4},
        "clickhouse": {1, 4},
        "clickhouse:server": {2},
        "ClickHouse Cloud": {3},
        "pg-duckdb": {5},
        "polars-df": {6},
        "Polars": {6},
        "datafusion": {7},
        "datafusion-df": {8},
        "lakesail": {9},
        "lakesail-df": {10},
        "pyspark-sql": {11},
        "pyspark-df": {12},
        "firebolt": {13},
        "firebolt:cloud": {14},
        "fabric_dw": {15},
        "glue": {16},
    }

    for selector, expected in cases.items():
        entries = history.query_plan_history("q1", platform=selector)
        assert {int(e.run_id.split("-")[1]) for e in entries} == expected, selector
        assert len(history.get_plan_version_history("q1", platform=selector)) == 3 * len(expected), selector
        assert history.count_unique_plans("q1", platform=selector) == 3 * len(expected), selector
        assert history.detect_plan_flapping("q1", platform=selector), selector

    for entry in history.query_plan_history("q1"):
        selected = history.query_plan_history("q1", platform=entry.platform_id)
        assert entry.run_id in {e.run_id for e in selected}, entry.platform_id


def test_add_run_records_deployment_and_old_files_show_the_limit(tmp_path: Path) -> None:
    history = PlanHistory(tmp_path)
    for run_id, selected in (("a", "self-hosted"), ("b", "motherduck"), ("c", None)):
        history.add_run(
            make_benchmark_results(
                execution_id=run_id,
                platform="pg_duckdb",
                platform_info={"execution_mode": "sql"},
                platform_deployment={"selected": selected} if selected else None,
                query_results=[_qr("q1", query_plan=_create_plan_with_fingerprint("q1", run_id * 64))],
            )
        )
    runner = CliRunner()
    args = ["--query-id", "q1", "--history-dir", str(tmp_path), "--platform"]

    for selector, expected in (("pg-duckdb", {"a", "c"}), ("pg-duckdb:motherduck", {"b"})):
        assert {e.run_id for e in history.query_plan_history("q1", platform=selector)} == expected, selector
    assert "1 run(s) do not record the deployment" in runner.invoke(plan_history, [*args, "pg-duckdb"]).output
    assert "do not record" not in runner.invoke(plan_history, [*args, "pg-duckdb:motherduck"]).output


def test_cli_platform_filter_accepts_id_and_lists_platforms_when_nothing_matches(tmp_path: Path) -> None:
    history = PlanHistory(tmp_path)
    for run_id, platform, mode in (("a", "DuckDB", "sql"), ("b", "DataFusion", "dataframe")):
        results = make_benchmark_results(
            execution_id=run_id,
            platform=platform,
            platform_info={"execution_mode": mode},
            query_results=[_qr("q1", query_plan=_create_plan_with_fingerprint("q1", run_id * 64))],
        )
        history.add_run(results)
    runner = CliRunner()
    args = ["--query-id", "q1", "--history-dir", str(tmp_path), "--platform"]

    for selector in ("duckdb", "DuckDB", "DUCKDB", "datafusion-df"):
        result = runner.invoke(plan_history, [*args, selector])
        assert result.exit_code == 0, result.output
        assert "Total runs: 1" in result.output

    result = runner.invoke(plan_history, [*args, "datafusion"])
    assert result.exit_code == 1
    assert "Platforms with history for this query: datafusion-df, duckdb" in result.output


class TestParseHistoryTimestamp:
    def test_z_suffix_parses_as_utc(self) -> None:
        parsed = _parse_history_timestamp("2024-03-10T02:30:00Z")

        assert parsed == datetime(2024, 3, 10, 2, 30, 0, tzinfo=timezone.utc)
        assert parsed != datetime.min.replace(tzinfo=timezone.utc)

    def test_z_suffix_sorts_correctly_against_offset_timestamps(self) -> None:
        z_time = _parse_history_timestamp("2024-03-10T02:30:00Z")
        earlier_offset_time = _parse_history_timestamp("2024-03-10T01:00:00+00:00")
        later_offset_time = _parse_history_timestamp("2024-03-10T05:00:00+00:00")

        assert earlier_offset_time < z_time < later_offset_time

    def test_malformed_timestamp_still_sorts_first(self) -> None:
        assert _parse_history_timestamp("not-a-timestamp") == datetime.min.replace(tzinfo=timezone.utc)

    def test_z_suffix_is_stripped_before_fromisoformat_regardless_of_python_version(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import benchbox.core.query_plans.history as history_module

        seen: list[str] = []
        real_fromisoformat = datetime.fromisoformat

        class _RecordingDatetime:
            @staticmethod
            def fromisoformat(value: str) -> datetime:
                seen.append(value)
                return real_fromisoformat(value)

        monkeypatch.setattr(history_module, "datetime", _RecordingDatetime)

        history_module._parse_history_timestamp("2024-03-10T02:30:00Z")

        assert seen == ["2024-03-10T02:30:00+00:00"]


class TestPlanHistoryEntry:
    def test_to_dict(self) -> None:

        entry = PlanHistoryEntry(
            run_id="run1",
            timestamp="2024-01-01T00:00:00Z",
            fingerprint="a" * 64,
            estimated_cost=100.0,
            execution_time_ms=50.0,
            platform="duckdb",
        )

        result = entry.to_dict()

        assert result["run_id"] == "run1"
        assert result["fingerprint"] == "a" * 64
        assert result["execution_time_ms"] == 50.0

    def test_from_dict(self) -> None:

        data = {
            "run_id": "run1",
            "timestamp": "2024-01-01T00:00:00Z",
            "fingerprint": "a" * 64,
            "estimated_cost": 100.0,
            "execution_time_ms": 50.0,
            "platform": "duckdb",
        }

        entry = PlanHistoryEntry.from_dict(data)

        assert entry.run_id == "run1"
        assert entry.fingerprint == "a" * 64


class TestPlanHistory:
    def test_add_run(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            plan = _create_plan_with_fingerprint("q1", "a" * 64)
            results = make_benchmark_results(
                execution_id="run1",
                query_results=[_qr("q1", 100.0, plan)],
            )

            history.add_run(results)

            assert (Path(tmpdir) / "run1.json").exists()

            with open(Path(tmpdir) / "run1.json", encoding="utf-8") as f:
                data = json.load(f)
            assert data["run_id"] == "run1"
            assert "q1" in data["plan_fingerprints"]
            assert data["plan_fingerprints"]["q1"]["fingerprint"] == "a" * 64

    @pytest.mark.parametrize("platform", ["Azure Synapse", "synapse", "azure_synapse", "azure-synapse"])
    def test_saved_synapse_summaries_do_not_participate_in_history(self, tmp_path, platform):
        entry = {
            "platform": platform,
            "timestamp": "2024-03-10T02:30:00Z",
            "run_id": "saved",
            "plan_fingerprints": {"q1": {"fingerprint": "a" * 64}},
        }
        saved = tmp_path / "saved.json"
        raw = json.dumps(entry)
        saved.write_text(raw, encoding="utf-8")
        history = PlanHistory(tmp_path)
        assert history.get_all_query_ids() == set()
        assert history.query_plan_history("q1", platform=platform) == []
        assert history.count_unique_plans("q1") == 0
        assert history.get_plan_version_history("q1") == []
        assert not history.detect_plan_flapping("q1")
        assert saved.read_text(encoding="utf-8") == raw

    def test_truncated_filters_do_not_create_a_false_stable_history(self, tmp_path, caplog):
        parser = SparkQueryPlanParser()
        history = PlanHistory(tmp_path)
        for run, predicate in enumerate(("k#1 > 1...", "k#1 < 9...")):
            partial = parser.parse_explain_output("q1", f"PhotonScan parquet db.t[k#1] DataFilters: [{predicate}]")
            complete = parser.parse_explain_output("q2", "PhotonScan parquet db.t[k#1] DataFilters: [k#1 > 1]")
            shortened = parser.parse_explain_output("q3", "Project [k#1, ... 3 more fields]")
            history.add_run(
                make_benchmark_results(
                    execution_id=f"run{run}",
                    query_results=[
                        _qr("q1", query_plan=partial),
                        _qr("q2", query_plan=complete),
                        _qr("q3", query_plan=shortened),
                    ],
                )
            )
        saved = PlanHistory(tmp_path)
        assert saved.get_all_query_ids() == {"q2"}
        assert "truncated scan filters" in caplog.text
        assert "truncated a field list" in caplog.text
        assert len(saved.query_plan_history("q2")) == 2
        assert saved.count_unique_plans("q2") == 1

    def test_add_run_without_execution_id_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            plan = _create_plan_with_fingerprint("q1", "a" * 64)
            results = make_benchmark_results(
                execution_id="",
                query_results=[_qr("q1", 100.0, plan)],
            )

            history.add_run(results)

            assert history.get_run_count() == 0

    def test_query_plan_history(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            for i in range(3):
                plan = _create_plan_with_fingerprint("q1", "a" * 64)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0 + i * 10, plan)],
                )
                history.add_run(results)

            entries = history.query_plan_history("q1")

            assert len(entries) == 3
            assert entries[0].run_id == "run0"
            assert entries[2].run_id == "run2"

    def test_query_plan_history_sorts_mixed_offset_timestamps_chronologically(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            stored_timestamps = (
                ("run-a", "2024-03-10T02:30:00+00:00"),
                ("run-b", "2024-03-10T06:30:00+08:00"),
            )
            for exec_id, iso_timestamp in stored_timestamps:
                plan = _create_plan_with_fingerprint("q1", "a" * 64)
                history.add_run(
                    make_benchmark_results(
                        execution_id=exec_id,
                        query_results=[_qr("q1", 100.0, plan)],
                    )
                )
                entry_file = Path(tmpdir) / f"{exec_id}.json"
                with open(entry_file, encoding="utf-8") as f:
                    data = json.load(f)
                data["timestamp"] = iso_timestamp
                with open(entry_file, "w", encoding="utf-8") as f:
                    json.dump(data, f)
            history._cache.clear()

            entries = history.query_plan_history("q1")

            assert [e.run_id for e in entries] == ["run-b", "run-a"]

    def test_query_plan_history_empty(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))
            entries = history.query_plan_history("nonexistent")
            assert entries == []

    def test_detect_plan_flapping_no_flapping(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            for i in range(5):
                plan = _create_plan_with_fingerprint("q1", "a" * 64)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.detect_plan_flapping("q1") is False

    def test_detect_plan_flapping_single_change(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            fingerprints = ["a" * 64, "a" * 64, "b" * 64, "b" * 64, "b" * 64]
            for i, fp in enumerate(fingerprints):
                plan = _create_plan_with_fingerprint("q1", fp)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.detect_plan_flapping("q1") is False

    def test_detect_plan_flapping_detected(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            fingerprints = ["a" * 64, "b" * 64, "a" * 64, "b" * 64, "a" * 64]
            for i, fp in enumerate(fingerprints):
                plan = _create_plan_with_fingerprint("q1", fp)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.detect_plan_flapping("q1") is True

    def test_detect_plan_flapping_ignores_fingerprint_version_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            specs = [("v1-a" * 16, 1), ("v2-a" * 16, 2), ("v1-a" * 16, 1), ("v2-a" * 16, 2), ("v1-a" * 16, 1)]
            for i, (fp, version) in enumerate(specs):
                plan = _create_plan_with_fingerprint("q1", fp)
                plan.fingerprint_version = version
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.detect_plan_flapping("q1") is False

    def test_detect_plan_flapping_few_runs(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            for i in range(2):
                fp = "a" * 64 if i == 0 else "b" * 64
                plan = _create_plan_with_fingerprint("q1", fp)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.detect_plan_flapping("q1") is False

    def test_detect_plan_flapping_ignores_cross_platform_alternation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            for i in range(5):
                platform = "duckdb" if i % 2 == 0 else "postgres"
                fingerprint = "a" * 64 if platform == "duckdb" else "b" * 64
                plan = _create_plan_with_fingerprint("q1", fingerprint)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    platform=platform,
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.detect_plan_flapping("q1") is False

    def test_detect_plan_flapping_detects_real_flap_within_one_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            duckdb_fingerprints = ["a" * 64, "c" * 64, "a" * 64, "c" * 64, "a" * 64]
            for i, fp in enumerate(duckdb_fingerprints):
                plan = _create_plan_with_fingerprint("q1", fp)
                history.add_run(
                    make_benchmark_results(
                        execution_id=f"duckdb-run{i}",
                        timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                        platform="duckdb",
                        query_results=[_qr("q1", 100.0, plan)],
                    )
                )
            for i in range(5):
                plan = _create_plan_with_fingerprint("q1", "b" * 64)
                history.add_run(
                    make_benchmark_results(
                        execution_id=f"postgres-run{i}",
                        timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                        platform="postgres",
                        query_results=[_qr("q1", 100.0, plan)],
                    )
                )

            assert history.detect_plan_flapping("q1") is True

    def test_get_plan_version_history(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            fingerprints = ["a" * 64, "a" * 64, "b" * 64, "c" * 64, "c" * 64]
            for i, fp in enumerate(fingerprints):
                plan = _create_plan_with_fingerprint("q1", fp)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            versions = history.get_plan_version_history("q1")

            assert len(versions) == 5
            assert versions[0] == ("a" * 64, 1)
            assert versions[1] == ("a" * 64, 1)
            assert versions[2] == ("b" * 64, 2)
            assert versions[3] == ("c" * 64, 3)
            assert versions[4] == ("c" * 64, 3)

    def test_get_plan_version_history_ignores_fingerprint_version_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            specs = [
                ("a" * 64, 1),
                ("a2" * 32, 2),
                ("a2" * 32, 2),
                ("b" * 64, 2),
            ]
            for i, (fp, version) in enumerate(specs):
                plan = _create_plan_with_fingerprint("q1", fp)
                plan.fingerprint_version = version
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            versions = history.get_plan_version_history("q1")

            assert len(versions) == 4
            assert versions[0] == ("a" * 64, 1)
            assert versions[1] == ("a2" * 32, 1)
            assert versions[2] == ("a2" * 32, 1)
            assert versions[3] == ("b" * 64, 2)

    def test_get_all_query_ids(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            plan1 = _create_plan_with_fingerprint("q1", "a" * 64)
            plan2 = _create_plan_with_fingerprint("q2", "b" * 64)
            results = make_benchmark_results(
                execution_id="run1",
                query_results=[
                    _qr("q1", 100.0, plan1),
                    _qr("q2", 200.0, plan2),
                ],
            )
            history.add_run(results)

            query_ids = history.get_all_query_ids()

            assert query_ids == {"q1", "q2"}

    def test_get_run_count(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            assert history.get_run_count() == 0

            for i in range(3):
                plan = _create_plan_with_fingerprint("q1", "a" * 64)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    query_results=[_qr("q1", 100.0, plan)],
                )
                history.add_run(results)

            assert history.get_run_count() == 3

    def test_clear(self) -> None:

        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))

            plan = _create_plan_with_fingerprint("q1", "a" * 64)
            results = make_benchmark_results(
                execution_id="run1",
                query_results=[_qr("q1", 100.0, plan)],
            )
            history.add_run(results)

            assert history.get_run_count() == 1

            history.clear()

            assert history.get_run_count() == 0


class TestAddRunEndToEndViaCLI:
    def test_real_benchmark_results_recorded_and_shown_by_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history_dir = Path(tmpdir)
            history = PlanHistory(history_dir)

            for i, fp in enumerate(["a" * 64, "a" * 64, "b" * 64]):
                plan = _create_plan_with_fingerprint("1", fp)
                results = make_benchmark_results(
                    execution_id=f"run{i}",
                    timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                    platform="duckdb",
                    query_results=[_qr("1", 100.0 + i, plan)],
                )
                history.add_run(results)

            result = CliRunner().invoke(
                plan_history,
                ["--query-id", "1", "--history-dir", str(history_dir)],
            )

            assert result.exit_code == 0, result.output
            assert "Plan History for 1" in result.output
            assert "run0" in result.output
            assert "run2" in result.output
            assert "Unique plans: 2" in result.output


def _write_legacy_history_file(
    tmpdir: str | Path,
    exec_id: str,
    timestamp: str,
    query_id: str,
    fingerprint: str,
    platform: str = "duckdb",
) -> None:
    payload = {
        "run_id": exec_id,
        "timestamp": timestamp,
        "platform": platform,
        "plan_fingerprints": {
            query_id: {
                "fingerprint": fingerprint,
                "estimated_cost": 100.0,
                "execution_time_ms": 50.0,
            }
        },
    }
    with open(Path(tmpdir) / f"{exec_id}.json", "w", encoding="utf-8") as f:
        json.dump(payload, f)


class TestFingerprintVersionLegacy:
    def test_from_dict_legacy_defaults_to_v1_and_round_trips(self) -> None:
        entry = PlanHistoryEntry.from_dict(
            {
                "run_id": "run1",
                "timestamp": "2024-01-01T00:00:00+00:00",
                "fingerprint": "a" * 64,
                "estimated_cost": 100.0,
                "execution_time_ms": 50.0,
                "platform": "duckdb",
            }
        )

        assert entry.fingerprint_version == LEGACY_FINGERPRINT_VERSION
        assert entry.to_dict()["fingerprint_version"] == LEGACY_FINGERPRINT_VERSION
        assert PlanHistoryEntry.from_dict(entry.to_dict()).fingerprint_version == LEGACY_FINGERPRINT_VERSION

    def test_legacy_history_file_loads_as_v1_without_drops(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            _write_legacy_history_file(tmpdir, "run0", "2024-01-01T00:00:00+00:00", "q1", "a" * 64)
            _write_legacy_history_file(tmpdir, "run1", "2024-01-02T00:00:00+00:00", "q1", "b" * 64)

            entries = PlanHistory(Path(tmpdir)).query_plan_history("q1")

            assert [e.run_id for e in entries] == ["run0", "run1"]
            assert all(e.fingerprint_version == LEGACY_FINGERPRINT_VERSION for e in entries)

    def test_legacy_v1_then_v2_boundary_is_neither_flap_nor_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))
            _write_legacy_history_file(tmpdir, "run0", "2024-01-01T00:00:00+00:00", "q1", "a" * 64)

            plan = _create_plan_with_fingerprint("q1", "c" * 64)
            assert plan.fingerprint_version == FINGERPRINT_VERSION != LEGACY_FINGERPRINT_VERSION
            for i, exec_id in enumerate(("run1", "run2")):
                history.add_run(
                    make_benchmark_results(
                        execution_id=exec_id,
                        timestamp=datetime(2024, 1, i + 2, tzinfo=timezone.utc),
                        platform="duckdb",
                        query_results=[_qr("q1", 100.0, plan)],
                    )
                )
            _write_legacy_history_file(tmpdir, "run3", "2024-01-04T00:00:00+00:00", "q1", "a" * 64)

            entries = history.query_plan_history("q1")
            assert [e.fingerprint_version for e in entries] == [
                LEGACY_FINGERPRINT_VERSION,
                plan.fingerprint_version,
                plan.fingerprint_version,
                LEGACY_FINGERPRINT_VERSION,
            ]
            assert history.detect_plan_flapping("q1") is False
            assert history.get_plan_version_history("q1") == [
                ("a" * 64, 1),
                ("c" * 64, 1),
                ("c" * 64, 1),
                ("a" * 64, 1),
            ]

    def test_genuine_flap_within_v2_after_boundary_still_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))
            _write_legacy_history_file(tmpdir, "run0", "2024-01-01T00:00:00+00:00", "q1", "a" * 64)

            for i, fp in enumerate(["x" * 64, "y" * 64, "x" * 64, "y" * 64, "x" * 64]):
                plan = _create_plan_with_fingerprint("q1", fp)
                history.add_run(
                    make_benchmark_results(
                        execution_id=f"run{i + 1}",
                        timestamp=datetime(2024, 1, i + 2, tzinfo=timezone.utc),
                        platform="duckdb",
                        query_results=[_qr("q1", 100.0, plan)],
                    )
                )

            assert history.detect_plan_flapping("q1") is True
            versions = history.get_plan_version_history("q1")
            assert [v for _, v in versions] == [1, 1, 2, 3, 4, 5]


class TestPlatformPartitionAndVersionAwareMetrics:
    def _add(self, history: PlanHistory, exec_id: str, platform: str, fp: str) -> None:
        plan = _create_plan_with_fingerprint("q1", fp)
        history.add_run(
            make_benchmark_results(
                execution_id=exec_id,
                timestamp=datetime(2024, 1, int(exec_id[-1]) + 1, tzinfo=timezone.utc),
                platform=platform,
                query_results=[_qr("q1", 100.0, plan)],
            )
        )

    def test_version_history_platform_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history = PlanHistory(Path(tmpdir))
            self._add(history, "run0", "duckdb", "a" * 64)
            self._add(history, "run1", "postgres", "b" * 64)
            self._add(history, "run2", "duckdb", "a" * 64)

            assert [v for _, v in history.get_plan_version_history("q1")] == [1, 2, 3]
            duck = history.get_plan_version_history("q1", platform="duckdb")
            assert duck == [("a" * 64, 1), ("a" * 64, 1)]
            pg = history.get_plan_version_history("q1", platform="postgres")
            assert pg == [("b" * 64, 1)]

    def test_mixed_platform_lineage_warns_without_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history_dir = Path(tmpdir)
            history = PlanHistory(history_dir)
            plan = _create_plan_with_fingerprint("q1", "a" * 64)
            history.add_run(
                make_benchmark_results(
                    execution_id="run0",
                    timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
                    platform="duckdb",
                    query_results=[_qr("q1", 100.0, plan)],
                )
            )
            history.add_run(
                make_benchmark_results(
                    execution_id="run1",
                    timestamp=datetime(2024, 1, 2, tzinfo=timezone.utc),
                    platform="postgres",
                    query_results=[_qr("q1", 100.0, plan)],
                )
            )
            mixed = CliRunner().invoke(plan_history, ["--query-id", "q1", "--history-dir", str(history_dir)])
            assert mixed.exit_code == 0, mixed.output
            assert "--platform" in mixed.output
            filtered = CliRunner().invoke(
                plan_history, ["--query-id", "q1", "--history-dir", str(history_dir), "--platform", "duckdb"]
            )
            assert filtered.exit_code == 0, filtered.output
            assert "--platform" not in filtered.output

    def test_cli_version_aware_summary_ignores_encoding_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history_dir = Path(tmpdir)
            history = PlanHistory(history_dir)
            plan_v1 = _create_plan_with_fingerprint("1", "a" * 64)
            plan_v1.fingerprint_version = LEGACY_FINGERPRINT_VERSION
            plan_v2 = _create_plan_with_fingerprint("1", "a2" * 32)
            plan_v2.fingerprint_version = FINGERPRINT_VERSION
            for i, plan in enumerate((plan_v1, plan_v2, plan_v2)):
                history.add_run(
                    make_benchmark_results(
                        execution_id=f"run{i}",
                        timestamp=datetime(2024, 1, i + 1, tzinfo=timezone.utc),
                        platform="duckdb",
                        query_results=[_qr("1", 100.0, plan)],
                    )
                )
            result = CliRunner().invoke(plan_history, ["--query-id", "1", "--history-dir", str(history_dir)])
            assert result.exit_code == 0, result.output
            assert "Unique plans: 1" in result.output
            assert "Plan changes: 0" in result.output

    def test_flap_back_counts_two_unique_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            history_dir = Path(tmpdir)
            history = PlanHistory(history_dir)
            for i, fp in enumerate(("a" * 64, "b" * 64, "a" * 64)):
                self._add(history, f"run{i}", "duckdb", fp)
            assert [v for _, v in history.get_plan_version_history("q1")] == [1, 2, 3]
            assert history.count_unique_plans("q1") == 2
            result = CliRunner().invoke(plan_history, ["--query-id", "q1", "--history-dir", str(history_dir)])
            assert result.exit_code == 0, result.output
            assert "Unique plans: 2" in result.output
            assert "Plan changes: 2" in result.output
