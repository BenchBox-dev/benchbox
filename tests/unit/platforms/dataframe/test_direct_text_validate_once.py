from __future__ import annotations

import bz2
import gzip
import lzma
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import zstandard

from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.exceptions import ConfigurationError
from tests.utilities.optional_engines import pyspark_usable

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_PYSPARK = pytest.param("pyspark", marks=pytest.mark.skipif(not pyspark_usable(), reason="needs PySpark and Java"))
_ENGINES = ["polars", "datafusion", _PYSPARK]


_OPEN_ADAPTERS: list[Any] = []


@pytest.fixture(autouse=True)
def _close_adapters():
    yield
    while _OPEN_ADAPTERS:
        _OPEN_ADAPTERS.pop().close()


class _Sales:
    name = "sales"

    def get_schema(self) -> dict[str, Any]:
        columns = [{"name": "id", "type": "BIGINT"}, {"name": "amount", "type": "DECIMAL(16,2)"}]
        return {"sales": {"name": "sales", "columns": columns}}


def _adapter(engine: str, **options: Any) -> Any:
    pytest.importorskip(engine)
    if engine == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        return PolarsDataFrameAdapter(**options)
    if engine == "datafusion":
        from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

        return DataFusionDataFrameAdapter(**options)
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    adapter = PySparkDataFrameAdapter(master="local[1]", driver_memory="1g", shuffle_partitions=1, **options)
    _OPEN_ADAPTERS.append(adapter)
    return adapter


def _load(adapter: Any, paths: list[Path]) -> tuple[Any, int]:
    ctx = adapter.create_context()
    rows = adapter.load_table(ctx, "sales", paths, column_names=["id", "amount"], delimiter="|", benchmark=_Sales())
    return ctx.get_table("sales"), rows


def _shards(tmp_path: Path, engine: str, second: tuple[str, ...] = ("3|-0.02", "4|+00012.3000")) -> list[Path]:
    ending = "" if engine == "polars" else "|"
    paths = []
    for index, lines in enumerate((("1|90071992547409.93", "2|"), second), start=1):
        paths.append(tmp_path / f"sales.tbl.{index}")
        paths[-1].write_text("".join(f"{line}{ending}\n" for line in lines), encoding="utf-8")
    return paths


def _plan(engine: str, table: Any) -> str:
    frame = table.native
    if engine == "polars":
        return frame.explain()
    if engine == "datafusion":
        return f"{frame.optimized_logical_plan().display_indent()}\n{frame.execution_plan().display_indent()}"
    return frame._jdf.queryExecution().toString()


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", _ENGINES)
def test_queries_on_a_loaded_text_table_do_not_check_amounts_again(engine: str, tmp_path: Path) -> None:
    adapter = _adapter(engine)

    table, row_count = _load(adapter, _shards(tmp_path, engine))

    plan = _plan(engine, table).lower()
    assert "[0-9]" not in plan
    assert "invalid decimal" not in plan
    assert "is not a decimal" not in plan
    if engine == "pyspark":
        rows = [(row[0], row[1]) for row in table.native.selectExpr("int(id)", "amount").collect()]
    else:
        rows = materialize_rows(table.select("id", "amount"))
    assert row_count == 4
    assert sorted(rows) == [
        (1, Decimal("90071992547409.93")),
        (2, None),
        (3, Decimal("-0.02")),
        (4, Decimal("12.30")),
    ]


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("value", ["bad", "1e-3", "0.011", "999999999999999.00", "\u0661"])
def test_a_bad_amount_in_a_later_file_stops_the_load(engine: str, value: str, tmp_path: Path) -> None:
    adapter = _adapter(engine)
    ctx = adapter.create_context()
    paths = _shards(tmp_path, engine, (f"3|{value}",))

    with pytest.raises(Exception, match=r"(?i)decimal|column '?amount"):
        adapter.load_table(ctx, "sales", paths, column_names=["id", "amount"], delimiter="|", benchmark=_Sales())

    assert not ctx.table_exists("sales")


def test_datafusion_opens_each_text_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter("datafusion")
    session = adapter.session_ctx
    opened: list[str] = []
    read_csv = session.read_csv

    def record(path: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(Path(str(path)).name)
        return read_csv(path, *args, **kwargs)

    monkeypatch.setattr(session, "read_csv", record)

    _load(adapter, _shards(tmp_path, "datafusion"))

    assert opened == ["sales.tbl.1", "sales.tbl.2"]


def test_datafusion_checks_amounts_within_the_adapter_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    datafusion = pytest.importorskip("datafusion")
    from benchbox.platforms.dataframe import datafusion_df

    spill = tmp_path / "spill"
    spill.mkdir()
    adapter = _adapter("datafusion", target_partitions=3, memory_limit="256MB", temp_dir=spill)
    assert adapter.session_ctx is not None
    partitions: list[int] = []
    limits: list[Any] = []
    runtimes: list[Any] = []
    sessions: list[Any] = []
    configure = adapter._configure_runtime_environment
    spill_pool = datafusion.RuntimeEnvBuilder.with_fair_spill_pool
    spill_dirs = datafusion.RuntimeEnvBuilder.with_disk_manager_specified

    def recording_runtime() -> Any:
        runtimes.append(configure())
        return runtimes[-1]

    def recording_pool(builder: Any, size: int) -> Any:
        limits.append(size)
        return spill_pool(builder, size)

    def recording_dirs(builder: Any, *paths: Any) -> Any:
        limits.append([str(path) for path in paths])
        return spill_dirs(builder, *paths)

    class RecordingConfig(datafusion_df.SessionConfig):
        def with_target_partitions(self, value: int) -> Any:
            partitions.append(value)
            return super().with_target_partitions(value)

    class RecordingSession(datafusion_df.SessionContext):
        def __init__(self, config: Any = None, runtime: Any = None) -> None:
            super().__init__(config, runtime)
            sessions.append(runtime)

    monkeypatch.setattr(adapter, "_configure_runtime_environment", recording_runtime)
    monkeypatch.setattr(datafusion.RuntimeEnvBuilder, "with_fair_spill_pool", recording_pool)
    monkeypatch.setattr(datafusion.RuntimeEnvBuilder, "with_disk_manager_specified", recording_dirs)
    monkeypatch.setattr(datafusion_df, "SessionConfig", RecordingConfig)
    monkeypatch.setattr(datafusion_df, "SessionContext", RecordingSession)

    _load(adapter, _shards(tmp_path, "datafusion"))

    assert sessions == runtimes
    assert len(sessions) == 1
    assert sessions[0] is not None
    assert partitions == [3]
    assert limits == [256 * 1024 * 1024, [str(spill)]]


@pytest.mark.parametrize(
    ("suffix", "compress"),
    [("gz", gzip.compress), ("bz2", bz2.compress), ("xz", lzma.compress), ("zst", zstandard.compress)],
)
def test_datafusion_loads_compressed_text_opening_it_once(
    suffix: str, compress: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _adapter("datafusion")
    path = tmp_path / f"sales.tbl.{suffix}"
    path.write_bytes(compress(b"1|2.50|\n2||\n"))
    session = adapter.session_ctx
    opened: list[Any] = []
    read_csv = session.read_csv

    def record(*args: Any, **kwargs: Any) -> Any:
        opened.append(args[0])
        return read_csv(*args, **kwargs)

    monkeypatch.setattr(session, "read_csv", record)

    table, row_count = _load(adapter, [path])

    assert row_count == 2
    assert sorted(materialize_rows(table.select("id", "amount"))) == [(1, Decimal("2.50")), (2, None)]
    assert len(opened) == 1


class _Notes:
    name = "notes"

    def get_schema(self) -> dict[str, Any]:
        types = {"id": "BIGINT", "note": "VARCHAR(40)", "amount": "DECIMAL(16,2)"}
        columns = [{"name": name, "type": kind} for name, kind in types.items()]
        return {"notes": {"name": "notes", "columns": columns}}


def test_datafusion_loads_a_first_record_with_a_quoted_line_break(tmp_path: Path) -> None:
    adapter = _adapter("datafusion")
    path = tmp_path / "notes.tbl"
    path.write_text('1|"hello\nworld"|3.5\n2|plain|4\n', encoding="utf-8")
    ctx = adapter.create_context()

    adapter.load_table(ctx, "notes", [path], column_names=["id", "note", "amount"], delimiter="|", benchmark=_Notes())

    rows = materialize_rows(ctx.get_table("notes").select("id", "note", "amount"))
    assert sorted(rows) == [(1, "hello\nworld", Decimal("3.50")), (2, "plain", Decimal("4.00"))]


def test_datafusion_creates_a_missing_spill_folder_and_keeps_its_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    datafusion = pytest.importorskip("datafusion")
    from benchbox.platforms.dataframe import datafusion_df

    spill = tmp_path / "missing" / "parents" / "spill"
    adapter = _adapter("datafusion", target_partitions=3, memory_limit="64MB", temp_dir=spill)
    runtimes: list[Any] = []

    class RecordingSession(datafusion.SessionContext):
        def __init__(self, config: Any = None, runtime: Any = None) -> None:
            super().__init__(config, runtime)
            runtimes.append(runtime)

    monkeypatch.setattr(datafusion_df, "SessionContext", RecordingSession)

    assert adapter.session_ctx is not None

    assert spill.is_dir()
    assert len(runtimes) == 1
    assert runtimes[0] is not None


def test_datafusion_refuses_an_unusable_spill_folder(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    adapter = _adapter("datafusion", temp_dir=blocker / "spill")

    with pytest.raises(ConfigurationError, match="temp_dir"):
        _load(adapter, _shards(tmp_path, "datafusion"))


@pytest.mark.parametrize("limit", ["1MiB", "16GiB", "lots", "-1GB", "0", "", 0])
def test_datafusion_refuses_a_memory_limit_it_cannot_apply(limit: str | int) -> None:
    with pytest.raises(ConfigurationError, match=r"memory_limit.*16GB"):
        _adapter("datafusion", memory_limit=limit)
