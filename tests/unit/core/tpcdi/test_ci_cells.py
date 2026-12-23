from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from benchbox.core.tpcdi import crosscheck
from benchbox.core.tpcdi.platform_profile import admitted_platforms
from scripts.tpcdi import compare_cross_engine

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

REPO_ROOT = Path(__file__).resolve().parents[4]
CI_STEP_PREFIX = "Run TPC-DI at scale 0.01"
SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "tpcdi-container-engines.yml"


def cell_platforms(admitted: tuple[str, ...]) -> list[str]:
    return [cell.platform for cell in crosscheck.ci_cells(admitted)]


def test_every_admitted_profile_has_a_ci_cell_or_a_receipt_requirement() -> None:
    admitted = admitted_platforms()
    covered = set(cell_platforms(admitted)) | set(crosscheck.receipt_engines(admitted))
    assert set(admitted) == covered


def test_admitted_local_engine_gets_a_cell_without_editing_the_workflow() -> None:
    assert cell_platforms(("duckdb", "datafusion", "newengine")) == ["duckdb", "datafusion", "newengine"]


def test_reference_engine_leads_the_cells() -> None:
    assert cell_platforms(("polars-df", "duckdb", "datafusion"))[0] == crosscheck.REFERENCE_PLATFORM


def test_cells_require_the_reference_engine() -> None:
    with pytest.raises(ValueError, match="reference"):
        crosscheck.ci_cells(("datafusion",))


def test_container_engine_with_a_compose_cell_needs_no_receipt() -> None:
    engine = crosscheck.CI_COMPOSE_ENGINES[0]
    admitted = ("duckdb", engine)
    (cell,) = [cell for cell in crosscheck.ci_cells(admitted) if cell.platform == engine]
    assert cell.compose_file == crosscheck.COMPOSE_TEMPLATE.format(platform=engine)
    assert engine not in crosscheck.receipt_engines(admitted)


def test_container_engine_without_a_compose_cell_needs_a_receipt_and_no_cell() -> None:
    engine = next(name for name in crosscheck.CONTAINER_ENGINES if name not in crosscheck.CI_COMPOSE_ENGINES)
    admitted = ("duckdb", engine)
    assert engine not in cell_platforms(admitted)
    assert crosscheck.receipt_engines(admitted) == (engine,)


def test_cell_lines_carry_platform_compose_file_and_option(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = crosscheck.CI_COMPOSE_ENGINES[0]
    monkeypatch.setattr(
        compare_cross_engine, "admitted_ci_cells", lambda: crosscheck.ci_cells(("datafusion", "duckdb", engine))
    )
    assert compare_cross_engine.cell_lines() == [
        "duckdb - allow_third_party_extensions=true",
        "datafusion - -",
        f"{engine} docker/{engine}/docker-compose.yml {','.join(crosscheck.CI_PLATFORM_OPTIONS[engine])}",
    ]


def test_one_engine_cells_keep_the_reference_beside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = crosscheck.CI_COMPOSE_ENGINES[0]
    monkeypatch.setattr(
        compare_cross_engine, "admitted_ci_cells", lambda: crosscheck.ci_cells(("datafusion", "duckdb", engine))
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
    assert not [platform for platform in crosscheck.CONTAINER_ENGINES + admitted_platforms() if platform in step["run"]]


@pytest.mark.parametrize("engine", crosscheck.CI_COMPOSE_ENGINES)
def test_compose_cell_engines_have_a_healthcheck_and_a_smoke_job(engine: str) -> None:
    compose = (REPO_ROOT / crosscheck.COMPOSE_TEMPLATE.format(platform=engine)).read_text(encoding="utf-8")
    assert "healthcheck:" in compose
    smoke = yaml.safe_load(SMOKE_WORKFLOW.read_text(encoding="utf-8"))
    assert engine in smoke["jobs"]["compose-health"]["strategy"]["matrix"]["engine"]


MIRRORED_IMAGES = {"postgresql": ("POSTGRES_IMAGE", "postgres:18"), "cedardb": ("CEDARDB_IMAGE", "cedardb")}


@pytest.mark.parametrize("engine", sorted(MIRRORED_IMAGES))
@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        ("ci.yml", "native-datagen-parity"),
        ("tpcdi-sf3-evidence.yml", "sf3-evidence"),
        ("tpcdi-container-engines.yml", "compose-health"),
    ],
)
def test_container_cells_pull_the_mirror_of_the_image_the_compose_file_pins(
    engine: str, workflow: str, job: str
) -> None:
    variable, repository = MIRRORED_IMAGES[engine]
    compose = (REPO_ROOT / crosscheck.COMPOSE_TEMPLATE.format(platform=engine)).read_text(encoding="utf-8")
    digest = re.search(r"image:.*@(sha256:[0-9a-f]{64})", compose).group(1)
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))["jobs"]

    assert jobs[job]["env"][variable] == f"ghcr.io/benchbox-dev/{repository}@{digest}"


def test_dataframe_profile_runs_under_its_dataframe_alias() -> None:
    assert crosscheck.cli_platform("polars") == "polars-df"
    assert crosscheck.cli_platform("duckdb") == "duckdb"


def test_cell_platform_options_are_accepted_by_their_platform() -> None:
    from benchbox.cli.platform_hooks import PlatformHookRegistry

    for platform, options in crosscheck.CI_PLATFORM_OPTIONS.items():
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
        *(f"docker/{engine}/docker-compose.yml" for engine in crosscheck.CI_COMPOSE_ENGINES),
    ],
)
def test_ci_step_runs_when_an_input_of_an_admitted_cell_changes(path: str) -> None:
    assert _parity_path_pattern().match(path)


def test_ci_step_skips_unrelated_paths() -> None:
    assert not _parity_path_pattern().match("LICENSE")


def test_cell_key_pairs_platform_with_execution_mode() -> None:
    keys = {cell.key for cell in crosscheck.ci_cells(("duckdb", "polars"))}
    assert keys == {("duckdb", "sql"), ("polars", "dataframe")}
