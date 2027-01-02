from __future__ import annotations

import csv

import pytest

from benchbox.core.results.builder import build_benchmark_results
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.query_normalizer import QueryResultInput

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_render_query_row_uses_execution_time_seconds_when_ms_missing(tmp_path) -> None:
    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)
    row = exporter._render_query_row(
        {
            "query_id": "Q1",
            "status": "SUCCESS",
            "execution_time_seconds": 1.25,
            "rows_returned": 3,
        }
    )

    assert "1250.0" in row


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
def test_csv_and_html_exports_keep_submillisecond_durations(tmp_path, monkeypatch, cloud) -> None:
    result = build_benchmark_results(
        benchmark_name="TPC-H",
        platform_name="DuckDB",
        scale_factor=0.01,
        query_results=[
            QueryResultInput(query_id="1", execution_time_seconds=0.0009, rows_returned=1, status="SUCCESS"),
            QueryResultInput(query_id="2", execution_time_seconds=0.00004, rows_returned=1, status="SUCCESS"),
        ],
    )
    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)
    monkeypatch.setattr(exporter, "is_cloud_output", cloud)

    files = exporter.export_result(result, formats=["csv", "html"])

    with files["csv"].open(encoding="utf-8", newline="") as handle:
        durations = [float(row["execution_time_ms"]) for row in csv.DictReader(handle)]
    assert durations == [pytest.approx(0.9), pytest.approx(0.04)]
    html = files["html"].read_text(encoding="utf-8")
    assert "<td>0.900</td>" in html
    assert "<td>0.040</td>" in html
    assert [query["execution_time_ms"] for query in result.query_results] == [0, 0]
