from __future__ import annotations

from typing import Any

from packaging.version import InvalidVersion, Version

from .base.config_utils import make_platform_config_builder
from .gizmosql import _CONNECTION_FIELDS, DuckDBADBCAdapter

HARDCHARGER_DEFAULT_PORT = 31337
HARDCHARGER_MIN_VERSION = Version(version="2.15.0")


class HardchargerAdapter(DuckDBADBCAdapter):
    platform_key = "hardcharger"
    default_port = HARDCHARGER_DEFAULT_PORT
    server_metadata_fields = ("cluster_enabled", "distribution")
    display_name = "Hardcharger"
    driver_distribution = "adbc-driver-hardcharger"
    timing_basis = "client_observed_chargewire"

    @staticmethod
    def _load_driver() -> Any:
        try:
            from adbc_driver_hardcharger import dbapi
        except ImportError as exc:
            raise ImportError("Install the Hardcharger ADBC driver with uv add 'benchbox[hardcharger]'") from exc
        return dbapi

    def _validate_configuration(self) -> None:
        super()._validate_configuration()
        if any(char in self.host for char in "/?#@\\%") or any(char.isspace() for char in self.host):
            raise ValueError("Provide a Hardcharger hostname or IP address without URI options or credentials")
        if not 1 <= self.port <= 65535:
            raise ValueError("Hardcharger port must be between 1 and 65535")

    @property
    def uri(self) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"hardcharger://{host}:{self.port}" + ("" if self.tls else "?tls=false")

    def _open_client(self, *, autocommit: bool) -> Any:
        driver = self._driver or self._load_driver()
        return driver.connect(
            uri=self.uri,
            username=self.username,
            password=self.password,
            access_token=self.auth_token,
            tls_skip_verify=self.tls_skip_verify,
            tls_root_certs=self.tls_ca_cert,
            autocommit=autocommit,
        )

    def _server_identity(self, connection: Any) -> dict[str, Any]:
        try:
            server, engine = self._first_row(connection=connection, sql="SELECT HARDCHARGER_VERSION(), version()")
            parsed = Version(version=str(server))
        except InvalidVersion:
            raise ValueError("Hardcharger returned an invalid version") from None
        except Exception as exc:
            raise RuntimeError(
                f"Unable to identify the Hardcharger server ({self._redact(text=str(exc))[:200]})"
            ) from None
        if parsed < HARDCHARGER_MIN_VERSION:
            raise ValueError(f"BenchBox requires Hardcharger {HARDCHARGER_MIN_VERSION} or newer, found {parsed}")
        settings = dict(
            self._all_rows(
                connection=connection,
                sql="SELECT name, value FROM hardcharger_settings() "
                "WHERE name IN ('hardcharger.cluster_enabled', 'hardcharger.distribution')",
            )
        )
        cluster = settings.get("hardcharger.cluster_enabled")
        return {
            "hardcharger_version": str(parsed),
            "backend": "hardcharger",
            "duckdb_version": str(engine).lstrip("v"),
            "cluster_enabled": None if cluster is None else str(cluster).lower() == "true",
            "distribution": settings.get("hardcharger.distribution"),
        }


_build_hardcharger_config = make_platform_config_builder(
    platform_type=HardchargerAdapter.platform_key,
    module_name=__name__,
    default_display_name=HardchargerAdapter.display_name,
    default_driver_package=HardchargerAdapter.driver_distribution,
    platform_fields=_CONNECTION_FIELDS,
    field_defaults={"host": "localhost", "port": HARDCHARGER_DEFAULT_PORT},
    consume_explicit_options=True,
)
