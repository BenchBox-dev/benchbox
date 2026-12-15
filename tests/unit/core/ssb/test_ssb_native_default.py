from __future__ import annotations

import json

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox import SSB
from benchbox.core.expected_results import register_all_providers
from benchbox.core.expected_results.row_count_references import QUERY_IDS
from benchbox.core.expected_results.ssb_results import ssb_expected_row_counts
from benchbox.core.validation.query_validation import QueryValidator
from benchbox.core.validation.stream_checks import run_query_backend_context
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    resolve_bound_backend,
    resolve_datagen_backend,
)
from benchbox.utils.native_datagen import bind_datagen_backend

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

SCALES = (0.01, 0.1, 1.0, 10.0)


def test_python_api_default_matches_the_cli_default_and_official_does_not_change_it() -> None:
    cli = resolve_datagen_backend("ssb", requested=None, scale_factor=1.0)
    bound = resolve_bound_backend(SSB(scale_factor=1.0))
    assert cli.backend == "native"
    assert bound.is_native
    assert bound.version == cli.backend_version
    assert resolve_bound_backend(SSB(scale_factor=1.0, official=True)).is_native


def test_default_stays_native_with_compression_and_legacy_when_bound_to_legacy() -> None:
    compressed = SSB(scale_factor=1.0, compress_data=True, compression_type="zstd")
    assert resolve_bound_backend(compressed).is_native
    explicit = SSB(scale_factor=1.0)
    bind_datagen_backend(explicit, "legacy", None)
    assert not resolve_bound_backend(explicit).is_native
    assert not explicit._impl.data_generator.uses_native_datagen


@pytest.mark.parametrize("scale", SCALES)
def test_default_run_validates_against_the_native_references(scale: float) -> None:
    register_all_providers()
    validator = QueryValidator()
    expected = ssb_expected_row_counts(scale, native=True)
    assert expected is not None
    assert set(expected) == set(QUERY_IDS["ssb"])
    with run_query_backend_context(resolve_bound_backend(SSB(scale_factor=scale))):
        for query, count in expected.items():
            ok = validator.validate_query_result("ssb", f"Q{query}", count, scale)
            assert ok.is_valid and ok.expected_row_count == count


def test_a_legacy_bound_run_validates_against_the_legacy_references() -> None:
    register_all_providers()
    validator = QueryValidator()
    benchmark = SSB(scale_factor=0.1)
    bind_datagen_backend(benchmark, "legacy", None)
    legacy = ssb_expected_row_counts(0.1)
    native = ssb_expected_row_counts(0.1, native=True)
    assert legacy is not None and native is not None
    query = next(query for query in legacy if legacy[query] != native[query])
    with run_query_backend_context(resolve_bound_backend(benchmark)):
        assert validator.validate_query_result("ssb", f"Q{query}", legacy[query], 0.1).is_valid
        assert not validator.validate_query_result("ssb", f"Q{query}", native[query], 0.1).is_valid


def test_a_table_subset_generates_only_the_requested_tables_natively(tmp_path) -> None:
    subset_dir, full_dir = tmp_path / "subset", tmp_path / "full"
    subset = SSB(scale_factor=0.01, output_dir=subset_dir)._impl
    manifest = subset_dir / "_datagen_manifest.json"
    generated = subset.generate_data(["supplier", "date"])
    assert set(generated) == {"supplier", "date"}
    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    assert recorded["generator_backend"] == NATIVE_BACKEND_NAME
    assert set(recorded["tables"]) == {"supplier", "date"}
    assert sorted(path.name for path in subset_dir.glob("*.tbl")) == ["date.tbl", "supplier.tbl"]
    assert resolve_bound_backend(subset).is_native

    full = SSB(scale_factor=0.01, output_dir=full_dir)._impl
    assert set(full.generate_data()) == {"date", "customer", "supplier", "part", "lineorder"}
    for table in ("supplier", "date"):
        assert (subset_dir / f"{table}.tbl").read_bytes() == (full_dir / f"{table}.tbl").read_bytes()
    assert set(json.loads((full_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))["tables"]) == {
        "date",
        "customer",
        "supplier",
        "part",
        "lineorder",
    }


def test_mixed_native_layout_converts_and_reuses_verified_parquet(tmp_path) -> None:
    import pyarrow.parquet as pq

    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
    from benchbox.core.runner.conversion import FormatConversionOrchestrator
    from benchbox.core.ssb.schema import TABLES

    benchmark = SSB(scale_factor=0.01, output_dir=tmp_path)._impl
    benchmark.data_generator._data_organization_config = DataOrganizationConfig(
        table_configs={"customer": [SortColumn(name="c_custkey")]}
    )
    benchmark.generate_data(["customer", "supplier"])
    converter = FormatConversionOrchestrator()
    manifest = tmp_path / "_datagen_manifest.json"
    converted = converter.convert_benchmark_tables(manifest, tmp_path, "parquet", TABLES)
    assert set(converted) == {"supplier"}
    assert pq.read_metadata(tmp_path / "supplier.parquet").num_rows == 20
    assert not converter.convert_benchmark_tables(manifest, tmp_path, "parquet", TABLES)


def test_full_generation_after_a_subset_replaces_the_partial_manifest(tmp_path) -> None:
    benchmark = SSB(scale_factor=0.01, output_dir=tmp_path)._impl
    benchmark.generate_data(["date"])
    assert set(benchmark.generate_data()) == {"date", "customer", "supplier", "part", "lineorder"}
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert len(manifest["tables"]) == 5


def test_an_unknown_table_is_rejected_before_any_generation(tmp_path) -> None:
    benchmark = SSB(scale_factor=0.01, output_dir=tmp_path)._impl
    with pytest.raises(ValueError, match="Invalid table names"):
        benchmark.generate_data(["unknown"])
    assert not (tmp_path / "_datagen_manifest.json").exists()


def test_explicit_legacy_generates_all_tables_with_a_legacy_manifest(tmp_path) -> None:
    benchmark = SSB(scale_factor=0.01, output_dir=tmp_path)._impl
    bind_datagen_backend(benchmark, "legacy", None)
    benchmark.generate_data(["date"])
    assert set(benchmark.generate_data()) == {"date", "customer", "supplier", "part", "lineorder"}
    assert "generator_backend" not in json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert not resolve_bound_backend(benchmark).is_native
