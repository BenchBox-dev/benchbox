from __future__ import annotations

import copy
import json
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.resource_settings import RECORDED_NOT_APPLIED_NOTE, resource_settings
from tests.unit.scripts.explorer_pipeline.conftest import MINIMAL_BUNDLE

pytestmark = [pytest.mark.unit, pytest.mark.medium]

RAW_CONFIG = {"thread_limit": 8, "memory_limit": "12GB", "tuning_source": "baseline"}


def _bundle(run_id: str, platform: str, raw_config: dict | None, timestamp: str | None = None) -> dict:
    payload = copy.deepcopy(MINIMAL_BUNDLE)
    payload["run"]["id"] = run_id
    if timestamp is not None:
        payload["run"]["timestamp"] = timestamp
    payload["platform"]["name"] = platform
    if raw_config is not None:
        payload["platform"]["raw_config"] = raw_config
    return payload


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, bytes]]:
    base = tmp_path_factory.mktemp("resource_settings")
    bundles_dir = base / "data" / "bundles"
    bundles_dir.mkdir(parents=True)
    stored: dict[str, bytes] = {}
    for run_id, platform, raw_config in (
        ("applied-run", "DuckDB", RAW_CONFIG),
        ("unapplied-run", "Polars", RAW_CONFIG),
        ("partial-run", "DataFusion", {"thread_limit": 4, "memory_limit": "12GB"}),
        ("absent-run", "SQLite", None),
    ):
        path = bundles_dir / f"{run_id}.json"
        path.write_text(json.dumps(_bundle(run_id, platform, raw_config)), encoding="utf-8")
        stored[path.name] = path.read_bytes()
    output = base / "out"
    ExplorerPipeline().run(base / "data", output, bundle_url_prefix="/results/data/bundles")
    return output / "results.duckdb", stored


def _rows(db_path: Path) -> dict[str, tuple]:
    with duckdb.connect(str(db_path), read_only=True) as con:
        return {
            row[0]: row[1:]
            for row in con.execute(
                "SELECT r.platform, s.thread_limit, s.thread_limit_applied, s.thread_limit_note,"
                " s.memory_limit, s.memory_limit_applied, s.memory_limit_note"
                " FROM results r LEFT JOIN result_resource_settings s USING (result_id)"
            ).fetchall()
        }


def test_applying_platform_value_is_kept_and_unmarked(built: tuple[Path, dict[str, bytes]]) -> None:
    row = _rows(built[0])["DuckDB"]
    assert row == ("8", True, None, "12GB", True, None)


def test_non_applying_platform_value_is_kept_and_marked(built: tuple[Path, dict[str, bytes]]) -> None:
    row = _rows(built[0])["Polars"]
    assert row == ("8", False, RECORDED_NOT_APPLIED_NOTE, "12GB", False, RECORDED_NOT_APPLIED_NOTE)


def test_each_field_follows_its_own_capability(built: tuple[Path, dict[str, bytes]]) -> None:
    row = _rows(built[0])["DataFusion"]
    assert row == ("4", False, RECORDED_NOT_APPLIED_NOTE, "12GB", True, None)


def _polars_row(tmp_path: Path, raw_config: dict, timestamp: str) -> tuple:
    data = tmp_path / "data" / "bundles"
    data.mkdir(parents=True)
    (data / "b.json").write_text(json.dumps(_bundle("polars", "Polars", raw_config, timestamp)), encoding="utf-8")
    ExplorerPipeline().run(data.parent, tmp_path / "out", bundle_url_prefix="/b")
    return _rows(tmp_path / "out" / "results.duckdb")["Polars"]


def test_effective_value_from_a_current_writer_is_applied_even_with_an_explicit_memory_limit(tmp_path: Path) -> None:
    row = _polars_row(tmp_path, {"thread_limit": 10, "memory_limit": "4GB"}, "2026-12-10T09:00:00.000000")
    assert row == ("10", True, None, "4GB", False, RECORDED_NOT_APPLIED_NOTE)


def test_same_values_from_an_earlier_writer_are_flagged(tmp_path: Path) -> None:
    row = _polars_row(tmp_path, {"thread_limit": 8}, "2026-08-26T20:44:07.155260")
    assert row == ("8", False, RECORDED_NOT_APPLIED_NOTE, None, None, None)


def test_result_without_recorded_values_has_no_settings_row(built: tuple[Path, dict[str, bytes]]) -> None:
    row = _rows(built[0])["SQLite"]
    assert row == (None,) * 6


def test_stored_bundles_are_unchanged_by_the_build(built: tuple[Path, dict[str, bytes]]) -> None:
    db_path, stored = built
    data_dir = db_path.parent.parent / "data" / "bundles"
    assert {path.name: path.read_bytes() for path in data_dir.glob("*.json")} == stored


def test_older_read_models_have_no_resource_settings_table(tmp_path: Path) -> None:
    data = tmp_path / "data" / "bundles"
    data.mkdir(parents=True)
    (data / "b.json").write_text(json.dumps(_bundle("old", "DuckDB", RAW_CONFIG)), encoding="utf-8")
    ExplorerPipeline().run(data.parent, tmp_path / "out", bundle_url_prefix="/b", read_model_version=23)
    with duckdb.connect(str(tmp_path / "out" / "results.duckdb"), read_only=True) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
    assert "result_resource_settings" not in tables


def test_classification_follows_adapter_capability_not_platform_name(monkeypatch: pytest.MonkeyPatch) -> None:
    class ApplyingAdapter:
        applied_system_defaults = frozenset({"thread_limit"})

    class SilentAdapter:
        applied_system_defaults = frozenset()

    classes = {"engine-alpha": ApplyingAdapter, "duckdb": SilentAdapter}

    def fake_get_adapter_class(name: str) -> type:
        try:
            return classes[name]
        except KeyError:
            raise ValueError(name) from None

    monkeypatch.setattr(PlatformRegistry, "get_adapter_class", staticmethod(fake_get_adapter_class))

    renamed = resource_settings("engine-alpha", RAW_CONFIG)
    assert renamed["thread_limit"]["applied"] is True
    assert renamed["memory_limit"]["applied"] is False

    silent = resource_settings("duckdb", RAW_CONFIG)
    assert silent["thread_limit"]["applied"] is False
    assert silent["memory_limit"]["note"] == RECORDED_NOT_APPLIED_NOTE

    unregistered = resource_settings("unknown-engine", RAW_CONFIG)
    assert not any(setting["applied"] for setting in unregistered.values())
