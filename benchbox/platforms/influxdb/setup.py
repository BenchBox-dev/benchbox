from __future__ import annotations

import logging
from typing import Any

from benchbox.core.deployment import select_adapter_deployment

from .client import InfluxDBConnection

logger = logging.getLogger(__name__)

DEFAULT_PORT_BY_MODE = {"core": 8181, "cloud": 443}


class InfluxDBSetupMixin:
    manual_drop_hint = "Delete the database manually via the InfluxDB UI, CLI, or management API"

    def _setup_connection_params(self, config: dict[str, Any]) -> None:
        self.host = config.get("host", "localhost")
        self.token = config.get("token")
        self.org = config.get("org")
        self.database = config.get("database", "benchbox")
        self.ssl = config.get("ssl", True)
        self.verify_ssl = config.get("verify_ssl") if config.get("verify_ssl") is not None else True
        self.ca_cert_path = config.get("ca_cert_path")
        self.mode = select_adapter_deployment("influxdb", config, "cloud")
        port = config.get("port")
        self.port = int(port) if port is not None else DEFAULT_PORT_BY_MODE.get(self.mode)

        if not self.token:
            logger.warning("No InfluxDB token provided. Set --token or INFLUXDB_TOKEN environment variable.")

    def create_connection(self, **connection_config) -> InfluxDBConnection:
        self.log_operation_start("InfluxDB connection", f"mode: {self.mode}")
        self.handle_existing_database(**connection_config)

        host = connection_config.get("host", self.host)
        port = connection_config.get("port", self.port)
        token = connection_config.get("token", self.token)
        database = connection_config.get("database", self.database)
        ssl = connection_config.get("ssl", self.ssl)
        org = connection_config.get("org", self.org)
        verify_ssl = connection_config.get("verify_ssl", self.verify_ssl)
        ca_cert_path = connection_config.get("ca_cert_path", self.ca_cert_path)

        try:
            connection = InfluxDBConnection(
                host=host,
                token=token,
                database=database,
                port=port,
                ssl=ssl,
                org=org,
                verify_ssl=verify_ssl,
                ca_cert_path=ca_cert_path,
            )
            connection.connect()
            if self.mode == "core":
                connection.ensure_database()

            if connection.test_connection():
                self.logger.info(f"Connected to InfluxDB at {host}:{port}")
            else:
                raise ConnectionError("Connection test failed")

            return connection

        except Exception as e:
            self.logger.error(f"Failed to connect to InfluxDB: {e}")
            raise

    def close_connection(self, connection: Any) -> None:
        try:
            if connection and hasattr(connection, "close"):
                connection.close()
        except Exception as e:
            self.logger.warning(f"Error closing connection: {e}")

    def handle_existing_database(self, **connection_config) -> None:
        self.fail_closed_on_force_recreate(
            platform_label="InfluxDB",
            database=connection_config.get("database", getattr(self, "database", None)),
            manual_hint=self.manual_drop_hint,
        )
        base_handler = getattr(super(), "handle_existing_database", None)
        if base_handler is not None:
            base_handler(**connection_config)

    def check_benchmark_tables_exist(self, **connection_config) -> bool | None:
        if getattr(self, "force_recreate", False):
            self.log_verbose("Force recreate enabled - treating as fresh database")
            return False

        benchmark = getattr(self, "benchmark", None) or getattr(self, "benchmark_instance", None)
        if benchmark is None:
            self.log_verbose("Benchmark not available - treating as fresh database")
            return False

        expected_tables = None
        table_resolver = getattr(self, "_get_expected_tables", None)
        if callable(table_resolver):
            expected_tables = table_resolver(benchmark)
        if not expected_tables:
            table_map = getattr(benchmark, "tables", None)
            if table_map and hasattr(table_map, "keys"):
                expected_tables = [str(table).lower() for table in table_map.keys()]
        if not expected_tables:
            self.log_verbose("Benchmark has no tables - treating as fresh database")
            return False

        host = connection_config.get("host", self.host)
        port = connection_config.get("port", self.port)
        token = connection_config.get("token", self.token)
        database = connection_config.get("database", self.database)
        ssl = connection_config.get("ssl", self.ssl)
        org = connection_config.get("org", self.org)
        verify_ssl = connection_config.get("verify_ssl", self.verify_ssl)
        ca_cert_path = connection_config.get("ca_cert_path", self.ca_cert_path)

        connection = None
        try:
            connection = InfluxDBConnection(
                host=host,
                token=token,
                database=database,
                port=port,
                ssl=ssl,
                org=org,
                verify_ssl=verify_ssl,
                ca_cert_path=ca_cert_path,
            )
            connection.connect()
            existing_tables = {str(table).lower() for table in self.get_tables(connection)}
            present = existing_tables.intersection(expected_tables)
            if benchmark.__class__.__name__ in {"TSBSDevOps", "TSBSDevOpsBenchmark"}:
                from benchbox.platforms.base.validation import excess_rows

                limits = benchmark.get_generation_stats()["rows"]
                for table in sorted(present & limits.keys()):
                    count = self.get_table_row_count(connection, table)
                    if count > limits[table]:
                        raise RuntimeError(f"Unexpected extra rows in {excess_rows(table, count, limits[table])}")
            else:
                self._check_stored_rows(connection, present)
        except Exception as e:
            raise RuntimeError(f"Could not check existing InfluxDB tables: {str(e) or type(e).__name__}") from e
        finally:
            if connection is not None:
                self.close_connection(connection)

        missing_tables = set(expected_tables) - existing_tables
        if missing_tables:
            self.log_verbose(
                f"Expected benchmark tables not found: {', '.join(sorted(missing_tables))} - treating as fresh database"
            )
            return False

        self.log_verbose(f"Found all {len(expected_tables)} expected benchmark tables - reusing database")
        return True

    def get_database_path(self, **connection_config) -> str | None:
        return None


__all__ = ["InfluxDBSetupMixin"]
