from __future__ import annotations

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox import SSB
from benchbox.core.expected_results import register_all_providers
from benchbox.core.expected_results.row_count_references import QUERY_IDS
from benchbox.core.expected_results.ssb_results import ssb_expected_row_counts
from benchbox.core.validation.query_validation import QueryValidator
from benchbox.core.validation.stream_checks import run_query_backend_context
from benchbox.utils.datagen_backend import DatagenBackendError, resolve_bound_backend, resolve_datagen_backend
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


def test_default_stays_legacy_with_compression_and_when_bound_to_legacy() -> None:
    compressed = SSB(scale_factor=1.0, compress_data=True, compression_type="zstd")
    assert not resolve_bound_backend(compressed).is_native
    assert resolve_datagen_backend("ssb", requested=None, scale_factor=1.0, compression=True).backend == "legacy"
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


def test_default_binding_falls_back_to_legacy_for_table_subsets_but_explicit_native_rejects_them(tmp_path) -> None:
    default = SSB(scale_factor=0.01, output_dir=tmp_path / "default")
    generator = default._impl.data_generator
    assert generator._native_applies(None)
    assert generator._native_applies(["date", "customer", "supplier", "part", "lineorder"])
    assert not generator._native_applies(["date"])
    default._impl.generate_data(["date"])
    assert not resolve_bound_backend(default._impl).is_native
    assert not generator.uses_native_datagen

    explicit = SSB(scale_factor=0.01, output_dir=tmp_path / "explicit")
    bind_datagen_backend(explicit, "native", resolve_bound_backend(default).version)
    assert explicit._impl.data_generator._native_applies(["date"])
    with pytest.raises(DatagenBackendError):
        explicit._impl.data_generator.generate_data(["date"])
