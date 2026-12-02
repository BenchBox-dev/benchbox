from __future__ import annotations

import contextlib
import csv
import hashlib
import time
from datetime import datetime
from unittest.mock import patch

import pyarrow as pa
import pytest

from benchbox.platforms.influxdb.adapter import InfluxDBAdapter
from benchbox.platforms.influxdb.client import InfluxDBConnection, to_line_protocol
from tests.unit.endless_csv_stream import EndlessStream

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class _FakeClient:
    def __init__(self):
        self.writes: list[tuple[str, str]] = []
        self.visible_offset = 0

    def write(self, data, write_precision):
        self.writes.append((data, write_precision))

    def query(self, query):
        total = sum(len(data.split("\n")) for data, _ in self.writes)
        return pa.table({"count(*)": [total + self.visible_offset]})


@pytest.fixture
def adapter():
    with patch("benchbox.platforms.influxdb.adapter.INFLUXDB_AVAILABLE", True):
        return InfluxDBAdapter(token="token", _deployment_selector="core", host="localhost", ssl=False)


def _reference_lines(adapter, path, config, measurement):
    lines = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            record = {}
            if config["timestamp"] in row:
                ts = row[config["timestamp"]]
                try:
                    record["time"] = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except ValueError:
                    record["time"] = None
            for tag in config["tags"]:
                if tag in row:
                    record[tag] = row[tag]
            for field in config["fields"]:
                if field in row and row[field]:
                    try:
                        value = float(row[field])
                    except ValueError:
                        continue
                    record[field] = (
                        int(value) if value.is_integer() and field not in adapter._FLOAT_ONLY_FIELDS else value
                    )
            tags = {c: record.get(c) for c in config["tags"] if record.get(c) is not None}
            fields = {c: record.get(c) for c in config["fields"] if record.get(c) is not None}
            if not fields:
                continue
            ts = record.get("time")
            lines.append(to_line_protocol(measurement, tags, fields, ts if isinstance(ts, datetime) else None))
    return lines


def _split(line):
    prefix, fields, *stamp = line.replace("\\ ", "\0").split(" ")
    parsed = {}
    for item in fields.split(","):
        key, _, raw = item.partition("=")
        parsed[key] = ("i", int(raw[:-1])) if raw.endswith("i") else ("f", float(raw))
    return prefix.replace("\0", "\\ "), tuple(sorted(parsed.items())), tuple(stamp)


def _load(adapter, tmp_path, name, csv_text, filename=None, client=None):
    (tmp_path / (filename or f"{name}.csv")).write_text(csv_text, encoding="utf-8")
    client = client or _FakeClient()
    conn = InfluxDBConnection(host="h", token="t", database="d")
    conn._client = client
    conn._client_type = "influxdb3"
    with patch("benchbox.platforms.influxdb._dependencies.INFLUXDB3_AVAILABLE", True):
        rows, _, meta = adapter.load_data(benchmark=None, connection=conn, data_dir=tmp_path)
    lines = [line for data, _ in client.writes for line in data.split("\n")]
    return rows, meta, lines, client


class TestInfluxArrowLoadParity:
    def test_per_column_checksums_and_batching(self, adapter, tmp_path):
        header = "time,hostname,total,used_percent\n"
        body = "".join(f"2026-02-01T00:00:{i % 60:02d}Z,h{i % 4},{i * 1024},{i % 100}\n" for i in range(25_000))
        config = adapter._tsbs_table_configs()["mem"]
        (tmp_path / "ref.csv").write_text(header + body, encoding="utf-8")
        expected = _reference_lines(adapter, tmp_path / "ref.csv", config, "mem")

        rows, _, lines, client = _load(adapter, tmp_path, "mem", header + body)

        assert rows["mem"] == len(lines) == len(expected) == 25_000
        assert all(data.count("\n") < 10_000 for data, _ in client.writes)
        assert {precision for _, precision in client.writes} == {"ns"}

        def column_sums(items):
            sums = {}
            for column in ("hostname", "total", "used_percent", "time"):
                digest = hashlib.sha256()
                for line in items:
                    prefix, fields, stamp = _split(line)
                    values = {
                        "hostname": prefix.split(",", 1)[1] if "," in prefix else "",
                        "total": dict(fields).get("total"),
                        "used_percent": dict(fields).get("used_percent"),
                        "time": stamp,
                    }
                    digest.update(repr(values[column]).encode())
                sums[column] = digest.hexdigest()
            return sums

        assert column_sums(sorted(lines)) == column_sums(sorted(expected))


class TestAbandonedTsbsReader:
    def test_closing_the_generator_early_never_reads_a_closed_stream(self, adapter, tmp_path):
        config = adapter._tsbs_table_configs()["cpu"]
        path = tmp_path / "cpu.csv"
        path.write_text("time,hostname,usage_user\n", encoding="utf-8")
        late = 0
        for _ in range(10):
            stream = EndlessStream(b"time,hostname,usage_user\n", b"2024-01-01T00:00:00Z,host_0,1.5\n")
            with patch(
                "benchbox.platforms.influxdb.adapter._open_binary_stream", return_value=contextlib.closing(stream)
            ):
                batches = adapter._iter_tsbs_batches(path, config)
                assert next(batches).num_rows > 0
                batches.close()
            time.sleep(0.05)
            late += stream.reads_after_close
        assert late == 0
