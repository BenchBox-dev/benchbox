from __future__ import annotations

import base64
import importlib.util
import json
import os
import select
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.manifest.models import ConvertedFileEntry, ManifestV2, TableFormats
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    ORGANIZED_PARQUET_WRITER,
    PARQUET_ROW_GROUP_ROWS,
    PARQUET_WRITER_METADATA_KEY,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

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
        ("hidden", "unexpected Parquet output"),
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
            (tmp_path / "extra.PARQUET").touch()
        if defect == "hidden":
            (tmp_path / ".parquet").touch()
    with pytest.raises((ValueError, OSError), match=reason):
        harness._validate(tmp_path, path.name, 4 if defect == "rows" else 3, _SCHEMA, _SORT, 2, (0, 0))


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
def test_failed_sample_diagnostics_ignore_dangling_and_aliased_outputs(tmp_path: Path) -> None:
    valid = tmp_path / "table.Parquet"
    valid.write_bytes(b"PAR1")
    (tmp_path / "missing.parquet").symlink_to(tmp_path / "deleted")
    (tmp_path / "alias.parquet").symlink_to(valid)
    (tmp_path / ".parquet").write_bytes(b"abc")
    assert harness._observed_bytes(tmp_path) == 7


def test_rejects_empty_group_after_full_group(tmp_path: Path) -> None:
    path = tmp_path / "table.parquet"
    table = pa.table({"key": [1, 2]}).replace_schema_metadata(_WRITER_STAMP)
    with pq.ParquetWriter(path, table.schema, compression="none") as writer:
        writer.write_table(table)
        writer.write_table(table.slice(2))
    with pytest.raises(ValueError, match="unexpected Parquet row-group layout"):
        harness._validate(tmp_path, path.name, 2, _SCHEMA, _SORT, 2, (0, 0))


def test_detects_sort_inversion_between_batches(tmp_path: Path) -> None:
    path = tmp_path / "table.parquet"
    values = [*range(4096), -1]
    arrow = pa.table({"key": values}).replace_schema_metadata(_WRITER_STAMP)
    pq.write_table(arrow, path, compression="none", row_group_size=4096)
    with pytest.raises(ValueError, match="not globally sorted"):
        harness._validate(tmp_path, path.name, len(values), _SCHEMA, _SORT, 4096, (0, 0))


@pytest.mark.parametrize("corrupt", [False, True])
def test_payload_validation_compares_multisets_including_duplicate_keys(tmp_path: Path, corrupt: bool) -> None:
    path = tmp_path / "table.parquet"
    schema = pa.schema([("key", pa.int64()), ("embedding", pa.list_(pa.float32(), 2))])
    original = pa.table({"key": [2, 1, 1], "embedding": [[2, 0], [1, 0], [1, 0]]}, schema=schema)
    sorted_data = pa.table(
        {"key": [1, 1, 2], "embedding": [[1, 0], [0, 0] if corrupt else [1, 0], [2, 0]]}, schema=schema
    ).replace_schema_metadata(_WRITER_STAMP)
    pq.write_table(sorted_data, path, compression="none", row_group_size=2)
    expected = harness._payload_fingerprint(original.to_batches(max_chunksize=1))
    if corrupt:
        with pytest.raises(ValueError, match="changed the input payload"):
            harness._validate(tmp_path, path.name, 3, schema, _SORT, 2, expected)
    else:
        assert harness._validate(tmp_path, path.name, 3, schema, _SORT, 2, expected)["rows"] == 3


def test_vector_conversion_writes_fixed_size_float32_embeddings(tmp_path: Path) -> None:
    source = tmp_path / "vectors.csv"
    output = tmp_path / "vectors.parquet"
    source.write_text("id|embedding\n1|[0.25,-0.5]\n2|[0.75,1]\n", encoding="utf-8")
    schema = pa.schema([("id", pa.int64()), ("embedding", pa.list_(pa.float32(), 2))])
    harness._vector_parquet(source, output, schema, 2)
    table = pq.read_table(output)
    assert table.schema.field("embedding").type == pa.list_(pa.float32(), 2)
    assert table["embedding"].to_pylist() == [[0.25, -0.5], [0.75, 1.0]]


@pytest.mark.parametrize("case", ["vector", "coffeeshop"])
def test_typed_conversion_packs_across_parser_blocks(tmp_path: Path, case: str) -> None:
    source = tmp_path / "input.csv"
    output = tmp_path / "output.parquet"
    rows = 80_000
    if case == "vector":
        source.write_bytes(b"id|embedding\n" + b"1|[0.25,-0.5]\n" * rows)
        schema = pa.schema([("id", pa.int64()), ("embedding", pa.list_(pa.float32(), 2))])
        harness._vector_parquet(source, output, schema, 50_000)
    else:
        source.write_bytes(b"12345,12:34:56\n" * rows)
        schema = pa.schema([("id", pa.int64()), ("order_time", pa.time32("ms"))])
        harness._coffeeshop_parquet(source, output, schema, 50_000)
    metadata = pq.read_metadata(output)
    assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [50_000, 30_000]


@pytest.fixture
def paired_samples() -> list[dict[str, Any]]:
    return [
        {
            "backend": backend,
            "repetition": repetition,
            "rows": 2,
            "schema": "key: int64",
            "row_groups": [2],
            "cpu_scope": {"available_cpus": 10, "affinity": None},
            "pyarrow": pa.__version__,
            "reported_parallel": None if backend == "native" else 1,
            "payload": (2, 1 if backend == "native" else 2),
            "secondary_payloads": {"other": (6, 4)},
            "table_rows": {"table": 2, "other": 6},
            "wall_s": (1 if backend == "native" else 10) + repetition,
            "sampled_tree_peak_rss_mib": (2 if backend == "native" else 20) + repetition,
            "worker_setup_peak_rss_mib": 0.5,
            "worker_peak_rss_mib": (1 if backend == "native" else 19) + repetition,
            "parquet_bytes": 100,
            "backend_version": "1.0.0" if backend == "native" else None,
            "backend_module": "/wheel/benchbox_datagen/__init__.py" if backend == "native" else None,
        }
        for repetition in range(3)
        for backend in ("legacy", "native")
    ]


@pytest.mark.parametrize(
    ("budget", "meets"),
    [((2, 4), True), ((1, 4), False), ((2, 3), False), (None, None)],
)
def test_valid_pairs_score_measured_median_and_peak(
    paired_samples: list[dict[str, Any]], budget: tuple[float, int] | None, meets: bool | None
) -> None:
    assert harness._compare(paired_samples, 3, budget) == {
        "comparable": True,
        "native_beats_legacy": True,
        "native_meets_budget": meets,
        "summaries": {
            "native": {
                "median_wall_s": 2,
                "order_balanced_wall_s": 2,
                "max_sampled_tree_rss_mib": 4,
                "max_worker_rss_mib": 3,
            },
            "legacy": {
                "median_wall_s": 11,
                "order_balanced_wall_s": 11,
                "max_sampled_tree_rss_mib": 22,
                "max_worker_rss_mib": 21,
            },
        },
    }


@pytest.mark.parametrize("affinity", [None, [1, 3], [0, 1, 2, 3]])
def test_standard_runner_affinity_controls_qualification(
    paired_samples: list[dict[str, Any]], affinity: list[int] | None
) -> None:
    for sample in paired_samples:
        sample["cpu_scope"] = {"available_cpus": len(affinity or []), "affinity": affinity, "cpu_capacity": 4}
    result = harness._compare(paired_samples, 3, (2, 4), expected_linux_cpus=4)
    assert result["comparable"]
    assert result["native_beats_legacy"]
    if affinity == [0, 1, 2, 3]:
        assert result["native_meets_budget"] is True
    else:
        assert result["native_meets_budget"] is None
        assert result["native_budget"] is None
        assert "affinity" in result["qualification_reason"]


def test_setup_peak_cannot_win_or_fail_a_comparison(paired_samples: list[dict[str, Any]]) -> None:
    paired_samples[0]["worker_setup_peak_rss_mib"] = paired_samples[0]["worker_peak_rss_mib"] = 100
    result = harness._compare(paired_samples, 3, (2, 4))
    assert result["native_beats_legacy"] is None and result["native_meets_budget"] is None


def test_skew_rejects_matching_but_undersized_workloads() -> None:
    counts = {
        "nation": 24,
        "region": 5,
        "supplier": 10000,
        "customer": 150000,
        "part": 200000,
        "partsupp": 800000,
        "orders": 1500000,
        "lineitem": 6001215,
    }
    with pytest.raises(ValueError, match="TPC-H Skew"):
        harness._check_skew_rows(1.0, counts)


def test_larger_runner_or_different_checkout_cannot_qualify() -> None:
    job = {"runner_name": "host", "status": "in_progress", "head_sha": "abc", "labels": ["ubuntu-latest"]}
    assert harness._standard_runner([job], "host", "abc")
    assert not harness._standard_runner([job], "host", "xyz")
    assert not harness._standard_runner([{**job, "labels": ["large-ubuntu"]}], "host", "abc")


def test_worker_high_water_rejects_a_peak_missed_by_the_sampler(paired_samples: list[dict[str, Any]]) -> None:
    paired_samples[1]["worker_peak_rss_mib"] = 23
    result = harness._compare(paired_samples, 3, (2, 4))
    assert result["native_beats_legacy"] is False
    assert result["native_meets_budget"] is False


@pytest.mark.parametrize("index", [0, 1])
def test_correctness_only_run_can_validate_work_too_short_to_sample(
    paired_samples: list[dict[str, Any]], index: int
) -> None:
    paired_samples[index]["sampled_tree_peak_rss_mib"] = None
    result = harness._compare(paired_samples, 3, (2, 4))
    assert result["comparable"]
    assert result["native_beats_legacy"] is None
    assert result["native_meets_budget"] is None


def test_second_slot_speedup_is_not_a_backend_win(paired_samples: list[dict[str, Any]]) -> None:
    for sample in paired_samples:
        first = "legacy" if sample["repetition"] % 2 == 0 else "native"
        sample["wall_s"] = 15 if sample["backend"] == first else 10
    result = harness._compare(paired_samples, 3, (30, 30))
    assert result["native_beats_legacy"] is False


@pytest.mark.parametrize(("field", "value"), [("wall_s", 11), ("sampled_tree_peak_rss_mib", 22)])
def test_matching_legacy_is_not_an_improvement(paired_samples: list[dict[str, Any]], field: str, value: int) -> None:
    for sample in paired_samples:
        if sample["backend"] == "native":
            sample[field] = value
    result = harness._compare(paired_samples, 3, (30, 30))
    assert result["comparable"] and result["native_meets_budget"]
    assert result["native_beats_legacy"] is False


@pytest.mark.parametrize(
    "defect",
    [
        "failed",
        "duplicate",
        "zero_bytes",
        "wrong_rows",
        "wrong_secondary",
        "missing",
        "wrong_cpu",
        "wrong_parallel",
        "wrong_arrow",
        "no_arrow",
    ],
)
def test_invalid_pairs_never_report_comparative_or_absolute_success(
    defect: str, paired_samples: list[dict[str, Any]]
) -> None:
    samples = paired_samples
    if defect == "missing":
        samples.pop()
    else:
        samples[0].update(
            {
                "failed": {"failed": "exit -9"},
                "duplicate": {"repetition": 1},
                "zero_bytes": {"parquet_bytes": 0},
                "wrong_rows": {"rows": 3},
                "wrong_secondary": {"table_rows": {"table": 2, "other": 5}},
                "wrong_cpu": {"cpu_scope": {"available_cpus": 4, "affinity": None}},
                "wrong_parallel": {"reported_parallel": 2},
                "wrong_arrow": {"pyarrow": "different"},
                "no_arrow": {"pyarrow": None},
            }[defect]
        )
    result = harness._compare(samples, 3, (5, 5))
    assert not result["comparable"]
    assert "native_beats_legacy" not in result
    assert "native_meets_budget" not in result


@pytest.mark.parametrize("defect", [None, "missing", "short", "aliased", "hardlink", "wrong_header", "extra_parquet"])
def test_recounts_generated_files_and_requires_full_benchmark_inventory(tmp_path: Path, defect: str | None) -> None:
    header = "value,key" if defect == "wrong_header" else "key,value"
    csv_data = f'{header}\n1,"one\ntwo"\n' + ("" if defect == "short" else "2,three\n")
    csv_path = tmp_path / ("mem.parquet" if defect == "extra_parquet" else "other.csv")
    csv_path.write_text(csv_data, encoding="utf-8")
    table_path = tmp_path / "table.parquet"
    pq.write_table(pa.table({"key": [1]}), table_path)
    parquet_file = ConvertedFileEntry(table_path.name, table_path.stat().st_size, 1)
    csv_file = ConvertedFileEntry(csv_path.name, csv_path.stat().st_size, 2, metadata={"csv_has_header": True})
    csv_files = [csv_file, csv_file] if defect == "aliased" else [csv_file]
    if defect == "hardlink":
        link = tmp_path / "second.csv"
        link.hardlink_to(csv_path)
        csv_files.append(ConvertedFileEntry(link.name, link.stat().st_size, 2, metadata={"csv_has_header": True}))
    tables = {"table": TableFormats({"parquet": [parquet_file]})}
    if defect != "missing":
        tables["other"] = TableFormats({"csv": csv_files})
    manifest = ManifestV2(
        benchmark="test", scale_factor=1, tables=tables, extra_fields={"row_counts_source": "measured"}
    )
    columns = {"table": ["key"], "other": ["key", "value"]}
    if defect is None:
        assert harness._generated_rows(tmp_path, manifest, columns, "table") == {"table": 1, "other": 2}
    else:
        with pytest.raises(
            ValueError,
            match={
                "missing": "missing .*other",
                "short": "wrong generated row count for other",
                "aliased": "duplicate",
                "hardlink": "duplicate",
                "wrong_header": "wrong CSV header for other",
                "extra_parquet": "unexpected Parquet output",
            }[defect],
        ):
            harness._generated_rows(tmp_path, manifest, columns, "table")


@pytest.mark.parametrize("secondary", [True, False])
def test_repeated_backend_payload_must_be_stable(paired_samples: list[dict[str, Any]], secondary: bool) -> None:
    if secondary:
        paired_samples[2]["secondary_payloads"]["other"] = (6, 5)
    else:
        paired_samples[2]["payload"] = (2, 3)
    result = harness._compare(paired_samples, 3, (5, 5))
    assert not result["comparable"] and "legacy payload" in result["reason"]


def test_invalid_utf8_in_a_full_width_tbl_record_fails(tmp_path: Path) -> None:
    path = tmp_path / "nation.tbl"
    path.write_bytes(b"1|\xff|\n")
    manifest = ManifestV2(
        benchmark="tpch_skew",
        scale_factor=0.01,
        tables={"nation": TableFormats({"tbl": [ConvertedFileEntry(path.name, path.stat().st_size, 1)]})},
    )
    with pytest.raises(UnicodeDecodeError):
        harness._generated_rows(tmp_path, manifest, {"nation": ["key", "name"]}, None)


@pytest.mark.parametrize("digest", [None, "b" * 64])
def test_no_skew_comparison_without_one_legacy_binary(paired_samples: list[dict[str, Any]], digest: str | None) -> None:
    for sample in paired_samples:
        if sample["backend"] == "legacy":
            sample["generator_binary_sha256"] = "a" * 64
    paired_samples[2]["generator_binary_sha256"] = digest
    result = harness._compare(paired_samples, 3, (5, 5), require_dbgen=True)
    assert not result["comparable"] and "dbgen" in result["reason"]


def test_skew_rejects_a_consistent_but_defective_dbgen(paired_samples: list[dict[str, Any]]) -> None:
    from benchbox.utils.datagen_version import _DEFECTIVE_GENERATOR_BINARIES

    for sample in paired_samples:
        if sample["backend"] == "legacy":
            sample["generator_binary_sha256"] = next(iter(_DEFECTIVE_GENERATOR_BINARIES["dbgen"]))
    result = harness._compare(paired_samples, 3, (5, 5), require_dbgen=True)
    assert not result["comparable"] and "known-defective dbgen" in result["reason"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_reference_and_parquet_fingerprints_reject_nonfinite_cpu_metrics(bad):
    batch = pa.record_batch([pa.array([0.0, None, bad], type=pa.float64())], names=["usage_user"])
    assert harness._payload_fingerprint([batch.slice(0, 2)])[0] == 2
    with pytest.raises(ValueError, match="non-finite value in usage_user"):
        harness._payload_fingerprint([batch])


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -float("inf")])
def test_native_embedding_fingerprint_rejects_invalid_components(bad):
    vectors = pa.array([[1.0, 0.0], [0.25, bad]], type=pa.list_(pa.float32(), 2))
    batch = pa.record_batch([vectors], names=["embedding"])
    assert harness._payload_fingerprint([batch.slice(0, 1)])[0] == 1
    with pytest.raises(ValueError, match="invalid vector values in embedding"):
        harness._payload_fingerprint([batch.slice(1)])


@pytest.mark.parametrize("invalid", ["[0.25]", "null", "[0.25,null]", "[0.25,NaN]"])
def test_secondary_vector_requires_the_requested_dimensions(tmp_path: Path, invalid: str) -> None:
    from benchbox.core.vector_search.schema import TABLES

    path = tmp_path / "vector_queries.csv"
    path.write_bytes(b"1|[0.25,0.5]\n")
    manifest = ManifestV2(
        benchmark="vector_search",
        scale_factor=0.01,
        tables={"vector_queries": TableFormats({"csv": [ConvertedFileEntry(path.name, path.stat().st_size, 1)]})},
        extra_fields={"csv_delimiter": "|"},
    )
    schema = harness._output_schema("vector_search", SimpleNamespace(dimensions=2), TABLES["vector_queries"])
    (batch,) = harness._legacy_batches("vector_search", "vector_queries", tmp_path, manifest, schema)
    assert batch.column(1).to_pylist() == [[0.25, 0.5]]
    path.write_text(f"1|{invalid}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        list(harness._legacy_batches("vector_search", "vector_queries", tmp_path, manifest, schema))


def test_secondary_memory_metrics_require_integer_bytes(tmp_path: Path) -> None:
    from benchbox.core.tsbs_devops.schema import TSBS_DEVOPS_SCHEMA

    schema = harness._output_schema("tsbs_devops", None, TSBS_DEVOPS_SCHEMA["mem"])
    path = tmp_path / "mem.csv"
    header = ";".join(schema.names)
    row = "2026-01-01 00:00:00;host;16;12;4;10;2;0;25.0;75.0"
    path.write_text(f"{header}\n{row}\n", encoding="utf-8")
    manifest = ManifestV2(
        benchmark="tsbs_devops",
        scale_factor=0.01,
        tables={"mem": TableFormats({"csv": [ConvertedFileEntry(path.name, path.stat().st_size, 1)]})},
        extra_fields={"csv_has_header": True, "csv_delimiter": ";"},
    )
    (batch,) = harness._legacy_batches("tsbs_devops", "mem", tmp_path, manifest, schema)
    assert batch.column("total").to_pylist() == [16]
    path.write_text(f"{header}\n{row.replace(';16;', ';xx;')}\n", encoding="utf-8")
    with pytest.raises(pa.ArrowInvalid, match="xx"):
        harness._payload_fingerprint(harness._legacy_batches("tsbs_devops", "mem", tmp_path, manifest, schema))


def test_unquoted_fields_preserve_literal_quotes(tmp_path: Path) -> None:
    path = tmp_path / "rankings.csv"
    path.write_bytes(b'"word"\n')
    manifest = ManifestV2(
        benchmark="amplab",
        scale_factor=0.01,
        tables={"rankings": TableFormats({"csv": [ConvertedFileEntry(path.name, path.stat().st_size, 1)]})},
        extra_fields={"csv_quote": None},
    )
    schema = pa.schema([("word", pa.string())])
    (batch,) = harness._legacy_batches("amplab", "rankings", tmp_path, manifest, schema)
    assert batch.to_pylist() == [{"word": '"word"'}]


def test_legacy_row_estimates_do_not_replace_physical_counts(tmp_path: Path) -> None:
    path = tmp_path / "nation.tbl"
    path.write_bytes(b"1|a|\n2|b|\n")
    manifest = ManifestV2(
        benchmark="tpch_skew",
        scale_factor=0.01,
        tables={"nation": TableFormats({"tbl": [ConvertedFileEntry(path.name, path.stat().st_size, 0)]})},
    )
    assert harness._generated_rows(tmp_path, manifest, {"nation": ["key", "name"]}, None) == {"nation": 2}


@pytest.mark.parametrize(("fmt", "content"), [("tbl", b"1|a|\n2|\n"), ("csv", b"1,a\n2\n")])
def test_truncated_secondary_record_fails_even_when_count_matches(tmp_path: Path, fmt: str, content: bytes) -> None:
    path = tmp_path / f"nation.{fmt}"
    path.write_bytes(content)
    manifest = ManifestV2(
        benchmark="tpch_skew",
        scale_factor=0.01,
        tables={"nation": TableFormats({fmt: [ConvertedFileEntry(path.name, len(content), 2)]})},
        extra_fields={"row_counts_source": "measured"},
    )
    with pytest.raises(ValueError, match="width for nation"):
        harness._generated_rows(tmp_path, manifest, {"nation": ["key", "name"]}, None)


def test_ssb_comparison_matches_the_specification_part_domain_at_ten() -> None:
    from benchbox.core.ssb.generator import SSBDataGenerator

    generator = SSBDataGenerator(scale_factor=10)
    harness._match_ssb_domains(generator, 10)
    assert len(generator._date_objects()) == 2556
    assert int(generator.base_parts * generator.scale_factor) == 800_000


@pytest.mark.parametrize(
    ("case", "scale", "rows", "memory_cap", "budget"),
    [
        ("ssb", 1, PARQUET_ROW_GROUP_ROWS, None, (12, 1024)),
        ("ssb", 10, PARQUET_ROW_GROUP_ROWS, None, (120, 2048)),
        ("tpch_skew", 10, PARQUET_ROW_GROUP_ROWS, None, (200, 4096)),
        ("amplab", 1, PARQUET_ROW_GROUP_ROWS, None, (20, 1024)),
        ("joinorder_synthetic", 10, PARQUET_ROW_GROUP_ROWS, None, (200, 2048)),
        ("ssb", 0.01, PARQUET_ROW_GROUP_ROWS, None, None),
        ("ssb", 1, 8, None, None),
        ("ssb", 1, PARQUET_ROW_GROUP_ROWS, "10", None),
    ],
)
def test_budget_applies_once_to_canonical_plain_rows_for_default_layout(
    case: str, scale: float, rows: int, memory_cap: str | None, budget: tuple[float, int] | None
) -> None:
    assert harness._budget(case, scale, rows, memory_cap) == budget


def test_budget_host_requires_actual_maintainer_or_hosted_workflow_context() -> None:
    assert harness._budget_host("darwin", "arm64", {}, 2.99, True)
    assert not harness._budget_host("darwin", "arm64", {}, 3, True)
    assert not harness._budget_host("darwin", "arm64", {"BENCHBOX_TEST_SESSION_OWNER": "stale"}, 0, False)
    assert not harness._budget_host("darwin", "x86_64", {}, 0, True)
    hosted = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "BenchBox-dev/BenchBox",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_ARCH": "X64",
        "ImageOS": "ubuntu24",
        "ImageVersion": "20261201",
    }
    assert harness._budget_host("linux", "x86_64", hosted, 0, False)
    assert not harness._budget_host("linux", "x86_64", {}, 0, False)
    assert not harness._budget_host("linux", "x86_64", {**hosted, "RUNNER_ENVIRONMENT": "self-hosted"}, 0, False)
    assert not harness._budget_host("linux", "x86_64", {**hosted, "GITHUB_EVENT_NAME": "pull_request"}, 0, False)


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_qualification_refuses_an_unapproved_host_before_sampling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ARROW_DEFAULT_MEMORY_POOL", raising=False)
    monkeypatch.delenv(harness.MEMORY_CAP_ENV, raising=False)
    workdir = tmp_path / "uncreated"
    monkeypatch.setattr(harness, "_budget_host", lambda *args: False)
    monkeypatch.setattr(sys, "argv", ["measure", "--workdir", str(workdir), "--released-wheel", "released.whl"])
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert "budget qualification requires quiet macOS arm64" in capsys.readouterr().err
    assert not workdir.exists()


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_explicit_default_layout_cannot_qualify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ARROW_DEFAULT_MEMORY_POOL", raising=False)
    monkeypatch.delenv(harness.MEMORY_CAP_ENV, raising=False)
    command = ["measure", "--workdir", str(tmp_path), "--released-wheel", "released.whl", "--row-group-rows", "122880"]
    monkeypatch.setattr(sys, "argv", command)
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert "default layout" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("system", "storage", "reference", "approved"),
    [
        ("linux", {"fstype": "ext4", "source": "/dev/sda1", "id": 5, "maj:min": "8:1"}, {"id": 5}, True),
        ("linux", {"fstype": "ext4", "source": "/dev/sda1", "id": 6, "maj:min": "8:1"}, {"id": 5}, False),
        ("linux", {"fstype": "tmpfs", "source": "tmpfs", "id": 5, "maj:min": "0:5"}, {"id": 5}, False),
        ("linux", {"fstype": "ext4", "source": "/dev/loop0", "id": 5, "maj:min": "7:0"}, {"id": 5}, False),
        ("darwin", {"fstype": "apfs", "system_data_volume": True}, {}, True),
        ("darwin", {"fstype": "apfs", "system_data_volume": False}, {}, False),
    ],
)
def test_scratch_qualification_uses_local_backing_filesystem(
    system: str, storage: dict[str, Any], reference: dict[str, Any], approved: bool
) -> None:
    assert harness._approved_scratch(storage, system, reference) is approved


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_unapproved_scratch_retains_diagnostics_but_cannot_pass_absolute_gate(
    tmp_path: Path,
    paired_samples: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheel = {"version": "0.4.1", "module": "/released/benchbox_datagen/__init__.py"}
    mount = {"fstype": "tmpfs", "source": "tmpfs", "id": 7, "maj:min": "0:7"}
    monkeypatch.setattr(harness, "_budget_host", lambda *args: True)
    monkeypatch.setattr(harness, "_require_qualified_checkout", lambda *args: None)
    monkeypatch.setattr(harness, "_verified_wheel", lambda *args: wheel)
    monkeypatch.setattr(harness, "_storage_provenance", lambda *args: mount)
    monkeypatch.setattr(harness, "_host_cpu_count", lambda: 4)
    for row in paired_samples:
        row["cpu_scope"] = {"available_cpus": 4, "affinity": [0, 1, 2, 3], "cpu_capacity": 4}
    monkeypatch.delenv(harness.MEMORY_CAP_ENV, raising=False)
    monkeypatch.delenv("ARROW_DEFAULT_MEMORY_POOL", raising=False)
    samples = {(sample["backend"], sample["repetition"]): sample for sample in paired_samples}

    def sample(
        case: str, scale: float, root: Path, backend: str, timeout: float, rows: int, repeat: int, wheel_root: Path
    ) -> dict:
        return {**samples[backend, repeat], "backend_version": wheel["version"], "backend_module": wheel["module"]}

    monkeypatch.setattr(harness, "_sample", sample)
    monkeypatch.setattr(
        sys, "argv", ["measure", "--case", "coffeeshop", "--workdir", str(tmp_path), "--released-wheel", "released.whl"]
    )
    assert harness.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["host"]["storage"]["fstype"] == "tmpfs"
    assert "scratch filesystem" in report["settings"]["qualification_reason"]
    assert report["settings"]["qualification"] == "diagnostic"
    assert report["results"][0]["comparable"] is True
    assert report["results"][0]["native_budget"] is None


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_coffeeshop_pair_requires_temporal_output(tmp_path: Path, paired_samples: list[dict[str, Any]]) -> None:
    samples = [
        harness._sample("coffeeshop", 0.01, tmp_path, backend, 90, PARQUET_ROW_GROUP_ROWS, 0)
        for backend in ("legacy", "native")
    ]
    legacy, native = samples
    assert "failed" not in legacy, legacy.get("failed")
    assert "order_time: time32[ms]" in legacy["schema"]
    assert legacy["pyarrow"] == pa.__version__
    assert legacy["rows"] > 0
    if "failed" in native:
        assert "unexpected Parquet schema" in native["failed"] and "order_time: string" in native["failed"]
        for sample in paired_samples:
            sample["schema"] = legacy["schema"]
        assert harness._compare(paired_samples, 3, (12, 1024))["comparable"]
        paired_samples[1]["failed"] = native["failed"]
        assert harness._compare(paired_samples, 3, (12, 1024)) == {
            "comparable": False,
            "reason": "missing or failed samples",
        }
    else:
        assert legacy["schema"] == native["schema"]
        assert legacy["table_rows"] == native["table_rows"]


def test_parent_cpu_quota_restricts_all_workers(tmp_path: Path, paired_samples: list[dict[str, Any]]) -> None:
    leaf = tmp_path / "parent" / "worker"
    leaf.mkdir(parents=True)
    (leaf / "cgroup.procs").write_text(f"{os.getpid()}\n", encoding="ascii")
    (leaf / "cpu.max").write_text("max 100000", encoding="ascii")
    (leaf.parent / "cpu.max").write_text("50000 100000", encoding="ascii")
    capacity = harness._linux_cpu_capacity(tmp_path, "0::/parent/worker")
    assert capacity == 0.5
    (leaf / "cpu.max").unlink()
    assert harness._linux_cpu_capacity(tmp_path, "0::/parent/worker") == 0.5
    (leaf.parent / "cpu.max").unlink()
    assert harness._linux_cpu_capacity(tmp_path, "0::/parent/worker") == os.cpu_count()
    (leaf / "cgroup.procs").write_text("", encoding="ascii")
    assert harness._linux_cpu_capacity(tmp_path, "0::/parent/worker") is None
    for row in paired_samples:
        row["cpu_scope"] = {"available_cpus": 4, "affinity": [0, 1, 2, 3], "cpu_capacity": capacity}
    assert harness._compare(paired_samples, 3, (2, 4), expected_linux_cpus=4)["native_budget"] is None


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_nondefault_arrow_allocator_cannot_qualify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ARROW_DEFAULT_MEMORY_POOL", "system")
    monkeypatch.setattr(sys, "argv", ["measure", "--workdir", str(tmp_path), "--released-wheel", "released.whl"])
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert "unset ARROW_DEFAULT_MEMORY_POOL" in capsys.readouterr().err


def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path.parent / f"{tmp_path.name}-gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))


def _commit_generator(root: Path, monkeypatch: pytest.MonkeyPatch, seed: int = 1) -> Path:
    _isolated_git(root, monkeypatch)
    subprocess.run(["git", "init", "-q", "--template="], cwd=root, check=True)
    source = root / "generator.py"
    source.write_text(f"seed = {seed}\n", encoding="utf-8")
    subprocess.run(["git", "add", source.name], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Record generator",
        ],
        cwd=root,
        check=True,
    )
    return source


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_unreported_generator_changes_prevent_qualification(tmp_path: Path, monkeypatch, flag: str) -> None:
    monkeypatch.setattr(harness, "REPO", tmp_path)
    source = _commit_generator(tmp_path, monkeypatch)
    assert not harness._checkout_dirty()
    subprocess.run(["git", "update-index", flag, source.name], cwd=tmp_path, check=True)
    source.write_text("seed = 2\n", encoding="utf-8")
    assert harness._checkout_dirty()


def test_git_probes_ignore_inherited_repository_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    measured, sibling = tmp_path / "measured", tmp_path / "sibling"
    measured.mkdir()
    sibling.mkdir()
    source = _commit_generator(measured, monkeypatch)
    _commit_generator(sibling, monkeypatch, seed=7)
    expected = subprocess.check_output(["git", "-C", str(measured), "rev-parse", "HEAD"], encoding="utf-8")
    source.write_text("seed = 2\n", encoding="utf-8")
    monkeypatch.setattr(harness, "REPO", measured)
    monkeypatch.setenv("GIT_DIR", str(sibling / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sibling))
    assert harness._checkout_dirty()
    assert harness._checkout_head() == expected.strip()


def test_git_probes_refuse_a_checkout_nested_in_another_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_generator(tmp_path, monkeypatch)
    nested = tmp_path / "nested"
    nested.mkdir()
    monkeypatch.setattr(harness, "REPO", nested)
    with pytest.raises(ValueError, match="measured checkout"):
        harness._checkout_head()


@pytest.mark.parametrize("extension", ["benchbox/core/generator.abi3.so", "sitecustomize.abi3.so"])
def test_ignored_compiled_generator_prevents_qualification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extension: str
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".git/info/exclude").write_text("*.so\n__pycache__/\n", encoding="utf-8")
    monkeypatch.setattr(harness, "REPO", tmp_path)
    package = tmp_path / "benchbox" / "core"
    (package / "__pycache__").mkdir(parents=True)
    (package / "__pycache__" / "generator.pyc").touch()
    assert not harness._checkout_dirty()
    (tmp_path / extension).touch()
    assert harness._checkout_dirty()


def test_mixed_native_builds_cannot_be_pooled(paired_samples: list[dict[str, Any]]) -> None:
    next(s for s in paired_samples if s["backend"] == "native" and s["repetition"] == 1)["backend_version"] = "1.0.1"
    assert harness._compare(paired_samples, 3, None) == {
        "comparable": False,
        "reason": "missing or inconsistent native build identity",
    }


@pytest.mark.parametrize("field", ["backend_version", "backend_module"])
def test_native_build_identity_is_required(paired_samples: list[dict[str, Any]], field: str) -> None:
    for sample in paired_samples:
        if sample["backend"] == "native":
            sample[field] = None
    assert harness._compare(paired_samples, 3, None)["comparable"] is False


def test_wheel_label_alone_does_not_verify_released_build(tmp_path: Path) -> None:
    lock = tomllib.loads((harness.REPO / "uv.lock").read_text(encoding="utf-8"))
    pin = next(package for package in lock["package"] if package["name"] == "benchbox-datagen")
    wheel = tmp_path / Path(pin["wheels"][0]["url"]).name
    wheel.write_bytes(b"locally built artifact")
    with pytest.raises(ValueError, match="does not match the released benchbox-datagen pin"):
        harness._verified_wheel(wheel, tmp_path / "private")


def test_tsbs_worker_includes_host_generation_in_measured_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.core.tsbs_devops import benchmark
    from benchbox.core.tsbs_devops.generator import TSBSDevOpsDataGenerator

    class SmallTSBS(benchmark.TSBSDevOpsBenchmark):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(num_hosts=2, duration_days=1, interval_seconds=43_200, **kwargs)

    generate_hosts = TSBSDevOpsDataGenerator._generate_host_metadata
    boundaries = []

    def observe_hosts(generator: TSBSDevOpsDataGenerator) -> None:
        boundaries.append(((tmp_path / harness.WORK_START).exists(), (tmp_path / harness.WORK_END).exists()))
        generate_hosts(generator)

    monkeypatch.setattr(benchmark, "TSBSDevOpsBenchmark", SmallTSBS)
    monkeypatch.setattr(TSBSDevOpsDataGenerator, "_generate_host_metadata", observe_hosts)
    harness._measure("tsbs_devops", 0.01, tmp_path, "legacy", 2)
    receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert boundaries == [(True, False)]
    assert receipt["table_rows"]["tags"] == 2
    assert receipt["table_rows"]["cpu"] == 4


def test_worker_removes_both_rayon_overrides_but_preserves_memory_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAYON_NUM_THREADS", "2")
    monkeypatch.setenv("RAYON_RS_NUM_CPUS", "3")
    monkeypatch.setenv("DSS_DIST", "custom.dss")
    monkeypatch.setenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES", "42")
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, "override")
    env = harness._worker_env()
    assert "RAYON_NUM_THREADS" not in env
    assert "RAYON_RS_NUM_CPUS" not in env
    assert "DSS_DIST" not in env
    assert env[DATA_ORGANIZATION_ENV] == ""
    assert env["BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES"] == "42"


@pytest.mark.parametrize("key", ["MallocScribble", "PYTHONMALLOC", "MALLOC_CONF", "GLIBC_TUNABLES", "LD_PRELOAD"])
def test_qualified_workers_exclude_allocator_controls(monkeypatch, key):
    monkeypatch.setenv(key, "1")
    assert key not in harness._worker_env(qualified=True)


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
@pytest.mark.parametrize(("elapsed", "on_time"), [(0.99, True), (1.01, False), (-1.0, False), (float("nan"), False)])
def test_worker_completion_time_decides_deadline_even_after_late_poll(tmp_path, monkeypatch, elapsed, on_time):
    clock = iter((10.0, 12.0))
    monkeypatch.setattr(harness, "mono_time", lambda: next(clock))
    reader, writer = harness.socket.socketpair(type=harness.socket.SOCK_DGRAM)
    with reader, writer:
        writer.send(str(10 + elapsed).encode())
        worker = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
        _, failure = harness._observe(tmp_path, 1, worker, reader)
    assert (failure is None) == on_time


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_finished_worker_requires_completion_evidence(tmp_path):
    reader, writer = harness.socket.socketpair(type=harness.socket.SOCK_DGRAM)
    with reader, writer:
        worker = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
        _, failure = harness._observe(tmp_path, 1, worker, reader)
    assert failure == "missing worker completion timestamp"


@pytest.mark.parametrize(("even", "odd"), [(10, 16), (13, 9)])
def test_absolute_wall_budget_uses_the_overall_median(paired_samples, even, odd):
    for sample in paired_samples:
        first = sample["repetition"] % 2
        sample["wall_s"] = (odd if first else even) if sample["backend"] == "native" else 20
    result = harness._compare(paired_samples, 3, (12, 10))
    assert result["native_beats_legacy"]
    assert result["summaries"]["native"]["median_wall_s"] == even
    assert result["summaries"]["native"]["order_balanced_wall_s"] == (even + odd) / 2
    assert result["native_meets_budget"] is (even <= 12)


def test_skew_rejects_modified_distributions(paired_samples, tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "REPO", tmp_path)
    binary = tmp_path / "benchbox" / "_binaries" / "tpc-h" / f"{sys.platform}-{harness.platform.machine()}" / "dbgen"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"binary")
    binary.with_name("dists.dss").write_bytes(b"approved")
    for sample in paired_samples:
        if sample["backend"] == "legacy":
            sample.update(harness._dbgen_inputs(binary))
    assert harness._compare(paired_samples, 3, (5, 5), require_dbgen=True)["comparable"]
    paired_samples[0]["distributions_sha256"] = "f" * 64
    assert not harness._compare(paired_samples, 3, (5, 5), require_dbgen=True)["comparable"]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX signals")
@pytest.mark.parametrize("code,status", [("pass", 0), ("import os; os.kill(os.getpid(), 9)", -9)])
def test_missing_completion_keeps_worker_exit_status(tmp_path, monkeypatch, code, status):
    launch = harness._managed_worker
    monkeypatch.setattr(harness, "_managed_worker", lambda cmd, **kw: launch([sys.executable, "-c", code], **kw))
    sample = harness._sample("ssb", 0.01, tmp_path, "native", 5, 2, 0)
    assert "missing worker completion timestamp" in sample["failed"]
    assert sample["worker_returncode"] == status


def test_late_exit_does_not_bypass_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "elapsed_seconds", lambda start: 1.1)
    worker = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
    assert harness._observe(tmp_path, 1, worker) == (0, "timed out after 1 s")


def test_process_tree_peak_excludes_worker_setup_and_validation(tmp_path: Path) -> None:
    rss = [(90, 10), (20, 30), (40, 25), (99, 99)]
    step = 0
    child = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=rss[step][1]))
    parent = SimpleNamespace(
        children=lambda recursive: [child],
        memory_info=lambda: SimpleNamespace(rss=rss[step][0]),
    )

    def status() -> str:
        nonlocal step
        step += 1
        if step == 1:
            (tmp_path / harness.WORK_START).touch()
        if step == 3:
            (tmp_path / harness.WORK_END).touch()
        return psutil.STATUS_ZOMBIE if step == 4 else psutil.STATUS_RUNNING

    parent.status = status
    assert harness._observe(tmp_path, 1, parent) == (65, None)


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
def test_sample_reports_output_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    observe_worker = harness._observe

    def observe(root, timeout, parent, completion, start):
        output = root / "loop.parquet"
        output.symlink_to(output)
        receipt = {
            "expected_schema": base64.b64encode(_SCHEMA.serialize()).decode(),
            "output": output.name,
            "expected_rows": 1,
            "expected_payload": [1, 2],
        }
        (root / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        return observe_worker(root, timeout, parent, completion, start)

    launch = harness._managed_worker

    def complete(cmd, **kwargs):
        code = (
            "import socket, sys; from benchbox.utils.clock import mono_time; "
            "socket.socket(fileno=int(sys.argv[1])).send(str(mono_time()).encode())"
        )
        return launch([sys.executable, "-c", code, cmd[-1]], **kwargs)

    monkeypatch.setattr(harness, "_managed_worker", complete)
    monkeypatch.setattr(harness, "_observe", observe)
    result = harness._sample("coffeeshop", 0.01, tmp_path, "legacy", 5, 2, 0)
    assert "loop.parquet" in result["failed"]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_qualified_worker_skips_user_site_startup_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    site_probe = "import site; print(site.getusersitepackages())"
    user_site = Path(
        subprocess.check_output(
            [sys.executable, "-c", site_probe], env={**os.environ, "HOME": str(home)}, encoding="utf-8"
        ).strip()
    )
    user_site.mkdir(parents=True)
    (user_site / "usercustomize.py").write_text("import builtins; builtins.USER_HOOK = True\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    launch = harness._managed_worker
    seen: dict[str, Any] = {}

    def inspect(cmd, **kwargs):
        code = (
            "import builtins, os, pathlib, sys; "
            "pathlib.Path(os.environ['TMPDIR'], 'seen').write_text(repr(hasattr(builtins, 'USER_HOOK')))"
        )
        seen["env"] = kwargs["env"]
        return launch([*cmd[: cmd.index("-m")], "-c", code], **kwargs)

    monkeypatch.setattr(harness, "_managed_worker", inspect)
    monkeypatch.setattr(harness, "_observe", lambda *args: (0, None))
    workdir = tmp_path / "work"
    workdir.mkdir()
    marker = []
    real_run = harness.tempfile.TemporaryDirectory

    class Recording(real_run):
        def __exit__(self, *exc):
            seen_file = Path(self.name, "seen")
            marker.append(seen_file.read_text(encoding="utf-8") if seen_file.exists() else None)
            return super().__exit__(*exc)

    monkeypatch.setattr(harness.tempfile, "TemporaryDirectory", Recording)
    harness._sample("coffeeshop", 0.01, workdir, "native", 5, 2, 0, wheel_root=tmp_path / "wheel")
    assert marker == ["False"]
    assert not {"PYTHONSTARTUP", "PYTHONHOME"} & seen["env"].keys()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize("status", [0, 3])
def test_exited_worker_leaves_no_descendant_holding_the_pipe(status: int, tmp_path: Path) -> None:
    command = [sys.executable, "-c", f"import os,time\nif os.fork(): os._exit({status})\ntime.sleep(10)"]
    with harness._managed_worker(command, stdout=subprocess.PIPE, start_new_session=True) as worker:
        assert harness._observe(tmp_path, 3, psutil.Process(worker.pid))[1] is None
    assert worker.returncode == status
    with worker.stdout as stream:
        readable, _, _ = select.select([stream], [], [], 2)
        assert readable and stream.read() == b""


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX process groups")
def test_timeout_stops_in_group_children_before_returning(tmp_path: Path) -> None:
    with harness._managed_worker(
        [
            sys.executable,
            "-c",
            "import os, time\nif not os.fork(): print('ready', flush=True)\ntime.sleep(5)",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    ) as worker:
        assert worker.stdout is not None
        readable, _, _ = select.select([worker.stdout], [], [], 3)
        assert readable and worker.stdout.readline() == b"ready\n"
        _, failure = harness._observe(tmp_path, 0.01, psutil.Process(worker.pid))
        assert failure == "timed out after 0.01 s"
    with worker.stdout as stream:
        readable, _, _ = select.select([stream], [], [], 1)
        assert readable and stream.read() == b""
