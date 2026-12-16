import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.mark.parametrize("backend", ["legacy", "native"])
def test_vector_width_changes_cache_and_result_identity(tmp_path, backend):
    import json
    import os

    from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
    from benchbox.utils.datagen_version import resolve_manifest_datagen_hash

    if backend == "native" and os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") != "1":
        pytest.importorskip("benchbox_datagen")

    def generator(width):
        return VectorSearchBenchmark(
            scale_factor=0.000001, dimensions=width, output_dir=tmp_path, datagen_backend=backend
        ).data_generator

    def generate(instance):
        instance.generate_data()
        return json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))

    first, second = generator(127), generator(128)
    original = generate(first)
    assert first.manifest_matches_datagen_identity(original)
    assert not second.manifest_matches_datagen_identity(original)
    assert not first.manifest_matches_datagen_identity({**original, "native_seed": 7})
    malformed = {"data_generation_configuration": {"options": {"dimensions": 127.0}}}
    assert not first.manifest_matches_datagen_identity({**original, **malformed})
    if backend == "native":
        assert not first.manifest_matches_datagen_identity({**original, "native_options": {"dimensions": 127.0}})
    for table in ("vectors", "vector_queries"):
        empty = {**original["tables"], table: {"formats": {"tbl": []}}}
        assert not first.manifest_matches_datagen_identity({**original, "tables": empty})
    split = {"formats": {"tbl": [{"row_count": 60}, {"row_count": 40}], "parquet": [{"row_count": 100}]}}
    tables = {**original["tables"], "vector_queries": split}
    assert first.manifest_matches_datagen_identity({**original, "tables": tables})
    for count in [0, -1, None, True, 99]:
        split["formats"]["parquet"][0]["row_count"] = count
        assert not first.manifest_matches_datagen_identity({**original, "tables": tables})
    tables = {**original["tables"], "vectors": [{"row_count": 0}]}
    assert not first.manifest_matches_datagen_identity({**original, "tables": tables})
    other = generate(second)
    assert resolve_manifest_datagen_hash(original) != resolve_manifest_datagen_hash(other)
    for digest in (None, other["data_generation_identity_hash"]):
        assert not first.manifest_matches_datagen_identity({**original, "data_generation_identity_hash": digest})
    if backend == "legacy":
        first.generate_data(tables=["vector_queries"])
        partial = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        assert not first.manifest_matches_datagen_identity(partial)
