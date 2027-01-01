from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.core.gateway import INSECURE_GATEWAY_ENV, GatewayConfigurationError, UnsupportedGatewayError
from benchbox.platforms.snowflake import SnowflakeAdapter
from tests.fixtures.snowflake_connector import installed_connector_major, installed_connector_parameters
from tests.fixtures.snowflake_warehouses import SHOW_WAREHOUSES_COLUMNS

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.cloud_import]

BASE = {"account": "acct", "username": "user", "password": "mock-password", "compute_resource": "WH", "database": "DB"}


@pytest.fixture(autouse=True)
def snowflake_dependencies(monkeypatch):
    monkeypatch.delenv(INSECURE_GATEWAY_ENV, raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.setattr("benchbox.platforms.snowflake._connector_major_version", lambda: 4)
    with (
        patch("benchbox.platforms.snowflake.check_platform_dependencies", return_value=(True, [])),
        patch("benchbox.platforms.snowflake.snowflake") as mock_snowflake,
    ):
        mock_snowflake.connector.connection.DEFAULT_CONFIGURATION = {"disable_ocsp_checks": (False, bool)}
        yield mock_snowflake


def _adapter(**extra) -> SnowflakeAdapter:
    return SnowflakeAdapter(**BASE, **extra)


def test_native_adapter_has_no_gateway_endpoint() -> None:
    adapter = _adapter()
    assert adapter.gateway_endpoint is None
    params = adapter._connect_params({}, include_database=True)
    assert not {"host", "port", "protocol", "disable_ocsp_checks", "insecure_mode", "ocsp_fail_open"} & set(params)
    assert "gateway" not in adapter.get_platform_info()


def test_explicit_native_gateway_is_native() -> None:
    assert _adapter(gateway="native").gateway_endpoint is None


@pytest.mark.parametrize("gateway", ["espresso", "greybeam", "custom"])
def test_gateway_requires_host(gateway: str) -> None:
    with pytest.raises(GatewayConfigurationError, match="requires gateway_host"):
        _adapter(gateway=gateway)


def test_unknown_gateway_is_rejected_with_allowed_values() -> None:
    with pytest.raises(UnsupportedGatewayError, match="Allowed: native, custom, espresso, greybeam"):
        _adapter(gateway="bogus", gateway_host="gw.example.com")


@pytest.mark.parametrize(
    "option",
    [
        {"gateway_host": "gw.example.com"},
        {"gateway_port": 8443},
        {"gateway_protocol": "http"},
        {"gateway_ca_bundle": "/tmp/ca.pem"},
        {"gateway_ocsp_fail_open": True},
        {"allow_insecure_gateway": True},
    ],
)
def test_gateway_options_without_gateway_are_rejected(option: dict) -> None:
    with pytest.raises(GatewayConfigurationError, match="require a gateway other than native"):
        _adapter(**option)


def test_default_https_protocol_without_gateway_is_accepted() -> None:
    assert _adapter(gateway_protocol="https").gateway_endpoint is None


def test_gateway_maps_connection_params_for_benchmark_and_admin_paths(snowflake_dependencies) -> None:
    connect = snowflake_dependencies.connector.connect
    connect.return_value = Mock()
    connect.return_value.cursor.return_value.fetchall.return_value = []
    adapter = _adapter(gateway="espresso", gateway_host="gw.example.com", gateway_port=8443)

    adapter.create_connection()
    benchmark_kwargs = connect.call_args[1]
    connect.reset_mock()
    adapter._create_admin_connection()
    admin_kwargs = connect.call_args[1]

    for kwargs in (benchmark_kwargs, admin_kwargs):
        assert kwargs["host"] == "gw.example.com"
        assert kwargs["port"] == 8443
        assert kwargs["protocol"] == "https"
        assert kwargs["account"] == "acct"
        assert "ocsp_fail_open" not in kwargs
        assert "insecure_mode" not in kwargs
    assert "database" in benchmark_kwargs
    assert "database" not in admin_kwargs


def test_port_omitted_when_not_configured() -> None:
    params = _adapter(gateway="custom", gateway_host="gw.example.com")._connect_params({}, include_database=False)
    assert "port" not in params
    assert params["host"] == "gw.example.com"


@pytest.mark.parametrize("value", [True, False])
def test_ocsp_fail_open_forwarded_only_when_set(value: bool) -> None:
    adapter = _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ocsp_fail_open=value)
    assert adapter._connect_params({}, include_database=False)["ocsp_fail_open"] is value


@pytest.mark.parametrize(
    "host", ["alice:secret@gw.example.com", "https://alice:secret@gw.example.com/path", "gw.example.com/path"]
)
def test_host_with_credentials_or_scheme_is_rejected_without_echoing_it(host: str) -> None:
    with pytest.raises(GatewayConfigurationError, match="bare host name") as excinfo:
        _adapter(gateway="custom", gateway_host=host)
    assert "secret" not in str(excinfo.value)


def test_host_whitespace_is_trimmed() -> None:
    adapter = _adapter(gateway="custom", gateway_host=" gw.example.com ")
    assert adapter.gateway_endpoint is not None
    assert adapter.gateway_endpoint.host == "gw.example.com"


def test_missing_ca_bundle_file_raises(tmp_path: Path) -> None:
    with pytest.raises(GatewayConfigurationError, match="gateway_ca_bundle"):
        _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ca_bundle=str(tmp_path / "absent.pem"))


def test_ca_bundle_requires_matching_process_environment(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("mock-ca", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="REQUESTS_CA_BUNDLE"):
        _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ca_bundle=str(bundle))

    other = tmp_path / "other.pem"
    other.write_text("mock-ca", encoding="utf-8")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(other))
    with pytest.raises(ConfigurationError, match="REQUESTS_CA_BUNDLE"):
        _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ca_bundle=str(bundle))

    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    adapter = _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ca_bundle=str(bundle))
    assert adapter.gateway_endpoint is not None
    assert adapter.gateway_endpoint.ca_bundle == str(bundle)


def test_connect_never_modifies_the_process_environment(tmp_path: Path, snowflake_dependencies, monkeypatch) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("mock-ca", encoding="utf-8")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    seen: list[str | None] = []
    snowflake_dependencies.connector.connect.side_effect = lambda **_: seen.append(os.environ.get("REQUESTS_CA_BUNDLE"))
    adapter = _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ca_bundle=str(bundle))

    adapter._create_admin_connection()
    assert seen == [str(bundle)]
    assert os.environ["REQUESTS_CA_BUNDLE"] == str(bundle)


def test_insecure_gateway_requires_environment_opt_in() -> None:
    with pytest.raises(GatewayConfigurationError, match=INSECURE_GATEWAY_ENV):
        _adapter(gateway="custom", gateway_host="gw.example.com", allow_insecure_gateway=True)


def test_insecure_gateway_turns_off_ocsp_checks_and_warns(monkeypatch, caplog) -> None:
    monkeypatch.setenv(INSECURE_GATEWAY_ENV, "1")
    with caplog.at_level("WARNING", logger="benchbox.core.gateway"):
        adapter = _adapter(gateway="custom", gateway_host="gw.example.com", allow_insecure_gateway=True)
    assert adapter._connect_params({}, include_database=False)["disable_ocsp_checks"] is True
    assert any("without certificate revocation checks" in record.message for record in caplog.records)


def test_insecure_gateway_uses_insecure_mode_on_connectors_without_disable_ocsp_checks(
    snowflake_dependencies, monkeypatch
) -> None:
    snowflake_dependencies.connector.connection.DEFAULT_CONFIGURATION = {"insecure_mode": (False, bool)}
    monkeypatch.setenv(INSECURE_GATEWAY_ENV, "1")
    params = _adapter(gateway="custom", gateway_host="gw.example.com", allow_insecure_gateway=True)._connect_params(
        {}, include_database=False
    )
    assert params["insecure_mode"] is True
    assert "disable_ocsp_checks" not in params


def test_plain_http_to_remote_host_requires_environment_opt_in(monkeypatch, caplog) -> None:
    with pytest.raises(GatewayConfigurationError, match=INSECURE_GATEWAY_ENV):
        _adapter(gateway="custom", gateway_host="gw.example.com", gateway_protocol="http")

    monkeypatch.setenv(INSECURE_GATEWAY_ENV, "1")
    with caplog.at_level("WARNING", logger="benchbox.core.gateway"):
        adapter = _adapter(gateway="custom", gateway_host="gw.example.com", gateway_protocol="http")
    params = adapter._connect_params({}, include_database=False)
    assert params["protocol"] == "http"
    assert not {"disable_ocsp_checks", "insecure_mode"} & set(params)
    assert caplog.records


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_plain_http_to_loopback_needs_no_opt_in(host: str) -> None:
    adapter = _adapter(gateway="custom", gateway_host=host, gateway_protocol="http")
    assert adapter._connect_params({}, include_database=False)["protocol"] == "http"


def test_from_config_forwards_gateway_fields() -> None:
    adapter = SnowflakeAdapter.from_config(
        {
            **BASE,
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "gateway": "greybeam",
            "gateway_host": "gw.example.com",
            "gateway_port": 443,
            "gateway_protocol": "https",
            "gateway_ocsp_fail_open": False,
        }
    )
    endpoint = adapter.gateway_endpoint
    assert endpoint is not None
    assert (endpoint.name, endpoint.host, endpoint.port, endpoint.ocsp_fail_open) == (
        "greybeam",
        "gw.example.com",
        443,
        False,
    )


def test_from_config_native_default_has_no_endpoint() -> None:
    adapter = SnowflakeAdapter.from_config({**BASE, "benchmark": "tpch", "scale_factor": 0.01, "gateway": None})
    assert adapter.gateway_endpoint is None


def test_routed_platform_info_records_gateway() -> None:
    info = _adapter(gateway="greybeam", gateway_host="gw.example.com").get_platform_info()
    assert info["gateway"] == {"name": "greybeam", "routed": True}
    assert "gw.example.com" not in repr(info)


def test_installed_connector_accepts_every_gateway_parameter(snowflake_dependencies, monkeypatch) -> None:
    connection = pytest.importorskip("snowflake.connector.connection")
    snowflake_dependencies.connector.connection.DEFAULT_CONFIGURATION = connection.DEFAULT_CONFIGURATION
    _connector_major(monkeypatch, installed_connector_major())
    monkeypatch.setenv(INSECURE_GATEWAY_ENV, "1")
    adapter = _adapter(
        gateway="custom",
        gateway_host="gw.example.com",
        gateway_port=8443,
        gateway_ocsp_fail_open=False,
        allow_insecure_gateway=True,
    )
    params = adapter._connect_params({}, include_database=True)
    assert set(params) <= installed_connector_parameters()
    revocation = "crl_check_mode" if installed_connector_major() >= 5 else "disable_ocsp_checks"
    assert revocation in params


def test_explicit_gateway_options_reach_the_adapter_config() -> None:
    from benchbox.core.platform_config import get_platform_config
    from benchbox.core.schemas import DatabaseConfig

    database_config = DatabaseConfig(
        type="snowflake",
        name="Snowflake",
        gateway="espresso",
        options={"_explicit_platform_options": {"gateway_host": "gw.example.com", "gateway_port": 8443}},
    )
    platform_config = get_platform_config(database_config, None)
    assert platform_config["gateway"] == "espresso"
    assert platform_config["gateway_host"] == "gw.example.com"
    assert platform_config["gateway_port"] == 8443
    adapter = SnowflakeAdapter(**BASE, **{k: v for k, v in platform_config.items() if k.startswith("gateway")})
    assert adapter.gateway_endpoint is not None
    assert adapter.gateway_endpoint.port == 8443


def _gateway_adapter() -> SnowflakeAdapter:
    return _adapter(gateway="custom", gateway_host="gw.example.com")


def test_native_query_tag_is_legacy_format() -> None:
    adapter = _adapter()
    assert adapter._format_query_tag("Q1") == "BenchBox_Q1"


def test_gateway_query_tag_carries_stable_run_suffix() -> None:
    adapter = _gateway_adapter()
    suffix = adapter.gateway_run_suffix
    assert len(suffix) == 8
    assert adapter._format_query_tag("Q1") == f"BenchBox_Q1_gw-{suffix}"
    assert adapter._format_query_tag("Q2") == f"BenchBox_Q2_gw-{suffix}"
    assert _gateway_adapter().gateway_run_suffix != suffix


def test_gateway_execute_sets_tag_and_looks_up_history_by_statement_id() -> None:
    adapter = _gateway_adapter()
    tag = adapter._format_query_tag("Q1")
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.sfqid = "sf-id-1"
    cursor.fetchone.return_value = ("sf-id-1", 10, 9, 1, 100, 5, 0.1, "MEDIUM", 1)

    cursor.fetchall.return_value = [(1,)]
    result = adapter.execute_query(connection, "SELECT 1", "Q1")
    assert result["status"] == "SUCCESS"
    executed = [call.args[0] for call in cursor.execute.call_args_list]
    assert f"ALTER SESSION SET QUERY_TAG = '{tag}'" in executed
    lookup = [sql for sql in executed if "QUERY_HISTORY" in sql]
    assert lookup
    assert all("WHERE QUERY_ID IN ('sf-id-1')" in sql for sql in lookup)
    assert not any("QUERY_TAG =" in sql for sql in lookup)


def test_stats_lookup_returns_rows_by_statement_id() -> None:
    adapter = _gateway_adapter()
    connection = Mock()
    cursor = connection.cursor.return_value

    def execute(sql, *args, **kwargs):
        cursor.fetchone.return_value = (
            ("sf-id", 10, 9, 1, 100, 5, 0.1, "MEDIUM", 1) if "QUERY_ID IN ('sf-id')" in sql else None
        )

    cursor.execute.side_effect = execute
    stats = adapter._get_query_statistics(connection, "sf-id")
    assert stats["snowflake_query_id"] == "sf-id"
    assert stats["execution_time_ms"] == 9
    assert stats["credits_used_cloud_services"] == 0.1


def test_stats_lookup_never_filters_on_query_tag() -> None:
    adapter = _adapter()
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = None
    adapter._get_query_statistics(connection, "sf-q7")
    assert "WHERE QUERY_ID IN ('sf-q7')" in cursor.execute.call_args.args[0]
    assert "QUERY_TAG" not in cursor.execute.call_args.args[0]


@pytest.mark.parametrize("force_recreate", [False, True])
def test_greybeam_query_only_missing_database_never_writes(snowflake_dependencies, force_recreate) -> None:
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com", force_recreate=force_recreate)
    with (
        patch.object(adapter, "check_database_exists", return_value=False),
        patch.object(adapter, "_create_admin_connection") as admin,
        patch.object(adapter, "create_schema") as schema,
        patch.object(adapter, "load_data") as load,
        pytest.raises(ConfigurationError, match="replica"),
    ):
        adapter.run_benchmark(Mock(spec=[]), test_execution_type="power", options={"requested_phases": ["power"]})
    admin.assert_not_called()
    schema.assert_not_called()
    load.assert_not_called()
    snowflake_dependencies.connector.connect.assert_not_called()


@pytest.mark.parametrize("reason", ["Missing tables: LINEITEM", "Row count mismatch", "Database empty"])
def test_greybeam_incompatible_database_never_resets(reason, snowflake_dependencies) -> None:
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com")
    adapter.benchmark = Mock()
    validation = Mock(
        is_valid=False, can_reuse=False, warnings=[], issues=[reason], database_empty=True, foreign_tables=()
    )
    with (
        patch.object(adapter, "check_database_exists", return_value=True),
        patch.object(adapter, "_validate_database_compatibility", return_value=validation),
        patch.object(adapter, "reset_database_in_place") as reset,
        patch.object(adapter, "drop_database") as drop,
        pytest.raises(ConfigurationError, match="replica"),
    ):
        adapter.create_connection()
    reset.assert_not_called()
    drop.assert_not_called()
    snowflake_dependencies.connector.connect.assert_not_called()


def test_greybeam_force_recreate_refused_before_database_checks(snowflake_dependencies) -> None:
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com", force_recreate=True)
    with (
        patch.object(adapter, "check_database_exists") as exists,
        pytest.raises(ConfigurationError, match="replica"),
    ):
        adapter.create_connection()
    exists.assert_not_called()
    snowflake_dependencies.connector.connect.assert_not_called()


@pytest.mark.parametrize(
    "operation", ["drop_database", "reset_database_in_place", "create_schema", "load_data", "fresh"]
)
def test_greybeam_mutation_entrypoints_fail_before_sql(operation) -> None:
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com")
    connection = Mock()
    with patch.object(adapter, "_create_admin_connection") as admin, pytest.raises(ConfigurationError):
        if operation == "create_schema":
            adapter.create_schema(Mock(), connection)
        elif operation == "load_data":
            adapter.load_data(Mock(), connection, Path("/tmp/data"))
        elif operation == "fresh":
            adapter._setup_fresh_database_phases(Mock(), connection, None)
        else:
            getattr(adapter, operation)()
    admin.assert_not_called()
    connection.cursor.assert_not_called()


def test_greybeam_compatible_database_can_connect(snowflake_dependencies) -> None:
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com")
    adapter.benchmark = Mock()
    validation = Mock(is_valid=True, warnings=[], issues=[])
    with (
        patch.object(adapter, "check_database_exists", return_value=True),
        patch.object(adapter, "_validate_database_compatibility", return_value=validation),
    ):
        adapter.create_connection()
    assert adapter.database_was_reused is True
    snowflake_dependencies.connector.connect.assert_called_once()


@pytest.mark.parametrize("flag,env,allowed", [(False, "1", False), (True, "", False), (True, "1", True)])
def test_greybeam_runtime_write_guard_requires_both_gates(monkeypatch, flag, env, allowed) -> None:
    monkeypatch.setenv("BENCHBOX_I_UNDERSTAND_GREYBEAM_LOAD", env)
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com", allow_greybeam_inline_load=flag)
    if allowed:
        adapter._guard_greybeam_database_write()
    else:
        with pytest.raises(ConfigurationError):
            adapter._guard_greybeam_database_write()


def test_greybeam_double_gated_override_allows_missing_database_connection(monkeypatch, snowflake_dependencies) -> None:
    monkeypatch.setenv("BENCHBOX_I_UNDERSTAND_GREYBEAM_LOAD", "1")
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com", allow_greybeam_inline_load=True)
    with patch.object(adapter, "check_database_exists", return_value=False):
        adapter.create_connection()
    assert adapter.database_was_reused is False
    snowflake_dependencies.connector.connect.assert_called_once()


def test_lifecycle_propagates_and_resets_inline_load_permission() -> None:
    from benchbox.core.runner.runner import ValidationOptions, _configure_lifecycle_adapter
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.utils.verbosity import VerbositySettings

    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com")
    config = BenchmarkConfig(
        name="tpch", display_name="TPC-H", scale_factor=1, options={"allow_greybeam_inline_load": True}
    )
    _configure_lifecycle_adapter(
        adapter, None, None, Mock(), config, ValidationOptions(), VerbositySettings(), "native"
    )
    assert adapter.allow_greybeam_inline_load is True
    config.options.clear()
    _configure_lifecycle_adapter(
        adapter, None, None, Mock(), config, ValidationOptions(), VerbositySettings(), "native"
    )
    assert adapter.allow_greybeam_inline_load is False


@pytest.mark.parametrize("context_flag", ["_validating_database", "dry_run", "dry_run_mode"])
@pytest.mark.parametrize("force_recreate", [False, True])
def test_greybeam_read_only_context_does_not_decide_reuse(context_flag, force_recreate) -> None:
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com", force_recreate=force_recreate)
    setattr(adapter, context_flag, True)
    with patch.object(adapter, "check_database_exists") as exists:
        adapter.handle_existing_database()
    exists.assert_not_called()
    assert adapter.database_was_reused is False
    assert not getattr(adapter, "_existing_db_decided", False)
    with pytest.raises(ConfigurationError):
        adapter._setup_fresh_database_phases(Mock(), Mock(), None)
    with pytest.raises(ConfigurationError):
        adapter._remove_database(False, "")


class _TPCHSmokeBenchmark:
    def get_schema(self):
        return {"orders": {"columns": []}}


@pytest.mark.parametrize("allow_inline_load,row_count", [(False, 1_500_000), (True, 1_500_000), (False, 0)])
def test_greybeam_query_only_real_validation_smoke(
    snowflake_dependencies, monkeypatch, allow_inline_load, row_count
) -> None:
    monkeypatch.setenv("BENCHBOX_I_UNDERSTAND_GREYBEAM_LOAD", "1" if allow_inline_load else "")
    adapter = _adapter(gateway="greybeam", gateway_host="gw.example.com", allow_greybeam_inline_load=allow_inline_load)
    adapter.benchmark_instance = _TPCHSmokeBenchmark()
    adapter.scale_factor = 1
    statements = []
    validation_connections = []

    def connect(**kwargs):
        validation_connections.append(getattr(adapter, "_validating_database", False))
        connection = Mock(spec=["cursor", "close"])
        cursor = Mock(spec=["execute", "fetchone", "fetchall", "close"])
        connection.cursor.return_value = cursor

        def execute(sql, *args):
            normalized = " ".join(sql.upper().split())
            statements.append(normalized)
            if "BENCHBOX_TUNING_METADATA" in normalized:
                raise RuntimeError("BENCHBOX_TUNING_METADATA does not exist")
            if normalized == "SHOW DATABASES":
                rows = [(None, "DB")]
            elif "FROM INFORMATION_SCHEMA.TABLES" in normalized:
                rows = [("ORDERS", "BASE TABLE", "NO", None)]
            elif normalized == "SELECT CURRENT_VERSION()":
                rows = [("mock-version",)]
            elif normalized == "SELECT COUNT(*) FROM ORDERS":
                rows = [(row_count,)]
            elif normalized.startswith("ALTER SESSION SET QUERY_TAG") or "QUERY_HISTORY" in normalized:
                rows = []
            else:
                raise AssertionError(f"Unexpected SQL in query-only smoke: {sql}")
            cursor.fetchone.return_value = rows[0] if rows else None
            cursor.fetchall.return_value = rows
            return cursor

        cursor.execute.side_effect = execute
        return connection

    snowflake_dependencies.connector.connect.side_effect = connect
    with patch.object(adapter, "reset_database_in_place") as reset, patch.object(adapter, "drop_database") as drop:
        if row_count:
            connection = adapter.create_connection()
            assert adapter.database_was_reused is True
            result = adapter.execute_query(connection, "SELECT COUNT(*) FROM orders", "smoke")
            assert result["status"] == "SUCCESS"
            assert result["first_row"] == (row_count,)
            adapter.close_connection(connection)
        else:
            with pytest.raises(ConfigurationError, match="replica"):
                adapter.create_connection()
        reset.assert_not_called()
        drop.assert_not_called()
    assert validation_connections.count(True) == 2
    assert any(statement.startswith("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES") for statement in statements)
    assert "SELECT COUNT(*) FROM ORDERS" in statements
    assert not any(
        sql.startswith(("CREATE ", "DROP ", "TRUNCATE ", "INSERT ", "UPDATE ", "DELETE ")) for sql in statements
    )


class _Cursor:
    def __init__(
        self,
        answers: dict[str, object],
        fail: set[str] | None = None,
        warehouse_columns: tuple[str, ...] | None = None,
    ) -> None:
        self.answers = answers
        self.fail = fail or set()
        self.warehouse_columns = warehouse_columns or SHOW_WAREHOUSES_COLUMNS
        self.current: object = None
        self.description: list[tuple[str]] | None = None
        self.statements: list[str] = []

    def execute(self, sql: str, *args):
        self.statements.append(sql)
        for needle in self.fail:
            if needle in sql:
                raise RuntimeError("synthetic gateway failure")
        self.current = next((value for key, value in self.answers.items() if key in sql), None)
        self.description = None
        if "SHOW WAREHOUSES" in sql and isinstance(self.current, list) and self.current:
            self.description = [(name,) for name in self.warehouse_columns[: len(self.current[0])]]
        return self

    def fetchone(self):
        rows = self.current if isinstance(self.current, list) else []
        return rows[0] if rows else None

    def fetchall(self):
        return self.current if isinstance(self.current, list) else []

    def close(self) -> None:
        pass


def _connection(answers: dict[str, object], fail: set[str] | None = None) -> Mock:
    connection = Mock()
    connection.cursor.return_value = _Cursor(answers, fail)
    return connection


FULL_WAREHOUSE_ROW = tuple("WH" if name == "name" else f"c_{name}" for name in SHOW_WAREHOUSES_COLUMNS)
HEALTHY_ANSWERS = {
    "current_version()": [("8.1",)],
    "CURRENT_REGION()": [("AWS_US_EAST_1",)],
    "SHOW WAREHOUSES": [FULL_WAREHOUSE_ROW],
    "current_account_name()": [("acct", "org")],
}


def _gateway_bundle(adapter: SnowflakeAdapter) -> dict:
    from benchbox.core.results.execution_variant import platform_info_bundle

    return platform_info_bundle("Snowflake", adapter.get_platform_info())


def test_gateway_platform_info_records_connection_without_remote_host() -> None:
    info = _adapter(gateway="custom", gateway_host="gw.example.com", gateway_port=8443).get_platform_info()
    assert info["configuration"]["gateway_connection"] == {"protocol": "https", "port": 8443}
    assert "gw.example.com" not in repr(info)


def test_loopback_gateway_host_is_recorded() -> None:
    info = _adapter(
        gateway="custom", gateway_host="127.0.0.1", gateway_port=8443, gateway_protocol="http"
    ).get_platform_info()
    assert info["configuration"]["gateway_connection"] == {"protocol": "http", "port": 8443, "host": "127.0.0.1"}


def test_gateway_platform_info_carries_default_engine_receipt() -> None:
    info = _gateway_adapter().get_platform_info()
    receipt = info["execution_engine"]
    assert receipt["requested"] == "default"
    assert receipt["applied"] is None
    assert receipt["resolution"] == "platform_default"
    assert receipt["observed"] == "not_captured"
    assert receipt["observed_source"] == "none"


def test_native_platform_info_has_no_gateway_adjuncts() -> None:
    info = _adapter().get_platform_info()
    assert "gateway_connection" not in info["configuration"]
    assert "cache_control" not in info["configuration"]


def test_gateway_query_result_defaults_engine_to_unknown_and_native_does_not() -> None:
    for adapter, expected in ((_gateway_adapter(), "unknown"), (_adapter(), None)):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.sfqid = "sf-id-1"
        cursor.fetchone.return_value = ("sf-id-1", 10, 9, 1, 100, 5, 0.1, "MEDIUM", 1)
        cursor.fetchall.return_value = [(1,)]
        result = adapter.execute_query(connection, "SELECT 1", "Q1")
        assert result["status"] == "SUCCESS"
        assert result.get("execution_engine") == expected


def test_gateway_run_is_excluded_from_native_baseline_set() -> None:
    from benchbox.core.results.execution_variant import variants_comparable

    native = _gateway_bundle(_adapter())
    gateway = _gateway_bundle(_gateway_adapter())
    other_gateway = _gateway_bundle(_adapter(gateway="espresso", gateway_host="gw.example.com"))
    assert variants_comparable(native, native)
    assert variants_comparable(gateway, gateway)
    assert not variants_comparable(native, gateway)
    assert not variants_comparable(gateway, native)
    assert not variants_comparable(gateway, other_gateway)


def test_gateway_run_is_excluded_from_regression_baseline(tmp_path: Path) -> None:
    import json

    from benchbox.core.results.analytics import _load_regression_runs

    def write(name: str, adapter: SnowflakeAdapter, stamp: str) -> Path:
        info = adapter.get_platform_info()
        bundle = _gateway_bundle(adapter)
        bundle["platform"]["gateway"] = info.get("gateway", {})
        bundle["run"] = {"timestamp": stamp}
        bundle["benchmark"] = {"id": "tpch", "scale_factor": 0.01}
        bundle["queries"] = [{"run_type": "measurement", "id": "Q1", "ms": 100.0}]
        path = tmp_path / name
        path.write_text(json.dumps(bundle))
        return path

    paths = [
        write("a_native.json", _adapter(), "2026-10-10T10:00:00Z"),
        write("b_gateway.json", _gateway_adapter(), "2026-10-11T10:00:00Z"),
        write("c_native.json", _adapter(), "2026-10-12T10:00:00Z"),
    ]
    runs, other = _load_regression_runs(paths, None, None, 5)
    assert [run["file"] for run in runs] == ["a_native.json", "c_native.json"]
    assert other == ["b_gateway.json"]


def test_gateway_cost_is_not_comparable_and_native_cost_is_unaffected(monkeypatch) -> None:
    from benchbox.core.cost.integration import add_cost_estimation_to_results
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    monkeypatch.setattr("benchbox.core.cost.calculator.get_pricing_age_days", lambda table=None: 1)

    def priced(adapter: SnowflakeAdapter):
        info = adapter.get_platform_info()
        info.update({"platform_type": "snowflake", "edition": "standard", "region": "us-east-1"})
        results = make_benchmark_results(
            benchmark_name="TPC-H",
            platform="snowflake",
            scale_factor=1,
            platform_info=info,
            query_results=[{"query_id": "Q1", "execution_time": 1.5, "resource_usage": {"credits_used": 0.5}}],
        )
        return add_cost_estimation_to_results(results)

    gateway = priced(_gateway_adapter())
    assert gateway.cost_summary["normalized_cost"]["cost_status"] == "not_comparable_gateway"
    assert gateway.cost_summary["normalized_cost"]["normalized_cost_usd"] is None
    assert gateway.cost_summary["normalized_cost"]["cost_usd"] is None
    assert gateway.query_results[0].get("cost") is None

    native = priced(_adapter())
    assert native.cost_summary["normalized_cost"]["cost_status"] != "not_comparable_gateway"


def test_gateway_get_platform_info_degrades_on_empty_and_truncated_rows() -> None:
    adapter = _gateway_adapter()
    healthy = adapter.get_platform_info(_connection(HEALTHY_ANSWERS))
    assert "metadata_degraded" not in healthy
    assert healthy["cloud_region"] == "AWS_US_EAST_1"

    for answers in (
        {**HEALTHY_ANSWERS, "SHOW WAREHOUSES": [("WH", "STARTED")]},
        {**HEALTHY_ANSWERS, "SHOW WAREHOUSES": []},
        {**HEALTHY_ANSWERS, "CURRENT_REGION()": []},
        {**HEALTHY_ANSWERS, "CURRENT_REGION()": [()]},
        {**HEALTHY_ANSWERS, "current_account_name()": [("acct",)]},
        {**HEALTHY_ANSWERS, "current_version()": [()]},
    ):
        info = adapter.get_platform_info(_connection(answers))
        assert info["metadata_degraded"] is True
        assert info["gateway"] == {"name": "custom", "routed": True}


def test_gateway_get_platform_info_degrades_when_probe_raises() -> None:
    info = _gateway_adapter().get_platform_info(_connection(HEALTHY_ANSWERS, fail={"SHOW WAREHOUSES"}))
    assert info["metadata_degraded"] is True
    assert info["compute_configuration"]["metadata_collection_status"] == "unavailable"


@pytest.mark.parametrize(
    "answers",
    [
        {"CURRENT_VERSION()": [()]},
        {"CURRENT_VERSION()": [("8.1",)], "CURRENT_USER()": [("u", "r")]},
        {"CURRENT_VERSION()": [("8.1",)], "CURRENT_USER()": [tuple("abcdefg")], "SHOW WAREHOUSES": [("WH",)]},
        {
            "CURRENT_VERSION()": [("8.1",)],
            "CURRENT_USER()": [tuple("abcdefg")],
            "SHOW WAREHOUSES": [tuple(f"c{i}" for i in range(23))],
            "INFORMATION_SCHEMA.TABLES": [("T1", 1)],
        },
    ],
)
def test_platform_metadata_probe_never_raises_on_truncated_rows(answers: dict) -> None:
    metadata = _gateway_adapter()._get_platform_metadata(_connection(answers))
    assert metadata["metadata_degraded"] is True
    assert "metadata_error" not in metadata


def test_platform_metadata_probe_healthy_rows_are_not_degraded() -> None:
    answers = {
        "CURRENT_VERSION()": [("8.1",)],
        "CURRENT_USER()": [tuple("abcdefg")],
        "SHOW WAREHOUSES": [FULL_WAREHOUSE_ROW],
        "INFORMATION_SCHEMA.TABLES": [("T1", 1, 2, 3, None, None, None)],
    }
    metadata = _adapter()._get_platform_metadata(_connection(answers))
    assert "metadata_degraded" not in metadata
    assert metadata["warehouse_info"]["name"] == "WH"
    assert metadata["warehouse_info"]["scaling_policy"] == "c_scaling_policy"
    assert metadata["warehouse_info"]["auto_suspend"] == "c_auto_suspend"
    assert metadata["warehouse_info"]["comment"] == "c_comment"
    assert metadata["tables"][0]["table_name"] == "T1"


def _metadata_for_warehouse_columns(columns: tuple[str, ...]) -> dict:
    row = tuple("WH" if name == "name" else f"v_{name}" for name in columns)
    answers = {
        "CURRENT_VERSION()": [("8.1",)],
        "CURRENT_USER()": [tuple("abcdefg")],
        "SHOW WAREHOUSES": [row],
        "INFORMATION_SCHEMA.TABLES": [("T1", 1, 2, 3, None, None, None)],
    }
    connection = Mock()
    connection.cursor.return_value = _Cursor(answers, warehouse_columns=columns)
    return _adapter()._get_platform_metadata(connection)


def test_platform_metadata_warehouse_info_survives_inserted_column() -> None:
    columns = list(SHOW_WAREHOUSES_COLUMNS)
    columns.insert(3, "new_snowflake_column")
    columns.insert(20, "another_new_column")

    metadata = _metadata_for_warehouse_columns(tuple(columns))

    assert "metadata_degraded" not in metadata
    assert metadata["warehouse_info"]["name"] == "WH"
    assert metadata["warehouse_info"]["size"] == "v_size"
    assert metadata["warehouse_info"]["auto_suspend"] == "v_auto_suspend"
    assert metadata["warehouse_info"]["comment"] == "v_comment"
    assert metadata["warehouse_info"]["scaling_policy"] == "v_scaling_policy"
    assert "new_snowflake_column" not in metadata["warehouse_info"]


def test_platform_metadata_warehouse_info_records_none_for_absent_column() -> None:
    columns = tuple(name for name in SHOW_WAREHOUSES_COLUMNS if name != "scaling_policy")

    metadata = _metadata_for_warehouse_columns(columns)

    assert metadata["warehouse_info"]["scaling_policy"] is None
    assert metadata["warehouse_info"]["owner"] == "v_owner"
    assert metadata["metadata_degraded"] is True


def test_platform_metadata_probe_failure_is_degraded() -> None:
    metadata = _gateway_adapter()._get_platform_metadata(_connection({}, fail={"CURRENT_VERSION"}))
    assert metadata["metadata_degraded"] is True
    assert "metadata_error" in metadata


def test_gateway_normalized_metadata_reports_unverified_gateway_cache() -> None:
    adapter = _gateway_adapter()
    adapter._cache_control_receipt = {
        "validated": True,
        "cache_disabled": True,
        "settings": {"USE_CACHED_RESULT": "FALSE"},
        "warnings": [],
        "errors": [],
    }
    cache = adapter.get_normalized_result_metadata()["platform_compute"]["cache_control"]
    assert cache["snowflake_result_cache"] == "disabled"
    assert cache["gateway_cache"] == "unverified"
    assert cache["warm_run_metrics"] == "cache_unverified"
    assert cache["validated"] is True
    assert cache["cache_disabled"] is True


def test_gateway_cache_receipt_without_validation_stays_unvalidated() -> None:
    cache = _gateway_adapter().get_normalized_result_metadata()["platform_compute"]["cache_control"]
    assert cache["snowflake_result_cache"] == "unvalidated"
    assert cache["validated"] is False
    assert cache["gateway_cache"] == "unverified"


def test_native_normalized_metadata_has_no_gateway_cache_field() -> None:
    adapter = _adapter()
    adapter._cache_control_receipt = {"validated": True, "cache_disabled": True, "settings": {}}
    cache = adapter.get_normalized_result_metadata()["platform_compute"]["cache_control"]
    assert "gateway_cache" not in cache


class _LoopbackGateway:
    def __init__(self) -> None:
        import socketserver
        import threading

        self.handshakes: list[dict] = []
        self.statements: list[str] = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                import json

                for line in self.rfile:
                    message = json.loads(line)
                    if message["op"] == "hello":
                        outer.handshakes.append(message["params"])
                        reply = {"ok": True}
                    else:
                        outer.statements.append(message["sql"])
                        reply = {"rows": outer.rows_for(message["sql"])}
                    self.wfile.write((json.dumps(reply) + "\n").encode())

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @staticmethod
    def rows_for(sql: str) -> list:
        if "SHOW PARAMETERS LIKE 'USE_CACHED_RESULT'" in sql:
            return [["USE_CACHED_RESULT", "FALSE"]]
        return [[1]]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _GatewayCursor:
    sfqid = "sf-loopback-1"

    def __init__(self, stream) -> None:
        self.stream = stream
        self.rows: list = []

    def _call(self, payload: dict) -> dict:
        import json

        self.stream.write((json.dumps(payload) + "\n").encode())
        self.stream.flush()
        return json.loads(self.stream.readline())

    def execute(self, sql: str, *args):
        self.rows = self._call({"op": "sql", "sql": sql})["rows"]
        return self

    def fetchone(self):
        return tuple(self.rows[0]) if self.rows else None

    def fetchall(self):
        return [tuple(row) for row in self.rows]

    def close(self) -> None:
        pass


@pytest.fixture
def loopback_gateway():
    gateway = _LoopbackGateway()
    yield gateway
    gateway.close()


def _dial(params: dict):
    import json
    import socket

    sock = socket.create_connection((params["host"], params["port"]), timeout=5)
    stream = sock.makefile("rwb")
    stream.write((json.dumps({"op": "hello", "params": {"host": params["host"]}}) + "\n").encode())
    stream.flush()
    stream.readline()
    connection = Mock()
    connection.cursor.side_effect = lambda: _GatewayCursor(stream)
    connection.close = sock.close
    return connection


def test_mock_gateway_handshake_tag_preservation_and_receipt_parsing(snowflake_dependencies, loopback_gateway) -> None:
    snowflake_dependencies.connector.connect.side_effect = lambda **params: _dial(params)
    adapter = _adapter(
        gateway="custom",
        gateway_host="127.0.0.1",
        gateway_port=loopback_gateway.port,
        gateway_protocol="http",
    )

    connection = adapter._create_admin_connection()
    try:
        assert loopback_gateway.handshakes == [{"host": "127.0.0.1"}]
        connect_kwargs = snowflake_dependencies.connector.connect.call_args[1]
        assert connect_kwargs["port"] == loopback_gateway.port
        assert connect_kwargs["protocol"] == "http"

        tag = adapter._format_query_tag("Q1")
        adapter.execute_query(connection, "SELECT 1", "Q1", validate_row_count=False)
        assert f"ALTER SESSION SET QUERY_TAG = '{tag}'" in loopback_gateway.statements
        assert "SELECT 1" in loopback_gateway.statements

        receipt = adapter.validate_session_cache_control(connection)
        assert receipt["validated"] is True
        assert receipt["cache_disabled"] is True
        assert receipt["settings"] == {"USE_CACHED_RESULT": "FALSE"}

        adapter._cache_control_receipt = receipt
        cache = adapter.get_normalized_result_metadata()["platform_compute"]["cache_control"]
        assert cache["snowflake_result_cache"] == "disabled"
        assert cache["gateway_cache"] == "unverified"
    finally:
        connection.close()


def test_mock_gateway_fixture_binds_loopback_only(loopback_gateway) -> None:
    assert loopback_gateway.server.server_address[0] == "127.0.0.1"
    assert loopback_gateway.port > 0


def _connector_major(monkeypatch, major: int) -> None:
    monkeypatch.setattr("benchbox.platforms.snowflake._connector_major_version", lambda: major)


@pytest.mark.parametrize(
    ("option", "expected"),
    [
        ({"gateway_ocsp_fail_open": True}, "ADVISORY"),
        ({"gateway_ocsp_fail_open": False}, "ENABLED"),
        ({"allow_insecure_gateway": True}, "DISABLED"),
        ({"gateway_ocsp_fail_open": True, "allow_insecure_gateway": True}, "DISABLED"),
        ({"gateway_ocsp_fail_open": False, "allow_insecure_gateway": True}, "DISABLED"),
    ],
)
def test_connector_5_maps_revocation_options_to_crl_check_mode(option, expected, monkeypatch) -> None:
    _connector_major(monkeypatch, 5)
    monkeypatch.setenv(INSECURE_GATEWAY_ENV, "1")
    params = _adapter(gateway="custom", gateway_host="gw.example.com", **option)._connect_params(
        {}, include_database=False
    )
    assert params["crl_check_mode"] == expected
    assert not {"ocsp_fail_open", "disable_ocsp_checks", "insecure_mode"} & set(params)


def test_connector_5_passes_no_revocation_setting_by_default(monkeypatch) -> None:
    _connector_major(monkeypatch, 5)
    params = _adapter(gateway="custom", gateway_host="gw.example.com")._connect_params({}, include_database=False)
    assert not {
        "crl_check_mode",
        "ocsp_fail_open",
        "disable_ocsp_checks",
        "insecure_mode",
        "extra_root_store_path",
    } & set(params)


def test_connector_5_passes_ca_bundle_without_environment(tmp_path: Path, monkeypatch) -> None:
    _connector_major(monkeypatch, 5)
    bundle = tmp_path / "ca.pem"
    bundle.write_text("mock-ca", encoding="utf-8")
    adapter = _adapter(gateway="custom", gateway_host="gw.example.com", gateway_ca_bundle=str(bundle))
    assert adapter._connect_params({}, include_database=False)["extra_root_store_path"] == str(bundle)


def test_connector_below_5_keeps_ocsp_parameters(monkeypatch) -> None:
    _connector_major(monkeypatch, 4)
    monkeypatch.setenv(INSECURE_GATEWAY_ENV, "1")
    adapter = _adapter(
        gateway="custom", gateway_host="gw.example.com", gateway_ocsp_fail_open=False, allow_insecure_gateway=True
    )
    params = adapter._connect_params({}, include_database=False)
    assert params["ocsp_fail_open"] is False
    assert params["disable_ocsp_checks"] is True
    assert not {"crl_check_mode", "extra_root_store_path"} & set(params)
