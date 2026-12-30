from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")
pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

import benchbox_datagen
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from benchbox.core.clickbench.generator import ClickBenchDataGenerator
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.core.tpch_skew.generator import TPCHSkewDataGenerator
from benchbox.utils import native_datagen
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256, verify_file_digests
from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file
from benchbox.utils.organized_publication import remove_superseded_tables

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]

SCALE = 0.01


@pytest.fixture(params=["delta", "iceberg"])
def table_format(request: pytest.FixtureRequest) -> str:
    return request.param


def _generator(
    output_dir: Path, table_format: str, *, sort_columns: tuple[str, ...] = ("o_orderdate", "o_orderkey"), **config: Any
) -> TPCHDataGenerator:
    generator = TPCHDataGenerator(
        scale_factor=SCALE,
        output_dir=output_dir,
        data_organization=DataOrganizationConfig(
            output_format=table_format,
            parts=3,
            table_configs={"orders": [SortColumn(column) for column in sort_columns]},
            **config,
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", benchbox_datagen.__version__)
    generator.validator.table_expectations.clear()
    return generator


def _manifest(output_dir: Path) -> dict[str, Any]:
    return json.loads((output_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _live_files(output_dir: Path, table_format: str) -> list[Path]:
    (entry,) = _manifest(output_dir)["tables"]["orders"]["formats"][table_format]
    return [output_dir / entry["path"] / file["path"] for file in entry["metadata"]["files"]]


def _read(root: Path, table_format: str, version: int | None = None) -> pa.Table:
    if table_format == "delta":
        from deltalake import DeltaTable

        return DeltaTable(str(root), version=version).to_pyarrow_table()
    from pyiceberg.table import StaticTable

    table = StaticTable.from_metadata(str(resolve_iceberg_metadata_file(root)))
    return table.scan(snapshot_id=None if version is None else version + 1).to_arrow()


def _keys(table: pa.Table) -> list[int]:
    return sorted(table["o_orderkey"].to_pylist())


def _source(benchmark: str, table: str, scale: float) -> pa.Table:
    return pa.RecordBatchReader.from_stream(benchbox_datagen.generate_table(benchmark, table, scale)).read_all()


def _assert_globally_sorted(files: list[Path]) -> None:
    columns = ["o_orderdate", "o_orderkey"]
    stored = pa.concat_tables(pq.ParquetFile(path).read(columns=columns) for path in files)
    expected = _source("tpch", "orders", SCALE).select(columns).sort_by([(column, "ascending") for column in columns])
    assert stored.to_pydict() == expected.to_pydict()


def _corrupt(path: Path) -> None:
    raw, stat = bytearray(path.read_bytes()), path.stat()
    raw[len(raw) // 2] ^= 1
    path.write_bytes(raw)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def test_open_table_reuse_does_not_read_data_files(tmp_path: Path, table_format: str, monkeypatch) -> None:
    generator = _generator(tmp_path, table_format)
    generator.generate()
    recorded = _manifest(tmp_path)
    victim = _live_files(tmp_path, table_format)[0]
    _corrupt(victim)
    original = Path.open

    def checked(path, *args, **kwargs):
        if path.suffix == ".parquet":
            pytest.fail(f"Unexpected data file read on reuse: {path}")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", checked)
        patch.setattr("benchbox.utils.organized_publication.file_sha256", lambda p: pytest.fail(f"hashed {p}"))
        assert generator.manifest_matches_datagen_identity(recorded)
    with pytest.raises(ValueError, match="Files changed"):
        verify_file_digests(recorded, tmp_path)
    generator.force_regenerate = True
    generator.generate()
    assert victim not in _live_files(tmp_path, table_format)
    verify_file_digests(_manifest(tmp_path), tmp_path)


def test_skew_regenerates_a_missing_table_folder(tmp_path: Path) -> None:
    config = DataOrganizationConfig(output_format="delta", table_configs={"orders": [SortColumn("o_orderkey")]})

    def generate() -> Path:
        generator = TPCHSkewDataGenerator(scale_factor=SCALE, output_dir=tmp_path, data_organization=config)
        generator.datagen_binding = BoundDatagenBackend("native", benchbox_datagen.__version__)
        path = generator.generate()["orders"]
        assert isinstance(path, Path)
        return path

    original = generate()
    expected = _keys(_read(original, "delta"))
    shutil.rmtree(original)
    replacement = generate()
    assert _keys(_read(replacement, "delta")) == expected
    assert generate() == replacement


@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_a_damaged_table_is_replaced_and_unproven_files_stay(tmp_path: Path, table_format: str, damage: str) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    expected = _keys(_read(root, table_format))
    first, victim, last = _live_files(tmp_path, table_format)
    _assert_globally_sorted([first, victim, last])
    if damage == "missing":
        victim.unlink()
    else:
        victim.write_bytes(victim.read_bytes()[:-1])
    assert not _generator(tmp_path, table_format).manifest_matches_datagen_identity(_manifest(tmp_path))

    repaired = _generator(tmp_path, table_format)
    replacement = repaired.generate()["orders"]
    assert replacement != root
    live = _live_files(tmp_path, table_format)
    _assert_globally_sorted(live)
    assert root.exists() and first.exists() and last.exists()
    assert _keys(_read(replacement, table_format)) == expected
    assert repaired.manifest_matches_datagen_identity(_manifest(tmp_path))


def test_an_interrupted_repair_still_keeps_the_healthy_files(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    first, victim, last = _live_files(tmp_path, table_format)
    victim.unlink()

    def stop(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(native_datagen, "_write_open_table", stop)
        with pytest.raises(KeyboardInterrupt):
            _generator(tmp_path, table_format).generate()
    assert first.exists() and last.exists()
    assert _generator(tmp_path, table_format).generate()["orders"] != root
    assert first.exists() and last.exists()


def test_a_retouched_neighbour_does_not_block_a_repair(tmp_path: Path, table_format: str) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    _, victim, last = _live_files(tmp_path, table_format)
    os.utime(last, ns=(1, 1))
    assert _generator(tmp_path, table_format).manifest_matches_datagen_identity(_manifest(tmp_path))
    victim.unlink()
    repaired = _generator(tmp_path, table_format).generate()["orders"]
    assert repaired != root and last.exists()
    assert _read(repaired, table_format).num_rows == 15000


def test_changed_sort_key_replaces_and_cleans_table(tmp_path: Path, table_format: str) -> None:
    old = _generator(tmp_path, table_format).generate()["orders"]
    generator = _generator(tmp_path, table_format, sort_columns=("o_orderkey",))
    replacement = generator.generate()["orders"]
    assert replacement != old
    assert not old.exists()
    assert _read(replacement, table_format).num_rows == 15000


def test_changed_table_metadata_or_layout_starts_a_new_table(tmp_path: Path, table_format: str) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    metadata = next(root.glob("_delta_log/*.json" if table_format == "delta" else "metadata/snap-*.avro"))
    metadata.write_bytes(metadata.read_bytes() + b"\n")
    reader = _generator(tmp_path, table_format)
    second = reader.generate()["orders"]
    assert second != root
    third = _generator(tmp_path, table_format, compression="snappy").generate()["orders"]
    assert third not in (root, second)
    assert _keys(_read(third, table_format)) == _keys(_read(second, table_format))
    del reader
    remove_superseded_tables(tmp_path)
    assert not second.exists()
    assert metadata.exists()


def test_direct_format_switch_cleans_organized_output(tmp_path: Path) -> None:
    delta = _generator(tmp_path, "delta").generate()["orders"]
    iceberg = _generator(tmp_path, "iceberg").generate()["orders"]
    assert not delta.exists()
    assert _read(iceberg, "iceberg").num_rows == 15000


def test_a_copied_iceberg_dataset_is_not_read_from_its_old_location(tmp_path: Path) -> None:
    original = tmp_path / "first copy"
    _generator(original, "iceberg").generate()
    assert _generator(original, "iceberg").manifest_matches_datagen_identity(_manifest(original))
    moved = tmp_path / "second copy"
    shutil.copytree(original, moved)
    assert not _generator(moved, "iceberg").manifest_matches_datagen_identity(_manifest(moved))
    root = _generator(moved, "iceberg").generate()["orders"]
    shutil.rmtree(original)
    assert _read(root, "iceberg").num_rows == 15000


def test_generation_does_not_reopen_the_data_files_it_wrote(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def metadata_only(path: Path) -> str:
        assert Path(path).suffix != ".parquet", f"reopened {path}"
        return file_sha256(path)

    with monkeypatch.context() as patch:
        patch.setattr("benchbox.utils.datagen_manifest.file_sha256", metadata_only)
        patch.setattr("benchbox.utils.organized_publication.file_sha256", metadata_only)
        _generator(tmp_path, table_format).generate()
    manifest = _manifest(tmp_path)
    verify_file_digests(manifest, tmp_path)
    _corrupt(_live_files(tmp_path, table_format)[0])
    with pytest.raises(ValueError, match="changed since generation"):
        verify_file_digests(manifest, tmp_path)


def _planned_files(root: Path, table_format: str, filters: dict[str, str]) -> tuple[list[Path], pa.Table]:
    if table_format == "delta":
        from deltalake import DeltaTable

        table = DeltaTable(str(root))
        partitions = [(column, "=", value) for column, value in filters.items()]
        files = [Path(uri.removeprefix("file://")) for uri in table.file_uris(partition_filters=partitions)]
        return files, table.to_pyarrow_table(partitions=partitions)
    from pyiceberg.expressions import AlwaysTrue, And, EqualTo
    from pyiceberg.table import StaticTable

    row_filter = AlwaysTrue()
    for column, value in filters.items():
        row_filter = And(row_filter, EqualTo(term=column, literal=value))
    table = StaticTable.from_metadata(str(resolve_iceberg_metadata_file(root)))
    scan = table.scan(row_filter=row_filter)
    files = [Path(task.file.file_path.removeprefix("file://")) for task in scan.plan_files()]
    return files, scan.to_arrow()


def _recorded_bounds(root: Path, table_format: str, column: str) -> dict[Path, tuple[Any, Any]]:
    if table_format == "delta":
        from deltalake import DeltaTable

        adds = pa.table(DeltaTable(str(root)).get_add_actions(flatten=True)).to_pylist()
        return {root / add["path"]: (add[f"min.{column}"], add[f"max.{column}"]) for add in adds}
    from pyiceberg.conversions import from_bytes
    from pyiceberg.table import StaticTable

    table = StaticTable.from_metadata(str(resolve_iceberg_metadata_file(root)))
    field = table.schema().find_field(column)
    return {
        Path(task.file.file_path.removeprefix("file://")): (
            from_bytes(field.field_type, task.file.lower_bounds[field.field_id]),
            from_bytes(field.field_type, task.file.upper_bounds[field.field_id]),
        )
        for task in table.scan().plan_files()
    }


def test_date_and_string_partitions_prune_files_and_statistics_match_the_data(
    tmp_path: Path, table_format: str
) -> None:
    scale = 0.001
    generator = ClickBenchDataGenerator(
        scale_factor=scale,
        output_dir=tmp_path,
        data_organization=DataOrganizationConfig(
            output_format=table_format,
            table_partition_configs={"hits": ["EventDate", "HitColor"]},
            physical_partitioning=True,
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", benchbox_datagen.__version__)
    root = Path(generator.generate_data()["hits"])
    columns = ["WatchID", "EventDate", "HitColor", "CounterID"]
    source = _source("clickbench", "hits", scale).select(columns)
    colors = source.group_by("EventDate").aggregate([("HitColor", "count_distinct")])
    day = colors.filter(pc.field("HitColor_count_distinct") > 1)["EventDate"].sort()[0]
    on_day = source.filter(pc.equal(source["EventDate"], day))
    color = on_day["HitColor"][0].as_py()
    expected = on_day.filter(pc.equal(on_day["HitColor"], color)).sort_by("WatchID")

    bounds = _recorded_bounds(root, table_format, "WatchID")
    by_date, _ = _planned_files(root, table_format, {"EventDate": str(day.as_py())})
    planned, actual = _planned_files(root, table_format, {"EventDate": str(day.as_py()), "HitColor": color})
    assert 0 < len(planned) < len(by_date) < len(bounds)
    assert actual.select(columns).sort_by("WatchID").to_pylist() == expected.to_pylist()
    for path, recorded in bounds.items():
        values = pc.min_max(pq.ParquetFile(path).read(columns=["WatchID"])["WatchID"]).as_py()
        assert recorded == (values["min"], values["max"]), path
