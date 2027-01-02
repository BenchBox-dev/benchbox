import os

import pytest

from benchbox.platforms.redshift import RedshiftAdapter

from ._redshift_cache_probe import run_cache_probe
from .conftest import _get_redshift_credentials

PROBE_VARIABLE = "BENCHBOX_REDSHIFT_CACHE_PROBE"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.live_integration,
    pytest.mark.live_redshift,
    pytest.mark.skipif(
        not os.getenv(PROBE_VARIABLE),
        reason=(
            f"Set {PROBE_VARIABLE}=external_schema.table.numeric_column to run seven billable read-only queries that scan "
            "the whole column. Name a small Iceberg table on Redshift patch 208 or later, and run this file with "
            "-m live_integration"
        ),
    ),
]


def requested_credentials() -> dict:
    try:
        return _get_redshift_credentials()
    except pytest.skip.Exception as missing:
        pytest.fail(f"{PROBE_VARIABLE} is set but the probe cannot run: {missing}")


def test_cache_and_scan_evidence_match_redshift_history(monkeypatch, tmp_path, capsys):
    schema, table, column = os.environ[PROBE_VARIABLE].split(".")
    credentials = requested_credentials()
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(tmp_path))
    adapter = RedshiftAdapter(**{**credentials, "table_mode": "external", "external_schema": schema})
    connection = adapter.create_connection()
    try:
        with capsys.disabled():
            for step in run_cache_probe(adapter, connection, table, column):
                print(step)
    finally:
        adapter.close_connection(connection)
