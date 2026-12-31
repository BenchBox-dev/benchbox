from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCRIPT = Path(__file__).resolve().parents[3] / "_project" / "scripts" / "preflight_targets.py"
spec = importlib.util.spec_from_file_location("preflight_targets", SCRIPT)
assert spec is not None and spec.loader is not None
pt = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pt
spec.loader.exec_module(pt)


def _git(repo: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=env)


def _write(repo: Path, rel: str, text: str = "x = 1\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["config", "commit.gpgsign", "false"],
    ):
        _git(root, *args)
    _write(root, "benchbox/core/engine.py")
    _write(root, "benchbox/core/__init__.py", "")
    _write(root, "benchbox/platforms/other.py")
    _write(root, "scripts/tool.py")
    _write(root, "tests/unit/core/test_engine.py")
    _write(root, "tests/integration/test_engine.py")
    _write(root, "tests/unit/test_tool.py")
    _write(root, "tests/unit/test_unrelated.py")
    _write(root, "docs/guide.md", "# guide\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    _git(root, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _git(root, "checkout", "-b", "feature")
    return root


def _commit_all(repo: Path, message: str = "change") -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)


def test_source_module_maps_to_every_matching_test_file(repo: Path) -> None:
    _write(repo, "benchbox/core/engine.py", "x = 2\n")
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert pt.map_tests(repo, paths) == ["tests/integration/test_engine.py", "tests/unit/core/test_engine.py"]


def test_changed_test_file_maps_to_itself(repo: Path) -> None:
    _write(repo, "tests/unit/test_unrelated.py", "y = 2\n")
    _commit_all(repo)

    assert pt.map_tests(repo, pt.changed_paths(repo, "origin/develop")) == ["tests/unit/test_unrelated.py"]


def test_scripts_module_maps_to_its_test(repo: Path) -> None:
    _write(repo, "scripts/tool.py", "x = 2\n")
    _commit_all(repo)

    assert pt.map_tests(repo, pt.changed_paths(repo, "origin/develop")) == ["tests/unit/test_tool.py"]


def test_unmapped_changes_select_no_tests(repo: Path) -> None:
    _write(repo, "benchbox/platforms/other.py", "x = 2\n")
    _write(repo, "benchbox/core/__init__.py", "x = 2\n")
    _write(repo, "docs/guide.md", "# changed\n")
    _commit_all(repo)

    assert pt.map_tests(repo, pt.changed_paths(repo, "origin/develop")) == []


def test_uncommitted_and_untracked_changes_are_included(repo: Path) -> None:
    _write(repo, "benchbox/core/engine.py", "x = 3\n")
    _write(repo, "tests/unit/test_new.py")
    _git(repo, "add", "tests/unit/test_new.py")
    _write(repo, "scripts/untracked.py")

    paths = pt.changed_paths(repo, "origin/develop")

    assert paths == ["benchbox/core/engine.py", "scripts/untracked.py", "tests/unit/test_new.py"]
    assert pt.changed_python(repo, paths) == paths


def test_deleted_source_still_selects_its_remaining_tests(repo: Path) -> None:
    (repo / "benchbox/core/engine.py").unlink()
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert paths == ["benchbox/core/engine.py"]
    assert pt.changed_python(repo, paths) == []
    assert pt.map_tests(repo, paths) == ["tests/integration/test_engine.py", "tests/unit/core/test_engine.py"]


def test_deleted_test_file_is_not_selected(repo: Path) -> None:
    (repo / "tests/unit/test_unrelated.py").unlink()
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert paths == ["tests/unit/test_unrelated.py"]
    assert pt.map_tests(repo, paths) == []


def test_renamed_source_keeps_the_old_path_for_test_mapping(repo: Path) -> None:
    _git(repo, "mv", "benchbox/core/engine.py", "benchbox/core/motor.py")
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert paths == ["benchbox/core/engine.py", "benchbox/core/motor.py"]
    assert pt.map_tests(repo, paths) == ["tests/integration/test_engine.py", "tests/unit/core/test_engine.py"]


def test_project_scripts_module_maps_to_its_test(repo: Path) -> None:
    _write(repo, "_project/scripts/audit.py")
    _write(repo, "tests/unit/scripts/test_audit.py")
    _commit_all(repo)
    _write(repo, "_project/scripts/audit.py", "x = 2\n")

    assert pt.map_tests(repo, pt.changed_paths(repo, "origin/develop")) == ["tests/unit/scripts/test_audit.py"]


def test_cli_prints_selection_and_reports_missing_base(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "benchbox/core/engine.py", "x = 2\n")
    _commit_all(repo)

    assert pt.main(["python", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.split() == ["benchbox/core/engine.py"]
    assert pt.main(["tests", "--repo-root", str(repo), "--base-ref", "origin/missing"]) == 2


def test_a_test_edited_in_place_is_read_again(repo: Path) -> None:
    _write(repo, "tests/unit/test_later.py", "x = 1\n")

    assert "tests/unit/test_later.py" not in pt.map_tests(repo, ["benchbox/core/engine.py"])

    _write(repo, "tests/unit/test_later.py", "from benchbox.core import engine\n")

    assert "tests/unit/test_later.py" in pt.map_tests(repo, ["benchbox/core/engine.py"])


def test_changed_test_helper_selects_the_tests_that_import_it(repo: Path) -> None:
    _write(repo, "tests/fixtures/helpers.py")
    _write(repo, "tests/fixtures/__init__.py", "")
    _write(repo, "tests/unit/test_absolute.py", "from tests.fixtures.helpers import x\n")
    _write(repo, "tests/unit/test_package.py", "from tests.fixtures import helpers\n")
    _write(repo, "tests/fixtures/test_relative.py", "from .helpers import x\n")
    _commit_all(repo, "helpers")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "tests/fixtures/helpers.py", "x = 2\n")
    _write(repo, "tests/fixtures/__init__.py", "y = 1\n")

    assert pt.map_tests(repo, pt.changed_paths(repo, "origin/develop")) == [
        "tests/fixtures/test_relative.py",
        "tests/unit/test_absolute.py",
        "tests/unit/test_package.py",
    ]


def test_changed_conftest_selects_its_subtree_up_to_the_limit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, "tests/unit/core/conftest.py")
    _write(repo, "tests/conftest.py")

    assert pt.map_tests(repo, ["tests/unit/core/conftest.py"]) == ["tests/unit/core/test_engine.py"]
    monkeypatch.setattr(pt, "CONFTEST_SUBTREE_LIMIT", 1)
    assert pt.map_tests(repo, ["tests/conftest.py"]) == []


def test_platform_source_selects_its_smoke_tests_and_guards(repo: Path) -> None:
    for path in (
        "tests/integration/platforms/test_clickhouse_smoke.py",
        "tests/integration/platforms/test_lakesail_stub_smoke.py",
        "tests/integration/platforms/test_local_platforms_smoke.py",
        "tests/system/test_module_size_thresholds.py",
        "tests/uat/test_connection_registry_drift.py",
    ):
        _write(repo, path)

    assert pt.map_tests(repo, ["benchbox/platforms/clickhouse/adapter.py", "benchbox/platforms/lakesail.py"]) == [
        "tests/integration/platforms/test_clickhouse_smoke.py",
        "tests/integration/platforms/test_lakesail_stub_smoke.py",
        "tests/system/test_module_size_thresholds.py",
        "tests/uat/test_connection_registry_drift.py",
    ]
    assert pt.map_tests(repo, ["benchbox/platforms/base/adapter.py"]) == [
        "tests/integration/platforms/test_local_platforms_smoke.py",
        "tests/system/test_module_size_thresholds.py",
        "tests/uat/test_connection_registry_drift.py",
    ]
    assert pt.map_tests(repo, ["scripts/tool.py"]) == ["tests/unit/test_tool.py"]


def test_any_benchbox_source_change_selects_the_path_scanning_guards(repo: Path) -> None:
    guards = [
        "tests/unit/cli/test_output_control_static.py",
        "tests/unit/cli/test_shipped_docs_urls.py",
        "tests/unit/core/tpcdi/test_tpcdi_no_values_row_source.py",
        "tests/unit/platforms/test_credential_error_messages.py",
    ]
    for path in guards:
        _write(repo, path)

    assert pt.map_tests(repo, ["benchbox/core/equivalence/cross_surface.py"]) == guards


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "CONTRIBUTING.md",
        "docs/README.md",
        "docs/publish-allowlist.txt",
        "examples/quickstart.py",
        "examples/notes.md",
        "docker/velox/README.md",
        "results-data/README.md",
        "quality/docs-ownership.json",
    ],
)
def test_link_surface_changes_select_the_shipped_docs_url_test(repo: Path, path: str) -> None:
    _write(repo, "tests/unit/cli/test_shipped_docs_urls.py")

    assert pt.map_tests(repo, [path]) == ["tests/unit/cli/test_shipped_docs_urls.py"]


def test_unrelated_documents_do_not_select_the_shipped_docs_url_test(repo: Path) -> None:
    _write(repo, "tests/unit/cli/test_shipped_docs_urls.py")

    assert pt.map_tests(repo, ["AGENTS.md", "landing/index.html"]) == []


def test_source_guard_tests_exist() -> None:
    root = SCRIPT.parents[2]
    missing = [test for tests in pt.SOURCE_GUARD_TESTS.values() for test in tests if not (root / test).is_file()]

    assert missing == []


@pytest.mark.parametrize(
    "path",
    [
        "scripts/theseus_cli.py",
        "_project/scripts/theseus_bootstrap.py",
        "_project/scripts/soundness_paths.py",
        ".github/theseus-lock.json",
        "_project/scripts/soundness_merge_digest.py",
        "scripts/pr_arm.py",
        "scripts/pr_landing.py",
        "tests/fixtures/review_candidates/omp_candidate/manifest.json",
        ".github/workflows/review-verdict.yml",
        ".github/workflows/review-gate.yml",
        ".github/review.yml",
        ".github/review-omp-config.yml",
    ],
)
def test_a_review_change_selects_every_consumer_test(path: str) -> None:
    selected = pt.map_tests(SCRIPT.parents[2], [path])

    assert set(pt.REVIEW_CONSUMER_TESTS) <= set(selected)


def test_platform_smoke_mapping_needs_the_whole_platform_name(repo: Path) -> None:
    for path in (
        "tests/integration/platforms/test_cloud_spark_smoke.py",
        "tests/integration/platforms/test_presto_smoke.py",
        "tests/integration/platforms/test_starrocks_smoke_resource_heavy.py",
    ):
        _write(repo, path)

    assert pt.map_tests(repo, ["benchbox/platforms/cloud_shared.py"]) == []
    assert pt.map_tests(repo, ["benchbox/platforms/presto_trino_utils.py", "benchbox/platforms/starrocks/x.py"]) == [
        "tests/integration/platforms/test_presto_smoke.py",
    ]


def test_workflow_change_selects_workflow_tests_and_tests_naming_the_file(repo: Path) -> None:
    _write(repo, "tests/unit/workflows/test_every_workflow.py")
    _write(repo, "tests/system/test_names_ci.py", "WORKFLOW = '.github/workflows/ci.yml'\n")
    _write(repo, "tests/system/test_names_bare.py", "NAME = 'ci.yml'\n")
    _write(repo, "tests/system/test_names_other.py", "NAME = 'foo-ci.yml'\n")
    _write(repo, "tests/system/test_names_suffix.py", "NAME = 'ci.yml.bak'\n")
    _write(repo, "tests/system/test_names_nothing.py", "NAME = 'unrelated'\n")

    assert pt.map_tests(repo, [".github/workflows/ci.yml"]) == [
        "tests/system/test_names_bare.py",
        "tests/system/test_names_ci.py",
        "tests/unit/workflows/test_every_workflow.py",
    ]


def _sparse_workflow(repo: Path) -> None:
    _write(
        repo,
        ".github/workflows/ci.yml",
        "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@x\n        with:\n"
        "          sparse-checkout: |\n            scripts/listed.py\n            data/table.json\n"
        "          sparse-checkout-cone-mode: false\n  b:\n    steps:\n      - uses: actions/checkout@x\n"
        "        with:\n          sparse-checkout: scripts/single.py\n",
    )
    _write(repo, "tests/unit/workflows/test_guards_sparse_checkout.py")
    _write(repo, "tests/system/test_names_ci.py", "WORKFLOW = '.github/workflows/ci.yml'\n")
    _write(repo, "scripts/listed.py", "import helper_mod\n")
    _write(repo, "scripts/single.py")
    _write(repo, "scripts/helper_mod.py")
    _write(repo, "scripts/unlisted.py")
    _commit_all(repo, "sparse")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")


SPARSE_SELECTION = [
    "tests/system/test_names_ci.py",
    "tests/unit/workflows/test_guards_sparse_checkout.py",
]


@pytest.mark.parametrize("path", ["scripts/listed.py", "data/table.json", "scripts/single.py"])
def test_a_path_named_in_a_workflow_sparse_checkout_selects_the_tests_guarding_that_workflow(
    repo: Path, path: str
) -> None:
    _sparse_workflow(repo)
    assert pt.map_tests(repo, [path]) == SPARSE_SELECTION


def test_a_module_imported_by_a_sparse_checkout_file_selects_the_tests_guarding_that_workflow(repo: Path) -> None:
    _sparse_workflow(repo)
    assert pt.map_tests(repo, ["scripts/helper_mod.py"]) == SPARSE_SELECTION


def test_a_path_outside_every_sparse_checkout_selects_no_workflow_tests(repo: Path) -> None:
    _sparse_workflow(repo)
    assert pt.map_tests(repo, ["scripts/unlisted.py"]) == []


def test_changing_an_unlisted_module_that_a_sparse_checkout_file_imports_selects_the_guarding_tests_through_the_cli(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _sparse_workflow(repo)
    _write(repo, "scripts/listed.py", "import helper_mod\nimport unlisted\n")
    _commit_all(repo, "listed file imports the unlisted module")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "scripts/unlisted.py", "y = 3\n")
    _commit_all(repo, "change only the unlisted module")
    assert pt.main(["tests", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.split() == SPARSE_SELECTION


@pytest.mark.parametrize("path", ["data/fixtures/one.json", "data/fixtures/nested/two.json", "docs/notes/a.md"])
def test_a_directory_or_glob_entry_in_a_sparse_checkout_list_selects_the_guarding_tests(repo: Path, path: str) -> None:
    _sparse_workflow(repo)
    workflow = repo / ".github/workflows/ci.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace(
            "            data/table.json\n",
            "            data/table.json\n            data/fixtures/\n            docs/notes/*.md\n",
        ),
        encoding="utf-8",
    )
    assert pt.map_tests(repo, [path]) == SPARSE_SELECTION


def test_a_path_beside_a_sparse_checkout_directory_entry_is_not_selected(repo: Path) -> None:
    _sparse_workflow(repo)
    workflow = repo / ".github/workflows/ci.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace(
            "            data/table.json\n", "            data/table.json\n            data/fixtures/\n"
        ),
        encoding="utf-8",
    )
    assert pt.map_tests(repo, ["data/fixtures_other/one.json"]) == []


def test_composite_action_change_selects_workflow_tests_and_tests_naming_the_action(repo: Path) -> None:
    _write(repo, "tests/unit/workflows/test_every_workflow.py")
    _write(repo, "tests/system/test_uses_action.py", "USES = './.github/actions/setup-env'\n")
    _write(repo, "tests/system/test_uses_longer_action.py", "USES = './.github/actions/setup-env-extra'\n")
    _write(repo, "tests/system/test_uses_nothing.py", "USES = 'other'\n")

    assert pt.map_tests(repo, [".github/actions/setup-env/action.yml"]) == [
        "tests/system/test_uses_action.py",
        "tests/unit/workflows/test_every_workflow.py",
    ]


def test_python_file_in_a_composite_action_selects_workflow_tests(repo: Path) -> None:
    _write(repo, "tests/unit/workflows/test_every_workflow.py")
    _write(repo, "tests/system/test_uses_action.py", "USES = './.github/actions/setup-env'\n")

    assert pt.map_tests(repo, [".github/actions/setup-env/resolve.py"]) == [
        "tests/system/test_uses_action.py",
        "tests/unit/workflows/test_every_workflow.py",
    ]


def test_review_workflow_change_still_selects_the_consumer_tests(repo: Path) -> None:
    for test in pt.REVIEW_CONSUMER_TESTS:
        _write(repo, test)
    _write(repo, "tests/unit/workflows/test_every_workflow.py")

    assert set(pt.REVIEW_CONSUMER_TESTS) <= set(pt.map_tests(repo, [".github/workflows/review-gate.yml"]))


def test_changed_test_package_init_selects_its_package_and_importers(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(repo, "tests/fixtures/__init__.py", "")
    _write(repo, "tests/fixtures/test_inside.py")
    _write(repo, "tests/unit/test_user.py", "from tests.fixtures import data\n")

    assert pt.map_tests(repo, ["tests/fixtures/__init__.py"]) == [
        "tests/fixtures/test_inside.py",
        "tests/unit/test_user.py",
    ]
    monkeypatch.setattr(pt, "CONFTEST_SUBTREE_LIMIT", 0)
    assert pt.map_tests(repo, ["tests/fixtures/__init__.py"]) == []


def test_conftest_limit_matches_the_heavy_tier_carve_out() -> None:
    from scripts import heavy_tier_needed

    assert pt.CONFTEST_SUBTREE_LIMIT == heavy_tier_needed.BROAD_CONFTEST_MODULES


def test_source_change_selects_tests_that_import_the_module(repo: Path) -> None:
    _write(repo, "tests/unit/test_via_import.py", "from benchbox.core import engine\n")
    _write(repo, "tests/unit/test_via_dotted.py", "import benchbox.core.engine as e\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "importers")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "benchbox/core/engine.py", "x = 2\n")
    _commit_all(repo)

    selected = pt.map_tests(repo, pt.changed_paths(repo, "origin/develop"))

    assert "tests/unit/test_via_import.py" in selected
    assert "tests/unit/test_via_dotted.py" in selected
    assert "tests/unit/test_unrelated.py" not in selected


def test_base_change_selects_test_benchbox_through_patched_subclass_module(repo: Path) -> None:
    _write(repo, "benchbox/base.py", "class BaseBenchmark:\n    pass\n")
    _write(
        repo,
        "benchbox/core/tpch.py",
        "from benchbox.base import BaseBenchmark\n\n\nclass TPCH(BaseBenchmark):\n    pass\n",
    )
    _write(repo, "benchbox/__init__.py", "from benchbox.core.tpch import TPCH\n")
    _write(
        repo,
        "tests/test_benchbox.py",
        "from unittest import mock\n\nfrom benchbox import TPCH\n\n\n"
        "def test_x():\n    with mock.patch('benchbox.core.tpch.TPCH.generate'):\n        pass\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "benchbox/base.py", "class BaseBenchmark:\n    x = 1\n")
    _commit_all(repo)

    selected = pt.map_tests(repo, pt.changed_paths(repo, "origin/develop"))

    assert selected == ["tests/test_benchbox.py"]


def test_importing_the_package_alone_does_not_select_for_a_submodule_change(repo: Path) -> None:
    _write(repo, "benchbox/__init__.py", "")
    _write(repo, "tests/unit/test_pkg.py", "import benchbox\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "pkg")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "benchbox/core/other.py", "x = 2\n")
    _commit_all(repo)

    assert pt.map_tests(repo, pt.changed_paths(repo, "origin/develop")) == []


def test_monkeypatch_setattr_target_selects_the_patching_test(repo: Path) -> None:
    _write(
        repo,
        "tests/unit/test_patcher.py",
        "def test_x(monkeypatch):\n    monkeypatch.setattr('benchbox.core.engine.run', None)\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "patcher")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "benchbox/core/engine.py", "x = 2\n")
    _commit_all(repo)

    assert "tests/unit/test_patcher.py" in pt.map_tests(repo, pt.changed_paths(repo, "origin/develop"))


def test_platform_branching_source_triggers_linux_run_of_mapped_tests(repo: Path) -> None:
    _write(repo, "benchbox/core/engine.py", "import sys\nIS_LINUX = sys.platform.startswith('linux')\n")
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert pt.linux_tests(repo, paths) == ["tests/integration/test_engine.py", "tests/unit/core/test_engine.py"]


def test_changed_test_with_platform_skip_triggers_linux_run(repo: Path) -> None:
    _write(
        repo,
        "tests/unit/test_unrelated.py",
        "import sys\nimport pytest\n\n@pytest.mark.skipif(sys.platform == 'win32', reason='posix')\ndef test_a():\n    pass\n",
    )
    _commit_all(repo)

    assert pt.linux_tests(repo, pt.changed_paths(repo, "origin/develop")) == ["tests/unit/test_unrelated.py"]


@pytest.mark.parametrize(
    "snippet", ["if os.name == 'nt':\n    pass\n", "x = platform.system()\n", "if IS_WINDOWS:\n    pass\n"]
)
def test_other_platform_branch_forms_trigger(repo: Path, snippet: str) -> None:
    _write(repo, "scripts/tool.py", snippet)
    _commit_all(repo)

    assert pt.linux_tests(repo, pt.changed_paths(repo, "origin/develop")) == ["tests/unit/test_tool.py"]


def test_change_without_platform_branching_does_not_trigger_linux_run(repo: Path) -> None:
    _write(repo, "benchbox/core/engine.py", "x = 2\n")
    _write(repo, "tests/unit/test_unrelated.py", "y = 2\n")
    _write(repo, "docs/guide.md", "sys.platform in prose\n")
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert pt.map_tests(repo, paths)
    assert pt.linux_tests(repo, paths) == []


def test_untouched_platform_branching_file_does_not_trigger(repo: Path) -> None:
    _write(repo, "benchbox/platforms/other.py", "import sys\nIS_LINUX = sys.platform == 'linux'\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _write(repo, "benchbox/core/engine.py", "x = 2\n")
    _commit_all(repo)

    assert pt.linux_tests(repo, pt.changed_paths(repo, "origin/develop")) == []


def test_linux_kind_cli_prints_tests_only_when_triggered(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "scripts/tool.py", "import sys\nx = sys.platform\n")
    _commit_all(repo)

    assert pt.main(["linux", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.split() == ["tests/unit/test_tool.py"]


@pytest.mark.parametrize("path", ["scripts/worktree_lifecycle.sh", "make/worktrees.mk", "Makefile"])
def test_worktree_shell_and_make_paths_select_the_worktree_tests(repo: Path, path: str) -> None:
    selected = pt.map_tests(repo, [path])

    assert "tests/unit/scripts/test_worktree_create_linked.py" in selected
    assert "tests/integration/worktree/test_worktree_lifecycle_metadata.py" in selected


@pytest.mark.parametrize("path", ["make/worktrees.mk", "Makefile"])
def test_make_paths_select_the_make_interface_tests(repo: Path, path: str) -> None:
    assert "tests/unit/scripts/test_check_make_targets.py" in pt.map_tests(repo, [path])


def test_make_path_selection_reaches_the_cli_through_a_git_diff(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "make/worktrees.mk", "worktree-create:\n")
    _commit_all(repo)

    assert pt.main(["tests", "--repo-root", str(repo)]) == 0
    assert "tests/unit/scripts/test_worktree_create_linked.py" in capsys.readouterr().out.split()


def test_unmapped_non_python_path_still_selects_nothing(repo: Path) -> None:
    assert pt.map_tests(repo, ["make/other.mk", "scripts/other.sh"]) == []


def test_non_python_test_map_entries_name_existing_tests() -> None:
    root = SCRIPT.parents[2]
    missing = [test for tests in pt.EXTRA_TEST_MAP.values() for test in tests if not (root / test).is_file()]

    assert missing == []


LEDGER_TEST = "tests/unit/test_ledger_coverage.py"


def _with_ledger_test(repo: Path, *files: str) -> None:
    _git(repo, "checkout", "main")
    _write(repo, LEDGER_TEST)
    for rel in files:
        _write(repo, rel)
    _commit_all(repo, "base")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _git(repo, "checkout", "feature")
    _git(repo, "reset", "--hard", "main")


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/batch-loop-e2e.yml",
        "scripts/new_tool.py",
        "_project/scripts/new_audit.py",
        "_project/scripts/pyproject.toml",
        "tests/unit/workflows/test_new_workflow.py",
        "tests/unit/scripts/nested/test_new_script.py",
        "tests/unit/release/test_new_release.py",
        "tests/unit/test_auto_merge_new.py",
        "tests/unit/test_release_new.py",
        ".pre-commit-config.yaml",
        pt.LEDGER_DOCUMENT,
    ],
)
def test_a_ledger_governed_path_selects_the_ledger_coverage_test(repo: Path, path: str) -> None:
    _with_ledger_test(repo)
    _write(repo, path, "changed: 1\n")
    _commit_all(repo)

    selected = pt.map_tests(repo, pt.changed_paths(repo, "origin/develop"))

    assert LEDGER_TEST in selected


@pytest.mark.parametrize(
    "path",
    [
        "tests/unit/workflows/test_gone.py",
        "tests/unit/scripts/test_gone.py",
        "tests/unit/release/test_gone.py",
        "tests/unit/test_auto_merge_gone.py",
        ".github/workflows/gone.yml",
        "scripts/gone.py",
    ],
)
def test_a_deleted_ledger_governed_file_selects_the_ledger_coverage_test(repo: Path, path: str) -> None:
    _with_ledger_test(repo, path)
    (repo / path).unlink()
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert paths == [path]
    assert pt.map_tests(repo, paths) == [LEDGER_TEST]


@pytest.mark.parametrize("old", ["scripts/old_tool.py", "tests/unit/scripts/test_old.py"])
def test_a_renamed_ledger_governed_file_selects_the_ledger_coverage_test(repo: Path, old: str) -> None:
    _with_ledger_test(repo, old)
    new = old.replace("old", "new")
    _git(repo, "mv", old, new)
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert paths == sorted([old, new])
    assert LEDGER_TEST in pt.map_tests(repo, paths)


@pytest.mark.parametrize(
    "path",
    [
        "benchbox/core/foo.py",
        "tests/unit/core/test_foo.py",
        "tests/unit/test_unrelated.py",
        "tests/unit/test_auto.py",
        "benchbox/data/sample.csv",
        "scripts/sub/helper.py",
        ".github/workflows/sub/ci.yml",
        ".github/workflows/ci.yaml",
    ],
)
def test_an_ungoverned_path_does_not_select_the_ledger_coverage_test(repo: Path, path: str) -> None:
    _with_ledger_test(repo)
    _write(repo, path, "changed: 1\n")
    _commit_all(repo)

    assert LEDGER_TEST not in pt.map_tests(repo, pt.changed_paths(repo, "origin/develop"))


def test_the_cli_selects_the_ledger_coverage_test_for_a_new_workflow(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _with_ledger_test(repo)
    _write(repo, ".github/workflows/batch-loop-e2e.yml", "name: e2e\n")
    _commit_all(repo)

    assert pt.main(["tests", "--repo-root", str(repo)]) == 0
    assert LEDGER_TEST in capsys.readouterr().out.split()


def test_the_ledger_coverage_test_exists() -> None:
    assert (SCRIPT.parents[2] / pt.LEDGER_COVERAGE_TEST).is_file()


READERS_INDEX_TEST_FILE = "tests/unit/scripts/test_inert_paths.py"
READER_SOURCE = (
    "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[2]\n\n\n"
    'def test_reads() -> None:\n    assert (ROOT / "AGENTS.md").read_text(encoding="utf-8")\n'
)


def _with_reader_index(repo: Path, index: str) -> None:
    _git(repo, "checkout", "main")
    _write(repo, "AGENTS.md", "# agents\n")
    _write(repo, "tests/unit/test_reader.py", READER_SOURCE)
    _write(repo, READERS_INDEX_TEST_FILE)
    _write(repo, "_project/inert-doc-readers.json", index)
    _commit_all(repo, "readers")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    _git(repo, "checkout", "feature")
    _git(repo, "reset", "--hard", "main")


INDEX = '{"AGENTS.md": ["tests/unit/test_reader.py", "tests/unit/test_gone.py"]}\n'


def _preflight_tests(repo: Path) -> list[str]:
    return pt.map_tests(repo, pt.changed_paths(repo, "origin/develop"), doc_readers=True)


def test_a_changed_doc_selects_the_tests_that_read_it(repo: Path) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, "AGENTS.md", "# agents, edited\n")
    _commit_all(repo)

    paths = pt.changed_paths(repo, "origin/develop")

    assert pt.map_tests(repo, paths, doc_readers=True) == [pt.READERS_INDEX_TEST, "tests/unit/test_reader.py"]
    assert pt.map_tests(repo, paths) == []


def test_a_doc_with_no_recorded_reader_selects_nothing(repo: Path) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, "docs/guide.md", "# guide, edited\n")
    _commit_all(repo)

    assert _preflight_tests(repo) == []


@pytest.mark.parametrize("index", [None, "not json\n", "[]\n"])
def test_a_missing_or_malformed_reader_index_warns_and_selects_as_before(
    repo: Path, capsys: pytest.CaptureFixture[str], index: str | None
) -> None:
    if index is not None:
        _write(repo, "_project/inert-doc-readers.json", index)
    _write(repo, "docs/guide.md", "# guide, edited\n")
    _write(repo, "tests/unit/test_unrelated.py", "y = 2\n")
    _commit_all(repo)

    assert _preflight_tests(repo) == ["tests/unit/test_unrelated.py"]
    assert "_project/inert-doc-readers.json" in capsys.readouterr().err


def test_an_unusable_reader_index_selects_the_reader_index_check(repo: Path) -> None:
    _with_reader_index(repo, "not json\n")
    _write(repo, "tests/unit/test_unrelated.py", "y = 2\n")
    _commit_all(repo)

    assert _preflight_tests(repo) == sorted([pt.READERS_INDEX_TEST, "tests/unit/test_unrelated.py"])
    assert pt.map_tests(repo, [], doc_readers=True) == []


def test_a_test_that_stops_reading_a_doc_selects_the_reader_index_check(repo: Path) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, "tests/unit/test_reader.py", "def test_reads() -> None:\n    assert True\n")
    _commit_all(repo)

    selected = _preflight_tests(repo)

    assert pt.READERS_INDEX_TEST in selected


def test_a_test_that_starts_reading_a_doc_selects_the_reader_index_check(repo: Path) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, "tests/unit/test_unrelated.py", READER_SOURCE)
    _commit_all(repo)

    assert pt.READERS_INDEX_TEST in _preflight_tests(repo)


def test_a_changed_module_selects_the_reader_index_check(repo: Path) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, "scripts/helper.py", 'PAGES = ("docs/agent/*.md",)\n')
    _commit_all(repo)

    assert pt.READERS_INDEX_TEST in _preflight_tests(repo)


@pytest.mark.parametrize("path", ["AGENTS.md", ".github/workflows/extra.yml", "make/extra.mk", "Makefile"])
def test_a_change_to_an_index_input_selects_the_reader_index_check(repo: Path, path: str) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, path, "# edited\n")
    _commit_all(repo)

    assert pt.READERS_INDEX_TEST in _preflight_tests(repo)


def test_a_prose_only_change_skips_the_reader_index_check(repo: Path) -> None:
    _with_reader_index(repo, INDEX)
    _write(repo, "docs/guide.md", "# guide, edited\n")
    _commit_all(repo)

    assert pt.READERS_INDEX_TEST not in _preflight_tests(repo)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["benchbox/core/engine.py"], ["docs-reference-inventory", "project-references"]),
        (["AGENTS.md"], ["docs-reference-inventory", "project-references"]),
        (["Makefile"], ["docs-reference-inventory", "project-references"]),
        (["benchbox/_vendor/archive.whl.zip"], ["docs-reference-inventory", "project-references"]),
        (["docs/internal/new.md"], ["docs-reference-inventory", "project-references", "docs-ownership"]),
        (["docs/operations/table.tsv"], ["docs-reference-inventory", "project-references", "docs-ownership"]),
        (["README.md"], ["docs-reference-inventory", "project-references", "docs-ownership"]),
        (["quality/docs-ownership.json"], ["docs-reference-inventory", "project-references", "docs-ownership"]),
        ([], []),
    ],
)
def test_guards_follow_the_kind_of_changed_path(paths: list[str], expected: list[str]) -> None:
    assert pt.guards(paths) == expected


def test_guard_selection_reaches_the_cli_through_a_git_diff(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "docs/internal/new.md", "# new\n")
    _commit_all(repo)

    assert pt.main(["guards", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.split() == ["docs-reference-inventory", "project-references", "docs-ownership"]


def test_source_and_test_changes_select_the_medium_sibling_of_a_test_module(repo: Path) -> None:
    _write(repo, "tests/unit/test_tool_medium.py")

    assert pt.map_tests(repo, ["scripts/tool.py"]) == ["tests/unit/test_tool.py", "tests/unit/test_tool_medium.py"]
    assert pt.map_tests(repo, ["tests/unit/test_tool.py"]) == [
        "tests/unit/test_tool.py",
        "tests/unit/test_tool_medium.py",
    ]
    assert pt.map_tests(repo, ["tests/unit/test_unrelated.py"]) == ["tests/unit/test_unrelated.py"]
