from pathlib import Path

import pytest

from benchbox.utils.stale_artifact_pruning import TableArtifactPattern, prune_stale_table_artifacts

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_prune_stale_table_artifacts_escapes_glob_meta_in_table_name(tmp_path: Path) -> None:
    literal_table = "foo[bar]"
    target = tmp_path
    literal_file = target / f"{literal_table}_1_2.dat"
    literal_file.write_text("x", encoding="utf-8")
    neighbor_file = target / "foob_1_2.dat"
    neighbor_file.write_text("x", encoding="utf-8")

    removed = prune_stale_table_artifacts(
        target_dir=target,
        table_names=[literal_table],
        pattern=TableArtifactPattern(
            single_suffix=".dat",
            raw_shard_glob_template="{table}_*.dat",
            compressed_shard_glob_template="{table}_*.dat{ext}",
            shard_regex_template=r"^{table}_\d+_\d+\.dat(?:\.[a-z0-9]+)?$",
        ),
        compression_extensions=[".zst"],
        use_compression=True,
        expect_sharded=True,
    )

    assert literal_file in removed
    assert neighbor_file.exists()


FOUR_WORKERS = [f"orders_{index}_4.dat" for index in range(1, 5)]
TWO_WORKERS = [f"orders_{index}_2.dat" for index in range(1, 3)]
ONE_WORKER = ["orders.dat"]


@pytest.mark.parametrize(
    ("earlier", "names"), [(FOUR_WORKERS, TWO_WORKERS), (FOUR_WORKERS, ONE_WORKER), (ONE_WORKER, TWO_WORKERS)]
)
def test_uncompressed_regeneration_removes_files_of_another_worker_count(
    tmp_path: Path, earlier: list[str], names: list[str]
) -> None:
    for name in earlier:
        (tmp_path / name).write_text("old", encoding="utf-8")

    prune_stale_table_artifacts(
        target_dir=tmp_path,
        table_names=["orders"],
        pattern=TableArtifactPattern(
            single_suffix=".dat",
            raw_shard_glob_template="{table}_*.dat",
            compressed_shard_glob_template="{table}_*.dat{ext}",
            shard_regex_template=r"^{table}_\d+_\d+\.dat(?:\.[a-z0-9]+)?$",
        ),
        compression_extensions=[".zst"],
        use_compression=False,
        expect_sharded=len(names) > 1,
    )
    for name in names:
        (tmp_path / name).write_text("new", encoding="utf-8")

    assert sorted(path.name for path in tmp_path.iterdir()) == names
