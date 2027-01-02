from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.runner import qualification

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_dataframe_qualification_records_no_submitted_sql(monkeypatch, tmp_path):
    context = SimpleNamespace(clear_tables=lambda: None)
    adapter = SimpleNamespace(family="expression", load_benchmark_into_context=lambda *args, **kwargs: context)
    monkeypatch.setattr(
        qualification,
        "require_run_generator_data",
        lambda *args: qualification.RunGenerator("native", None, {}),
    )
    monkeypatch.setattr(qualification, "dataframe_runners", lambda *args: {})

    receipt = qualification.qualify_dataframe(
        benchmark_id="tpch", adapter=adapter, benchmark=SimpleNamespace(), data_directory=tmp_path
    )

    assert len(receipt["statements"]) == 22
    assert all(len(entry["sql_sha256"]) == 64 for entry in receipt["statements"])
    assert all("submitted_sql_sha256" not in entry for entry in receipt["statements"])
