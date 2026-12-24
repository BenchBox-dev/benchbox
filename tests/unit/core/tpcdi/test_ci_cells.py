from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from benchbox.core.tpcdi import ci_cells
from benchbox.core.tpcdi.platform_profile import admitted_keys
from scripts.tpcdi import compare_cross_engine

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

REPO_ROOT = Path(__file__).resolve().parents[4]
CI_STEP_PREFIX = "Run TPC-DI at scale 0.01"
SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "tpcdi-container-engines.yml"


def sql_keys(*platforms: str) -> tuple[tuple[str, str], ...]:
    return tuple((platform, "sql") for platform in platforms)


def cell_platforms(admitted: tuple[tuple[str, str], ...]) -> list[str]:
    return [cell.platform for cell in ci_cells.ci_cells(admitted)]


def test_every_admitted_profile_has_a_ci_cell() -> None:
    admitted = admitted_keys()
    assert {cell.key for cell in ci_cells.ci_cells(admitted)} == set(admitted)


def test_admitted_local_engine_gets_a_cell_without_editing_the_workflow() -> None:
    assert cell_platforms(sql_keys("duckdb", "datafusion", "newengine")) == ["duckdb", "datafusion", "newengine"]


def test_reference_engine_leads_the_cells() -> None:
    admitted = (("polars", "dataframe"), *sql_keys("duckdb", "datafusion"))
    assert cell_platforms(admitted)[0] == ci_cells.REFERENCE_PLATFORM


def test_cells_require_the_reference_engine() -> None:
    with pytest.raises(ValueError, match="reference"):
        ci_cells.ci_cells(sql_keys("datafusion"))
    with pytest.raises(ValueError, match="reference"):
        ci_cells.ci_cells((("duckdb", "dataframe"),))


def test_cell_lines_carry_platform_mode_runtime_compose_file_and_option(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = ci_cells.CI_COMPOSE_ENGINES[0]
    monkeypatch.setattr(
        compare_cross_engine, "admitted_ci_cells", lambda: ci_cells.ci_cells(sql_keys("datafusion", "duckdb", engine))
    )
    assert compare_cross_engine.cell_lines() == [
        "duckdb - - - allow_third_party_extensions=true",
        "datafusion - - - -",
        f"{engine} - - docker/{engine}/docker-compose.yml {','.join(ci_cells.CI_PLATFORM_OPTIONS[engine])}",
    ]


def test_ci_step_derives_its_engines_from_the_cells() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    (step,) = [
        step
        for step in workflow["jobs"]["native-datagen-parity"]["steps"]
        if step.get("name", "").startswith(CI_STEP_PREFIX)
    ]
    assert "compare_cross_engine.py --cells" in step["run"]
    admitted = tuple(platform for platform, _ in admitted_keys())
    assert not [platform for platform in ci_cells.CI_COMPOSE_ENGINES + admitted if platform in step["run"]]


def test_each_jvm_engine_has_its_own_required_job() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    owned = {job["env"]["ENGINE"]: name for name, job in workflow["jobs"].items() if "ENGINE" in job.get("env", {})}
    assert set(ci_cells.CI_JVM_ENGINES) <= set(owned)
    assert {owned[engine] for engine in ci_cells.CI_JVM_ENGINES} <= set(workflow["jobs"]["core"]["needs"])


def test_cells_for_one_engine_keep_the_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        compare_cross_engine,
        "admitted_ci_cells",
        lambda: ci_cells.ci_cells(sql_keys("duckdb", "datafusion", "pyspark")),
    )
    assert [cell.run_platform for cell in compare_cross_engine.cells_for("pyspark")] == ["duckdb", "pyspark"]
    with pytest.raises(ValueError, match="not an admitted TPC-DI engine"):
        compare_cross_engine.cells_for("newengine")


@pytest.mark.parametrize("engine", ci_cells.CI_COMPOSE_ENGINES)
def test_compose_cell_engines_have_a_healthcheck_and_a_smoke_job(engine: str) -> None:
    compose = (REPO_ROOT / ci_cells.COMPOSE_TEMPLATE.format(platform=engine)).read_text(encoding="utf-8")
    assert "healthcheck:" in compose
    smoke = yaml.safe_load(SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    assert engine in smoke["jobs"]["compose-health"]["strategy"]["matrix"]["engine"]


def test_dataframe_profile_runs_under_its_dataframe_alias() -> None:
    assert ci_cells.cli_platform("polars", "dataframe") == ("polars-df", None)
    assert ci_cells.cli_platform("duckdb", "sql") == ("duckdb", None)
    assert ci_cells.cli_platform("datafusion", "sql") == ("datafusion", None)
    assert ci_cells.cli_platform("datafusion", "dataframe") == ("datafusion-df", None)
    assert ci_cells.cli_platform("pyspark", "sql") == ("pyspark", "sql")
    with pytest.raises(ValueError, match="no --platform selector"):
        ci_cells.cli_platform("postgresql", "dataframe")


def test_cell_platform_options_are_accepted_by_their_platform() -> None:
    from benchbox.cli.platform_hooks import PlatformHookRegistry

    for platform, options in ci_cells.CI_PLATFORM_OPTIONS.items():
        parsed = PlatformHookRegistry.parse_options(platform, [tuple(option.split("=", 1)) for option in options])
        assert {option.split("=", 1)[0] for option in options} <= set(parsed)


def _parity_path_pattern() -> re.Pattern[str]:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    flags = next(
        step["run"]
        for step in workflow["jobs"]["ci-paths"]["steps"]
        if "native_datagen_parity=true" in step.get("run", "")
    )
    return re.compile(
        re.search(r"grep -qE '(\^\(.*?)' \.ci-paths/changed\.txt; then native_datagen_parity=true", flags).group(1)
    )


@pytest.mark.parametrize(
    "path",
    [
        "benchbox/sql_compat/rules/query_adapter/polars_tpcdi_rewrites.py",
        "benchbox/core/tpcdi/hooks.py",
        "benchbox/core/tpcdi/dataframe/export_session.py",
        "benchbox/core/dataframe/window_spec.py",
        "benchbox/platforms/dataframe/polars_tpcdi.py",
        "benchbox/platforms/dataframe/shared_loading.py",
        "benchbox/platforms/polars_platform.py",
        "benchbox/platforms/doris.py",
        "benchbox/platforms/pyspark_tpcdi.py",
        "benchbox/platforms/spark_sql_tpcdi.py",
        "benchbox/platforms/spark.py",
        "benchbox/platforms/starrocks/adapter.py",
        "tests/integration/core/test_tpcdi_dataframe_family_scale.py",
        "tests/unit/sql_compat/golden_corpus/frozen/area_tpcdi_etl.json",
        "scripts/tpcdi/compare_cross_engine.py",
        *(f"docker/{engine}/docker-compose.yml" for engine in ci_cells.CI_COMPOSE_ENGINES),
    ],
)
def test_ci_step_runs_when_an_input_of_an_admitted_cell_changes(path: str) -> None:
    assert _parity_path_pattern().match(path)


def test_ci_step_skips_unrelated_paths() -> None:
    assert not _parity_path_pattern().match("LICENSE")


def test_cell_key_pairs_platform_with_execution_mode() -> None:
    keys = {cell.key for cell in ci_cells.ci_cells((*sql_keys("duckdb", "datafusion"), ("datafusion", "dataframe")))}
    assert keys == {("duckdb", "sql"), ("datafusion", "sql"), ("datafusion", "dataframe")}
