from __future__ import annotations

import bz2
import gzip
import io
from pathlib import Path

import pytest
import zstandard

from benchbox.core.primitives.generator_base import PrimitivesDataGeneratorBase

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _Generator(PrimitivesDataGeneratorBase):
    _benchmark_name = "test_primitives"
    _display_name = "Test Primitives"
    _auxiliary_dir = "test_primitives_auxiliary"
    _logger_name = "benchbox.core.test_primitives.generator"


def _read_zstd(path: Path) -> bytes:
    with path.open("rb") as stream, zstandard.ZstdDecompressor().stream_reader(stream) as reader:
        return io.BufferedReader(reader).read()


@pytest.mark.parametrize(
    ("codec", "read"),
    [
        ("gzip", lambda path: gzip.decompress(path.read_bytes())),
        ("zstd", _read_zstd),
        ("bzip2", lambda path: bz2.decompress(path.read_bytes())),
    ],
)
def test_compressed_bulk_file_holds_the_source_rows(tmp_path: Path, codec: str, read) -> None:
    source = tmp_path / "orders.csv"
    rows = b"".join(b"%d,comment %d\r\n" % (key, key) for key in range(20_000))
    source.write_bytes(rows + b'20000,"embedded\nnewline and no final terminator"')

    compressed = _Generator(scale_factor=0.01, output_dir=tmp_path, quiet=True)._compress_file(source, codec)

    assert read(compressed) == source.read_bytes()
