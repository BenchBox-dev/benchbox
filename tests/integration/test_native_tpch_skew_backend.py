from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from benchbox import TPCHSkew
from benchbox.cli.main import cli
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.tpch_skew.skew_config import SkewConfiguration
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.data_generation]

DATAGEN_RELEASE = "0.3.0"
TABLES = ("nation", "region", "part", "supplier", "partsupp", "customer", "orders", "lineitem")
ROW_COUNTS = {
    scale: dict(zip(TABLES, counts, strict=True))
    for scale, counts in {
        0.01: (25, 5, 2_000, 100, 8_000, 1_500, 15_000, 60_175),
        0.1: (25, 5, 20_000, 1_000, 80_000, 15_000, 150_000, 600_572),
        1.0: (25, 5, 200_000, 10_000, 800_000, 150_000, 1_500_000, 6_001_215),
        10.0: (25, 5, 2_000_000, 100_000, 8_000_000, 1_500_000, 15_000_000, 59_986_052),
    }.items()
}

GOLDENS = {
    0.01: {
        "tbl": {
            "nation": "7d47bc9397da331054fa92b8fb92e4c074004bad72dcbb893012093218dccf6c",
            "region": "5a7c2fe9718db00ff5e5bc82a9ebfa8abc492cc75260d3c0ffb411974f235ab0",
            "part": "97a56348fcad4889410225424c2d52ded07af1a371988b8423031bf44cbd6a4b",
            "supplier": "b199bef3350840676cfe4be096091851bc47b6a57cd8a71b3f559d42b7d9dacd",
            "partsupp": "906f58419af6ad5d62489a7e2105257654bb6d8458a7fd8fe19b76655aac50c7",
            "customer": "fa1414b8ebc358fd1660ae803c2b1b0c4ab84558131162cd8ffd8f3c685335de",
            "orders": "81986594fe808d46dd48e85783669798487693ad16253d2f2bf0dec318be7e5d",
            "lineitem": "7f5e5ad36c165246d5165f90fe7964c0b63332c40377bc1e83b9f2e29e318ddf",
        },
        "parquet": {
            "nation": "7b2320510de73577a23225c20cca37cf5196ea0a301513369b996fdcee3efc8c",
            "region": "054d8481d27c5428a1ee9c05b81e36802390b79d9b5b6789148c29f67c18ee0b",
            "part": "839dd9797d7290a9f95708d9ebc690073f6a86bef298b2325532ca6810b1fd05",
            "supplier": "5fa3b2439ec655531dfa4b30cc3a2da8017605614c99e3eaa841df349b7140fd",
            "partsupp": "831d0fdeb7e72a690b856e9bd87a4fc87b9c45ec3d4122c18723a846d368e021",
            "customer": "82315f23a8e8a9facef221a99412558842c8a3eb645c63333e82eb1407a4251d",
            "orders": "bd38bdb80ab52a63a909f18bf2be647be78ee673831c23553559fc2ccbd0b2a0",
            "lineitem": "6249c252f2bc945fe0f8f32e591efc6cb9ccdfef740d5612bce44da1bda9d70b",
        },
    },
    0.1: {
        "tbl": {
            "nation": "7d47bc9397da331054fa92b8fb92e4c074004bad72dcbb893012093218dccf6c",
            "region": "5a7c2fe9718db00ff5e5bc82a9ebfa8abc492cc75260d3c0ffb411974f235ab0",
            "part": "90ab2c422e4b4f6ab91091603c03845f3adcd0ce6ca07e394933a254627892d7",
            "supplier": "3a83adcdf515ca1b15bfa60b5808b03d7432b19e8b778572a97f3d0d86e1ae39",
            "partsupp": "0a3026c320ddbdf62ac5d0cf9ca6541bd82f0225aa3be6f9cd0f1dffe3857fc4",
            "customer": "8b3a792172b8ac4c0e9f0f4ee8b3b4908215cf3a7ed1656dc734ffaec556a03c",
            "orders": "2921025604a59143205000014295af450e9a6907ebafc0b2ded94eedcf89c8fb",
            "lineitem": "67f599a45689c1784a75ea02f6c01e87b312aa915e54fba3c40f8bd1a3505f9f",
        },
        "parquet": {
            "nation": "7b2320510de73577a23225c20cca37cf5196ea0a301513369b996fdcee3efc8c",
            "region": "054d8481d27c5428a1ee9c05b81e36802390b79d9b5b6789148c29f67c18ee0b",
            "part": "c5dff9e8b1abed361e2ea0c55fb688e91ca7910e4d0f5095904590dde208810a",
            "supplier": "e0aa1dad39bffe542964ae884c881b507072d425087f9999233b5ee044a9dd8d",
            "partsupp": "5e37061c286ac1b9c50baca56f0737985ab4be82fe7b51515415b631e9143fca",
            "customer": "e5f23f2eeb198d9b413b0388f43d78539d678b100b90d07f914edecdb16bc4e4",
            "orders": "e66654e0b8d72f1af3c2a56e1a4506377804e7cf85f24b8d719209d0961b71e8",
            "lineitem": "871866affb6bc5495519969aa1adf4c1d23b051081db484923c25eee7afc3c90",
        },
    },
}


def _assert_output(directory: Path, scale: float, fmt: str) -> dict:
    manifest = json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["generator_backend_version"] == DATAGEN_RELEASE
    assert manifest["benchmark_datagen_version"] == 2
    assert manifest["row_counts_source"] == "measured"
    recorded = {table: entry["formats"][fmt][0]["row_count"] for table, entry in manifest["tables"].items()}
    assert recorded == ROW_COUNTS[scale]
    for table, digest in GOLDENS[scale][fmt].items():
        path = directory / f"{table}.{fmt}"
        with path.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == digest, table
        if fmt == "parquet":
            count = pq.read_metadata(path).num_rows
        else:
            with path.open("rb") as stream:
                count = sum(1 for _ in stream)
        assert count == ROW_COUNTS[scale][table], table
    return manifest


@pytest.mark.parametrize("scale", ROW_COUNTS)
def test_released_skew_counts(scale: float) -> None:
    assert dict(benchbox_datagen.row_counts("tpch_skew", scale)) == ROW_COUNTS[scale]


@pytest.mark.parametrize("scale", GOLDENS)
def test_api_default_matches_release_goldens(scale: float, tmp_path: Path) -> None:
    benchmark = TPCHSkew(scale_factor=scale, output_dir=tmp_path)
    paths = benchmark.generate_data()
    assert {Path(path).name for path in paths} == {f"{table}.tbl" for table in ROW_COUNTS[scale]}
    tbl_manifest = _assert_output(tmp_path, scale, "tbl")
    assert benchmark.manifest_matches_datagen_identity(tbl_manifest)

    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", benchmark.get_schema()
    )
    parquet_manifest = _assert_output(tmp_path, scale, "parquet")
    assert benchmark.manifest_matches_datagen_identity(parquet_manifest)


def test_api_does_not_reuse_incompatible_backend_data(tmp_path: Path) -> None:
    legacy = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, datagen_backend="legacy")
    native = TPCHSkew(scale_factor=0.01, output_dir=tmp_path)
    legacy.generate_data()
    legacy_manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    native.generate_data()
    native_manifest = _assert_output(tmp_path, 0.01, "tbl")
    assert native_manifest["data_generation_identity_hash"] != legacy_manifest["data_generation_identity_hash"]
    legacy.generate_data()
    rebuilt = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert rebuilt["data_generation_identity_hash"] == legacy_manifest["data_generation_identity_hash"]


@pytest.mark.parametrize(
    "options",
    [{"skew_preset": preset} for preset in ("none", "light", "heavy", "extreme", "realistic")]
    + [{"skew_config": SkewConfiguration()}],
)
def test_api_rejects_legacy_only_options_on_native(options: dict, tmp_path: Path) -> None:
    with pytest.raises(DatagenBackendError, match="only the unmodified moderate preset.*--datagen-backend legacy"):
        TPCHSkew(scale_factor=0.01, output_dir=tmp_path, datagen_backend="native", **options)
    benchmark = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, **options)
    with pytest.raises(DatagenBackendError, match="only the unmodified moderate preset"):
        benchmark.generate_data()


def test_api_legacy_generates_custom_skew(tmp_path: Path) -> None:
    config = SkewConfiguration(skew_factor=0.75, distribution_type="normal", seed=7)
    benchmark = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, skew_config=config, datagen_backend="legacy")
    benchmark.generate_data()
    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest.get("generator_backend", "legacy") == "legacy"
    assert manifest["skew_configuration"] == config.datagen_identity()


def test_cli_default_and_legacy_use_separate_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(tmp_path))
    runner = CliRunner()
    args = ["--benchmark", "tpch_skew", "--scale", "0.01"]
    default = runner.invoke(cli, ["datagen", *args], catch_exceptions=False)
    assert default.exit_code == 0, default.output

    data_dir = tmp_path / "datagen"
    (native,) = data_dir.glob(f"*__backend_native/{MANIFEST_FILENAME}")
    _assert_output(native.parent, 0.01, "tbl")

    run_args = ["run", *args, "--phases", "generate", "--non-interactive", "--benchmark-option", "skew_preset=heavy"]
    for backend_args in ([], ["--datagen-backend", "native"]):
        rejected = runner.invoke(cli, [*run_args, *backend_args], catch_exceptions=False)
        assert rejected.exit_code != 0, rejected.output
        assert "only the unmodified moderate preset" in " ".join(rejected.output.split())
        assert "--datagen-backend legacy" in rejected.output

    legacy = runner.invoke(cli, [*run_args, "--datagen-backend", "legacy"], catch_exceptions=False)
    assert legacy.exit_code == 0, legacy.output
    (legacy_manifest,) = set(data_dir.glob(f"*/{MANIFEST_FILENAME}")) - {native}
    recorded = json.loads(legacy_manifest.read_text(encoding="utf-8"))
    assert recorded.get("generator_backend", "legacy") == "legacy"
    assert recorded["skew_configuration"]["skew_factor"] == 0.8
    _assert_output(native.parent, 0.01, "tbl")
