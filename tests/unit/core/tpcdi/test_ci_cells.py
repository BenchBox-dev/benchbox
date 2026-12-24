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


def test_cell_lines_carry_platform_compose_file_and_option(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = ci_cells.CI_COMPOSE_ENGINES[0]
    monkeypatch.setattr(
        compare_cross_engine, "admitted_ci_cells", lambda: ci_cells.ci_cells(sql_keys("datafusion", "duckdb", engine))
    )
    assert compare_cross_engine.cell_lines() == [
        "duckdb - allow_third_party_extensions=true",
        "datafusion - -",
        f"{engine} docker/{engine}/docker-compose.yml {','.join(ci_cells.CI_PLATFORM_OPTIONS[engine])}",
    ]


def test_one_engine_cells_keep_the_reference_beside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = ci_cells.CI_COMPOSE_ENGINES[0]
    monkeypatch.setattr(
        compare_cross_engine, "admitted_ci_cells", lambda: ci_cells.ci_cells(sql_keys("datafusion", "duckdb", engine))
    )

    assert compare_cross_engine.compared_engines() == ["datafusion", engine]
    assert [cell.run_platform for cell in compare_cross_engine.cells_for(engine)] == ["duckdb", engine]
    with pytest.raises(ValueError, match="not an admitted TPC-DI engine"):
        compare_cross_engine.cells_for("cedardb")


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


@pytest.mark.parametrize("engine", ci_cells.CI_COMPOSE_ENGINES)
def test_compose_cell_engines_have_a_healthcheck(engine: str) -> None:
    compose = (REPO_ROOT / ci_cells.COMPOSE_TEMPLATE.format(platform=engine)).read_text(encoding="utf-8")
    assert "healthcheck:" in compose


def _steps(workflow: str, job: str) -> list[dict]:
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))["jobs"]
    return jobs[job]["steps"]


def _assert_mirrors_before_starting(steps: list[dict]) -> None:
    scripts = [step.get("run", "") for step in steps]
    mirrored = next(index for index, script in enumerate(scripts) if "--mirror-env" in script)
    started = next(index for index, script in enumerate(scripts) if "docker compose" in script)

    assert mirrored < started


def test_ci_container_cells_take_their_images_from_the_mirror_step() -> None:
    _assert_mirrors_before_starting(_steps("ci.yml", "native-datagen-parity"))


def test_engine_action_takes_its_images_from_the_mirror_step() -> None:
    action = REPO_ROOT / ".github" / "actions" / "tpcdi-engine" / "action.yml"
    _assert_mirrors_before_starting(yaml.safe_load(action.read_text(encoding="utf-8"))["runs"]["steps"])


@pytest.mark.parametrize(
    ("workflow", "job"),
    [("tpcdi-sf3-evidence.yml", "sf3-evidence"), ("seed-corpus.yml", "seed-tpcdi")],
)
def test_cell_jobs_start_servers_only_through_the_engine_action(workflow: str, job: str) -> None:
    steps = _steps(workflow, job)

    assert [step for step in steps if step.get("uses") == "./.github/actions/tpcdi-engine"]
    assert not [step for step in steps if "docker compose" in step.get("run", "") and " up " in step.get("run", "")]


def test_dataframe_profile_runs_under_its_dataframe_alias() -> None:
    assert ci_cells.cli_platform("polars", "dataframe") == "polars-df"
    assert ci_cells.cli_platform("duckdb", "sql") == "duckdb"
    assert ci_cells.cli_platform("datafusion", "sql") == "datafusion"
    assert ci_cells.cli_platform("datafusion", "dataframe") == "datafusion-df"
    with pytest.raises(ValueError, match="no --platform selector"):
        ci_cells.cli_platform("pyspark", "sql")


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


def test_generated_seed_matrix_covers_the_published_rows_and_postgresql() -> None:
    rows = ci_cells.seed_matrix(ci_cells.admitted_ci_cells())

    assert {(row["platform"], row["scale_factor"]) for row in rows} == {
        ("duckdb", "5"),
        ("duckdb", "3"),
        ("datafusion", "3"),
        ("datafusion-df", "3"),
        ("clickhouse-local", "3"),
        ("polars-df", "3"),
        ("postgresql", "3"),
    }
    assert len(rows) == 7
    assert {row["platform"] for row in rows if row["timeout_minutes"] > 60} == {"postgresql"}
    from benchbox.cli.platform_hooks import PlatformHookRegistry

    for row in rows:
        PlatformHookRegistry.parse_options(
            row["platform"], [tuple(option.split("=", 1)) for option in row["platform_options"].split()]
        )
