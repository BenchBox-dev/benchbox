from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner, Result

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.cli.main import cli
from benchbox.core.flightdata.downloader import FlightDataDownloader
from benchbox.core.nyctaxi.downloader import _TripDataDownloader
from benchbox.utils import native_datagen
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.data_generation]

TABLES = ("region", "nation", "supplier", "customer", "part", "partsupp", "orders", "lineitem")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))


def _run(output: Path, *extra: str, benchmark: str = "tpch") -> Result:
    command = ["run", "--platform", "duckdb", "--benchmark", benchmark, "--scale", "0.01", "--phases", "generate,load"]
    result = CliRunner().invoke(cli, [*command, "--output", str(output), "--non-interactive", "--no-progress", *extra])
    assert result.exit_code == 0, result.output
    return result


def _manifest(root: Path) -> dict[str, Any]:
    (path,) = root.rglob(MANIFEST_FILENAME)
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_same_tables(left: Path, right: Path, tables: tuple[str, ...] = TABLES) -> None:
    (first,), (second,) = left.rglob("*.duckdb"), right.rglob("*.duckdb")
    with duckdb.connect() as connection:
        connection.execute(f"ATTACH '{first}' AS a (READ_ONLY)")
        connection.execute(f"ATTACH '{second}' AS b (READ_ONLY)")
        for table in tables:
            assert (
                connection.execute(f"DESCRIBE a.{table}").fetchall()
                == connection.execute(f"DESCRIBE b.{table}").fetchall()
            )
            for one, other in (("a", "b"), ("b", "a")):
                query = f"SELECT count(*) FROM (FROM {one}.{table} EXCEPT ALL FROM {other}.{table})"
                assert connection.execute(query).fetchone() == (0,), table


def test_obt_parts_load_the_unsplit_table(tmp_path: Path) -> None:
    if not native_datagen.supports_source_parts(native_datagen.load_benchbox_datagen()):
        pytest.skip("This benchbox-datagen build does not split source files")

    plain, split = tmp_path / "plain", tmp_path / "split"
    _run(plain, "--table-format", "parquet", benchmark="tpcds_obt")
    _run(split, "--table-format", "parquet", "--file-layout", "parts=2", benchmark="tpcds_obt")
    table = "tpcds_sales_returns_obt"
    manifest = _manifest(split)
    assert manifest["native_parts"] == 2
    files = manifest["tables"][table]["formats"]["parquet"]
    assert [entry["path"] for entry in files] == [f"{table}.1.parquet", f"{table}.2.parquet"]
    _assert_same_tables(plain, split, (table,))


@pytest.mark.parametrize("codec", [(), ("--compression", "none")])
def test_explicit_obt_dat_parts_remain_delimited(tmp_path: Path, codec: tuple[str, ...]) -> None:
    if not native_datagen.supports_source_parts(native_datagen.load_benchbox_datagen()):
        pytest.skip("This benchbox-datagen build does not split source files")

    result = _invoke(
        tmp_path,
        "tpcds_obt",
        "--benchmark-option",
        "output_format=dat",
        "--file-layout",
        "parts=2",
        *codec,
    )
    assert result.exit_code == 0, result.output
    files = sorted(tmp_path.rglob("tpcds_sales_returns_obt.*.dat"))
    assert [file.name for file in files] == [f"tpcds_sales_returns_obt.{index}.dat" for index in (1, 2)]
    assert not list(tmp_path.rglob("tpcds_sales_returns_obt*.parquet"))


@pytest.mark.parametrize("codec", ["none", "snappy", "gzip", "zstd"])
@pytest.mark.parametrize("options", [(), ("--table-format", "parquet")])
def test_obt_parts_use_the_requested_parquet_codec(tmp_path: Path, options: tuple[str, ...], codec: str) -> None:
    if not native_datagen.supports_source_parts(native_datagen.load_benchbox_datagen()):
        pytest.skip("This benchbox-datagen build does not split source files")

    result = _invoke(tmp_path, "tpcds_obt", *options, "--file-layout", "parts=2", "--compression", codec)
    assert result.exit_code == 0, result.output
    files = sorted(tmp_path.rglob("tpcds_sales_returns_obt.*.parquet"))
    assert [file.name for file in files] == [f"tpcds_sales_returns_obt.{index}.parquet" for index in (1, 2)]
    expected = "UNCOMPRESSED" if codec == "none" else codec.upper()
    assert {pq.read_metadata(file).row_group(0).column(0).compression for file in files} == {expected}


def test_plain_parquet_parts_load_the_unsplit_data(tmp_path: Path) -> None:
    plain, split = tmp_path / "plain", tmp_path / "split"
    _run(plain, "--table-format", "parquet")
    _run(split, "--table-format", "parquet", "--file-layout", "parts=2")
    manifest = _manifest(split)
    assert manifest["native_parts"] == 2
    files = {table: data["formats"]["parquet"] for table, data in manifest["tables"].items()}
    assert [entry["path"] for entry in files["orders"]] == ["orders.1.parquet", "orders.2.parquet"]
    assert [entry["path"] for entry in files["nation"]] == ["nation.parquet"]
    assert {entry["path"] for group in files.values() for entry in group} == {
        path.name for path in split.rglob("*.parquet")
    }
    _assert_same_tables(plain, split)


@pytest.mark.parametrize(
    ("layout", "table_format", "files"),
    [
        (("--presort", "parquet-sorted", "--file-layout", "partition=orders.o_orderstatus,parts=2"), "parquet", 3),
        (("--presort", "iceberg-sorted"), "iceberg", 1),
        (("--presort", "delta-sorted"), "delta", 1),
    ],
)
def test_a_requested_layout_loads_the_same_rows_as_plain_data(
    tmp_path: Path, layout: tuple[str, ...], table_format: str, files: int
) -> None:
    if table_format != "parquet":
        pytest.importorskip({"delta": "deltalake", "iceberg": "pyiceberg"}[table_format])
    _run(tmp_path / "plain")
    _run(tmp_path / "organized", *layout)
    manifest = _manifest(tmp_path / "organized")
    assert manifest["data_organization"]["format"] == table_format
    organized = manifest["data_organization"]["tables"]
    assert organized
    counts = {table: len(manifest["tables"][table]["formats"][table_format]) for table in organized}
    assert min(counts.values()) >= 1 and max(counts.values()) >= files
    _assert_same_tables(tmp_path / "plain", tmp_path / "organized")


def test_partitioned_taxi_fallback_writes_decimal_fares(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unavailable)
    command = ["run", "--platform", "duckdb", "--benchmark", "nyctaxi", "--scale", "0.01", "--phases", "generate"]
    command += ["--table-format", "parquet", "--benchmark-option", "allow_synthetic_fallback=true"]
    command += ["--file-layout", "partition=trips.vendor_id", "--output", str(tmp_path), "--non-interactive"]
    result = CliRunner().invoke(cli, command)
    assert result.exit_code == 0, result.output
    manifest = _manifest(tmp_path)
    (manifest_path,) = tmp_path.rglob(MANIFEST_FILENAME)
    files = manifest["tables"]["trips"]["formats"]["parquet"]
    assert len(files) > 1
    for entry in files:
        schema = pq.read_schema(manifest_path.parent / entry["path"])
        assert str(schema.field("fare_amount").type) == "decimal128(10, 2)"


@pytest.mark.parametrize(
    ("suite", "scale", "parts"), [("nyctaxi", "0.01", 1), ("nyctaxi", "0.01", 2), ("flightdata", "0.1", 1)]
)
def test_a_synthetic_fallback_writes_requested_parquet_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite: str, scale: str, parts: int
) -> None:
    def unreachable(*args: Any, **kwargs: Any) -> None:
        raise OSError("connection reset")

    monkeypatch.setattr(_TripDataDownloader, "_fetch_month_frame", unreachable)
    monkeypatch.setattr(FlightDataDownloader, "_fetch_bts_zip", unreachable)
    formats = []
    write = native_datagen.write_native_tables

    def counted(*args: Any, **kwargs: Any) -> Any:
        formats.append(args[0].table_format)
        return write(*args, **kwargs)

    monkeypatch.setattr(native_datagen, "write_native_tables", counted)
    command = ["run", "--platform", "duckdb", "--benchmark", suite, "--scale", scale, "--phases", "generate"]
    command += ["--table-format", "parquet", "--benchmark-option", "allow_synthetic_fallback=true"]
    if parts > 1:
        command += ["--file-layout", f"parts={parts}"]
    result = CliRunner().invoke(
        cli, [*command, "--output", str(tmp_path / "out"), "--non-interactive", "--no-progress"]
    )
    assert result.exit_code == 0, result.output
    assert formats == ["parquet"]
    manifest = _manifest(tmp_path / "out")
    assert manifest["tables"]
    for table in manifest["tables"].values():
        assert set(table["formats"]) == {"parquet"}
        assert all(entry["sha256"] for entry in table["formats"]["parquet"])
    assert not list((tmp_path / "out").rglob("*.csv*"))
    if suite == "nyctaxi":
        files = manifest["tables"]["trips"]["formats"]["parquet"]
        assert len(files) == parts
        (manifest_path,) = (tmp_path / "out").rglob(MANIFEST_FILENAME)
        for entry in files:
            schema = pq.read_schema(manifest_path.parent / entry["path"])
            for column in ("fare_amount", "tip_amount", "total_amount"):
                assert str(schema.field(column).type) == "decimal128(10, 2)"


SORTED_AND_CLUSTERED = """
table_tunings:
  orders:
    table_name: orders
    sorting: [{name: o_orderkey, type: INTEGER, order: 1}]
    clustering: [{name: o_orderstatus, type: VARCHAR, order: 1}]
"""


@pytest.mark.parametrize(
    ("platform", "option", "value"),
    [
        ("duckdb:local", "--file-layout", "partition=orders.o_orderstatus"),
        ("duck", "--file-layout", "partition=orders.o_orderstatus"),
        ("timescaledb:self-hosted", "--tuning", "tuning.yaml"),
        ("TimescaleDB", "--tuning", "tuning.yaml"),
    ],
)
def test_equivalent_platform_names_accept_the_same_file_layout(
    tmp_path: Path, platform: str, option: str, value: str
) -> None:
    if option == "--tuning":
        value = str(tmp_path / value)
        Path(value).write_text(SORTED_AND_CLUSTERED, encoding="utf-8")
    command = ["run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01", "--non-interactive"]
    result = CliRunner().invoke(cli, [*command, "--dry-run", str(tmp_path / "plan"), option, value])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(("scale", "accepted"), [((), True), (("--scale", "0.01"), False)])
def test_a_compression_level_is_checked_at_the_scale_the_run_uses(
    tmp_path: Path, scale: tuple[str, ...], accepted: bool
) -> None:
    command = ["run", "--platform", "duckdb", "--benchmark", "flightdata", *scale, "--dry-run", str(tmp_path / "plan")]
    options = ["--table-format", "parquet", "--compression", "zstd:3", "--non-interactive"]
    result = CliRunner().invoke(cli, [*command, *options])
    assert (result.exit_code == 0) is accepted, result.output
    assert ("take no compression level" in result.output) is not accepted


def test_partitioned_and_plain_tables_share_the_requested_codec(tmp_path: Path) -> None:
    _run(tmp_path / "out", "--table-format", "parquet:gzip", "--file-layout", "partition=orders.o_orderstatus")
    files = list((tmp_path / "out").rglob("*.parquet"))
    assert {path.parent.name for path in files} > {"o_orderstatus=F"}
    assert {pq.read_metadata(path).row_group(0).column(0).compression for path in files} == {"GZIP"}


def _invoke(output: Path, suite: str, *extra: str) -> Result:
    command = ["run", "--platform", "duckdb", "--benchmark", suite, "--scale", "0.01", "--phases", "generate"]
    return CliRunner().invoke(cli, [*command, "--output", str(output), "--non-interactive", "--no-progress", *extra])


@pytest.mark.parametrize(
    ("layout", "codec"),
    [
        (("--presort", "parquet-sorted"), "gzip"),
        (("--file-layout", "partition=orders.o_orderstatus"), "none"),
        (("--presort", "delta-sorted"), "snappy"),
        (("--presort", "iceberg-sorted", "--table-format", "iceberg"), "gzip"),
    ],
)
def test_organized_files_use_the_requested_codec(tmp_path: Path, layout: tuple[str, ...], codec: str) -> None:
    result = _invoke(tmp_path / "organized", "tpch", *layout, "--compression", codec)

    assert result.exit_code == 0, result.output
    manifest = _manifest(tmp_path / "organized")
    assert manifest["data_organization"]["compression"] == codec
    files = [path for path in (tmp_path / "organized").rglob("*.parquet") if "_delta_log" not in path.parts]
    written = {pq.ParquetFile(path).metadata.row_group(0).column(0).compression for path in files}
    assert written == {"UNCOMPRESSED" if codec == "none" else codec.upper()}


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("--presort", "parquet-sorted", "--compression", "zstd:9"), "take no compression level"),
        (("--presort", "delta-sorted", "--compression", "gzip:5"), "take no compression level"),
        (("--file-layout", "partition=orders.o_orderstatus", "--compression", "xz"), "snappy, gzip, zstd, none"),
        (
            ("--presort", "iceberg-sorted", "--table-format", "iceberg:zstd", "--compression", "gzip"),
            "Conflicting Parquet codecs",
        ),
    ],
)
def test_a_codec_that_organized_files_cannot_use_is_refused_before_writing(
    tmp_path: Path, extra: tuple[str, ...], message: str
) -> None:
    result = _invoke(tmp_path / "organized", "tpch", *extra)

    assert result.exit_code != 0
    assert message in " ".join(result.output.split())
    assert not [path for path in (tmp_path / "organized").rglob("*") if path.is_file()]


def test_datavault_says_its_own_tables_are_not_organized(tmp_path: Path) -> None:
    result = _invoke(tmp_path / "vault", "datavault", "--file-layout", "partition=orders.o_orderstatus")

    assert result.exit_code == 0, result.output
    assert "the Data Vault tables are not organized" in " ".join(result.output.split())


@pytest.mark.parametrize("sorted_tables", [True, False])
def test_a_tuning_file_that_sorts_tables_takes_a_parquet_codec(tmp_path: Path, sorted_tables: bool) -> None:
    tuning = tmp_path / "tuning.yaml"
    sorting = "    sorting: [{name: o_orderkey, type: INTEGER, order: 1}]\n" if sorted_tables else ""
    tuning.write_text(f"table_tunings:\n  orders:\n    table_name: orders\n{sorting}", encoding="utf-8")
    command = ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--phases", "generate"]
    options = ["--tuning", str(tuning), "--compression", "snappy", "--non-interactive", "--no-progress"]
    result = CliRunner().invoke(cli, [*command, *options, "--output", str(tmp_path / "out")])
    if not sorted_tables:
        assert result.exit_code == 2, result.output
        assert "Invalid compression type 'snappy'" in result.output
        assert not (tmp_path / "out").exists()
        return
    assert result.exit_code == 0, result.output
    assert _manifest(tmp_path / "out")["data_organization"]["compression"] == "snappy"


@pytest.mark.parametrize("codec", ["zstd", "snappy"])
def test_compression_names_the_obt_parquet_codec_in_a_fresh_process(tmp_path, codec):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchbox.cli.main",
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            "tpcds_obt",
            "--scale",
            "1",
            "--phases",
            "generate",
            "--non-interactive",
            "--compression",
            codec,
            "--dry-run",
            str(tmp_path / "dry"),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stdout + result.stderr
