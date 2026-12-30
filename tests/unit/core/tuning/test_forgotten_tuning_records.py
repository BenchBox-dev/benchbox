from __future__ import annotations

import sqlite3
import types
from pathlib import Path

import pytest

from benchbox.cli.tuning_runtime import build_baseline_unified_config, infer_runtime_tuning_mode
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.unit.core.tuning.test_notuning_marker_fail_closed import (
    REFUSAL,
    _column_tuned_config,
    _db_path,
    _notuning_adapter,
    _tuned_adapter,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_a_notuning_run_refuses_a_tuned_database_whose_records_were_forgotten(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    try:
        assert tuned.save_tuning_metadata(conn) is True
        for statement in TuningMetadataManager(tuned).forget_tunings_statements(
            "benchbox_tuning_metadata", {"orders"}, {"store_sales"}
        ):
            conn.execute(statement)
        conn.commit()
        metadata = TuningMetadataManager(tuned, connection=conn)
        assert metadata.has_tuned_run_marker()
        assert metadata.load_tunings() is None
    finally:
        tuned.close_connection(conn)

    assert any(REFUSAL in error for error in _notuning_adapter(db)._validate_database_tunings(database_path=db).errors)
    assert not _tuned_adapter(db, _column_tuned_config())._validate_database_tunings(database_path=db).is_valid
