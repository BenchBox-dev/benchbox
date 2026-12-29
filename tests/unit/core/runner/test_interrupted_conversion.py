from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner import runner
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.format_converters import ConversionOptions, DeltaConverter, IcebergConverter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

CONVERTERS = {"delta": DeltaConverter, "iceberg": IcebergConverter}


@pytest.fixture(autouse=True)
def _converting_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.utils import native_datagen

    monkeypatch.setattr(native_datagen, "native_output_request", lambda *args, **kwargs: None)


def _config(table_format: str | None) -> BenchmarkConfig:
    wheel = pytest.importorskip("benchbox_datagen")
    pytest.importorskip("pyiceberg" if table_format == "iceberg" else "deltalake")
    return BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        options={
            "datagen_backend": "native",
            "datagen_backend_version": wheel.__version__,
            **({"table_format": table_format} if table_format else {}),
        },
    )


def _run(config: BenchmarkConfig, directory: Path):
    benchmark = get_benchmark_instance(
        config, benchmark_class=get_core_benchmark_class(config.name), output_dir=directory
    )
    runner._run_data_generation_phase(
        benchmark, config, runner.LifecyclePhases(generate=True), runner.ValidationOptions(), None, None, []
    )
    return benchmark


def _manifest(directory: Path) -> dict:
    return json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _tables(directory: Path) -> dict:
    return _manifest(directory)["tables"]


def _stop_at_third_table(monkeypatch: pytest.MonkeyPatch, table_format: str, failure: type[BaseException]) -> list[str]:
    converter = CONVERTERS[table_format]
    convert = converter.convert
    started: list[str] = []

    def stop(self, *args, **kwargs):
        result = convert(self, *args, **kwargs)
        started.append(kwargs["table_name"])
        if len(started) == 3:
            raise failure("stopped")
        return result

    monkeypatch.setattr(converter, "convert", stop)
    return started


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_the_next_run_recovers_from_a_stopped_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table_format: str, failure: type[BaseException]
) -> None:
    config = _config(table_format)
    convert = CONVERTERS[table_format].convert
    started = _stop_at_third_table(monkeypatch, table_format, failure)

    with pytest.raises(BaseException, match="stopped|Format conversion"):
        _run(config, tmp_path)

    converted = [table for table, data in _tables(tmp_path).items() if table_format in data["formats"]]
    assert sorted(converted) == sorted(started[:2])
    assert table_format not in _manifest(tmp_path)["format_preference"]
    monkeypatch.setattr(CONVERTERS[table_format], "convert", convert)

    benchmark = _run(config, tmp_path)

    assert all(table_format in data["formats"] for data in _tables(tmp_path).values())
    assert _manifest(tmp_path)["format_preference"][0] == table_format
    assert len(benchmark.tables) == 8


def test_a_conversion_stopped_before_its_last_write_is_completed_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config("delta")
    with monkeypatch.context() as patch:
        patch.setattr(
            FormatConversionOrchestrator, "_stamp_converted_dataset", Mock(side_effect=KeyboardInterrupt("stopped"))
        )
        with pytest.raises(KeyboardInterrupt):
            _run(config, tmp_path)
    assert "delta" not in _manifest(tmp_path)["format_preference"]

    _run(config, tmp_path)

    assert _manifest(tmp_path)["format_preference"][0] == "delta"


def _convert(benchmark, directory: Path, schemas: dict | None = None) -> dict:
    return FormatConversionOrchestrator().convert_benchmark_tables(
        directory / MANIFEST_FILENAME, directory, "delta", benchmark.get_schema() if schemas is None else schemas
    )


def test_a_conversion_that_converts_nothing_leaves_the_manifest_unchanged(tmp_path: Path) -> None:
    benchmark = _run(_config(None), tmp_path)
    before = _manifest(tmp_path)

    assert _convert(benchmark, tmp_path, schemas={}) == {}
    assert _manifest(tmp_path) == before


def test_repeated_iceberg_conversion_keeps_only_snapshots_another_reader_needs(tmp_path: Path) -> None:
    config = _config("iceberg")
    _run(config, tmp_path)
    original = set(tmp_path.rglob("*.parquet"))
    assert original

    reader = _run(config, tmp_path)
    live = set(tmp_path.rglob("*.parquet"))
    assert len(live) == len(original)
    assert live.isdisjoint(original)

    metadata = {path: path.read_bytes() for path in tmp_path.rglob("v1.metadata.json")}
    with pytest.raises(RuntimeError, match="Format conversion to iceberg failed") as exc:
        _run(config, tmp_path)
    assert "while in use" in str(exc.value.__cause__)
    assert metadata and all(path.read_bytes() == prior for path, prior in metadata.items())
    assert live == set(tmp_path.rglob("*.parquet"))
    reader._generation_leases.close()
    _run(config, tmp_path)
    assert len(list(tmp_path.rglob("*.parquet"))) == len(original)


def test_repeating_a_killed_conversion_lists_every_file_it_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    benchmark = _run(_config(None), tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(DeltaConverter, "_verify_inline_row_count", Mock(side_effect=KeyboardInterrupt("killed")))
        with pytest.raises(KeyboardInterrupt):
            _convert(benchmark, tmp_path)

    _convert(benchmark, tmp_path)

    for table, data in _tables(tmp_path).items():
        (entry,) = data["formats"]["delta"]
        on_disk = {
            path.relative_to(tmp_path / table).as_posix() for path in (tmp_path / table).rglob("*") if path.is_file()
        }
        assert on_disk == set(entry["metadata"]["directory_files"])


def test_exporting_a_second_format_keeps_the_first_export(tmp_path: Path) -> None:
    pytest.importorskip("pyiceberg")
    source, target = tmp_path / "source", tmp_path / "target"
    benchmark = _run(_config(None), source)
    _run(_config(None), target)

    def export(table_format: str) -> None:
        FormatConversionOrchestrator().convert_benchmark_tables(
            source / MANIFEST_FILENAME,
            source,
            table_format,
            benchmark.get_schema(),
            ConversionOptions(output_dir=target),
        )

    export("delta")
    first = {path: path.read_bytes() for path in (target / "orders").rglob("*") if path.is_file()}
    export("iceberg")

    assert first and {path: path.read_bytes() for path in first} == first


def _fail_writing(monkeypatch: pytest.MonkeyPatch, table_format: str) -> None:
    if table_format == "iceberg":
        monkeypatch.setattr(IcebergConverter, "_write_iceberg_table", Mock(side_effect=OSError("stopped")))
        return
    monkeypatch.setattr(DeltaConverter, "_verify_inline_row_count", Mock(side_effect=OSError("stopped")))


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_failed_conversion_keeps_files_it_did_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table_format: str
) -> None:
    config = _config(table_format)
    _fail_writing(monkeypatch, table_format)
    foreign = []
    for table in ("customer", "lineitem", "nation", "orders", "part", "partsupp", "region", "supplier"):
        note = tmp_path / table / "notes.txt"
        note.parent.mkdir()
        note.write_text("mine", encoding="utf-8")
        foreign.append(note)
    generate = runner._ensure_data_generated

    def generate_then_add_foreign_files(benchmark, *args, **kwargs):
        for note in foreign:
            note.unlink()
            note.parent.rmdir()
        outcome = generate(benchmark, *args, **kwargs)
        for note in foreign:
            note.parent.mkdir()
            note.write_text("mine", encoding="utf-8")
        return outcome

    monkeypatch.setattr(runner, "_ensure_data_generated", generate_then_add_foreign_files)

    with pytest.raises(RuntimeError, match="Format conversion"):
        _run(config, tmp_path)

    left = sorted(path.relative_to(tmp_path).as_posix() for note in foreign for path in note.parent.rglob("*"))
    assert left == sorted(note.relative_to(tmp_path).as_posix() for note in foreign)
