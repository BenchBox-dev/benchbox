from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.dataframe.data_loader import DataFrameDataLoader
from benchbox.core.runner import LifecyclePhases, ValidationOptions, runner
from benchbox.core.schemas import BenchmarkConfig
from benchbox.platforms.base.data_loading import DataSourceResolver
from benchbox.utils.datagen_manifest import DataGenerationManifest

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class CachedBenchmark:
    name = "tpch"

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self.tables: dict[str, Any] = {}

    def get_schema(self) -> dict[str, dict]:
        return {"title": {"name": "title", "columns": [{"name": "id", "type": "BIGINT"}]}}


@pytest.mark.parametrize("generate", [True, False])
def test_requested_parquet_replaces_stale_delimited_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generate: bool
) -> None:
    (tmp_path / "title.tbl").write_text("1|\n2|\n")
    pq.write_table(pa.table({"id": [1, 2]}), tmp_path / "title.parquet")
    manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="tpch", scale_factor=0.01)
    manifest.add_entry("title", tmp_path / "title.tbl", row_count=2)
    manifest.add_entry("title", tmp_path / "title.parquet", row_count=2, format="parquet")
    manifest.write()
    benchmark = CachedBenchmark(tmp_path)

    def reuse(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
        benchmark.tables = {"title": tmp_path / "title.tbl"}
        return False, True

    monkeypatch.setattr(runner, "_ensure_data_generated", reuse)

    runner._run_data_generation_phase(
        benchmark,
        BenchmarkConfig(name="tpch", display_name="tpch", scale_factor=0.01, options={"table_format": "parquet"}),
        LifecyclePhases(generate=generate, load=True, execute=False),
        ValidationOptions(),
        SimpleNamespace(),
        None,
        [],
    )

    source = DataSourceResolver(platform_name="duckdb", requested_format="parquet").resolve(benchmark, tmp_path)
    assert source is not None
    assert source.tables == {"title": [tmp_path / "title.parquet"]}
    assert source.table_formats == {"title": "parquet"}
    loader = DataFrameDataLoader(platform="dask", cache_dir=tmp_path / "cache")
    assert loader.prepare_benchmark_data(benchmark, 0.01, data_dir=tmp_path) == {"title": [tmp_path / "title.parquet"]}


def test_requested_parquet_is_validated_before_the_cache_is_reused(tmp_path: Path) -> None:
    pq.write_table(pa.table({"id": [1, 2]}), tmp_path / "title.parquet")
    (tmp_path / "title.tbl").write_text("1|\n2|\n")
    manifest = DataGenerationManifest(
        output_dir=tmp_path,
        benchmark="tpch",
        scale_factor=0.01,
        extra_metadata={"parquet_writer": "pyarrow", "parquet_row_group_size": 122_880},
    )
    manifest.add_entry("title", tmp_path / "title.tbl", row_count=2)
    manifest.add_entry("title", tmp_path / "title.parquet", row_count=2, format="parquet")
    manifest.write()
    config = BenchmarkConfig(name="tpch", display_name="tpch", scale_factor=0.01, options={"table_format": "parquet"})
    benchmark = CachedBenchmark(tmp_path)
    assert runner._validate_manifest_if_present(benchmark, config, quiet=True)[0]

    pq.write_table(pa.table({"id": [1]}), tmp_path / "title.parquet")

    assert not runner._validate_manifest_if_present(benchmark, config, quiet=True)[0]


@pytest.mark.parametrize("generate", [True, False])
def test_tables_set_by_the_caller_are_not_replaced_from_a_rejected_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generate: bool
) -> None:
    pq.write_table(pa.table({"id": [1, 2]}), tmp_path / "title.parquet")
    manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="tpch", scale_factor=1.0)
    manifest.add_entry("title", tmp_path / "title.parquet", row_count=2, format="parquet")
    manifest.write()
    benchmark = CachedBenchmark(tmp_path)
    benchmark.tables = {"title": "s3://bucket/title/"}
    monkeypatch.setattr(runner, "_ensure_data_generated", lambda *args, **kwargs: (False, False))
    monkeypatch.setattr(runner, "_run_format_conversion", lambda *args, **kwargs: {})

    runner._run_data_generation_phase(
        benchmark,
        BenchmarkConfig(name="tpch", display_name="tpch", scale_factor=0.01, options={"table_format": "parquet"}),
        LifecyclePhases(generate=generate, load=True, execute=False),
        ValidationOptions(),
        SimpleNamespace(),
        None,
        [],
    )

    assert benchmark.tables == {"title": "s3://bucket/title/"}
