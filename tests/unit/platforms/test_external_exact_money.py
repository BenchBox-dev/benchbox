from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox.platforms.base.external_scan import detect_external_scan

duckdb = pytest.importorskip("duckdb")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

AMOUNTS = ("9999999999999.99", "0.10", "0.20")
EXPECTED = (Decimal("10000000000000.29"), "DECIMAL(38,2)")


class _Benchmark:
    def get_schema(self):
        return {"sales": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "amount", "type": "DECIMAL(15,2)"}]}}


class _HeaderBenchmark(_Benchmark):
    csv_has_header = True


def _total(tmp_path, file_name, text, column_names, benchmark=None):
    path = tmp_path / file_name
    path.write_text(text, encoding="utf-8")
    scan = detect_external_scan(
        [path], column_names=column_names, table_name="sales", benchmark=benchmark or _Benchmark()
    )
    return duckdb.connect().execute(f"SELECT SUM(amount), typeof(SUM(amount)) FROM {scan.expression}").fetchone()


@pytest.mark.parametrize(
    ("file_name", "header", "suffix"),
    [("sales.tbl", "", "|"), ("sales.tbl", "", ""), ("sales.csv", "id,amount\n", "")],
    ids=["tbl_trailing", "tbl", "csv_header"],
)
def test_external_text_scan_keeps_declared_decimal_amounts(tmp_path, file_name, header, suffix):
    delimiter = "," if file_name.endswith(".csv") else "|"
    rows = "".join(f"{number}{delimiter}{amount}{suffix}\n" for number, amount in enumerate(AMOUNTS))

    benchmark = _HeaderBenchmark() if header else None

    assert _total(tmp_path, file_name, header + rows, ["id", "amount"], benchmark) == EXPECTED


def test_external_text_scan_reads_an_empty_amount_as_null(tmp_path):
    scan_total = _total(tmp_path, "sales.tbl", "1|2.30|\n2||\n", ["id", "amount"])

    assert scan_total == (Decimal("2.30"), "DECIMAL(38,2)")
