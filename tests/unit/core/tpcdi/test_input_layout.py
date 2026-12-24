from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.data_organization.config import DataOrganizationConfig, parse_file_layout
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpcdi import platform_power, xml_client
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.dataframe import power
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN, resolve_paths
from benchbox.core.tpcdi.etl.staging import INGEST_DIR
from benchbox.core.tpcdi.phases import run_historical_load, run_incremental_update, run_initialization
from benchbox.core.tpcdi.schema import TABLES
from benchbox.core.tpcdi.sources import input_layout

pytestmark = [pytest.mark.unit, pytest.mark.tpcdi]

LAYOUT = (
    "sort=DailyMarket.dm_s_symb,sort=DailyMarket.dm_date,sort=Trade.t_s_symb,"
    "cluster=WatchHistory.w_c_id,cluster=WatchHistory.w_s_symb"
)


def request(text: str) -> input_layout.LayoutRequest:
    settings = {**parse_file_layout(text), "output_format": "text"}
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
    output = tmp_path_factory.mktemp("tpcdi_layout_source")
    return Path(TPCDIBenchmark(scale_factor=0.01, output_dir=output).generate_source_data().output_dir)


@pytest.mark.medium
def test_every_row_is_kept_in_the_requested_order_and_parts(staging: Path, tmp_path: Path) -> None:
    before = tree_digest(staging)

    layout = input_layout.prepare(staging, tmp_path / "layout", request(f"{LAYOUT},parts=150"))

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


@pytest.mark.medium
def test_files_are_copied_where_hard_links_are_not_supported(
    staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(source: Path, target: Path) -> None:
        raise OSError("hard links are not supported")

    monkeypatch.setattr(input_layout, "os", SimpleNamespace(link=refuse))

    layout = input_layout.prepare(staging, tmp_path / "layout", request("sort=Trade.t_id"))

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
@pytest.mark.fast
def test_cluster_follows_the_z_curve(columns: dict[str, list[int]], expected: list[tuple[int, int]]) -> None:
    rows = list(zip(columns["a"], columns["b"]))
    random.Random(1).shuffle(rows)
    table = pa.table({"a": [a for a, _ in rows], "b": [b for _, b in rows]})

    order = input_layout._order(table, [], ["a", "b"])

    assert [(row["a"], row["b"]) for row in table.take(order).to_pylist()][:8] == expected


@pytest.mark.fast
def test_the_record_names_only_the_settings_that_apply() -> None:
    assert str(request("cluster=watchhistory.W_C_ID,cluster=WatchHistory.w_s_symb,parts=4")) == (
        "cluster=WatchHistory.w_c_id,cluster=WatchHistory.w_s_symb,parts=4"
    )


def duckdb_warehouse(source: Path, work: Path) -> dict[str, list[tuple]]:
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    run_initialization(connection)
    run_historical_load(connection, source, allow_third_party_extensions=True)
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


@pytest.mark.medium
@pytest.mark.parametrize("warehouse", [duckdb_warehouse, polars_warehouse])
def test_the_laid_out_source_loads_the_same_warehouse(staging: Path, tmp_path: Path, warehouse) -> None:
    layout = input_layout.prepare(staging, tmp_path / "layout", request(f"{LAYOUT},parts=3"))

    plain = warehouse(staging, tmp_path / "plain")
    laid_out = warehouse(layout.directory, tmp_path / "laid_out")

    assert plain["FactMarketHistory"] and plain["DimCustomer"]
    for name in TABLES:
        assert laid_out[name] == plain[name], name


@pytest.mark.medium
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
    command = ["run", "--platform", platform, "--benchmark", "tpcdi", "--scale", "0.01", "--non-interactive"]
    command += ["--output", str(tmp_path / "out"), "--file-layout", "sort=Trade.t_id,parts=2"]
    if platform == "duckdb":
        command += ["--platform-option", "allow_third_party_extensions=true"]

    generated = CliRunner().invoke(cli, [*command, "--phases", "generate"])
    assert generated.exit_code == 0, generated.output
    loaded = CliRunner().invoke(cli, [*command, "--phases", "load,power"])
    assert loaded.exit_code == 0, loaded.output

    output = " ".join(loaded.output.split())
    assert "Input layout: sort=Trade.t_id,parts=2." in output
    results = [json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / "runs" / "results").glob("*.json")]
    (result,) = [result for result in results if "tpcdi" in result["benchmark"]]
    assert result["benchmark"]["tpcdi"]["source"]["input_layout"]["request"] == "sort=Trade.t_id,parts=2"
    assert "tpc_di_rps" not in result["summary"].get("tpc_metrics", {})
    assert result["summary"]["validation"] == "not_validated"
    assert [source.name for source in loaded_from] == ["layout"]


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
    "codec": ({"parts": 2, "compression": "gzip"}, "compression='gzip'"),
    "parquet": ({"parts": 2, "output_format": "parquet"}, "output_format='parquet'"),
    "nothing": ({}, "name no layout"),
}


@pytest.mark.fast
@pytest.mark.parametrize("name", sorted(REFUSED_SETTINGS))
def test_python_refuses_a_setting_it_does_not_offer(name: str, tmp_path: Path) -> None:
    settings, message = REFUSED_SETTINGS[name]

    with pytest.raises(ValueError, match=message) as refused:
        TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path / "out", data_organization=settings)

    assert "cluster=TABLE.COLUMN" in str(refused.value)
    assert not (tmp_path / "out").exists()


@pytest.mark.fast
@pytest.mark.parametrize(
    ("kwargs", "name"),
    [
        ({"compress_data": True, "compression_type": "zstd"}, "--compression"),
        ({"compression_type": "gzip"}, "--compression"),
        ({"table_format": "parquet"}, "--table-format parquet"),
    ],
)
def test_python_refuses_settings_tpcdi_would_ignore(kwargs: dict, name: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=f"TPC-DI does not take {name}"):
        TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path / "out", **kwargs)

    assert not (tmp_path / "out").exists()


@pytest.mark.fast
def test_the_lifecycle_refuses_parquet_table_format_for_tpcdi() -> None:
    config = BenchmarkConfig(
        name="tpcdi", display_name="TPC-DI", scale_factor=0.01, options={"table_format": "parquet"}
    )

    with pytest.raises(ValueError, match="TPC-DI does not take --table-format parquet"):
        run_benchmark_lifecycle(config, None, None)


@pytest.mark.fast
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--file-layout", "sort=DimTrade.TradeID"], "Unknown table 'dimtrade'"),
        (["--file-layout", "sort=Trade.nope"], "Unknown column 'nope'"),
        (["--file-layout", "partition=Trade.t_dts"], "do not offer partition="),
        (["--presort", "parquet-sorted"], "does not take --presort"),
        (["--compression", "zstd"], "does not take --compression"),
        (["--compression", "none"], "does not take --compression"),
        (["--table-format", "parquet"], "does not take --table-format parquet"),
    ],
)
def test_the_command_line_refuses_by_name_before_writing(arguments: list[str], message: str, tmp_path: Path) -> None:
    command = ["run", "--platform", "duckdb", "--benchmark", "tpcdi", "--scale", "0.01", "--phases", "generate"]
    command += ["--non-interactive", "--output", str(tmp_path / "out"), *arguments]

    refused = CliRunner().invoke(cli, command)

    assert refused.exit_code != 0
    assert message in " ".join(refused.output.split())
    assert not (tmp_path / "out").exists()


@pytest.mark.fast
@pytest.mark.parametrize(
    ("arguments", "name"),
    [(["--format", "parquet"], "--table-format parquet"), (["--compression", "zstd"], "--compression")],
)
def test_datagen_refuses_settings_tpcdi_would_ignore(arguments: list[str], name: str, tmp_path: Path) -> None:
    command = ["datagen", "--benchmark", "tpcdi", "--scale", "0.01", *arguments]

    refused = CliRunner().invoke(cli, [*command, "--output", str(tmp_path / "out")])

    assert refused.exit_code != 0
    assert f"does not take {name}" in " ".join(refused.output.split())
    assert not (tmp_path / "out").exists()
