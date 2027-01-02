from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.native_datagen import bind_datagen_backend, generate_native_benchmark_tables

wheel = pytest.importorskip("benchbox_datagen")
pytestmark = [pytest.mark.unit, pytest.mark.medium]


class Holder:
    def __init__(self, generator):
        self.data_generator = generator


def native(root: Path, key: str, table_format: str | None = None) -> None:
    layout = DataOrganizationConfig(table_partition_configs={"orders": [key]}, physical_partitioning=True)
    generator = TPCHDataGenerator(
        scale_factor=0.01, output_dir=root, data_organization=None if table_format else layout
    )
    bind_datagen_backend(Holder(generator), "native", wheel.__version__, table_format=table_format)
    schemas = generator._build_schema_registry()
    rows = dict(wheel.row_counts("tpch", 0.01))
    generate_native_benchmark_tables(generator, "tpch", root, label="TPC-H", expected_rows=rows, schemas=schemas)


def legacy(root: Path) -> None:
    benchmark = TPCHBenchmark(scale_factor=0.01, output_dir=root)
    bind_datagen_backend(benchmark, "legacy", None)
    config = BenchmarkConfig(
        name="tpch", display_name="TPC-H", scale_factor=0.01, options={"datagen_backend": "legacy"}
    )
    _ensure_data_generated(benchmark, config)


def orders_files(root: Path) -> list[str]:
    names = (path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
    return sorted(name for name in names if name.startswith("orders"))


@pytest.mark.parametrize("table_format", [None, "parquet", "delta"])
def test_native_data_survives_a_legacy_run_and_back(tmp_path, table_format):
    if table_format == "delta":
        pytest.importorskip("deltalake")
    native(tmp_path, "o_orderstatus", table_format)

    legacy(tmp_path)
    assert not list(tmp_path.glob("orders/**/*.*"))
    assert (tmp_path / "orders.parquet").exists() == (table_format == "parquet")
    assert list(tmp_path.glob("orders.tbl*"))

    if table_format == "parquet":
        with pytest.raises(DatagenBackendError, match="manifest does not list it"):
            native(tmp_path, "o_orderpriority")
        assert (tmp_path / "orders.parquet").exists()
        return
    native(tmp_path, "o_orderpriority")
    assert all(name.startswith("orders/o_orderpriority=") for name in orders_files(tmp_path) if "/" in name)


def test_legacy_rerun_keeps_its_own_delimited_files(tmp_path):
    legacy(tmp_path)
    before = orders_files(tmp_path)
    (tmp_path / "_datagen_manifest.json").unlink()

    legacy(tmp_path)

    assert before and orders_files(tmp_path) == before


def test_interrupted_legacy_run_can_be_repeated(tmp_path, monkeypatch):
    native(tmp_path, "o_orderstatus")

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(TPCHDataGenerator, "_write_manifest", stop)
        with pytest.raises(KeyboardInterrupt):
            legacy(tmp_path)

    legacy(tmp_path)
    native(tmp_path, "o_orderpriority")


def test_legacy_run_refuses_a_table_folder_with_an_unlisted_file(tmp_path):
    native(tmp_path, "o_orderstatus")
    mine = tmp_path / "orders" / "mine.txt"
    mine.write_text("mine", encoding="utf-8")
    before = orders_files(tmp_path)

    with pytest.raises(DatagenBackendError, match="does not list it"):
        legacy(tmp_path)

    assert orders_files(tmp_path) == before and mine.read_text(encoding="utf-8") == "mine"
