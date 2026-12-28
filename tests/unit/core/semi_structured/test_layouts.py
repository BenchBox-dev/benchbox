from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from benchbox.core.semi_structured.events import EventSpec, events
from benchbox.core.semi_structured.layouts import RECEIPT_NAME, generate, verify

duckdb = pytest.importorskip("duckdb", minversion="2.0.0")
pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize(
    ("layout", "codec", "payload_promoted", "file_rows"),
    [
        ("unshredded", "uncompressed", False, [33]),
        ("envelope", "snappy", False, [33]),
        ("deep", "zstd", True, [33]),
        ("mixed", "zstd", True, [16, 17]),
    ],
)
def test_variant_layout_preserves_promoted_and_residual_values(
    tmp_path: Path, layout: str, codec: str, payload_promoted: bool, file_rows: list[int]
) -> None:
    spec = EventSpec(33, profile="telemetry", evolution=True)
    receipt = generate(tmp_path, spec, layout, codec)
    files = [str(tmp_path / name) for name in receipt["files"]]
    with duckdb.connect() as connection:
        results = connection.execute("SELECT event_id, data FROM read_parquet(?) ORDER BY event_id", [files]).fetchall()
        typed_columns = connection.execute(
            "SELECT DISTINCT path_in_schema, type, compression FROM parquet_metadata(?)", [files[-1]]
        ).fetchall()
    assert results == [(event["event_id"], event) for event in events(spec)]
    typed_paths = {(path, typ) for path, typ, _ in typed_columns if path.endswith(", typed_value")}
    if layout == "unshredded":
        assert not typed_paths
    else:
        assert ("data, typed_value, bucket, typed_value", "INT64") in typed_paths
    assert (
        ("data, typed_value, payload, typed_value, nested, typed_value, code, typed_value", "INT64") in typed_paths
    ) == payload_promoted
    assert all(
        not any(residual in path for residual in ("mirror", "cid", "coupon", "amount")) for path, _ in typed_paths
    )
    assert {compression for _, _, compression in typed_columns} == {codec.upper()}
    assert receipt["file_rows"] == file_rows
    assert receipt["logical_sha256"] == generate(tmp_path / "control", spec, "json")["logical_sha256"]


def test_clustered_layout_changes_physical_order_not_logical_answers(tmp_path: Path) -> None:
    spec = EventSpec(70)
    ids_by_layout = {}
    receipts = {}
    for clustered in (False, True):
        directory = tmp_path / str(clustered)
        receipts[clustered] = generate(directory, spec, "deep", clustered=clustered)
        path = directory / receipts[clustered]["files"][0]
        with duckdb.connect() as connection:
            ids_by_layout[clustered] = connection.execute(
                "SELECT event_id, variant_extract(data, 'bucket')::BIGINT FROM read_parquet(?)", [str(path)]
            ).fetchall()
    assert ids_by_layout[True] == sorted(ids_by_layout[False], key=lambda pair: (pair[1], pair[0]))
    assert ids_by_layout[False] != ids_by_layout[True]
    assert receipts[False]["answers"] == receipts[True]["answers"]
    assert receipts[False]["logical_sha256"] == receipts[True]["logical_sha256"]


def test_fixed_struct_and_json_controls_are_distinct_types(tmp_path: Path) -> None:
    spec = EventSpec(20, profile="ai", evolution=True)
    struct = generate(tmp_path / "struct", spec, "struct")
    text = generate(tmp_path / "json", spec, "json")
    struct_path = str(tmp_path / "struct" / struct["files"][0])
    json_path = str(tmp_path / "json" / text["files"][0])
    with duckdb.connect() as connection:
        rows = connection.execute(
            "SELECT data.payload.model.usage.tokens, data.payload.amount, data.payload.revision "
            "FROM read_parquet(?) ORDER BY event_id",
            [struct_path],
        ).fetchall()
        documents = connection.execute("SELECT data FROM read_parquet(?) ORDER BY event_id", [json_path]).fetchall()
    source = list(events(spec))
    assert [json.loads(document) for (document,) in documents] == source
    payloads = [cast(dict[str, Any], event["payload"]) for event in source]
    assert rows == [
        (payload["model"]["usage"]["tokens"], str(payload["amount"]), payload.get("revision")) for payload in payloads
    ]


def test_reuse_rejects_mismatched_identity_and_file_corruption(tmp_path: Path) -> None:
    spec = EventSpec(30)
    receipt = generate(tmp_path, spec, "deep")
    path = tmp_path / receipt["files"][0]
    original_mtime = path.stat().st_mtime_ns
    assert generate(tmp_path, spec, "deep") == receipt
    assert path.stat().st_mtime_ns == original_mtime
    for changed_spec, layout, codec, row_group_size, clustered in (
        (replace(spec, seed=spec.seed + 1), "deep", "zstd", 65536, False),
        (spec, "envelope", "zstd", 65536, False),
        (spec, "deep", "snappy", 65536, False),
        (spec, "deep", "zstd", 2048, False),
        (spec, "deep", "zstd", 65536, True),
    ):
        with pytest.raises(ValueError, match="identity"):
            verify(tmp_path, changed_spec, layout, codec, row_group_size, clustered)
    with path.open("r+b") as stream:
        stream.seek(10)
        byte = stream.read(1)
        stream.seek(10)
        stream.write(bytes([byte[0] ^ 1]))
    with pytest.raises(ValueError, match="file evidence"):
        generate(tmp_path, spec, "deep")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")
    assert generate(tmp_path, spec, "deep", force=True) == receipt
    assert unrelated.read_text(encoding="utf-8") == "keep"


def test_reuse_rejects_altered_answers(tmp_path: Path) -> None:
    spec = EventSpec(5)
    receipt = generate(tmp_path, spec, "deep")
    receipt["answers"] = {}
    (tmp_path / RECEIPT_NAME).write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        generate(tmp_path, spec, "deep")


@pytest.mark.parametrize(
    ("layout", "codec", "row_group_size", "match"),
    [
        ("unknown", "zstd", 2048, "layout"),
        ("deep", "invalid", 2048, "codec"),
        ("deep", "zstd", 1024, "row_group_size"),
        ("mixed", "zstd", 2048, "two events"),
    ],
)
def test_invalid_configuration_creates_no_artifacts(
    tmp_path: Path, layout: str, codec: str, row_group_size: int, match: str
) -> None:
    output = tmp_path / "output"
    with pytest.raises(ValueError, match=match):
        generate(output, EventSpec(1), layout, codec, row_group_size)
    assert not output.exists()


@pytest.mark.parametrize("codec", ["snappy", "zstd", "uncompressed"])
@pytest.mark.parametrize("size", [16_384, 1_048_576])
def test_storage_controls_preserve_late_fields(tmp_path: Path, codec: str, size: int) -> None:
    spec = EventSpec(17, evolution=True, depth=8)
    receipt = generate(tmp_path, spec, "mixed", codec, size)
    with duckdb.connect() as con:
        paths = [str(tmp_path / name) for name in reversed(receipt["files"])]
        rows = con.execute(
            "SELECT event_id, data.payload.revision::INTEGER FROM read_parquet(?) ORDER BY event_id", [paths]
        ).fetchall()
    assert rows == [(index, 2 if index >= 8 else None) for index in range(17)]


def test_row_group_size_controls_physical_group_count(tmp_path: Path) -> None:
    spec = EventSpec(4100, depth=1)
    small = generate(tmp_path / "small", spec, "envelope", row_group_size=2048)
    large = generate(tmp_path / "large", spec, "envelope", row_group_size=8192)
    assert small["row_groups"] == 3
    assert large["row_groups"] == 1


def test_empty_deep_keeps_its_explicit_physical_schema(tmp_path: Path) -> None:
    receipt = generate(tmp_path, EventSpec(0), "deep")
    assert receipt["file_rows"] == [0]
    assert "payload.nested.code" in receipt["promoted_paths"][0]
