from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.runner import runner
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpcds_obt import benchmark as obt_module
from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _options(codec: str | None) -> dict[str, Any]:
    return {} if codec is None else {"table_format": "parquet", "table_format_compression": codec}


def _benchmark(directory: Path, codec: str | None) -> Any:
    config = BenchmarkConfig(name="tpcds_obt", display_name="TPC-DS OBT", scale_factor=0.01, options=_options(codec))
    return get_benchmark_instance(
        config, output_dir=directory, extra_kwargs={"dimension_mode": "minimal", "channels": ["store"]}
    )


def _datagen_manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / "_datagen_manifest.json").read_text(encoding="utf-8"))


def _written_codecs(path: Path) -> set[str]:
    metadata = pq.read_metadata(path)
    return {
        metadata.row_group(group).column(column).compression
        for group in range(metadata.num_row_groups)
        for column in range(metadata.num_columns)
    }


@pytest.fixture
def generations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    original = obt_module.write_native_obt

    def recording(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["table_format"])
        return original(*args, **kwargs)

    monkeypatch.setattr(obt_module, "write_native_obt", recording)
    return calls


@pytest.mark.parametrize(
    ("requested", "recorded", "written"),
    [
        (None, "zstd", "ZSTD"),
        ("snappy", "snappy", "SNAPPY"),
        ("gzip", "gzip", "GZIP"),
        ("none", "none", "UNCOMPRESSED"),
    ],
)
def test_the_requested_codec_is_written_and_recorded(
    tmp_path: Path, requested: str | None, recorded: str, written: str
) -> None:
    benchmark = _benchmark(tmp_path, requested)

    [path] = benchmark.generate_data()["output_files"]

    assert _written_codecs(path) == {written}
    manifest = _datagen_manifest(tmp_path)
    [entry] = manifest["tables"][OBT_TABLE_NAME]["formats"]["parquet"]
    assert entry["metadata"]["compression"] == recorded
    assert runner._loaded_table_codec(benchmark, _options(requested), "duckdb", None) == recorded
    assert runner._manifest_identity_matches(benchmark, manifest)


def test_a_changed_codec_regenerates_and_the_same_codec_reuses(tmp_path: Path, generations: list[str]) -> None:
    _benchmark(tmp_path, "snappy").generate_data()
    _benchmark(tmp_path, "snappy").generate_data()
    assert len(generations) == 1

    changed = _benchmark(tmp_path, None)
    assert not runner._manifest_identity_matches(changed, _datagen_manifest(tmp_path))
    [path] = changed.generate_data()["output_files"]
    _benchmark(tmp_path, "zstd").generate_data()

    assert len(generations) == 2
    assert _written_codecs(path) == {"ZSTD"}


def test_output_without_a_recorded_codec_regenerates_once(tmp_path: Path, generations: list[str]) -> None:
    _benchmark(tmp_path, None).generate_data()
    manifest = _datagen_manifest(tmp_path)
    del manifest["tables"][OBT_TABLE_NAME]["formats"]["parquet"][0]["metadata"]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    _benchmark(tmp_path, None).generate_data()
    _benchmark(tmp_path, None).generate_data()

    assert len(generations) == 2


def test_codecs_hold_the_same_rows_under_the_same_data_identity(tmp_path: Path) -> None:
    outputs = {}
    for codec in ("zstd", "snappy", "gzip", "none"):
        [path] = _benchmark(tmp_path / codec, codec).generate_data()["output_files"]
        identity = _datagen_manifest(tmp_path / codec)["data_generation_identity_hash"]
        outputs[codec] = (pq.read_table(path), identity)

    rows, identity = outputs["zstd"]
    assert rows.num_rows > 0
    for codec, (other_rows, other_identity) in outputs.items():
        assert other_rows.equals(rows), codec
        assert other_identity == identity, codec
