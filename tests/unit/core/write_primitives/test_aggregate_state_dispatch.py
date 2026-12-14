from __future__ import annotations

import io
import json
import os
from dataclasses import replace
from hashlib import file_digest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.core.write_primitives.catalog.loader import (
    AggregateStateSpec,
    ValidationQuery,
    WriteOperation,
)
from benchbox.core.write_primitives.dataframe_operations import (
    WriteOperationType,
)
from benchbox.utils.datagen_manifest import (
    DataGenerationManifest,
    ManifestTableEntry,
    get_table_files,
    read_source_manifest,
)
from benchbox.utils.format_converters.base import ConversionOptions
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER
from benchbox.utils.native_datagen import NativeGeneration, NativeTableFile, bind_datagen_backend

from ._mock_manager import MockDataFrameWriteOperationsManager, make_result

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _make_op(
    *,
    op_id: str = "sketch_df_hll_persist_merge",
    sketch_type: str = "hll",
    supported_platforms: tuple[str, ...] = ("pyspark",),
    bound: tuple[float, float] | None = (0.0, 1000.0),
) -> WriteOperation:
    spec = AggregateStateSpec(
        sketch_type=sketch_type,
        source_table="lineitem",
        target_subdir=f"{op_id}/state",
        group_cols=["l_shipdate"],
        value_col="l_orderkey",
        sketch_alias="sketch",
        supported_platforms=list(supported_platforms),
    )
    if bound is None:
        vqs: list[ValidationQuery] = []
    else:
        vqs = [
            ValidationQuery(
                id=f"{op_id}_bound",
                sql="SELECT 1",
                expected_value_min=bound[0],
                expected_value_max=bound[1],
            )
        ]
    return WriteOperation(
        id=op_id,
        category="sketch",
        description="aggregate-state op for dispatch tests",
        write_sql="-- aggregate-state placeholder",
        validation_queries=vqs,
        aggregate_state=spec,
    )


@pytest.fixture()
def adapter_with_spark() -> SimpleNamespace:
    spark = SimpleNamespace(version="4.1.0")
    return SimpleNamespace(platform_name="pyspark", spark=spark)


@pytest.fixture()
def wp_benchmark(tmp_path: Path) -> WritePrimitivesBenchmark:
    return WritePrimitivesBenchmark(output_dir=tmp_path)


def _patch_dispatch_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    *,
    manager: MockDataFrameWriteOperationsManager | None,
    pyspark_topk_supported: bool = True,
    persist_builder_returns: Any = "stub_persist_builder",
    merge_extract_returns: Any = "stub_merge_extract",
) -> None:
    import benchbox.core.write_primitives.dataframe_operations as dfo

    monkeypatch.setattr(dfo, "get_dataframe_write_manager", lambda *a, **kw: manager)
    monkeypatch.setattr(dfo, "pyspark_supports_approx_top_k", lambda spark: pyspark_topk_supported)
    monkeypatch.setattr(dfo, "make_pyspark_hll_persist_builder", lambda **kw: persist_builder_returns)
    monkeypatch.setattr(dfo, "make_pyspark_hll_merge_extract", lambda **kw: merge_extract_returns)
    monkeypatch.setattr(dfo, "make_pyspark_topk_persist_builder", lambda **kw: persist_builder_returns)
    monkeypatch.setattr(dfo, "make_pyspark_topk_merge_extract", lambda **kw: merge_extract_returns)


def _stub_get_operation(
    monkeypatch: pytest.MonkeyPatch, wp_benchmark: WritePrimitivesBenchmark, op: WriteOperation
) -> None:
    monkeypatch.setattr(wp_benchmark.operations_manager, "get_operation", lambda _id: op)


def _stub_source_path(monkeypatch: pytest.MonkeyPatch, wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path) -> Path:
    stub = tmp_path / "stub_source"
    stub.mkdir(exist_ok=True)
    monkeypatch.setattr(
        wp_benchmark,
        "_resolve_aggregate_source_path",
        lambda *args, **kwargs: stub,
    )
    return stub


def test_dispatch_success_with_bound_passing_aggregate_value(
    monkeypatch: pytest.MonkeyPatch,
    wp_benchmark: WritePrimitivesBenchmark,
    adapter_with_spark: SimpleNamespace,
    tmp_path: Path,
) -> None:
    op = _make_op(bound=(0.0, 100.0))
    _stub_get_operation(monkeypatch, wp_benchmark, op)
    _stub_source_path(monkeypatch, wp_benchmark, tmp_path)
    manager = MockDataFrameWriteOperationsManager(
        persist_result=make_result(operation_type=WriteOperationType.AGGREGATE_PERSIST, rows_affected=42),
        merge_result=make_result(
            operation_type=WriteOperationType.AGGREGATE_MERGE,
            metrics={"aggregate_value": 50.0},
        ),
    )
    _patch_dispatch_dependencies(monkeypatch, manager=manager)

    result = wp_benchmark._execute_aggregate_state_op(op.id, adapter=adapter_with_spark)

    assert result["status"] == "SUCCESS", result
    assert result["query_id"] == op.id
    assert result["rows_returned"] == 42
    assert result["aggregate_value"] == 50.0
    assert result["execution_time_seconds"] >= 0.0


def test_dispatch_persist_failure_returns_failed_envelope(
    monkeypatch: pytest.MonkeyPatch,
    wp_benchmark: WritePrimitivesBenchmark,
    adapter_with_spark: SimpleNamespace,
    tmp_path: Path,
) -> None:
    op = _make_op()
    _stub_get_operation(monkeypatch, wp_benchmark, op)
    _stub_source_path(monkeypatch, wp_benchmark, tmp_path)
    manager = MockDataFrameWriteOperationsManager(
        persist_result=make_result(
            operation_type=WriteOperationType.AGGREGATE_PERSIST,
            success=False,
            rows_affected=0,
            error_message="mock persist boom",
        ),
    )
    _patch_dispatch_dependencies(monkeypatch, manager=manager)

    result = wp_benchmark._execute_aggregate_state_op(op.id, adapter=adapter_with_spark)

    assert result["status"] == "FAILED", result

    assert result["rows_returned"] == 0
    assert manager.last_merge_path is None, "merge should not run after persist failure"
    assert result["error"] == "AGGREGATE_PERSIST failed: mock persist boom"


def test_dispatch_merge_failure_returns_failed_envelope_with_persist_rows(
    monkeypatch: pytest.MonkeyPatch,
    wp_benchmark: WritePrimitivesBenchmark,
    adapter_with_spark: SimpleNamespace,
    tmp_path: Path,
) -> None:
    op = _make_op()
    _stub_get_operation(monkeypatch, wp_benchmark, op)
    _stub_source_path(monkeypatch, wp_benchmark, tmp_path)
    manager = MockDataFrameWriteOperationsManager(
        persist_result=make_result(operation_type=WriteOperationType.AGGREGATE_PERSIST, rows_affected=99),
        merge_result=make_result(
            operation_type=WriteOperationType.AGGREGATE_MERGE,
            success=False,
            rows_affected=0,
            error_message="mock merge boom",
        ),
    )
    _patch_dispatch_dependencies(monkeypatch, manager=manager)

    result = wp_benchmark._execute_aggregate_state_op(op.id, adapter=adapter_with_spark)

    assert result["status"] == "FAILED", result
    assert result["rows_returned"] == 99
    assert manager.last_merge_path is not None, "dispatch should reach merge before failing"
    assert result["error"] == "AGGREGATE_MERGE failed: mock merge boom"


def test_dispatch_bound_violation_returns_failed_envelope_with_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    wp_benchmark: WritePrimitivesBenchmark,
    adapter_with_spark: SimpleNamespace,
    tmp_path: Path,
) -> None:
    op = _make_op(bound=(0.0, 10.0))
    _stub_get_operation(monkeypatch, wp_benchmark, op)
    _stub_source_path(monkeypatch, wp_benchmark, tmp_path)
    manager = MockDataFrameWriteOperationsManager(
        persist_result=make_result(operation_type=WriteOperationType.AGGREGATE_PERSIST, rows_affected=33),
        merge_result=make_result(
            operation_type=WriteOperationType.AGGREGATE_MERGE,
            metrics={"aggregate_value": 999.0},
        ),
    )
    _patch_dispatch_dependencies(monkeypatch, manager=manager)

    result = wp_benchmark._execute_aggregate_state_op(op.id, adapter=adapter_with_spark)

    assert result["status"] == "FAILED", result
    assert result["rows_returned"] == 33
    assert "outside bounds" in result["error"], result["error"]
    assert "999" in result["error"]


def test_dispatch_skipped_on_unsupported_platform(
    monkeypatch: pytest.MonkeyPatch,
    wp_benchmark: WritePrimitivesBenchmark,
) -> None:
    op = _make_op(supported_platforms=("pyspark",))
    _stub_get_operation(monkeypatch, wp_benchmark, op)

    adapter = SimpleNamespace(platform_name="duckdb", spark=None)

    result = wp_benchmark._execute_aggregate_state_op(op.id, adapter=adapter)

    assert result["status"] == "SKIPPED", result

    assert "duckdb" in result["error"]
    assert "supports" in result["error"]


def test_dispatch_skipped_on_spark_version_for_topk(
    monkeypatch: pytest.MonkeyPatch,
    wp_benchmark: WritePrimitivesBenchmark,
) -> None:
    op = _make_op(op_id="sketch_df_topk_persist_merge", sketch_type="topk")
    _stub_get_operation(monkeypatch, wp_benchmark, op)
    spark = SimpleNamespace(version="3.4.1")
    adapter = SimpleNamespace(platform_name="pyspark", spark=spark)
    manager = MockDataFrameWriteOperationsManager()
    _patch_dispatch_dependencies(monkeypatch, manager=manager, pyspark_topk_supported=False)

    result = wp_benchmark._execute_aggregate_state_op(op.id, adapter=adapter)

    assert result["status"] == "SKIPPED", result

    assert "Spark 4.1" in result["error"]
    assert "3.4.1" in result["error"]

    assert manager.last_persist_path is None
    assert manager.last_merge_path is None


_LINEITEM_ROW = "1|2|3|4|5|6|0.01|0.02|N|O|1996-01-01|1996-01-02|1996-01-03|NONE|AIR|c|\n"
_ORDERS_ROW = "1|2|O|10.00|1996-01-01|1-URGENT|Clerk#000000001|0|c|\n"
_FIXTURE_DBGEN_DIGEST = "f" * 64


def _fixture_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _write_lineitem_manifest(
    root: Path,
    paths: list[str],
    scale: float,
    source_format: str = "parquet",
    *,
    row_count: int = 1,
) -> None:
    manifest = DataGenerationManifest(
        output_dir=root,
        benchmark="tpch",
        scale_factor=scale,
        generator_backend="legacy",
        extra_metadata={"generator_binary_sha256": _FIXTURE_DBGEN_DIGEST, "row_counts_source": "measured"},
        parquet_writer="pyarrow" if source_format == "parquet" else None,
        parquet_row_group_size=122_880 if source_format == "parquet" else None,
    )
    manifest.extend(
        "lineitem",
        [
            ManifestTableEntry(
                path=path,
                size_bytes=(root / path).stat().st_size if (root / path).is_file() else 0,
                row_count=row_count,
                format=source_format,
                sha256=_fixture_sha256(root / path) if (root / path).is_file() else None,
            )
            for path in paths
        ],
        format=source_format,
    )
    manifest.write()


@pytest.mark.parametrize("invalid_path", ["absolute", "parent", "symlink", "missing", "wrong-suffix", "glob"])
def test_parquet_discovery_rejects_the_entire_set_if_a_shard_path_is_invalid(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_path: str
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "run"
    root.mkdir()
    external = tmp_path / "other.parquet"
    pq.write_table(pa.table({"l_orderkey": [1]}), external)
    pq.write_table(pa.table({"l_orderkey": [2]}), root / "good.parquet")
    pq.write_table(pa.table({"l_orderkey": [3]}), root / "literal[1].parquet")
    if invalid_path == "symlink":
        try:
            (root / "link.parquet").symlink_to(external)
        except OSError:
            pytest.skip("Symbolic links unavailable")
    paths = {
        "absolute": str(external),
        "parent": "../other.parquet",
        "symlink": "link.parquet",
        "missing": "missing.parquet",
        "wrong-suffix": "shard.tbl",
        "glob": "literal[1].parquet",
    }
    _write_lineitem_manifest(root, ["good.parquet", paths[invalid_path]], wp_benchmark.scale_factor)

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, root, None)


@pytest.mark.parametrize("change", ["size", "row_count", "corrupt_footer", "same_size_values"])
def test_parquet_discovery_rejects_the_entire_set_if_a_shard_changes(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "run"
    root.mkdir()
    changed = root / "changed.parquet"
    pq.write_table(pa.table({"l_orderkey": [1]}), root / "good.parquet")
    pq.write_table(pa.table({"l_orderkey": [2]}), changed, compression="NONE")
    if change == "row_count":
        pq.write_table(pa.table({"l_orderkey": pa.array([], type=pa.int64())}), changed)
    elif change == "corrupt_footer":
        changed.write_bytes(b"not parquet")
    _write_lineitem_manifest(root, ["good.parquet", changed.name], wp_benchmark.scale_factor)
    if change == "size":
        pq.write_table(pa.table({"l_orderkey": [2], "extra": ["replacement"]}), changed)
    elif change == "same_size_values":
        original_size = changed.stat().st_size
        pq.write_table(pa.table({"l_orderkey": [3]}), changed, compression="NONE")
        assert changed.stat().st_size == original_size
        assert pq.read_metadata(changed).num_rows == 1

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, root, None)


@pytest.mark.parametrize(
    ("manifest_scale_offset", "missing_shard", "unfinished", "expected_key"),
    [
        (None, False, False, 99),
        (0, False, False, 7),
        (1, False, False, 99),
        (0, True, False, 99),
        (0, False, True, 99),
    ],
)
def test_source_discovery_respects_local_tbl_manifest(
    wp_benchmark: WritePrimitivesBenchmark,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest_scale_offset: int | None,
    missing_shard: bool,
    unfinished: bool,
    expected_key: int,
) -> None:
    from benchbox.utils.scale_factor import format_scale_factor

    monkeypatch.chdir(tmp_path)
    scale = wp_benchmark.scale_factor
    fallback = tmp_path / "benchmark_runs" / "datagen" / f"tpch_{format_scale_factor(scale)}"
    fallback.mkdir(parents=True)
    pq.write_table(pa.table({"l_orderkey": [99]}), fallback / "lineitem.parquet")
    _write_lineitem_manifest(fallback, ["lineitem.parquet"], scale)
    run = tmp_path / "run"
    run.mkdir()
    root = run / f"tpch_{format_scale_factor(scale)}"
    root.mkdir()
    tbl = root / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW, encoding="utf-8")
    if manifest_scale_offset is not None:
        listed = root / "listed.tbl"
        listed.write_text(_LINEITEM_ROW.replace("1|", "7|", 1), encoding="utf-8")
        paths = [listed.name, "missing.tbl"] if missing_shard else [listed.name]
        _write_lineitem_manifest(root, paths, scale + manifest_scale_offset, "tbl")
    if unfinished:
        (root / GENERATION_IN_PROGRESS_MARKER).touch()

    resolved = wp_benchmark._resolve_aggregate_source_path("lineitem", None, run, None)

    assert isinstance(resolved, Path)
    assert pq.read_table(resolved).column("l_orderkey").to_pylist() == [expected_key]


@pytest.mark.parametrize(
    ("backend", "run_name", "source_format"),
    [
        ("legacy", "run", "tbl"),
        ("legacy", "write_primitives_sf1", "tbl"),
        ("native", "run", "tbl"),
        ("native", "write_primitives_sf1", "parquet"),
    ],
)
def test_sketch_uses_the_source_recorded_by_the_primitives_generator(
    tmp_path: Path, backend: str, run_name: str, source_format: str
) -> None:
    run = tmp_path / run_name
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=run)
    bind_datagen_backend(benchmark, backend, "0.3.0" if backend == "native" else None)
    generator = benchmark.data_generator
    source = Path(generator.source_dir)
    source.mkdir(parents=True)
    tbl = source / "lineitem.tbl"
    parquet = source / "lineitem.parquet"
    if source_format == "tbl":
        selected, alternate, alternate_format = tbl, parquet, "parquet"
        tbl.write_text(_LINEITEM_ROW, encoding="utf-8")
    else:
        selected, alternate, alternate_format = parquet, tbl, "tbl"
        pq.write_table(pa.table({"l_orderkey": [1]}), parquet)
    manifest = DataGenerationManifest(
        output_dir=source,
        benchmark="tpch",
        scale_factor=1,
        generator_backend=backend,
        generator_backend_version="0.3.0" if backend == "native" else None,
        extra_metadata={
            "row_counts_source": "measured",
            **({"generator_binary_sha256": _FIXTURE_DBGEN_DIGEST} if backend == "legacy" else {}),
        },
        parquet_writer="pyarrow" if source_format == "parquet" else None,
        parquet_row_group_size=122_880 if source_format == "parquet" else None,
    )
    manifest.add_entry(
        "lineitem",
        selected,
        row_count=1,
        format=source_format,
        sha256=_fixture_sha256(selected),
    )
    manifest.write()
    generator._write_manifest({"lineitem": selected})

    if alternate_format == "parquet":
        pq.write_table(pa.table({"l_orderkey": [99]}), alternate)
    else:
        alternate.write_text(_LINEITEM_ROW.replace("1|", "99|", 1), encoding="utf-8")
    if source != run:
        manifest.add_entry("lineitem", alternate, row_count=1, format=alternate_format)
        converted = manifest.to_dict() | {"format_preference": [alternate_format, source_format]}
        (source / "_datagen_manifest.json").write_text(json.dumps(converted), encoding="utf-8")

    resolved = benchmark._resolve_aggregate_source_path("lineitem", None, run, None)

    assert isinstance(resolved, Path)
    assert pq.read_table(resolved).column("l_orderkey").to_pylist() == [1]

    marker = source / GENERATION_IN_PROGRESS_MARKER
    marker.touch()
    with pytest.raises(RuntimeError, match="Generation is unfinished|Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, run, None)
    marker.unlink()

    selected.unlink()
    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, run, None)


@pytest.mark.parametrize("run_name", ["run", "write_primitives_sf1"])
def test_sketch_uses_run_local_conversion_in_split_native_run(tmp_path: Path, run_name: str) -> None:
    run = tmp_path / run_name
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=run)
    bind_datagen_backend(benchmark, "native", "0.3.0")
    generator = benchmark.data_generator
    source = Path(generator.source_dir)
    source.mkdir(parents=True)
    tbl = source / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW, encoding="utf-8")
    manifest = DataGenerationManifest(
        output_dir=source,
        benchmark="tpch",
        scale_factor=1,
        generator_backend="native",
        generator_backend_version="0.3.0",
        extra_metadata={"row_counts_source": "measured"},
    )
    manifest.add_entry("lineitem", tbl, row_count=1, sha256=_fixture_sha256(tbl))
    manifest.write()
    run.mkdir(exist_ok=True)
    generator._write_manifest({"lineitem": tbl})

    local = run / "lineitem.parquet"
    other = tmp_path / "other.parquet"
    pq.write_table(pa.table({"l_orderkey": [1]}), local)
    pq.write_table(pa.table({"l_orderkey": [99]}), other)
    run_manifest = read_source_manifest(run)
    formats = run_manifest["tables"]["lineitem"]["formats"]
    formats["parquet"] = [
        {"path": local.name, "size_bytes": local.stat().st_size, "row_count": 1, "sha256": _fixture_sha256(local)}
    ]
    run_manifest["format_preference"] = ["parquet", "tbl"]
    manifest_path = run / "_datagen_manifest.json"
    manifest_path.write_text(json.dumps(run_manifest), encoding="utf-8")

    assert benchmark._resolve_aggregate_source_path("lineitem", None, run, None) == local

    inherited = source / "lineitem.parquet"
    pq.write_table(pa.table({"l_orderkey": [2]}), inherited)
    formats["parquet"].append(
        {
            "path": os.path.relpath(inherited, run),
            "size_bytes": inherited.stat().st_size,
            "row_count": 1,
            "sha256": _fixture_sha256(inherited),
        }
    )
    manifest_path.write_text(json.dumps(run_manifest), encoding="utf-8")
    assert benchmark._resolve_aggregate_source_path("lineitem", None, run, None) == [local, inherited]

    formats["parquet"].append(
        {
            "path": "../other.parquet",
            "size_bytes": other.stat().st_size,
            "row_count": 1,
            "sha256": _fixture_sha256(other),
        }
    )
    manifest_path.write_text(json.dumps(run_manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, run, None)


@pytest.mark.parametrize(
    ("stamp_field", "obsolete_value"),
    [
        ("data_generation_version", -1),
        ("generator_binary_sha256", "1ef8282179910b38e517a9393ad8ab0df9f2b6575bbcab6455b38a6617475bc1"),
        ("parquet_writer", None),
    ],
)
def test_sketch_rejects_stale_relocated_tpch_fixture(
    wp_benchmark: WritePrimitivesBenchmark,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stamp_field: str,
    obsolete_value: int | str | None,
) -> None:
    from benchbox.utils.scale_factor import format_scale_factor

    monkeypatch.chdir(tmp_path)
    root = tmp_path / f"tpch_{format_scale_factor(wp_benchmark.scale_factor)}"
    root.mkdir()
    pq.write_table(pa.table({"l_orderkey": [1]}), root / "lineitem.parquet")
    _write_lineitem_manifest(root, ["lineitem.parquet"], wp_benchmark.scale_factor)
    manifest_path = root / "_datagen_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[stamp_field] = obsolete_value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path / "run", None)


@pytest.mark.parametrize("writer", ["tpch", "legacy_same_root", "legacy_split", "legacy_split_estimated", "native"])
@pytest.mark.parametrize("replacement", [_LINEITEM_ROW[:-2] + "x" * len(_LINEITEM_ROW) + "|\n", _LINEITEM_ROW * 2])
def test_sketch_rejects_same_size_tbl_shard_with_changed_payload(tmp_path: Path, writer: str, replacement: str) -> None:
    run = tmp_path / ("write_primitives_sf1" if writer.startswith("legacy_split") else "run")
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=run)
    bind_datagen_backend(
        benchmark, "native" if writer == "native" else "legacy", "0.3.0" if writer == "native" else None
    )
    generator = benchmark.data_generator
    root = Path(generator.source_dir)
    root.mkdir(parents=True)
    tbl = root / "lineitem.tbl"
    tbl.write_bytes((_LINEITEM_ROW * 2).encode())
    if writer == "native":
        manifest = DataGenerationManifest(
            output_dir=root,
            benchmark="tpch",
            scale_factor=1,
            generator_backend="native",
            generator_backend_version="0.3.0",
            extra_metadata={"row_counts_source": "measured"},
        )
        manifest.add_entry("lineitem", tbl, row_count=2, sha256=_fixture_sha256(tbl))
        manifest.write()
    elif writer == "legacy_same_root":
        generator.tpch_generator._write_manifest(root, {"lineitem": tbl})
    else:
        _write_lineitem_manifest(root, [tbl.name], 1, "tbl", row_count=2)
    if writer != "tpch":
        run.mkdir(exist_ok=True)
        generator._write_manifest({"lineitem": tbl})
    if writer == "legacy_split_estimated":
        run_manifest = read_source_manifest(run)
        entry = get_table_files(run_manifest, "lineitem", "tbl")[0]
        entry.pop("metadata")
        entry["row_count"] = 6_001_215
        (run / "_datagen_manifest.json").write_text(json.dumps(run_manifest), encoding="utf-8")

    original = benchmark._resolve_aggregate_source_path("lineitem", None, run, None)
    assert isinstance(original, Path)
    assert pq.read_table(original).column("l_orderkey").to_pylist() == [1, 1]

    tbl.write_bytes(replacement.replace("1|", "3|", 1).encode())

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, run, None)

    assert list((run / "_aggregate_state_sources").rglob("*.parquet")) == [original]


def test_sketch_rejects_a_verified_tbl_with_the_wrong_measured_row_count(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path
) -> None:
    tbl = tmp_path / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW, encoding="utf-8")
    _write_lineitem_manifest(tmp_path, [tbl.name], wp_benchmark.scale_factor, "tbl", row_count=2)

    with pytest.raises(RuntimeError, match="expected 2 rows, parsed 1"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)


@pytest.mark.parametrize("backend", ["legacy", "native"])
def test_generated_sketch_sources_survive_reuse_but_discard_changed_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    run = tmp_path / "run"
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=run)
    bind_datagen_backend(benchmark, backend, "0.3.0" if backend == "native" else None)
    generator = benchmark.data_generator
    tpch = generator.tpch_generator
    rows = {"lineitem": _LINEITEM_ROW, "orders": _ORDERS_ROW}
    generated = 0

    def write_sources(target: Path) -> dict[str, Path]:
        nonlocal generated
        generated += 1
        paths = {}
        for name, row in rows.items():
            path = target / f"{name}.tbl"
            path.write_text(row, encoding="utf-8")
            paths[name] = path
        return paths

    def write_native(_benchmark: str, _scale: float, target: Path, **_options: Any) -> NativeGeneration:
        files = {name: NativeTableFile(path, 1, path.stat().st_size) for name, path in write_sources(target).items()}
        return NativeGeneration("0.3.0", files)

    monkeypatch.setattr(generator, "check_bulk_load_files_exist", lambda: True)
    monkeypatch.setattr(
        tpch.validator,
        "table_expectations",
        {name: replace(tpch.validator.table_expectations[name], expected_rows=1) for name in rows},
    )
    if backend == "native":
        monkeypatch.setattr("benchbox.core.tpch.generator.write_native_tables", write_native)
    else:
        monkeypatch.setattr(tpch, "_find_or_build_dbgen", lambda: tmp_path / "dbgen")
        monkeypatch.setattr(tpch, "_run_dbgen_native", write_sources)
        monkeypatch.setattr("benchbox.utils.datagen_version.generator_binary_digest", lambda _: _FIXTURE_DBGEN_DIGEST)

    first = generator.generate()
    source = benchmark._resolve_aggregate_source_path("lineitem", None, run, None)
    assert isinstance(source, Path)
    assert pq.read_table(source).column(0).to_pylist() == [1]

    assert generator.generate()["lineitem"] == first["lineitem"]
    assert generated == 1

    tbl = first["lineitem"]
    assert isinstance(tbl, Path)
    tbl.write_text(_LINEITEM_ROW.replace("1|", "9|", 1), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, run, None)

    assert generator.generate()["lineitem"] == tbl
    assert generated == 2
    assert tbl.read_text(encoding="utf-8") == _LINEITEM_ROW


def test_sketch_rejects_legacy_same_root_without_original_measured_counts(tmp_path: Path) -> None:
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=tmp_path)
    bind_datagen_backend(benchmark, "legacy", None)
    tbl = tmp_path / "lineitem.tbl"
    tbl.write_bytes(_LINEITEM_ROW.encode())
    benchmark.data_generator._write_manifest({"lineitem": tbl})

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)


@pytest.mark.parametrize("output_format", ["parquet", "delta", "iceberg"])
@pytest.mark.parametrize("backend", ["legacy", "native"])
def test_sketch_resolves_generated_organized_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, output_format: str
) -> None:
    if output_format == "delta":
        pytest.importorskip("deltalake")
    elif output_format == "iceberg":
        pytest.importorskip("pyiceberg")
        pytest.importorskip("sqlalchemy")

    config = DataOrganizationConfig(sort_columns=[SortColumn("l_orderkey")], output_format=output_format)
    run = tmp_path / "run"
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=run, data_organization=config)
    bind_datagen_backend(benchmark, backend, "0.3.0" if backend == "native" else None)
    generator = benchmark.data_generator
    source = Path(generator.source_dir)
    source.mkdir(parents=True)
    tbl = source / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW.rstrip("\n|") + "\n", encoding="utf-8")
    tpch = generator.tpch_generator

    if backend == "native":
        generation = NativeGeneration("0.3.0", {"lineitem": NativeTableFile(tbl, 1, tbl.stat().st_size)})
        monkeypatch.setattr("benchbox.core.tpch.generator.write_native_tables", lambda *args, **kwargs: generation)
        paths = tpch._generate_native(source)
    else:
        monkeypatch.setattr("benchbox.utils.datagen_version.generator_binary_digest", lambda _: _FIXTURE_DBGEN_DIGEST)
        paths = tpch._organize_legacy_tables(source, {"lineitem": tbl})

    generator._write_manifest(paths)
    manifest = read_source_manifest(run)
    (selected,) = get_table_files(manifest, "lineitem")
    assert selected == get_table_files(manifest, "lineitem", output_format)[0]

    resolved = benchmark._resolve_aggregate_source_path("lineitem", None, run, None)

    assert isinstance(resolved, Path)
    assert pq.read_table(resolved).column("l_orderkey").to_pylist() == [1]
    if output_format == "parquet":
        assert resolved == paths["lineitem"]
        assert selected["sha256"] == _fixture_sha256(resolved)
    else:
        assert (run / "_aggregate_state_sources") in resolved.parents
        tbl.unlink()
        with pytest.raises(RuntimeError, match="Could not locate lineitem"):
            benchmark._resolve_aggregate_source_path("lineitem", None, run, None)


def test_unsigned_legacy_conversion_is_not_a_sketch_source(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    tbl = tmp_path / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW.rstrip("\n|") + "\n", encoding="utf-8")
    _write_lineitem_manifest(tmp_path, [tbl.name], wp_benchmark.scale_factor, "tbl")
    manifest = read_source_manifest(tmp_path)
    get_table_files(manifest, "lineitem", "tbl")[0].pop("sha256")
    path = tmp_path / "_datagen_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    FormatConversionOrchestrator().convert_benchmark_tables(
        path, tmp_path, "parquet", wp_benchmark.data_generator.tpch_generator._build_schema_registry()
    )
    (entry,) = get_table_files(read_source_manifest(tmp_path), "lineitem", "parquet")
    assert pq.read_metadata(tmp_path / entry["path"]).num_rows == 1
    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)


@pytest.mark.parametrize("keep_tbl", [True, False])
def test_sketch_requires_published_parquet_digest_without_falling_back(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_tbl: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    tbl = tmp_path / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW.rstrip("\n|") + "\n", encoding="utf-8")
    _write_lineitem_manifest(tmp_path, [tbl.name], wp_benchmark.scale_factor, "tbl")
    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="parquet",
        schemas=wp_benchmark.data_generator.tpch_generator._build_schema_registry(),
    )
    manifest = read_source_manifest(tmp_path)
    (entry,) = get_table_files(manifest, "lineitem", "parquet")
    parquet = tmp_path / entry["path"]
    assert wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None) == parquet

    if keep_tbl:
        tbl.write_text(_LINEITEM_ROW.replace("1|", "3|", 1).rstrip("\n|") + "\n", encoding="utf-8")
    else:
        tbl.unlink()
    entry.pop("sha256")
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)

    if keep_tbl:
        with pytest.raises(RuntimeError, match="content digest does not match"):
            FormatConversionOrchestrator().convert_benchmark_tables(
                manifest_path=tmp_path / "_datagen_manifest.json",
                output_dir=tmp_path,
                target_format="parquet",
                schemas=wp_benchmark.data_generator.tpch_generator._build_schema_registry(),
            )


@pytest.mark.parametrize("primitives_manifest", [False, True])
def test_sketch_uses_tbl_shards_beside_partitioned_parquet(
    wp_benchmark: WritePrimitivesBenchmark,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    primitives_manifest: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    paths = ["lineitem.tbl.1", "lineitem.tbl.2"]
    for key, path in enumerate(paths, start=1):
        (tmp_path / path).write_bytes(_LINEITEM_ROW.replace("1|", f"{key}|", 1).encode())
    _write_lineitem_manifest(tmp_path, paths, wp_benchmark.scale_factor, "tbl")
    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="parquet",
        schemas=wp_benchmark.data_generator.tpch_generator._build_schema_registry(),
        options=ConversionOptions(partition_cols=["l_returnflag"]),
    )
    partitioned = tmp_path / "lineitem"
    assert list(partitioned.rglob("*.parquet"))
    if primitives_manifest:
        benchmark = WritePrimitivesBenchmark(scale_factor=wp_benchmark.scale_factor, output_dir=tmp_path)
        bind_datagen_backend(benchmark, "legacy", None)
        benchmark.data_generator._write_manifest({"lineitem": partitioned})
    else:
        benchmark = wp_benchmark

    resolved = benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)

    assert isinstance(resolved, Path)
    assert pq.read_table(resolved).column("l_orderkey").to_pylist() == [1, 2]
    (tmp_path / paths[0]).unlink()
    assert get_table_files(read_source_manifest(tmp_path), "lineitem")[0]["is_directory"]
    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)


def test_primitives_manifest_keeps_current_tbl_selection_after_partitioned_parquet_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    benchmark = WritePrimitivesBenchmark(scale_factor=1, output_dir=tmp_path)
    bind_datagen_backend(benchmark, "legacy", None)
    generator = benchmark.data_generator
    tbl = tmp_path / "lineitem.tbl"
    tbl.write_text(_LINEITEM_ROW, encoding="utf-8")
    orders = tmp_path / "orders.tbl"
    orders.write_text(_ORDERS_ROW, encoding="utf-8")
    _write_lineitem_manifest(tmp_path, [tbl.name], 1, "tbl")
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest = read_source_manifest(tmp_path)
    manifest["tables"]["orders"] = {
        "formats": {
            "tbl": [
                {
                    "path": orders.name,
                    "size_bytes": orders.stat().st_size,
                    "row_count": 1,
                    "sha256": _fixture_sha256(orders),
                }
            ]
        }
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="parquet",
        schemas={"lineitem": generator.tpch_generator._build_schema_registry()["lineitem"]},
        options=ConversionOptions(partition_cols=["l_returnflag"]),
    )
    partitioned = tmp_path / "lineitem"
    generator._write_manifest({"lineitem": partitioned, "orders": orders})
    assert get_table_files(read_source_manifest(tmp_path), "lineitem")[0]["is_directory"]
    partitioned.rename(tmp_path / "old-lineitem")
    tpch = generator.tpch_generator
    monkeypatch.setattr(tpch, "_find_or_build_dbgen", lambda: tmp_path / "dbgen")
    monkeypatch.setattr(
        tpch.validator,
        "table_expectations",
        {name: replace(tpch.validator.table_expectations[name], expected_rows=1) for name in ("lineitem", "orders")},
    )
    monkeypatch.setattr(generator, "check_bulk_load_files_exist", lambda: True)

    assert generator.generate()["lineitem"] == tbl

    current = read_source_manifest(tmp_path)
    assert not get_table_files(current, "lineitem", "parquet")
    assert get_table_files(current, "lineitem")[0]["path"] == tbl.name
    resolved = benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)
    assert isinstance(resolved, Path)
    assert pq.read_table(resolved).column("l_orderkey").to_pylist() == [1]


@pytest.mark.parametrize("order_keys", [[99], [99, 100], None])
def test_sketch_rebuilds_tampered_tbl_conversion(
    wp_benchmark: WritePrimitivesBenchmark,
    tmp_path: Path,
    order_keys: list[int] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ["lineitem.tbl.1", "lineitem.tbl.2"]
    for key, path in enumerate(paths, start=1):
        (tmp_path / path).write_text(_LINEITEM_ROW.replace("1|", f"{key}|", 1), encoding="utf-8")
    _write_lineitem_manifest(tmp_path, paths, wp_benchmark.scale_factor, "tbl")
    cache = wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)
    assert isinstance(cache, Path)
    sidecar = cache.with_suffix(".sha256")
    checksum_read_sizes: list[int] = []
    if order_keys is None:
        with sidecar.open("ab") as stream:
            stream.write(b"extra")
        path_open = Path.open

        class BoundedChecksumReader(io.BufferedReader):
            def read(self, size: int = -1) -> bytes:
                assert 0 < size <= 65
                checksum_read_sizes.append(size)
                return super().read(size)

        def open_path(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            stream = path_open(path, mode, *args, **kwargs)
            if path == sidecar and mode == "rb":
                return BoundedChecksumReader(stream.detach())
            return stream

        monkeypatch.setattr(Path, "open", open_path)
    else:
        original = pq.read_table(cache).slice(0, len(order_keys))
        index = original.schema.get_field_index("l_orderkey")
        field = original.schema.field(index)
        pq.write_table(original.set_column(index, field, pa.array(order_keys, type=field.type)), cache)

    repaired = wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)

    assert isinstance(repaired, Path)
    assert pq.read_table(repaired).column("l_orderkey").to_pylist() == [1, 2]
    assert sidecar.stat().st_size == 64
    if order_keys is None:
        assert checksum_read_sizes and sum(checksum_read_sizes) <= 65


@pytest.mark.parametrize("manifest", ["{}", "{", '{"benchmark":"tpcds","scale_factor":1}'])
def test_unusable_manifest_disqualifies_local_globs(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "lineitem.tbl").write_text("not a fixture\n", encoding="utf-8")
    (tmp_path / "_datagen_manifest.json").write_text(manifest, encoding="utf-8")

    with pytest.raises(RuntimeError, match="Could not locate lineitem"):
        wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)


def test_multipart_discovery_ignores_partial_cache_and_reads_exact_manifest_shards(
    wp_benchmark: WritePrimitivesBenchmark, tmp_path: Path
) -> None:
    paths = [tmp_path / "east" / "part.parquet", tmp_path / "west" / "part.parquet"]
    for key, path in enumerate(paths, start=1):
        path.parent.mkdir()
        pq.write_table(pa.table({"l_orderkey": [key]}), path)
    _write_lineitem_manifest(tmp_path, [str(path.relative_to(tmp_path)) for path in paths], wp_benchmark.scale_factor)
    stale_cache = tmp_path / "_aggregate_state_sources" / "lineitem"
    stale_cache.mkdir(parents=True)
    (stale_cache / "0.parquet").write_bytes(paths[0].read_bytes())

    resolved = wp_benchmark._resolve_aggregate_source_path("lineitem", None, tmp_path, None)

    assert isinstance(resolved, list)
    assert pq.read_table(resolved).column("l_orderkey").to_pylist() == [1, 2]
