from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.amplab.benchmark import AMPLabBenchmark
from benchbox.core.clickbench.benchmark import ClickBenchBenchmark
from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig

pytest.importorskip("datafusion", reason="DataFusion not installed")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _adapter(working_dir: Path, table_mode: str = "native"):
    from benchbox.platforms.datafusion import DataFusionAdapter

    adapter = DataFusionAdapter(working_dir=str(working_dir), memory_limit="256MB")
    adapter.table_mode = table_mode
    return adapter


def _load(adapter, benchmark, data_dir: Path):
    adapter._table_schemas = adapter._get_benchmark_schema(benchmark)
    connection = adapter.create_connection()
    load = adapter.create_external_tables if adapter.table_mode == "external" else adapter.load_data
    load(benchmark, connection, data_dir)
    return connection


def _generate_native_parquet(root: Path, name: str, query: str) -> dict[str, Path]:
    result = run_benchmark_lifecycle(
        BenchmarkConfig(
            name=name, display_name=name, scale_factor=0.01, queries=[query], options={"table_format": "parquet"}
        ),
        DatabaseConfig(type="datafusion", name="datafusion"),
        None,
        platform_config={"benchmark": name, "scale_factor": 0.01, "working_dir": str(root / "working.datafusion")},
        output_root=str(root / "data"),
    )
    assert (result.successful_queries, result.failed_queries) == (1, 0)
    assert not list((root / "working.datafusion").rglob("*.parquet"))
    return {path.stem: path for path in (root / "data").rglob("*.parquet") if "working.datafusion" not in path.parts}


@pytest.mark.parametrize(
    ("benchmark_class", "name", "query", "tables"),
    [
        (ClickBenchBenchmark, "clickbench", "Q1", {"hits"}),
        (AMPLabBenchmark, "amplab", "1", {"rankings", "uservisits", "documents"}),
    ],
    ids=["clickbench", "amplab"],
)
def test_generated_parquet_is_scanned_without_rewriting(tmp_path, benchmark_class, name, query, tables):
    files = _generate_native_parquet(tmp_path, name, query)
    assert set(files) == tables
    data_dir = next(iter(files.values())).parent
    benchmark = benchmark_class(scale_factor=0.01, output_dir=data_dir)
    benchmark.tables = {table: [path] for table, path in files.items()}
    adapter = _adapter(tmp_path / "scan.datafusion")

    connection = _load(adapter, benchmark, data_dir)

    assert not list(adapter.working_dir.rglob("*.parquet"))
    for table, path in files.items():
        batches = connection.sql(f"EXPLAIN SELECT * FROM {table}").collect()
        plan = "\n".join(value for batch in batches for value in batch.to_pydict()["plan"])
        assert "file_type=parquet" in plan
        assert str(path).lstrip("/") in plan


def _answers(connection, queries: dict[str, str]) -> dict[str, list[str]]:
    answers = {}
    for query_id, query in queries.items():
        rows = connection.sql(query).to_arrow_table().to_pylist()
        answers[query_id] = sorted(
            repr([round(float(v), 4) if hasattr(v, "as_tuple") or isinstance(v, float) else v for v in row.values()])
            for row in rows
        )
    return answers


def test_coffeeshop_queries_answer_alike_from_parquet_and_text(tmp_path):
    parquet = _generate_native_parquet(tmp_path / "parquet", "coffeeshop", "SA1")
    text_dir = tmp_path / "text"
    text = CoffeeShopBenchmark(scale_factor=0.01, output_dir=text_dir)
    text.generate_data()
    queries = text.get_queries(dialect="datafusion")
    parquet_dir = parquet["order_lines"].parent
    native = CoffeeShopBenchmark(scale_factor=0.01, output_dir=parquet_dir)
    native.tables = {table: [path] for table, path in parquet.items()}
    sources = {
        "parquet": (native, parquet_dir, "native"),
        "converted text": (text, text_dir, "native"),
        "external text": (text, text_dir, "external"),
    }

    answers = {
        label: _answers(_load(_adapter(tmp_path / f"{label[0]}.datafusion", mode), benchmark, data_dir), queries)
        for label, (benchmark, data_dir, mode) in sources.items()
    }

    assert len(queries) == 11
    assert all(all(rows for rows in per_query.values()) for per_query in answers.values())
    assert answers["converted text"] == answers["parquet"]
    assert answers["external text"] == answers["parquet"]
    assert sum(len(per_query) for per_query in answers.values()) == 33
