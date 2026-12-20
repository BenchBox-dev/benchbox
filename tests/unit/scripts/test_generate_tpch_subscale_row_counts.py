from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import zstandard

from benchbox.core.expected_results import row_count_references as references
from benchbox.core.expected_results.query_generation import current_query_generation_hash
from benchbox.core.expected_results.structural_bounds import StructuralBound
from benchbox.utils.datagen_backend import DatagenBackendSelection, manifest_backend_name
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_version import current_datagen_stamp

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "_project/scripts"
if not (SCRIPTS / "generate_tpch_subscale_row_counts.py").is_file():
    pytest.skip("the release tree has no row-count generator", allow_module_level=True)

sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_test", SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load("row_count_reference_generation")
tpch_generator = _load("generate_tpch_subscale_row_counts")
tpcds_generator = _load("generate_tpcds_subscale_row_counts")
ssb_generator = _load("generate_ssb_row_count_references")

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_QUERY_IDS = references.QUERY_IDS["tpch"]
_COUNTS = {query_id: int(query_id) for query_id in _QUERY_IDS}


def _both(counts: dict[str, int]) -> dict[str, dict[str, int]]:
    return {"duckdb": counts, "datafusion": counts}


def test_agreeing_engines_produce_the_agreed_counts() -> None:
    agreed, disagreements = gen.agree("stream 0", _QUERY_IDS, _both(_COUNTS))

    assert agreed == _COUNTS
    assert disagreements == []


def test_a_disagreement_names_the_stream_the_query_and_both_counts() -> None:
    other = {**_COUNTS, "15": 0}

    agreed, disagreements = gen.agree("stream 1", _QUERY_IDS, {"duckdb": _COUNTS, "datafusion": other})

    assert "15" not in agreed
    assert disagreements == ["stream 1 Q15: {'duckdb': 15, 'datafusion': 0}"]


def _count_with(tmp_path, cache, sql, *, data_sha256, calls, version="1.0") -> dict[str, int]:
    def counter(text: str) -> int:
        calls.append(text)
        return len(calls)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gen, "engine_versions", lambda: {"duckdb": version, "datafusion": "1.0"})
        return gen.counts_for_stream(
            {"duckdb": counter},
            cache,
            tmp_path / "counts.json",
            "duckdb",
            "stream0",
            ("1",),
            lambda query_id, dialect: sql,
            data_sha256=data_sha256,
        )


def test_cached_counts_are_reused_only_for_the_same_engine_version_sql_and_data(tmp_path) -> None:
    cache: dict[str, int] = {}
    calls: list[str] = []

    first = _count_with(tmp_path, cache, "select 1", data_sha256="a" * 64, calls=calls)
    again = _count_with(tmp_path, cache, "select 1", data_sha256="a" * 64, calls=calls)
    assert again == first
    assert len(calls) == 1

    _count_with(tmp_path, cache, "select 1", data_sha256="a" * 64, calls=calls, version="2.0")
    _count_with(tmp_path, cache, "select 2", data_sha256="a" * 64, calls=calls)
    _count_with(tmp_path, cache, "select 1", data_sha256="b" * 64, calls=calls)

    assert len(calls) == 4


def test_a_disagreement_stops_the_generator_and_writes_the_report(tmp_path) -> None:
    report = tmp_path / "disagreements.txt"

    with pytest.raises(SystemExit, match="Q15"):
        gen.report_disagreements("tpch", 1.0, ["stream 1 Q15: {'duckdb': 15, 'datafusion': 0}"], report)

    assert "Q15" in report.read_text(encoding="utf-8")


def _manifest(directory: Path, shards: dict[str, list[tuple[str, bytes]]], extra: dict | None = None) -> None:
    tables = {}
    for table, files in shards.items():
        for name, content in files:
            (directory / name).write_bytes(content)
        tables[table] = {"formats": {"tbl": [{"path": name} for name, _ in files]}}
    (directory / gen.MANIFEST_NAME).write_text(json.dumps({"tables": tables, **(extra or {})}), encoding="utf-8")


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    ("stale", "platform"),
    [(stale, "duckdb") for stale in ("backend", "scale", "generator-version", "engine-version", "data", "inventory")]
    + [
        ("database", "duckdb"),
        ("database", "datafusion"),
        ("wal", "duckdb"),
        ("receipt", "duckdb"),
        ("loader", "duckdb"),
        ("zstd", "duckdb"),
    ],
)
def test_ssb_reference_load_rebuilds_stale_data(tmp_path, monkeypatch, native, stale, platform) -> None:
    backend = "native" if native else "legacy"
    manifest_backend = manifest_backend_name(backend) if native else None
    engine_version = "1"
    generator_version = "1" if native else None
    binary_digest = None if native else "a" * 64
    monkeypatch.setattr(gen, "generator_binary_digest", lambda benchmark: binary_digest)
    import benchbox

    package = tmp_path / "package"
    package.mkdir()
    schema = package / "schema_specs.yaml"
    schema.write_text("columns: [original]", encoding="utf-8")
    monkeypatch.setattr(benchbox, "__file__", str(package / "__init__.py"))
    shard = "date.tbl.zst" if stale == "zstd" else "date.tbl"
    source = b"date|\n"
    if stale == "zstd":
        source = zstandard.ZstdCompressor().compress(source)
    monkeypatch.setattr(gen, "engine_versions", lambda: {platform: engine_version})
    monkeypatch.setattr(
        gen,
        "resolve_datagen_backend",
        lambda benchmark, requested, scale_factor: DatagenBackendSelection(
            benchmark, requested, "explicit", backend_version=generator_version
        ),
    )

    def run(command, root, env):
        option = command.index("--datagen-backend")
        assert command[option + 1] == backend
        assert env["BENCHBOX_OUTPUT_DIR"] == str(root)
        artifact = database_file(root)
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"loaded date\n")
        datagen = root / "datagen" / "ssb"
        datagen.mkdir(parents=True)
        _manifest(
            datagen,
            {"date": [(shard, source)]},
            {
                "benchmark": "ssb",
                "scale_factor": 0.01,
                **current_datagen_stamp(
                    "ssb",
                    backend=manifest_backend,
                    backend_version=generator_version,
                    output_stamp=registry_output_stamp("ssb", 0.01, generator_version) if native else None,
                ),
                "generator_binary_sha256": binary_digest,
            },
        )
        return SimpleNamespace(returncode=0)

    def database_file(root):
        database = root / "databases" / "ssb" / f"ssb.{platform}"
        return database / "date.parquet" if platform == "datafusion" else database

    monkeypatch.setattr(gen, "_run_load", run)
    original = gen.load_engine(tmp_path, platform, "ssb", 0.01, backend=backend)
    assert gen.load_engine(tmp_path, platform, "ssb", 0.01, backend=backend) == original

    datagen = gen.datagen_directory(original)
    manifest_path = datagen / gen.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if stale == "backend":
        manifest["generator_backend"] = "legacy" if native else references.NATIVE_REFERENCE_BACKEND
    elif stale == "scale":
        manifest["scale_factor"] = 1
    elif stale == "generator-version":
        if native:
            entries = manifest["output_contract_entries"]["freshness"]
            entries[next(iter(entries))] = "0" * 64
        else:
            binary_digest = "b" * 64
    elif stale == "engine-version":
        engine_version = "2"
    elif stale == "inventory":
        del manifest["tables"]
    elif stale == "database":
        database_file(original).write_bytes(b"stale loaded date\n")
    elif stale == "wal":
        database_file(original).with_suffix(".duckdb.wal").write_bytes(b"uncheckpointed")
    elif stale == "receipt":
        (original.parent / "reference-load.json").write_bytes(b"\xff")
    elif stale == "loader":
        schema.write_text("columns: [replacement]", encoding="utf-8")
    else:
        (datagen / shard).write_bytes(b"stale|\n")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    rebuilt = gen.load_engine(tmp_path, platform, "ssb", 0.01, backend=backend)
    assert rebuilt != original
    assert gen.load_engine(tmp_path, platform, "ssb", 0.01, backend=backend) == rebuilt


@pytest.mark.parametrize("producer", [tpch_generator, tpcds_generator])
def test_tpc_reference_reruns_stream_and_sample_evidence_after_rebuilding(tmp_path, monkeypatch, producer) -> None:
    from benchbox.core.tpcds.benchmark import runner as tpcds
    from benchbox.core.tpch import benchmark as tpch

    loader = producer.gen
    sample = producer.sample
    root = tmp_path / "load-original"
    observed = 2
    benchmark = SimpleNamespace(get_query=lambda *args, **kwargs: "stream")
    draw = SimpleNamespace(group="seedless", label="draw", seed=42, stream=0)
    monkeypatch.setattr(tpch, "TPCHBenchmark", lambda **kwargs: benchmark)
    monkeypatch.setattr(tpcds, "TPCDSBenchmark", lambda **kwargs: benchmark)
    monkeypatch.setattr(producer, "QUERY_IDS", {producer.BENCHMARK: ("1",)})
    monkeypatch.setattr(sample, "QUERY_IDS", producer.QUERY_IDS)
    monkeypatch.setattr(sample, "sample_groups", lambda benchmark: [])
    monkeypatch.setattr(sample, "draws_of", lambda groups: [draw])
    monkeypatch.setattr(sample, "agreement_subset", lambda draws: draws)
    monkeypatch.setattr(sample, "sql_factory", lambda *args: lambda draw: lambda *args: "sample")
    monkeypatch.setattr(sample, "structural_bound", lambda *args: StructuralBound(limit=3))
    monkeypatch.setattr(sample, "structural_bounds_identity", lambda benchmark: "test-query-generation")
    monkeypatch.setattr(loader, "REFERENCE_ENGINES", ("duckdb",))

    def load(*args, backend):
        assert backend == "legacy"
        return root

    monkeypatch.setattr(loader, "load_engine", load)
    monkeypatch.setattr(loader, "datagen_directory", lambda root: root)
    monkeypatch.setattr(loader, "data_checksum", lambda path: {"sha256": "same-source"})
    monkeypatch.setattr(loader, "open_counters", lambda roots: ({"duckdb": lambda sql: observed}, lambda: None))
    monkeypatch.setattr(loader, "engine_versions", lambda: {"duckdb": "1"})
    monkeypatch.setattr(
        loader,
        "generator_identity",
        lambda *args: {"data_stamp": {}, "query_generation": {"query_generation_hash": "test-query-generation"}},
    )
    monkeypatch.setattr(loader, "build_payload", lambda **kwargs: kwargs)
    monkeypatch.setattr(loader, "write", lambda payload: payload)

    first = producer.generate(0.01, [0], tmp_path)
    observed = 3
    assert producer.generate(0.01, [0], tmp_path)["streams"] == first["streams"]
    root = tmp_path / "load-rebuilt"
    rebuilt = producer.generate(0.01, [0], tmp_path)

    assert rebuilt["streams"][0]["row_counts"] == {"1": 3}
    assert rebuilt["integrity"]["invariant_counts"] == {"1": 3}
    if producer is tpcds_generator:
        assert rebuilt["streams"][1]["row_counts"] == {"1": 3}


@pytest.mark.parametrize(("count", "error"), [(100, None), (101, "Q1: 101"), (None, "no applicable bounds")])
def test_obt_integrity_only_reports_applied_structural_checks(tmp_path, monkeypatch, count, error) -> None:
    sample = tpch_generator.sample
    draw = SimpleNamespace(group="seedless", label="draw")
    query_ids = ("2",) if count is None else ("1", "2")
    monkeypatch.setattr(sample, "QUERY_IDS", {"tpcds_obt": query_ids})
    monkeypatch.setattr(sample, "agreement_subset", lambda draws: draws)
    monkeypatch.setattr(sample, "draws_of", lambda groups: [draw])
    monkeypatch.setattr(sample, "sql_factory", lambda *args: None)
    monkeypatch.setattr(sample, "counts_for_draws", lambda *args, **kwargs: {"draw": {"1": count, "2": 200}})
    monkeypatch.setattr(sample.gen, "REFERENCE_ENGINES", ("duckdb",))

    def sample_integrity() -> dict:
        integrity, _, _ = sample.integrity_section(
            "tpcds_obt",
            0.01,
            None,
            {},
            {},
            tmp_path / "unused-cache.json",
            tmp_path,
            versions={"duckdb": "1"},
            generator={
                "data_stamp": {},
                "query_generation": {"query_generation_hash": current_query_generation_hash("tpcds_obt")},
            },
            checksum={"sha256": "source"},
            regenerate="unused",
        )
        return integrity

    if error:
        with pytest.raises(SystemExit, match=error):
            sample_integrity()
    else:
        assert sample_integrity()["sample"]["structural_check"] == {"statements": 1, "violations": 0}


def test_ssb_recomputes_row_counts_and_digests_for_a_replacement_load(tmp_path, monkeypatch) -> None:
    from benchbox.core.ssb import benchmark as ssb

    producer = ssb_generator
    loader = producer.gen
    root = tmp_path / "load-original"
    rows = [(1,)]
    benchmark = SimpleNamespace(get_queries=lambda engine: {"Q1.1": "SELECT 1"})
    monkeypatch.setattr(ssb, "SSBBenchmark", lambda **kwargs: benchmark)
    monkeypatch.setattr(producer, "QUERY_IDS", {"ssb": ("1.1",)})
    monkeypatch.setattr(loader, "REFERENCE_ENGINES", ("duckdb",))
    monkeypatch.setattr(loader, "load_engine", lambda *args, **kwargs: root)
    monkeypatch.setattr(loader, "datagen_directory", lambda root: root)
    monkeypatch.setattr(loader, "data_checksum", lambda path: {"sha256": "same-source"})
    monkeypatch.setattr(loader, "generator_stamp", lambda path: {})
    monkeypatch.setattr(loader, "open_fetchers", lambda roots: ({"duckdb": lambda sql: rows}, lambda: None))
    monkeypatch.setattr(loader, "engine_versions", lambda: {"duckdb": "1"})
    monkeypatch.setattr(loader, "build_payload", lambda **kwargs: kwargs)
    monkeypatch.setattr(loader, "write", lambda payload: payload)

    original = producer.generate(0.01, tmp_path)
    root = tmp_path / "load-rebuilt"
    rows = [(2,), (3,)]
    rebuilt = producer.generate(0.01, tmp_path)

    assert rebuilt["streams"][0]["row_counts"] == {"1.1": 2}
    assert rebuilt["agreement"]["result_digests"] != original["agreement"]["result_digests"]


def test_the_data_checksum_is_stable_across_shard_listing_order_and_ignores_the_generation_time(tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    _manifest(
        first,
        {
            "orders": [("orders.tbl.1", b"a|\n"), ("orders.tbl.10", b"c|\n"), ("orders.tbl.2", b"b|\n")],
            "dbgen_version": [("dbgen_version.dat", b"2026-11-23 10:00:00")],
        },
    )
    _manifest(
        second,
        {
            "orders": [("orders.tbl.10", b"c|\n"), ("orders.tbl.2", b"b|\n"), ("orders.tbl.1", b"a|\n")],
            "dbgen_version": [("dbgen_version.dat", b"2026-11-24 11:11:11")],
        },
    )

    assert gen.data_checksum(first)["sha256"] == gen.data_checksum(second)["sha256"]
    assert "dbgen_version" not in gen.data_checksum(first)["tables"]


def test_reference_checksum_rejects_duplicate_shards(tmp_path) -> None:
    _manifest(tmp_path, {"orders": [("orders.parquet", b"data"), ("./orders.parquet", b"data")]})
    with pytest.raises(ValueError, match="Duplicate reference shard for orders"):
        gen.data_checksum(tmp_path)


def test_the_data_checksum_changes_when_a_table_changes(tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    _manifest(first, {"orders": [("orders.tbl", b"a|\n")]})
    _manifest(second, {"orders": [("orders.tbl", b"b|\n")]})

    assert gen.data_checksum(first)["sha256"] != gen.data_checksum(second)["sha256"]


def test_a_built_payload_is_a_valid_reference_with_full_provenance(tmp_path, monkeypatch) -> None:
    committed = json.loads(references.reference_path("tpch", 0.01).read_text(encoding="utf-8"))
    monkeypatch.setattr(references, "REFERENCE_DIR", tmp_path)
    payload = gen.build_payload(
        benchmark="tpch",
        scale_factor=0.01,
        streams={
            0: {"query_parameters": "qgen -d", "seed": None, "row_counts": _COUNTS},
            1: {"query_parameters": "qgen -d", "seed": None, "row_counts": _COUNTS},
        },
        versions={"duckdb": "1", "datafusion": "2"},
        generator=committed["provenance"]["generator"],
        checksum=committed["provenance"]["data_checksum"],
        agreement=gen.agreement_record("tpch", [0, 1]),
        regenerate="make row-count-references-regen",
        integrity=committed["integrity"],
    )

    path = gen.write(payload)

    reference = references.load_row_count_reference("tpch", 0.01)
    assert path.parent == tmp_path
    assert sorted(reference.streams) == [0, 1]
    assert reference.label == "agreement with duckdb 1, datafusion 2"
    assert reference.provenance["generated_on"]


def test_a_payload_without_agreement_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(references, "REFERENCE_DIR", tmp_path)
    payload = gen.build_payload(
        benchmark="ssb",
        scale_factor=0.01,
        streams={
            0: {"query_parameters": "fixed", "seed": None, "row_counts": dict.fromkeys(references.QUERY_IDS["ssb"], 1)}
        },
        versions={"duckdb": "1", "datafusion": "2"},
        generator={"data_generator": "ssb"},
        checksum={"algorithm": "x", "sha256": "0" * 64},
        agreement={"result": "disagree"},
        regenerate="make row-count-references-regen",
    )

    with pytest.raises(ValueError, match="identical"):
        gen.write(payload)


def test_the_tpch_generator_defaults_cover_the_recorded_scales_and_streams() -> None:
    assert set(tpch_generator.DEFAULT_SCALE_FACTORS) >= {0.01, 0.1, 1.0}
    assert set(tpch_generator.DEFAULT_STREAMS) >= {0, 1, 2}
    assert set(tpcds_generator.DEFAULT_STREAMS) >= {0, 1, 2, 3}
    assert set(ssb_generator.DEFAULT_SCALE_FACTORS) >= {0.01, 0.1, 1.0, 10.0}


def test_tpcds_variant_ids_split_into_query_number_and_variant() -> None:
    assert tpcds_generator._split("14a") == (14, "a")
    assert tpcds_generator._split("39b") == (39, "b")
    assert tpcds_generator._split("7") == (7, None)


def test_tpcds_sparse_streams_do_not_overwrite_power_streams(tmp_path, monkeypatch) -> None:
    from benchbox.core.tpcds.benchmark import runner

    module = tpcds_generator
    generator = module.gen
    sample = module.sample
    draws = [SimpleNamespace(group="seedless", label=f"draw{i}", seed=42, stream=i) for i in range(5)]
    monkeypatch.setattr(runner, "TPCDSBenchmark", lambda **kwargs: object())
    monkeypatch.setattr(generator, "load_engine", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(generator, "datagen_directory", lambda root: root)
    monkeypatch.setattr(generator, "data_checksum", lambda root: {"sha256": "a" * 64})
    monkeypatch.setattr(generator, "open_counters", lambda roots: ({}, lambda: None))
    monkeypatch.setattr(generator, "load_cache", lambda path: {})
    monkeypatch.setattr(generator, "counts_for_stream", lambda *args, **kwargs: {})
    monkeypatch.setattr(generator, "agree", lambda label, query_ids, by_engine: ({"1": 1}, []))
    monkeypatch.setattr(generator, "generator_identity", lambda *args: {})
    monkeypatch.setattr(generator, "engine_versions", dict)
    monkeypatch.setattr(generator, "agreement_record", lambda *args: {})
    monkeypatch.setattr(sample, "integrity_section", lambda *args, **kwargs: ({}, None, draws))
    monkeypatch.setattr(sample, "sample_groups", lambda benchmark: [])
    monkeypatch.setattr(sample, "sql_factory", lambda *args: None)
    monkeypatch.setattr(sample, "counts_for_draws", lambda *args, **kwargs: {draw.label: {} for draw in draws})
    monkeypatch.setattr(generator, "build_payload", lambda **kwargs: kwargs)
    monkeypatch.setattr(generator, "write", lambda payload: payload)

    result = module.generate(1.0, [0, 5], tmp_path)

    assert set(result["streams"]) == {0, 5, 6, 7, 8, 9, 10}
    assert result["streams"][5]["streams_index"] is None
    assert [result["streams"][i]["streams_index"] for i in range(6, 11)] == list(range(5))


def test_every_committed_tpch_reference_is_bound_to_the_current_query_templates() -> None:
    expected = current_query_generation_hash("tpch")

    for scale in references.reference_scales("tpch"):
        reference = references.load_row_count_reference("tpch", scale)
        assert reference.provenance["generator"]["query_generation"]["query_generation_hash"] == expected, scale


def test_open_counters_with_parquet_sources_reads_same_shards_in_duckdb_and_datafusion(tmp_path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    shard1 = tmp_path / "part1.parquet"
    shard2 = tmp_path / "part2.parquet"
    pq.write_table(pa.table({"k": ["01", "02"]}), shard1)
    pq.write_table(pa.table({"k": ["03"]}), shard2)

    counters, close = gen.open_counters({}, parquet_sources={"sample_tbl": [shard1, shard2]})
    try:
        assert set(counters) == {"duckdb", "datafusion"}
        assert counters["duckdb"]("SELECT k FROM sample_tbl WHERE k = '01'") == 1
        assert counters["datafusion"]("SELECT k FROM sample_tbl WHERE k = '01'") == 1
        assert counters["duckdb"]("SELECT k FROM sample_tbl") == 3
        assert counters["datafusion"]("SELECT k FROM sample_tbl") == 3
    finally:
        close()
