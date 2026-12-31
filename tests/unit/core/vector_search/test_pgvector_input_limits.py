from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from benchbox.core.config import BenchmarkConfig
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.run_service import RunRefusedError
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import DatabaseConfig
from benchbox.core.vector_search import VectorSearchBenchmark
from benchbox.core.vector_search.pgvector import require_indexable_width
from benchbox.platforms.base.data_loading import DataLoadingError, DataSourceResolver
from benchbox.platforms.postgresql import PostgreSQLAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Connected(Exception):
    pass


class _Adapter(PostgreSQLAdapter):
    def create_connection(self, **_connection_config):
        raise _Connected


def _run(tmp_path: Path, dimensions: int, queries: list[str] | None = None, *, organization=None, **options) -> None:
    extra = {"data_organization": organization} if organization else {}
    run_benchmark_lifecycle(
        BenchmarkConfig(
            name="vector_search",
            display_name="Vector Search",
            scale_factor=0.01,
            queries=queries,
            options={"ignore_memory_warnings": True, **options},
        ),
        DatabaseConfig(type="postgresql", name="postgresql", execution_mode="sql"),
        None,
        platform_adapter=_Adapter(),
        benchmark_instance=VectorSearchBenchmark(
            0.01, output_dir=tmp_path / "data", dimensions=dimensions, quiet=True, **extra
        ),
        phases=LifecyclePhases(generate=False, load=True, execute=True),
        enable_resource_monitoring=False,
    )


@pytest.mark.parametrize(
    ("dimensions", "queries", "options", "message"),
    [
        (16_001, None, {}, "at most 16,000 dimensions.*16,001 were requested"),
        (2_001, ["Q5"], {}, "at most 2,000 dimensions; the vectors have 2,001.*only query requested"),
        (2_001, ["5"], {}, "only query requested"),
        (128, None, {"table_format": "parquet"}, "cannot load vectors from Parquet"),
        *(
            (128, None, {"organization": {**layout, "output_format": "parquet"}}, "cannot load vectors from Parquet")
            for layout in (
                {"table_configs": {"vectors": [{"name": "id"}]}},
                {"table_partition_configs": {"vectors": ["category"]}},
                {"table_cluster_configs": {"vectors": ["category", "id"]}},
            )
        ),
    ],
)
def test_unsupported_input_is_refused_before_data_is_generated(tmp_path, dimensions, queries, options, message) -> None:
    with pytest.raises(RunRefusedError, match=message):
        _run(tmp_path, dimensions, queries, **options)
    assert not list((tmp_path / "data").rglob("*.*"))


def test_split_csv_reaches_pgvector_without_a_parquet_request(tmp_path, monkeypatch) -> None:
    from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

    monkeypatch.setenv(DATA_ORGANIZATION_ENV, '{"parts": 2}')
    with pytest.raises(_Connected):
        _run(tmp_path, 128)
    with pytest.raises(RunRefusedError, match="cannot load vectors from Parquet"):
        _run(tmp_path, 128, table_format="parquet")


def test_other_platforms_keep_their_own_limits() -> None:
    from benchbox.core.run_service import refuse_unsupported_pgvector_input

    benchmark = type("VectorSearchBenchmark", (), {"dimensions": 16_001})()
    for platform in ("duckdb", None):
        assert refuse_unsupported_pgvector_input(platform, benchmark, {"table_format": "parquet"}, ["Q5"]) is None
    with pytest.raises(RunRefusedError):
        refuse_unsupported_pgvector_input("postgresql", benchmark, {}, None)


@pytest.mark.parametrize(
    ("dimensions", "queries"), [(2_000, None), (2_000, ["Q5"]), (2_001, None), (2_001, ["Q1", "Q5"]), (16_000, None)]
)
def test_supported_input_is_not_refused(dimensions, queries) -> None:
    from benchbox.core.run_service import refuse_unsupported_pgvector_input

    benchmark = type("VectorSearchBenchmark", (), {"dimensions": dimensions})()
    assert refuse_unsupported_pgvector_input("postgresql", benchmark, {}, queries) is None


@pytest.mark.parametrize("dimensions", [None, 128, 2_000])
def test_indexable_width_is_accepted(dimensions) -> None:
    require_indexable_width(_width_connection(dimensions))


def test_q5_is_skipped_above_the_index_limit() -> None:
    with pytest.raises(QuerySkippedError, match="at most 2,000 dimensions; the vectors have 2,001"):
        require_indexable_width(_width_connection(2_001))


def _width_connection(dimensions: int | None):
    row = None if dimensions is None else (dimensions,)
    return SimpleNamespace(execute=lambda _sql: SimpleNamespace(fetchone=lambda: row))


def test_parquet_left_by_an_earlier_run_is_not_chosen(tmp_path) -> None:
    benchmark = VectorSearchBenchmark(0.01, output_dir=tmp_path, dimensions=4, quiet=True)
    benchmark.generate_data()
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for table in manifest["tables"].values():
        [entries] = table["formats"].values()
        table["formats"]["parquet"] = [{**entry, "path": f"{entry['path']}.parquet"} for entry in entries]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    source = DataSourceResolver(platform_name="PostgreSQL", table_mode="native").resolve(benchmark, tmp_path)

    assert set(source.table_formats.values()) == {"tbl"}


def test_reused_parquet_only_vectors_are_refused_before_any_table_is_copied(tmp_path) -> None:
    layout = {"table_configs": {"vectors": [{"name": "id"}]}, "output_format": "parquet"}
    VectorSearchBenchmark(0.01, output_dir=tmp_path, dimensions=4, quiet=True, data_organization=layout).generate_data()
    assert (tmp_path / "vectors.parquet").is_file() and not (tmp_path / "vectors.csv").exists()
    connection = MagicMock()

    with pytest.raises(DataLoadingError, match=r"vectors\.parquet.*vectors\.embedding.*Generate the data as CSV"):
        _Adapter().load_data(
            VectorSearchBenchmark(0.01, output_dir=tmp_path, dimensions=4, quiet=True), connection, tmp_path
        )

    connection.cursor.assert_not_called()
