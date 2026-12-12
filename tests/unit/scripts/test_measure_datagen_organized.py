from __future__ import annotations

import importlib.util
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.utils.native_datagen import ORGANIZED_PARQUET_WRITER, PARQUET_WRITER_METADATA_KEY

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_SCRIPT = Path(__file__).resolve().parents[3] / "_project" / "scripts" / "measure_datagen_organized.py"
_spec = importlib.util.spec_from_file_location("measure_datagen_organized", _SCRIPT)
assert _spec is not None and _spec.loader is not None
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)

_SCHEMA = pa.schema([("key", pa.int64())])
_SORT = [("key", "asc")]
_WRITER_STAMP = {PARQUET_WRITER_METADATA_KEY: ORGANIZED_PARQUET_WRITER.encode()}


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("missing", "missing, empty or out-of-tree"),
        ("empty", "missing, empty or out-of-tree"),
        ("partial", "Parquet magic bytes"),
        ("schema", "unexpected Parquet schema"),
        ("rows", "wrong Parquet row count"),
        ("sort", "not globally sorted"),
        ("codec", "unexpected Parquet compression"),
        ("layout", "unexpected Parquet row-group layout"),
        ("extra", "unexpected Parquet output"),
        ("writer", "missing organized writer stamp"),
    ],
)
def test_rejects_invalid_parquet(tmp_path: Path, defect: str, reason: str) -> None:
    path = tmp_path / "table.parquet"
    if defect in {"empty", "partial"}:
        path.write_bytes(b"PAR1truncated" if defect == "partial" else b"")
    elif defect != "missing":
        values = [1, 3, 2] if defect == "sort" else [1, 2, 3]
        arrow = pa.table({"key": pa.array(values, type=pa.int32() if defect == "schema" else pa.int64())})
        if defect != "writer":
            arrow = arrow.replace_schema_metadata(_WRITER_STAMP)
        pq.write_table(
            arrow,
            path,
            compression="snappy" if defect == "codec" else "none",
            row_group_size=3 if defect == "layout" else 2,
        )
        if defect == "extra":
            (tmp_path / "extra.parquet").touch()
    with pytest.raises((ValueError, OSError), match=reason):
        harness._validate(tmp_path, path.name, 4 if defect == "rows" else 3, _SCHEMA, _SORT, 2)


def test_detects_sort_inversion_between_batches(tmp_path: Path) -> None:
    path = tmp_path / "table.parquet"
    values = [*range(65_536), -1]
    arrow = pa.table({"key": values}).replace_schema_metadata(_WRITER_STAMP)
    pq.write_table(arrow, path, compression="none", row_group_size=65_536)
    with pytest.raises(ValueError, match="not globally sorted"):
        harness._validate(tmp_path, path.name, len(values), _SCHEMA, _SORT, 65_536)


def test_vector_conversion_writes_fixed_size_float32_embeddings(tmp_path: Path) -> None:
    source = tmp_path / "vectors.csv"
    output = tmp_path / "vectors.parquet"
    source.write_text("id|embedding\n1|[0.25,-0.5]\n2|[0.75,1]\n", encoding="utf-8")
    schema = pa.schema([("id", pa.int64()), ("embedding", pa.list_(pa.float32(), 2))])
    harness._vector_parquet(source, output, schema, 2)
    table = pq.read_table(output)
    assert table.schema.field("embedding").type == pa.list_(pa.float32(), 2)
    assert table["embedding"].to_pylist() == [[0.25, -0.5], [0.75, 1.0]]


@pytest.mark.parametrize(
    "defect", ["failed", "duplicate", "zero_bytes", "wrong_rows", "missing", "wrong_cpu", "wrong_parallel"]
)
def test_invalid_pairs_never_report_comparative_or_absolute_success(defect: str) -> None:
    samples = [
        {
            "backend": backend,
            "repetition": repetition,
            "rows": 2,
            "schema": "key: int64",
            "row_groups": [2],
            "cpu_scope": {"available_cpus": 10, "affinity": None},
            "reported_parallel": None if backend == "native" else 1,
            "table_inventory": ["table"],
            "wall_s": 1 if backend == "native" else 10,
            "peak_rss_mib": 1 if backend == "native" else 10,
            "parquet_bytes": 100,
        }
        for repetition in range(3)
        for backend in ("legacy", "native")
    ]
    if defect == "missing":
        samples.pop()
    else:
        samples[0].update(
            {
                "failed": {"failed": "exit -9"},
                "duplicate": {"repetition": 1},
                "zero_bytes": {"parquet_bytes": 0},
                "wrong_rows": {"rows": 3},
                "wrong_cpu": {"cpu_scope": {"available_cpus": 4, "affinity": None}},
                "wrong_parallel": {"reported_parallel": 2},
            }[defect]
        )
    result = harness._compare(samples, 3, (5, 5))
    assert not result["comparable"]
    assert "native_beats_legacy" not in result
    assert "native_meets_budget" not in result
