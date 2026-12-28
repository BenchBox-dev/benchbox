from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.reference_counts import NATIVE_SOURCE_REFERENCES
from benchbox.core.tpcdi.sources import staging
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
    pytest.mark.tpcdi,
]

REFERENCE_ENV = "BENCHBOX_TPCDI_DIGEN_REFERENCE_DIR"
REFERENCE_SUMMARY = "tpcdi_digen_sha256.json"
REFERENCE_RUN_DIRECTORY = "sf{scale}-w10"
DIGEST_ORACLE = Path(__file__).with_name("tpcdi_digen_file_sha256.json")
ORACLE_SCALES = sorted(int(scale) for scale in json.loads(DIGEST_ORACLE.read_text(encoding="utf-8"))["scale_factors"])
HOST_REFERENCE_SCALES = sorted(scale for scale in NATIVE_SOURCE_REFERENCES if scale <= 10)
SCALES = (3, 5, 10)
NATIVE_ONLY_REPORT_PREFIXES = ("Generator:",)
DIGEN_ONLY_REPORT_PREFIXES = ("PDGF Version:",)


def reference_root() -> Path:
    value = os.environ.get(REFERENCE_ENV)
    if not value:
        pytest.skip(f"{REFERENCE_ENV} names no DIGen reference run")
    return Path(value)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def comparable_report(text: str, dropped: tuple[str, ...]) -> list[str]:
    return [line for line in staging.normalise_report(text).splitlines() if not line.startswith(dropped)]


@pytest.fixture
def java_free_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "no-java-on-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("BENCHBOX_JAVA_HOME", raising=False)


@pytest.mark.parametrize("scale", HOST_REFERENCE_SCALES)
def test_native_generation_matches_the_recorded_source_reference(
    scale: int, tmp_path: Path, java_free_environment: None
) -> None:
    reference = NATIVE_SOURCE_REFERENCES[scale]
    result = TPCDIBenchmark(scale_factor=scale, output_dir=tmp_path / "bench").generate_source_data()

    assert result.provider == "benchbox-datagen"
    assert result.row_counts == {
        "historical": reference["row_counts"]["rh"],
        "incremental_1": reference["row_counts"]["ri1"],
        "incremental_2": reference["row_counts"]["ri2"],
    }
    report = (result.output_dir / staging.REPORT_NAME).read_text(encoding="utf-8")
    assert hashlib.sha256(staging.normalise_report(report).encode("utf-8")).hexdigest() == reference["report_sha256"]


@pytest.mark.parametrize("scale", ORACLE_SCALES)
def test_released_native_staging_matches_the_recorded_files(
    scale: int, tmp_path: Path, java_free_environment: None
) -> None:
    result = TPCDIBenchmark(scale_factor=scale, output_dir=tmp_path / "bench").generate_source_data()

    oracle = json.loads(DIGEST_ORACLE.read_text(encoding="utf-8"))["scale_factors"][str(scale)]
    files = {
        path.relative_to(result.output_dir).as_posix(): path
        for path in result.output_dir.rglob("*")
        if path.is_file() and path.name not in {staging.REPORT_NAME, MANIFEST_FILENAME}
    }
    assert files.keys() == oracle.keys()
    assert [name for name, path in files.items() if sha256(path) != oracle[name]] == []


@pytest.mark.parametrize("scale", SCALES)
def test_native_staging_equals_the_digen_staging_file_for_file(
    scale: int, tmp_path: Path, java_free_environment: None
) -> None:
    root = reference_root()
    reference = json.loads((root / REFERENCE_SUMMARY).read_text(encoding="utf-8"))["scale_factors"][str(scale)]

    result = TPCDIBenchmark(scale_factor=scale, output_dir=tmp_path / "bench").generate_source_data()

    assert result.provider == "benchbox-datagen"
    output = result.output_dir
    native = {
        path.relative_to(output).as_posix(): path
        for path in output.rglob("*")
        if path.is_file() and path.name != MANIFEST_FILENAME
    }
    assert native.keys() == reference.keys()

    differing = [
        name
        for name, path in sorted(native.items())
        if name != staging.REPORT_NAME and sha256(path) != reference[name]["sha256"]
    ]
    assert differing == []
    reference_report = (root / REFERENCE_RUN_DIRECTORY.format(scale=scale) / staging.REPORT_NAME).read_text(
        encoding="utf-8"
    )
    native_report = native[staging.REPORT_NAME].read_text(encoding="utf-8")
    assert result.row_counts == staging.parse_report(reference_report).row_counts
    assert comparable_report(native_report, NATIVE_ONLY_REPORT_PREFIXES + DIGEN_ONLY_REPORT_PREFIXES) == (
        comparable_report(reference_report, NATIVE_ONLY_REPORT_PREFIXES + DIGEN_ONLY_REPORT_PREFIXES)
    )
    staging.verify_staging(output)
