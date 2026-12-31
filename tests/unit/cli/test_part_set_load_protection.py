from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox import TPCDS, TPCH
from benchbox.cli.app import cli
from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.native_parts import (
    PartSetError,
    generate_part_slice,
    parse_part_spec,
    part_stamp_paths,
    verify_part_set,
)
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig, SystemProfile
from benchbox.utils.datagen_manifest import get_table_files

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]

PARTS = 4
BENCHMARKS = {"tpch": TPCH, "tpcds": TPCDS}
Snapshot = dict[str, tuple[int, int]]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("BENCHBOX_RESULTS_DIR", str(tmp_path / "results"))


@pytest.fixture(scope="module")
def verified_sets(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("verified_part_sets")
    sets = {}
    for name in BENCHMARKS:
        directory = root / name / f"{name}_sf001"
        for part in range(1, PARTS + 1):
            generate_part_slice(name, 0.01, directory, parse_part_spec(f"{part}/{PARTS}"))
        verify_part_set(directory)
        sets[name] = directory
    return sets


@pytest.fixture
def part_set(verified_sets: dict[str, Path], tmp_path: Path) -> Callable[[str], Path]:
    def copy(suite: str) -> Path:
        target = tmp_path / "data" / suite / f"{suite}_sf001"
        shutil.copytree(verified_sets[suite], target)
        return target

    return copy


def _snapshot(directory: Path) -> Snapshot:
    return {
        path.name: (path.stat().st_mtime_ns, path.stat().st_size)
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def _run(directory: Path, suite: str, *extra: str) -> Result:
    return CliRunner().invoke(
        cli,
        [
            "run",
            "--platform",
            "duckdb",
            "--benchmark",
            suite,
            "--scale",
            "0.01",
            "--phases",
            "generate,load",
            "--output",
            str(directory.parent),
            "--non-interactive",
            "--no-progress",
            *extra,
        ],
    )


def _flat(result: Result) -> str:
    return re.sub(r"\s+", " ", result.output)


def _manifest(directory: Path) -> dict:
    return json.loads((directory / "_datagen_manifest.json").read_text(encoding="utf-8"))


def _manifest_rows(directory: Path) -> dict[str, int]:
    manifest = _manifest(directory)
    return {
        table: sum(entry["row_count"] for entry in get_table_files(manifest, table)) for table in manifest["tables"]
    }


@pytest.mark.parametrize(
    "suite",
    [
        "ssb",
        "tpch_skew",
        "h2odb",
        "vector_search",
        "coffeeshop",
        "clickbench",
        "joinorder_synthetic",
        "amplab",
        "tsbs_devops",
        "flightdata",
    ],
)
def test_native_parts_match_local_files_and_load(tmp_path: Path, suite: str) -> None:
    from benchbox.utils.datagen_manifest import file_sha256
    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_tables

    directory = tmp_path / "data" / f"{suite}_sf001"
    local = tmp_path / "local"
    for part in (2, 1):
        generate_part_slice(suite, 0.01, directory, parse_part_spec(f"{part}/2"))
    verify_part_set(directory)
    manifest = _manifest(directory)
    write_native_tables(NativeLibraryRequest(suite, 0.01, options=manifest.get("native_options")), local, parts=2)
    expected = {p.name: (p.stat().st_size, file_sha256(p)) for p in local.iterdir() if p.is_file()}
    actual = {p.name: (p.stat().st_size, file_sha256(p)) for p in directory.iterdir() if not p.name.startswith("_")}
    assert actual == expected
    before = _snapshot(directory)
    rows = _manifest_rows(directory)
    assert _load_and_query(directory, suite, rows) == _load_and_query(
        tmp_path / "ordinary" / directory.name, suite, rows
    )
    assert _snapshot(directory) == before


def test_local_empty_ranges_must_be_present_and_recorded_as_empty(tmp_path: Path) -> None:
    import duckdb

    from benchbox.core.exceptions import ConfigurationError
    from benchbox.platforms.base.dataset_upload import require_source_files

    suite = "joinorder_synthetic"
    directory = tmp_path / "data" / f"{suite}_sf001"
    result = _run(directory, suite, "--file-layout", "parts=8", "--compression", "none")
    assert result.exit_code == 0, result.output
    (database,) = (directory / "databases").rglob("*.duckdb")
    with duckdb.connect(str(database), read_only=True) as db:
        assert db.execute("SELECT count(*), count(DISTINCT id) FROM company_type").fetchone() == (4, 4)
    files = get_table_files(_manifest(directory), "company_type")
    empty = next(directory / entry["path"] for entry in files if entry["size_bytes"] == 0)
    nonempty = next(directory / entry["path"] for entry in files if entry["row_count"])
    require_source_files("company_type", [empty, nonempty])
    nonempty.write_bytes(b"")
    with pytest.raises(ConfigurationError, match=nonempty.name):
        require_source_files("company_type", [empty, nonempty])
    empty.unlink()
    with pytest.raises(ConfigurationError, match=empty.name):
        require_source_files("company_type", [empty])


@pytest.mark.parametrize("mode", ["native", "external"])
def test_verified_empty_ranges_load_but_must_still_exist(tmp_path: Path, mode: str) -> None:
    import duckdb

    suite = "joinorder_synthetic"
    directory = tmp_path / "data" / f"{suite}_sf001"
    generate_part_slice(suite, 0.01, directory, parse_part_spec("1-8/8"))
    verify_part_set(directory)
    entries = get_table_files(_manifest(directory), "company_type")
    empty = next(directory / entry["path"] for entry in entries if entry["row_count"] == 0)
    assert empty.stat().st_size == 0

    options = ["--table-mode", mode, *(["--table-format", "text"] if mode == "external" else [])]
    result = _run(directory, suite, *options)
    assert result.exit_code == 0, result.output
    (database,) = (directory / "databases").rglob("*.duckdb")
    with duckdb.connect(str(database), read_only=True) as db:
        assert db.execute("SELECT count(*), count(DISTINCT id) FROM company_type").fetchone() == (4, 4)

    empty.unlink()
    result = _run(directory, suite, *options)
    assert result.exit_code != 0
    assert empty.name in _flat(result)


@pytest.mark.parametrize(
    ("suite", "choices"),
    [
        ("flightdata", ["--compression", "zstd"]),
        ("joinorder_synthetic", ["--compression", "zstd:9"]),
        ("tpch_skew", ["--benchmark-option", "skew_preset=heavy"]),
        ("vector_search", ["--benchmark-option", "dimensions=256"]),
        (
            "tsbs_devops",
            [
                *("--seed", "23", "--compression", "zstd"),
                *("--benchmark-option", "num_hosts=3", "--benchmark-option", "duration-days=1"),
                *("--benchmark-option", "interval_seconds=600", "--benchmark-option", "start_time=2025-03-01"),
            ],
        ),
    ],
)
def test_split_run_matches_an_ordinary_run_with_the_same_choices(
    tmp_path: Path, suite: str, choices: list[str]
) -> None:
    from benchbox.utils.datagen_manifest import file_sha256

    directory = tmp_path / "data" / f"{suite}_sf001"
    ordinary = tmp_path / "ordinary" / directory.name
    for part in (2, 1):
        command = ["run", "--benchmark", suite, "--scale", "0.01", "--phases", "generate", *choices]
        written = CliRunner().invoke(cli, [*command, "--datagen-part", f"{part}/2", "--output", str(directory)])
        assert written.exit_code == 0, written.output
    verify_part_set(directory)
    rows, before = _manifest_rows(directory), _snapshot(directory)

    loaded = _load_and_query(directory, suite, rows, *choices)

    assert loaded == _load_and_query(ordinary, suite, rows, *choices, "--file-layout", "parts=2")
    assert _snapshot(directory) == before
    split, whole = (
        {path.name: file_sha256(path) for path in root.iterdir() if path.is_file() and not path.name.startswith("_")}
        for root in (directory, ordinary)
    )
    assert split == whole


def _load_and_query(directory: Path, suite: str, rows: dict[str, int], *extra: str) -> dict[str, tuple]:
    import duckdb

    result = _run(directory, suite, *extra)
    assert result.exit_code == 0, result.output
    (database,) = (directory / "databases").rglob("*.duckdb")
    with duckdb.connect(str(database), read_only=True) as db:
        values = {}
        for table, count in rows.items():
            assert f"Loaded {count:,} rows into {table}" in _flat(result)
            values[table] = db.execute(f'SELECT count(*), bit_xor(hash(t)) FROM "{table}" t').fetchone()
        return values


@pytest.mark.parametrize(
    ("suite", "choices", "extra"),
    [
        ("flightdata", {}, ["--seed", "23"]),
        ("tsbs_devops", {}, ["--seed", "23"]),
        ("vector_search", {}, ["--benchmark-option", "dimensions=256"]),
        ("tpch_skew", {}, ["--benchmark-option", "skew_preset=heavy"]),
        ("tpch_skew", {"options": {"skew_preset": "heavy"}}, []),
        ("vector_search", {"options": {"dimensions": 256}}, []),
        ("tsbs_devops", {"options": {"num_hosts": 3}}, ["--benchmark-option", "num_hosts=4"]),
        ("amplab", {"compression": "zstd"}, []),
    ],
)
def test_incompatible_source_is_refused_without_writes(
    tmp_path: Path, suite: str, choices: dict, extra: list[str]
) -> None:
    directory = tmp_path / "data" / f"{suite}_sf001"
    generate_part_slice(suite, 0.01, directory, parse_part_spec("1-2/2"), **choices)
    verify_part_set(directory)
    before = _snapshot(directory)
    result = _run(directory, suite, *extra)
    assert result.exit_code != 0, result.output
    assert "never regenerated or modified in place" in _flat(result)
    assert _snapshot(directory) == before


def test_replace_and_restore_verified_datasets_through_cli(part_set: Callable[[str], Path]) -> None:
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256

    directory = part_set("tpch")
    candidate = directory.with_name("candidate")
    generate_part_slice("tpch", 0.01, candidate, parse_part_spec("1-2/2"))
    verify_part_set(candidate)
    for count in (2, PARTS):
        expected = _snapshot(candidate)
        result = CliRunner().invoke(
            cli,
            [
                "replace-part-set",
                str(directory),
                "--with",
                str(candidate),
                "--expect-manifest-sha256",
                file_sha256(directory / MANIFEST_FILENAME),
                "--readers-stopped",
            ],
        )
        assert result.exit_code == 0, result.output
        assert _manifest(directory)["part_set"]["parts"] == count
        loaded = _run(directory, "tpch", "--force", "upload")
        assert loaded.exit_code == 0, loaded.output
        assert "Loaded 25 rows into nation" in _flat(loaded)
        assert _snapshot(directory) == expected
        candidate = next(directory.parent.glob(f"{directory.name}.replaced-*"))


def test_ordinary_writer_cannot_replace_an_assembled_set(part_set: Callable[[str], Path]) -> None:
    from benchbox.utils.datagen_backend import DatagenBackendError
    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_tables

    directory = part_set("tpch")
    before = _snapshot(directory)
    with pytest.raises(DatagenBackendError, match="fresh directory"):
        write_native_tables(NativeLibraryRequest("tpch", 0.01), directory)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_four_part_set_loads_through_the_cli_without_touching_the_data(
    part_set: Callable[[str], Path], suite: str
) -> None:
    directory = part_set(suite)
    before = _snapshot(directory)

    result = _run(directory, suite)

    assert result.exit_code == 0, result.output
    text = _flat(result)
    rows = _manifest_rows(directory)
    assert rows
    for table, count in rows.items():
        assert f"Loaded {count:,} rows into {table}" in text
    assert _snapshot(directory) == before
    assert _manifest(directory)["part_set"]["parts"] == PARTS


@pytest.mark.parametrize("suite", list(BENCHMARKS))
@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (["--force", "datagen"], "never regenerated or modified in place"),
        (["--compression", "zstd"], "compression"),
    ],
    ids=["force", "mismatched-compression"],
)
def test_cli_refuses_to_regenerate_a_part_set_and_writes_nothing(
    part_set: Callable[[str], Path], suite: str, extra: list[str], expected: str
) -> None:
    directory = part_set(suite)
    before = _snapshot(directory)

    result = _run(directory, suite, *extra)

    assert result.exit_code != 0
    assert expected in _flat(result)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
@pytest.mark.parametrize("removed", ["one", "all"])
def test_cli_refuses_a_part_set_whose_stamps_are_missing(
    part_set: Callable[[str], Path], suite: str, removed: str
) -> None:
    directory = part_set(suite)
    stamps = part_stamp_paths(directory)
    for stamp in stamps[:1] if removed == "one" else stamps:
        stamp.unlink()
    before = _snapshot(directory)

    result = _run(directory, suite)

    assert result.exit_code != 0
    assert "benchbox datagen --verify-parts" in _flat(result)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_cli_refuses_a_part_set_with_a_changed_stamp(part_set: Callable[[str], Path], suite: str) -> None:
    directory = part_set(suite)
    stamp = part_stamp_paths(directory)[0]
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    before = _snapshot(directory)

    result = _run(directory, suite)

    assert result.exit_code != 0
    assert "benchbox datagen --verify-parts" in _flat(result)
    assert _snapshot(directory) == before


def _system_profile() -> SystemProfile:
    from datetime import datetime

    return SystemProfile(
        os_name="test_os",
        os_version="1.0",
        architecture="x86_64",
        cpu_model="Test CPU",
        cpu_cores_physical=4,
        cpu_cores_logical=8,
        memory_total_gb=16.0,
        memory_available_gb=8.0,
        python_version="3.12.0",
        disk_space_gb=100.0,
        timestamp=datetime.now(),
    )


def _populated_benchmark(directory: Path, suite: str, **options: object):
    config = BenchmarkConfig(
        name=suite, display_name=suite, scale_factor=0.01, options=dict(options), compression_type="none"
    )
    instance = get_benchmark_instance(config, _system_profile(), output_dir=directory)
    manifest = _manifest(directory)
    instance.tables = {
        table: [directory / entry["path"] for entry in get_table_files(manifest, table)] for table in manifest["tables"]
    }
    return instance, config


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_populated_tables_cannot_bypass_the_part_set_guard(part_set: Callable[[str], Path], suite: str) -> None:
    directory = part_set(suite)
    instance, config = _populated_benchmark(directory, suite)
    assert _ensure_data_generated(instance, config) == (False, True)

    stamp = part_stamp_paths(directory)[0]
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    before = _snapshot(directory)

    with pytest.raises(PartSetError, match="verify-parts"):
        _ensure_data_generated(instance, config)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_populated_tables_with_no_stamps_cannot_bypass_the_part_set_guard(
    part_set: Callable[[str], Path], suite: str
) -> None:
    directory = part_set(suite)
    instance, config = _populated_benchmark(directory, suite)
    for stamp in part_stamp_paths(directory):
        stamp.unlink()
    before = _snapshot(directory)

    with pytest.raises(PartSetError, match="verify-parts"):
        _ensure_data_generated(instance, config)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
@pytest.mark.parametrize("populated", [True, False], ids=["populated-tables", "no-tables"])
def test_force_regenerate_never_rewrites_a_part_set(
    part_set: Callable[[str], Path], suite: str, populated: bool
) -> None:
    directory = part_set(suite)
    instance, config = _populated_benchmark(directory, suite, force_regenerate=True)
    if not populated:
        instance.tables = {}
    before = _snapshot(directory)

    with pytest.raises(PartSetError, match="--force was requested"):
        _ensure_data_generated(instance, config)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_stale_manifest_is_refused_instead_of_regenerated(part_set: Callable[[str], Path], suite: str) -> None:
    directory = part_set(suite)
    instance, config = _populated_benchmark(directory, suite)
    instance.tables = {}
    manifest = _manifest(directory)
    manifest["scale_factor"] = 0.02
    (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    before = _snapshot(directory)

    with pytest.raises(PartSetError, match="no longer matches its stamps"):
        _ensure_data_generated(instance, config)
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_generator_reuses_a_verified_part_set_without_writing(part_set: Callable[[str], Path], suite: str) -> None:
    directory = part_set(suite)
    before = _snapshot(directory)

    paths = BENCHMARKS[suite](scale_factor=0.01, output_dir=directory).generate_data()

    assert paths
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
@pytest.mark.parametrize(
    ("options", "detail"),
    [
        ({"force_regenerate": True}, "Force regeneration requested"),
        ({"compress_data": True, "compression_type": "zstd"}, "compression"),
    ],
    ids=["force", "mismatched-compression"],
)
def test_generator_refuses_to_rewrite_a_part_set(
    part_set: Callable[[str], Path], suite: str, options: dict[str, object], detail: str
) -> None:
    directory = part_set(suite)
    before = _snapshot(directory)

    with pytest.raises(PartSetError, match=detail):
        BENCHMARKS[suite](scale_factor=0.01, output_dir=directory, **options).generate_data()
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suite", list(BENCHMARKS))
def test_generator_refuses_a_part_set_with_missing_stamps_before_marking_the_directory(
    part_set: Callable[[str], Path], suite: str
) -> None:
    directory = part_set(suite)
    for stamp in part_stamp_paths(directory):
        stamp.unlink()
    before = _snapshot(directory)

    with pytest.raises(PartSetError, match="verify-parts"):
        BENCHMARKS[suite](scale_factor=0.01, output_dir=directory).generate_data()
    assert _snapshot(directory) == before
