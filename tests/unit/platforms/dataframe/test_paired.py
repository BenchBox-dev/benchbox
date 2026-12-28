from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.read_primitives.simplification import Probe
from benchbox.platforms.dataframe import paired
from benchbox.platforms.dataframe.paired import FramePairSource, PairedDiagnosticsError

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REF = Probe("ref", "reference", "l_quantity > 5", None, False)
_CASE = Probe("case", "range", "l_quantity > 5 AND l_quantity > 0", "ref", False)
_CONTROL = Probe("ctl", "control", "l_quantity > 0", None, False)
_QUANTITIES = [None, 1, 5, 6, 10, 20]


def _context(engine):
    if engine == "polars":
        pl = pytest.importorskip("polars")
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        adapter = PolarsDataFrameAdapter()
        table = pl.LazyFrame(
            {"l_orderkey": [1] * 6, "l_quantity": _QUANTITIES, "l_tax": [1] * 6},
            schema={"l_orderkey": pl.Int64, "l_quantity": pl.Int64, "l_tax": pl.Int64},
        )
    else:
        pd = pytest.importorskip("pandas")
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

        adapter = PandasDataFrameAdapter()
        table = pd.DataFrame({"l_orderkey": [1] * 6, "l_quantity": _QUANTITIES, "l_tax": [1] * 6})
    ctx = adapter.create_context()
    ctx.register_table("lineitem", table)
    return adapter, ctx


@pytest.mark.parametrize("engine", ["polars", "pandas"])
def test_source_returns_actual_counts(engine):
    adapter, ctx = _context(engine)
    source = FramePairSource(adapter, ctx, engine)
    run, submitted = source.prepare(_CASE)
    assert run() == 3
    assert submitted == _CASE.predicate
    assert source.plans(_CASE) == (None, None)
    assert "unknown" in source.settings["plan_metrics"]


class _Builder:
    def __init__(self):
        self.metadata = {}

    def add_execution_metadata(self, key, value):
        self.metadata[key] = value


def _instance(**attrs):
    return SimpleNamespace(paired=True, pair_control=_CONTROL, query_pairs=(_REF, _CASE), **attrs)


def test_hook_passes_iterations_subset_and_control():
    adapter, ctx = _context("polars")
    builder = _Builder()
    config = SimpleNamespace(options={"power_iterations": 4, "benchmark_options": {"paired": True}}, queries=["case"])
    adapter._record_paired_diagnostics(builder, ctx, config, _instance(), execute=True)
    report = builder.metadata["paired_diagnostics"]
    assert report["scan_control"]["samples"][0]["value"] == 5
    assert len(report["cases"][0]["challenge"]["samples"]) == 8
    assert report["cases"][0]["correctness"] == "match"


def test_requested_without_usable_instance_is_explicit():
    adapter, ctx = _context("pandas")
    config = SimpleNamespace(options={"benchmark_options": {"paired": True}}, queries=None)
    with pytest.raises(PairedDiagnosticsError, match="does not enable"):
        adapter._record_paired_diagnostics(_Builder(), ctx, config, None, execute=True)


def test_unsupported_platform_is_explicit():
    adapter = SimpleNamespace(platform_name="Dask")
    with pytest.raises(PairedDiagnosticsError, match="not 'dask'"):
        paired.run_paired_diagnostics(adapter, None, _instance(), 1, None)


def test_run_stop_skips_diagnostics(monkeypatch):
    adapter, ctx = _context("polars")
    monkeypatch.setattr("benchbox.platforms.dataframe.benchmark_mixin.run_stop_requested", lambda: True)
    builder = _Builder()
    adapter._record_paired_diagnostics(
        builder, ctx, SimpleNamespace(options={}, queries=None), _instance(), execute=True
    )
    assert builder.metadata == {}
