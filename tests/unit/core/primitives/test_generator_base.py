from __future__ import annotations

import contextlib
import csv
import gzip
import io
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.primitives.generator_base import PrimitivesDataGeneratorBase
from benchbox.core.primitives.native_source import NativeTPCHSourceError
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import DataGenerationManifest, read_source_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class _TestableGenerator(PrimitivesDataGeneratorBase):
    _benchmark_name = "test_primitives"
    _display_name = "Test Primitives"
    _auxiliary_dir = "test_primitives_auxiliary"
    _logger_name = "benchbox.core.test_primitives.generator"


def _make_gen(tmp_path: Path) -> _TestableGenerator:
    return _TestableGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)


def _write_orders_tbl(output_dir: Path, rows: list[tuple] | None = None) -> Path:
    if rows is None:
        rows = [
            ("1", "370", "O", "172799.49", "1996-01-02", "5-LOW", "Clerk#000000951", "0", "comment"),
            ("2", "781", "O", "38426.09", "1996-12-01", "1-URGENT", "Clerk#000000880", "0", "remark"),
            ("3", "1234", "F", "205654.30", "1993-10-14", "5-LOW", "Clerk#000000955", "0", "note"),
        ]
    path = output_dir / "orders.tbl"
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write("|".join(str(v) for v in row) + "\n")
    return path


def test_native_staging_and_bulk_pin_raw_shards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gen = _make_gen(tmp_path)
    gen.tpch_generator.datagen_binding = BoundDatagenBackend("native", "0.3.0")
    root = gen.source_dir
    old = root / ".benchbox-generation-old"
    old.mkdir(parents=True)
    current = root / ".benchbox-generation-current"
    current.mkdir()
    _write_orders_tbl(root)
    _write_orders_tbl(old)
    source = DataGenerationManifest(
        output_dir=root,
        benchmark="tpch",
        scale_factor=gen.scale_factor,
        generator_backend="benchbox-datagen",
        stamp=False,
    )
    for key in (20, 10):
        path = current / f"orders.tbl.{key}"
        path.write_text(f"{key}|370|O|10.00|1996-01-02|5-LOW|Clerk#000000951|0|current|\n")
        source.add_entry("orders", path, row_count=1)
    lineitem = current / "lineitem.tbl"
    lineitem.write_text("20|current|\n")
    source.add_entry("lineitem", lineitem, row_count=1)
    replacement = DataGenerationManifest(
        output_dir=root,
        benchmark="tpch",
        scale_factor=gen.scale_factor,
        generator_backend="benchbox-datagen",
        stamp=False,
    )
    replacement.add_entry("orders", old / "orders.tbl", row_count=3)
    replacement.add_entry("lineitem", lineitem, row_count=1)

    def generate_then_switch() -> dict[str, Path | list[Path]]:
        manifest_path = source.write()
        next_manifest = root / ".other_writer_manifest.json"
        next_manifest.write_text(json.dumps(replacement.to_dict()), encoding="utf-8")
        next_manifest.replace(manifest_path)
        return {"orders": [current / "orders.tbl.20", current / "orders.tbl.10"], "lineitem": lineitem}

    monkeypatch.setattr(gen.tpch_generator, "generate", generate_then_switch)
    staged = gen.generate()
    assert staged["orders_stage"].read_text(encoding="utf-8").splitlines() == [
        "20|370|O|10.00|1996-01-02|5-LOW|Clerk#000000951|0|current",
        "10|370|O|10.00|1996-01-02|5-LOW|Clerk#000000951|0|current",
    ]
    assert staged["lineitem_stage"].read_text(encoding="utf-8") == "20|current\n"

    with (gen.files_dir / "csv_small_1k.csv").open(newline="") as stream:
        assert [row[0] for row in csv.reader(stream)] == ["o_orderkey", "20", "10"]

    reused = _make_gen(tmp_path)
    reused.tpch_generator.datagen_binding = gen.tpch_generator.datagen_binding
    reused.bind_source_manifest(read_source_manifest(tmp_path))
    assert reused.check_bulk_load_files_exist()
    (reused.files_dir / "csv_small_1k.csv").unlink()
    bulk = reused.generate_bulk_load_files()
    with bulk["csv_small_uncompressed"].open(newline="") as stream:
        assert [row[0] for row in csv.reader(stream)] == ["o_orderkey", "20", "10"]
    (current / "orders.tbl.10").unlink()
    with pytest.raises(NativeTPCHSourceError, match="orders"):
        reused.generate_bulk_load_files()


def test_shared_legacy_root_does_not_replace_newer_source_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gen = _make_gen(tmp_path)
    gen.tpch_generator.datagen_binding = BoundDatagenBackend("legacy")
    root = gen.source_dir

    def make_source(key: int) -> tuple[DataGenerationManifest, dict[str, Path]]:
        folder = root / f".benchbox-generation-{key}"
        folder.mkdir()
        source = DataGenerationManifest(
            output_dir=root, benchmark="tpch", scale_factor=gen.scale_factor, generator_backend="legacy", stamp=False
        )
        tables = {}
        for table in ("orders", "lineitem"):
            path = folder / f"{table}.tbl"
            path.write_text(f"{key}|row|\n", encoding="utf-8")
            source.add_entry(table, path, row_count=1)
            tables[table] = path
        return source, tables

    first, tables = make_source(1)
    newer, _ = make_source(2)

    def generate_then_switch() -> dict[str, Path]:
        manifest_path = first.write()
        competing = root / ".other_writer_manifest.json"
        competing.write_text(json.dumps(newer.to_dict()), encoding="utf-8")
        competing.replace(manifest_path)
        return tables

    monkeypatch.setattr(gen.tpch_generator, "generate", generate_then_switch)
    monkeypatch.setattr(gen, "_check_bulk_load_files_exist", lambda source: True)
    with pytest.raises(RuntimeError, match="TPC-H source manifest changed"):
        gen.generate()

    manifest = read_source_manifest(root)
    assert manifest["benchmark"] == "tpch"
    assert manifest["tables"]["orders"]["formats"]["tbl"][0]["path"] == ".benchbox-generation-2/orders.tbl"


class TestGetTpchRowCount:
    def test_region_fixed(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._get_tpch_row_count("region") == 5

    def test_nation_fixed(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._get_tpch_row_count("nation") == 25

    def test_orders_scales(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        expected = round(1_500_000 * 0.01)
        assert gen._get_tpch_row_count("orders") == expected

    def test_unknown_table_returns_zero(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._get_tpch_row_count("nonexistent") == 0

    def test_lineitem_scales(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        expected = round(6_001_215 * 0.01)
        assert gen._get_tpch_row_count("lineitem") == expected


class TestWriteStagingFile:
    def test_strips_trailing_delimiter(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl").write_bytes(b"1|hello|world|\n2|foo|bar|\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"1|hello|world\n2|foo|bar\n"

    def test_keeps_all_columns_without_trailing_delimiter(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl").write_bytes(b"1|hello\n2|world\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"1|hello\n2|world\n"

    def test_preserves_empty_fields_and_text(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl").write_bytes(b"1||007|0.10|\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"1||007|0.10\n"

    def test_limit_spans_shards(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl.1").write_bytes(b"1|a|\n2|b|\n")
        (tmp_path / "orders.tbl.2").write_bytes(b"3|c|\n4|d|\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")), limit=3)
        assert path.read_bytes() == b"1|a\n2|b\n3|c\n"

    def test_reads_gzip_source(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        with gzip.open(tmp_path / "orders.tbl.gz", "wb") as f:
            f.write(b"1|a|\n2|b|\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"1|a\n2|b\n"

    def test_reads_zstd_source(self, tmp_path: Path):
        import zstandard

        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl.zst").write_bytes(zstandard.ZstdCompressor().compress(b"1|a|\n2|b|\n"))
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"1|a\n2|b\n"

    def test_empty_source(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl").write_bytes(b"")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b""

    def test_zstd_source_stopped_at_the_limit_is_only_read_from_the_calling_thread_while_open(self, tmp_path: Path):
        import zstandard

        gen = _make_gen(tmp_path)
        payload = b"".join(b"%d|%s|\n" % (index, b"x" * 40) for index in range(200_000))
        (tmp_path / "lineitem.tbl.1.zst").write_bytes(zstandard.ZstdCompressor().compress(payload))
        caller = threading.get_ident()
        touches: list[tuple[str, int, bool]] = []
        state = {"closed": False}
        open_source = gen._open_tbl_binary

        class _AuditedStream:
            def __init__(self, inner):
                self._inner = inner

            def __iter__(self):
                return self

            def __next__(self):
                touches.append(("next", threading.get_ident(), state["closed"]))
                return next(self._inner)

            def __getattr__(self, name):
                attribute = getattr(self._inner, name)
                if not callable(attribute):
                    return attribute

                def audited(*args, **kwargs):
                    touches.append((name, threading.get_ident(), state["closed"]))
                    return attribute(*args, **kwargs)

                return audited

        @contextlib.contextmanager
        def audited_open(file_path):
            with open_source(file_path) as stream:
                try:
                    yield _AuditedStream(stream)
                finally:
                    state["closed"] = True

        with patch.object(gen, "_open_tbl_binary", audited_open):
            path = gen._write_staging_file("lineitem_stage.tbl", sorted(tmp_path.glob("lineitem.tbl*")), limit=1_000)
        time.sleep(0.2)

        lines = path.read_bytes().splitlines()
        assert len(lines) == 1_000
        assert lines[0] == b"0|" + b"x" * 40
        assert lines[-1] == b"999|" + b"x" * 40
        assert touches
        assert {thread for _, thread, _ in touches} == {caller}
        assert not [name for name, _, closed in touches if closed]

    def test_normalises_crlf_line_endings(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl").write_bytes(b"1|a|\r\n2|b|\r\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"1|a\n2|b\n"

    def test_skips_a_shard_with_an_empty_first_line(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        (tmp_path / "orders.tbl.1").write_bytes(b"\n1|a|\n")
        (tmp_path / "orders.tbl.2").write_bytes(b"3|c|\n")
        path = gen._write_staging_file("orders_stage.tbl", sorted(tmp_path.glob("orders.tbl*")))
        assert path.read_bytes() == b"3|c\n"


class TestReadTblFile:
    def test_reads_rows(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        _write_orders_tbl(tmp_path)
        rows = gen._read_tbl_file(tmp_path / "orders.tbl")
        assert len(rows) == 3
        assert rows[0][0] == "1"

    def test_respects_limit(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        _write_orders_tbl(tmp_path)
        rows = gen._read_tbl_file(tmp_path / "orders.tbl", limit=2)
        assert len(rows) == 2

    def test_strips_trailing_empty(self, tmp_path: Path):
        gen = _make_gen(tmp_path)

        path = tmp_path / "trailing.tbl"
        path.write_text("1|hello|\n2|world|\n")
        rows = gen._read_tbl_file(path)
        assert rows[0] == ("1", "hello")


class TestReadTblFiles:
    def test_reads_single_file(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        _write_orders_tbl(tmp_path)
        rows = gen._read_tbl_files(sorted(tmp_path.glob("orders.tbl*")))
        assert len(rows) == 3

    def test_reads_multiple_shards(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        for i in range(1, 4):
            shard = tmp_path / f"orders.tbl.{i}"
            shard.write_text(f"{i}|data|F|100.0|1996-01-01|1-URGENT|Clerk|0|comment\n")
        rows = gen._read_tbl_files(sorted(tmp_path.glob("orders.tbl*")))
        assert len(rows) == 3

    def test_reads_gzip_compressed(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        path = tmp_path / "orders.tbl.gz"
        with gzip.open(path, "wt") as f:
            f.write("1|data|F|100.0|1996-01-01|1-URGENT|Clerk|0|comment\n")
        rows = gen._read_tbl_files(sorted(tmp_path.glob("orders.tbl*")))
        assert len(rows) == 1


class TestParseTblStream:
    def test_parses_pipe_delimited(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        stream = io.StringIO("1|hello|world\n2|foo|bar\n")
        rows = gen._parse_tbl_stream(stream, limit=10)
        assert len(rows) == 2
        assert rows[0] == ("1", "hello", "world")

    def test_respects_limit(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        stream = io.StringIO("1|a\n2|b\n3|c\n")
        rows = gen._parse_tbl_stream(stream, limit=2)
        assert len(rows) == 2


class TestValidateFilename:
    def test_valid_filename(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._validate_filename("test.csv") == "test.csv"

    def test_strips_directory_traversal(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._validate_filename("../../../etc/passwd") == "passwd"

    def test_rejects_empty(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        with pytest.raises(ValueError, match="cannot be empty"):
            gen._validate_filename("")

    def test_rejects_null_byte(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        with pytest.raises(ValueError, match="null byte"):
            gen._validate_filename("test\x00.csv")

    def test_rejects_special_chars(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        with pytest.raises(ValueError, match="invalid characters"):
            gen._validate_filename("file with spaces.csv")

    def test_rejects_hidden_files(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        with pytest.raises(ValueError, match="Hidden files"):
            gen._validate_filename(".hidden")

    def test_allows_dotted_extensions(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._validate_filename("data.csv.gz") == "data.csv.gz"


class TestWriteCsv:
    def test_writes_header_and_data(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)
        rows = [("1", "370", "O", "172799.49", "1996-01-02", "5-LOW", "Clerk", "0", "comment")]
        path = gen._write_csv("test.csv", rows)
        content = path.read_text()
        assert "o_orderkey" in content
        assert "172799.49" in content

    def test_validates_filename(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)
        with pytest.raises(ValueError, match="cannot be empty"):
            gen._write_csv("", [])


class TestCompressFile:
    def test_gzip_compression(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        source = tmp_path / "test.csv"
        source.write_text("hello,world\n")
        compressed = gen._compress_file(source, "gzip")
        assert compressed.suffix == ".gz"
        assert compressed.exists()

    def test_bzip2_compression(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        source = tmp_path / "test.csv"
        source.write_text("hello,world\n")
        compressed = gen._compress_file(source, "bzip2")
        assert compressed.suffix == ".bz2"
        assert compressed.exists()

    def test_unsupported_compression_raises(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        source = tmp_path / "test.csv"
        source.write_text("data\n")
        with pytest.raises(ValueError, match="Unsupported compression"):
            gen._compress_file(source, "lz4")


class TestCheckBulkLoadFilesExist:
    def test_returns_false_when_missing(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen.check_bulk_load_files_exist() is False

    def test_returns_false_when_scale_factor_mismatch(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)

        expected_files = [
            "csv_small_1k.csv",
            "csv_medium_100k.csv",
            "csv_large_1m.csv",
            "parquet_small_1k.parquet",
            "parquet_medium_100k.parquet",
            "parquet_large_1m.parquet",
            "csv_with_errors.csv",
            "csv_with_nulls.csv",
            "csv_parallel_part1.csv",
            "csv_parallel_part2.csv",
            "csv_parallel_part3.csv",
            "csv_parallel_part4.csv",
        ]
        for f in expected_files:
            (gen.files_dir / f).write_text("data")

        metadata = {"scale_factor": 999.0}
        with open(gen.files_dir / ".bulk_load_metadata.json", "w", encoding="utf-8") as f:
            json.dump(metadata, f)
        assert gen.check_bulk_load_files_exist() is False

    def test_returns_true_when_all_present(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)
        expected_files = [
            "csv_small_1k.csv",
            "csv_medium_100k.csv",
            "csv_large_1m.csv",
            "parquet_small_1k.parquet",
            "parquet_medium_100k.parquet",
            "parquet_large_1m.parquet",
            "csv_with_errors.csv",
            "csv_with_nulls.csv",
            "csv_parallel_part1.csv",
            "csv_parallel_part2.csv",
            "csv_parallel_part3.csv",
            "csv_parallel_part4.csv",
        ]
        for f in expected_files:
            (gen.files_dir / f).write_text("data")

        metadata = {"scale_factor": 0.01}
        with open(gen.files_dir / ".bulk_load_metadata.json", "w", encoding="utf-8") as f:
            json.dump(metadata, f)
        assert gen.check_bulk_load_files_exist() is True


class TestLockMechanism:
    def test_acquire_and_release_lock(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)
        assert gen._acquire_bulk_load_lock(timeout=5) is True
        lock_path = gen.files_dir / ".bulk_load_generation.lock"
        assert lock_path.exists()
        gen._release_bulk_load_lock()
        assert not lock_path.exists()

    def test_release_without_acquire_is_noop(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen._release_bulk_load_lock()

    def test_is_process_running_current_pid(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._is_process_running(os.getpid()) is True

    def test_is_process_running_nonexistent_pid(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen._is_process_running(99999999) is False


class TestSpecialTestFiles:
    @pytest.fixture()
    def gen_with_files_dir(self, tmp_path: Path) -> _TestableGenerator:
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)
        return gen

    def test_error_and_null_files(self, gen_with_files_dir: _TestableGenerator):
        rows = [
            ("1", "370", "O", "172799.49", "1996-01-02", "5-LOW", "Clerk#000000951", "0", "comment"),
        ] * 200
        files = gen_with_files_dir._generate_error_and_null_files(rows)
        assert "csv_with_errors" in files
        assert "csv_with_nulls" in files
        assert "csv_upsert_data" in files
        for path in files.values():
            assert Path(path).exists()

    def test_format_variant_files(self, gen_with_files_dir: _TestableGenerator):
        rows = [
            ("1", "370", "O", "172799.49", "1996-01-02", "5-LOW", "Clerk#000000951", "0", "comment"),
        ] * 10
        files = gen_with_files_dir._generate_format_variant_files(rows)
        assert "csv_quoted_fields" in files
        assert "csv_custom_delim" in files
        assert "csv_utf8_encoded" in files

    def test_parallel_load_files(self, gen_with_files_dir: _TestableGenerator):
        rows = [
            ("1", "370", "O", "172799.49", "1996-01-02", "5-LOW", "Clerk#000000951", "0", "comment"),
        ] * 100
        files = gen_with_files_dir._generate_parallel_load_files(rows)
        assert len(files) == 4
        for key in ["csv_parallel_part1", "csv_parallel_part2", "csv_parallel_part3", "csv_parallel_part4"]:
            assert key in files


class TestGetDataSourceBenchmark:
    def test_returns_tpch(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        assert gen.get_data_source_benchmark() == "tpch"


class TestStagingTableFileGeneration:
    def test_generates_from_orders_data(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        _write_orders_tbl(tmp_path)
        result = gen._generate_staging_table_files()
        assert "orders_stage" in result
        assert Path(result["orders_stage"]).exists()

    def test_generates_lineitem_stage(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        _write_orders_tbl(tmp_path)

        lineitem = tmp_path / "lineitem.tbl"
        lineitem.write_text(
            "1|1|155190|1|17|21168.23|0.04|0.02|N|O|1996-03-13|1996-02-12|1996-03-22|DELIVER IN PERSON|TRUCK|comment\n"
        )
        result = gen._generate_staging_table_files()
        assert "lineitem_stage" in result

    def test_skips_when_no_orders(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        result = gen._generate_staging_table_files()
        assert "orders_stage" not in result


class TestBulkLoadMetadata:
    def test_writes_metadata_json(self, tmp_path: Path):
        gen = _make_gen(tmp_path)
        gen.files_dir.mkdir(parents=True, exist_ok=True)
        gen._write_bulk_load_metadata()
        metadata_file = gen.files_dir / ".bulk_load_metadata.json"
        assert metadata_file.exists()
        data = json.loads(metadata_file.read_text())
        assert data["scale_factor"] == 0.01
        assert "generated_at" in data
