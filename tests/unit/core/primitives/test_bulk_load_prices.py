from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path

import pytest

from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("source_format", ["tbl", "parquet"])
def test_bulk_prices_and_cache(tmp_path: Path, source_format: str):
    import pyarrow as pa
    import pyarrow.parquet as pq

    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    price = Decimal("999999999999.99")
    row = ("1", "370", "O", str(price), "1996-01-02", "5-LOW", "Clerk#000000951", "0", "comment")
    if source_format == "tbl":
        (tmp_path / "orders.tbl").write_text("|".join(row) + "|\n", encoding="utf-8")
    else:
        fields = dict(zip(gen._ORDERS_HEADER, ([value] for value in row), strict=True))
        fields["o_totalprice"] = [price]
        pq.write_table(pa.table(fields), tmp_path / "orders.parquet")

    gen.files_dir.mkdir(parents=True)
    user_file = gen.files_dir / "user.parquet"
    user_file.write_bytes(b"user data")
    outputs = gen.generate_bulk_load_files()
    for size in ("small", "medium", "large"):
        for codec in ("uncompressed", "snappy", "gzip", "zstd"):
            path = outputs[f"parquet_{size}_{codec}"]
            data = pq.read_table(path, columns=["o_totalprice"])
            assert data.schema.field("o_totalprice").type == pa.decimal128(15, 2)
            assert data["o_totalprice"].to_pylist() == [price]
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
    pq.write_table(original.set_column(3, "o_totalprice", pa.array([float(price)])), stale, compression="zstd")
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
    assert pq.read_table(stale)["o_totalprice"].to_pylist() == [price]
    assert user_file.read_bytes() == b"user data"

    metadata = gen.files_dir / ".bulk_load_metadata.json"
    original_metadata = metadata.read_text(encoding="utf-8")
    metadata.write_text(json.dumps(json.loads(original_metadata) | {"scale_factor": 1}), encoding="utf-8")
    assert not gen.check_bulk_load_files_exist()
    metadata.write_text(original_metadata, encoding="utf-8")


def test_interrupted_bulk_generation_does_not_certify_stale_upsert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gen = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    source = tmp_path / "orders.tbl"
    source.write_text("1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n", encoding="utf-8")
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
