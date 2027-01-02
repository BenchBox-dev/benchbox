from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
import yaml

from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.tpcdi.ci_cells import admitted_ci_cells
from benchbox.core.tpcdi.result_block import ENGINE_LAYER
from scripts.publication.check_tpcdi_digest_acceptance import CHECKOUT_ROOT, DATA_PATH, review_problems
from scripts.tpcdi.compare_cross_engine import compared_engines
from scripts.tpcdi.evidence_rules import RULES, TPCDI_CODE, engines_for_paths, may_select
from scripts.tpcdi.select_evidence_engines import select_engines

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

ADAPTER = "benchbox/platforms/dataframe/polars_df.py"
CELLS = admitted_ci_cells()
EVERYTHING = compared_engines(CELLS)
KEYS = [tpcdi_evidence_key(*cell.key) for cell in CELLS]
CURRENT = {key: f"current-{key}" for key in KEYS}
THREE_DATAFRAME = ["datafusion:dataframe", "polars:dataframe", "pyspark:dataframe"]


def data(*added: str) -> dict[str, Any]:
    accepted = {key: ["old"] for key in KEYS}
    for key in added:
        accepted[key] = [*accepted[key], CURRENT[key]]
    strategies = {key: [["old"]] for key in KEYS}
    return {"tpcdi_etl": {"accepted_sql_sha256": accepted, "accepted_strategies": strategies}}


def digests(document: dict[str, Any]) -> dict[str, list[str]]:
    return document["tpcdi_etl"]["accepted_sql_sha256"]


def select(
    head: dict[str, Any] | str | None,
    *other_files: str,
    before: dict[str, Any] | None = None,
    advisory: bool = False,
) -> list[str]:
    catalogue = None
    if head is not None:
        after = head if isinstance(head, str) else json.dumps(head)
        catalogue = (json.dumps(before or data()), after)
    changed = sorted([*other_files, *([DATA_PATH] if catalogue else [])]) or None
    return select_engines(changed, catalogue, advisory=advisory, cells=CELLS, current=CURRENT, published=set())


def test_dataframe_digests_run_only_their_engines() -> None:
    assert select(data(*THREE_DATAFRAME)) == ["datafusion-df", "polars-df", "pyspark-df"]


def test_pandas_and_dask_digests_run_both() -> None:
    assert select(data("dask:dataframe", "pandas:dataframe")) == ["dask-df", "pandas-df"]


def test_a_change_without_the_catalogue_runs_every_engine() -> None:
    assert select(None, ADAPTER) == EVERYTHING
    assert {"datafusion", "polars-df", "trino"} <= set(EVERYTHING)
    assert "duckdb" not in EVERYTHING


def changed_data(change: str) -> dict[str, Any]:
    document = data("polars:dataframe")
    accepted = digests(document)
    if change == "strategy":
        document["tpcdi_etl"]["accepted_strategies"]["polars:dataframe"].append(["new"])
    elif change == "removed":
        accepted["pandas:dataframe"] = []
    elif change == "reordered":
        accepted["polars:dataframe"].reverse()
    elif change == "key-removed":
        del accepted["pandas:dataframe"]
    elif change == "another-engine":
        accepted["pandas:dataframe"].append(CURRENT["polars:dataframe"])
    elif change == "twice":
        accepted["polars:dataframe"].append(CURRENT["polars:dataframe"])
    elif change == "sql":
        return data("datafusion:sql")
    else:
        return data("polars:dataframe", "trino:sql")
    return document


@pytest.mark.parametrize(
    "change",
    ["strategy", "removed", "reordered", "key-removed", "another-engine", "twice", "sql", "dataframe-and-sql"],
)
def test_any_other_data_change_runs_every_engine(change: str) -> None:
    assert select(changed_data(change)) == EVERYTHING


def test_a_digest_already_in_the_history_runs_every_engine() -> None:
    before = data("polars:dataframe")
    head = data("polars:dataframe")
    digests(head)["polars:dataframe"].append(CURRENT["polars:dataframe"])

    assert select(head, before=before) == EVERYTHING


@pytest.mark.parametrize("head", [data("polars:dataframe"), "{not json"], ids=["digest", "invalid-json"])
def test_the_catalogue_is_not_classified_beside_another_file(head: Any) -> None:
    assert select(head, ADAPTER) == EVERYTHING


def with_unknown_key() -> dict[str, Any]:
    document = data()
    digests(document)["newengine:dataframe"] = ["new"]
    return document


@pytest.mark.parametrize(
    ("head", "message"),
    [
        ("{not json", "malformed"),
        ('{"tpcdi_etl": {}}', "malformed"),
        ('{"tpcdi_etl": {"accepted_sql_sha256": {"polars:dataframe": "new"}}}', "malformed"),
        (with_unknown_key(), "no admitted TPC-DI engine for newengine:dataframe"),
        (data(), "no engine is selected"),
    ],
    ids=["invalid-json", "no-digests", "digest-not-a-list", "unknown-key", "empty-selection"],
)
def test_bad_data_fails_instead_of_selecting(head: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        select(head)


@pytest.mark.parametrize("other_files", [(), (ADAPTER,)], ids=["digest-only", "digest-and-evidence-path"])
def test_a_new_digest_is_left_to_the_required_run(other_files: tuple[str, ...]) -> None:
    head = data("polars:dataframe")

    assert select(head, *other_files, advisory=True) == []
    assert select(head, *other_files) == (EVERYTHING if other_files else ["polars-df"])


def test_an_evidence_path_without_a_digest_runs_the_advisory_matrix() -> None:
    assert select(None, "benchbox/platforms/trino_tpcdi.py", advisory=True) == ["trino"]


def test_a_wrong_digest_fails_the_acceptance_rules_and_the_advisory_run() -> None:
    head = changed_data("another-engine")

    assert review_problems(digests(data()), digests(head), CURRENT, set())
    with pytest.raises(ValueError, match="pandas:dataframe: added digest"):
        select(head, advisory=True)
    with pytest.raises(ValueError, match="malformed"):
        select("{not json", advisory=True)


def test_only_the_run_its_own_paths_started_is_advisory() -> None:
    text = (CHECKOUT_ROOT / ".github/workflows/tpcdi-sf3-evidence.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    (step,) = [step for step in workflow["jobs"]["engines"]["steps"] if step.get("id") == "list"]

    assert workflow[True]["workflow_call"]["inputs"]["called"]["default"] is True
    assert "called" not in workflow[True]["workflow_dispatch"]["inputs"]
    assert step["if"] == "steps.screen.outputs.relevant != 'false'"
    assert workflow["jobs"]["engines"]["env"]["ADVISORY"] == (
        "${{ github.event_name == 'pull_request' && inputs.called != true }}"
    )
    assert workflow["jobs"]["sf3-evidence"]["if"] == "needs.engines.outputs.engines != '[]'"


LAKESAIL = sorted({*EVERYTHING, "lakesail-df"})
REVIEWER_CASES = {
    "clickhouse-adapter": ("platforms/clickhouse/adapter.py", ["clickhouse-local", "clickhouse-server"]),
    "clickhouse-local-adapter": ("platforms/clickhouse_local.py", ["clickhouse-local", "clickhouse-server"]),
    "pandas-adapter": ("platforms/dataframe/pandas_df.py", ["dask-df", "pandas-df"]),
    "pandas-family": ("platforms/dataframe/pandas_family.py", ["dask-df", "pandas-df"]),
    "clickhouse-local-module": ("platforms/clickhouse_local_tpcdi.py", ["clickhouse-local", "clickhouse-server"]),
    "clickhouse-local-rewrites": (
        "sql_compat/rules/query_adapter/clickhouse_local_tpcdi_rewrites.py",
        ["clickhouse-local", "clickhouse-server"],
    ),
    "pyspark-df-is-subclassed-by-lakesail": (
        "platforms/dataframe/pyspark_df.py",
        ["lakesail-df", "pyspark-df", "pyspark"],
    ),
    "lakesail-df-subclass": ("platforms/dataframe/lakesail_df.py", ["lakesail-df"]),
    "pandas-family-etl": ("platforms/dataframe/pandas_family_etl.py", ["dask-df", "pandas-df"]),
    "window-spec": (
        "core/dataframe/window_spec.py",
        ["dask-df", "datafusion-df", "lakesail-df", "pandas-df", "polars-df", "pyspark-df"],
    ),
    "unified-frame": (
        "platforms/dataframe/unified_frame.py",
        ["datafusion-df", "lakesail-df", "polars-df", "pyspark-df"],
    ),
    "expression-family": (
        "platforms/dataframe/expression_family.py",
        ["datafusion-df", "lakesail-df", "polars-df", "pyspark-df"],
    ),
    "inherited-postgresql-adapter": ("platforms/postgresql.py", ["cedardb", "ducklake", "pg-duckdb", "postgresql"]),
    "shared-stream-load": ("platforms/starrocks/adapter.py", ["clickhouse-server", "doris", "starrocks"]),
    "spark-helper": ("platforms/_spark_helpers.py", ["lakesail-df", "pyspark-df", "pyspark", "velox"]),
    "shared-effective-config": (
        "platforms/spark_effective_config.py",
        ["clickhouse-local", "clickhouse-server", "lakesail-df", "pyspark-df", "pyspark", "velox"],
    ),
    "polars-collection": (
        "utils/polars_collection.py",
        ["datafusion-df", "lakesail-df", "polars-df", "pyspark-df"],
    ),
    "shared-sql-profile": ("platforms/shadow_publication_tpcdi.py", ["pyspark", "trino", "velox"]),
    "engine-module": ("platforms/trino_tpcdi.py", ["trino"]),
    "stream-load-labels": ("platforms/stream_load_labels.py", ["clickhouse-server", "doris", "starrocks"]),
    "clickhouse-ddl": (
        "sql_compat/rules/ddl_optimize/clickhouse_ddl_rewrites.py",
        ["clickhouse-local", "clickhouse-server"],
    ),
    "unrelated-adapter": ("platforms/athena.py", []),
}


def test_each_dataframe_engine_runs_for_every_file_in_its_digest() -> None:
    for cell in CELLS:
        if cell.execution_mode == "dataframe":
            for source in ENGINE_LAYER[cell.platform]:
                path = source.relative_to(CHECKOUT_ROOT).as_posix()
                assert cell.run_platform in engines_for_paths([path], LAKESAIL), path


@pytest.mark.parametrize(
    "path",
    ["benchbox/platforms/velox_tpcdi.py", "benchbox/platforms/velox_native_share.py", "docker/velox/entrypoint.sh"],
)
def test_a_velox_change_runs_the_velox_evidence(path: str) -> None:
    assert select(None, path, advisory=True) == ["velox"]


@pytest.mark.parametrize("path", ["benchbox/platforms/pyspark_tpcdi.py", "benchbox/platforms/spark_sql_tpcdi.py"])
def test_a_change_to_a_hook_velox_inherits_runs_velox(path: str) -> None:
    assert "velox" in select(None, path, advisory=True)


def test_required_evidence_does_not_narrow_to_the_advisory_adapter_set() -> None:
    path = "benchbox/platforms/dataframe/pandas_family_expr.py"
    assert select(None, path, advisory=True) == ["dask-df", "pandas-df"]
    assert select(None, path) == EVERYTHING


@pytest.mark.parametrize(("changed", "engines"), REVIEWER_CASES.values(), ids=REVIEWER_CASES)
def test_a_path_selects_every_engine_its_file_serves(changed: str, engines: list[str]) -> None:
    path = f"benchbox/{changed}"

    assert sorted(engines_for_paths([path], LAKESAIL)) == sorted(engines)
    assert may_select([path]) == bool(engines)


def test_the_local_server_script_serves_the_engines_it_starts() -> None:
    selected = engines_for_paths(["scripts/tpcdi/local_server.py"], LAKESAIL)

    assert selected == ["gizmosql", "hardcharger", "lakesail-df"]


def test_several_paths_take_the_union_of_their_engines() -> None:
    changed = ["benchbox/platforms/trino.py", "docker/doris/docker-compose.yml", "README.md"]

    assert engines_for_paths(changed, EVERYTHING) == ["doris", "trino"]


ALL_ENGINE_CASES = {
    "generator-zip": "benchbox/_binaries/tpc-di/tools/TPC-DI_Tools_v1.1.0.zip",
    "generator-source": "_sources/tpc-di/tpc-di-tool.zip",
    "schema-emission": "benchbox/sql_compat/rules/schema_emit/tpcdi_ddl.py",
    "config": "benchbox/core/config.py",
    "runtime-config": "benchbox/core/data_organization/config.py",
    "native-organization": "benchbox/core/native_organization.py",
    "manifest": "benchbox/core/platform_manifest.py",
    "registry": "benchbox/core/platform_registry.py",
    "shared-loading": "benchbox/platforms/dataframe/shared_loading.py",
    "source-scale-boundary": "benchbox/core/tpcdi/sources/downsample.py",
    "engine-setup": ".github/actions/tpcdi-engine/delta_jars.py",
    "variant": "benchbox/core/execution_variant.py",
    "corpus-rule": "benchbox/core/results/corpus_rule.py",
    "result-models": "benchbox/core/results/models.py",
    "result-status": "benchbox/core/results/status.py",
    "timing": "benchbox/utils/clock.py",
    "deadline": "benchbox/utils/run_deadline.py",
    "staging-path": "benchbox/utils/path_utils.py",
    "bare-duckdb": "benchbox/duckdb.py",
    "digest-check": "scripts/publication/check_tpcdi_digest_acceptance.py",
    "generate-catalogue": "scripts/generate_corpus_rule_data.py",
    "new-helper": "scripts/tpcdi/new_helper.py",
    "new-shared-profile": "benchbox/platforms/new_shared_tpcdi.py",
    "schema-specs": "benchbox/core/tpcdi/schema_specs.yaml",
    "benchmark-base": "benchbox/base.py",
    "benchmark": "benchbox/core/tpcdi/benchmark.py",
    "appendix": "benchbox/core/tpcdi/appendix.py",
    "unrecognised-core-module": "benchbox/core/tpcdi/new_runtime.py",
    "unrecognised-results-module": "benchbox/core/results/tpcdi_new_runtime.py",
    "unrecognised-engine-module": "benchbox/platforms/newengine_tpcdi.py",
    "compare-warehouses": "scripts/tpcdi/compare_warehouses.py",
    "compare-cross-engine": "scripts/tpcdi/compare_cross_engine.py",
    "audit-sql": "_sources/tpc-di/tpcdi_audit.sql",
    "fork-wheel": "benchbox/_vendor/benchbox_sqlglot-30.41.0.9-py3-none-any.whl.zip",
    "shared-adapter": "benchbox/platforms/base/adapter.py",
    "duckdb-adapter": "benchbox/platforms/duckdb.py",
    "duckdb-paths": "benchbox/utils/duckdb_paths.py",
}


@pytest.mark.parametrize("path", ALL_ENGINE_CASES.values(), ids=ALL_ENGINE_CASES)
def test_shared_fork_and_unmatched_tpcdi_paths_run_every_engine(path: str) -> None:
    assert engines_for_paths(["benchbox/platforms/trino.py", path], EVERYTHING) == EVERYTHING
    assert may_select([path])


def test_a_digest_change_reaches_the_digest_check_and_a_docs_change_does_not() -> None:
    assert may_select([DATA_PATH])
    assert not may_select(["README.md", "benchbox/platforms/athena.py"])


def test_admitting_an_engine_cannot_narrow_its_own_evidence() -> None:
    admission = ["benchbox/platforms/dataframe/lakesail_df.py", "benchbox/core/tpcdi/ci_cells.py"]

    assert engines_for_paths(admission, LAKESAIL) == LAKESAIL


def test_required_evidence_does_not_depend_on_the_path_started_run() -> None:
    workflow = yaml.safe_load((CHECKOUT_ROOT / ".github/workflows/tpcdi-sf3-evidence.yml").read_text(encoding="utf-8"))
    ci = yaml.safe_load((CHECKOUT_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    (aggregate,) = [step["run"] for step in ci["jobs"]["core"]["steps"] if step.get("id") == "aggregate"]

    assert "${{ github.workflow }}" in workflow["concurrency"]["group"]
    assert "tpcdi-digest-evidence" in ci["jobs"]["core"]["needs"]
    assert "--expect tpcdi-digest-evidence=${{ needs.ci-paths.outputs.tpcdi-digest-added == 'true' }}" in aggregate


def test_a_missing_run_mode_does_not_silently_narrow_the_matrix() -> None:
    renamed = ["pandas-df", "dask-new", "trino"]
    assert engines_for_paths(["benchbox/platforms/dataframe/pandas_df.py"], renamed) == renamed
    assert engines_for_paths([ADAPTER], ["polars-df", "pyspark-df", "datafusion-df", "trino"]) == [
        "polars-df",
        "pyspark-df",
        "datafusion-df",
        "trino",
    ]


def test_rules_name_every_engine_and_sit_under_the_workflow_trigger() -> None:
    workflow = yaml.safe_load((CHECKOUT_ROOT / ".github/workflows/tpcdi-sf3-evidence.yml").read_text(encoding="utf-8"))
    triggers = tuple(path.removesuffix("**") for path in workflow[True]["pull_request"]["paths"])
    named = {engine for _, engines in RULES for engine in engines or ()}

    assert set(EVERYTHING) <= named <= {*EVERYTHING, "lakesail-df"}
    assert all(glob.startswith(triggers) for glob in (*(glob for glob, _ in RULES), *TPCDI_CODE))


def test_two_modes_on_one_run_platform_fail_instead_of_dropping_one() -> None:
    cells = [*CELLS, replace(CELLS[-1], execution_mode="other", mode="other")]

    with pytest.raises(ValueError, match="one mode would be lost"):
        select_engines(None, None, advisory=False, cells=cells, current=CURRENT, published=set())
