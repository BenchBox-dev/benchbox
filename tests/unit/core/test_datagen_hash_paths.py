from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.benchmark_registry import BENCHMARK_METADATA, get_benchmark_metadata
from benchbox.core.manifest import ManifestV1, load_manifest, upgrade_v1_to_v2, write_manifest
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import (
    LifecyclePhases,
    _attach_datagen_version,
    _ensure_data_generated,
    _populated_tables_are_valid,
    _validate_manifest_if_present,
    run_benchmark_lifecycle,
)
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_version import (
    DATA_GENERATION_VERSION,
    compute_base_constants_hash,
    current_datagen_stamp,
    manifest_datagen_is_current,
)
from benchbox.utils.native_datagen import bind_datagen_backend
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class _FakeCompiler:
    def __init__(self, paths: dict[str, Path], delegate: Any) -> None:
        self._paths = paths
        self._delegate = delegate

    def get_binary_path(self, binary_name: str) -> Path | None:
        if binary_name in self._paths:
            return self._paths[binary_name]
        return self._delegate.get_binary_path(binary_name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


@pytest.fixture
def fake_tpc_binaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    from benchbox.utils import tpc_compilation

    real_get_tpc_compiler = tpc_compilation.get_tpc_compiler
    dbgen = tmp_path / "_bin" / "dbgen"
    dsdgen = tmp_path / "_bin" / "dsdgen"
    dbgen.parent.mkdir(parents=True, exist_ok=True)
    dbgen.write_bytes(b"dbgen-test-binary")
    dsdgen.write_bytes(b"dsdgen-test-binary")
    paths = {"dbgen": dbgen, "dsdgen": dsdgen}
    monkeypatch.setattr(
        "benchbox.utils.tpc_compilation.get_tpc_compiler",
        lambda **kwargs: _FakeCompiler(paths, real_get_tpc_compiler(**kwargs)),
    )
    return paths


@pytest.mark.parametrize(
    "benchmark_id",
    [
        "ssb",
        "tpch_skew",
        "amplab",
        "h2odb",
        "flightdata",
        "nyctaxi",
        "joinorder_synthetic",
        "joinorder",
        "tpcds_obt",
    ],
)
def test_attach_datagen_version_matches_canonical_benchmark_id(
    tmp_path: Path, fake_tpc_binaries: dict[str, Path], benchmark_id: str
) -> None:
    meta = get_benchmark_metadata(benchmark_id)
    assert meta is not None
    scale_factor = 1.0 if benchmark_id == "joinorder" else 0.01
    config = BenchmarkConfig(
        name=benchmark_id,
        display_name=meta["display_name"],
        scale_factor=scale_factor,
        options={},
    )
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = tmp_path
    bind_datagen_backend(benchmark, "legacy", None)

    manifest: dict[str, Any] = {
        "benchmark": benchmark_id,
        "scale_factor": scale_factor,
        **current_datagen_stamp(benchmark_id),
    }
    if benchmark_id == "tpch_skew":
        from benchbox.utils.datagen_version import compute_datagen_identity_hash

        identity = benchmark.data_generator.skew_config.datagen_identity()
        manifest["skew_configuration"] = identity
        manifest["skew_configuration_hash"] = benchmark.data_generator.skew_config.datagen_identity_hash()
        manifest["data_generation_identity_hash"] = compute_datagen_identity_hash(
            "tpch_skew",
            identity,
            scale_factor=scale_factor,
        )
    elif benchmark_id == "flightdata":
        expected_months = [f"{year}-{month:02d}" for year, month in benchmark.downloader._months]
        manifest["source_contract_id"] = benchmark.downloader.source_contract_id()
        manifest["source_provenance"] = {
            "source_mode": "synthetic",
            "source_contract_id": benchmark.downloader.source_contract_id(),
            "months_requested": expected_months,
            "months_downloaded": 0,
            "months_synthetic": len(expected_months),
            "downloaded_months": [],
            "synthetic_months": expected_months,
            "expected_sha256": {},
            "observed_sha256": {},
            "promotion_eligible": False,
        }
    elif benchmark_id == "joinorder":
        import hashlib

        stub_bytes = b"PAR1canonical"
        stub_sha = hashlib.sha256(stub_bytes).hexdigest()
        manifest["manifest_hash"] = benchmark._data_manifest.manifest_hash
        manifest["tables"] = {}
        for table in benchmark._data_manifest.tables:
            (tmp_path / table.file).write_bytes(stub_bytes)
            object.__setattr__(table, "sha256", stub_sha)
            manifest["tables"][table.name] = {"formats": {"parquet": [{"path": table.file}]}}
    elif benchmark_id == "tpcds_obt":
        from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_columns

        manifest["dimension_mode"] = benchmark.dimension_mode
        manifest["channels"] = list(benchmark.channels)
        manifest["output_format"] = benchmark.output_format
        (tmp_path / f"{OBT_TABLE_NAME}_manifest.json").write_text(
            json.dumps(
                {
                    "table": OBT_TABLE_NAME,
                    "mode": benchmark.dimension_mode,
                    "channels": list(benchmark.channels),
                    "column_count": len(get_obt_columns(benchmark.dimension_mode)),
                    "coverage": {"enforced": False},
                }
            ),
            encoding="utf-8",
        )

    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = benchmark.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached = _attach_datagen_version(result, benchmark, config=config)

    assert attached.data_generation_version == DATA_GENERATION_VERSION
    assert isinstance(attached.data_generation_hash, str) and len(attached.data_generation_hash) == 64
    assert attached.data_generator_backend == (manifest.get("generator_backend") or "legacy")
    assert build_result_payload(attached)["benchmark"]["data_generator_backend"] == attached.data_generator_backend
    if benchmark_id == "flightdata":
        assert attached.flightdata_source_provenance == manifest["source_provenance"]


def test_tpcds_obt_rejects_raw_tpcds_manifest(tmp_path: Path, fake_tpc_binaries: dict[str, Path]) -> None:
    config = BenchmarkConfig(name="tpcds_obt", display_name="TPC-DS-OBT", scale_factor=0.01, options={})
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = tmp_path

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "tpcds", "scale_factor": 0.01, **current_datagen_stamp("tpcds")}),
        encoding="utf-8",
    )

    result = benchmark.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached = _attach_datagen_version(result, benchmark, config=config)

    assert attached.data_generation_version is None
    assert attached.data_generation_hash is None


def test_tpchavoc_declares_tpch_data_source_and_attaches_hash(
    tmp_path: Path, fake_tpc_binaries: dict[str, Path]
) -> None:
    config = BenchmarkConfig(name="tpchavoc", display_name="TPC-Havoc", scale_factor=0.01, options={})
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = tmp_path

    assert BENCHMARK_METADATA["tpchavoc"]["data_source"] == "tpch"
    assert benchmark.get_data_source_benchmark() == "tpch"

    (tmp_path / "nation.tbl").write_bytes(b"0|ALGERIA|0|comment|\n")
    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "tables": {"nation": {"formats": {"tbl": [{"path": "nation.tbl", "size_bytes": 21, "row_count": 1}]}}},
        **current_datagen_stamp("tpch"),
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    valid, _data, presence = _validate_manifest_if_present(benchmark, config)
    assert (valid, presence) == (True, "present")

    result = benchmark.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached = _attach_datagen_version(result, benchmark, config=config)
    assert attached.data_generation_version == DATA_GENERATION_VERSION
    assert attached.data_generation_hash == compute_base_constants_hash("tpch")


@pytest.mark.parametrize("path_kind", ["local", "cloud", "databricks"])
def test_staged_manifest_observation_keeps_generation_provenance(tmp_path: Path, path_kind: str) -> None:
    from benchbox.core.runner.runner import _begin_load_observation
    from benchbox.utils.cloud_storage import CloudStagingPath, DatabricksPath

    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options={})
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = {
        "local": tmp_path,
        "cloud": CloudStagingPath(str(tmp_path), "s3://bucket/cache"),
        "databricks": DatabricksPath(str(tmp_path), "dbfs:/Volumes/catalog/schema/volume"),
    }[path_kind]
    bind_datagen_backend(benchmark, "legacy", None)
    file = tmp_path / "_datagen_manifest.json"
    assert _begin_load_observation(None, benchmark).manifest == {}
    file.write_text(
        json.dumps({"benchmark": "tpch", "scale_factor": 0.01, **current_datagen_stamp("tpch", backend="legacy")})
    )
    observed = _begin_load_observation(None, benchmark)
    file.unlink()
    result = benchmark.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached = _attach_datagen_version(result, benchmark, config=config, loaded_input=observed)
    assert attached.data_generation_hash == compute_base_constants_hash("tpch")
    assert attached.data_generation_layout is None


@pytest.mark.parametrize("platform", ["DuckDB", "DataFusion"])
def test_cached_native_parquet_exports_selected_format_without_request(
    tmp_path: Path, platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hashlib import file_digest

    import duckdb
    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core.manifest import input_observation
    from benchbox.core.manifest.input_observation import finish_materialized_input, prepare_materialized_input
    from benchbox.core.runner.runner import _populate_tables_from_manifest
    from benchbox.platforms.duckdb import DuckDBAdapter
    from tests.unit.scripts.explorer_pipeline.conftest import verified_parquet_receipt

    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options={})
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = tmp_path
    bind_datagen_backend(benchmark, "benchbox-datagen", "0.3.0")
    parquet = tmp_path / "nation.parquet"
    (tmp_path / "nation.tbl").write_text("99|OTHER|0|not selected|\n")
    checksums = {}
    receipt = verified_parquet_receipt("b" * 64)
    for name in receipt["tables"]:
        path = tmp_path / f"{name}.parquet"
        pq.write_table(pa.table({"key": [1]}), path, compression="snappy")
        with path.open("rb") as stream:
            checksums[path.name] = file_digest(stream, "sha256").hexdigest()
    stamp = "b" * 64
    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "formats": ["parquet"],
        "format_preference": ["parquet"],
        "tables": {
            "nation": {
                "formats": {
                    "parquet": [{"path": "nation.parquet", "size_bytes": 4, "row_count": 1}],
                    "tbl": [{"path": "nation.tbl", "size_bytes": 24, "row_count": 1}],
                }
            }
        },
        **current_datagen_stamp("tpch", backend="benchbox-datagen", backend_version="0.3.0"),
        "parquet_writer": "native-test-writer",
        "parquet_row_group_size": 128,
        "parquet_data_generation_identity_hash": stamp,
        "native_parquet_layout_v2": receipt,
        "native_parquet_file_checksums": checksums,
    }
    for name in receipt["tables"].keys() - {"nation"}:
        manifest["tables"][name] = {
            "formats": {"parquet": [{"path": f"{name}.parquet", "size_bytes": 4, "row_count": 1}]}
        }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert _populate_tables_from_manifest(benchmark) is not None
    if platform == "DuckDB":
        adapter = DuckDBAdapter()
        with duckdb.connect() as con:

            def replace_input(row: int) -> int:
                from benchbox.core.results.comparison_identity import native_layout_digest

                replacement = parquet.with_suffix(".replacement")
                pq.write_table(pa.table({"key": [2]}), replacement, compression="zstd")
                replacement.replace(parquet)
                with parquet.open("rb") as stream:
                    checksums[parquet.name] = file_digest(stream, "sha256").hexdigest()
                new_tables = {
                    **receipt["tables"],
                    "nation": verified_parquet_receipt(stamp, "ZSTD")["tables"]["nation"],
                }
                replacement_receipt = {
                    **receipt,
                    "tables": new_tables,
                    "digest": native_layout_digest(stamp, new_tables),
                }
                (tmp_path / "_datagen_manifest.json").write_text(
                    json.dumps({**manifest, "native_parquet_layout_v2": replacement_receipt}), encoding="utf-8"
                )
                return row

            con.create_function("replace_input", replace_input, side_effects=True)
            for name in receipt["tables"]:
                con.execute(f'CREATE TABLE {name}("key" BIGINT)')
            from benchbox.platforms.base.data_loading import DataLoader
            from benchbox.utils import clock

            now = 0.0
            finished_loading = False
            load_files = DataLoader._load_file_based_data

            def timed_load(loader, source):
                nonlocal now, finished_loading
                rows = load_files(loader, source)
                now += 2
                finished_loading = True
                return rows

            digest_file = input_observation._file_sha256

            def slow_digest(stream):
                nonlocal now
                assert finished_loading
                now += 10
                return digest_file(stream)

            with monkeypatch.context() as ctx:
                ctx.setattr(clock, "perf_counter", lambda: now)
                ctx.setattr(DataLoader, "_load_file_based_data", timed_load)
                ctx.setattr(input_observation, "_file_sha256", slow_digest)
                _, load_seconds, _ = adapter.load_data(benchmark, con, str(tmp_path))
            assert load_seconds == 2.0
            assert now == 2.0 + 10.0 * len(receipt["tables"])
            captured_before_swap = prepare_materialized_input(manifest, tmp_path, benchmark.tables)
            assert con.execute('SELECT replace_input("key") FROM nation').fetchall() == [(1,)]
            assert finish_materialized_input(*captured_before_swap, len(benchmark.tables)).layout is None
    else:
        datafusion = pytest.importorskip("datafusion")
        from benchbox.platforms.datafusion import DataFusionAdapter

        adapter = DataFusionAdapter(working_dir=tmp_path / "datafusion")
        context = datafusion.SessionContext()
        adapter.load_data(benchmark, context, tmp_path)
        assert context.sql('SELECT "key" FROM nation').collect()[0].column(0).to_pylist() == [1]
    result = benchmark.create_enhanced_benchmark_result(platform=platform, query_results=[])
    attached = _attach_datagen_version(result, benchmark, config=config, loaded_input=adapter.loaded_input)
    payload = build_result_payload(attached)
    assert not payload.get("config", {}).get("table_format")
    assert payload["benchmark"]["data_generation_hash"] == stamp
    assert payload["benchmark"]["data_generation_format"] == "parquet"
    if platform == "DuckDB":
        assert payload["benchmark"]["data_generation_layout"] == receipt
        stale = finish_materialized_input(
            *prepare_materialized_input(manifest, tmp_path, benchmark.tables), len(benchmark.tables)
        )
        assert stale.format == "parquet" and stale.layout is None
    else:
        assert "data_generation_layout" not in payload["benchmark"]
    reused = _attach_datagen_version(
        benchmark.create_enhanced_benchmark_result(platform=platform, query_results=[]),
        benchmark,
        config=config,
        loaded_input=adapter.loaded_input,
        dataset_identity_established=False,
    )
    reused_provenance = build_result_payload(reused)["benchmark"]
    assert reused_provenance["data_generation_format"] == "unrecorded"
    assert "data_generation_layout" not in reused_provenance

    (tmp_path / "region.tbl").write_text("0|AFRICA|comment|\n")
    manifest["tables"]["region"] = {"formats": {"tbl": [{"path": "region.tbl", "size_bytes": 18, "row_count": 1}]}}
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    observation, _ = prepare_materialized_input(
        manifest, tmp_path, {**benchmark.tables, "region": tmp_path / "region.tbl"}
    )
    mixed = _attach_datagen_version(
        benchmark.create_enhanced_benchmark_result(platform="DuckDB", query_results=[]),
        benchmark,
        config=config,
        loaded_input=observation,
    )
    mixed_provenance = build_result_payload(mixed)["benchmark"]
    assert mixed_provenance["data_generation_format"] == "unrecorded"
    assert "data_generation_layout" not in mixed_provenance


def test_native_parquet_layout_uses_actual_footer_codec(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core.manifest import ManifestV2
    from benchbox.utils.format_converters import ConversionOptions, ConversionResult

    path = tmp_path / "nation.parquet"
    runner = FormatConversionOrchestrator()

    def stamp(codec: str) -> tuple[str, str]:
        pq.write_table(pa.table({"key": [1, 2]}), path, compression=codec)
        manifest = ManifestV2(
            benchmark="tpch",
            scale_factor=0.01,
            tables={},
            format_preference=[],
            extra_fields={"generator_backend": "benchbox-datagen", "generator_backend_version": "0.3.0"},
        )
        result = ConversionResult(
            output_files=[path],
            row_count=2,
            source_size_bytes=0,
            output_size_bytes=path.stat().st_size,
            converted_at="2026-12-07T00:00:00Z",
            conversion_options={"row_group_size": 128},
            metadata={"parquet_writer": "native-test-writer"},
        )
        runner._update_manifest_with_results(
            manifest,
            {"nation": result},
            target_format="parquet",
            output_dir=tmp_path,
            effective_options=ConversionOptions(row_group_size=128),
        )
        return str(manifest.extra_fields["parquet_data_generation_identity_hash"]), str(
            manifest.extra_fields["native_parquet_layout_v2"]["digest"]
        )

    snappy_old, snappy = stamp("snappy")
    zstd_old, zstd = stamp("zstd")
    assert snappy_old == zstd_old
    assert snappy != zstd
    assert stamp("snappy") == (snappy_old, snappy)


def test_v1_to_v2_manifest_upgrade_and_conversion_preserve_provenance(
    tmp_path: Path, fake_tpc_binaries: dict[str, Path]
) -> None:
    from benchbox.core.ssb.generator import SSBDataGenerator
    from benchbox.core.tpcds.generator.filesystem import FileArtifactMixin

    ssb_dir = tmp_path / "ssb"
    ssb_dir.mkdir()
    date_file = ssb_dir / "date.tbl"
    date_file.write_text(
        "19920101|January 1, 1992|Wednesday|January|1992|199201|Jan1992|4|1|1|1|1992|Winter|0|0|1|0|\n",
        encoding="utf-8",
    )
    SSBDataGenerator(scale_factor=0.01, output_dir=ssb_dir)._write_manifest(ssb_dir, {"date": date_file})
    ssb_manifest_path = ssb_dir / "_datagen_manifest.json"

    loaded_v1 = load_manifest(ssb_manifest_path)
    assert isinstance(loaded_v1, ManifestV1)
    upgraded = upgrade_v1_to_v2(loaded_v1)
    assert upgraded.extra_fields.get("data_generation_version") == DATA_GENERATION_VERSION
    assert upgraded.extra_fields.get("base_constants_hash") == compute_base_constants_hash("ssb")

    from benchbox.core.ssb.benchmark import SSBBenchmark

    ssb_bench = SSBBenchmark(scale_factor=0.01, output_dir=ssb_dir)
    orchestrator = FormatConversionOrchestrator()
    orchestrator.convert_benchmark_tables(
        manifest_path=ssb_manifest_path,
        output_dir=ssb_dir,
        target_format="parquet",
        schemas=ssb_bench.get_schema(),
    )

    converted_manifest = json.loads(ssb_manifest_path.read_text(encoding="utf-8"))
    assert converted_manifest["data_generation_version"] == DATA_GENERATION_VERSION
    assert converted_manifest["base_constants_hash"] == compute_base_constants_hash("ssb")
    assert manifest_datagen_is_current(converted_manifest, benchmark="ssb", expected_table_format="parquet") is True

    tpcds_dir = tmp_path / "tpcds"
    tpcds_dir.mkdir()
    dat_file = tpcds_dir / "store_sales.dat"
    dat_file.write_bytes(b"1|2|3|\n")

    class _Writer(FileArtifactMixin):
        def __init__(self) -> None:
            self.scale_factor = 0.01
            self.parallel = 1
            self._manifest_entries: dict[str, Any] = {}

        def should_use_compression(self) -> bool:
            return False

    _Writer()._write_manifest(tpcds_dir, {"store_sales": [dat_file]})
    tpcds_manifest_path = tpcds_dir / "_datagen_manifest.json"
    tpcds_v2 = upgrade_v1_to_v2(load_manifest(tpcds_manifest_path))
    write_manifest(tpcds_v2, tpcds_manifest_path)
    rewritten_tpcds = json.loads(tpcds_manifest_path.read_text(encoding="utf-8"))
    assert manifest_datagen_is_current(rewritten_tpcds, benchmark="tpcds") is True


def test_tpcds_obt_writes_stamped_datagen_manifest(
    tmp_path: Path, fake_tpc_binaries: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_columns

    out_dir = tmp_path / "tpcds_obt"
    src_dir = tmp_path / "tpcds_src"
    bench = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=out_dir, tpcds_source_dir=src_dir, output_format="parquet")
    bind_datagen_backend(bench, "legacy", None)

    monkeypatch.setattr(bench, "_data_generator", SimpleNamespace(generate=dict))

    def _fake_transform(**kwargs: Any) -> dict[str, Path]:
        table_path = out_dir / f"{OBT_TABLE_NAME}.parquet"
        table_path.write_bytes(b"PAR1fake")
        obt_manifest_path = out_dir / f"{OBT_TABLE_NAME}_manifest.json"
        obt_manifest_path.write_text(
            json.dumps(
                {
                    "table": OBT_TABLE_NAME,
                    "mode": "full",
                    "channels": list(bench.channels),
                    "column_count": len(get_obt_columns("full")),
                    "rows_total": 42,
                    "output_file": table_path.name,
                    "output_format": "parquet",
                    "file_size_bytes": table_path.stat().st_size,
                    "scale_factor": 0.01,
                    "coverage": {"enforced": False, "missing_sold_dates": 0, "missing_items": 0},
                }
            ),
            encoding="utf-8",
        )
        return {"table": table_path, "manifest": obt_manifest_path}

    monkeypatch.setattr(bench, "_obt_transformer", SimpleNamespace(transform=_fake_transform))

    bench.generate_data()

    manifest_path = out_dir / "_datagen_manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["benchmark"] == "tpcds_obt"
    assert manifest_datagen_is_current(manifest, benchmark="tpcds_obt", expected_table_format="parquet") is True

    config = BenchmarkConfig(name="tpcds_obt", display_name="TPC-DS-OBT", scale_factor=0.01, options={})
    result = bench.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached = _attach_datagen_version(result, bench, config=config)
    assert attached.data_generation_version == DATA_GENERATION_VERSION
    assert isinstance(attached.data_generation_hash, str) and len(attached.data_generation_hash) == 64

    manifest_path.unlink()
    assert bench._existing_obt("parquet") is False


def test_joinorder_writes_stamped_datagen_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from benchbox.core.joinorder.benchmark import JoinOrderBenchmark

    bench = JoinOrderBenchmark(scale_factor=1.0, output_dir=tmp_path)
    stub_bytes = b"PAR1stub"
    stub_sha = hashlib.sha256(stub_bytes).hexdigest()
    for table in bench._data_manifest.tables:
        (tmp_path / table.file).write_bytes(stub_bytes)
        object.__setattr__(table, "sha256", stub_sha)

    monkeypatch.setattr(bench, "_fetch_and_verify_data", lambda: tmp_path)
    bench.generate_data()

    manifest_path = tmp_path / "_datagen_manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["benchmark"] == "joinorder"
    assert manifest["manifest_hash"] == bench._data_manifest.manifest_hash
    assert manifest_datagen_is_current(manifest, benchmark="joinorder", expected_table_format="parquet") is True

    config = BenchmarkConfig(name="joinorder", display_name="JoinOrder", scale_factor=1.0, options={})
    result = bench.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached = _attach_datagen_version(result, bench, config=config)
    assert attached.data_generation_version == DATA_GENERATION_VERSION
    assert isinstance(attached.data_generation_hash, str) and len(attached.data_generation_hash) == 64


def test_stale_cache_forces_regeneration_and_direct_generators_reject_stale_manifests(tmp_path: Path) -> None:
    from benchbox.core.datavault.benchmark import DataVaultBenchmark
    from benchbox.core.tsbs_devops.generator import TSBSDevOpsDataGenerator
    from benchbox.core.tsbs_devops.schema import TABLE_ORDER

    tsbs_dir = tmp_path / "tsbs"
    tsbs_dir.mkdir()
    for table in TABLE_ORDER:
        (tsbs_dir / f"{table}.csv").write_text("col\n1\n", encoding="utf-8")
    gen = TSBSDevOpsDataGenerator(scale_factor=0.01, output_dir=tsbs_dir, force_regenerate=False)
    assert gen._check_existing_data() is False

    dv_dir = tmp_path / "dv"
    dv_dir.mkdir()
    (dv_dir / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "datavault", "scale_factor": 0.01, "tables": {}}),
        encoding="utf-8",
    )
    dv = DataVaultBenchmark(scale_factor=0.01, output_dir=dv_dir, force_regenerate=False)
    assert dv._check_existing_manifest() is None

    stale_dir = tmp_path / "runner_stale"
    stale_dir.mkdir()
    (stale_dir / "nation.tbl").write_text("0|ALGERIA|0|comment|\n", encoding="utf-8")
    (stale_dir / "_datagen_manifest.json").write_text(
        json.dumps(
            {
                "benchmark": "ssb",
                "scale_factor": 0.01,
                "tables": {"nation": {"formats": {"tbl": [{"path": "nation.tbl", "size_bytes": 21}]}}},
            }
        ),
        encoding="utf-8",
    )

    observed_force_flags: list[bool] = []

    class _DummyGenerator:
        def __init__(self) -> None:
            self.force_regenerate = False

    class _DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = stale_dir
            self.tables = None
            self.force_regenerate = False
            self.data_generator = _DummyGenerator()

        def generate_data(self) -> list[Path]:
            observed_force_flags.append(bool(self.force_regenerate and self.data_generator.force_regenerate))
            return [stale_dir / "nation.tbl"]

    dummy = _DummyBenchmark()
    cfg = BenchmarkConfig(name="ssb", display_name="SSB", scale_factor=0.01, options={})
    freshly_generated, manifest_reused = _ensure_data_generated(dummy, cfg)
    assert (freshly_generated, manifest_reused) == (True, False)
    assert observed_force_flags == [True]
    assert dummy.force_regenerate is False
    assert dummy.data_generator.force_regenerate is False


def test_dataframe_power_only_setup_only_and_external_tables_attach_hash(tmp_path: Path) -> None:
    data_file = tmp_path / "date.tbl"
    data_file.write_bytes(b"1|a|\n")
    manifest = {
        "version": 2,
        "benchmark": "ssb",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "tables": {"date": {"formats": {"tbl": [{"path": "date.tbl", "size_bytes": 5, "row_count": 1}]}}},
        **current_datagen_stamp("ssb"),
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    class _Benchmark:
        output_dir = tmp_path
        tables: dict[str, Path] | None = None

        def create_enhanced_benchmark_result(self, platform: str, query_results: list[Any], **kwargs: Any):
            return make_benchmark_results(benchmark_id="ssb", benchmark_name="Star Schema", scale_factor=0.01)

    cfg = BenchmarkConfig(name="ssb", display_name="SSB", scale_factor=0.01, options={})

    class _FakeDFAdapter:
        is_dataframe_adapter = True
        platform_name = "Polars"
        family = "expression"

        def run_benchmark(self, benchmark: Any, **kwargs: Any):
            return make_benchmark_results(benchmark_id="ssb", benchmark_name="ssb", scale_factor=0.01)

    df_result = run_benchmark_lifecycle(
        benchmark_config=cfg,
        database_config=None,
        system_profile=None,
        platform_adapter=_FakeDFAdapter(),
        phases=LifecyclePhases(generate=False, load=False, execute=True),
        benchmark_instance=_Benchmark(),
        enable_resource_monitoring=False,
    )
    assert df_result.data_generation_version == DATA_GENERATION_VERSION
    assert df_result.data_generation_hash == compute_base_constants_hash("ssb")

    setup_result = run_benchmark_lifecycle(
        benchmark_config=cfg,
        database_config=None,
        system_profile=None,
        platform_adapter=None,
        phases=LifecyclePhases(generate=True, load=False, execute=False),
        benchmark_instance=_Benchmark(),
        enable_resource_monitoring=False,
    )
    assert setup_result.data_generation_version == DATA_GENERATION_VERSION
    assert setup_result.data_generation_hash == compute_base_constants_hash("ssb")

    ext_bench = _Benchmark()
    ext_bench.tables = {"date": data_file}
    ext_cfg = BenchmarkConfig(name="ssb", display_name="SSB", scale_factor=0.01, options={"table_mode": "external"})
    assert _populated_tables_are_valid(ext_bench, ext_cfg) == (True, True)


def test_power_only_run_on_a_fresh_sql_database_attaches_hash(tmp_path: Path) -> None:
    (tmp_path / "date.tbl").write_bytes(b"1|a|\n")
    manifest = {
        "version": 2,
        "benchmark": "ssb",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "tables": {"date": {"formats": {"tbl": [{"path": "date.tbl", "size_bytes": 5, "row_count": 1}]}}},
        **current_datagen_stamp("ssb"),
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    class _Benchmark:
        output_dir = tmp_path
        tables: dict[str, Path] | None = None

    cfg = BenchmarkConfig(name="ssb", display_name="SSB", scale_factor=0.01, options={})

    class _FreshSQLAdapter:
        platform_name = "DuckDB"
        database_was_reused = False

        def run_benchmark(self, benchmark: Any, **kwargs: Any):
            return make_benchmark_results(benchmark_id="ssb", benchmark_name="Star Schema", scale_factor=0.01)

    sql_result = run_benchmark_lifecycle(
        benchmark_config=cfg,
        database_config=None,
        system_profile=None,
        platform_adapter=_FreshSQLAdapter(),
        phases=LifecyclePhases(generate=False, load=False, execute=True),
        benchmark_instance=_Benchmark(),
        enable_resource_monitoring=False,
    )
    assert sql_result.data_generation_version == DATA_GENERATION_VERSION
    assert sql_result.data_generation_hash == compute_base_constants_hash("ssb")


def test_reused_sql_database_and_metadata_primitives_leave_hash_unset(tmp_path: Path) -> None:
    data_file = tmp_path / "date.tbl"
    data_file.write_bytes(b"1|a|\n")
    manifest = {
        "version": 2,
        "benchmark": "ssb",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "tables": {"date": {"formats": {"tbl": [{"path": "date.tbl", "size_bytes": 5, "row_count": 1}]}}},
        **current_datagen_stamp("ssb"),
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    class _Benchmark:
        output_dir = tmp_path
        tables: dict[str, Path] | None = None

    class _ReusedSQLAdapter:
        platform_name = "DuckDB"
        database_was_reused = True

        def run_benchmark(self, benchmark: Any, **kwargs: Any):
            return make_benchmark_results(benchmark_id="ssb", benchmark_name="Star Schema", scale_factor=0.01)

    cfg = BenchmarkConfig(name="ssb", display_name="SSB", scale_factor=0.01, options={})
    reused_result = run_benchmark_lifecycle(
        benchmark_config=cfg,
        database_config=None,
        system_profile=None,
        platform_adapter=_ReusedSQLAdapter(),
        phases=LifecyclePhases(generate=False, load=True, execute=True),
        benchmark_instance=_Benchmark(),
        enable_resource_monitoring=False,
    )
    assert reused_result.data_generation_version is None
    assert reused_result.data_generation_hash is None

    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    meta_cfg = BenchmarkConfig(name="metadata_primitives", display_name="Metadata", scale_factor=1.0, options={})
    meta_bench = get_benchmark_instance(meta_cfg, None)
    meta_bench.output_dir = meta_dir
    meta_bench.generate_data()
    meta_res = meta_bench.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    attached_meta = _attach_datagen_version(meta_res, meta_bench, config=meta_cfg)
    assert attached_meta.data_generation_version is None
    assert attached_meta.data_generation_hash is None


def test_fresh_spark_run_exports_non_null_data_generation_hash(tmp_path: Path) -> None:
    data_dir = tmp_path / "ssb_spark_data"
    config = BenchmarkConfig(
        name="ssb",
        display_name="SSB",
        scale_factor=0.01,
        queries=["Q1.1"],
        options={"table_format": "parquet", "power_iterations": 1, "power_warmup_iterations": 0},
    )

    class _FreshSparkSQLAdapter:
        platform_name = "Spark"
        database_was_reused = False
        requested_table_format: str | None = None
        table_mode: str = "native"

        def run_benchmark(self, benchmark: Any, **kwargs: Any):
            return benchmark.create_enhanced_benchmark_result(
                platform="Spark",
                query_results=[
                    {"query_id": "Q1.1", "execution_time_seconds": 0.01, "rows_returned": 1, "status": "SUCCESS"}
                ],
                duration_seconds=0.01,
            )

    result = run_benchmark_lifecycle(
        benchmark_config=config,
        database_config=None,
        system_profile=None,
        platform_adapter=_FreshSparkSQLAdapter(),
        phases=LifecyclePhases(generate=True, load=True, execute=True),
        output_root=str(data_dir),
        enable_resource_monitoring=False,
    )
    payload = build_result_payload(result)
    assert result.data_generation_version == DATA_GENERATION_VERSION
    assert isinstance(result.data_generation_hash, str) and len(result.data_generation_hash) == 64
    assert payload["benchmark"]["data_generation_version"] == DATA_GENERATION_VERSION
    assert payload["benchmark"]["data_generation_hash"] == result.data_generation_hash


def test_tpcds_obt_identity_distinguishes_mode_channels_and_preserves_source_binary(
    tmp_path: Path, fake_tpc_binaries: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_columns
    from benchbox.tpcds_obt import TPCDSOBT

    src_dir = tmp_path / "tpcds_src"
    src_dir.mkdir()
    recorded_source_binary = "a" * 64
    (src_dir / "_datagen_manifest.json").write_text(
        json.dumps(
            {
                "version": 2,
                "benchmark": "tpcds",
                "scale_factor": 0.01,
                "generator_backend": "legacy",
                "generator_binary_sha256": recorded_source_binary,
                "data_generation_identity_hash": "b" * 64,
            }
        ),
        encoding="utf-8",
    )

    def _run_obt(out_dir: Path, *, mode: str, channels: list[str]) -> dict[str, Any]:
        bench = TPCDSOBTBenchmark(
            scale_factor=0.01,
            output_dir=out_dir,
            tpcds_source_dir=src_dir,
            dimension_mode=mode,
            channels=channels,
            output_format="parquet",
        )
        monkeypatch.setattr(bench, "_data_generator", SimpleNamespace(generate=dict))

        def _fake_transform(**kwargs: Any) -> dict[str, Path]:
            table_path = out_dir / f"{OBT_TABLE_NAME}.parquet"
            table_path.write_bytes(b"PAR1fake")
            obt_manifest_path = out_dir / f"{OBT_TABLE_NAME}_manifest.json"
            obt_manifest_path.write_text(
                json.dumps(
                    {
                        "table": OBT_TABLE_NAME,
                        "mode": mode,
                        "channels": list(channels),
                        "column_count": len(get_obt_columns(mode)),
                        "rows_total": 42,
                        "output_file": table_path.name,
                        "output_format": "parquet",
                        "file_size_bytes": table_path.stat().st_size,
                        "scale_factor": 0.01,
                        "coverage": {"enforced": False, "missing_sold_dates": 0, "missing_items": 0},
                    }
                ),
                encoding="utf-8",
            )
            return {"table": table_path, "manifest": obt_manifest_path}

        monkeypatch.setattr(bench, "_obt_transformer", SimpleNamespace(transform=_fake_transform))
        bench.generate_data()
        return json.loads((out_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))

    store_dir = tmp_path / "obt_store"
    all_dir = tmp_path / "obt_all"
    store_manifest = _run_obt(store_dir, mode="full", channels=["store"])
    all_manifest = _run_obt(all_dir, mode="full", channels=["store", "web", "catalog"])

    assert store_manifest["generator_binary_sha256"] == recorded_source_binary
    assert store_manifest["data_generation_identity_hash"] != all_manifest["data_generation_identity_hash"]

    same_wrapper = TPCDSOBT(
        scale_factor=0.01,
        output_dir=store_dir,
        tpcds_source_dir=src_dir,
        dimension_mode="full",
        channels=["store"],
        output_format="parquet",
    )
    different_channels_wrapper = TPCDSOBT(
        scale_factor=0.01,
        output_dir=store_dir,
        tpcds_source_dir=src_dir,
        dimension_mode="full",
        channels=["store", "web"],
        output_format="parquet",
    )
    different_mode_wrapper = TPCDSOBT(
        scale_factor=0.01,
        output_dir=store_dir,
        tpcds_source_dir=src_dir,
        dimension_mode="minimal",
        channels=["store"],
        output_format="parquet",
    )
    assert same_wrapper.manifest_matches_datagen_identity(store_manifest) is True
    assert different_channels_wrapper.manifest_matches_datagen_identity(store_manifest) is False
    assert different_mode_wrapper.manifest_matches_datagen_identity(store_manifest) is False


def test_joinorder_manifest_identity_verifies_table_checksums(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from benchbox.core.joinorder.benchmark import JoinOrderBenchmark

    bench = JoinOrderBenchmark(scale_factor=1.0, output_dir=tmp_path)
    expected_bytes = b"PAR1canonical"
    expected_sha = hashlib.sha256(expected_bytes).hexdigest()
    for table in bench._data_manifest.tables:
        (tmp_path / table.file).write_bytes(expected_bytes)
        object.__setattr__(table, "sha256", expected_sha)

    monkeypatch.setattr(bench, "_fetch_and_verify_data", lambda: tmp_path)
    bench.generate_data()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["parquet_row_group_size"] == 100_000
    assert bench.manifest_matches_datagen_identity(manifest) is True

    first_table = bench._data_manifest.tables[0]
    alt_file = tmp_path / "alternate.parquet"
    alt_file.write_bytes(b"PAR1alternate")
    tampered_manifest = json.loads(json.dumps(manifest))
    tampered_manifest["tables"][first_table.name]["formats"]["parquet"][0]["path"] = alt_file.name
    assert bench.manifest_matches_datagen_identity(tampered_manifest) is False

    (tmp_path / first_table.file).write_bytes(b"PAR1tampered!")
    assert bench.manifest_matches_datagen_identity(manifest) is False


def test_tpcds_obt_format_override_retains_manifest_identity(
    tmp_path: Path, fake_tpc_binaries: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_columns

    src_dir = tmp_path / "tpcds_src"
    src_dir.mkdir()
    out_dir = tmp_path / "obt_dat"
    bench = TPCDSOBTBenchmark(
        scale_factor=0.01,
        output_dir=out_dir,
        tpcds_source_dir=src_dir,
        output_format="parquet",
    )
    monkeypatch.setattr(bench, "_data_generator", SimpleNamespace(generate=dict))

    def _fake_transform(**kwargs: Any) -> dict[str, Path]:
        fmt = kwargs["output_format"]
        table_path = out_dir / f"{OBT_TABLE_NAME}.{fmt}"
        table_path.write_text("1|2|\n", encoding="utf-8")
        obt_manifest_path = out_dir / f"{OBT_TABLE_NAME}_manifest.json"
        obt_manifest_path.write_text(
            json.dumps(
                {
                    "table": OBT_TABLE_NAME,
                    "mode": bench.dimension_mode,
                    "channels": list(bench.channels),
                    "column_count": len(get_obt_columns(bench.dimension_mode)),
                    "rows_total": 1,
                    "output_file": table_path.name,
                    "output_format": fmt,
                    "file_size_bytes": table_path.stat().st_size,
                    "scale_factor": 0.01,
                    "coverage": {"enforced": False, "missing_sold_dates": 0, "missing_items": 0},
                }
            ),
            encoding="utf-8",
        )
        return {"table": table_path, "manifest": obt_manifest_path}

    monkeypatch.setattr(bench, "_obt_transformer", SimpleNamespace(transform=_fake_transform))
    bench.generate_data(output_format="dat")
    manifest = json.loads((out_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["output_format"] == "dat"
    assert bench.manifest_matches_datagen_identity(manifest) is True


def test_external_table_singleton_list_matches_manifest_probe(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _populated_tables_are_valid
    from benchbox.tpchavoc import TPCHavoc

    cached_file = tmp_path / "nation.tbl"
    cached_file.write_text("0|ALGERIA|0|comment|\n", encoding="utf-8")

    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "tables": {
            "nation": {
                "formats": {"tbl": [{"path": "nation.tbl", "size_bytes": cached_file.stat().st_size, "row_count": 1}]}
            }
        },
        **current_datagen_stamp("tpch"),
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    wrapper = TPCHavoc(scale_factor=0.01, output_dir=tmp_path)
    wrapper.tables = {"nation": [cached_file]}
    config = BenchmarkConfig(
        name="tpchavoc", display_name="TPC-Havoc", scale_factor=0.01, options={"table_mode": "external"}
    )

    usable, reuse = _populated_tables_are_valid(wrapper, config)
    assert (usable, reuse) == (True, True)


def test_conversion_preserves_tpcds_obt_variant_identity(tmp_path: Path) -> None:
    from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats
    from benchbox.core.runner.conversion import FormatConversionOrchestrator
    from benchbox.utils.format_converters import ConversionOptions, ConversionResult

    orchestrator = FormatConversionOrchestrator()
    out_file = tmp_path / "tpcds_sales_returns_obt.parquet"
    out_file.write_bytes(b"PAR1")

    def _stamp(channels: list[str], mode: str) -> str:
        manifest = ManifestV2(
            benchmark="tpcds_obt",
            scale_factor=0.01,
            tables={
                "tpcds_sales_returns_obt": TableFormats(
                    formats={
                        "dat": [ConvertedFileEntry(path="tpcds_sales_returns_obt.dat", size_bytes=10, row_count=1)]
                    }
                )
            },
            format_preference=["dat"],
            extra_fields={
                "dimension_mode": mode,
                "channels": channels,
                "source_identity": "b" * 64,
                "generator_backend": "legacy",
            },
        )
        result = ConversionResult(
            output_files=[out_file],
            row_count=1,
            source_size_bytes=10,
            output_size_bytes=4,
            source_format="dat",
            converted_at="2026-11-29T00:00:00Z",
            conversion_options={"compression": "snappy", "row_group_size": 122880},
            metadata={"row_groups": 1},
        )
        orchestrator._update_manifest_with_results(
            manifest,
            {"tpcds_sales_returns_obt": result},
            target_format="parquet",
            output_dir=tmp_path,
            effective_options=ConversionOptions(row_group_size=122880),
        )
        return str(manifest.extra_fields["parquet_data_generation_identity_hash"])

    store_full = _stamp(["store"], "full")
    all_full = _stamp(["store", "web", "catalog"], "full")
    store_minimal = _stamp(["store"], "minimal")
    assert len({store_full, all_full, store_minimal}) == 3


def test_get_table_schemas_from_benchmark_normalizes_obt_table(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import get_table_schemas_from_benchmark
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME
    from benchbox.utils.format_converters.parquet_converter import ParquetConverter

    bench = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    schemas = get_table_schemas_from_benchmark(bench)
    assert OBT_TABLE_NAME in schemas
    table_schema = schemas[OBT_TABLE_NAME]
    assert isinstance(table_schema, dict)
    assert isinstance(table_schema["columns"], list) and len(table_schema["columns"]) > 0
    ParquetConverter().validate_schema(table_schema)


@pytest.mark.parametrize(
    ("manifest", "expected_force"),
    [
        (None, [True]),
        ({"benchmark": "write_primitives", "scale_factor": 0.01, "tables": {}}, [False]),
        ({"benchmark": "tpch", "scale_factor": 1.0, "tables": {}}, [False]),
        ({"benchmark": "tpch", "scale_factor": 0.01, "tables": {}}, [True]),
    ],
    ids=["missing", "other-benchmark", "other-scale", "own-stale"],
)
def test_ensure_data_generated_forces_regen_only_for_unmanifested_or_own_stale_data(
    tmp_path: Path, manifest: dict | None, expected_force: list[bool]
) -> None:
    from benchbox.core.runner.runner import _ensure_data_generated

    (tmp_path / "nation.tbl").write_text("0|ALGERIA|0|comment|\n", encoding="utf-8")
    if manifest is not None:
        (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    seen_force: list[bool] = []

    class _StubBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables: dict[str, Path] = {}
            self.force_regenerate = False

        def generate_data(self) -> None:
            seen_force.append(bool(self.force_regenerate))

    benchmark = _StubBenchmark()
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options={})
    generated, reused = _ensure_data_generated(benchmark, config)
    assert (generated, reused) == (True, False)
    assert seen_force == expected_force
    assert benchmark.force_regenerate is False


def test_external_table_probe_does_not_mutate_wrapper_tables(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _populated_tables_are_valid
    from benchbox.tpchavoc import TPCHavoc

    cached_file = tmp_path / "nation.tbl"
    cached_file.write_text("0|ALGERIA|0|comment|\n", encoding="utf-8")
    custom_file = tmp_path / "custom_nation.tbl"
    custom_file.write_text("0|CUSTOM|0|comment|\n", encoding="utf-8")

    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "tables": {
            "nation": {
                "formats": {"tbl": [{"path": "nation.tbl", "size_bytes": cached_file.stat().st_size, "row_count": 1}]}
            }
        },
        **current_datagen_stamp("tpch"),
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    wrapper = TPCHavoc(scale_factor=0.01, output_dir=tmp_path)
    wrapper.tables = {"nation": custom_file}
    config = BenchmarkConfig(
        name="tpchavoc", display_name="TPC-Havoc", scale_factor=0.01, options={"table_mode": "external"}
    )

    usable, reuse = _populated_tables_are_valid(wrapper, config)
    assert (usable, reuse) == (True, False)
    assert wrapper.tables == {"nation": custom_file}
    assert wrapper._impl.tables == {"nation": custom_file}


def test_official_result_payload_records_native_generator_backend_and_version(tmp_path: Path) -> None:
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, official=True, options={})
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = tmp_path
    result = benchmark.create_enhanced_benchmark_result(platform="DuckDB", query_results=[])
    result.data_generator_backend = "native"
    result.data_generator_backend_version = "0.1.0"

    section = build_result_payload(result)["benchmark"]

    assert section["data_generator_backend"] == "native"
    assert section["data_generator_backend_version"] == "0.1.0"


@pytest.mark.parametrize("selection", ["tbl", "parquet", "mixed", "reused", "missing", "partial"])
def test_shared_sql_loader_records_only_complete_homogeneous_native_selection(tmp_path: Path, selection: str) -> None:
    import sqlite3
    from contextlib import closing

    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core.results.comparison_identity import (
        NATIVE_PARQUET_TABLES,
        data_layout,
        native_input_format_unrecorded,
    )
    from benchbox.platforms.sqlite import SQLiteAdapter

    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, options={})
    benchmark = get_benchmark_instance(config, None)
    benchmark.output_dir = tmp_path
    bind_datagen_backend(benchmark, "benchbox-datagen", "0.3.0")
    stamp = "b" * 64
    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "tables": {},
        **current_datagen_stamp("tpch", backend="benchbox-datagen", backend_version="0.3.0"),
        "parquet_writer": "native-test-writer",
        "parquet_row_group_size": 128,
        "parquet_data_generation_identity_hash": stamp,
    }
    tables = {}
    for table in sorted(NATIVE_PARQUET_TABLES["tpch"]):
        if selection == "partial" and table == "region":
            continue
        fmt = "parquet" if selection == "parquet" or (selection == "mixed" and table == "nation") else "tbl"
        path = tmp_path / f"{table}.{fmt}"
        if fmt == "parquet":
            pq.write_table(pa.table({"n_value": [42]}), path)
        else:
            path.write_text("42\n", encoding="utf-8")
        tables[table] = path
        manifest["tables"][table] = {
            "formats": {fmt: [{"path": path.name, "size_bytes": path.stat().st_size, "row_count": 1}]}
        }
    if selection != "missing":
        (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    adapter = SQLiteAdapter()
    with closing(sqlite3.connect(":memory:")) as connection:
        for table in tables:
            connection.execute(f"CREATE TABLE {table}(n_value INTEGER)")
        adapter.load_data(SimpleNamespace(tables=tables), connection, tmp_path)
        assert connection.execute("SELECT n_value FROM nation").fetchall() == [(42,)]
    result = _attach_datagen_version(
        benchmark.create_enhanced_benchmark_result(platform="SQLite", query_results=[]),
        benchmark,
        config=config,
        loaded_input=adapter.loaded_input,
        dataset_identity_established=selection != "reused",
    )
    payload = build_result_payload(result)
    fmt = selection if selection in ("tbl", "parquet") else "unrecorded"
    assert payload["benchmark"]["data_generation_format"] == fmt
    assert native_input_format_unrecorded(payload) == (fmt == "unrecorded")
    layout = data_layout(payload)
    if selection == "parquet":
        assert layout is not None and not layout.proven and layout.selector == f"native-parquet-{stamp}"
    else:
        assert layout is None
