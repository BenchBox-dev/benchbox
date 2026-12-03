from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType

import pytest

from benchbox.core.tpch import maintenance_test, refresh
from benchbox.utils.datagen_backend import BoundDatagenBackend

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

NATIVE = BoundDatagenBackend("native", "0.1.0")


def _forbid_dbgen(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_args, **_kwargs):
        raise AssertionError("dbgen must not be looked up when the native backend is bound")

    monkeypatch.setattr(refresh, "TPCHDataGenerator", missing)
    monkeypatch.setattr(refresh, "run_child", missing)


def _fake_library(monkeypatch: pytest.MonkeyPatch, calls: list[tuple]) -> None:
    module = ModuleType("benchbox_datagen")
    module.__version__ = "0.1.0"

    def write_refresh(benchmark, scale_factor, output_dir, sets=1, rng_seed=None):
        calls.append((benchmark, scale_factor, Path(output_dir), sets, rng_seed))
        for set_id in range(1, sets + 1):
            for name in (f"orders.tbl.u{set_id}", f"lineitem.tbl.u{set_id}", f"delete.{set_id}"):
                (Path(output_dir) / name).write_text(f"{set_id}|\n", encoding="utf-8")

    module.write_refresh = write_refresh
    monkeypatch.setitem(sys.modules, "benchbox_datagen", module)


def test_native_backend_writes_refresh_sets_through_the_library_without_dbgen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple] = []
    _fake_library(monkeypatch, calls)
    _forbid_dbgen(monkeypatch)

    sets = refresh.generate_refresh_update_sets(0.01, 2, 2, tmp_path / "out", backend=NATIVE)

    assert calls == [("tpch", 0.01, tmp_path / "out", 3, None)]
    assert list(sets) == [2, 3]
    assert sets[3].orders_path.name == "orders.tbl.u3"
    assert sets[3].lineitem_path.name == "lineitem.tbl.u3"
    assert sets[3].delete_path.name == "delete.3"
    assert sets[2].delete_path.read_text(encoding="utf-8") == "2|\n"


def test_native_backend_reports_sets_the_library_did_not_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = ModuleType("benchbox_datagen")
    module.write_refresh = lambda *_args, **_kwargs: None
    monkeypatch.setitem(sys.modules, "benchbox_datagen", module)
    _forbid_dbgen(monkeypatch)

    with pytest.raises(RuntimeError, match="did not produce refresh set 1"):
        refresh.generate_refresh_update_sets(0.01, 1, 1, tmp_path / "out", backend=NATIVE)


def test_maintenance_test_generates_native_refresh_sets_with_dbgen_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    _fake_library(monkeypatch, calls)
    _forbid_dbgen(monkeypatch)
    seen: dict[int, Path] = {}

    def run_pairs(self, result, update_sets, *_args):
        seen.update({set_id: update_set.orders_path for set_id, update_set in update_sets.items()})
        return result

    monkeypatch.setattr(maintenance_test.TPCHMaintenanceTest, "_run_maintenance_pairs", run_pairs)

    test = maintenance_test.TPCHMaintenanceTest(
        connection_factory=lambda: None, scale_factor=0.01, first_set=1, backend=NATIVE
    )
    result = test.run_maintenance_test(maintenance_pairs=2)

    assert result.errors == []
    assert [call[0:2] + call[3:] for call in calls] == [("tpch", 0.01, 2, None)]
    assert sorted(seen) == [1, 2]


def test_legacy_backend_still_uses_dbgen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def lookup(*_args, **_kwargs):
        raise FileNotFoundError("dbgen binary lookup")

    monkeypatch.setattr(refresh, "TPCHDataGenerator", lookup)

    for backend in (None, BoundDatagenBackend("legacy", None), BoundDatagenBackend()):
        with pytest.raises(FileNotFoundError, match="dbgen binary lookup"):
            refresh.generate_refresh_update_sets(0.01, 1, 1, tmp_path / "out", backend=backend)
