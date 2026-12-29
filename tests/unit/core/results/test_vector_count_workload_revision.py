from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

import pytest

from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_COUNT_METADATA_KEY,
    VECTOR_SEARCH_COUNT_REVISION_SCALED,
    VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED,
    bundle_query_workload_tag,
    stored_query_workload_tag,
    vector_width_unknown,
)
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD
from benchbox.utils.datagen_contract_registry import (
    BUNDLE_FIELD,
    ENTRIES_FIELD,
    PURPOSE_FRESHNESS,
    PURPOSE_INTEGRITY,
    current_entries,
)
from benchbox.utils.datagen_version import compute_datagen_identity_hash

pytestmark = [pytest.mark.unit, pytest.mark.fast]

NATIVE = "benchbox-datagen"


def _bundle(benchmark: dict[str, Any]) -> dict[str, Any]:
    return {"benchmark": {"id": "vector_search", "scale_factor": 0.01, **benchmark}}


def _fixed_count_bundle() -> dict[str, Any]:
    return _bundle({"data_generator_backend": "legacy", "data_generation_hash": sha256(b"datagen-v1").hexdigest()})


def _native_bundle(version: str, width: int | None, *, stamped: bool = False) -> dict[str, Any]:
    benchmark: dict[str, Any] = {"data_generator_backend": NATIVE, "data_generator_backend_version": version}
    stamp = None
    if stamped:
        entries = current_entries("vector_search", PURPOSE_INTEGRITY)
        benchmark[BUNDLE_FIELD] = {"entries": {PURPOSE_INTEGRITY: entries}, EVIDENCE_CLASS_FIELD: "covered"}
        stamp = {ENTRIES_FIELD: {PURPOSE_FRESHNESS: entries}, EVIDENCE_CLASS_FIELD: "covered"}
    if width is not None:
        benchmark["dimensions"] = width
    benchmark["data_generation_hash"] = compute_datagen_identity_hash(
        "vector_search",
        {"options": {"dimensions": width}},
        backend=NATIVE,
        backend_version=version,
        scale_factor=0.01,
        output_stamp=stamp,
    )
    return _bundle(benchmark)


def test_size_scaled_count_contract_gets_its_own_revision_at_non_default_width() -> None:
    fixed = bundle_query_workload_tag(_fixed_count_bundle())
    unverified = bundle_query_workload_tag(_native_bundle("0.4.3", 1536))
    scaled = bundle_query_workload_tag(_native_bundle("0.4.4", 1536))

    assert fixed is None
    assert scaled == f"{VECTOR_SEARCH_COUNT_REVISION_SCALED}-1536"
    assert unverified == f"{VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED}-1536"
    assert len({fixed, unverified, scaled}) == 3


def test_each_width_gets_its_own_revision_in_files_and_trends(tmp_path) -> None:
    bundles = {width: _native_bundle("0.4.4", width) for width in (128, 384, 768, 1536)}

    assert bundle_query_workload_tag(bundles[128]) is None
    assert len({bundle_query_workload_tag(bundle) for bundle in bundles.values()}) == 4
    assert len({_trend_revision(tmp_path, str(width), bundle) for width, bundle in bundles.items()}) == 4


def test_non_default_width_with_unverified_identity_is_not_pooled_with_the_default() -> None:
    contradictory = _bundle({**_fixed_count_bundle()["benchmark"], "dimensions": 1536})
    malformed = _bundle({**_fixed_count_bundle()["benchmark"], "dimensions": "wide"})

    assert bundle_query_workload_tag(contradictory) == "vector-width-1536"
    assert bundle_query_workload_tag(malformed) == "vector-width-unknown"


def _unrecorded_width_bundle(version: str) -> dict[str, Any]:
    identity = {
        "base_constants_hash": sha256(b"datagen-v1benchmark-datagen-v2").hexdigest(),
        "benchmark_datagen_version": 2,
        "data_generation_version": 1,
        "configuration": None,
        "generator_backend": NATIVE,
        "generator_backend_version": version,
    }
    digest = sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    benchmark = {"data_generator_backend": NATIVE, "data_generator_backend_version": version}
    return _bundle({**benchmark, "data_generation_hash": digest})


def test_default_width_results_share_a_revision_across_count_contracts() -> None:
    tags = {
        bundle_query_workload_tag(_unrecorded_width_bundle("0.4.3")),
        bundle_query_workload_tag(_fixed_count_bundle()),
        bundle_query_workload_tag(_native_bundle("0.4.2", 128)),
        bundle_query_workload_tag(_native_bundle("0.4.3", 128)),
        bundle_query_workload_tag(_native_bundle("0.4.4", 128)),
        bundle_query_workload_tag(_native_bundle("0.4.5", 128, stamped=True)),
    }
    assert len(tags) == 1


def _trend_revision(tmp_path, name: str, bundle: dict[str, Any]) -> str:
    from benchbox.core.results.analytics import _load_trend_data_point

    path = tmp_path / f"{name}.json"
    bundle = {**bundle, "platform": {"name": "duckdb"}, "queries": [{"run_type": "measurement", "ms": 5.0}]}
    path.write_text(json.dumps(bundle), encoding="utf-8")
    point = _load_trend_data_point(path, None, None, "geometric_mean")
    assert point is not None
    return point["_workload_revision"]


def test_file_backed_trends_separate_count_contracts_at_non_default_width(tmp_path) -> None:
    fixed = _trend_revision(tmp_path, "fixed", _bundle({**_fixed_count_bundle()["benchmark"], "dimensions": 1536}))
    unverified = _trend_revision(tmp_path, "unverified", _native_bundle("0.4.3", 1536))
    scaled = _trend_revision(tmp_path, "scaled", _native_bundle("0.4.4", 1536))
    default_width = {
        _trend_revision(tmp_path, "fixed128", _fixed_count_bundle()),
        _trend_revision(tmp_path, "scaled128", _native_bundle("0.4.4", 128)),
    }

    assert len({fixed, unverified, scaled}) == 3
    assert VECTOR_SEARCH_COUNT_REVISION_SCALED in scaled
    assert len(default_width) == 1


def test_stamped_release_with_matching_entries_shares_the_earlier_scaled_revision() -> None:
    older = bundle_query_workload_tag(_native_bundle("0.4.4", 1536))
    newer = bundle_query_workload_tag(_native_bundle("0.4.5", 1536, stamped=True))
    assert older == newer
    assert VECTOR_SEARCH_COUNT_REVISION_SCALED in newer


def test_output_identical_benchmarks_get_no_generator_only_revision() -> None:
    def tpch(version: str) -> dict[str, Any]:
        return {
            "benchmark": {
                "id": "tpch",
                "scale_factor": 1.0,
                "data_generator_backend": NATIVE,
                "data_generator_backend_version": version,
            }
        }

    assert bundle_query_workload_tag(tpch("0.4.2")) is None
    assert bundle_query_workload_tag(tpch("0.4.5")) is None


def _stored_tags(tmp_path, benchmarks: dict[str, dict[str, Any]]) -> dict[str, str | None]:
    import json
    import sqlite3
    from datetime import datetime

    from benchbox.core.results.database import ResultDatabase
    from benchbox.core.results.models import BenchmarkResults

    db = ResultDatabase(tmp_path / "results.db")
    for name, section in benchmarks.items():
        db.store_result(
            BenchmarkResults(
                benchmark_name="vector_search",
                platform="duckdb",
                scale_factor=0.01,
                execution_id=name,
                vector_dimensions=section.get("dimensions"),
                data_generator_backend=section.get("data_generator_backend"),
                data_generator_backend_version=section.get("data_generator_backend_version"),
                data_generation_hash=section.get("data_generation_hash"),
                data_generator_output_contract=section.get(BUNDLE_FIELD),
                timestamp=datetime(2026, 1, 1),
                duration_seconds=1.0,
                total_queries=0,
                successful_queries=0,
                failed_queries=0,
                query_results=[],
            )
        )
    with sqlite3.connect(tmp_path / "results.db") as conn:
        rows = conn.execute("SELECT execution_id, metadata_json FROM results").fetchall()
    return {
        execution_id: stored_query_workload_tag("vector_search", json.loads(metadata or "{}"))
        for execution_id, metadata in rows
    }


def test_stored_results_separate_count_contracts_at_non_default_width(tmp_path) -> None:
    tags = _stored_tags(
        tmp_path,
        {
            "fixed": _fixed_count_bundle()["benchmark"],
            "unverified": _native_bundle("0.4.3", 1536)["benchmark"],
            "narrower": _native_bundle("0.4.4", 384)["benchmark"],
            "scaled": _native_bundle("0.4.4", 1536)["benchmark"],
            "scaled-stamped": _native_bundle("0.4.5", 1536, stamped=True)["benchmark"],
        },
    )
    assert tags["fixed"] is None
    assert tags["unverified"] == f"{VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED}-1536"
    assert tags["scaled"] == tags["scaled-stamped"] == f"{VECTOR_SEARCH_COUNT_REVISION_SCALED}-1536"
    assert tags["narrower"] == f"{VECTOR_SEARCH_COUNT_REVISION_SCALED}-384"


@pytest.mark.parametrize("stored", ["vector-count-scaled", "vector-count-unverified"])
def test_rows_stored_without_a_width_are_marked_unknown(stored) -> None:
    tag = stored_query_workload_tag("vector_search", {VECTOR_SEARCH_COUNT_METADATA_KEY: stored})
    assert tag == f"{stored}-unknown"
    assert vector_width_unknown(tag)
    assert not vector_width_unknown(f"{stored}-1536")


def test_stored_default_width_results_share_a_tag(tmp_path) -> None:
    tags = _stored_tags(
        tmp_path,
        {
            "fixed": _fixed_count_bundle()["benchmark"],
            "unverified": _native_bundle("0.4.3", 128)["benchmark"],
            "scaled": _native_bundle("0.4.4", 128)["benchmark"],
            "stamped": _native_bundle("0.4.5", 128, stamped=True)["benchmark"],
        },
    )
    assert set(tags.values()) == {None}
