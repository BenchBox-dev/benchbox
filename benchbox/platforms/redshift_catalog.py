from __future__ import annotations

import re
from typing import Any

_OWNERSHIP_PARAMETER = "benchbox.redshift.owned"
_EXTERNAL_TABLE = "EXTERNAL_TABLE"


def _require_archived_update(glue: Any) -> None:
    try:
        members = glue.meta.service_model.operation_model("UpdateTable").input_shape.members
    except AttributeError:
        members = ()
    if "VersionId" not in members or "SkipArchive" not in members:
        raise ValueError(
            "Redshift Iceberg replacement requires Glue UpdateTable with VersionId and SkipArchive support."
        )


def _owns_generation(table: dict[str, Any], root: str) -> bool:
    parameters = table.get("Parameters") or {}
    if (
        parameters.get(_OWNERSHIP_PARAMETER) != "true"
        or parameters.get("table_type", "").lower() != "iceberg"
        or table.get("TableType") != _EXTERNAL_TABLE
    ):
        return False
    location = (table.get("StorageDescriptor") or {}).get("Location")
    if not isinstance(location, str) or not location.startswith(root):
        return False
    if re.fullmatch(r"[0-9a-f]{32}/", location[len(root) :]) is None:
        return False
    metadata = parameters.get("metadata_location")
    metadata_prefix = f"{location}metadata/"
    return (
        isinstance(metadata, str)
        and metadata.startswith(metadata_prefix)
        and re.fullmatch(r"[^/?#]+\.metadata\.json", metadata[len(metadata_prefix) :]) is not None
    )


def prepare_iceberg_registration(glue: Any, database: str, table: str, root: str, action: str) -> str | None:
    if action not in ("create", "replace"):
        raise ValueError(f"Unsupported Glue Iceberg registration action: {action!r}.")
    target = f"{database}.{table}"
    try:
        existing = glue.get_table(DatabaseName=database, Name=table)["Table"]
    except Exception as exc:
        response = getattr(exc, "response", None)
        if not isinstance(response, dict) or response.get("Error", {}).get("Code") != "EntityNotFoundException":
            raise
        if action == "create":
            return None
        raise ValueError(f"Glue table {target} does not exist; use create to register a new table.") from exc

    if action == "create":
        raise ValueError(f"Glue table {target} already exists; create requires an unused table name.")
    if not _owns_generation(existing, root):
        raise ValueError(f"Glue table {target} is not an owned Redshift Iceberg generation at {root}.")
    version = existing.get("VersionId")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Glue table {target} has no VersionId; cannot replace it conditionally.")
    _require_archived_update(glue)
    return version


def publish_iceberg_registration(glue: Any, database: str, table_input: dict[str, Any], version: str | None) -> None:
    owned_input = {
        **table_input,
        "TableType": _EXTERNAL_TABLE,
        "Parameters": {**table_input["Parameters"], _OWNERSHIP_PARAMETER: "true"},
    }
    if version is None:
        glue.create_table(DatabaseName=database, TableInput=owned_input)
    else:
        _require_archived_update(glue)
        glue.update_table(DatabaseName=database, TableInput=owned_input, VersionId=version, SkipArchive=False)
