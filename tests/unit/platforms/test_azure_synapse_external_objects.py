from __future__ import annotations

import json
import logging
import re
from unittest.mock import patch

import pytest

from benchbox.core.flightdata.schema import FLIGHT_SCHEMA
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base.dataset_upload import MARKER_FILENAME
from tests.unit.platforms._object_store import ObjectStore

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SOURCE = "abfss://benchbox@benchboxacct.dfs.core.windows.net"
OLD_SOURCE = "BENCHBOX_EXTERNAL_SOURCE_0A0A0A0A"
OLD_CREDENTIAL = "BENCHBOX_EXTERNAL_SAS_CRED_0B0B0B0B"
SECRET = "sv=2025-01-01&sig=topsecret"


class CatalogCursor:
    def __init__(self) -> None:
        self.credentials: dict[str, int] = {}
        self.sources: dict[str, int | None] = {}
        self.ages_in_hours: dict[str, float | None] = {}
        self.tables: dict[str, str] = {}
        self.control = True
        self.denied: str | None = None
        self.statements: list[str] = []
        self.rows: list[tuple] = []

    def add_credential(self, name: str, age_in_hours: float | None = 0) -> None:
        self.credentials.setdefault(name, len(self.credentials) + 100)
        self.ages_in_hours.setdefault(name, age_in_hours)

    def add_source(self, name: str, credential: str | None) -> None:
        self.sources.setdefault(name, self.credentials[credential] if credential else None)

    def execute(self, sql: str, *params: object) -> None:
        self.statements.append(sql)
        if self.denied and self.denied in sql:
            raise RuntimeError("The SELECT permission was denied on the object")
        text = " ".join(sql.split())
        self.rows = []
        if "sys.fn_my_permissions" in text:
            self.rows = [("CONTROL",)] if self.control else []
        elif match := re.search(r"CREATE DATABASE SCOPED CREDENTIAL \[(\w+)\]", text):
            self.add_credential(match[1])
        elif match := re.search(r"CREATE EXTERNAL DATA SOURCE \[(\w+)\]", text):
            credential = re.search(r"CREDENTIAL = \[(\w+)\]", text)
            self.add_source(match[1], credential[1] if credential else None)
        elif match := re.search(r"CREATE EXTERNAL TABLE \[dbo\]\.\[(\w+)\].*DATA_SOURCE = \[(\w+)\]", text):
            assert match[2] in self.sources, "Invalid object name for the external data source"
            self.tables[match[1]] = match[2]
        elif match := re.fullmatch(r"DROP EXTERNAL TABLE \[dbo\]\.\[(\w+)\]", text):
            del self.tables[match[1]]
        elif match := re.fullmatch(r"DROP EXTERNAL DATA SOURCE \[(\w+)\]", text):
            assert match[1] not in self.tables.values()
            del self.sources[match[1]]
        elif match := re.fullmatch(r"DROP DATABASE SCOPED CREDENTIAL \[(\w+)\]", text):
            assert self.credentials[match[1]] not in self.sources.values()
            del self.credentials[match[1]]
        elif text.startswith("DROP "):
            raise AssertionError(f"unsupported statement: {text}")
        elif text.startswith("SELECT t.name, s.location"):
            self.rows = [
                (name, SOURCE, f"/benchbox-data/datasets/0123456789abcdef/{name}/", "PARQUET", source, 0.0)
                for name, source in self.tables.items()
            ]
        elif text.startswith("SELECT t.name, c.name"):
            self.rows = [(name, "o_orderkey", "bigint", 8, 19, 0, None) for name in self.tables]
        elif "DATABASEPROPERTYEX" in text:
            self.rows = [("SQL_Latin1_General_CP1_CI_AS",)]
        elif "LEFT JOIN sys.external_tables" in text:
            self.rows = [
                (name, credential, sum(source == name for source in self.tables.values()))
                for name, credential in self.sources.items()
            ]
        elif text.startswith("SELECT name, credential_id") and "sys.database_scoped_credentials" in text:
            assert "create_date < DATEADD(hour, -24, GETDATE())" in text
            self.rows = [
                (name, credential, int((age := self.ages_in_hours[name]) is not None and age > 24))
                for name, credential in self.credentials.items()
            ]
        elif text.startswith("SELECT COUNT(*)"):
            self.rows = [(1,)]

    def fetchall(self) -> list[tuple]:
        return self.rows

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

    def close(self) -> None:
        pass


class Connection:
    def __init__(self, catalog: CatalogCursor) -> None:
        self.catalog = catalog

    def cursor(self) -> CatalogCursor:
        return self.catalog


class Benchmark:
    name = "tpch"

    def __init__(self, path) -> None:
        self.tables = {"orders": [path]}

    def get_schema(self) -> dict:
        return {"orders": {"columns": [{"name": "o_orderkey", "type": "BIGINT"}]}}


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.azure_synapse.pyodbc", object())
    monkeypatch.setattr(
        "benchbox.platforms.azure_synapse.check_platform_dependencies", lambda platform, packages=None: (True, [])
    )
    return AzureSynapseAdapter(
        server="test.sql.azuresynapse.net",
        database="testdb",
        schema="dbo",
        username="admin",
        password="secret",
        storage_account="benchboxacct",
        container="benchbox",
        storage_sas_token=SECRET,
    )


def load(adapter, catalog, tmp_path, during_upload=lambda: None) -> dict:
    parquet = tmp_path / "orders.parquet"
    parquet.write_bytes(b"PAR1")

    def upload(*_args) -> dict[str, str]:
        during_upload()
        return {"orders": "/benchbox-data/datasets/new/orders/"}

    store = ObjectStore()
    folder = "box/benchbox-data/datasets/0123456789abcdef"
    store.put(
        f"{folder}/{MARKER_FILENAME}",
        json.dumps(
            {
                "version": 1,
                "fingerprint": "0123456789abcdef",
                "benchmark": "tpch",
                "tables": {"orders": {"files": {}}},
            }
        ).encode(),
    )
    with (
        patch.object(adapter, "refuse_to_replace_real_tables"),
        patch.object(adapter, "_upload_external_tables", side_effect=upload),
        patch.object(adapter, "_blob_container_client", return_value=store),
    ):
        stats, _, _ = adapter.create_external_tables(Benchmark(parquet), Connection(catalog), tmp_path)
    return stats


def rotated(age_in_hours: float | None = 48) -> CatalogCursor:
    catalog = CatalogCursor()
    catalog.add_credential(OLD_CREDENTIAL, age_in_hours)
    catalog.add_source(OLD_SOURCE, OLD_CREDENTIAL)
    catalog.tables["orders"] = OLD_SOURCE
    return catalog


def test_every_flightdata_text_column_has_a_length() -> None:
    types = {
        AzureSynapseAdapter._map_external_column_type(column["type"])
        for table in FLIGHT_SCHEMA.values()
        for column in table["columns"].values()
    }
    assert not types & {"VARCHAR", "CHAR"}


@pytest.mark.parametrize("declared", ["varchar", "CHAR", "Character", "character varying"])
def test_unsized_text_gets_a_length(declared) -> None:
    assert AzureSynapseAdapter._map_external_column_type(declared) == "VARCHAR(8000)"


@pytest.mark.parametrize("declared", ["VARCHAR(25)", "CHAR(1)", "DECIMAL(15,2)"])
def test_sized_types_are_unchanged(declared) -> None:
    assert AzureSynapseAdapter._map_external_column_type(declared) == declared


def test_first_load_issues_no_drop(adapter, tmp_path) -> None:
    catalog = CatalogCursor()

    assert load(adapter, catalog, tmp_path) == {"orders": 1}

    assert not [sql for sql in catalog.statements if "DROP" in sql]


def test_key_rotation_removes_the_old_source_and_credential(adapter, tmp_path) -> None:
    catalog = rotated()

    load(adapter, catalog, tmp_path)

    assert OLD_SOURCE not in catalog.sources
    assert OLD_CREDENTIAL not in catalog.credentials
    assert len(catalog.sources) == len(catalog.credentials) == 1
    assert catalog.tables["orders"] in catalog.sources


def test_old_source_used_by_any_table_keeps_both(adapter, tmp_path) -> None:
    catalog = rotated()
    catalog.tables["other_schema_table"] = OLD_SOURCE

    load(adapter, catalog, tmp_path)

    assert OLD_SOURCE in catalog.sources
    assert OLD_CREDENTIAL in catalog.credentials


def test_credential_used_by_another_source_is_kept(adapter, tmp_path) -> None:
    catalog = rotated()
    catalog.add_source("user_source", OLD_CREDENTIAL)

    load(adapter, catalog, tmp_path)

    assert OLD_SOURCE not in catalog.sources
    assert OLD_CREDENTIAL in catalog.credentials


def test_unused_credential_without_a_source_is_removed(adapter, tmp_path) -> None:
    catalog = CatalogCursor()
    catalog.add_credential(OLD_CREDENTIAL, 48)

    load(adapter, catalog, tmp_path)

    assert OLD_CREDENTIAL not in catalog.credentials


@pytest.mark.parametrize("age_in_hours", [1, 23, None], ids=["new", "under a day", "no date"])
@pytest.mark.parametrize("control", [True, False], ids=["control", "no control"])
def test_recent_or_undated_objects_are_kept_without_a_warning(adapter, tmp_path, caplog, age_in_hours, control) -> None:
    catalog = rotated(age_in_hours)
    catalog.control = control

    with caplog.at_level(logging.WARNING):
        load(adapter, catalog, tmp_path)

    assert OLD_SOURCE in catalog.sources
    assert OLD_CREDENTIAL in catalog.credentials
    assert "DROP " not in caplog.text


def test_source_without_a_credential_is_kept(adapter, tmp_path) -> None:
    catalog = CatalogCursor()
    catalog.add_source(OLD_SOURCE, None)

    load(adapter, catalog, tmp_path)

    assert OLD_SOURCE in catalog.sources


def test_old_credential_used_by_the_current_new_source_is_kept(adapter, tmp_path) -> None:
    catalog = CatalogCursor()
    load(adapter, catalog, tmp_path)
    (credential,) = catalog.credentials
    catalog.ages_in_hours[credential] = 48
    catalog.tables.clear()
    catalog.sources.clear()

    load(adapter, catalog, tmp_path)

    assert credential in catalog.credentials
    assert len(catalog.sources) == 1


def test_load_survives_another_cleanup_removing_its_source_during_upload(adapter, tmp_path) -> None:
    catalog = CatalogCursor()
    load(adapter, catalog, tmp_path)
    catalog.tables.clear()

    def parallel_cleanup() -> None:
        catalog.sources.clear()
        catalog.credentials.clear()

    assert load(adapter, catalog, tmp_path, during_upload=parallel_cleanup) == {"orders": 1}
    assert catalog.tables["orders"] in catalog.sources


@pytest.mark.parametrize(
    ("source", "credential"),
    [
        ("BENCHBOX_EXTERNAL_SOURCE_0A0A0A0A_OLD", "BENCHBOX_EXTERNAL_SAS_CRED_MINE"),
        ("benchbox_external_source_0a0a0a0a", "BENCHBOX_EXTERNAL_KEY_CRED_0B0B0B0B1"),
        ("team_source", "team_credential"),
    ],
)
def test_names_not_in_benchbox_form_are_kept(adapter, tmp_path, source, credential) -> None:
    catalog = CatalogCursor()
    catalog.add_credential(credential)
    catalog.add_source(source, credential)

    load(adapter, catalog, tmp_path)

    assert source in catalog.sources
    assert credential in catalog.credentials


@pytest.mark.parametrize(
    "denied",
    ["sys.fn_my_permissions", "LEFT JOIN sys.external_tables", "SELECT name, credential_id"],
)
def test_denied_catalog_lookup_drops_nothing(adapter, tmp_path, caplog, denied) -> None:
    catalog = rotated()
    del catalog.tables["orders"]
    catalog.denied = denied

    with caplog.at_level(logging.WARNING):
        assert load(adapter, catalog, tmp_path) == {"orders": 1}

    assert OLD_SOURCE in catalog.sources
    assert OLD_CREDENTIAL in catalog.credentials
    assert "DROP EXTERNAL DATA SOURCE" in caplog.text
    assert "DROP DATABASE SCOPED CREDENTIAL" in caplog.text
    assert "topsecret" not in caplog.text


def test_without_control_permission_nothing_is_dropped_and_commands_are_logged(adapter, tmp_path, caplog) -> None:
    catalog = rotated()
    catalog.control = False

    with caplog.at_level(logging.WARNING):
        load(adapter, catalog, tmp_path)

    assert OLD_SOURCE in catalog.sources
    assert OLD_CREDENTIAL in catalog.credentials
    assert f"DROP EXTERNAL DATA SOURCE [{OLD_SOURCE}]" in caplog.text
    assert f"DROP DATABASE SCOPED CREDENTIAL [{OLD_CREDENTIAL}]" in caplog.text
    assert "topsecret" not in caplog.text


def test_failed_drop_keeps_the_credential_and_the_load(adapter, tmp_path, caplog) -> None:
    catalog = rotated()
    catalog.denied = "DROP EXTERNAL DATA SOURCE"

    with caplog.at_level(logging.WARNING):
        assert load(adapter, catalog, tmp_path) == {"orders": 1}

    assert OLD_SOURCE in catalog.sources
    assert OLD_CREDENTIAL in catalog.credentials
    assert f"DROP EXTERNAL DATA SOURCE [{OLD_SOURCE}]" in caplog.text
