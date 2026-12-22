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


def _staged_rows(root, table):
    total = 0
    for path in sorted(p for p in (root / table).rglob("*") if p.is_file()):
        if path.name.startswith("_benchbox_manifest_"):
            continue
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

    _staging(staging_root).upload_tables(list(counts), source, fmt)

    assert {table: _staged_rows(staging_root, table) for table in counts} == counts


@pytest.mark.parametrize("subset", [["part"], ["customer"], ["store"]])
def test_subset_does_not_pick_up_longer_table_names(tmp_path, subset):
    source = tmp_path / "source"
    source.mkdir()
    counts = {**TPCH, **TPCDS}
    _populate(source, counts, "sharded", "delimited")
    (source / "part.tbl.3.zst").write_bytes(b"x")
    staging_root = tmp_path / "staging"

    _staging(staging_root).upload_tables(subset, source, "tbl")

    for table in subset:
        names = {p.name for p in (staging_root / table).iterdir()}
        assert all(name.startswith((f"{table}_1.", f"{table}_2.", f"{table}.tbl.3")) for name in names), names
    assert sorted(p.name for p in staging_root.iterdir()) == sorted(subset)


def test_files_left_by_an_earlier_upload_stop_the_run_before_any_upload(tmp_path):
    source, staging_root = tmp_path / "source", tmp_path / "staging"
    source.mkdir()
    (staging_root / "part").mkdir(parents=True)
    _write_parquet(source / "customer.parquet", 2)
    _write_parquet(source / "part.parquet", 2)
    _write_parquet(staging_root / "part" / "partsupp.parquet", 8)

    with pytest.raises(ConfigurationError, match=r"part/partsupp\.parquet"):
        _staging(staging_root).upload_tables(["customer", "part"], source, "parquet")
    assert [path.name for path in staging_root.rglob("*") if path.is_file()] == ["partsupp.parquet"]

    (staging_root / "part" / "partsupp.parquet").unlink()
    for rows in (2, 3):
        _write_parquet(source / "part.parquet", rows)
        _staging(staging_root).upload_tables(["customer", "part"], source, "parquet", fingerprint=f"rows{rows}")
        assert pq.read_table(staging_root / "part" / "part.parquet").num_rows == rows


def test_table_directories_are_uploaded_whole(tmp_path):
    source = tmp_path / "source"
    (source / "part" / "_delta_log").mkdir(parents=True)
    (source / "part" / "_delta_log" / "0.json").write_text("{}")
    _write_parquet(source / "part" / "data.parquet", 2)
    (source / "partsupp").mkdir()
    _write_parquet(source / "partsupp" / "data.parquet", 8)
    staging_root = tmp_path / "staging"

    _staging(staging_root).upload_tables(["part", "partsupp"], source, "delta")

    assert (staging_root / "part" / "_delta_log" / "0.json").exists()
    assert pq.read_table(staging_root / "part" / "data.parquet").num_rows == 2
    assert pq.read_table(staging_root / "partsupp" / "data.parquet").num_rows == 8
    assert not list((staging_root / "partsupp").rglob("_delta_log"))


def test_missing_table_fails_without_verified_staged_copy(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "partsupp.parquet", 8)

    with pytest.raises(ConfigurationError, match="part"):
        _staging(tmp_path / "staging").upload_tables(["part"], source, "parquet")


def test_missing_table_allowed_with_matching_fingerprint(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "part.parquet", 2)
    staging = _staging(tmp_path / "staging")
    staging.upload_tables(["part"], source, "parquet", fingerprint="abc")
    (source / "part.parquet").unlink()

    assert "part" not in staging.upload_tables(["part"], source, "parquet", fingerprint="abc")
    with pytest.raises(ConfigurationError):
        staging.upload_tables(["part"], source, "parquet", fingerprint="other")


def test_format_detection_and_fingerprint_ignore_other_tables(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _write_parquet(source / "partsupp.parquet", 8)
    (source / "part.tbl").write_text("1|x|\n")

    detect = SparkExternalTableMixin._detect_table_source_format
    assert detect(source, "part") == "tbl"

    identity = SparkExternalTableMixin._staged_source_identity
    before = identity(source, ["part"], "tbl")
    _write_parquet(source / "partsupp.parquet", 9)
    assert identity(source, ["part"], "tbl") == before
