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
from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.tpch_skew.skew_config import AttributeSkewConfig, SkewConfiguration
from benchbox.utils.compression import CompressionManager
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from tests.native_parity_inventory import file_stamps, generation_paths

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.data_generation]

DATAGEN_RELEASE = "0.4.2"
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
    paths = generation_paths(directory, manifest, fmt)
    for table, digest in GOLDENS[scale][fmt].items():
        path = paths[table]
        assert path.name == f"{table}.{fmt}"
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
    assert benchmark.generate_data() == paths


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


def _delimited_paths(directory: Path) -> dict[str, Path]:
    manifest = json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    paths = generation_paths(directory, manifest, "tbl")
    assert set(paths) == set(TABLES)
    return paths


def _delimited_digest(paths: dict[str, Path]) -> str:
    digest = hashlib.sha256()
    for table in TABLES:
        digest.update(paths[table].read_bytes())
    return digest.hexdigest()


@pytest.mark.parametrize("preset", ("none", "light", "moderate", "heavy", "extreme", "realistic"))
def test_api_native_preset_matches_library_preset(preset: str, tmp_path: Path) -> None:
    benchmark = TPCHSkew(
        scale_factor=0.01, output_dir=tmp_path / "benchbox", skew_preset=preset, datagen_backend="native"
    )
    benchmark.generate_data()
    manifest = json.loads((tmp_path / "benchbox" / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["native_options"] == benchmark.skew_config.native_options()
    assert benchmark.manifest_matches_datagen_identity(manifest)
    benchbox_datagen.write_tables("tpch_skew", 0.01, tmp_path / "library", format="tbl", options={"preset": preset})
    library = {path.stem: path.read_bytes() for path in (tmp_path / "library").iterdir()}
    for table, path in _delimited_paths(tmp_path / "benchbox").items():
        assert path.read_bytes() == library[table], table


def test_api_native_presets_produce_distinct_data(tmp_path: Path) -> None:
    digests = set()
    for preset in ("none", "light", "moderate", "heavy", "extreme", "realistic"):
        TPCHSkew(
            scale_factor=0.01, output_dir=tmp_path / preset, skew_preset=preset, datagen_backend="native"
        ).generate_data()
        digests.add(_delimited_digest(_delimited_paths(tmp_path / preset)))
    assert len(digests) == 6


def _custom_config(seed: int) -> SkewConfiguration:
    return SkewConfiguration(
        skew_factor=0.75,
        distribution_type="normal",
        attribute_skew=AttributeSkewConfig(customer_nation_skew=0.8, shipmode_skew=0.6),
        seed=seed,
    )


def test_api_native_custom_config_and_seed(tmp_path: Path) -> None:
    config = _custom_config(7)
    benchmark = TPCHSkew(
        scale_factor=0.01, output_dir=tmp_path / "custom", skew_config=config, datagen_backend="native"
    )
    benchmark.generate_data()
    manifest = json.loads((tmp_path / "custom" / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["skew_configuration"] == config.datagen_identity()
    assert manifest["native_options"]["distribution_type"] == "normal"
    assert manifest["native_options"]["customer_nation_skew"] == 0.8
    assert manifest["native_seed"] == 7
    assert benchmark.manifest_matches_datagen_identity(manifest)
    TPCHSkew(
        scale_factor=0.01, output_dir=tmp_path / "reseeded", skew_config=_custom_config(8), datagen_backend="native"
    ).generate_data()
    assert _delimited_digest(_delimited_paths(tmp_path / "custom")) != _delimited_digest(
        _delimited_paths(tmp_path / "reseeded")
    )


def test_api_native_changed_config_regenerates_cached_data(tmp_path: Path) -> None:
    TPCHSkew(scale_factor=0.01, output_dir=tmp_path, skew_preset="light", datagen_backend="native").generate_data()
    light_paths = _delimited_paths(tmp_path)
    light = _delimited_digest(light_paths)
    stamps = file_stamps(light_paths.values())
    TPCHSkew(scale_factor=0.01, output_dir=tmp_path, skew_preset="heavy", datagen_backend="native").generate_data()
    heavy_paths = _delimited_paths(tmp_path)
    assert set(heavy_paths.values()).isdisjoint(light_paths.values())
    assert _delimited_digest(heavy_paths) != light
    assert _delimited_digest(light_paths) == light
    assert file_stamps(light_paths.values()) == stamps


@pytest.mark.parametrize(("codec", "extension"), [("gzip", ".gz"), ("zstd", ".zst")])
def test_api_native_compression_decodes_to_the_plain_data_and_changes_the_cache_identity(
    codec: str, extension: str, tmp_path: Path
) -> None:
    plain = TPCHSkew(scale_factor=0.01, output_dir=tmp_path / "plain")
    plain.generate_data()
    benchmark = TPCHSkew(
        scale_factor=0.01,
        output_dir=tmp_path / "compressed",
        compress_data=True,
        compression_type=codec,
        compression_level=2,
    )
    paths = benchmark.generate_data()
    manifest = json.loads((tmp_path / "compressed" / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert manifest["compression"] == {"enabled": True, "type": codec, "level": 2}
    assert sorted(Path(path).name for path in paths) == sorted(f"{table}.tbl{extension}" for table in TABLES)
    compressor = CompressionManager().get_compressor(codec)
    plain_paths = _delimited_paths(tmp_path / "plain")
    compressed_paths = _delimited_paths(tmp_path / "compressed")
    for table in TABLES:
        with compressor.open_for_read(compressed_paths[table], "rb") as stream:
            assert stream.read() == plain_paths[table].read_bytes()
    stamps = file_stamps(compressed_paths.values())
    assert set(benchmark.generate_data()) == set(compressed_paths.values())
    assert file_stamps(compressed_paths.values()) == stamps
    other_codec = "zstd" if codec == "gzip" else "gzip"
    other = TPCHSkew(
        scale_factor=0.01, output_dir=tmp_path / "compressed", compress_data=True, compression_type=other_codec
    )
    assert set(other.generate_data()).isdisjoint(compressed_paths.values())
    assert file_stamps(compressed_paths.values()) == stamps
    assert (
        TPCHSkew(scale_factor=0.01, output_dir=tmp_path / "compressed")._impl.data_generator._reusable_dataset() is None
    )


def test_native_cache_rejects_a_damaged_committed_file_even_with_a_flat_copy(tmp_path: Path) -> None:
    benchmark = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, datagen_backend="native")
    benchmark.generate_data()
    first = _delimited_paths(tmp_path)
    nation = first["nation"]
    (tmp_path / nation.name).write_bytes(nation.read_bytes())
    nation.write_bytes(b"")

    new_paths = benchmark.generate_data()
    committed = _delimited_paths(tmp_path)
    assert set(new_paths) == set(committed.values())
    assert set(new_paths).isdisjoint(first.values())
    assert committed["nation"].read_bytes() == (tmp_path / nation.name).read_bytes()


def test_native_cache_reuses_mixed_organized_inventory_and_rejects_changed_parquet(tmp_path: Path) -> None:
    benchmark = TPCHSkew(
        scale_factor=0.01,
        output_dir=tmp_path,
        datagen_backend="native",
        data_organization=DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey", SortOrder.DESC)]}),
    )
    first = benchmark.generate_data()
    assert {Path(path).suffix for path in first} == {".parquet", ".tbl"}
    assert benchmark.generate_data() == first

    (parquet,) = (Path(path) for path in first if Path(path).suffix == ".parquet")
    original = parquet.read_bytes()
    parquet.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    repaired = benchmark.generate_data()
    assert set(repaired).isdisjoint(first)
    (selected,) = (Path(path) for path in repaired if Path(path).suffix == ".parquet")
    assert pq.read_table(selected).column("r_regionkey").to_pylist() == [4, 3, 2, 1, 0]


def test_api_native_parquet_conversion_keeps_skew_options(tmp_path: Path) -> None:
    benchmark = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, skew_preset="heavy", datagen_backend="native")
    benchmark.generate_data()
    FormatConversionOrchestrator().convert_benchmark_tables(
        tmp_path / MANIFEST_FILENAME, tmp_path, "parquet", benchmark.get_schema()
    )
    benchbox_datagen.write_tables(
        "tpch_skew", 0.01, tmp_path / "library", format="parquet", compression="none", options={"preset": "heavy"}
    )
    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    paths = generation_paths(tmp_path, manifest, "parquet")
    for table in TABLES:
        assert pq.read_table(paths[table]).equals(pq.read_table(tmp_path / "library" / f"{table}.parquet"))


def test_api_legacy_generates_custom_skew(tmp_path: Path) -> None:
    config = SkewConfiguration(skew_factor=0.75, distribution_type="normal", seed=7)
    benchmark = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, skew_config=config, datagen_backend="legacy")
    paths = benchmark.generate_data()
    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest.get("generator_backend", "legacy") == "legacy"
    assert manifest["skew_configuration"] == config.datagen_identity()
    assert set(paths) == set(generation_paths(tmp_path, manifest, "tbl").values())
    stamps = file_stamps(paths)
    assert benchmark.generate_data() == paths

    changed = TPCHSkew(scale_factor=0.01, output_dir=tmp_path, skew_preset="heavy", datagen_backend="legacy")
    assert set(changed.generate_data()).isdisjoint(paths)
    assert file_stamps(paths) == stamps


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
        accepted = runner.invoke(cli, [*run_args, *backend_args], catch_exceptions=False)
        assert accepted.exit_code == 0, accepted.output
        native_recorded = json.loads(native.read_text(encoding="utf-8"))
        assert native_recorded["generator_backend"] == NATIVE_BACKEND_NAME
        assert native_recorded["skew_configuration"]["skew_factor"] == 0.8

    legacy = runner.invoke(cli, [*run_args, "--datagen-backend", "legacy"], catch_exceptions=False)
    assert legacy.exit_code == 0, legacy.output
    (legacy_manifest,) = set(data_dir.glob(f"*/{MANIFEST_FILENAME}")) - {native}
    recorded = json.loads(legacy_manifest.read_text(encoding="utf-8"))
    assert recorded.get("generator_backend", "legacy") == "legacy"
    assert recorded["skew_configuration"]["skew_factor"] == 0.8
