from __future__ import annotations

import contextlib
import hashlib
import time
from unittest.mock import patch

import pytest

from tests.unit.endless_csv_stream import EndlessStream
from tests.unit.platforms.test_influxdb_arrow_load import _load, _reference_lines, _split, adapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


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
