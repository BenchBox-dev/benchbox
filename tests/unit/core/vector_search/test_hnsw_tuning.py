from __future__ import annotations

import os
from contextlib import contextmanager
from unittest.mock import patch

import duckdb
import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.tuning.interface import PlatformOptimizationConfiguration, UnifiedTuningConfiguration
from benchbox.core.tuning.reconciliation import applied_tuning_counts
from benchbox.core.vector_search import VectorSearchBenchmark, ann, pgvector
from benchbox.core.vector_search.ann import HnswTuning
from benchbox.platforms.base.tuning_trust import read_back_applied_ledger
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

DUCKDB_INDEX = (
    "CREATE INDEX benchbox_vector_hnsw ON temp.main.benchbox_vector_ann USING HNSW (embedding) WITH (metric = 'cosine')"
)
PGVECTOR_INDEX = (
    "CREATE INDEX benchbox_vector_hnsw ON pg_temp.benchbox_vector_ann USING hnsw (embedding vector_cosine_ops)"
)
SETTINGS = {"ef_construction": 200, "ef_search": 512, "m": 32}


def _config(settings) -> UnifiedTuningConfiguration:
    return UnifiedTuningConfiguration(platform_optimizations=PlatformOptimizationConfiguration(hnsw_settings=settings))


@pytest.mark.parametrize(
    "settings",
    [
        {"ef_searches": 10},
        {"M": 16},
        {"ef_search": 0},
        {"ef_search": -1},
        {"ef_search": 10.0},
        {"ef_search": "10"},
        {"ef_search": True},
        {"ef_search": None},
        [("ef_search", 10)],
    ],
)
def test_unknown_names_and_non_positive_integers_are_refused_when_the_file_loads(settings):
    with pytest.raises(ValueError, match="hnsw_settings"):
        UnifiedTuningConfiguration.from_dict({"platform_optimizations": {"hnsw_settings": settings}})


@pytest.mark.parametrize(
    ("platform", "settings", "problem"),
    [
        ("duckdb", SETTINGS, None),
        ("postgresql", SETTINGS, None),
        ("duckdb", {"ef_search": 1}, None),
        ("postgresql", {"ef_search": 9}, "range 10 to 1000; Q5 needs 10 neighbors"),
        ("postgresql", {"ef_search": 10}, None),
        ("duckdb", {"ef_search": 10_000}, None),
        ("duckdb", {"ef_search": 10_001}, "ef_search=10001"),
        ("duckdb", {"m": 1}, "m=1"),
        ("duckdb", {"m": 101}, "m=101"),
        ("postgresql", {"ef_search": 1000}, None),
        ("postgresql", {"ef_search": 1001}, "ef_search=1001"),
        ("postgresql", {"ef_construction": 3}, "ef_construction=3"),
        ("postgresql", {"m": 33}, "ef_construction=64 must be at least twice m=33"),
        ("postgresql", {"ef_construction": 20}, "ef_construction=20 must be at least twice m=16"),
        ("clickhouse-local", SETTINGS, "cannot be applied on platform 'clickhouse-local'"),
        ("ducklake", SETTINGS, "cannot be applied on platform 'ducklake'"),
        ("timescaledb", SETTINGS, "cannot be applied on platform 'timescaledb'"),
        ("polars-df", SETTINGS, "cannot be applied on platform 'polars-df'"),
    ],
)
def test_settings_are_errors_wherever_they_cannot_be_applied(platform, settings, problem):
    errors, _ = _config(settings).validate_for_platform_detailed(platform, benchmark_id="vector_search")
    errors = [error for error in errors if "hnsw_settings" in error]
    if problem is None:
        assert errors == []
    else:
        assert len(errors) == 1 and problem in errors[0]


def test_settings_are_refused_for_a_benchmark_without_an_index():
    errors, _ = _config(SETTINGS).validate_for_platform_detailed("duckdb", benchmark_id="tpch")
    assert any("not to benchmark 'tpch'" in error for error in errors)


def test_a_file_without_the_map_keeps_its_serialized_form():
    assert "hnsw_settings" not in UnifiedTuningConfiguration().to_dict()["platform_optimizations"]
    tuned = _config(SETTINGS)
    assert UnifiedTuningConfiguration.from_dict(tuned.to_dict()).platform_optimizations.hnsw_settings == SETTINGS
    assert tuned.get_configuration_hash() != _config({**SETTINGS, "m": 16}).get_configuration_hash()


class _Rows:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Engine:
    closed = False

    def __init__(self, reported: dict[str, object]):
        self.reported = reported
        self.statements: list[str] = []
        self.info = type("Info", (), {"transaction_status": None})()

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, _params=None):
        self.statements.append(sql)
        if "duckdb_indexes()" in sql:
            build = ", ".join(f"{k} = {v}" for k, v in (("M", self.reported.get("m")), ("M0", 7)))
            ddl = f"... WITH (metric = 'cosine', {build}, ef_construction = {self.reported.get('ef_construction')} );"
            return _Rows((ddl,))
        if "duckdb_settings()" in sql:
            if not any(s.startswith("SET hnsw_ef_search") for s in self.statements):
                return _Rows((None,))
            return _Rows((str(self.reported["ef_search"]),))
        if "setting::int" in sql:
            return _Rows((121, 40))
        if "reloptions" in sql:
            build = [f"{name}={self.reported[name]}" for name in ("ef_construction", "m") if name in self.reported]
            return _Rows((build, str(self.reported.get("ef_search", 40)), "40"))
        return _Rows(None)


ENGINES = [
    pytest.param(
        ann.ann_index,
        DUCKDB_INDEX,
        DUCKDB_INDEX[:-1] + ", ef_construction = 200, M = 32)",
        "SET hnsw_ef_search = 512",
        "RESET hnsw_ef_search",
        id="duckdb",
    ),
    pytest.param(
        pgvector.pgvector_index,
        PGVECTOR_INDEX,
        PGVECTOR_INDEX + " WITH (ef_construction = 200, m = 32)",
        "SET hnsw.ef_search = 512",
        "SET hnsw.ef_search = 121",
        id="postgresql",
    ),
]


@pytest.mark.parametrize(("index", "default_ddl", "tuned_ddl", "set_search", "reset_search"), ENGINES)
def test_settings_reach_the_engine_and_the_ledger_excludes_defaults(
    index, default_ddl, tuned_ddl, set_search, reset_search
):
    recorded: list[tuple[str, str]] = []
    untuned = _Engine({})
    with index(untuned, HnswTuning({}, lambda *entry: recorded.append(entry))):
        pass
    assert default_ddl in untuned.statements
    if index is pgvector.pgvector_index:
        assert "SET hnsw.ef_search = 40" in untuned.statements
        assert untuned.statements[-1] == reset_search
    assert recorded == []

    tuned = _Engine(SETTINGS)
    with index(tuned, HnswTuning(SETTINGS, lambda *entry: recorded.append(entry))):
        assert reset_search not in tuned.statements
    assert recorded == [(tuned_ddl, "post_load"), (set_search, "session")]
    assert {tuned_ddl, set_search, reset_search} <= set(tuned.statements)


@pytest.mark.parametrize("name", SETTINGS)
@pytest.mark.parametrize("index", [ann.ann_index, pgvector.pgvector_index], ids=["duckdb", "postgresql"])
def test_a_setting_the_engine_does_not_report_fails(index, name):
    engine = _Engine({**SETTINGS, name: 16})
    with pytest.raises(ValueError, match=f"requested HNSW {name}={SETTINGS[name]}, but the engine reports 16"):
        with index(engine, HnswTuning(SETTINGS)):
            pass


@pytest.mark.parametrize("applied", [True, False])
def test_the_published_counts_name_the_settings_only_when_they_were_applied(applied):
    statement = {"statement": "SET hnsw_ef_search = 512", "phase": "session", "mechanism": "hnsw_settings"}
    ledger = {"statements": [{**statement, "status": "executed" if applied else "failed"}]}
    counts = applied_tuning_counts(["hnsw_settings", "session_config"], {}, ledger, "duckdb")
    assert counts["tuning_types"] == (["hnsw_settings"] if applied else [])


def _load_vectors(connection) -> None:
    row = "list_transform(range(32), lambda x: (random() - 0.5)::FLOAT)::FLOAT[32]"
    connection.execute("SELECT setseed(0.4)")
    connection.execute(f"CREATE TABLE vectors AS SELECT i::BIGINT AS id, {row} AS embedding FROM range(1, 1501) t(i)")
    connection.execute(
        f"CREATE TABLE vector_queries AS SELECT i::INTEGER AS query_id, {row} AS query_vector FROM range(1, 101) t(i)"
    )


def _run_q5(settings, tmp_path, connection) -> tuple[VectorSearchBenchmark, DuckDBAdapter, list[dict]]:
    adapter = DuckDBAdapter()
    adapter.tuning_enabled = True
    adapter.unified_tuning_configuration = _config(settings)
    adapter._start_applied_tuning_ledger()
    benchmark = VectorSearchBenchmark(output_dir=tmp_path, dimensions=32)

    def dispatch(self, _benchmark, conn, _config):
        rows = [self.execute_query(conn, benchmark.get_query("Q5"), "Q5", validate_row_count=False) for _ in range(2)]
        return [{**row, "run_type": "measurement"} for row in rows]

    with patch.object(DuckDBAdapter, "_dispatch_queries_by_type", dispatch):
        results = adapter._execute_queries_by_type(benchmark, connection, {"test_execution_type": "standard"})
    return benchmark, adapter, results


@contextmanager
def _vss_connection():
    extension_dir = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    config = {"extension_directory": extension_dir} if extension_dir else {}
    with duckdb.connect(config=config) as connection:
        try:
            ann.load_vss(connection)
        except QuerySkippedError as exc:
            pytest.skip(str(exc))
        _load_vectors(connection)
        yield connection


def test_duckdb_applies_reads_back_and_restores_the_settings(tmp_path):
    with _vss_connection() as connection:
        recalls = {}
        for ef_search in (10, 1000):
            settings = {"ef_construction": 40, "ef_search": ef_search, "m": 4}
            benchmark, adapter, results = _run_q5(settings, tmp_path, connection)
            assert [row["status"] for row in results] == ["SUCCESS", "SUCCESS"]
            recalls[ef_search] = benchmark.ann_metrics["recall_at_10"]
            assert [s.mechanism for s in adapter._applied_tuning_ledger.tuning_statements] == ["hnsw_settings"] * 2
        assert recalls[1000] > recalls[10] + 0.2
        reported = connection.execute("SELECT value FROM duckdb_settings() WHERE name = 'hnsw_ef_search'").fetchone()
        assert reported == (None,)


@pytest.mark.parametrize("settings", [{"m": 16}, {"ef_search": 100}, SETTINGS])
def test_q5_corroborates_only_live_settings_even_after_teardown(tmp_path, settings):
    with _vss_connection() as connection:
        connection.execute("SET hnsw_ef_search = 200")
        _, adapter, rows = _run_q5(settings, tmp_path, connection)
        assert all(row["status"] == "SUCCESS" for row in rows)
        assert ann._duckdb_search(connection) == "200"
        status, _, _, receipt = read_back_applied_ledger(adapter, connection, "applied_unverified", True)
        assert status == "applied_verified"
        assert {k: v for entry in receipt["entries"] for k, v in entry["evidence"].items()} == settings
        adapter._applied_tuning_ledger.record("CREATE INDEX missing ON vectors (id)", "post_load")
        status, _, _, receipt = read_back_applied_ledger(adapter, connection, "applied_unverified", True)
        assert status == "applied_unverified"
        assert receipt["entries"][-1]["verdict"] == "absent"


def test_live_readback_without_a_catalog_does_not_verify_other_physical_statements():
    from benchbox.platforms.postgresql import PostgreSQLAdapter

    adapter = PostgreSQLAdapter(tuning_enabled=True)
    adapter._start_applied_tuning_ledger()
    ledger = adapter._applied_tuning_ledger
    ledger.record("SET work_mem = '32MB'", "session", mechanism="session_config")
    ledger.record("SET hnsw.ef_search = 128", "session", mechanism="hnsw_settings")
    ledger.statements[-1].live_readback = {"ef_search": 128}
    status, _, _, receipt = read_back_applied_ledger(adapter, None, "applied_unverified", True)
    assert status == "applied_verified"
    assert [entry["verdict"] for entry in receipt["entries"]] == ["transient", "corroborated"]
    ledger.record("CREATE INDEX missing ON vectors (id)", "post_load")
    status, _, _, receipt = read_back_applied_ledger(adapter, None, "applied_unverified", True)
    assert status == "applied_unverified"
    assert receipt["entries"][-1]["verdict"] == "unverifiable"


def test_failed_setup_is_not_retried_or_verified(tmp_path):
    with (
        duckdb.connect(":memory:") as connection,
        patch.object(ann, "prepare_ann", side_effect=ValueError("build failed")) as prepare,
    ):
        _, adapter, rows = _run_q5({"ef_search": 128}, tmp_path, connection)
        assert prepare.call_count == 1
        assert [(row["status"], row["error"]) for row in rows] == [("FAILED", "build failed")] * 2
        assert adapter._applied_tuning_ledger.dropped[0].reason == "build failed"
        assert read_back_applied_ledger(adapter, connection, "applied_unverified", True)[0] != "applied_verified"


def test_mismatched_readback_leaves_no_verified_receipt_and_restores_caller(tmp_path):
    with _vss_connection() as connection:
        connection.execute("SET hnsw_ef_search = 121")
        with patch.object(ann, "_duckdb_search", side_effect=["121", "101"]):
            _, adapter, rows = _run_q5({"ef_search": 100}, tmp_path, connection)
        assert all(row["status"] == "FAILED" and "engine reports 101" in row["error"] for row in rows)
        assert ann._duckdb_search(connection) == "121"
        assert read_back_applied_ledger(adapter, connection, "applied_unverified", True)[0] == "applied_unverified"


def test_a_skipped_q5_records_its_settings_as_dropped(tmp_path):
    def unavailable(*_args):
        raise QuerySkippedError("VSS is not installed")

    with duckdb.connect(":memory:") as connection, patch.object(ann, "prepare_ann", unavailable):
        _, adapter, results = _run_q5({"ef_search": 100}, tmp_path, connection)
        assert read_back_applied_ledger(adapter, connection, "applied_unverified", True)[0] != "applied_verified"
    assert {row["status"] for row in results} == {"SKIPPED"}
    assert [(d.intent, d.reason) for d in adapter._applied_tuning_ledger.dropped] == [
        ("hnsw_settings:ef_search", "VSS is not installed")
    ]
    assert adapter._applied_tuning_ledger.tuning_statements == []


def test_settings_of_an_index_the_planner_did_not_use_are_not_counted_as_applied(tmp_path):
    def index_not_chosen(_connection, _candidate, _exact, tuning):
        tuning.record("SET hnsw_ef_search = 100", "session")
        raise QuerySkippedError("the planner did not use the HNSW index")

    with duckdb.connect(":memory:") as connection, patch.object(ann, "prepare_ann", index_not_chosen):
        _, adapter, _ = _run_q5({"ef_search": 100}, tmp_path, connection)
    ledger = adapter._applied_tuning_ledger
    assert [statement.mechanism for statement in ledger.tuning_statements] == ["hnsw_settings"]
    assert (
        applied_tuning_counts(["hnsw_settings"], {}, ledger.to_payload(status="applied_unverified"), "duckdb")[
            "tuning_types"
        ]
        == []
    )
