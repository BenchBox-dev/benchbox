from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import DataGenerationManifest, get_table_files
from benchbox.utils.output_path import normalize_output_root

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

SCALE = 0.01
SOURCE_FOLDER = "tpch_sf001"
EXPECTED_ROWS = {
    "customer": 1500,
    "lineitem": 60012,
    "nation": 25,
    "orders": 15000,
    "part": 2000,
    "partsupp": 8000,
    "region": 5,
    "supplier": 100,
}
PURE_SHARED = ["tpchavoc", "read_primitives", "ai_primitives"]
AUXILIARY_BEARING = ["write_primitives", "transaction_primitives"]


def _config(name: str) -> BenchmarkConfig:
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=SCALE,
        compress_data=False,
        compression_type="none",
        options={"datagen_backend": "legacy"},
    )


def _write_source_dataset(source_dir: Path) -> None:
    source_dir.mkdir(parents=True)
    manifest = DataGenerationManifest(output_dir=source_dir, benchmark="tpch", scale_factor=SCALE, parallel=1)
    for table, rows in EXPECTED_ROWS.items():
        path = source_dir / f"{table}.tbl"
        tail = "2|O|10.00|1996-01-02|5-LOW|Clerk#000000951|0|comment" if table == "orders" else "row"
        path.write_text("".join(f"{i}|{tail}|\n" for i in range(1, 4)), encoding="utf-8")
        manifest.add_entry(table, path, row_count=rows)
    manifest.write()


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(directory)): p.read_bytes()
        for p in sorted(directory.rglob("*"))
        if p.is_file() and p.suffix == ".tbl"
    }


def _forbid_regeneration(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(self, *args, **kwargs):
        raise AssertionError("source data must be reused, not regenerated")

    monkeypatch.setattr(TPCHDataGenerator, "_regenerate", _fail)


@pytest.fixture
def orchestrator(tmp_path: Path) -> BenchmarkOrchestrator:
    return BenchmarkOrchestrator(base_dir=str(tmp_path / "runs"))


@pytest.mark.parametrize("name", PURE_SHARED)
class TestPureSharedBenchmarks:
    def test_default_path_uses_source_folder(self, orchestrator, tmp_path, name):
        benchmark = orchestrator._get_benchmark_instance(_config(name), None)

        assert Path(str(benchmark.output_dir)) == tmp_path / "runs" / "datagen" / SOURCE_FOLDER

    def test_output_path_uses_source_folder(self, orchestrator, tmp_path, name):
        orchestrator.set_custom_output_dir(normalize_output_root(str(tmp_path / "out"), name, SCALE))

        benchmark = orchestrator._get_benchmark_instance(_config(name), None)

        assert Path(str(benchmark.output_dir)) == tmp_path / "out" / SOURCE_FOLDER
        assert orchestrator._resolve_output_root(_config(name), benchmark, None) == str(
            tmp_path / "out" / SOURCE_FOLDER
        )

    def test_cloud_output_keeps_own_folder_name(self, name):
        assert normalize_output_root("s3://bucket/prefix", name, SCALE) == f"s3://bucket/prefix/{name}_sf001"


@pytest.mark.parametrize("name", AUXILIARY_BEARING)
class TestAuxiliaryBearingBenchmarks:
    def test_default_path_keeps_auxiliary_folder_beside_source(self, orchestrator, tmp_path, name):
        benchmark = orchestrator._get_benchmark_instance(_config(name), None)

        datagen = tmp_path / "runs" / "datagen"
        generator = benchmark.data_generator
        assert Path(str(benchmark.output_dir)) == datagen / f"{name}_sf001"
        assert Path(str(generator.source_dir)) == datagen / SOURCE_FOLDER
        assert Path(str(generator.tpch_generator.output_dir)) == datagen / SOURCE_FOLDER
        assert Path(str(generator.files_dir)).parent == datagen / f"{name}_sf001"

    def test_backend_folder_reads_source_from_the_matching_backend_folder(self, orchestrator, tmp_path, name):
        generator = orchestrator._get_benchmark_instance(_config(name), None).data_generator
        datagen = tmp_path / "runs" / "datagen"

        generator.output_dir = datagen / f"{name}_sf001__backend_native"

        assert Path(str(generator.source_dir)) == datagen / f"{SOURCE_FOLDER}__backend_native"

    def test_derived_manifest_records_the_generator_of_the_source_folder(self, orchestrator, tmp_path, name):
        generator = orchestrator._get_benchmark_instance(_config(name), None).data_generator
        generator.tpch_generator.datagen_binding = BoundDatagenBackend("native", "0.2.0")
        source = Path(str(generator.source_dir))
        source.mkdir(parents=True)
        orders = source / "orders.tbl"
        orders.write_text("1|row|\n", encoding="utf-8")
        source_manifest = DataGenerationManifest(
            output_dir=source,
            benchmark="tpch",
            scale_factor=SCALE,
            parallel=1,
            generator_backend="native",
            generator_backend_version="0.2.0",
        )
        source_manifest.add_entry("orders", orders, row_count=1)
        source_manifest.write()
        Path(str(generator.output_dir)).mkdir(parents=True)

        selected = generator.source_inventory()
        assert selected is not None
        generator._write_manifest({"orders": orders}, selected, {"orders": selected.inventory("orders")})

        derived = json.loads((Path(str(generator.output_dir)) / "_datagen_manifest.json").read_text(encoding="utf-8"))
        assert (derived["generator_backend"], derived["generator_backend_version"]) == ("native", "0.2.0")

    def test_output_path_keeps_auxiliary_folder_beside_source(self, orchestrator, tmp_path, name):
        orchestrator.set_custom_output_dir(normalize_output_root(str(tmp_path / "out"), name, SCALE))

        benchmark = orchestrator._get_benchmark_instance(_config(name), None)

        generator = benchmark.data_generator
        assert Path(str(benchmark.output_dir)) == tmp_path / "out" / f"{name}_sf001"
        assert Path(str(generator.tpch_generator.output_dir)) == tmp_path / "out" / SOURCE_FOLDER
        assert Path(orchestrator._resolve_output_root(_config(name), benchmark, None)) == (
            tmp_path / "out" / f"{name}_sf001"
        )

    def test_runner_style_output_dir_assignment_keeps_source_redirect(self, orchestrator, tmp_path, name):
        benchmark = orchestrator._get_benchmark_instance(_config(name), None)

        benchmark.output_dir = tmp_path / "elsewhere" / f"{name}_sf001"

        assert Path(str(benchmark.data_generator.tpch_generator.output_dir)) == tmp_path / "elsewhere" / SOURCE_FOLDER

    def test_cloud_output_keeps_own_folder_name(self, name):
        assert normalize_output_root("s3://bucket/prefix", name, SCALE) == f"s3://bucket/prefix/{name}_sf001"


class TestReuseWithoutSecondCopy:
    @pytest.mark.parametrize("use_output", [False, True], ids=["default", "output"])
    def test_tpchavoc_reuses_source_manifest(self, orchestrator, tmp_path, monkeypatch, use_output):
        root = tmp_path / "out" if use_output else tmp_path / "runs" / "datagen"
        if use_output:
            orchestrator.set_custom_output_dir(normalize_output_root(str(root), "tpchavoc", SCALE))
        _write_source_dataset(root / SOURCE_FOLDER)
        data_before = _snapshot(root / SOURCE_FOLDER)
        _forbid_regeneration(monkeypatch)

        benchmark = orchestrator._get_benchmark_instance(_config("tpchavoc"), None)
        tables = benchmark.generate_data()

        assert Path(str(benchmark.output_dir)) == root / SOURCE_FOLDER
        assert tables
        assert sorted(p.name for p in root.iterdir()) == [SOURCE_FOLDER]
        assert _snapshot(root / SOURCE_FOLDER) == data_before
        manifest = json.loads((root / SOURCE_FOLDER / "_datagen_manifest.json").read_text(encoding="utf-8"))
        assert manifest["benchmark"] == "tpch"

    @pytest.mark.parametrize("use_output", [False, True], ids=["default", "output"])
    def test_write_primitives_reuses_source_and_keeps_auxiliary_apart(
        self, orchestrator, tmp_path, monkeypatch, use_output
    ):
        root = tmp_path / "out" if use_output else tmp_path / "runs" / "datagen"
        if use_output:
            orchestrator.set_custom_output_dir(normalize_output_root(str(root), "write_primitives", SCALE))
        source = root / SOURCE_FOLDER
        derived = root / "write_primitives_sf001"
        _write_source_dataset(source)
        source_before = _snapshot(source)
        _forbid_regeneration(monkeypatch)

        benchmark = orchestrator._get_benchmark_instance(_config("write_primitives"), None)
        benchmark.generate_data()

        assert Path(str(benchmark.output_dir)) == derived
        assert benchmark.data_generator.check_bulk_load_files_exist()
        assert _snapshot(source) == source_before
        source_manifest = json.loads((source / "_datagen_manifest.json").read_text(encoding="utf-8"))
        assert source_manifest["benchmark"] == "tpch"
        assert "orders_stage" not in source_manifest["tables"]
        derived_manifest = json.loads((derived / "_datagen_manifest.json").read_text(encoding="utf-8"))
        customer_entry = get_table_files(derived_manifest, "customer", "tbl")[0]
        assert (derived / customer_entry["path"]).resolve() == (source / "customer.tbl").resolve()
        for table in ("lineitem", "orders"):
            stage_entry = get_table_files(derived_manifest, f"{table}_stage", "tbl")[0]
            stage_file = derived / stage_entry["path"]
            assert stage_file.is_relative_to(derived)
            assert stage_file.read_text(encoding="utf-8").splitlines() == [
                line.removesuffix("|") for line in (source / f"{table}.tbl").read_text(encoding="utf-8").splitlines()
            ]
