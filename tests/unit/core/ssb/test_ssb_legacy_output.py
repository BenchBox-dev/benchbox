from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from benchbox.core.ssb.generator import SSBDataGenerator

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

LEGACY_TABLE_SHA256 = {
    0.01: {
        "date": "1dfcc97852329a851c457410d9079d2d1c07fe32d7f964a2eb3afb1f7d1895ab",
        "customer": "1626d88f048159425152b4a31a8ea423fc66650613a234d9fca4688d95be3044",
        "supplier": "174a2d6df872e91aa6c4c1cabc91e3f2fcade26d83fc3f268821e4d14ecbfa59",
        "part": "1941eb17fd86850f7d8003a655c9395d52d9c1fac2f7c68a8a3730b75fcd732e",
        "lineorder": "a25ae1ee4fede44cc0a0c1345342b62b11f1ca623241b383cd1976911d694416",
    },
    0.1: {
        "date": "1dfcc97852329a851c457410d9079d2d1c07fe32d7f964a2eb3afb1f7d1895ab",
        "customer": "51cd89f081de85cc4c931da40b9efb196b6ef8471e9754e842b4c0eec442ddb2",
        "supplier": "e7383710589d7ce6e70f6e2ec2e51db6650d4dfa1e6c06ce26b954b7d4d962d6",
        "part": "e3d2832424d4489e88ff135f272485cb4ac690459cc71a61c8bf93632ae3ac08",
        "lineorder": "9f324a9c750c328b1db8d0f265b280228f9c43c3e17cab70204ad61613faa174",
    },
}


@pytest.mark.parametrize("scale_factor", sorted(LEGACY_TABLE_SHA256))
def test_legacy_ssb_output_is_unchanged(tmp_path: Path, scale_factor: float) -> None:
    generator = SSBDataGenerator(scale_factor=scale_factor, output_dir=tmp_path, quiet=True)
    paths = generator.generate_data()
    digests = {table: hashlib.sha256(Path(path).read_bytes()).hexdigest() for table, path in paths.items()}
    assert digests == LEGACY_TABLE_SHA256[scale_factor]


def test_legacy_manifest_records_no_backend_and_no_benchmark_version(tmp_path: Path) -> None:
    import json

    SSBDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True).generate_data()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["generator_version"] == "v1"
    assert "generator_backend" not in manifest
    assert "benchmark_datagen_version" not in manifest
