from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import duckdb
import pytest
import yaml

from tests.integration._cli_e2e_utils import run_cli_command

pytestmark = [pytest.mark.integration, pytest.mark.medium]


def _tuning_file(tmp_path: Path, name: str, platform_optimizations: str = "") -> str:
    path = tmp_path / f"{name}.yaml"
    path.write_text(
        f"primary_keys: {{enabled: false}}\nforeign_keys: {{enabled: false}}\n{platform_optimizations}",
        encoding="utf-8",
    )
    return str(path)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    extensions = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    if not home.exists():
        (home / ".duckdb").mkdir(parents=True)
        if extensions:
            (home / ".duckdb" / "extensions").symlink_to(extensions, target_is_directory=True)
    return home


def _run(
    tmp_path: Path,
    benchmark: str,
    tuning: str,
    platform: str = "duckdb",
    *,
    options: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
):
    output = tmp_path / "out"
    earlier = set(output.rglob("*.json"))
    completed = run_cli_command(
        [
            "run",
            "--platform",
            platform,
            *(part for option in options for part in ("--platform-option", option)),
            "--mode",
            "sql",
            "--benchmark",
            benchmark,
            "--scale",
            "0.01",
            "--phases",
            "generate,load,power",
            "--tuning",
            tuning,
            "--non-interactive",
        ],
        home=_home(tmp_path),
        env={**(env or {}), "BENCHBOX_OUTPUT_DIR": str(output), "BENCHBOX_RESULTS_DIR": str(output / "results")},
        timeout=300,
    )
    written = [
        path
        for path in (output / "results").glob("*.json")
        if path not in earlier and not path.name.endswith((".plans.json", ".tuning.json"))
    ]
    return completed, [json.loads(path.read_text(encoding="utf-8")) for path in written]


def _only_database(tmp_path: Path) -> Path:
    databases = list((tmp_path / "out" / "databases").rglob("*.duckdb"))
    assert len(databases) == 1, databases
    return databases[0]


def test_changing_only_ef_search_keeps_the_loaded_database(tmp_path):
    first, _ = _run(
        tmp_path,
        "vector_search",
        _tuning_file(tmp_path, "ef128", "platform_optimizations: {hnsw_settings: {ef_search: 128}}\n"),
    )
    assert first.returncode == 0, first.stdout + first.stderr
    database = _only_database(tmp_path)
    inode = database.stat().st_ino

    second, results = _run(
        tmp_path,
        "vector_search",
        _tuning_file(tmp_path, "ef512", "platform_optimizations: {hnsw_settings: {ef_search: 512}}\n"),
    )

    assert second.returncode == 0, second.stdout + second.stderr
    assert _only_database(tmp_path) == database
    assert database.stat().st_ino == inode
    [result] = results
    assert result["phases"]["data_loading"]["database_reused"] is True
    assert result["platform"]["tuning"]["requested"]["platform_optimizations"]["hnsw_settings"] == {"ef_search": 512}
    if "vector_search" not in result["benchmark"]:
        pytest.skip("Q5 needs the DuckDB vss extension")
    assert result["benchmark"]["query_revisions"]["Q5"] == "duckdb-hnsw-ef_search-512"
    tuning = result["platform"]["tuning"]
    assert tuning["validation_status"] == "applied_unverified"
    receipt = tuning["applied"]["receipt"]
    assert not receipt["corroborated"]
    assert "reused database" in receipt["error"]
    [entry] = [row for row in receipt["entries"] if row["verdict"] == "corroborated"]
    assert entry["evidence"] == {"ef_search": 512}


def test_hnsw_settings_on_another_benchmark_are_refused_before_the_database_is_opened(tmp_path):
    first, _ = _run(tmp_path, "tpch", _tuning_file(tmp_path, "plain"))
    assert first.returncode == 0, first.stdout + first.stderr
    assert "Connecting to DuckDB" in first.stdout
    database = _only_database(tmp_path)
    before = (database.stat().st_ino, hashlib.sha256(database.read_bytes()).hexdigest())

    refused, results = _run(
        tmp_path,
        "tpch",
        _tuning_file(tmp_path, "hnsw", "platform_optimizations: {hnsw_settings: {ef_search: 128}}\n"),
    )

    assert refused.returncode != 0
    assert "Connecting to DuckDB" not in refused.stdout
    assert "apply only to Vector Search Q5" in " ".join((refused.stdout + refused.stderr).split())
    assert results == []
    assert _only_database(tmp_path) == database
    assert (database.stat().st_ino, hashlib.sha256(database.read_bytes()).hexdigest()) == before
    with duckdb.connect(str(database), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM lineitem").fetchone()[0] > 0


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "{clickhouse_query_settings: {tpch: {'6': {max_threads: 2}}}}",
            "{clickhouse_query_settings: {tpch: {'6': {max_threads: 4}}}}",
        ),
        (
            "{clickhouse_settings: {max_threads: 2, max_insert_threads: 1}}",
            "{clickhouse_settings: {max_threads: 4, max_insert_threads: 2}}",
        ),
    ],
)
def test_changing_only_clickhouse_settings_keeps_the_loaded_database(tmp_path, before, after):
    pytest.importorskip("chdb")
    first, _ = _run(
        tmp_path,
        "tpch",
        _tuning_file(tmp_path, "before", f"platform_optimizations: {before}\n"),
        platform="clickhouse-local",
    )
    assert first.returncode == 0, first.stdout + first.stderr

    second, results = _run(
        tmp_path,
        "tpch",
        _tuning_file(tmp_path, "after", f"platform_optimizations: {after}\n"),
        platform="clickhouse-local",
    )

    assert second.returncode == 0, second.stdout + second.stderr
    [result] = results
    assert result["phases"]["data_loading"]["database_reused"] is True
    requested = result["platform"]["tuning"]["requested"]["platform_optimizations"]
    expected = yaml.safe_load(after)
    assert {key: requested[key] for key in expected} == expected
