from __future__ import annotations

import pytest

from benchbox.core.exceptions import ConfigurationError
from tests.unit.platforms.base.cloud_spark.test_staging_exact_files import (
    _stage,
    _write_delimited,
    _write_manifest,
    _write_parquet,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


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
