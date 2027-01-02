from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.dataframe.benchmark_suite import (
    BenchmarkConfig as DataFrameConfig,
    DataFrameBenchmarkSuite,
    run_sql_vs_dataframe,
)
from benchbox.core.runner import conversion, qualification, runner
from benchbox.core.runner.runner import LifecyclePhases, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.platforms.base.data_loading import DataSourceResolver, parquet_loader_files
from benchbox.platforms.datafusion import DataFusionAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.utils.cloud_storage import CloudStagingPath
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import recorded_size
from benchbox.utils.host_lock import try_lock, unlock
from benchbox.utils.iceberg_layout import open_iceberg_directory
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV
from benchbox.utils.part_publication import open_lock_file
from benchbox.utils.path_utils import dataset_format_path

wheel = pytest.importorskip("benchbox_datagen")
pytest.importorskip("datafusion")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCALE = 0.01
TEXT_FOLDER = "tpch_sf001"
PARQUET_FOLDER = "tpch_sf001__format_parquet"
LAYOUT_FOLDER = "tpch_sf001__format_parquet_layout"


@pytest.fixture(autouse=True)
def _runs_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))


def _config(name: str = "tpch", **options: Any) -> BenchmarkConfig:
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=SCALE,
        compress_data=False,
        compression_type="none",
        options={"ignore_memory_warnings": True, **options},
    )


def _generate_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    formats: list[str] = []
    real = wheel.write_tables

    def counted(*args: Any, **kwargs: Any) -> Any:
        formats.append(kwargs.get("format", "parquet"))
        return real(*args, **kwargs)

    monkeypatch.setattr(wheel, "write_tables", counted)
    return formats


def _snapshot(directory: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(directory)): (path.stat().st_mtime_ns, path.stat().st_size)
        for path in directory.rglob("*")
        if path.is_file() and path.suffix != ".lock"
    }


def _suffixes(tables: dict[str, Any]) -> set[str]:
    return {
        ".tbl" if ".tbl" in Path(path).name else Path(path).suffix
        for value in tables.values()
        for path in (value if isinstance(value, list) else [value])
    }


def _run(tmp_path: Path, platform: str, output_root: Path | None, tag: str) -> Any:
    table_format = {"table_format": "parquet"} if platform == "datafusion" else {}
    benchmark = get_benchmark_instance(_config(), None)
    adapter = (
        DuckDBAdapter(database_path=str(tmp_path / f"{tag}.duckdb"))
        if platform == "duckdb"
        else DataFusionAdapter(working_dir=str(tmp_path / tag))
    )
    result = run_benchmark_lifecycle(
        _config(**table_format),
        DatabaseConfig(type=platform, name=tag, execution_mode="sql"),
        None,
        platform_adapter=adapter,
        benchmark_instance=benchmark,
        output_root=None if output_root is None else str(output_root),
        phases=LifecyclePhases(generate=True, load=True, execute=False),
        enable_resource_monitoring=False,
    )
    assert result.validation_status != "FAILED", result.validation_details
    return benchmark


@pytest.mark.parametrize("with_output", [False, True], ids=["default-folder", "output-folder"])
@pytest.mark.parametrize("order", [("duckdb", "datafusion"), ("datafusion", "duckdb")], ids="-then-".join)
def test_each_platform_reads_its_format_and_leaves_the_other_dataset_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str], with_output: bool
) -> None:
    output = tmp_path / "out" / TEXT_FOLDER if with_output else None
    parent = output.parent if output else tmp_path / "runs" / "datagen"
    folders = {"duckdb": parent / TEXT_FOLDER, "datafusion": parent / PARQUET_FOLDER}
    expected = {"duckdb": {".tbl"}, "datafusion": {".parquet"}}
    written = {"duckdb": {"tbl"}, "datafusion": {"parquet"}}
    calls = _generate_calls(monkeypatch)

    first = _run(tmp_path, order[0], output, "first")
    assert set(calls) == written[order[0]]
    first_calls = len(calls)
    before = _snapshot(folders[order[0]])
    second = _run(tmp_path, order[1], output, "second")

    assert set(calls[first_calls:]) == written[order[1]]
    for platform, benchmark in zip(order, (first, second)):
        assert Path(str(benchmark.output_dir)) == folders[platform]
        assert _suffixes(benchmark.tables) == expected[platform]
    assert not list(folders["datafusion"].rglob("*.tbl*"))
    assert not list(folders["duckdb"].rglob("*.parquet"))
    assert _snapshot(folders[order[0]]) == before
    generated = list(calls)

    repeat = _run(tmp_path, order[0], output, "repeat")

    assert _suffixes(repeat.tables) == expected[order[0]]
    assert calls == generated


def _contents(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.rglob("*")
        if path.is_file() and path.suffix != ".lock"
    }


def test_an_mcp_text_run_leaves_the_parquet_dataset_byte_for_byte_unchanged(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from benchbox.mcp.tools.benchmark import MCPRunRequest, _run_benchmark_impl

    datagen = tmp_path / "runs" / "datagen"
    parquet = Path(str(_run(tmp_path, "datafusion", None, "parquet").output_dir))
    before = _contents(parquet)
    assert any(name.endswith(".parquet") for name in before)

    response = _run_benchmark_impl(
        MCPRunRequest(
            platform="duckdb",
            benchmark="tpch",
            scale_factor=SCALE,
            results_dir=tmp_path / "results",
            anonymize=False,
        )
    )

    assert response["mcp_metadata"]["status"] == "completed", response
    assert response["summary"]["queries"]["total"] > 0, response
    assert response["summary"]["queries"]["failed"] == 0, response
    assert list((datagen / TEXT_FOLDER).glob("lineitem.tbl*"))
    assert not list((datagen / TEXT_FOLDER).rglob("*.parquet"))
    assert _contents(parquet) == before
    assert parquet == datagen / PARQUET_FOLDER


def _cli_generate(*args: str, benchmark: str = "tpch", exit_code: int = 0) -> str:
    result = CliRunner().invoke(
        cli,
        ["run", "--platform", "duckdb", "--benchmark", benchmark, "--scale", str(SCALE), "--non-interactive"]
        + ["--phases", "generate", *args],
    )
    assert result.exit_code == exit_code, result.output
    return " ".join(result.output.split())


@pytest.mark.parametrize("name", ["datavault", "ai_primitives"])
def test_a_layout_run_that_reads_tpch_data_leaves_the_text_folder_alone(tmp_path: Path, name: str) -> None:
    datagen = tmp_path / "runs" / "datagen"
    _cli_generate()
    before = _snapshot(datagen / TEXT_FOLDER)

    _cli_generate("--file-layout", "partition=orders.o_orderstatus", benchmark=name)

    assert _snapshot(datagen / TEXT_FOLDER) == before
    assert list((datagen / LAYOUT_FOLDER).rglob("*.parquet"))
    assert not (datagen / PARQUET_FOLDER).exists()


@pytest.mark.parametrize("name", ["tpch", "datavault"])
def test_layout_runs_and_whole_dataset_parquet_runs_never_replace_each_other(tmp_path: Path, name: str) -> None:
    datagen = tmp_path / "runs" / "datagen"
    layout_folder = datagen / (LAYOUT_FOLDER if name == "tpch" else "datavault_sf001__format_parquet_layout")
    parquet_folder = datagen / (PARQUET_FOLDER if name == "tpch" else "datavault_sf001__format_parquet")
    layout = ("--file-layout", "partition=orders.o_orderstatus")

    _cli_generate(*layout, benchmark=name)
    layout_files = _snapshot(layout_folder)
    _cli_generate("--table-format", "parquet", benchmark=name)
    parquet_files = _snapshot(parquet_folder)
    _cli_generate(*layout, benchmark=name)

    assert layout_files
    assert _snapshot(layout_folder) == layout_files
    assert _snapshot(parquet_folder) == parquet_files


@pytest.mark.parametrize("part", [(), ("--datagen-part", "1/2")], ids=["run", "part-set"])
def test_a_layout_folder_is_not_swapped_for_a_table_format_sibling(tmp_path: Path, part: tuple[str, ...]) -> None:
    folder = tmp_path / LAYOUT_FOLDER
    folder.mkdir()
    target = ["--benchmark", "tpch", "--scale", str(SCALE), "--output", str(folder)]
    run = ["run", "--platform", "duckdb", "--phases", "generate", "--non-interactive", "--table-format", "parquet"]
    command = ["datagen", *part, "--format", "parquet"] if part else run

    refused = CliRunner().invoke(cli, [*command, *target])

    assert refused.exit_code != 0
    assert "file layout" in refused.output.replace("\n", " ")
    assert not (tmp_path / PARQUET_FOLDER).exists()


def test_partition_columns_of_a_table_format_select_the_layout_folder(tmp_path: Path) -> None:
    out = tmp_path / "out"

    requested = "parquet,partition:record_source"
    _cli_generate(
        "--datagen-backend", "legacy", "--table-format", requested, "--output", str(out), benchmark="datavault"
    )

    assert list((out / "datavault_sf001__format_parquet_layout").glob("hub_part/record_source=*/*.parquet"))
    assert not (out / "datavault_sf001__format_parquet").exists()


def test_qualification_keeps_organized_data_out_of_the_text_folder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(qualification, "QUALIFICATION_SCALE_FACTOR", SCALE)
    monkeypatch.setattr(qualification, "qualify_dataframe", lambda **kwargs: {"data": kwargs["data_directory"]})
    monkeypatch.setenv(
        DATA_ORGANIZATION_ENV,
        json.dumps({"output_format": "parquet", "table_configs": {"orders": [{"name": "o_orderdate"}]}}),
    )
    datagen = tmp_path / "runs" / "datagen"
    config = _config("tpch").model_copy(update={"scale_factor": 0.1})
    main = SimpleNamespace(output_dir=datagen / "tpch_sf01", datagen_binding=BoundDatagenBackend("native", None))

    receipt = runner._run_qualification_phase(
        benchmark=main,
        benchmark_config=config,
        database_config=None,
        system_profile=None,
        platform_config=None,
        adapter=None,
        is_dataframe_adapter=True,
        validation_opts=None,
        verbosity_settings=None,
        table_mode="",
    )

    assert receipt["data"] == datagen / LAYOUT_FOLDER
    assert list(receipt["data"].rglob("*.parquet"))
    assert not (datagen / TEXT_FOLDER).exists()


@pytest.mark.parametrize("kept", [["nation"], []], ids=["one-table", "every-table"])
@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_an_export_carries_over_tables_already_in_the_target_format(
    tmp_path: Path, table_format: str, kept: list[str]
) -> None:
    _cli_generate()
    source = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    command = ["convert", "--input", str(source), "--format", table_format]
    converted = CliRunner().invoke(cli, [*command, "--output", str(source)])
    assert converted.exit_code == 0, converted.output
    manifest_path = source / "_datagen_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for name in kept or manifest["tables"]:
        del manifest["tables"][name]["formats"]["tbl"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    exported = CliRunner().invoke(cli, command)
    shutil.rmtree(source)

    assert exported.exit_code == 0, exported.output
    target = source.with_name(f"{TEXT_FOLDER}__format_{table_format}")
    tables = json.loads((target / "_datagen_manifest.json").read_text(encoding="utf-8"))["tables"]
    assert set(tables) == set(manifest["tables"])
    entry = tables["nation"]["formats"][table_format][0]
    assert recorded_size(target / entry["path"], entry) == entry["size_bytes"]
    if table_format == "iceberg":
        assert open_iceberg_directory(target / entry["path"]).scan().to_arrow().num_rows == 25


def test_an_export_that_cannot_include_every_table_publishes_nothing(tmp_path: Path) -> None:
    _cli_generate()
    source = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    for path in source.glob("nation.tbl*"):
        path.unlink()

    refused = CliRunner().invoke(cli, ["convert", "--input", str(source), "--format", "delta"])

    assert refused.exit_code != 0
    assert "for nation" in " ".join(refused.output.split())
    target = source.with_name(f"{TEXT_FOLDER}__format_delta")
    assert not [path for path in target.rglob("*") if path.is_file() and not path.name.endswith(".lock")]


def test_an_export_manifest_is_written_while_both_folders_are_locked(tmp_path: Path, monkeypatch) -> None:
    _cli_generate()
    source = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    target = source.with_name(f"{TEXT_FOLDER}__format_delta")
    free: dict[Path, bool] = {}
    write = conversion.write_manifest

    def probe(manifest: Any, path: Path) -> None:
        for folder in (source, target):
            with open_lock_file(folder.resolve(), "generation") as lock:
                free[folder] = try_lock(lock.fileno())
                if free[folder]:
                    unlock(lock.fileno())
        write(manifest, path)

    monkeypatch.setattr(conversion, "write_manifest", probe)

    exported = CliRunner().invoke(cli, ["convert", "--input", str(source), "--format", "delta"])

    assert exported.exit_code == 0, exported.output
    assert free == {source: False, target: False}


def test_a_layout_folder_passed_without_its_layout_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    layout = ("--file-layout", "partition=orders.o_orderstatus")
    _cli_generate(*layout, "--output", str(out))
    folder = out / LAYOUT_FOLDER
    before = _snapshot(folder)

    _cli_generate(*layout, "--output", str(folder))
    refused = _cli_generate("--output", str(folder), exit_code=1).replace("\n", "")

    assert "file layout" in refused
    assert "--table-format parquet" not in refused
    assert _snapshot(folder) == before


@pytest.mark.parametrize("table_format", ["parquet", "delta"])
def test_convert_writes_the_format_folder_and_leaves_the_input_alone(tmp_path: Path, table_format: str) -> None:
    _cli_generate()
    folder = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    target = folder.parent / f"{TEXT_FOLDER}__format_{table_format}"
    before = _snapshot(folder)
    command = ["convert", "--input", str(folder), "--format", table_format]

    first = CliRunner().invoke(cli, command)
    assert first.exit_code == 0, first.output
    converted = _snapshot(target)
    second = CliRunner().invoke(cli, command)

    assert _snapshot(folder) == before
    manifest = json.loads((target / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["format_preference"] == [table_format]
    assert {name for table in manifest["tables"].values() for name in table["formats"]} == {table_format}
    assert f"--table-format {table_format}" in first.output
    assert second.exit_code != 0
    assert "already holds" in second.output
    assert _snapshot(target) == converted

    _cli_generate("--table-format", table_format)

    assert _snapshot(target) != converted
    assert _snapshot(folder) == before


def test_a_run_loads_a_converted_vortex_folder(tmp_path: Path) -> None:
    pytest.importorskip("vortex")
    _cli_generate()
    folder = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    before = _snapshot(folder)
    converted = CliRunner().invoke(cli, ["convert", "--input", str(folder), "--format", "vortex"])
    assert converted.exit_code == 0, converted.output

    _cli_generate("--table-format", "vortex")

    assert _snapshot(folder) == before


def test_convert_of_the_current_folder_writes_beside_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cli_generate()
    folder = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    before = _snapshot(folder)
    monkeypatch.chdir(folder)

    result = CliRunner().invoke(cli, ["convert", "--input", ".", "--format", "parquet"])

    assert result.exit_code == 0, result.output
    assert (folder.parent / PARQUET_FOLDER / "_datagen_manifest.json").exists()
    assert _snapshot(folder) == before


def test_a_format_folder_passed_as_output_is_used_as_it_is(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _cli_generate("--table-format", "parquet", "--output", str(out))
    folder = out / PARQUET_FOLDER
    before = _snapshot(folder)

    _cli_generate("--table-format", "parquet", "--output", str(folder))
    refused = _cli_generate("--output", str(folder), exit_code=1)

    assert "pass --table-format parquet" in refused.replace("\n", "")
    assert _snapshot(folder) == before
    assert not [path for path in folder.iterdir() if path.is_dir()]
    assert not (out / TEXT_FOLDER).exists()


@pytest.mark.parametrize("platform", ["duckdb", "datafusion"])
def test_a_run_without_a_format_loads_only_text_from_a_converted_folder(tmp_path: Path, platform: str) -> None:
    _cli_generate()
    folder = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    converted = CliRunner().invoke(
        cli, ["convert", "--input", str(folder), "--format", "parquet", "--output", str(folder)]
    )
    assert converted.exit_code == 0, converted.output
    assert list(folder.glob("*.parquet"))

    source = DataSourceResolver(platform_name=platform).resolve(SimpleNamespace(tables=None), folder)
    benchmark = get_benchmark_instance(_config(), None)
    run_benchmark_lifecycle(
        _config(),
        None,
        None,
        benchmark_instance=benchmark,
        phases=LifecyclePhases(generate=True, load=False, execute=False),
        enable_resource_monitoring=False,
    )

    assert _suffixes(source.tables) == {".tbl"}
    assert _suffixes(benchmark.tables) == {".tbl"}


def test_the_dataframe_comparisons_read_the_parquet_folder_or_refuse(tmp_path: Path) -> None:
    _cli_generate()
    text_folder = tmp_path / "runs" / "datagen" / TEXT_FOLDER
    with pytest.raises(ValueError, match="No Parquet data"):
        run_sql_vs_dataframe(scale_factor=SCALE, query_ids=["Q6"], data_dir=text_folder)

    _cli_generate("--table-format", "parquet")
    summary = run_sql_vs_dataframe(scale_factor=SCALE, query_ids=["Q6"])

    assert [result.status for result in summary.query_results] == ["SUCCESS"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (Path("."), "__format_parquet"),
        (Path(".."), "../__format_parquet"),
        (Path("data/tpch_sf001__format_delta"), "data/tpch_sf001__format_parquet"),
    ],
)
def test_a_folder_without_a_name_keeps_its_formats_inside(given: Path, expected: str) -> None:
    formatted = dataset_format_path(given, "parquet")

    assert formatted == Path(expected)
    assert dataset_format_path(formatted, "parquet") == formatted


def test_a_bucket_root_is_not_renamed_into_another_bucket() -> None:
    cloudpathlib = pytest.importorskip("cloudpathlib")

    root = cloudpathlib.S3Client(no_sign_request=True).CloudPath("s3://bucket")

    formatted = dataset_format_path(root, "parquet")

    assert str(formatted) == "s3://bucket/__format_parquet"


@pytest.mark.parametrize("with_output", [False, True], ids=["default-folder", "output-folder"])
def test_the_command_line_keeps_formats_in_separate_folders(tmp_path: Path, with_output: bool) -> None:
    args = ["run", "--platform", "duckdb", "--benchmark", "tpch", "--scale", str(SCALE), "--non-interactive"]
    args += ["--phases", "generate"]
    if with_output:
        args += ["--output", str(tmp_path / "out")]
    parent = tmp_path / "out" if with_output else tmp_path / "runs" / "datagen"

    parquet = CliRunner().invoke(cli, [*args, "--table-format", "parquet"])
    assert parquet.exit_code == 0, parquet.output
    before = _snapshot(parent / PARQUET_FOLDER)
    text = CliRunner().invoke(cli, args)
    assert text.exit_code == 0, text.output

    assert _snapshot(parent / PARQUET_FOLDER) == before
    assert list((parent / TEXT_FOLDER).glob("*.tbl"))
    assert not list((parent / TEXT_FOLDER).glob("*.parquet"))
    assert not list((parent / PARQUET_FOLDER).glob("*.tbl"))


@pytest.mark.parametrize("name", ["read_primitives", "tpchavoc"])
def test_a_shared_source_benchmark_uses_the_source_folder_of_its_format(tmp_path: Path, name: str) -> None:
    orchestrator = BenchmarkOrchestrator(base_dir=str(tmp_path / "runs"))
    benchmark = orchestrator._get_benchmark_instance(_config(name), None)

    run_benchmark_lifecycle(
        _config(name, table_format="parquet"),
        None,
        None,
        benchmark_instance=benchmark,
        phases=LifecyclePhases(generate=True, load=False, execute=False),
        enable_resource_monitoring=False,
    )

    assert Path(str(benchmark.output_dir)) == tmp_path / "runs" / "datagen" / PARQUET_FOLDER
    assert list(Path(str(benchmark.output_dir)).glob("lineitem*.parquet"))


@pytest.mark.parametrize("name", ["write_primitives", "transaction_primitives", "datavault"])
def test_a_derived_benchmark_reads_the_source_folder_of_its_format(tmp_path: Path, name: str) -> None:
    benchmark = BenchmarkOrchestrator(base_dir=str(tmp_path / "runs"))._get_benchmark_instance(_config(name), None)
    owner = benchmark if name == "datavault" else benchmark.data_generator
    datagen = tmp_path / "runs" / "datagen"
    source_attribute = "tpch_source_dir" if name == "datavault" else "source_dir"
    implementation = getattr(owner, "_impl", owner)
    assert Path(str(getattr(implementation, source_attribute))) == datagen / TEXT_FOLDER

    benchmark.output_dir = dataset_format_path(benchmark.output_dir, "parquet")

    assert Path(str(getattr(implementation, source_attribute))) == datagen / PARQUET_FOLDER


def test_an_open_table_part_is_written_into_the_folder_of_its_format(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli,
        ["datagen", "--benchmark", "tpch", "--scale", str(SCALE), "--datagen-part", "1/2"]
        + ["--format", "iceberg", "--output", str(tmp_path / "out")],
    )

    assert result.exit_code == 0, result.output
    assert list((tmp_path / "out" / f"{TEXT_FOLDER}__format_iceberg").rglob("*.parquet*"))
    assert not (tmp_path / "out" / TEXT_FOLDER).exists()


def test_a_part_run_uses_the_format_folder_it_is_given_or_refuses(tmp_path: Path) -> None:
    folder = tmp_path / f"{TEXT_FOLDER}__format_iceberg"
    part = ["datagen", "--benchmark", "tpch", "--scale", str(SCALE), "--output", str(folder), "--datagen-part"]

    first = CliRunner().invoke(cli, [*part, "1/2", "--format", "iceberg"])
    refused = CliRunner().invoke(cli, [*part, "2/2"])

    assert first.exit_code == 0, first.output
    assert list(folder.rglob("*.parquet*"))
    assert not list(folder.glob("tpch_sf*"))
    assert refused.exit_code != 0
    assert "holds iceberg data" in " ".join(refused.output.split())


def _digests(directory: Path, pattern: str) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.rglob(pattern)
    }


def _old_parquet_folder(tmp_path: Path) -> Path:
    written = Path(str(_run(tmp_path, "datafusion", None, "earlier").output_dir))
    return written.rename(written.with_name(TEXT_FOLDER))


def _manifest_formats(folder: Path) -> set[str]:
    manifest = json.loads((folder / "_datagen_manifest.json").read_text(encoding="utf-8"))
    return {name for table in manifest["tables"].values() for name in table["formats"]}


@pytest.mark.parametrize("through", ["tpch", "datavault", "write_primitives"])
def test_a_text_run_on_an_old_parquet_folder_keeps_the_parquet_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, through: str
) -> None:
    folder = _old_parquet_folder(tmp_path)
    before = _digests(folder, "*.parquet")
    assert len(before) == 8
    calls = _generate_calls(monkeypatch)

    if through == "tpch":
        benchmark = _run(tmp_path, "duckdb", None, "text")
        assert _suffixes(benchmark.tables) == {".tbl"}
    else:
        run_benchmark_lifecycle(
            _config(through),
            None,
            None,
            benchmark_instance=BenchmarkOrchestrator(base_dir=str(tmp_path / "runs"))._get_benchmark_instance(
                _config(through), None
            ),
            phases=LifecyclePhases(generate=True, load=False, execute=False),
            enable_resource_monitoring=False,
        )

    assert set(calls) == {"tbl"}
    assert _digests(folder, "*.parquet") == before
    assert _manifest_formats(folder) == {"tbl"}

    generated = len(calls)
    _run(tmp_path, "duckdb", None, "again")
    assert len(calls) == generated
    parquet = _run(tmp_path, "datafusion", None, "parquet")
    assert Path(str(parquet.output_dir)) == folder.with_name(PARQUET_FOLDER)
    assert set(calls[generated:]) == {"parquet"}
    assert _digests(folder, "*.parquet") == before


def test_parquet_kept_beside_text_is_not_read_as_current_data(tmp_path: Path) -> None:
    folder = _old_parquet_folder(tmp_path)
    _run(tmp_path, "duckdb", None, "text")
    (folder / "lineitem.parquet").write_bytes(b"left over")

    (loaded,) = parquet_loader_files("snowpark-connect", folder, ["lineitem"]).values()
    assert loaded and all(".tbl" in path.name and path.is_file() for path in loaded)
    with pytest.raises(ValueError, match="No Parquet data"):
        run_sql_vs_dataframe(data_dir=folder, query_ids=["Q6"], scale_factor=SCALE)
    suite = DataFrameBenchmarkSuite(DataFrameConfig(scale_factor=SCALE, query_ids=["Q6"], benchmark_iterations=1))
    (result,) = suite.run_comparison(platforms=["pandas-df"], data_dir=folder)
    assert [query.status for query in result.query_results] == ["SUCCESS"]


def test_a_text_run_refuses_an_old_folder_whose_parquet_it_cannot_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _old_parquet_folder(tmp_path)
    manifest_path = folder / "_datagen_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    (folder / "lineitem").mkdir()
    (folder / "lineitem.parquet").rename(folder / "lineitem" / "part-00000.parquet")
    manifest["tables"]["lineitem"]["formats"]["parquet"][0]["path"] = "lineitem/part-00000.parquet"
    manifest_path.write_text(json.dumps(manifest))
    before = _snapshot(folder)
    calls = _generate_calls(monkeypatch)

    with pytest.raises(Exception, match=r"table folders \(lineitem\).*--output") as refusal:
        _run(tmp_path, "duckdb", None, "text")

    assert str(folder) in str(refusal.value)
    assert calls == []
    assert _snapshot(folder) == before


def _compare(data_dir: Path) -> Any:
    args = ["compare", "--run", "-p", "duckdb", "-p", "datafusion", "--benchmark", "tpch", "--scale", str(SCALE)]
    args += ["--queries", "6", "--iterations", "1", "--warmup", "0", "--non-interactive", "--data-dir", str(data_dir)]
    return CliRunner().invoke(cli, args)


@pytest.mark.parametrize(
    ("platform", "name", "rewritten"), [("datafusion", PARQUET_FOLDER, set()), ("duckdb", TEXT_FOLDER, {"tbl"})]
)
def test_compare_reads_both_engines_from_the_folder_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, name: str, rewritten: set[str]
) -> None:
    folder = Path(str(_run(tmp_path, platform, None, "earlier").output_dir))
    assert folder.name == name
    calls = _generate_calls(monkeypatch)

    result = _compare(folder)

    assert result.exit_code == 0, result.output
    assert "pass --table-format" not in result.output
    assert set(calls) <= rewritten
    assert [path.name for path in folder.parent.iterdir() if path.is_dir()] == [name]


def test_compare_refuses_a_layout_folder(tmp_path: Path) -> None:
    folder = tmp_path / LAYOUT_FOLDER
    folder.mkdir()

    result = _compare(folder)

    assert result.exit_code != 0
    assert "compare cannot repeat" in " ".join(result.output.split())


def test_a_named_folder_that_is_not_a_dataset_folder_keeps_its_formats_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = tmp_path / "mnt" / "data"
    calls = _generate_calls(monkeypatch)

    first = _run(tmp_path, "datafusion", given, "first")
    generated = len(calls)
    second = _run(tmp_path, "datafusion", given, "second")

    assert Path(str(first.output_dir)) == given / "__format_parquet"
    assert Path(str(second.output_dir)) == given / "__format_parquet"
    assert len(calls) == generated
    assert [path.name for path in given.parent.iterdir()] == ["data"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("data/tpch_sf001", "data/tpch_sf001__format_parquet"),
        ("data/tpch_sf001__backend_native", "data/tpch_sf001__backend_native__format_parquet"),
        ("data/mine", "data/mine/__format_parquet"),
        ("data/mine/__format_parquet", "data/mine/__format_parquet"),
    ],
)
def test_only_a_dataset_folder_gets_a_sibling_format_folder(given: str, expected: str) -> None:
    assert dataset_format_path(Path(given), "parquet", inside_other_folders=True) == Path(expected)


def test_a_cloud_folder_that_is_not_a_dataset_folder_keeps_its_formats_inside(tmp_path: Path) -> None:
    cloudpathlib = pytest.importorskip("cloudpathlib")
    remote = cloudpathlib.S3Client(no_sign_request=True).CloudPath("s3://bucket/data")
    staging = CloudStagingPath(tmp_path / "data", "s3://bucket/data")

    formatted = dataset_format_path(staging, "parquet", inside_other_folders=True)

    assert str(dataset_format_path(remote, "parquet", inside_other_folders=True)) == "s3://bucket/data/__format_parquet"
    assert Path(formatted) == tmp_path / "data" / "__format_parquet"
    assert formatted.cloud_target == staging.cloud_target
