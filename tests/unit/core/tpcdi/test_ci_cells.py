from __future__ import annotations

import json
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
        "duckdb - - -",
        *sorted(
            (
                "datafusion - - -",
                f"{engine} {':'.join(ci_cells.compose_files(engine))} {','.join(ci_cells.CI_PLATFORM_OPTIONS[engine])} -",
            ),
            key=lambda line: line.split()[0],
        ),
    ]


def test_one_engine_cells_keep_the_reference_beside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = ci_cells.CI_COMPOSE_ENGINES[0]
    monkeypatch.setattr(
        compare_cross_engine, "admitted_ci_cells", lambda: ci_cells.ci_cells(sql_keys("datafusion", "duckdb", engine))
    )

    assert compare_cross_engine.compared_engines() == sorted(["datafusion", engine])
    assert [cell.run_platform for cell in compare_cross_engine.cells_for(engine)] == ["duckdb", engine]
    with pytest.raises(ValueError, match="not an admitted TPC-DI engine"):
        compare_cross_engine.cells_for("trino")


def test_ci_step_derives_its_engines_from_the_cells() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    (step,) = [
        step for step in workflow["jobs"]["tpcdi-proof"]["steps"] if step.get("name", "").startswith(CI_STEP_PREFIX)
    ]
    assert "compare_cross_engine.py --cells" in step["run"]
    admitted = tuple(platform for platform, _ in admitted_keys())
    assert not [platform for platform in ci_cells.CI_COMPOSE_ENGINES + admitted if platform in step["run"]]


@pytest.mark.parametrize("engine", ci_cells.CI_COMPOSE_ENGINES)
def test_compose_cell_engines_have_a_healthcheck(engine: str) -> None:
    compose = (REPO_ROOT / ci_cells.compose_files(engine)[0]).read_text(encoding="utf-8")
    assert "healthcheck:" in compose


def _steps(workflow: str, job: str) -> list[dict]:
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))["jobs"]
    return jobs[job]["steps"]


def _assert_mirrors_before_starting(steps: list[dict]) -> None:
    scripts = [step.get("run", "") for step in steps]
    mirrored = next(index for index, script in enumerate(scripts) if "--mirror-env" in script)
    started = next(index for index, script in enumerate(scripts) if "docker compose" in script)

    assert mirrored < started


def test_engine_action_takes_its_images_from_the_mirror_step() -> None:
    action = REPO_ROOT / ".github" / "actions" / "tpcdi-engine" / "action.yml"
    _assert_mirrors_before_starting(yaml.safe_load(action.read_text(encoding="utf-8"))["runs"]["steps"])


@pytest.mark.parametrize(
    ("workflow", "job"),
    [("ci.yml", "tpcdi-engine"), ("tpcdi-sf3-evidence.yml", "sf3-evidence"), ("seed-corpus.yml", "seed-tpcdi")],
)
def test_cell_jobs_start_servers_only_through_the_engine_action(workflow: str, job: str) -> None:
    steps = _steps(workflow, job)

    assert [step for step in steps if step.get("uses") == "./.github/actions/tpcdi-engine"]
    assert not [step for step in steps if "docker compose" in step.get("run", "") and " up " in step.get("run", "")]


def test_every_mirrored_image_has_a_mirror_case_a_seeding_job_and_the_compose_digest() -> None:
    mirror = (REPO_ROOT / ".github" / "workflows" / "mirror-ci-images.yml").read_text(encoding="utf-8")
    workflows = [
        yaml.safe_load(path.read_text(encoding="utf-8")) for path in (REPO_ROOT / ".github" / "workflows").glob("*.yml")
    ]
    seeded = {
        image
        for workflow in workflows
        for job in workflow["jobs"].values()
        if job.get("uses") == "./.github/workflows/mirror-ci-images.yml"
        for image in json.loads(job["with"]["images"])
    }
    variables = ci_cells.mirrored_image_variables(REPO_ROOT)

    for platform, variable in zip(sorted(ci_cells.MIRRORED_IMAGES), variables, strict=True):
        name = "postgres" if platform == "postgresql" else platform
        files = ci_cells.compose_files(platform)
        compose = (REPO_ROOT / files[-1]).read_text(encoding="utf-8")
        assert f"compose={files[0]}" in mirror
        assert all(extra in mirror for extra in files[1:])
        assert name in seeded
        assert variable.partition("@")[2] in compose


def test_every_server_engine_runs_in_the_engine_matrix_and_nowhere_else_in_ci() -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    matrix = jobs["tpcdi-engine"]["strategy"]["matrix"]["engine"]
    proof = "\n".join(step.get("run", "") for step in jobs["tpcdi-proof"]["steps"])

    assert matrix == "${{ fromJSON(needs.tpcdi-engine-list.outputs.engines) }}"
    assert {"tpcdi-engine-list", "tpcdi-engine"} <= set(jobs["core"]["needs"])
    assert 'if [ "$compose" != - ]; then continue; fi' in proof
    assert "docker compose" not in proof


def test_every_tpcdi_proof_runs_in_its_own_leg_and_blocks_the_core_gate() -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    proof = jobs["tpcdi-proof"]
    conditions = [step["if"] for step in proof["steps"] if "if" in step]
    (aggregate,) = [step["run"] for step in jobs["core"]["steps"] if step.get("id") == "aggregate"]

    assert conditions == [f"matrix.proof == '{leg}'" for leg in proof["strategy"]["matrix"]["proof"]]
    assert proof["if"] == jobs["native-datagen-parity"]["if"]
    assert "tpcdi-proof" in jobs["core"]["needs"]
    assert "--expect tpcdi-proof=${{ needs.ci-paths.outputs.native-datagen-parity-needed == 'true' }}" in aggregate


def test_dataframe_profile_runs_under_its_dataframe_alias() -> None:
    assert ci_cells.cli_platform("polars", "dataframe") == "polars-df"
    assert ci_cells.cli_platform("duckdb", "sql") == "duckdb"
    assert ci_cells.cli_platform("datafusion", "sql") == "datafusion"
    assert ci_cells.cli_platform("datafusion", "dataframe") == "datafusion-df"
    with pytest.raises(ValueError, match="no --platform selector"):
        ci_cells.cli_platform("postgresql", "dataframe")
    (cell,) = [c for c in ci_cells.ci_cells(sql_keys("duckdb", "pyspark")) if c.run_platform == "pyspark"]
    assert (cell.mode, cell.needs_jvm) == ("sql", True)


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


def test_ci_step_runs_only_when_an_input_of_an_admitted_cell_changes() -> None:
    pattern = _parity_path_pattern()
    inputs = [
        ".github/actions/tpcdi-engine/action.yml",
        ".github/actions/tpcdi-engine/delta_jars.py",
        "benchbox/sql_compat/rules/query_adapter/polars_tpcdi_rewrites.py",
        "benchbox/core/tpcdi/hooks.py",
        "benchbox/core/tpcdi/dataframe/export_session.py",
        "benchbox/core/dataframe/window_spec.py",
        "benchbox/platforms/dataframe/shared_loading.py",
        "benchbox/platforms/polars_platform.py",
        "benchbox/platforms/cedardb.py",
        "benchbox/platforms/pg_duckdb.py",
        *(path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "benchbox/platforms").glob("*_tpcdi.py")),
        "benchbox/platforms/doris.py",
        "benchbox/platforms/starrocks/adapter.py",
        "tests/integration/core/test_tpcdi_dataframe_family_scale.py",
        "tests/integration/platforms/test_lakesail_dataframe_queries.py",
        "tests/utilities/lakesail_server.py",
        "benchbox/core/equivalence/cross_surface.py",
        "tests/unit/sql_compat/golden_corpus/frozen/area_tpcdi_etl.json",
        "scripts/tpcdi/compare_cross_engine.py",
        *(path for engine in ci_cells.CI_COMPOSE_ENGINES for path in ci_cells.compose_files(engine)),
    ]

    assert [path for path in inputs if not pattern.match(path)] == []
    assert not pattern.match("LICENSE")


def test_cell_key_pairs_platform_with_execution_mode() -> None:
    keys = {cell.key for cell in ci_cells.ci_cells((*sql_keys("duckdb", "datafusion"), ("datafusion", "dataframe")))}
    assert keys == {("duckdb", "sql"), ("datafusion", "sql"), ("datafusion", "dataframe")}


def test_every_admitted_engine_has_a_settings_entry() -> None:
    missing = ci_cells.engines_without_settings(ci_cells.admitted_ci_cells())

    assert not missing, f"add entries to benchbox.core.tpcdi.ci_cells.ENGINE_SETTINGS for: {', '.join(missing)}"


def test_an_engine_without_a_settings_entry_is_named() -> None:
    cell = ci_cells.CiCell("newdb", "newdb", "sql", None, ())

    with pytest.raises(ValueError, match="ENGINE_SETTINGS has no entry for 'newdb'"):
        ci_cells.seed_matrix([cell])


def test_seed_matrix_is_the_admitted_profiles_without_holds_plus_the_larger_reference_scale() -> None:
    from benchbox.cli.platform_hooks import PlatformHookRegistry

    cells = ci_cells.admitted_ci_cells()
    rows = ci_cells.seed_matrix(cells)
    published = [(row["platform"], row["scale_factor"]) for row in rows]

    admitted = {cell.run_platform for cell in cells}
    assert "starrocks" in admitted
    assert sorted(published) == sorted([(name, "3") for name in admitted - {"starrocks"}] + [("duckdb", "5")])
    for row in rows:
        assert row["timeout_minutes"] == (120 if row["platform"] in ci_cells.CI_COMPOSE_ENGINES else 60)
        assert "password" not in json.dumps(row)


def test_the_engine_action_sets_up_java_only_for_a_jvm_engine() -> None:
    action = yaml.safe_load(
        (REPO_ROOT / ".github" / "actions" / "tpcdi-engine" / "action.yml").read_text(encoding="utf-8")
    )
    (java,) = [step for step in action["runs"]["steps"] if "setup-java" in step.get("uses", "")]

    assert java["if"] == "steps.runtime.outputs.jvm == 'true'"
    assert [cell.run_platform for cell in ci_cells.admitted_ci_cells() if cell.needs_jvm] == ["pyspark-df", "pyspark"]


def test_seed_options_reach_the_run_without_passing_through_the_job_output(capsys: pytest.CaptureFixture[str]) -> None:
    from benchbox.cli.platform_hooks import PlatformHookRegistry

    for cell in ci_cells.admitted_ci_cells():
        assert compare_cross_engine.main(["--seed-options", cell.run_platform]) == 0
        options = capsys.readouterr().out.split()
        assert tuple(options) == cell.platform_options
        PlatformHookRegistry.parse_options(cell.run_platform, [tuple(option.split("=", 1)) for option in options])
