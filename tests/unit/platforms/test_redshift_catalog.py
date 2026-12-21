from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.platforms.redshift_catalog import prepare_iceberg_registration, publish_iceberg_registration

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_DATABASE = "dev_external"
_TABLE = "orders"
_ROOT = f"s3://bucket/staging/{_DATABASE}/{_TABLE}/"


class _GlueError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Glue:
    def __init__(self) -> None:
        self.current: dict[str, Any] | None = None
        self.archived: dict[str, dict[str, Any]] = {}
        self.lookup_error: _GlueError | None = None
        self.update_error: _GlueError | None = None
        self.update_members = {"VersionId", "SkipArchive"}
        self.meta = SimpleNamespace(service_model=SimpleNamespace(operation_model=self._operation_model))

    def _operation_model(self, operation: str) -> SimpleNamespace:
        assert operation == "UpdateTable"
        return SimpleNamespace(input_shape=SimpleNamespace(members=self.update_members))

    def get_table(self, *, DatabaseName: str, Name: str) -> dict[str, Any]:
        assert (DatabaseName, Name) == (_DATABASE, _TABLE)
        if self.lookup_error is not None:
            raise self.lookup_error
        if self.current is None:
            raise _GlueError("EntityNotFoundException")
        return {"Table": deepcopy(self.current)}

    def create_table(self, *, DatabaseName: str, TableInput: dict[str, Any]) -> None:
        assert (DatabaseName, TableInput["Name"]) == (_DATABASE, _TABLE)
        if self.current is not None:
            raise _GlueError("AlreadyExistsException")
        self.current = deepcopy({**TableInput, "VersionId": "1"})

    def update_table(self, *, DatabaseName: str, TableInput: dict[str, Any], VersionId: str, SkipArchive: bool) -> None:
        assert (DatabaseName, TableInput["Name"]) == (_DATABASE, _TABLE)
        if self.update_error is not None:
            raise self.update_error
        if self.current is None:
            raise _GlueError("EntityNotFoundException")
        if self.current["VersionId"] != VersionId:
            raise _GlueError("ConcurrentModificationException")
        if not SkipArchive:
            self.archived[VersionId] = self.current
        self.current = deepcopy({**TableInput, "VersionId": str(int(VersionId) + 1)})


def _table_input(generation: str = "a") -> dict[str, Any]:
    location = f"{_ROOT}{generation * 32}/"
    return {
        "Name": _TABLE,
        "Parameters": {
            "table_type": "ICEBERG",
            "classification": "iceberg",
            "metadata_location": f"{location}metadata/00000-{generation * 32}.metadata.json",
        },
        "StorageDescriptor": {"Location": location, "Columns": [{"Name": "orderkey", "Type": "bigint"}]},
    }


@pytest.fixture
def owned_glue() -> _Glue:
    glue = _Glue()
    publish_iceberg_registration(glue, _DATABASE, _table_input(), None)
    return glue


def test_create_without_update_support() -> None:
    glue = _Glue()
    glue.update_members.clear()
    assert prepare_iceberg_registration(glue, _DATABASE, _TABLE, _ROOT, "create") is None
    table = _table_input()
    publish_iceberg_registration(glue, _DATABASE, table, None)
    current = glue.get_table(DatabaseName=_DATABASE, Name=_TABLE)["Table"]
    assert current["TableType"] == "EXTERNAL_TABLE"
    assert current["StorageDescriptor"] == table["StorageDescriptor"]
    assert current["Parameters"]["metadata_location"] == table["Parameters"]["metadata_location"]
    assert current["Parameters"]["benchbox.redshift.owned"] == "true"
    assert "benchbox.redshift.owned" not in table["Parameters"]


def test_create_does_not_overwrite_existing_table(owned_glue: _Glue) -> None:
    with pytest.raises(ValueError, match="already exists"):
        prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "create")


def test_create_race_does_not_overwrite_winner() -> None:
    glue = _Glue()
    version = prepare_iceberg_registration(glue, _DATABASE, _TABLE, _ROOT, "create")
    winner = _table_input("b")
    glue.create_table(DatabaseName=_DATABASE, TableInput=winner)
    with pytest.raises(_GlueError, match="AlreadyExistsException"):
        publish_iceberg_registration(glue, _DATABASE, _table_input(), version)
    assert glue.current == {**winner, "VersionId": "1"}


def test_replace_archives_prior_definition(owned_glue: _Glue) -> None:
    prior = deepcopy(owned_glue.current)
    version = prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace")
    replacement = _table_input("b")
    publish_iceberg_registration(owned_glue, _DATABASE, replacement, version)
    assert owned_glue.archived == {"1": prior}
    current = owned_glue.get_table(DatabaseName=_DATABASE, Name=_TABLE)["Table"]
    assert current["StorageDescriptor"]["Location"] == replacement["StorageDescriptor"]["Location"]
    assert prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace") == "2"


def test_replace_race_keeps_winner_and_archive(owned_glue: _Glue) -> None:
    stale_version = prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace")
    publish_iceberg_registration(owned_glue, _DATABASE, _table_input("b"), stale_version)
    winner = deepcopy(owned_glue.current)
    prior = deepcopy(owned_glue.archived)
    with pytest.raises(_GlueError, match="ConcurrentModificationException"):
        publish_iceberg_registration(owned_glue, _DATABASE, _table_input("c"), stale_version)
    assert owned_glue.current == winner
    assert owned_glue.archived == prior


@pytest.mark.parametrize("action", ["create", "replace"])
def test_unexpected_lookup_error_propagates(action: str) -> None:
    glue = _Glue()
    glue.lookup_error = _GlueError("AccessDeniedException")
    with pytest.raises(_GlueError) as error:
        prepare_iceberg_registration(glue, _DATABASE, _TABLE, _ROOT, action)
    assert error.value is glue.lookup_error


def test_replace_requires_existing_table() -> None:
    with pytest.raises(ValueError, match="does not exist"):
        prepare_iceberg_registration(_Glue(), _DATABASE, _TABLE, _ROOT, "replace")


@pytest.mark.parametrize(
    ("field", "key", "value"),
    [
        ("Parameters", "benchbox.redshift.owned", "false"),
        ("Parameters", "table_type", "parquet"),
        ("Parameters", "metadata_location", None),
        ("Parameters", "metadata_location", _table_input("b")["Parameters"]["metadata_location"]),
        ("Parameters", "metadata_location", f"{_ROOT}{'a' * 32}/metadata/../other.metadata.json"),
        ("StorageDescriptor", "Location", _ROOT),
        ("StorageDescriptor", "Location", f"{_ROOT.rstrip('/')}-backup/{'a' * 32}/"),
    ],
)
def test_replace_refuses_nonmatching_generation(owned_glue: _Glue, field: str, key: str, value: str | None) -> None:
    assert owned_glue.current is not None
    owned_glue.current[field][key] = value
    with pytest.raises(ValueError, match="not an owned Redshift Iceberg generation"):
        prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace")


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [("TableType", "VIRTUAL_VIEW", "not an owned"), ("VersionId", "", "has no VersionId")],
)
def test_replace_requires_external_table_and_version(owned_glue: _Glue, key: str, value: str, message: str) -> None:
    assert owned_glue.current is not None
    owned_glue.current[key] = value
    with pytest.raises(ValueError, match=message):
        prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace")


@pytest.mark.parametrize("missing_member", ["VersionId", "SkipArchive"])
def test_replace_requires_sdk_support_before_publish(owned_glue: _Glue, missing_member: str) -> None:
    owned_glue.update_members.remove(missing_member)
    with pytest.raises(ValueError, match="requires Glue UpdateTable"):
        prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace")


def test_update_failure_leaves_prior_definition_intact(owned_glue: _Glue) -> None:
    version = prepare_iceberg_registration(owned_glue, _DATABASE, _TABLE, _ROOT, "replace")
    owned_glue.update_error = _GlueError("AccessDeniedException")
    prior = deepcopy(owned_glue.current)
    with pytest.raises(_GlueError) as error:
        publish_iceberg_registration(owned_glue, _DATABASE, _table_input("b"), version)
    assert error.value is owned_glue.update_error
    assert owned_glue.current == prior
    assert not owned_glue.archived
