from __future__ import annotations

import hashlib
import json

import pytest

from benchbox.core.tpcdi import export
from benchbox.core.tpcdi.etl.render import default_profile
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.schema import CORE_TABLE_ORDER

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

pa = pytest.importorskip("pyarrow")
parquet = pytest.importorskip("pyarrow.parquet")


class ArrowHooks(TPCDIHooks):
    def export_arrow(self, connection, table):
        return pa.table({"k": list(range(len(table)))})


def runtime() -> TPCDIRuntime:
    return TPCDIRuntime(default_profile(), ArrowHooks())


def test_nothing_is_written_unless_the_export_variable_is_set(monkeypatch, tmp_path):
    monkeypatch.delenv(export.EXPORT_ENV, raising=False)

    assert export.export_warehouse(runtime(), None) is None
    assert list(tmp_path.iterdir()) == []


def test_each_warehouse_table_is_written_with_its_row_count_and_checksum(monkeypatch, tmp_path):
    monkeypatch.setenv(export.EXPORT_ENV, str(tmp_path / "out"))

    written = export.export_warehouse(runtime(), None)

    assert written == tmp_path / "out"
    manifest = json.loads((written / export.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["platform"] == "duckdb"
    assert len(manifest["tables"]) == len(CORE_TABLE_ORDER)
    for name, entry in manifest["tables"].items():
        path = written / f"{name}.parquet"
        assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert entry["rows"] == parquet.read_table(path).num_rows == len(name)


def test_the_default_hooks_cannot_export(tmp_path):
    with pytest.raises(NotImplementedError):
        export.export_warehouse(TPCDIRuntime(default_profile(), TPCDIHooks()), None, tmp_path)
