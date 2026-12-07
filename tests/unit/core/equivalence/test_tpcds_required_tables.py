from __future__ import annotations

import json

import pytest

from benchbox.core.equivalence.builders.tpcds import required_tpcds_tables
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcds]

TABLES = ["item", "store", "dbgen_version"]


def _write_manifest(directory, backend):
    payload = {"benchmark": "tpcds"}
    if backend is not None:
        payload["generator_backend"] = backend
    (directory / MANIFEST_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def test_native_manifest_drops_dbgen_version_from_the_required_tables(tmp_path):
    _write_manifest(tmp_path, "benchbox-datagen")
    assert required_tpcds_tables(tmp_path, TABLES) == ["item", "store"]


@pytest.mark.parametrize("backend", ["legacy", None])
def test_legacy_or_unrecorded_generator_keeps_dbgen_version_required(tmp_path, backend):
    _write_manifest(tmp_path, backend)
    assert required_tpcds_tables(tmp_path, TABLES) == TABLES


def test_missing_manifest_keeps_dbgen_version_required(tmp_path):
    assert required_tpcds_tables(tmp_path, TABLES) == TABLES
