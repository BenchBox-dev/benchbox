from __future__ import annotations

import hashlib
import json
import random
import shlex
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, parse_file_layout
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpcdi import platform_power, xml_client
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.dataframe import power
from benchbox.core.tpcdi.etl.ingest_spec import (
    FINWIRE_PATTERN,
    IngestSpecError,
    historical_text_paths,
    parse_ingest_spec,
    resolve_paths,
)
from benchbox.core.tpcdi.etl.staging import INGEST_DIR
from benchbox.core.tpcdi.phases import run_historical_load, run_incremental_update, run_initialization
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.schema import TABLES
from benchbox.core.tpcdi.sources import answer_key, input_layout
from benchbox.utils.scale_factor import format_benchmark_name
from tests.unit.core.tpcdi.test_answer_key import build_staging

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

LAYOUT = (
    "sort=DailyMarket.dm_s_symb,sort=DailyMarket.dm_date,sort=Trade.t_s_symb,"
    "cluster=WatchHistory.w_c_id,cluster=WatchHistory.w_s_symb"
)


def request(text: str, **output: str) -> input_layout.LayoutRequest:
    settings = {**parse_file_layout(text), "output_format": "text", "compression": "none", **output}
    return input_layout.request_from(DataOrganizationConfig.from_dict(settings))


def tree_digest(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def lines(path: Path) -> list[bytes]:
    return [line for part in resolve_paths(str(path)) for line in Path(part).read_bytes().splitlines()]


@pytest.fixture(scope="module")
def staging(tmp_path_factory) -> Path:
    output = tmp_path_factory.mktemp("tpcdi_layout_source") / format_benchmark_name("tpcdi", 0.01)
    return Path(TPCDIBenchmark(scale_factor=0.01, output_dir=output).generate_source_data().output_dir)


def test_numbered_historical_text_preserves_the_answer_key(tmp_path: Path) -> None:
    root = build_staging(tmp_path)
    expected = answer_key.build_answer_key(root, 3)
    batch = root / "Batch1"
    for name in ("Trade", "TradeHistory", "CashTransaction", "HoldingHistory", "WatchHistory", "DailyMarket"):
        plain = batch / f"{name}.txt"
        first, *rest = plain.read_bytes().splitlines(keepends=True)
        plain.unlink()
        (batch / f"{name}_00.txt").write_bytes(first)
        (batch / f"{name}_01.txt").write_bytes(b"".join(rest))
        (batch / f"{name}_old.txt").write_bytes(b"not part of the source\n")

    assert answer_key.build_answer_key(root, 3) == expected


def test_historical_part_order_across_a_digit_boundary(tmp_path: Path) -> None:
    batch = tmp_path / "Batch1"
    batch.mkdir()
    for index in reversed(range(101)):
        (batch / f"DailyMarket_{index:02}.txt").write_text(str(index), encoding="utf-8")
    path = batch / "DailyMarket.txt"
    assert [int(part.read_bytes()) for part in historical_text_paths(path)] == list(range(101))


@pytest.mark.parametrize("suffixes", [("_00", "_02"), ("_01",), ("_00", "_01", "_001"), ("", "_00")])
def test_recount_and_ingest_reject_ambiguous_historical_parts(tmp_path: Path, suffixes: tuple[str, ...]) -> None:
    batch = tmp_path / "Batch1"
    batch.mkdir()
    for suffix in suffixes:
        (batch / f"DailyMarket{suffix}.txt").write_bytes(b"row\n")
    path = batch / "DailyMarket.txt"
    with pytest.raises(IngestSpecError, match="historical"):
        historical_text_paths(path)
    with pytest.raises(IngestSpecError, match="historical"):
        resolve_paths(str(path))


def test_every_row_is_kept_in_the_requested_order_and_parts(staging: Path, tmp_path: Path) -> None:
    before = tree_digest(staging)

    layout = input_layout.prepare(staging, tmp_path, request(f"{LAYOUT},parts=150"))

    assert tree_digest(staging) == before
    for batch in ("Batch1", "Batch2", "Batch3"):
        source, target = staging / batch, layout.directory / batch
        for name in ("Trade.txt", "DailyMarket.txt", "WatchHistory.txt"):
            assert sorted(lines(target / name)) == sorted(lines(source / name)), (batch, name)
        assert lines(target / "CashTransaction.txt") == lines(source / "CashTransaction.txt")

    market = [line.split(b"|") for line in lines(layout.directory / "Batch1" / "DailyMarket.txt")]
    keys = [(fields[1], fields[0]) for fields in market]
    assert keys == sorted(keys)

    source, target = staging / "Batch1", layout.directory / "Batch1"
    parts = [Path(part).name for part in resolve_paths(str(target / "CashTransaction.txt"))]
    assert parts == [f"CashTransaction_{index:03d}.txt" for index in range(150)]
    assert lines(target / FINWIRE_PATTERN) == lines(source / FINWIRE_PATTERN)

    sql = (INGEST_DIR / "customer_mgmt.sql").read_text(encoding="utf-8")
    xml_parts = resolve_paths(str(target / "CustomerMgmt.xml"))
    assert len(xml_parts) > 1
    assert xml_client.parse(sql, xml_parts).equals(xml_client.parse(sql, source / "CustomerMgmt.xml"))


def test_files_are_copied_where_hard_links_are_not_supported(
    staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(source: Path, target: Path) -> None:
        raise OSError("hard links are not supported")

    monkeypatch.setattr(input_layout, "os", SimpleNamespace(link=refuse))

    layout = input_layout.prepare(staging, tmp_path, request("sort=Trade.t_id"))

    linked = layout.directory / "Batch1" / "HR.csv"
    assert linked.read_bytes() == (staging / "Batch1" / "HR.csv").read_bytes()
    assert linked.stat().st_ino != (staging / "Batch1" / "HR.csv").stat().st_ino


@pytest.mark.parametrize(
    ("columns", "expected"),
    [
        (
            {"a": [a for a in range(4) for _ in range(4)], "b": list(range(4)) * 4},
            [(0, 0), (1, 0), (0, 1), (1, 1), (2, 0), (3, 0), (2, 1), (3, 1)],
        ),
        (
            {"a": [a for a in range(2) for _ in range(8)], "b": list(range(8)) * 2},
            [(0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1), (1, 2), (1, 3)],
        ),
    ],
    ids=["equal-ranges", "a-narrow-range-weighs-as-much-as-a-wide-one"],
)
def test_cluster_follows_the_z_curve(columns: dict[str, list[int]], expected: list[tuple[int, int]]) -> None:
    rows = list(zip(columns["a"], columns["b"]))
    random.Random(1).shuffle(rows)
    table = pa.table({"a": [a for a, _ in rows], "b": [b for _, b in rows]})

    order = input_layout._order(table, [], ["a", "b"])

    assert [(row["a"], row["b"]) for row in table.take(order).to_pylist()][:8] == expected


def test_the_record_names_only_the_settings_that_apply() -> None:
    assert str(request("cluster=watchhistory.W_C_ID,cluster=WatchHistory.w_s_symb,parts=4")) == (
        "cluster=WatchHistory.w_c_id,cluster=WatchHistory.w_s_symb,parts=4"
    )


def duckdb_warehouse(source: Path, work: Path) -> dict[str, list[tuple]]:
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    run_initialization(connection)
    run_historical_load(connection, source)
    for batch in (2, 3):
        run_incremental_update(connection, source, batch)
    rows = contents(connection)
    connection.close()
    return rows


def polars_warehouse(source: Path, work: Path) -> dict[str, list[tuple]]:
    pytest.importorskip("polars")
    pytest.importorskip("deltalake")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    run = power.PowerRun(PolarsDataFrameAdapter().create_context(), source, work / "delta")
    try:
        run.initialize()
        run.historical()
        for batch in (2, 3):
            run.incremental(batch)
        return contents(run.session.connection)
    finally:
        run.close()


def contents(connection) -> dict[str, list[tuple]]:
    selects = dict.fromkeys(TABLES, "*") | {"DImessages": "* EXCLUDE (MessageDateAndTime)"}
    return {
        name: connection.execute(f"SELECT {columns} FROM {name} ORDER BY ALL").fetchall()
        for name, columns in selects.items()
    }


@pytest.mark.parametrize("warehouse", [duckdb_warehouse, polars_warehouse])
@pytest.mark.parametrize(
    "output",
    [{}, {"output_format": "parquet", "compression": "snappy"}, {"compression": "zstd"}],
    ids=["text", "parquet", "zstd"],
)
def test_the_laid_out_source_loads_the_same_warehouse(staging: Path, tmp_path: Path, warehouse, output: dict) -> None:
    settings = {**parse_file_layout(f"{LAYOUT},parts=3"), "output_format": "text", "compression": "none", **output}
    exported = DataOrganizationConfig.from_dict(settings).to_dict()
    replay = input_layout.request_from(DataOrganizationConfig.from_dict(exported))
    layout = input_layout.prepare(staging, tmp_path, replay)

    plain = warehouse(staging, tmp_path / "plain")
    laid_out = warehouse(layout.directory, tmp_path / "laid_out")

    assert plain["FactMarketHistory"] and plain["DimCustomer"]
    for name in TABLES:
        assert laid_out[name] == plain[name], name


@pytest.mark.parametrize("platform", ["duckdb", "polars-df"])
def test_generate_then_load_in_another_command_with_the_same_layout(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("polars")
    pytest.importorskip("deltalake")
    loaded_from: list[Path] = []
    power_run = power.PowerRun
    monkeypatch.setattr(
        power,
        "PowerRun",
        lambda ctx, source, *args: loaded_from.append(source) or power_run(ctx, source, *args),
    )
    load = platform_power.run_historical_load
    monkeypatch.setattr(
        platform_power,
        "run_historical_load",
        lambda connection, source, **kwargs: loaded_from.append(source) or load(connection, source, **kwargs),
    )
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("BENCHBOX_RESULTS_DIR", raising=False)
    prepared: list[input_layout.InputLayout] = []
    prepare = input_layout.prepare
    monkeypatch.setattr(input_layout, "prepare", lambda *args: prepared.append(prepare(*args)) or prepared[-1])
    command = ["run", "--platform", platform, "--benchmark", "tpcdi", "--scale", "0.01", "--non-interactive"]
    command += ["--output", str(tmp_path / "out"), "--file-layout", "sort=Trade.t_id,parts=2"]

    generated = CliRunner().invoke(cli, [*command, "--phases", "generate"])
    assert generated.exit_code == 0, generated.output
    assert "The load phase writes the input layout" in " ".join(generated.output.split())
    phases = "load,power" if platform == "duckdb" else "power"
    loaded = CliRunner().invoke(cli, [*command, "--phases", phases])
    assert loaded.exit_code == 0, loaded.output

    output = " ".join(loaded.output.split())
    assert "The load phase writes the input layout" not in output
    assert "Input layout: sort=Trade.t_id,parts=2." in output
    results = [json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / "runs" / "results").glob("*.json")]
    (result,) = [result for result in results if "tpcdi" in result["benchmark"]]
    assert result["benchmark"]["tpcdi"]["source"]["input_layout"]["request"] == "sort=Trade.t_id,parts=2"
    assert result["config"]["queried_file_layout"]
    assert "tpc_di_rps" not in result["summary"].get("tpc_metrics", {})
    assert result["summary"]["validation"] == "not_validated"
    assert loaded_from == [layout.directory for layout in prepared]
    assert [layout.directory.exists() for layout in prepared] == [False]


@pytest.mark.parametrize(
    ("platform", "output", "record"),
    [
        (platform, ["--table-format", "parquet", "--compression", "zstd"], "format=parquet,compression=zstd")
        for platform in ("duckdb", "datafusion", "clickhouse-local", "polars-df", "datafusion-df", "pandas-df")
    ]
    + [(platform, ["--compression", "zstd"], "compression=zstd") for platform in ("datafusion", "clickhouse-local")],
)
def test_every_offered_engine_passes_the_audit_on_converted_inputs(
    platform: str, output: list[str], record: str, staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("chdb" if platform == "clickhouse-local" else "datafusion")
    pytest.importorskip("polars")
    pytest.importorskip("deltalake")
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))
    command = ["run", "--platform", platform, "--benchmark", "tpcdi", "--scale", "0.01", "--non-interactive"]
    command += ["--output", str(staging.parents[1]), "--phases", "generate,load,power"]
    command += [*output, "--file-layout", "parts=2"]

    loaded = CliRunner().invoke(cli, command)

    assert loaded.exit_code == 0, loaded.output
    results = [json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / "runs" / "results").glob("*.json")]
    (result,) = [result for result in results if "tpcdi" in result["benchmark"]]
    block = result["benchmark"]["tpcdi"]
    formats = {table["format"] for table in result["config"]["queried_file_layout"].values()}
    assert ("parquet" in formats) == ("format=parquet" in record)
    assert block["source"]["input_layout"]["request"] == f"parts=2,{record}"
    assert block["source"]["staging_unchanged"]
    audit = block["audit"]
    assert (audit["tests_total"], audit["tests_ok"], audit["failed"]) == (258, 258, [])


@pytest.mark.parametrize("platform", ["duckdb", "polars-df"])
def test_a_failed_run_removes_its_layout_directory(
    platform: str, staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("polars")
    pytest.importorskip("deltalake")
    shutil.copytree(staging, tmp_path / "out" / staging.relative_to(staging.parents[2]))

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the historical load failed")

    monkeypatch.setattr(platform_power, "run_historical_load", fail)
    monkeypatch.setattr(power.PowerRun, "historical", fail)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("BENCHBOX_RESULTS_DIR", raising=False)
    prepared: list[input_layout.InputLayout] = []
    prepare = input_layout.prepare
    monkeypatch.setattr(input_layout, "prepare", lambda *args: prepared.append(prepare(*args)) or prepared[-1])
    command = ["run", "--platform", platform, "--benchmark", "tpcdi", "--scale", "0.01", "--non-interactive"]
    command += ["--output", str(tmp_path / "out"), "--file-layout", "parts=2", "--phases", "generate,load,power"]

    failed = CliRunner().invoke(cli, command)

    assert failed.exit_code != 0, failed.output
    assert [layout.directory.exists() for layout in prepared] == [False]


def test_overlapping_runs_keep_their_own_files_and_leave_the_source_alone(staging: Path) -> None:
    before = tree_digest(staging)
    runs = [
        TPCDIBenchmark(scale_factor=0.01, output_dir=staging.parents[1], data_organization=settings)
        for settings in ({"parts": 2}, {"table_configs": {"DailyMarket": [{"name": "dm_s_symb"}]}})
    ]

    for run in runs:
        run.begin_dataframe_run(profile_for("polars", "dataframe"))
    split, ordered = (run.etl_source_dir / "Batch1" for run in runs)

    assert tree_digest(staging) == before
    assert lines(split / "DailyMarket.txt") == lines(staging / "Batch1" / "DailyMarket.txt")
    assert [(split / name).exists() for name in ("Trade_00.txt", "Trade.txt")] == [True, False]
    assert [(ordered / name).exists() for name in ("Trade_00.txt", "Trade.txt")] == [False, True]
    symbols = [line.split(b"|")[1] for line in lines(ordered / "DailyMarket.txt")]
    assert symbols == sorted(symbols)

    runs[0].release_input_layout()
    assert not split.exists() and ordered.exists()
    runs[1].release_input_layout()
    assert not ordered.exists()
    assert tree_digest(staging) == before


def test_the_seed_workflow_command_for_tpcdi_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = Path(__file__).parents[4] / ".github" / "workflows" / "seed-corpus.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["seed-tpcdi"]["steps"]
    script = next(step["run"] for step in steps if step.get("name") == "Run benchmark")
    command = script.split("command=(", 1)[1].split(")\n", 1)[0]
    for name, value in {"platform": "duckdb", "benchmark": "tpcdi", "scale_factor": "3"}.items():
        command = command.replace("${{ matrix." + name + " }}", value)
    arguments = shlex.split(command.replace("\\\n", " "))
    assert arguments[:4] == ["uv", "run", "benchbox", "run"]
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("BENCHBOX_RESULTS_DIR", raising=False)

    accepted = CliRunner().invoke(
        cli,
        [*arguments[3:], "--non-interactive", "--dry-run", str(tmp_path / "dry")],
    )

    assert accepted.exit_code == 0, accepted.output


@pytest.mark.parametrize(
    "kwargs",
    [{"compression_type": "none"}, {"compression_level": None}, {"compress_data": False, "compression_type": "zstd"}],
)
def test_python_loads_the_generated_files_when_compression_is_off(kwargs: dict, tmp_path: Path) -> None:
    benchmark = TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path / "out", **kwargs)

    assert benchmark.etl_source_dir == benchmark.source_staging_dir


@pytest.mark.parametrize(
    ("arguments", "environment"),
    [(["--compression", "none"], {}), (["--compression", "zstd"], {"BENCHBOX_NO_COMPRESSION": "1"})],
    ids=["none", "disabled-by-environment"],
)
def test_the_command_line_accepts_compression_that_is_off(
    arguments: list[str], environment: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("BENCHBOX_RESULTS_DIR", raising=False)
    command = ["run", "--platform", "duckdb", "--benchmark", "tpcdi", "--scale", "3", "--phases", "generate"]
    command += ["--non-interactive", "--dry-run", str(tmp_path / "dry"), *arguments]

    accepted = CliRunner(env=environment).invoke(cli, command)

    assert accepted.exit_code == 0, accepted.output


@pytest.mark.parametrize(
    ("settings", "record"),
    [
        ({"output_format": "text", "parts": 2}, "parts=2"),
        ({"output_format": "text", "compression": "zstd"}, "compression=zstd"),
        ({"output_format": "parquet"}, "format=parquet,compression=zstd"),
    ],
    ids=["text", "text-zstd", "parquet"],
)
def test_a_config_object_and_a_dict_ask_for_the_same_files(settings: dict, record: str, tmp_path: Path) -> None:
    for organization in (settings, DataOrganizationConfig(**settings)):
        run = TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path, data_organization=organization)
        assert str(run._layout_request) == record


@pytest.mark.parametrize("config", [DataOrganizationConfig(), DataOrganizationConfig(parts=2)])
def test_a_config_object_without_an_output_format_is_refused(config: DataOrganizationConfig) -> None:
    with pytest.raises(ValueError, match='needs output_format="text" or "parquet"'):
        input_layout.request_from(config)


def test_a_text_config_object_writes_plain_text(staging: Path) -> None:
    config = DataOrganizationConfig(table_configs={"Trade": [SortColumn(name="t_id")]}, output_format="text")
    run = TPCDIBenchmark(scale_factor=0.01, output_dir=staging.parents[1], data_organization=config)

    run.begin_dataframe_run(profile_for("polars", "dataframe"))

    assert (run.etl_source_dir / "Batch1" / "Trade.txt").is_file()
    run.release_input_layout()


@pytest.mark.parametrize("platform", ["postgresql", "cedardb", "starrocks"])
@pytest.mark.parametrize(
    "settings",
    [{"table_configs": {"Trade": [{"name": "t_id"}]}}, {"parts": 2}, {"output_format": "parquet"}],
    ids=["sort", "parts", "parquet"],
)
def test_an_engine_that_never_loaded_a_layout_refuses_it_before_copying(
    staging: Path, platform: str, settings: dict
) -> None:
    run = TPCDIBenchmark(scale_factor=0.01, output_dir=staging.parents[1], data_organization=settings)
    before = sorted(staging.parent.iterdir())

    with pytest.raises(ValueError, match=f"not offered on {platform}"):
        run.begin_dataframe_run(profile_for(platform, "sql"))

    assert sorted(staging.parent.iterdir()) == before


@pytest.mark.parametrize(
    ("settings", "suffix"),
    [({"output_format": "parquet"}, ".parquet"), ({"compression": "zstd"}, ".txt.zst")],
    ids=["parquet", "zstd"],
)
def test_converted_files_keep_every_row_in_order(staging: Path, tmp_path: Path, settings: dict, suffix: str) -> None:
    organization = {"output_format": "text", "compression": "none", "parts": 3, **settings}
    request_ = input_layout.request_from(DataOrganizationConfig.from_dict(organization))

    layout = input_layout.prepare(staging, tmp_path, request_)

    for batch in ("Batch1", "Batch3"):
        source = staging / batch / "CashTransaction.txt"
        parts = resolve_paths(str(layout.directory / batch / "CashTransaction.txt"))
        assert [Path(part).name for part in parts] == (
            [f"CashTransaction_{index:02d}{suffix}" for index in range(3)]
            if batch == "Batch1"
            else [f"CashTransaction{suffix}"]
        )
        if suffix == ".parquet":
            table = pa.concat_tables([pq.read_table(part) for part in parts])
            assert table.num_rows == len(lines(source))
        else:
            data = b"".join(pa.input_stream(part, compression="zstd").read() for part in parts)
            assert data.splitlines() == lines(source)


def test_datafusion_reads_parquet_text_columns_as_the_declared_string_type(tmp_path: Path) -> None:
    datafusion = pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion_tpcdi import DataFusionTPCDIHooks

    spec = parse_ingest_spec((INGEST_DIR / "trade_history.sql").read_text(encoding="utf-8"))
    assert spec is not None
    path = tmp_path / "TradeHistory.parquet"
    values = {"BIGINT": 1, "TIMESTAMP": datetime(2017, 7, 7)}
    pq.write_table(pa.table({name: [values.get(sql_type, "CMPT")] for name, sql_type in spec.columns}), path)
    connection = datafusion.SessionContext()

    DataFusionTPCDIHooks().load_files(connection, "history", spec, [str(path)])

    text = [name for name, sql_type in spec.columns if sql_type not in values]
    assert text and [connection.table("history").schema().field(name).type for name in text] == [pa.string()] * len(
        text
    )


REFUSED_SETTINGS = {
    "unknown-table": ({"table_configs": {"nope": [{"name": "x"}]}}, "Unknown table 'nope'"),
    "warehouse-table": ({"table_configs": {"DimTrade": [{"name": "TradeID"}]}}, "Unknown table 'dimtrade'"),
    "unknown-column": ({"table_configs": {"Trade": [{"name": "nope"}]}}, "Unknown column 'nope'"),
    "xml": ({"table_configs": {"CustomerMgmt": [{"name": "c_id"}]}}, "Unknown table 'customermgmt'"),
    "finwire": ({"table_configs": {"FINWIRE": [{"name": "x"}]}}, "Unknown table 'finwire'"),
    "csv": ({"table_configs": {"Prospect": [{"name": "AgencyID"}]}}, "Unknown table 'prospect'"),
    "reference": ({"table_configs": {"Date": [{"name": "sk_dateid"}]}}, "Unknown table 'date'"),
    "partition": ({"table_partition_configs": {"trade": ["t_dts"]}}, "do not offer partition="),
    "hilbert": (
        {"table_cluster_configs": {"trade": ["t_id", "t_dts"]}, "clustering_method": "hilbert"},
        "do not offer Hilbert",
    ),
    "one-column-cluster": ({"table_cluster_configs": {"trade": ["t_id"]}}, "names one column"),
    "gzip": ({"parts": 2, "compression": "gzip"}, "compression='gzip'"),
    "snappy-text": ({"parts": 2, "compression": "snappy"}, "compression='snappy'"),
    "parquet-gzip": ({"output_format": "parquet", "compression": "gzip"}, "compression='gzip'"),
    "delta": ({"parts": 2, "output_format": "delta"}, "output_format='delta'"),
    "nothing": ({}, "name no layout"),
}


@pytest.mark.parametrize("name", sorted(REFUSED_SETTINGS))
def test_python_refuses_a_setting_it_does_not_offer(name: str, tmp_path: Path) -> None:
    settings, message = REFUSED_SETTINGS[name]

    with pytest.raises(ValueError, match=message) as refused:
        TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path / "out", data_organization=settings)

    assert "cluster=TABLE.COLUMN" in str(refused.value)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("kwargs", "name"),
    [
        ({"compress_data": True, "compression_type": "zstd"}, "--compression"),
        ({"table_format": "parquet"}, "--table-format parquet"),
        ({"table_format": "delta"}, "--table-format delta"),
    ],
)
def test_python_refuses_settings_tpcdi_would_ignore(kwargs: dict, name: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=f"TPC-DI does not take {name}"):
        TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path / "out", **kwargs)

    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("table_format", ["parquet", "delta", "iceberg", "vortex"])
def test_the_lifecycle_refuses_a_table_format_for_tpcdi(table_format: str) -> None:
    config = BenchmarkConfig(
        name="tpcdi", display_name="TPC-DI", scale_factor=0.01, options={"table_format": table_format}
    )

    with pytest.raises(ValueError, match=f"TPC-DI does not take --table-format {table_format}"):
        run_benchmark_lifecycle(config, None, None)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--file-layout", "sort=DimTrade.TradeID"], "Unknown table 'dimtrade'"),
        (["--file-layout", "sort=Trade.nope"], "Unknown column 'nope'"),
        (["--file-layout", "partition=Trade.t_dts"], "do not offer partition="),
        (["--presort", "parquet-sorted"], "does not take --presort"),
        (["--compression", "gzip"], "compression='gzip'"),
        (["--compression", "zstd:9"], "does not take a compression level"),
        (["--table-format", "parquet:gzip"], "compression='gzip'"),
        (["--table-format", "parquet,partition:t_dts"], "partition columns"),
        (["--table-format", "delta"], "does not take --table-format delta"),
        (["--table-format", "iceberg"], "does not take --table-format iceberg"),
        (["--table-format", "vortex"], "does not take --table-format vortex"),
    ],
)
def test_the_command_line_refuses_by_name_before_writing(arguments: list[str], message: str, tmp_path: Path) -> None:
    command = ["run", "--platform", "duckdb", "--benchmark", "tpcdi", "--scale", "0.01", "--phases", "generate"]
    command += ["--non-interactive", "--output", str(tmp_path / "out"), *arguments]

    refused = CliRunner().invoke(cli, command)

    assert refused.exit_code != 0
    assert message in " ".join(refused.output.split())
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("platform", ["postgresql", "cedardb", "starrocks"])
@pytest.mark.parametrize(
    "arguments",
    [["--file-layout", "sort=Trade.t_id,parts=2"], ["--table-format", "parquet"], ["--compression", "zstd"]],
    ids=["layout", "parquet", "zstd"],
)
def test_the_command_line_refuses_a_layout_on_an_engine_that_never_loaded_one(
    platform: str, arguments: list[str], tmp_path: Path
) -> None:
    command = ["run", "--platform", platform, "--benchmark", "tpcdi", "--scale", "3", "--phases", "load"]
    command += ["--non-interactive", "--dry-run", str(tmp_path / "dry"), *arguments]

    refused = CliRunner().invoke(cli, command)

    assert refused.exit_code != 0
    assert f"not offered on {platform}" in " ".join(refused.output.split())


@pytest.mark.parametrize(
    ("arguments", "name"),
    [(["--format", "parquet"], "--format parquet"), (["--compression", "zstd"], "--compression")],
)
def test_datagen_refuses_a_conversion_only_the_load_phase_can_make(
    arguments: list[str], name: str, tmp_path: Path
) -> None:
    command = ["datagen", "--benchmark", "tpcdi", "--scale", "0.01", *arguments]

    refused = CliRunner().invoke(cli, [*command, "--output", str(tmp_path / "out")])

    output = " ".join(refused.output.split())
    assert refused.exit_code != 0
    assert f"does not take {name}" in output and "benchbox run" in output
    assert not (tmp_path / "out").exists()
