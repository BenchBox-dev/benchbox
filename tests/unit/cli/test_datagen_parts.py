from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.cli.app import cli
from benchbox.cli.exit_codes import ExitCode

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]

TPCH_ROWS = {
    "region": 5,
    "nation": 25,
    "supplier": 100,
    "customer": 1500,
    "part": 2000,
    "partsupp": 8000,
    "orders": 15000,
    "lineitem": 60175,
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))


def _datagen(*args: str) -> Result:
    return CliRunner().invoke(cli, ["datagen", *args])


def _part(output: Path, spec: str, *extra: str) -> Result:
    return _datagen("--benchmark", "tpch", "--scale", "0.01", "--datagen-part", spec, "--output", str(output), *extra)


def _load(output: Path, *extra: str, phases: str = "generate,load") -> Result:
    return CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--phases",
            phases,
            "--output",
            str(output),
            "--non-interactive",
            "--no-progress",
            *extra,
        ],
    )


def _flat(result: Result) -> str:
    return re.sub(r"\s+", " ", result.output)


def test_part_runs_assemble_into_a_set_that_loads_like_a_single_machine_run(tmp_path: Path) -> None:
    output = tmp_path / "tpch"
    for spec in ("1-2/4", "3/4", "4/4"):
        assert _part(output, spec).exit_code == 0
    directory = output / "tpch_sf001"
    assert len(list(directory.glob("_datagen_manifest.part-*.json"))) == 4

    guarded = _load(output)
    assert guarded.exit_code != 0
    assert "benchbox datagen --verify-parts" in _flat(guarded)

    verified = _datagen("--verify-parts", str(directory))
    assert verified.exit_code == 0, verified.output
    before = {path.name: path.stat().st_mtime_ns for path in directory.glob("*.tbl*")}

    loaded = _load(output)
    assert loaded.exit_code == 0, loaded.output
    text = _flat(loaded)
    for table, rows in TPCH_ROWS.items():
        assert f"Loaded {rows:,} rows into {table}" in text
    assert {path.name: path.stat().st_mtime_ns for path in directory.glob("*.tbl*")} == before
    assert json.loads((directory / "_datagen_manifest.json").read_text(encoding="utf-8"))["part_set"]["parts"] == 4


@pytest.mark.parametrize(("table_format", "module"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_table_parts_load_with_the_documented_command_and_refuse_another_format(
    tmp_path: Path, table_format: str, module: str
) -> None:
    pytest.importorskip(module)
    output = tmp_path / "tpch"
    for spec in ("1/2", "2/2"):
        written = _part(output, spec, "--format", table_format)
        assert written.exit_code == 0, written.output
    verified = _datagen("--verify-parts", str(output / "tpch_sf001"))
    assert verified.exit_code == 0, verified.output

    refused = _load(output, "--table-format", "vortex")
    assert refused.exit_code != 0
    assert f"holds {table_format} tables" in _flat(refused)

    loaded = _load(output, "--table-format", table_format)
    assert loaded.exit_code == 0, loaded.output
    text = _flat(loaded)
    for table, rows in TPCH_ROWS.items():
        assert f"Loaded {rows:,} rows into {table}" in text


def test_verify_parts_failure_names_the_defect_and_exits_nonzero(tmp_path: Path) -> None:
    output = tmp_path / "tpch"
    assert _part(output, "1-2/4").exit_code == 0
    result = _datagen("--verify-parts", str(output / "tpch_sf001"))
    assert result.exit_code == ExitCode.ERROR
    assert "part 3 of 4 is missing" in _flat(result)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--datagen-part", "0/4"], "Invalid --datagen-part"),
        (["--datagen-part", "5-6/4"], "Invalid --datagen-part"),
        (["--datagen-part", "1/1"], "part count must be at least 2"),
        (["--datagen-part", "1/4", "--datagen-backend", "legacy"], "requires the native datagen backend"),
        (["--datagen-part", "1/4", "--seed", "3"], "not seeded"),
    ],
)
def test_datagen_part_refuses_unsupported_requests(tmp_path: Path, args: list[str], message: str) -> None:
    result = _datagen("--benchmark", "tpch", "--scale", "0.01", "--output", str(tmp_path / "out"), *args)
    assert result.exit_code != 0
    assert message in _flat(result)
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").rglob("*.tbl*"))


@pytest.mark.parametrize("table_format", [None, "delta", "iceberg"])
@pytest.mark.parametrize("target", ["s3://bucket/set", "abfss://c@a.dfs.core.windows.net/set", "dbfs:/Volumes/a/b/c"])
def test_datagen_part_refuses_a_cloud_target_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, table_format: str | None
) -> None:
    monkeypatch.chdir(tmp_path)
    before = sorted(path.name for path in tmp_path.iterdir())
    result = _part(Path("unused"), "1/2", *(["--format", table_format] if table_format else []), "--output", target)
    assert result.exit_code == ExitCode.USAGE, result.output
    assert "writes to a local or shared directory" in _flat(result)
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_datagen_part_refuses_benchmarks_the_library_cannot_split(tmp_path: Path) -> None:
    result = _datagen(
        "--benchmark", "tpcdi", "--scale", "1", "--datagen-part", "1/4", "--output", str(tmp_path / "out")
    )
    assert result.exit_code == ExitCode.USAGE
    assert "cannot split tpcdi" in _flat(result)


def test_organized_slice_fails_before_writing_plain_data(tmp_path: Path, monkeypatch) -> None:
    from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

    monkeypatch.setenv(DATA_ORGANIZATION_ENV, '{"table_configs":{"orders":[{"name":"o_orderdate"}]}}')
    output = tmp_path / "data"
    result = _part(output, "1/4")
    assert result.exit_code == ExitCode.USAGE
    assert "global order" in _flat(result)
    assert not output.exists()


def test_part_write_failure_is_not_usage(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    occupied = output / "tpch_sf001"
    occupied.write_text("occupied", encoding="utf-8")
    result = _part(output, "2/4")
    assert result.exit_code == ExitCode.ERROR
    assert str(occupied) in "".join(result.output.splitlines())
    assert occupied.read_text(encoding="utf-8") == "occupied"


def test_datagen_part_requires_an_output_directory() -> None:
    result = _datagen("--benchmark", "tpch", "--scale", "0.01", "--datagen-part", "1/4")
    assert result.exit_code == ExitCode.USAGE
    assert "requires --output" in _flat(result)


def test_datagen_part_refuses_load_and_query_phases(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--phases",
            "generate,load",
            "--datagen-part",
            "1/4",
            "--output",
            str(tmp_path / "out"),
        ],
    )
    assert result.exit_code == ExitCode.USAGE
    assert "--datagen-part only generates data" in _flat(result)


def test_verify_parts_cannot_be_combined_with_generation_options(tmp_path: Path) -> None:
    result = _datagen("--verify-parts", str(tmp_path), "--benchmark", "tpch")
    assert result.exit_code == ExitCode.USAGE
    assert "cannot be combined" in _flat(result)


def test_datagen_without_benchmark_still_reports_the_missing_option() -> None:
    result = _datagen("--scale", "1")
    assert result.exit_code == ExitCode.USAGE
    assert "Missing option '--benchmark'" in result.output


@pytest.mark.parametrize(
    ("suite", "option", "message"),
    [
        ("tpch", "foo=1", "Unknown benchmark option 'foo'"),
        ("ssb", "foo=1", "does not accept benchmark-specific options"),
        ("tpch", "tpch_refresh_functions=true", "is not supported with --datagen-part for tpch"),
        ("tpch_skew", "skew_preset=sideways", "Invalid value 'sideways'"),
        ("tsbs_devops", "interval_seconds=200000", "invalid tsbs_devops option interval_seconds"),
    ],
)
def test_datagen_part_refuses_options_the_generator_cannot_honor(
    tmp_path: Path, suite: str, option: str, message: str
) -> None:
    out = tmp_path / "out"
    command = ["run", "--benchmark", suite, "--scale", "0.01", "--phases", "generate", "--datagen-part", "1/4"]
    result = CliRunner().invoke(cli, [*command, "--output", str(out), "--benchmark-option", option])
    assert result.exit_code == ExitCode.USAGE, result.output
    assert message in _flat(result)
    assert not out.exists()


def test_disabled_compression_applies_to_parts_as_it_does_to_ordinary_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BENCHBOX_NO_COMPRESSION", "1")
    result = _part(tmp_path, "1/4", "--compression", "zstd")
    assert result.exit_code == 0, result.output
    assert list(tmp_path.rglob("orders.tbl.1")) and not list(tmp_path.rglob("*.zst"))


def test_datagen_part_accepts_compression_none(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli,
        ["run", "--benchmark", "tpch", "--scale", "0.01", "--phases", "generate", "--datagen-part", "1/4"]
        + ["--output", str(tmp_path / "out"), "--compression", "none"],
    )
    assert result.exit_code == 0, result.output


RUN_PART = ["run", "--benchmark", "tpch", "--scale", "0.01", "--phases", "generate", "--datagen-part", "1/4"]


@pytest.mark.parametrize("extra", [["--file-layout", "hive"], ["--timeout", "60"], ["--force", "all"]])
def test_run_part_mode_refuses_other_explicit_options(tmp_path: Path, extra: list[str]) -> None:
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, [*RUN_PART, "--output", str(out), *extra])
    assert result.exit_code == ExitCode.USAGE
    assert f"{extra[0]} not supported with --datagen-part: part mode does not support it yet" in _flat(result)
    assert not out.exists()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("parquet", "delta or iceberg"),
        ("iceberg:lz77", "Invalid compression"),
        ("delta,partition:o_orderdate", "cannot partition"),
    ],
)
def test_run_part_mode_refuses_table_formats_it_cannot_write(tmp_path: Path, value: str, message: str) -> None:
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, [*RUN_PART, "--output", str(out), "--table-format", value])
    assert result.exit_code == ExitCode.USAGE
    assert message in _flat(result)
    assert not out.exists()


ROUTES = {
    "datagen": (["datagen"], "--format"),
    "run": (["run", "--phases", "generate", "--non-interactive"], "--table-format"),
}


def _route(route: str, out: Path, table_format: str | None, *extra: str, benchmark: str = "amplab") -> Result:
    command, flag = ROUTES[route]
    requested = [flag, table_format] if table_format else []
    common = ["--benchmark", benchmark, "--scale", "0.01", "--output", str(out)]
    return CliRunner().invoke(cli, [*command, *common, *requested, *extra])


@pytest.mark.parametrize(("table_format", "module"), [("delta", "deltalake"), ("iceberg", "pyiceberg")])
def test_both_routes_write_ordinary_tables_without_a_worker_selection(
    tmp_path: Path, table_format: str, module: str
) -> None:
    pytest.importorskip(module)
    written = {}
    for route in ROUTES:
        result = _route(route, tmp_path / route, table_format, "--compression", "snappy")
        assert result.exit_code == 0, result.output
        (path,) = (tmp_path / route).rglob("_datagen_manifest.json")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        written[route] = {
            table: [
                (entry["row_count"], entry["metadata"]["compression"]) for entry in recorded["formats"][table_format]
            ]
            for table, recorded in manifest["tables"].items()
        }
        assert not list(path.parent.rglob("*.tbl*"))
    assert written["datagen"] == written["run"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("suite", ["semi_structured", "transaction_primitives", "write_primitives"])
@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_both_routes_refuse_tables_a_suite_cannot_generate(
    tmp_path: Path, route: str, suite: str, table_format: str
) -> None:
    out = tmp_path / "out"
    result = _route(route, out, table_format, benchmark=suite)
    assert result.exit_code == ExitCode.USAGE, result.output
    assert f"{suite} cannot generate {table_format} tables" in _flat(result)
    assert not out.exists()


@pytest.mark.parametrize(("codec", "written"), [("gzip", "GZIP"), ("snappy", "SNAPPY"), ("none", "UNCOMPRESSED")])
def test_datagen_codec_reaches_tables_converted_from_text(tmp_path: Path, codec: str, written: str) -> None:
    import pyarrow.parquet as pq

    pytest.importorskip("deltalake")
    result = _route("datagen", tmp_path, "delta", "--compression", codec, benchmark="datavault")
    assert result.exit_code == 0, result.output
    files = list(tmp_path.rglob("hub_*/*.parquet"))
    assert files
    assert {pq.read_metadata(path).row_group(0).column(0).compression for path in files} == {written}


@pytest.mark.parametrize("part", [[], ["--datagen-part", "1/2"]], ids=["ordinary", "part"])
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("table_format", "codec", "message"),
    [
        ("csv", None, "native delimited text"),
        ("json", None, "native delimited text"),
        ("delta", "bzip2", "Parquet compression 'bzip2' is not supported"),
        ("iceberg", "zstd:3", "take no compression level"),
        (None, "bzip2", "bzip2"),
    ],
)
def test_both_routes_refuse_the_same_formats_and_codecs(
    tmp_path: Path, route: str, part: list[str], table_format: str | None, codec: str | None, message: str
) -> None:
    out = tmp_path / "out"
    result = _route(route, out, table_format, *(["--compression", codec] if codec else []), *part)
    assert result.exit_code == ExitCode.USAGE, result.output
    assert message in _flat(result)
    assert not out.exists()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("suite", "table_format", "codec", "message"),
    [
        ("amplab", None, "gzip", "uncompressed or with zstd, not gzip"),
        ("amplab", "parquet", None, "delta or iceberg, not 'parquet'"),
        ("nyctaxi", None, None, "downloads source files"),
        ("tpcdi", None, "zstd", "cannot split tpcdi"),
    ],
)
def test_both_routes_refuse_the_same_part_requests(
    tmp_path: Path, route: str, suite: str, table_format: str | None, codec: str | None, message: str
) -> None:
    out = tmp_path / "out"
    extra = ["--datagen-part", "1/2", *(["--compression", codec] if codec else [])]
    result = _route(route, out, table_format, *extra, benchmark=suite)
    assert result.exit_code == ExitCode.USAGE, result.output
    assert message in _flat(result)
    assert not out.exists()


@pytest.mark.parametrize("route", ROUTES)
def test_flightdata_parts_never_replace_downloads(tmp_path: Path, route: str) -> None:
    command, _ = ROUTES[route]
    out = tmp_path / "out"
    request = ["--benchmark", "flightdata", "--scale", "0.1", "--datagen-part", "1/2", "--output", str(out)]
    result = CliRunner().invoke(cli, [*command, *request])
    assert result.exit_code == ExitCode.USAGE, result.output
    assert "synthetic FlightData below scale 0.1, not BTS downloads" in _flat(result)
    assert not out.exists()


@pytest.mark.parametrize("table_format", ["parquet", "delta", "iceberg"])
def test_tpcdi_datagen_refuses_every_table_format(tmp_path: Path, table_format: str) -> None:
    result = _route("datagen", tmp_path / "out", table_format, benchmark="tpcdi")
    assert result.exit_code == ExitCode.USAGE, result.output
    assert f"does not take --format {table_format}" in _flat(result)
    assert "'benchbox run' with --table-format parquet or --compression zstd" in _flat(result)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_datagen_writes_table_parts_without_a_fallback_warning(tmp_path: Path, table_format: str) -> None:
    out = tmp_path / "tpch_sf001"
    result = _datagen(
        "--benchmark",
        "tpch",
        "--scale",
        "0.01",
        "--format",
        table_format,
        "--datagen-part",
        "1/2",
        "--output",
        str(out),
    )
    assert result.exit_code == 0, result.output
    assert "may not be supported" not in _flat(result)
    assert list(out.glob("orders/data-*/part-00000001.parquet")) and not list(out.glob("*.tbl*"))


@pytest.mark.parametrize(
    ("codec", "written"), [("zstd", "ZSTD"), ("none", "UNCOMPRESSED"), (None, "ZSTD"), ("snappy", "SNAPPY")]
)
def test_table_parts_use_the_requested_codec(tmp_path: Path, codec: str | None, written: str) -> None:
    import pyarrow.parquet as pq

    out = tmp_path / "tpch_sf001"
    arguments = ["--benchmark", "tpch", "--scale", "0.01", "--format", "delta", "--datagen-part", "1/2"]
    result = _datagen(*arguments, *(["--compression", codec] if codec else []), "--output", str(out))
    assert result.exit_code == 0, result.output
    (part,) = out.glob("orders/data-*/part-00000001.parquet")
    assert pq.read_metadata(part).row_group(0).column(0).compression == written


@pytest.mark.parametrize(
    ("table_format", "codec", "message"),
    [
        ("delta:snappy", "zstd", "Conflicting Parquet codecs"),
        ("delta", "zstd:3", "take no compression level"),
        ("delta", "bzip2", "Parquet compression 'bzip2' is not supported"),
    ],
)
def test_table_parts_refuse_codecs_they_cannot_honor(
    tmp_path: Path, table_format: str, codec: str, message: str
) -> None:
    out = tmp_path / "out"
    options = ["--table-format", table_format, "--compression", codec, "--output", str(out)]
    result = CliRunner().invoke(cli, [*RUN_PART, *options])
    assert result.exit_code == ExitCode.USAGE, result.output
    assert message in _flat(result)
    assert not out.exists()


def test_run_part_mode_names_every_refused_option(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli, [*RUN_PART, "--output", str(tmp_path / "out"), "--timeout", "60", "--file-layout", "hive"]
    )
    assert "--file-layout, --timeout not supported with --datagen-part" in _flat(result)
    assert "part mode does not support them yet" in _flat(result)


def test_datagen_part_refuses_timeout(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = _part(out, "1/4", "--timeout", "60")
    assert result.exit_code == ExitCode.USAGE
    assert "--timeout not supported with --datagen-part" in _flat(result)
    assert not out.exists()


def test_part_mode_still_accepts_verbosity_and_output_flags(tmp_path: Path) -> None:
    assert _part(tmp_path / "a", "1/4", "--verbose").exit_code == 0
    result = CliRunner().invoke(
        cli,
        [*RUN_PART, "--output", str(tmp_path / "b"), "--quiet", "--no-progress", "--non-interactive", "--seed", "0"],
    )
    assert "not supported with --datagen-part: part mode" not in _flat(result)


def test_a_part_run_accepts_a_benchmark_alias(tmp_path: Path) -> None:
    result = _datagen(
        "--benchmark", "tpc-h", "--scale", "0.01", "--datagen-part", "1/2", "--output", str(tmp_path / "tpch")
    )
    assert result.exit_code == 0, result.output
