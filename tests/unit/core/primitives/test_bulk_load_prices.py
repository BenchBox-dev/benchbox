from __future__ import annotations

import csv
import json
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator
from benchbox.utils import organized_publication
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.part_publication import publication_lock

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("source_format", ["tbl", "parquet"])
def test_bulk_prices_and_cache(tmp_path: Path, source_format: str):
    import pyarrow as pa
    import pyarrow.parquet as pq

    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    price = Decimal("999999999999.99")
    row = ("1", "370", "O", str(price), "1996-01-02", "5-LOW", "Clerk#000000951", "0", "comment")
    if source_format == "tbl":
        (tmp_path / "orders.tbl").write_text(("|".join(row) + "|\n") * 15_000, encoding="utf-8")
    else:
        fields = dict(zip(gen._ORDERS_HEADER, ([value] * 15_000 for value in row), strict=True))
        fields["o_totalprice"] = [price] * 15_000
        pq.write_table(pa.table(fields), tmp_path / "orders.parquet")

    gen.files_dir.mkdir(parents=True)
    user_file = gen.files_dir / "user.parquet"
    user_file.write_bytes(b"user data")
    with localcontext(prec=6):
        outputs = gen.generate_bulk_load_files()
    for size in ("small", "medium", "large"):
        for codec in ("uncompressed", "snappy", "gzip", "zstd"):
            path = outputs[f"parquet_{size}_{codec}"]
            data = pq.read_table(path, columns=["o_totalprice"])
            assert data.schema.field("o_totalprice").type == pa.decimal128(15, 2)
            assert data.num_rows == (1000 if size == "small" else 15_000)
            assert data["o_totalprice"].unique().to_pylist() == [price]
            expected_codec = "UNCOMPRESSED" if codec == "uncompressed" else codec.upper()
            assert pq.read_metadata(path).row_group(0).column(3).compression == expected_codec
    with outputs["csv_small_uncompressed"].open(newline="", encoding="utf-8") as stream:
        assert next(csv.DictReader(stream))["o_totalprice"] == str(price)
    with outputs["csv_upsert_data"].open(newline="", encoding="utf-8") as stream:
        assert Decimal(next(csv.DictReader(stream))["o_totalprice"]) == Decimal("1499999999999.985")
    assert gen.check_bulk_load_files_exist()

    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()
    outputs["parquet_medium_zstd"].unlink()
    assert not gen.check_bulk_load_files_exist()
    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()

    stale = outputs["parquet_medium_zstd"]
    original = pq.read_table(stale)
    pq.write_table(
        original.set_column(3, "o_totalprice", pa.array([float(price)] * original.num_rows)), stale, compression="zstd"
    )
    assert not gen.check_bulk_load_files_exist()

    original_bytes = stale.read_bytes()
    with pytest.raises(ValueError, match="Move it away or generate into a fresh directory"):
        gen.generate_bulk_load_files()
    assert stale.read_bytes() == original_bytes
    stale.write_bytes(b"user file, not Parquet")
    with pytest.raises(ValueError, match="Move it away or generate into a fresh directory"):
        gen.generate_bulk_load_files()
    assert stale.read_bytes() == b"user file, not Parquet"
    stale.unlink()
    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()
    assert pq.read_table(stale)["o_totalprice"].unique().to_pylist() == [price]
    assert user_file.read_bytes() == b"user data"

    metadata = gen.files_dir / ".bulk_load_metadata.json"
    original_metadata = metadata.read_text(encoding="utf-8")
    metadata.write_text(json.dumps(json.loads(original_metadata) | {"scale_factor": 1}), encoding="utf-8")
    assert not gen.check_bulk_load_files_exist()
    metadata.write_text(original_metadata, encoding="utf-8")


@pytest.mark.parametrize("source", [b"", b"1|370|O|0.15|", b"1|370|O|0.15|1996-01-02|A|B|0|C|extra|"])
def test_invalid_orders_cannot_publish_bulk_data(tmp_path: Path, source: bytes, caplog):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    (tmp_path / "orders.tbl").write_bytes(source)
    gen.ensure_bulk_load_files()
    assert "nonempty orders data with 9 columns" in caplog.text
    assert not gen.check_bulk_load_files_exist()
    with pytest.raises(ValueError, match="nonempty orders data"):
        gen.generate_bulk_load_files()


def test_reuse_tracks_same_scale_orders_replacements_and_failed_regeneration(tmp_path: Path, monkeypatch):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    orders = tmp_path / "orders.tbl"
    orders.write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000)
    outputs = gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()
    orders.write_bytes(orders.read_bytes().replace(b"0.15", b"0.17"))
    assert not gen.check_bulk_load_files_exist()
    with monkeypatch.context() as patch:

        def fail(*_args):
            raise RuntimeError("interrupted before publication")

        patch.setattr(type(gen), "_generate_special_test_files", fail)
        gen.ensure_bulk_load_files()
        assert gen.unverified_bulk_load_dependencies(["csv_upsert_data.csv"]) == ["csv_upsert_data.csv"]
    gen.ensure_bulk_load_files()
    assert gen.check_bulk_load_files_exist()
    with outputs["csv_upsert_data"].open(encoding="utf-8", newline="") as stream:
        assert Decimal(next(csv.DictReader(stream))["o_totalprice"]) == Decimal("0.255")
    orders.unlink()
    assert not gen.check_bulk_load_files_exist()


def test_interrupted_bulk_generation_does_not_certify_stale_upsert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = tmp_path / "orders.tbl"
    source.write_text("1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000, encoding="utf-8")
    outputs = gen.generate_bulk_load_files()
    metadata = gen.files_dir / ".bulk_load_metadata.json"
    metadata.write_text(json.dumps({"scale_factor": 0.01, "file_count": len(outputs)}), encoding="utf-8")
    old_upsert = "o_totalprice\n0.22499999999999998\n"
    outputs["csv_upsert_data"].write_text(old_upsert, encoding="utf-8")
    assert not gen.check_bulk_load_files_exist()
    with pytest.raises(ValueError, match="Move it away or generate into a fresh directory"):
        gen.generate_bulk_load_files()
    assert outputs["csv_upsert_data"].read_text(encoding="utf-8") == old_upsert

    for path in outputs.values():
        path.unlink()
    metadata.unlink()

    def interrupt(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(WritePrimitivesDataGenerator, "_generate_special_test_files", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            gen.generate_bulk_load_files()
    assert not gen.check_bulk_load_files_exist()
    assert not metadata.exists()
    assert not outputs["parquet_small_uncompressed"].exists()
    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()
    with outputs["csv_upsert_data"].open(newline="", encoding="utf-8") as stream:
        assert Decimal(next(csv.DictReader(stream))["o_totalprice"]) == Decimal("0.225")


@pytest.mark.parametrize("existing", [False, True])
def test_retry_after_first_bulk_file_is_published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = tmp_path / "orders.tbl"

    def write_price(price: str):
        source.write_text(f"1|370|O|{price}|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000, encoding="utf-8")

    if existing:
        write_price("0.15")
        gen.generate_bulk_load_files()
    write_price("1.05")
    move = organized_publication._place_staged_file

    def stop_after_move(source: Path, target: Path, **kwargs):
        move(source, target, **kwargs)
        raise RuntimeError("interrupted during publication")

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_place_staged_file", stop_after_move)
        with pytest.raises(RuntimeError, match="interrupted during publication"):
            gen.generate_bulk_load_files()

    moved = gen.files_dir / "csv_custom_dates.csv"
    with moved.open(newline="", encoding="utf-8") as stream:
        assert next(csv.DictReader(stream))["o_totalprice"] == "1.05"
    assert not gen.check_bulk_load_files_exist()
    original = moved.read_bytes()
    altered = original.replace(b"1.05", b"1.06")
    moved.write_bytes(altered)
    with pytest.raises(ValueError, match="Move it away or generate into a fresh directory"):
        gen.generate_bulk_load_files()
    assert moved.read_bytes() == altered
    moved.write_bytes(original)
    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()


def test_recover_first_bulk_move_before_the_replacement_journal_is_written(tmp_path: Path):
    import subprocess
    import sys

    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    (tmp_path / "orders.tbl").write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000)
    child = """
import os, sys
from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator
from benchbox.utils import organized_publication

move = organized_publication._place_staged_file
def interrupt(source, target, **kwargs):
    move(source, target, **kwargs)
    os._exit(9)

organized_publication._place_staged_file = interrupt
WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=sys.argv[1], quiet=True).generate_bulk_load_files()
"""
    result = subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=60, check=False)
    assert result.returncode == 9
    assert (gen.files_dir / "csv_custom_dates.csv").is_file()
    assert not (gen.files_dir / "_datagen_replaced_files.json").exists()
    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()


def test_redirected_benchmark_checks_the_bulk_files_used_by_sql(tmp_path: Path):
    bench = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path / "old", quiet=True)
    gen = bench.data_generator
    row = b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000
    gen.source_dir.mkdir(parents=True, exist_ok=True)
    (gen.source_dir / "orders.tbl").write_bytes(row)
    old = gen.generate_bulk_load_files()["csv_small_uncompressed"]
    original = old.read_bytes()

    bench.output_dir = tmp_path / "new"
    gen.source_dir.mkdir(parents=True, exist_ok=True)
    (gen.source_dir / "orders.tbl").write_bytes(row)
    foreign = bench.output_dir / "write_primitives_auxiliary" / old.name
    foreign.parent.mkdir()
    foreign.write_bytes(b"user data")
    bench.ensure_auxiliary_data_files()
    op = bench.get_operation("bulk_load_csv_small_uncompressed")
    sql, skip = bench._get_effective_write_sql(op, platform_key="duckdb")
    assert sql is None and skip and old.name in skip
    assert foreign.read_bytes() == b"user data"
    assert old.read_bytes() == original

    foreign.unlink()
    bench.ensure_auxiliary_data_files()
    sql, skip = bench._get_effective_write_sql(op, platform_key="duckdb")
    assert sql and skip is None
    assert str(foreign.parent).replace("\\", "/") in bench._replace_placeholders(sql).replace("\\", "/")
    assert foreign.read_bytes() == original


@pytest.mark.parametrize("suffix", ["zst", "xz", "gz", "bz2"])
def test_bad_compressed_orders_disable_only_bulk_preparation(tmp_path: Path, suffix: str, caplog):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    (tmp_path / f"orders.tbl.{suffix}").write_bytes(b"not compressed")
    gen.ensure_bulk_load_files()
    assert "Bulk load files unavailable" in caplog.text
    assert not gen.check_bulk_load_files_exist()
    assert not (gen.files_dir / ".bulk_load_metadata.json").exists()


def test_bad_second_parquet_shard_does_not_stop_optional_bulk_preparation(tmp_path: Path, caplog):
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    pq.write_table(pa.table({"o_orderkey": [1]}), tmp_path / "orders.1.parquet")
    (tmp_path / "orders.2.parquet").write_bytes(b"invalid parquet")
    files = [{"path": f"orders.{n}.parquet"} for n in (1, 2)]
    manifest = {"scale_factor": gen.scale_factor, "tables": {"orders": {"formats": {"parquet": files}}}}
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))
    gen.ensure_bulk_load_files()
    assert "Bulk load files unavailable" in caplog.text
    assert "Could not read orders Parquet inputs" in caplog.text or "Parquet magic bytes" in caplog.text
    assert not gen.check_bulk_load_files_exist()
    assert not (gen.files_dir / ".bulk_load_metadata.json").exists()


@pytest.mark.parametrize("foreign", [b"{}", b'{"notes":["keep"]}', b'{"csv_custom_dates":[]}', None])
def test_unowned_replacement_journal_survives_bulk_publication(tmp_path: Path, foreign: bytes | None):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    (tmp_path / "orders.tbl").write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000)
    gen.files_dir.mkdir()
    record = gen.files_dir / "_datagen_replaced_files.json"
    if foreign is None:
        record.symlink_to(tmp_path / "orders.tbl")
    else:
        record.write_bytes(foreign)
    with pytest.raises(ValueError, match="_datagen_replaced_files"):
        gen.generate_bulk_load_files()
    assert record.is_symlink() if foreign is None else record.read_bytes() == foreign
    assert not (gen.files_dir / "csv_custom_dates.csv").exists()


def test_unverified_fixture_does_not_enable_file_operation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    bench = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    gen = bench.data_generator
    source = gen.source_dir / "orders.tbl"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000, encoding="utf-8")
    op = bench.get_operation("bulk_load_csv_small_uncompressed")
    unrelated = bench.get_operation("ddl_create_table_with_index")
    outputs = gen.generate_bulk_load_files()
    sql, skip = bench._get_effective_write_sql(op, platform_key="duckdb")
    assert sql and skip is None

    csv_path = outputs["csv_small_uncompressed"]
    digest = organized_publication.file_sha256

    def deny_read(path: Path) -> str:
        if path == csv_path:
            raise PermissionError(path)
        return digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "file_sha256", deny_read)
        assert not gen.check_bulk_load_files_exist()
        sql, skip = bench._get_effective_write_sql(op, platform_key="duckdb")
        assert sql is None and skip and csv_path.name in skip
        with pytest.raises(DatagenBackendError, match="Refusing to replace"):
            gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()
    csv_path.write_text(csv_path.read_text(encoding="utf-8").replace("0.15", "0.16"), encoding="utf-8")
    bench.ensure_auxiliary_data_files()
    assert "Move it away or generate into a fresh directory" in caplog.text
    sql, skip = bench._get_effective_write_sql(op, platform_key="duckdb")
    assert sql is None
    assert skip and "csv_small_1k.csv" in skip
    sql, skip = bench._get_effective_write_sql(unrelated, platform_key="duckdb")
    assert sql and skip is None


@pytest.mark.parametrize(
    "tables", [["orders"], {"orders": {"formats": {"tbl": 1}}}, {"orders": {"formats": {"tbl": [{"path": 123}]}}}]
)
def test_malformed_orders_manifest_disables_bulk_read_and_preparation(tmp_path, tables, caplog):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = tmp_path / "orders.tbl"
    source.write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000)
    gen.generate_bulk_load_files()
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps({"scale_factor": 0.01, "tables": tables}))
    dependency = ["csv_small_1k.csv"]
    assert gen.unverified_bulk_load_dependencies(dependency) == dependency
    gen.ensure_bulk_load_files()
    assert "Bulk load files unavailable" in caplog.text
    with pytest.raises(ValueError, match="Invalid"):
        gen.generate_bulk_load_files()


def test_direct_duckdb_load_skips_unsupported_bzip2(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    bench = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = bench.data_generator.source_dir / "orders.tbl"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000)
    bench.data_generator.generate_bulk_load_files()
    monkeypatch.setattr(bench, "is_setup", lambda conn: True)
    with duckdb.connect() as connection:
        result = bench.execute_operation("bulk_load_csv_small_bzip2", connection)
    assert result.status == "SKIPPED" and "duckdb" in result.skip_reason.lower()


def test_bulk_receipt_only_authorizes_the_requested_number_of_orders(tmp_path):
    row = b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n"
    orders = tmp_path / "orders.tbl"
    orders.write_bytes(row * 100)
    full = WritePrimitivesDataGenerator(scale_factor=1, output_dir=tmp_path, quiet=True)
    with pytest.raises(ValueError, match="1000000 orders"):
        full.generate_bulk_load_files()
    assert not full.check_bulk_load_files_exist()
    small = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    orders.write_bytes(row * 15_000)
    small.generate_bulk_load_files()
    short = ["csv_medium_100k.csv.gz", "parquet_large_1m_zstd.parquet"]
    assert small.unverified_bulk_load_dependencies(["csv_small_1k.csv", *short]) == short
    receipt = json.loads((small.files_dir / ".bulk_load_metadata.json").read_bytes())
    assert receipt["files"][short[1]]["row_count"] == 15_000
    receipt["files"][short[1]]["row_count"] = 1_000_000
    (small.files_dir / ".bulk_load_metadata.json").write_text(json.dumps(receipt))
    assert small.unverified_bulk_load_dependencies(short) == short


def test_parallel_load_requires_four_complete_parts(tmp_path):
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    (tmp_path / "orders.tbl").write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 3_999)
    with pytest.raises(ValueError, match="15000 orders"):
        generator.generate_bulk_load_files()
    parts = [f"csv_parallel_part{index}.csv" for index in range(1, 5)]
    assert generator.unverified_bulk_load_dependencies(parts) == parts


def test_bulk_receipt_and_output_moves_share_publication_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from benchbox.core.primitives import generator_base

    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = tmp_path / "orders.tbl"
    source.write_text("1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000, encoding="utf-8")
    real_publish = generator_base.publish_json
    real_move = organized_publication._place_staged_file

    def assert_busy():
        with (
            pytest.raises(DatagenBackendError, match="Part publication in progress"),
            publication_lock(gen.files_dir.resolve()),
        ):
            pass

    def publish(path: Path, data: dict):
        if path == gen.files_dir / ".bulk_load_pending.json":
            assert_busy()
        return real_publish(path, data)

    def move(source: Path, target: Path, **kwargs):
        assert_busy()
        return real_move(source, target, **kwargs)

    monkeypatch.setattr(generator_base, "publish_json", publish)
    monkeypatch.setattr(organized_publication, "_place_staged_file", move)
    gen.generate_bulk_load_files()
    assert gen.check_bulk_load_files_exist()


def test_parquet_staging_file_groups_rows_up_to_the_limit(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = tmp_path / "orders.parquet"
    prices = pa.array(range(130_000), pa.int64()).cast(pa.decimal128(21, 0)).cast(pa.decimal128(15, 2))
    pq.write_table(pa.table({"o_orderkey": range(130_000), "o_totalprice": prices}), source)

    path = gen._write_parquet_staging_file("stage", "orders", "parquet", [source], limit=125_000)

    metadata = pq.read_metadata(path)
    assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [122_880, 2_120]
    assert metadata.row_group(0).column(1).physical_type == "INT64"
