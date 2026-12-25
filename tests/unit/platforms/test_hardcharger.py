from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.platform_manifest import PLATFORM_MANIFEST_BY_KEY
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.platform_options import REDACTED_VALUE
from benchbox.platforms.base import PlatformAdapter
from benchbox.platforms.base.data_loading import DataLoadingError
from benchbox.platforms.hardcharger import HardchargerAdapter, HardchargerReadOnlyError
from benchbox.platforms.hardcharger_tpcdi import HardchargerTPCDIHooks
from benchbox.utils.dialect_utils import resolve_sql_dialect

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_registry_and_driver_free_dry_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(dic=sys.modules, name="adbc_driver_hardcharger", value=None)
    entry = PLATFORM_MANIFEST_BY_KEY["hardcharger"]
    assert entry.support_status == "beta"
    assert entry.capabilities["sql_dialect"] == "duckdb"
    assert PlatformRegistry.get_adapter_class(platform_name="hardcharger") is HardchargerAdapter
    with pytest.raises(expected_exception=ImportError, match=r"benchbox\[hardcharger\]"):
        HardchargerAdapter()
    result = CliRunner().invoke(
        cli=cli,
        args=[
            "run",
            "--dry-run",
            str(tmp_path),
            "--platform",
            "hardcharger",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--non-interactive",
            "--platform-option",
            "password=test-only-secret",
        ],
    )
    assert result.exit_code == 0, result.output
    artifact = next(tmp_path.glob(pattern="tpch_hardcharger_2*.json"))
    raw = artifact.read_text(encoding="utf-8")
    assert "test-only-secret" not in raw + result.output
    plan = json.loads(s=raw)
    assert plan["database_config"]["type"] == "hardcharger"
    assert plan["warnings"] == []
    assert len(plan["queries"]) == 22


def test_chargewire_driver_and_redacted_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(name="HARDCHARGER_PASSWORD", raising=False)
    monkeypatch.setenv(name="HARDCHARGER_AUTH_TOKEN", value="test-only-token")
    driver = Mock()
    with patch.object(target=HardchargerAdapter, attribute="_load_driver", return_value=driver):
        adapter = HardchargerAdapter.from_config(
            config={
                "host": "::1",
                "tls_ca_cert": "ca.pem",
                "port": 443,
                "username": "bench",
                "benchmark": "tpch",
                "scale_factor": 1,
            }
        )
    conn = adapter._connect(schema="bench")
    conn.close()
    driver.connect.assert_called_once_with(
        uri="hardcharger://[::1]:443",
        username="bench",
        password=None,
        access_token="test-only-token",
        tls_root_certs="ca.pem",
        tls_skip_verify=False,
        catalog=None,
        db_schema="bench",
    )
    assert adapter.schema.startswith("benchbox_")
    assert "test-only-token" not in str(adapter.get_platform_info())
    driver.connect.side_effect = RuntimeError("authentication failed for test-only-token")
    with pytest.raises(expected_exception=RuntimeError, match="Hardcharger") as failure:
        adapter.create_connection()
    assert "test-only-token" not in str(failure.value)


@pytest.mark.parametrize(
    argnames="config",
    argvalues=[
        {"tls": False},
        {"tls_skip_verify": True},
        {"host": "localhost?tls=false"},
        {"password": "test", "auth_token": "test"},
        {"port": 0},
        {"port": 65536},
    ],
)
def test_unsafe_connections_rejected(config: dict[str, object]) -> None:
    with pytest.raises(expected_exception=ValueError):
        HardchargerAdapter(dry_run=True, **config)


@pytest.mark.parametrize(argnames="version", argvalues=["2.14.9", "2.15.0rc1", "unknown"])
def test_server_floor(version: str) -> None:
    adapter = HardchargerAdapter(dry_run=True)
    with (
        patch.object(target=adapter, attribute="_rows", return_value=[(version, "v2.0.1")]),
        pytest.raises(expected_exception=ValueError, match="Hardcharger"),
    ):
        adapter._server_identity(connection=Mock())


def test_cluster_settings_are_distinct_from_execution_evidence() -> None:
    adapter = HardchargerAdapter(dry_run=True)
    settings = [("hardcharger.cluster_enabled", "true"), ("hardcharger.distribution", "auto"), ("threads", "8")]
    with patch.object(target=adapter, attribute="_rows", side_effect=[[("v2.16.1", "v2.0.1")], settings]):
        identity = adapter._server_identity(connection=Mock())
    assert identity["hardcharger_version"] == "2.16.1"
    assert identity["cluster_enabled"] is True
    assert identity["distribution"] == "auto"
    assert identity["threads"] == "8"


def test_engine_is_hardcharger_engine_with_its_duckdb_base_version() -> None:
    adapter = HardchargerAdapter(dry_run=True)
    with patch.object(target=adapter, attribute="_rows", side_effect=[[("v2.16.1", "v2.0.1")], []]):
        identity = adapter._server_identity(connection=Mock())
    assert identity["engine_name"] == "Hardcharger Engine"
    assert identity["duckdb_base_version"] == "2.0.1"
    assert "engine_version" not in identity
    adapter.server_info = identity
    info = adapter.get_platform_info()
    assert info["engine_name"] == "Hardcharger Engine"
    assert info["duckdb_base_version"] == "2.0.1"
    assert info["platform_version"] == "2.16.1"
    assert "engine_version" not in info


def test_results_record_the_selected_self_hosted_deployment() -> None:
    from benchbox.platforms.base.runtime_metadata import build_default_normalized_result_metadata

    metadata = build_default_normalized_result_metadata(HardchargerAdapter(dry_run=True))
    deployment = metadata["platform_deployment"]
    assert (deployment["selected"], deployment["selected_class"]) == ("self-hosted", "self-hosted")


def test_hardcharger_is_its_own_platform() -> None:
    capabilities = PlatformRegistry.get_platform_capabilities(platform_name="hardcharger")
    assert capabilities is not None
    assert capabilities.platform_family == "hardcharger"
    assert capabilities.inherits_from is None
    assert resolve_sql_dialect("hardcharger") == HardchargerAdapter(dry_run=True).get_target_dialect()
    assert HardchargerAdapter.__bases__ == (PlatformAdapter,)


@pytest.mark.parametrize(
    argnames=("query_timeout", "remaining", "expected"),
    argvalues=[(0, None, "0"), (30, 30.0, "30.000"), (0, 1.5, "1.500"), (30, 0.0, "0.001"), (0, 0.0001, "0.001")],
)
def test_server_side_timeout(query_timeout: int, remaining: float | None, expected: str) -> None:
    adapter = HardchargerAdapter(dry_run=True, query_timeout=query_timeout)
    connection = Mock()
    with (
        patch(target="benchbox.platforms.hardcharger.limit_to_remaining", return_value=remaining) as limit,
        patch.object(target=adapter, attribute="execute_query_with_plan_capture", return_value={"status": "SUCCESS"}),
    ):
        adapter.execute_query(connection=connection, query="SELECT 1", query_id="1")
    limit.assert_called_once_with(query_timeout or None)
    connection.adbc_connection.set_options.assert_called_once_with(**{"hardcharger.query.timeout_seconds": expected})


@pytest.mark.parametrize(
    argnames="settings",
    argvalues=["TimeZone=UTC,s3_secret_access_key=test-only", {"TimeZone": "UTC", "s3_secret_access_key": "test-only"}],
)
def test_session_credentials_are_not_published(settings: str | dict[str, str]) -> None:
    adapter = HardchargerAdapter(dry_run=True, session_settings=settings)
    info = adapter.get_platform_info()
    metadata = adapter._get_platform_metadata(connection=None)
    expected = {"TimeZone": "UTC", "s3_secret_access_key": REDACTED_VALUE}
    assert info["configuration"]["session_settings"] == metadata["session_settings"] == expected
    assert "test-only" not in json.dumps([info, metadata])
    adapter._driver = Mock()
    with patch.object(target=adapter, attribute="_rows", side_effect=[[], RuntimeError("bad value: test-only")]):
        with pytest.raises(expected_exception=RuntimeError, match="s3_secret_access_key") as failure:
            adapter.create_connection()
    assert "test-only" not in str(failure.value)


def test_session_settings() -> None:
    adapter = HardchargerAdapter(dry_run=True, session_settings="TimeZone=UTC, hardcharger.distribution=o'ff")
    assert adapter.session_statements == [
        "SET SESSION TimeZone = 'UTC'",
        "SET SESSION hardcharger.distribution = 'o''ff'",
    ]
    with pytest.raises(expected_exception=ValueError, match="name=value"):
        HardchargerAdapter(dry_run=True, session_settings="threads")
    with pytest.raises(expected_exception=DataLoadingError, match="Invalid setting"):
        HardchargerAdapter(dry_run=True, session_settings={"x; DROP SCHEMA y": "1"})


@pytest.mark.parametrize(
    argnames=("loaded", "generated", "options", "reused"),
    argvalues=[
        ({"a": 2, "b": 3}, {"a": 2, "b": 3}, {}, True),
        ({"a": 2, "b": 3}, {"a": 2, "b": 4}, {}, False),
        ({"a": 2, "b": 3}, {"a": 2, "b": 4}, {"allow_unverified_reuse": True}, False),
        ({"a": 2, "b": 3}, {}, {}, False),
        ({"a": 2, "b": 3}, {}, {"allow_unverified_reuse": True}, True),
        ({"a": 2}, {"a": 2, "b": 3}, {"allow_unverified_reuse": True}, False),
        ({"a": 2, "b": 0}, {"a": 2, "b": 0}, {}, False),
        ({"a": 2, "b": 3}, {"a": 2, "b": 3}, {"force_recreate": True}, False),
    ],
)
def test_reuse_needs_matching_rows(
    loaded: dict[str, int], generated: dict[str, int], options: dict[str, bool], reused: bool
) -> None:
    adapter = HardchargerAdapter(dry_run=True, **options)
    with (
        patch.object(target=adapter, attribute="_get_expected_tables", return_value=["A", "B"]),
        patch.object(target=adapter, attribute="_connect"),
        patch.object(target=adapter, attribute="_loaded_rows", return_value=loaded),
        patch.object(target=adapter, attribute="_generated_rows", return_value=generated),
    ):
        assert adapter.check_benchmark_tables_exist() is reused


def test_unmatched_tables_are_never_overwritten() -> None:
    adapter = HardchargerAdapter(dry_run=True, schema="bench")
    with (
        patch.object(target=adapter, attribute="_get_expected_tables", return_value=["a"]),
        patch.object(target=adapter, attribute="_loaded_rows", return_value={"a": 2}),
        patch.object(target=adapter, attribute="_rows") as statements,
        pytest.raises(expected_exception=RuntimeError, match=r"bench already has benchmark tables.*a: 2.*--force"),
    ):
        adapter.create_schema(benchmark=Mock(), connection=Mock())
    statements.assert_not_called()


@pytest.mark.parametrize(argnames=("force", "drops"), argvalues=[(True, 1), (False, 0)])
def test_rebuild_drops_tables_only_at_the_first_connection(force: bool, drops: int) -> None:
    adapter = HardchargerAdapter(dry_run=True, schema="bench", force_recreate=force)
    with (
        patch.object(target=adapter, attribute="_connect"),
        patch.object(target=adapter, attribute="_server_identity", return_value={"hardcharger_version": "2.15.1"}),
        patch.object(target=adapter, attribute="_get_expected_tables", return_value=["A"]),
        patch.object(target=adapter, attribute="handle_existing_database"),
        patch.object(target=adapter, attribute="_loaded_rows", return_value={}),
        patch.object(target=adapter, attribute="_rows", return_value=[(1,)]) as statements,
        patch(target="benchbox.platforms.hardcharger.translate_schema_with_tpcds_fk_strip", return_value="SELECT 1"),
    ):
        adapter.create_connection()
        assert [call.kwargs["sql"] for call in statements.call_args_list].count('DROP TABLE IF EXISTS "a"') == drops
        statements.reset_mock()
        adapter.create_connection()
        adapter.create_schema(benchmark=Mock(), connection=Mock())
        assert not any("DROP" in call.kwargs["sql"] for call in statements.call_args_list)


def _opened_statements(**options: object) -> list[str]:
    driver = Mock()
    driver.connect.side_effect = lambda **_: Mock()
    with patch.object(target=HardchargerAdapter, attribute="_load_driver", return_value=driver):
        adapter = HardchargerAdapter(**options)
    sent: list[str] = []
    with (
        patch.object(
            target=adapter, attribute="_rows", side_effect=lambda connection, sql, parameters=None: sent.append(sql)
        ),
        patch.object(target=adapter, attribute="execute_query_with_plan_capture", return_value={}),
    ):
        admin = adapter._connect(schema=None)
        stream = adapter.new_stream_connection(connection=None)
        assert sent == []
        for connection in (admin, admin, stream):
            adapter.execute_query(connection=connection, query="SELECT 1", query_id="1")
    return sent


@pytest.mark.parametrize(
    argnames=("engine", "engine_class"), argvalues=[("auto", "adaptive"), ("force", "distributed"), ("off", "standard")]
)
def test_execution_engine_sets_distribution_once_per_query_session(engine: str, engine_class: str) -> None:
    statement = f"SET SESSION hardcharger.distribution = '{engine}'"
    assert _opened_statements(execution_engine=engine) == [statement, statement]
    receipt = HardchargerAdapter(dry_run=True, execution_engine=engine).get_platform_info()["execution_engine"]
    assert (receipt["requested"], receipt["applied"], receipt["applied_class"], receipt["resolution"]) == (
        engine,
        engine,
        engine_class,
        "explicit",
    )
    assert receipt["applied_native"] == {"hardcharger.distribution": engine}


def test_tpcdi_sessions_apply_the_recorded_execution_engine() -> None:
    adapter = HardchargerAdapter(dry_run=True, execution_engine="off")
    hooks = HardchargerTPCDIHooks(adapter)
    writer, reader = Mock(), Mock()

    with patch.object(target=adapter, attribute="new_stream_connection", return_value=reader):
        hooks.prepare_session(writer)
        hooks.visibility_session(writer)

    for connection in (writer, reader):
        connection.execute.assert_called_once_with("SET SESSION hardcharger.distribution = 'off'")


def test_default_execution_engine_sends_nothing() -> None:
    assert _opened_statements(execution_engine="default") == []
    assert _opened_statements() == []
    receipt = HardchargerAdapter(dry_run=True).get_platform_info()["execution_engine"]
    assert (receipt["requested"], receipt["applied"], receipt["resolution"]) == ("default", None, "platform_default")


@pytest.mark.parametrize(argnames="engine", argvalues=["standard", "distributed", "AUTO", "", "off; DROP SCHEMA x"])
def test_unknown_execution_engine_is_rejected(engine: str) -> None:
    if not engine:
        assert HardchargerAdapter(dry_run=True, execution_engine=engine).engine_statements == []
        return
    with pytest.raises(expected_exception=ValueError, match="does not support execution engine"):
        HardchargerAdapter(dry_run=True, execution_engine=engine)


def test_execution_engine_conflicts_with_session_distribution() -> None:
    with pytest.raises(expected_exception=ValueError, match="cannot set hardcharger.distribution"):
        HardchargerAdapter(dry_run=True, execution_engine="off", session_settings="hardcharger.distribution=auto")


@pytest.mark.parametrize(
    argnames=("settings", "read_only"),
    argvalues=[([("hardcharger.read_only", "true")], True), ([("hardcharger.read_only", "false")], False), ([], False)],
)
def test_server_identity_reports_read_only(settings: list[tuple[str, str]], read_only: bool) -> None:
    adapter = HardchargerAdapter(dry_run=True)
    with patch.object(target=adapter, attribute="_rows", side_effect=[[("v2.16.1", "v2.0.1")], settings]):
        assert adapter._server_identity(connection=Mock())["read_only"] is read_only


def test_force_recreate_on_a_read_only_server_fails_before_any_drop() -> None:
    adapter = HardchargerAdapter(dry_run=True, schema="bench", force_recreate=True)
    with (
        patch.object(target=adapter, attribute="_connect") as connect,
        patch.object(
            target=adapter,
            attribute="_server_identity",
            return_value={"hardcharger_version": "2.16.1", "read_only": True},
        ),
        patch.object(target=adapter, attribute="_get_expected_tables", return_value=["A"]),
        patch.object(target=adapter, attribute="handle_existing_database"),
        patch.object(target=adapter, attribute="_rows") as statements,
        pytest.raises(expected_exception=HardchargerReadOnlyError, match="force_recreate needs a writable"),
    ):
        adapter.create_connection()
    assert statements.call_count == 0
    connect.assert_called_once_with(schema=None)
    connect.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    argnames=("analyze", "query", "expected"),
    argvalues=[
        (False, "SELECT 1", "EXPLAIN (FORMAT JSON) SELECT 1"),
        (True, "SELECT 1", "EXPLAIN (ANALYZE, FORMAT JSON) SELECT 1"),
        (True, "INSERT INTO t VALUES (1)", "EXPLAIN (FORMAT JSON) INSERT INTO t VALUES (1)"),
        (True, "DELETE FROM t", "EXPLAIN (FORMAT JSON) DELETE FROM t"),
    ],
)
def test_explain_analyze_is_opt_in_and_never_reruns_writes(analyze: bool, query: str, expected: str) -> None:
    adapter = HardchargerAdapter(dry_run=True, analyze_plans=analyze)
    plan = '{"name": "PROJECTION"}'
    with patch.object(target=adapter, attribute="_rows", return_value=[("analyzed_plan", plan)]) as rows:
        assert adapter.get_query_plan(connection=Mock(), query=query) == plan
    rows.assert_called_once_with(connection=rows.call_args.kwargs["connection"], sql=expected)


def test_failed_explain_yields_no_plan() -> None:
    adapter = HardchargerAdapter(dry_run=True)
    with patch.object(target=adapter, attribute="_rows", side_effect=RuntimeError("no plan")):
        assert adapter.get_query_plan(connection=Mock(), query="SELECT 1") is None


def test_parquet_columns_are_cast_to_the_table_schema(tmp_path: Path) -> None:
    import datetime

    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.platforms.hardcharger import HardchargerIngestHandler

    source = tmp_path / "t.parquet"
    pq.write_table(pa.table({"id": pa.array([1, 2], pa.int32()), "day": ["1996-01-02", "1996-03-04"]}), source)
    target = pa.schema([("id", pa.int64()), ("day", pa.date32())])
    ingested: list[pa.Table] = []

    class Cursor:
        def execute(self, sql: str) -> None:
            assert sql == 'SELECT * FROM "t" LIMIT 0'

        def fetch_arrow_table(self) -> pa.Table:
            return target.empty_table()

        def adbc_ingest(self, table_name: str, data: pa.RecordBatchReader, mode: str) -> int:
            ingested.append(data.read_all())
            return ingested[-1].num_rows

        def close(self) -> None:
            pass

    connection = Mock()
    connection.cursor.return_value = Cursor()
    handler = HardchargerIngestHandler(data_source=Mock(), adapter=Mock())
    assert handler.load_table("T", source, connection, Mock(), Mock()) == 2
    assert ingested[0].schema == target
    assert ingested[0].column("day").to_pylist() == [datetime.date(1996, 1, 2), datetime.date(1996, 3, 4)]


def test_generated_rows_leave_out_tables_with_an_unmeasured_count(tmp_path: Path) -> None:
    entry = {"path": "a.tbl", "size_bytes": 2}
    manifest = {
        "benchmark": "tpcds",
        "scale_factor": 1.0,
        "tables": {"a": [entry], "b": [{**entry, "path": "b.tbl", "row_count": 3}]},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    adapter = HardchargerAdapter(dry_run=True)
    adapter.benchmark = SimpleNamespace(output_dir=tmp_path)

    assert adapter._generated_rows() == {"b": 3}


@pytest.mark.parametrize(("given", "consented"), [("false", False), ("true", True)])
def test_from_config_keeps_the_stated_extension_consent(given, consented):
    with patch.object(target=HardchargerAdapter, attribute="__init__", return_value=None) as init:
        HardchargerAdapter.from_config(
            {"benchmark": "tpcdi", "scale_factor": 3, "options": {"allow_third_party_extensions": given}}
        )

    assert init.call_args.kwargs["allow_third_party_extensions"] == given
