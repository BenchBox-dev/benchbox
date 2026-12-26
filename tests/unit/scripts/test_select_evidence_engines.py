from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.publication.check_tpcdi_digest_acceptance import CHECKOUT_ROOT, DATA_PATH, current_digests
from scripts.tpcdi.compare_cross_engine import compared_engines
from scripts.tpcdi.select_evidence_engines import evidence_engines

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

ADAPTER = "benchbox/platforms/dataframe/polars_df.py"
THREE_DATAFRAME = ["datafusion:dataframe", "polars:dataframe", "pyspark:dataframe"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout.strip()


def base_data() -> dict[str, Any]:
    data = json.loads((CHECKOUT_ROOT / DATA_PATH).read_text(encoding="utf-8"))
    accepted = data["tpcdi_etl"]["accepted_sql_sha256"]
    data["tpcdi_etl"]["accepted_sql_sha256"] = {key: ["old"] for key in accepted}
    return data


def with_digests(*keys: str) -> dict[str, Any]:
    data = base_data()
    current = current_digests()
    for key in keys:
        data["tpcdi_etl"]["accepted_sql_sha256"][key].append(current[key])
    return data


def selection(tmp_path: Path, head: dict[str, Any] | str, *other_files: str) -> list[str]:
    target = tmp_path / DATA_PATH
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(base_data()), encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    target.write_text(head if isinstance(head, str) else json.dumps(head), encoding="utf-8")
    for name in other_files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "change")
    return evidence_engines(tmp_path, base)


def test_dataframe_digests_run_only_their_engines(tmp_path: Path) -> None:
    assert selection(tmp_path, with_digests(*THREE_DATAFRAME)) == ["datafusion-df", "polars-df", "pyspark-df"]


def test_pandas_and_dask_digests_run_both(tmp_path: Path) -> None:
    assert selection(tmp_path, with_digests("dask:dataframe", "pandas:dataframe")) == ["dask-df", "pandas-df"]


def test_without_a_base_every_engine_runs(tmp_path: Path) -> None:
    assert evidence_engines(tmp_path, "") == compared_engines()
    assert {"datafusion", "polars-df", "trino"} <= set(compared_engines())
    assert "duckdb" not in compared_engines()


def strategy_added() -> dict[str, Any]:
    data = with_digests("polars:dataframe")
    data["tpcdi_etl"]["accepted_strategies"]["polars:dataframe"].append(["new"])
    return data


def digest_removed() -> dict[str, Any]:
    data = with_digests("polars:dataframe")
    data["tpcdi_etl"]["accepted_sql_sha256"]["pandas:dataframe"] = []
    return data


def digest_reordered() -> dict[str, Any]:
    data = with_digests("polars:dataframe")
    data["tpcdi_etl"]["accepted_sql_sha256"]["polars:dataframe"].reverse()
    return data


def key_removed() -> dict[str, Any]:
    data = with_digests("polars:dataframe")
    del data["tpcdi_etl"]["accepted_sql_sha256"]["pandas:dataframe"]
    return data


def other_engines_digest() -> dict[str, Any]:
    data = base_data()
    data["tpcdi_etl"]["accepted_sql_sha256"]["pandas:dataframe"].append(current_digests()["polars:dataframe"])
    return data


@pytest.mark.parametrize(
    "head",
    [
        strategy_added,
        digest_removed,
        digest_reordered,
        key_removed,
        other_engines_digest,
        lambda: with_digests("datafusion:sql"),
        lambda: with_digests("polars:dataframe", "trino:sql"),
    ],
    ids=["strategy", "removed", "reordered", "key-removed", "another-engine", "sql", "dataframe-and-sql"],
)
def test_any_other_data_change_runs_every_engine(tmp_path: Path, head: Any) -> None:
    assert selection(tmp_path, head()) == compared_engines()


@pytest.mark.parametrize("extra", [ADAPTER, "benchbox/platforms/newengine.py"])
def test_a_digest_with_another_changed_file_runs_every_engine(tmp_path: Path, extra: str) -> None:
    assert selection(tmp_path, with_digests("polars:dataframe"), extra) == compared_engines()


def new_engine() -> dict[str, Any]:
    data = base_data()
    data["tpcdi_etl"]["accepted_sql_sha256"]["newengine:dataframe"] = ["new"]
    return data


@pytest.mark.parametrize(
    ("head", "message"),
    [
        ("{not json", "malformed"),
        ('{"tpcdi_etl": {}}', "malformed"),
        (json.dumps({"tpcdi_etl": {"accepted_sql_sha256": {"polars:dataframe": "new"}}}), "not a list"),
        (json.dumps(new_engine()), "no admitted TPC-DI engine for newengine:dataframe"),
        (json.dumps(base_data(), indent=4), "no engine is selected"),
    ],
    ids=["invalid-json", "no-digests", "digest-not-a-list", "unknown-key", "empty-selection"],
)
def test_bad_data_fails_instead_of_selecting(tmp_path: Path, head: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        selection(tmp_path, head)
