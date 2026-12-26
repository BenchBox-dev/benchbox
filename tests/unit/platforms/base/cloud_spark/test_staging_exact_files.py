import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.external_tables import SparkExternalTableMixin
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

TPCH = {"part": 2, "partsupp": 8}
TPCDS = {
    "customer": 2,
    "customer_address": 3,
    "customer_demographics": 4,
    "store": 5,
    "store_sales": 6,
    "store_returns": 7,
}


def _staging(root):
    return LocalStaging(StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root)))


def _write_parquet(path, rows):
    pq.write_table(pa.table({"k": list(range(rows))}), path)


def _write_delimited(path, rows):
    path.write_text("".join(f"{i}|x|\n" for i in range(rows)))


def _stage(root, tables, source, file_format):
    uris = _staging(root).stage_dataset(
        tables, source, benchmark="bench", scale=1, file_format=file_format, platform_name="test-spark"
    )
    return {table: Path(uri.removeprefix("file://")) for table, uri in uris.items()}


def _staged_rows(folder):
    total = 0
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        if ".parquet" in path.name:
            total += pq.read_table(path).num_rows
        else:
            total += len(path.read_text(encoding="utf-8").splitlines())
    return total


def _populate(source, counts, layout, kind):
    write = _write_parquet if kind == "parquet" else _write_delimited
    for table, rows in counts.items():
        if layout == "single":
            name = f"{table}.parquet" if kind == "parquet" else f"{table}.tbl"
            write(source / name, rows)
        else:
            first = rows // 2
            ext = "parquet" if kind == "parquet" else "tbl"
            if kind == "parquet":
                write(source / f"{table}.{ext}.1", first)
                write(source / f"{table}.{ext}.2", rows - first)
            else:
                write(source / f"{table}_1.{ext}", first)
                write(source / f"{table}_2.{ext}", rows - first)


@pytest.mark.parametrize("kind", ["parquet", "delimited"])
@pytest.mark.parametrize("layout", ["single", "sharded"])
@pytest.mark.parametrize("counts", [TPCH, TPCDS], ids=["tpch", "tpcds"])
def test_each_table_stages_only_its_own_rows(tmp_path, counts, layout, kind):
    source = tmp_path / "source"
    source.mkdir()
    _populate(source, counts, layout, kind)
    staging_root = tmp_path / "staging"
    fmt = "parquet" if kind == "parquet" else "tbl"

    folders = _stage(staging_root, list(counts), source, fmt)

    assert {table: _staged_rows(folders[table]) for table in counts} == counts


@pytest.mark.parametrize("subset", [["part"], ["customer"], ["store"]])
def test_subset_does_not_pick_up_longer_table_names(tmp_path, subset):
    source = tmp_path / "source"
    source.mkdir()
    counts = {**TPCH, **TPCDS}
    _populate(source, counts, "sharded", "delimited")
    staging_root = tmp_path / "staging"

    folders = _stage(staging_root, subset, source, "tbl")

    for table in subset:
        names = {p.name for p in folders[table].iterdir()}
        assert names == {f"{table}_1.tbl", f"{table}_2.tbl"}
    (dataset,) = staging_root.iterdir()
    assert sorted(p.name for p in dataset.iterdir() if p.is_dir()) == sorted(subset)


@pytest.mark.parametrize("left_out", ["part.tbl.1", "part.tbl.3.zst", "part_1.tbl.gz"])
def test_names_that_mix_shard_styles_are_refused(tmp_path, left_out):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("part.tbl", "part_2.tbl", left_out):
        _write_delimited(source / name, 1)

    with pytest.raises(ConfigurationError, match=rf"'part'.*{left_out}"):
        _stage(tmp_path / "staging", ["part"], source, "tbl")

    assert not (tmp_path / "staging").exists()


@pytest.mark.parametrize("names", [("part.tbl.1", "part.tbl.2"), ("part.tbl.1.zst", "part.tbl.2.zst")])
def test_numbered_shards_stage_with_unrelated_files_beside_them(tmp_path, names):
    source = tmp_path / "source"
    source.mkdir()
    for name in (*names, "partsupp.tbl"):
        _write_delimited(source / name, 1)

    folder = _stage(tmp_path / "staging", ["part"], source, "tbl")["part"]

    assert {path.name for path in folder.iterdir()} == set(names)


def test_converted_file_stages_beside_its_delimited_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "part.parquet", 2)
    for name in ("part.tbl.1", "part.tbl.2", "part.parquet.md5"):
        _write_delimited(source / name, 1)

    folder = _stage(tmp_path / "staging", ["part"], source, "parquet")["part"]

    assert [path.name for path in folder.iterdir()] == ["part.parquet"]


def test_recorded_shards_stage_whatever_their_names(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    recorded = ["part.tbl", "part_2.tbl", "part.tbl.1"]
    for name in recorded:
        _write_delimited(source / name, 1)
    _write_manifest(source, "part", "tbl", recorded)

    folder = _stage(tmp_path / "staging", ["part"], source, "tbl")["part"]

    assert {path.name for path in folder.iterdir()} == set(recorded)


def test_a_repeated_manifest_path_is_refused(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "part.parquet", 2)
    _write_manifest(source, "part", "parquet", ["part.parquet", "part.parquet"])

    with pytest.raises(ValueError, match=r"'part'.*part\.parquet"):
        _stage(tmp_path / "staging", ["part"], source, "parquet")


def test_files_left_by_an_earlier_upload_are_not_read(tmp_path):
    source, staging_root = tmp_path / "source", tmp_path / "staging"
    source.mkdir()
    (staging_root / "part").mkdir(parents=True)
    _write_parquet(source / "part.parquet", 2)
    _write_parquet(staging_root / "part" / "partsupp.parquet", 8)

    folders = _stage(staging_root, ["part"], source, "parquet")

    assert _staged_rows(folders["part"]) == 2
    assert (staging_root / "part" / "partsupp.parquet").is_file()


def test_table_directories_are_uploaded_whole(tmp_path):
    source = tmp_path / "source"
    (source / "part" / "_delta_log").mkdir(parents=True)
    (source / "part" / "_delta_log" / "0.json").write_text("{}")
    _write_parquet(source / "part" / "data.parquet", 2)
    (source / "partsupp").mkdir()
    _write_parquet(source / "partsupp" / "data.parquet", 8)
    staging_root = tmp_path / "staging"

    folders = _stage(staging_root, ["part", "partsupp"], source, "delta")

    assert (folders["part"] / "_delta_log" / "0.json").exists()
    assert pq.read_table(folders["part"] / "data.parquet").num_rows == 2
    assert pq.read_table(folders["partsupp"] / "data.parquet").num_rows == 8
    assert not list(folders["partsupp"].rglob("_delta_log"))


def test_nested_explicit_files_keep_their_relative_paths(tmp_path):
    parts = [tmp_path / "orders" / region / "part-00000.parquet" for region in ("region=ASIA", "region=EUROPE")]
    for part in parts:
        part.parent.mkdir(parents=True)
        part.write_text(part.parent.name, encoding="utf-8")

    uris = _staging(tmp_path / "staging").stage_dataset(
        ["orders"],
        tmp_path,
        benchmark="bench",
        scale=1,
        file_format="parquet",
        platform_name="test-spark",
        data_files={"orders": parts},
    )

    folder = Path(uris["orders"].removeprefix("file://"))
    assert {p.parent.name for p in folder.rglob("*.parquet")} == {"region=ASIA", "region=EUROPE"}


def test_missing_table_fails_instead_of_reusing_an_earlier_upload(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "part.parquet", 2)
    _stage(tmp_path / "staging", ["part"], source, "parquet")
    (source / "part.parquet").unlink()

    with pytest.raises(ConfigurationError, match="part"):
        _stage(tmp_path / "staging", ["part"], source, "parquet")


def test_format_detection_ignores_other_tables(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "partsupp.parquet", 8)
    (source / "part.tbl").write_text("1|x|\n", encoding="utf-8")

    assert SparkExternalTableMixin._detect_table_source_format(source, "part") == "tbl"


def _write_manifest(source, table, file_format, paths):
    entries = [{"path": path, "size_bytes": 1, "row_count": 1} for path in paths]
    manifest = {"version": 2, "tables": {table: {"formats": {file_format: entries}}}, "formats": [file_format]}
    (source / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_recorded_files_are_staged_instead_of_files_with_matching_names(tmp_path):
    source = tmp_path / "source"
    recorded = ["organized/sales/part-00001.parquet", "organized/sales/part-00002.parquet"]
    for path in (*recorded, "sales.parquet"):
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        _write_parquet(source / path, 3)
    _write_manifest(source, "sales", "parquet", recorded)

    folder = _stage(tmp_path / "staging", ["sales"], source, "parquet")["sales"]

    assert sorted(path.name for path in folder.glob("*.parquet")) == ["part-00001.parquet", "part-00002.parquet"]

    (source / recorded[0]).unlink()
    with pytest.raises(ConfigurationError, match="missing"):
        _stage(tmp_path / "staging", ["sales"], source, "parquet")


def test_partitioned_delta_is_staged_but_hive_parquet_is_refused(tmp_path):
    source = tmp_path / "source"
    for path in ("sales/year=2024/part-0.parquet", "events/year=2024/part-0.parquet"):
        (source / path).parent.mkdir(parents=True)
        _write_parquet(source / path, 1)
    (source / "sales/_delta_log").mkdir()
    (source / "sales/_delta_log/00000000000000000000.json").write_text("{}", encoding="utf-8")

    folder = _stage(tmp_path / "staging", ["sales"], source, "delta")["sales"]

    assert (folder / "year=2024/part-0.parquet").is_file()
    with pytest.raises(ValueError, match="Hive-partitioned"):
        _stage(tmp_path / "staging", ["events"], source, "parquet")
