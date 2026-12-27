from __future__ import annotations

import hashlib
import json
import os
import stat
import sys

import pytest

from scripts.validate_submission import corpus_permit_rejections, main

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _rejects(changed_paths: list[str]) -> list[str]:
    return corpus_permit_rejections(changed_paths)


def test_allows_primary_bundle_at_root(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / "bundle.json").write_text("{}")
    monkeypatch.chdir(tmp_path)

    assert _rejects(["results-data/bundles/bundle.json"]) == []


def test_allows_bundle_in_subdir(tmp_path, monkeypatch) -> None:
    (tmp_path / "results-data" / "bundles" / "vendor").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / "vendor" / "v.json").write_text("{}")
    monkeypatch.chdir(tmp_path)

    assert _rejects(["results-data/bundles/vendor/v.json"]) == []


@pytest.mark.parametrize(
    "name",
    [
        "b.plans.json",
        "b.tuning.json",
        "b.applied.json",
        "b.manifest.json",
        "submission-manifest.json",
        "corpus-inventory.json",
    ],
)
def test_allows_json_companion_and_manifest_types(name, tmp_path, monkeypatch) -> None:
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / name).write_text("{}")
    monkeypatch.chdir(tmp_path)

    assert _rejects([f"results-data/bundles/{name}"]) == []


@pytest.mark.parametrize(
    "path",
    [
        "results-data/bundles/trojan.yml",
        "results-data/bundles/evil.sh",
        "results-data/bundles/run.py",
        "results-data/bundles/pyproject.toml",
        "results-data/bundles/requirements.txt",
        "results-data/bundles/README.md",
        "results-data/bundles/noext",
    ],
)
def test_rejects_non_json_data_files(path, tmp_path, monkeypatch) -> None:
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / path.rsplit("/", 1)[-1]).write_text("x")
    monkeypatch.chdir(tmp_path)

    assert any("only supported corpus data files" in reason for reason in _rejects([path]))


@pytest.mark.parametrize(
    "name",
    ["package.json", "package-lock.json", "tsconfig.json", "npm-shrinkwrap.json", "composer.json"],
)
def test_rejects_json_named_non_data_manifest(name, tmp_path, monkeypatch) -> None:
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / name).write_text("{}")
    monkeypatch.chdir(tmp_path)

    assert any("only supported corpus data files" in reason for reason in _rejects([f"results-data/bundles/{name}"]))


def test_rejects_symlink(tmp_path, monkeypatch) -> None:
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    target = tmp_path / "outside.json"
    target.write_text("{}")
    (bundles / "link.json").symlink_to(target)
    monkeypatch.chdir(tmp_path)

    assert any("symlinks are not allowed" in reason for reason in _rejects(["results-data/bundles/link.json"]))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no POSIX executable bit")
def test_rejects_executable_json(tmp_path, monkeypatch) -> None:
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    path = bundles / "evil.json"
    path.write_text("{}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.chdir(tmp_path)

    assert any("executable file is not allowed" in reason for reason in _rejects(["results-data/bundles/evil.json"]))


@pytest.mark.parametrize(
    "path",
    [
        "results-data/bundles/../escape.json",
        "results-data/bundles/../escape/../x.json",
        "../results-data/bundles/x.json",
        "/absolute/results-data/bundles/x.json",
        "results-data/bundles",
        "results-data/bundles/",
    ],
)
def test_rejects_or_skips_traversal_and_root(path, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)
    rejections = _rejects([path])
    if path in ("results-data/bundles", "results-data/bundles/"):
        assert rejections == []
    elif path.startswith("/"):
        assert any("absolute paths are not allowed" in reason for reason in rejections)
    else:
        assert any("path traversal is not allowed" in reason for reason in rejections)


def test_rejects_hidden_control_dir_under_corpus(tmp_path, monkeypatch) -> None:
    (tmp_path / "results-data" / "bundles" / ".github").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / ".github" / "x.json").write_text("{}")
    (tmp_path / "results-data" / "bundles" / ".hidden.json").write_text("{}")
    monkeypatch.chdir(tmp_path)

    assert any("hidden control" in r for r in _rejects(["results-data/bundles/.github/x.json"]))
    assert any("hidden control" in r for r in _rejects(["results-data/bundles/.hidden.json"]))


def test_ignores_paths_outside_corpus_root(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    os.makedirs(tmp_path / "results-data" / "other")
    os.makedirs(tmp_path / "scripts")
    (tmp_path / "results-data" / "other" / "x.yml").write_text("x")
    (tmp_path / "scripts" / "tool.py").write_text("x")

    assert _rejects(["results-data/other/x.yml", "scripts/tool.py"]) == []


def _write_changed_paths(tmp_path, lines: list[str]):
    path = tmp_path / "changed.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_cli_fails_when_corpus_changed_paths_rejected(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "bundle.json").write_text("{}")
    (bundles / "evil.sh").write_text("x")

    changed = _write_changed_paths(tmp_path, ["results-data/bundles/bundle.json", "results-data/bundles/evil.sh"])
    rc = main(["--corpus-changed-paths", changed])
    out = capsys.readouterr().out

    assert rc == 1
    assert "disallowed corpus path" in out


def test_cli_allows_only_supported_corpus_data(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "bundle.json").write_text("{}")
    (bundles / "bundle.plans.json").write_text("{}")

    changed = _write_changed_paths(
        tmp_path, ["results-data/bundles/bundle.json", "results-data/bundles/bundle.plans.json"]
    )
    rc = main(["--corpus-changed-paths", changed])

    assert rc == 0


def test_cli_corpus_gate_runs_without_bundle_paths(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)

    changed = _write_changed_paths(tmp_path, ["results-data/bundles/trojan.yml"])
    rc = main(["--corpus-changed-paths", changed])

    assert rc == 1
    assert "disallowed corpus path" in capsys.readouterr().out


@pytest.mark.parametrize("leftover", ["run.manifest.json", "run.PLANS.json", "run.override.json"])
def test_cli_fails_when_a_deleted_bundle_leaves_a_companion(tmp_path, monkeypatch, capsys, leftover: str) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles" / "tpch"
    bundles.mkdir(parents=True)
    (bundles / leftover).write_text("{}")

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/tpch/run.json"])
    rc = main(["--deleted-corpus-paths", deleted])

    assert rc == 1
    assert (
        f"results-data/bundles/tpch/{leftover}: deleting results-data/bundles/tpch/run.json" in capsys.readouterr().out
    )


def test_cli_allows_a_deletion_that_removes_every_companion(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "other.json").write_text("{}")
    (bundles / "other.manifest.json").write_text("{}")
    (bundles / "run-2.manifest.json").write_text("{}")

    deleted = _write_changed_paths(
        tmp_path, ["results-data/bundles/run.json", "results-data/bundles/run.manifest.json"]
    )

    assert main(["--deleted-corpus-paths", deleted]) == 0


def test_cli_allows_deleting_only_a_companion(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "run.json").write_text("{}")
    (bundles / "run.manifest.json").write_text("{}")

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/run.plans.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 0


def _write_legacy_manifest(directory, bundle_file: str, name: str = "submission-manifest.json") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps({"bundle_file": bundle_file}))


@pytest.mark.parametrize("name", ["submission-manifest.json", "Submission-Manifest.JSON"])
def test_cli_fails_when_a_deleted_bundle_leaves_its_legacy_manifest(tmp_path, monkeypatch, capsys, name: str) -> None:
    monkeypatch.chdir(tmp_path)
    _write_legacy_manifest(tmp_path / "results-data" / "bundles" / "tpch", "run.json", name)

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/tpch/run.json"])
    rc = main(["--deleted-corpus-paths", deleted])

    assert rc == 1
    assert f"tpch/{name}: deleting results-data/bundles/tpch/run.json" in capsys.readouterr().out


@pytest.mark.parametrize("content", ['{"bundle_file": "other.json"}', "not json", "[]"])
def test_cli_allows_deleting_a_bundle_the_legacy_manifest_does_not_reference(tmp_path, monkeypatch, content) -> None:
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "results-data" / "bundles" / "tpch"
    directory.mkdir(parents=True)
    (directory / "submission-manifest.json").write_text(content)

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/tpch/run.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 0


def test_cli_ignores_a_legacy_manifest_in_another_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_legacy_manifest(tmp_path / "results-data" / "bundles" / "ssb", "run.json")

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/tpch/run.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 0


@pytest.mark.parametrize("name", ["submission-manifest.json", "corpus-inventory.json"])
def test_cli_deleting_a_metadata_file_is_not_a_bundle_deletion(tmp_path, monkeypatch, name: str) -> None:
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "results-data" / "bundles"
    _write_legacy_manifest(directory, "submission-manifest.json")
    (directory / f"{name[:-5]}.manifest.json").write_text("{}")

    deleted = _write_changed_paths(tmp_path, [f"results-data/bundles/{name}"])

    assert main(["--deleted-corpus-paths", deleted]) == 0


def test_cli_refuses_an_added_bundle_without_a_manifest(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles" / "tpch" / "duckdb" / "sf1"
    bundles.mkdir(parents=True)
    (bundles / "run.json").write_text("{}")
    (bundles / "run.plans.json").write_text("{}")

    added = _write_changed_paths(
        tmp_path,
        ["results-data/bundles/tpch/duckdb/sf1/run.json", "results-data/bundles/tpch/duckdb/sf1/run.plans.json"],
    )
    rc = main(["--added-corpus-paths", added])

    assert rc == 1
    out = capsys.readouterr().out
    assert "results-data/bundles/tpch/duckdb/sf1/run.json: a newly added bundle requires" in out
    assert "run.plans.json:" not in out


def test_cli_allows_an_added_bundle_with_its_manifest(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "run.json").write_text("{}")
    (bundles / "run.manifest.json").write_text("{}")

    added = _write_changed_paths(tmp_path, ["results-data/bundles/run.json", "results-data/bundles/run.manifest.json"])

    assert main(["--added-corpus-paths", added]) == 0


def test_cli_refuses_an_added_bundle_whose_manifest_name_differs_in_case(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "run.json").write_text("{}")
    (bundles / "run.MANIFEST.json").write_text("{}")

    added = _write_changed_paths(tmp_path, ["results-data/bundles/run.json", "results-data/bundles/run.MANIFEST.json"])

    assert main(["--added-corpus-paths", added]) == 1
    assert "results-data/bundles/run.json: a newly added bundle requires" in capsys.readouterr().out


def test_cli_does_not_require_a_manifest_for_a_modified_existing_bundle(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "old.json").write_text("{}")

    modified = _write_changed_paths(tmp_path, ["results-data/bundles/old.json"])
    no_additions = tmp_path / "added.txt"
    no_additions.write_text("")

    assert main(["--corpus-changed-paths", modified, "--added-corpus-paths", str(no_additions)]) == 0


@pytest.mark.parametrize("name", ["submission-manifest.json", "corpus-inventory.json"])
def test_cli_added_metadata_files_need_no_manifest(tmp_path, monkeypatch, name: str) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "results-data" / "bundles").mkdir(parents=True)
    (tmp_path / "results-data" / "bundles" / name).write_text("{}")

    added = _write_changed_paths(tmp_path, [f"results-data/bundles/{name}"])

    assert main(["--added-corpus-paths", added]) == 0


@pytest.mark.parametrize("suffix", [".manifest.json", ".plans.json", ".tuning.json", ".applied.json", ".override.json"])
def test_cli_requires_deleting_every_companion_suffix(tmp_path, monkeypatch, capsys, suffix: str) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / f"gone{suffix}").write_text("{}")

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/gone.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 1
    assert f"results-data/bundles/gone{suffix}: deleting" in capsys.readouterr().out


def _published_bundle(bundles) -> dict:
    bundles.mkdir(parents=True)
    (bundles / "run.json").write_text("{}")
    (bundles / "run.plans.json").write_text('{"queries": {}}')
    manifest = {
        "bundle_file": "run.json",
        "bundle_hash": hashlib.sha256(b"{}").hexdigest(),
        "companion_hashes": {"run.plans.json": hashlib.sha256(b'{"queries": {}}').hexdigest()},
    }
    (bundles / "run.manifest.json").write_text(json.dumps(manifest))
    return manifest


@pytest.mark.parametrize("touched", ["run.plans.json", "run.manifest.json"])
@pytest.mark.parametrize(
    ("change", "expected"),
    [("none", 0), ("edit", 1), ("delist", 1), ("delete", 1), ("recut", 0), ("withdraw", 0)],
)
def test_cli_binds_changed_plans_to_the_manifest(
    tmp_path, monkeypatch, change: str, expected: int, touched: str
) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    manifest = _published_bundle(bundles)
    plans = bundles / "run.plans.json"
    if change in ("edit", "delist", "recut"):
        plans.write_text('{"queries": {"1": {}}}')
    if change in ("delete", "withdraw"):
        plans.unlink()
    if change == "recut":
        manifest["companion_hashes"] = {plans.name: hashlib.sha256(plans.read_bytes()).hexdigest()}
    if change in ("delist", "withdraw"):
        manifest["companion_hashes"] = {}
    (bundles / "run.manifest.json").write_text(json.dumps(manifest))

    changed = _write_changed_paths(tmp_path, [f"results-data/bundles/{touched}"])

    assert main(["--companion-paths", changed]) == expected


@pytest.mark.parametrize("suffix", [".tuning.json", ".applied.json"])
def test_cli_refuses_an_unrecorded_companion(tmp_path, monkeypatch, suffix: str) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    _published_bundle(bundles)
    (bundles / f"run{suffix}").write_text("{}")

    changed = _write_changed_paths(tmp_path, [f"results-data/bundles/run{suffix}"])

    assert main(["--companion-paths", changed]) == 1


def test_cli_does_not_match_a_differently_cased_stem(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / "GONE.MANIFEST.JSON").write_text("{}")

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/gone.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 0


@pytest.mark.parametrize(
    "stem",
    [
        "café",
        pytest.param(
            "foo\\bar",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="a backslash is a path separator on Windows"),
        ),
    ],
)
def test_cli_matches_unusual_stems(tmp_path, monkeypatch, capsys, stem: str) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    (bundles / f"{stem}.manifest.json").write_text("{}")

    deleted = _write_changed_paths(tmp_path, [f"results-data/bundles/{stem}.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 1
    assert f"{stem}.manifest.json" in capsys.readouterr().out


def test_cli_finds_a_companion_among_many_surviving_files(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    bundles = tmp_path / "results-data" / "bundles"
    bundles.mkdir(parents=True)
    for index in range(500):
        (bundles / f"other-{index}.json").write_text("{}")
    (bundles / "gone.manifest.json").write_text("{}")

    deleted = _write_changed_paths(tmp_path, ["results-data/bundles/gone.json"])

    assert main(["--deleted-corpus-paths", deleted]) == 1
    assert "gone.manifest.json" in capsys.readouterr().out


def test_cli_allows_deleting_a_bundle_together_with_its_legacy_manifest(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "results-data" / "bundles" / "tpch").mkdir(parents=True)

    deleted = _write_changed_paths(
        tmp_path,
        ["results-data/bundles/tpch/run.json", "results-data/bundles/tpch/submission-manifest.json"],
    )

    assert main(["--deleted-corpus-paths", deleted]) == 0
