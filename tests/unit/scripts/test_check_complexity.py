from __future__ import annotations

import importlib.util
import subprocess
import sys
import tomllib
from datetime import date
from pathlib import Path

import pytest

import scripts.check_make_targets as make_targets

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "_project" / "scripts" / "check_complexity.py"
PYPROJECT = REPO_ROOT / "pyproject.toml"
PR_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_complexity_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_config(tmp_path: Path, exclusion: str = "") -> Path:
    config = tmp_path / "pyproject.toml"
    exclusions_value = "" if exclusion else "exclusions = []\n"
    config.write_text(
        """
[tool.benchbox.complexity]
max_complexity = 20
warn_complexity = 12
max_exception_days = 90
""".strip()
        + "\n"
        + exclusions_value
        + exclusion,
        encoding="utf-8",
    )
    return config


def _args(module, config: Path, *extra: str):
    return module.parse_args(["--pyproject", str(config), *extra])


def _scan(module, *violations):
    return module.RuffScan(violations=tuple(violations))


def test_isolated_measurement_ignores_project_c901_per_file_ignore(tmp_path: Path, monkeypatch) -> None:
    module = _load_module()
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.ruff.lint.per-file-ignores]
"sample.py" = ["C901"]
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "sample.py").write_text(
        """
def still_measured(value: int) -> int:
    if value > 2:
        return 2
    if value > 1:
        return 1
    return 0
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    scan = module._run_ruff("sample.py")

    assert scan.error is None
    assert [(item.func, item.score) for item in scan.violations] == [("still_measured", 3)]


def test_scanner_rejects_unparseable_diagnostic(monkeypatch) -> None:
    module = _load_module()
    result = subprocess.CompletedProcess(
        args=[],
        returncode=1,
        stdout="sample.py:1:1: C901 changed output\nFound 1 error.\n",
        stderr="",
    )
    monkeypatch.setattr(module.subprocess, "run", lambda *_args, **_kwargs: result)

    scan = module._run_ruff("benchbox")

    assert scan.violations == ()
    assert "unparseable stdout" in scan.error


def test_scanner_rejects_summary_count_mismatch(monkeypatch) -> None:
    module = _load_module()
    result = subprocess.CompletedProcess(
        args=[],
        returncode=1,
        stdout="sample.py:1:1: C901 `example` is too complex (3 > 1)\nFound 2 errors.\n",
        stderr="",
    )
    monkeypatch.setattr(module.subprocess, "run", lambda *_args, **_kwargs: result)

    scan = module._run_ruff("benchbox")

    assert scan.violations == ()
    assert "summary/count mismatch: summary=2, parsed=1" in scan.error


def test_scanner_preserves_valid_return_zero_behavior(monkeypatch) -> None:
    module = _load_module()
    result = subprocess.CompletedProcess(args=[], returncode=0, stdout="All checks passed!\n", stderr="")
    monkeypatch.setattr(module.subprocess, "run", lambda *_args, **_kwargs: result)

    scan = module._run_ruff("benchbox")

    assert scan.error is None
    assert scan.violations == ()


def test_advisory_scores_remain_visible_and_hard_scores_fail(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = _write_config(tmp_path)
    monkeypatch.setattr(
        module,
        "_run_ruff",
        lambda _root: _scan(
            module,
            module.Violation("benchbox/example.py", 10, "advisory", 12),
            module.Violation("benchbox/example.py", 20, "hard", 21),
        ),
    )

    assert module.run(_args(module, config), today=date(2026, 8, 8)) == 1
    output = capsys.readouterr().out
    assert "Advisory (12 <= CC <= 20): 1" in output
    assert "Hard failures (CC > 20): 1" in output


def test_top_zero_prints_an_empty_top_table(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = _write_config(tmp_path)
    monkeypatch.setattr(
        module,
        "_run_ruff",
        lambda _root: _scan(module, module.Violation("benchbox/example.py", 10, "advisory", 12)),
    )

    assert module.run(_args(module, config, "--top", "0"), today=date(2026, 8, 8)) == 0
    output = capsys.readouterr().out
    assert "Top 0 most complex functions:" in output
    assert "Per-module summary:" in output
    assert "Total functions measured (CC > 1): 1" in output


def test_main_with_an_explicit_empty_argv_ignores_process_argv(monkeypatch) -> None:
    module = _load_module()
    captured = []
    monkeypatch.setattr(module, "run", lambda args: captured.append(args) or 0)
    monkeypatch.setattr(sys, "argv", ["check_complexity.py", "--not-a-complexity-option", "-k", "selector"])

    assert module.main([]) == 0
    assert captured[0].top == 20
    assert captured[0].no_fail is False


def test_main_without_argv_reads_process_argv(monkeypatch) -> None:
    module = _load_module()
    captured = []
    monkeypatch.setattr(module, "run", lambda args: captured.append(args) or 0)
    monkeypatch.setattr(sys, "argv", ["check_complexity.py", "--top", "3", "--no-fail"])

    assert module.main() == 0
    assert captured[0].top == 3
    assert captured[0].no_fail is True


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (None, "authoritative policy file is missing"),
        ("[tool.other]\nvalue = 1\n", "missing table [tool.benchbox.complexity]"),
        ("[tool.benchbox]\ncomplexity = 'not-a-table'\n", "must define [tool.benchbox.complexity] as a table"),
        ("[tool.benchbox.complexity\n", "cannot read authoritative policy file"),
    ],
)
def test_missing_or_malformed_policy_fails_before_measurement(
    tmp_path: Path,
    monkeypatch,
    capsys,
    contents: str | None,
    message: str,
) -> None:
    module = _load_module()
    config = tmp_path / "pyproject.toml"
    if contents is not None:
        config.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(module, "_run_ruff", lambda _root: pytest.fail("invalid policy must fail before Ruff"))

    assert module.run(_args(module, config, "--max-complexity", "99"), today=date(2026, 8, 8)) == 1
    assert message in capsys.readouterr().out


def test_missing_exception_policy_key_fails_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = tmp_path / "pyproject.toml"
    config.write_text(
        """
[tool.benchbox.complexity]
max_complexity = 20
warn_complexity = 12
max_exception_days = 90
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "_run_ruff", lambda _root: pytest.fail("invalid policy must fail before Ruff"))

    assert module.run(_args(module, config), today=date(2026, 8, 8)) == 1
    assert "complexity.exclusions is required" in capsys.readouterr().out


def test_missing_source_root_fails_before_scanner(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = _write_config(tmp_path)
    monkeypatch.setattr(module, "_run_ruff", lambda _root: pytest.fail("missing source root must fail before Ruff"))

    args = _args(module, config, "--source-root", str(tmp_path / "absent"))
    assert module.run(args, today=date(2026, 8, 8)) == 1
    assert "source root is not a directory" in capsys.readouterr().out


def test_empty_authoritative_measurement_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = _write_config(tmp_path)
    source_root = tmp_path / "empty"
    source_root.mkdir()
    monkeypatch.setattr(module, "_run_ruff", lambda _root: _scan(module))

    args = _args(module, config, "--source-root", str(source_root))
    assert module.run(args, today=date(2026, 8, 8)) == 1
    assert "no CC > 1 functions measured" in capsys.readouterr().out


def test_valid_exception_pins_a_real_hard_score_without_hiding_advisory(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = _write_config(
        tmp_path,
        """
[[tool.benchbox.complexity.exclusions]]
target = "benchbox/example.py:hard"
line = 20
score = 21
owner = "quality-governance"
rationale = "Temporary branch fan-out while the upstream parser is redesigned."
expires = "2026-09-01"
""",
    )
    monkeypatch.setattr(
        module,
        "_run_ruff",
        lambda _root: _scan(
            module,
            module.Violation("benchbox/example.py", 10, "advisory", 14),
            module.Violation("benchbox/example.py", 20, "hard", 21),
        ),
    )

    assert module.run(_args(module, config), today=date(2026, 8, 8)) == 0
    output = capsys.readouterr().out
    assert "Advisory (12 <= CC <= 20): 1" in output
    assert "Current hard exceptions: 1" in output
    assert "EXEMPT" in output


@pytest.mark.parametrize(
    ("expiry", "expected_code", "message"),
    [
        ("2026-11-06", 0, "Current hard exceptions: 1"),
        ("2026-11-07", 1, "maximum exception lifetime is 90 days"),
    ],
)
def test_exception_expiry_has_a_bounded_90_day_window(
    tmp_path: Path,
    monkeypatch,
    capsys,
    expiry: str,
    expected_code: int,
    message: str,
) -> None:
    module = _load_module()
    config = _write_config(
        tmp_path,
        f"""
[[tool.benchbox.complexity.exclusions]]
target = "benchbox/example.py:hard"
line = 20
score = 21
owner = "quality-governance"
rationale = "Boundary check for the bounded temporary-exception review window."
expires = "{expiry}"
""",
    )
    monkeypatch.setattr(
        module,
        "_run_ruff",
        lambda _root: _scan(module, module.Violation("benchbox/example.py", 20, "hard", 21)),
    )

    assert module.run(_args(module, config), today=date(2026, 8, 8)) == expected_code
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(
    ("metadata", "message"),
    [
        (
            """
[[tool.benchbox.complexity.exclusions]]
target = "benchbox/example.py:hard"
line = 20
score = 21
owner = ""
rationale = "Owner is intentionally missing for the negative control."
expires = "2026-09-01"
""",
            "owner must be non-empty",
        ),
        (
            """
[[tool.benchbox.complexity.exclusions]]
target = "benchbox/example.py:hard"
line = 20
score = 21
owner = "quality-governance"
rationale = "Expired entries must stop suppressing a hard score."
expires = "2026-08-08"
""",
            "expired on 2026-08-08",
        ),
    ],
)
def test_unowned_or_expired_metadata_fails_even_in_report_mode(
    tmp_path: Path, monkeypatch, capsys, metadata: str, message: str
) -> None:
    module = _load_module()
    config = _write_config(tmp_path, metadata)
    monkeypatch.setattr(module, "_run_ruff", lambda _root: pytest.fail("invalid metadata must fail before Ruff"))

    assert module.run(_args(module, config, "--no-fail"), today=date(2026, 8, 8)) == 1
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(
    ("line", "score", "message"),
    [
        (19, 21, "stale complexity exclusion"),
        (20, 22, "pinned score 22, measured 21"),
    ],
)
def test_stale_or_drifted_pin_fails_even_in_report_mode(
    tmp_path: Path, monkeypatch, capsys, line: int, score: int, message: str
) -> None:
    module = _load_module()
    config = _write_config(
        tmp_path,
        f"""
[[tool.benchbox.complexity.exclusions]]
target = "benchbox/example.py:hard"
line = {line}
score = {score}
owner = "quality-governance"
rationale = "Synthetic stale-pin negative control."
expires = "2026-09-01"
""",
    )
    monkeypatch.setattr(
        module,
        "_run_ruff",
        lambda _root: _scan(module, module.Violation("benchbox/example.py", 20, "hard", 21)),
    )

    assert module.run(_args(module, config, "--no-fail"), today=date(2026, 8, 8)) == 1
    assert message in capsys.readouterr().out


def test_exception_is_stale_when_score_no_longer_exceeds_custom_ceiling(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_module()
    config = _write_config(
        tmp_path,
        """
[[tool.benchbox.complexity.exclusions]]
target = "benchbox/example.py:improved"
line = 20
score = 20
owner = "quality-governance"
rationale = "Synthetic resolved-exception negative control."
expires = "2026-09-01"
""",
    )
    monkeypatch.setattr(
        module,
        "_run_ruff",
        lambda _root: _scan(module, module.Violation("benchbox/example.py", 20, "improved", 20)),
    )

    assert module.run(_args(module, config), today=date(2026, 8, 8)) == 1
    assert "no longer exceeds hard ceiling 20" in capsys.readouterr().out


def test_repo_policy_pins_scope_commands_and_required_ci_together() -> None:
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    ruff = config["tool"]["ruff"]
    complexity = config["tool"]["benchbox"]["complexity"]
    makefile = make_targets.makefile_sources(REPO_ROOT)
    workflow = PR_WORKFLOW.read_text(encoding="utf-8")

    assert "_project" not in ruff["exclude"]
    assert "ruff==0.16.7" in config["dependency-groups"]["dev"]
    assert complexity["max_complexity"] == 18
    assert complexity["warn_complexity"] == 12
    assert complexity["max_exception_days"] == 90
    assert complexity["exclusions"] == []

    assert "uv run -- python _project/scripts/check_complexity.py" in makefile
    assert "\tuv run -- python scripts/check_complexity.py" not in makefile
    assert "uv run ty check --error all _project/scripts/check_complexity.py" in makefile
    assert "$(MAKE) complexity-check" in makefile
    assert "$(MAKE) quality-governance-typecheck" in makefile

    assert "id: guard-quality-governance-typecheck" in workflow
    assert "run: make quality-governance-typecheck" in workflow
    assert "id: guard-complexity-policy" in workflow
    assert "run: make complexity-check" in workflow
    assert "id: guard-duplicate-delta" in workflow
    assert "run: make duplicate-check-delta" in workflow


def _fn(name: str, length: int = 1, params: int = 0, decorator: str = "") -> str:
    args = ", ".join(f"p{index}" for index in range(params))
    body = "\n".join(f"    x{index} = {index}" for index in range(length))
    return f"{decorator}def {name}({args}):\n{body}\n"


def _entry(name: str, length: int, params: int, decorator: str) -> str:
    if not decorator.startswith("    "):
        return _fn(name, length, params, decorator)
    args = ", ".join(f"p{index}" for index in range(params))
    body = "\n".join(f"        x{index} = {index}" for index in range(length))
    return f"{decorator}    def {name}({args}):\n{body}\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _write_tree(root: Path, files: dict[str, str | None]) -> None:
    for relative, content in files.items():
        target = root / relative
        if content is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _delta(
    module,
    tmp_path: Path,
    base: dict[str, str | None],
    head: dict[str, str | None],
    *,
    commit: bool = True,
) -> list[tuple[str, str, str, int, int | None]]:
    _git(tmp_path, "init", "-q", "-b", "main")
    _write_tree(tmp_path, base)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "tag", "base")
    _write_tree(tmp_path, head)
    if commit:
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "head")
    result = module.evaluate_delta(tmp_path, "base")
    return sorted((f.path, f.qualname, f.metric, f.head, f.base) for f in result.failures)


MOD = "benchbox/mod.py"


@pytest.mark.parametrize(
    ("length", "params", "expected"),
    [
        (100, 10, []),
        (101, 10, [(MOD, "f", "length", 101, None)]),
        (100, 11, [(MOD, "f", "arity", 11, None)]),
        (101, 11, [(MOD, "f", "arity", 11, None), (MOD, "f", "length", 101, None)]),
    ],
)
def test_new_function_is_judged_at_the_exact_caps(tmp_path: Path, length: int, params: int, expected: list) -> None:
    module = _load_module()
    assert _delta(module, tmp_path, {MOD: "x = 1\n"}, {MOD: _fn("f", length, params)}) == expected


@pytest.mark.parametrize(
    ("base_shape", "head_shape", "expected"),
    [
        ((150, 12), (150, 12), []),
        ((150, 12), (151, 12), [(MOD, "f", "length", 151, 150)]),
        ((150, 12), (149, 11), []),
        ((150, 12), (150, 13), [(MOD, "f", "arity", 13, 12)]),
        ((99, 3), (101, 3), [(MOD, "f", "length", 101, 99)]),
        ((3, 10), (3, 11), [(MOD, "f", "arity", 11, 10)]),
        ((150, 12), (140, 13), [(MOD, "f", "arity", 13, 12)]),
        ((150, 12), (151, 11), [(MOD, "f", "length", 151, 150)]),
    ],
)
def test_existing_function_fails_only_on_the_metric_that_grew_over_its_cap(
    tmp_path: Path, base_shape: tuple[int, int], head_shape: tuple[int, int], expected: list
) -> None:
    module = _load_module()
    base = {MOD: _fn("f", *base_shape)}
    head = {MOD: _fn("f", *head_shape)}
    assert _delta(module, tmp_path, base, head) == expected


def test_deleted_function_and_unrelated_file_changes_pass(tmp_path: Path) -> None:
    module = _load_module()
    base = {MOD: _fn("big", 300, 20) + _fn("small"), "tests/helper.py": _fn("outside", 500)}
    head = {MOD: _fn("small"), "tests/helper.py": _fn("outside", 600)}
    assert _delta(module, tmp_path, base, head) == []


def test_file_rename_keeps_base_values_but_growth_during_rename_fails(tmp_path: Path) -> None:
    module = _load_module()
    base = {"benchbox/old.py": _fn("f", 150, 12) + _fn("g", 150, 12)}
    head = {"benchbox/old.py": None, "benchbox/new.py": _fn("f", 150, 12) + _fn("g", 160, 12)}
    assert _delta(module, tmp_path, base, head) == [("benchbox/new.py", "g", "length", 160, 150)]


def test_function_moved_between_files_keeps_base_values(tmp_path: Path) -> None:
    module = _load_module()
    base = {"benchbox/a.py": _fn("f", 150, 12) + _fn("keep"), "benchbox/b.py": "y = 1\n"}
    head = {"benchbox/a.py": _fn("keep"), "benchbox/b.py": "y = 1\n" + _fn("f", 150, 12)}
    assert _delta(module, tmp_path, base, head) == []


def test_move_with_edit_is_a_new_function(tmp_path: Path) -> None:
    module = _load_module()
    base = {"benchbox/a.py": _fn("f", 150), "benchbox/b.py": "y = 1\n"}
    head = {"benchbox/a.py": "x = 1\n", "benchbox/b.py": "y = 1\n" + _fn("f", 151)}
    assert _delta(module, tmp_path, base, head) == [("benchbox/b.py", "f", "length", 151, None)]


def test_copy_of_surviving_function_is_new_excess(tmp_path: Path) -> None:
    module = _load_module()
    base = {"benchbox/a.py": _fn("f", 150), "benchbox/b.py": "y = 1\n"}
    head = {"benchbox/b.py": "y = 1\n" + _fn("f", 150)}
    assert _delta(module, tmp_path, base, head) == [("benchbox/b.py", "f", "length", 150, None)]


def test_uncommitted_untracked_file_is_measured(tmp_path: Path) -> None:
    module = _load_module()
    failures = _delta(module, tmp_path, {MOD: "x = 1\n"}, {"scripts/new.py": _fn("f", 101)}, commit=False)
    assert failures == [("scripts/new.py", "f", "length", 101, None)]


def test_length_counts_own_body_without_signature_decorators_or_nested_bodies() -> None:
    module = _load_module()
    nested = "    def inner():\n" + "\n".join(f"        y{i} = {i}" for i in range(150)) + "\n"
    outer = "@staticmethod\ndef outer(a, b):\n" + "\n".join(f"    x{i} = {i}" for i in range(98)) + "\n" + nested
    source = module.measure_source(MOD, (outer + "    return inner\n").encode())
    by_name = {item.qualname: item for item in source}
    assert by_name["outer"].length == 98 + 1 + 1
    assert by_name["outer.<locals>.inner"].length == 150
    assert by_name["outer"].arity == 2


def test_nested_and_async_functions_are_measured_separately_and_fail_on_their_own(tmp_path: Path) -> None:
    module = _load_module()
    inner = "    def inner():\n" + "\n".join(f"        y{i} = {i}" for i in range(101)) + "\n"
    async_fn = "async def run(" + ", ".join(f"a{i}" for i in range(11)) + "):\n    return 1\n"
    head = {MOD: "def outer():\n" + inner + "    return inner\n\n" + async_fn}
    assert _delta(module, tmp_path, {MOD: "x = 1\n"}, head) == [
        (MOD, "outer.<locals>.inner", "length", 101, None),
        (MOD, "run", "arity", 11, None),
    ]


def test_arity_counts_every_declared_parameter_kind() -> None:
    module = _load_module()
    source = "class C:\n    def m(self, a, /, b, *args, c, d=1, **kw):\n        return 1\n"
    (item,) = module.measure_source(MOD, source.encode())
    assert (item.qualname, item.arity) == ("C.m", 7)


MCP_PARAM = "from mcp.server.mcpserver import MCPServer\n\ndef register(mcp: MCPServer) -> None:\n"
MCP_PARAM_ALIAS = "from mcp.server.fastmcp import FastMCP as F\n\ndef register(*, srv: F) -> None:\n"
MCP_ASSIGNED = "from mcp.server.fastmcp import FastMCP\n\nserver = FastMCP('x')\n\n"
GROUP_PRELUDE = "import click\n\n@click.group()\ndef cli():\n    return 1\n\n"
CLICK_ENTRY_POINTS = [
    ("import click\n", "@click.command()\n"),
    ("import click\n", "@click.command\n"),
    ("import click as c\n", "@c.group(name='x')\n"),
    ("from click import command\n", "@command()\n"),
    ("from click import group as grp\n", "@grp\n"),
    (GROUP_PRELUDE, "@cli.command()\n"),
    (GROUP_PRELUDE + "@cli.group()\ndef sub():\n    return 1\n\n", "@sub.command()\n"),
    ("import click\n\ncli = click.Group()\n\n", "@cli.command()\n"),
    (MCP_PARAM, "    @mcp.tool(name='t')\n"),
    (MCP_PARAM_ALIAS, "    @srv.tool()\n"),
    (MCP_ASSIGNED, "@server.tool()\n"),
    ("from mcp.server.fastmcp import FastMCP\n\nserver: FastMCP = make()\n\n", "@server.tool()\n"),
]


@pytest.mark.parametrize(("prelude", "decorator"), CLICK_ENTRY_POINTS)
def test_click_and_mcp_entry_points_are_exempt_from_arity_only(tmp_path: Path, prelude: str, decorator: str) -> None:
    module = _load_module()
    exempt = prelude + _entry("f", 5, 15, decorator)
    assert _delta(module, tmp_path, {MOD: "x = 1\n"}, {MOD: exempt}) == []


@pytest.mark.parametrize(
    ("prelude", "decorator"), [CLICK_ENTRY_POINTS[0], CLICK_ENTRY_POINTS[5], CLICK_ENTRY_POINTS[8]]
)
def test_exempt_entry_points_still_fail_on_length_regression(tmp_path: Path, prelude: str, decorator: str) -> None:
    module = _load_module()
    base = {MOD: prelude + _entry("f", 120, 15, decorator)}
    head = {MOD: prelude + _entry("f", 121, 15, decorator)}
    failures = _delta(module, tmp_path, base, head)
    assert [(metric, count, previous) for _path, _name, metric, count, previous in failures] == [("length", 121, 120)]


@pytest.mark.parametrize(
    ("prelude", "decorator"),
    [
        ("", "@command()\n"),
        ("", "@group\n"),
        ("", "@click.command()\n"),
        ("import click\n", "@other.command()\n"),
        ("import click\n", "@click.option('-x')\n"),
        ("def command(fn):\n    return fn\n\n", "@command\n"),
        (
            "import click\n\nclass Registry:\n    def command(self):\n        return 1\n\nreg = Registry()\n\n",
            "@reg.command()\n",
        ),
        ("import argparse\n\nparser = argparse.ArgumentParser()\n\n", "@parser.group()\n"),
        ("", "@tool(name='t')\n"),
        ("", "@tool\n"),
        ("", "@mcp.tool()\n"),
        ("class Registry:\n    def tool(self):\n        return 1\n\nreg = Registry()\n\n", "@reg.tool()\n"),
        ("import pytest\n", "@pytest.mark.tool()\n"),
        (
            "from mcp.server.mcpserver import MCPServer\n\ndef register(mcp: object, other: MCPServer) -> None:\n",
            "    @mcp.tool()\n",
        ),
        ("from other.lib import MCPServer\n\ndef register(mcp: MCPServer) -> None:\n", "    @mcp.tool()\n"),
    ],
)
def test_lookalike_decorators_are_not_arity_exempt(tmp_path: Path, prelude: str, decorator: str) -> None:
    module = _load_module()
    head = {MOD: prelude + _entry("f", 1, 11, decorator)}
    failures = _delta(module, tmp_path, {MOD: "x = 1\n"}, head)
    assert [(path, metric, count) for path, _name, metric, count, _base in failures] == [(MOD, "arity", 11)]


def test_non_entry_point_tool_attribute_without_call_is_not_exempt(tmp_path: Path) -> None:
    module = _load_module()
    head = {MOD: _fn("f", 1, 11, "@mcp.tool\n")}
    assert _delta(module, tmp_path, {MOD: "x = 1\n"}, head) == [(MOD, "f", "arity", 11, None)]


def test_duplicate_qualified_names_are_keyed_by_definition_order(tmp_path: Path) -> None:
    module = _load_module()
    base = {MOD: _fn("f", 150) + _fn("f", 10)}
    swapped = {MOD: _fn("f", 150) + _fn("f", 120)}
    assert _delta(module, tmp_path, base, swapped) == [(MOD, "f", "length", 120, 10)]


def test_unresolvable_base_ref_fails_clearly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    module = _load_module()
    _delta(module, tmp_path, {MOD: "x = 1\n"}, {MOD: "x = 2\n"})
    monkeypatch.chdir(tmp_path)
    assert module.main(["--delta-vs", "origin/does-not-exist"]) == 1
    assert "not resolvable" in capsys.readouterr().out


def test_missing_merge_base_fails_clearly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    module = _load_module()
    _delta(module, tmp_path, {MOD: "x = 1\n"}, {MOD: "x = 2\n"})
    _git(tmp_path, "checkout", "-q", "--orphan", "unrelated")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "orphan")
    monkeypatch.chdir(tmp_path)
    assert module.main(["--delta-vs", "base"]) == 1
    assert "no merge-base" in capsys.readouterr().out


def test_cli_delta_mode_fails_violations_and_ignores_no_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_module()
    _delta(module, tmp_path, {MOD: "x = 1\n"}, {MOD: _fn("f", 101, 11)})
    monkeypatch.chdir(tmp_path)
    assert module.main(["--delta-vs", "base", "--no-fail"]) == 1
    output = capsys.readouterr().out
    assert "benchbox/mod.py:1 f: length 101 > 100 (new function)" in output
    assert "benchbox/mod.py:1 f: arity 11 > 10 (new function)" in output


def test_cli_delta_mode_passes_when_nothing_grew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    module = _load_module()
    _delta(module, tmp_path, {MOD: _fn("f", 150)}, {MOD: _fn("f", 150) + "z = 1\n"})
    monkeypatch.chdir(tmp_path)
    assert module.main(["--delta-vs", "base"]) == 0
    assert "PASSED" in capsys.readouterr().out


def test_delta_gate_is_wired_into_make_ci_lint_and_the_fail_closed_aggregate() -> None:
    makefile = make_targets.makefile_sources(REPO_ROOT)
    workflow = PR_WORKFLOW.read_text(encoding="utf-8")
    step = workflow.split("id: guard-complexity-delta", 1)[1].split("\n      - name:", 1)[0]

    assert 'check_complexity.py --delta-vs "$(BASE_REF)"' in makefile
    assert 'export BASE_REF="$(if $(BASE_REF),$(BASE_REF),origin/develop)"' in makefile
    assert "complexity-delta" not in makefile
    assert "continue-on-error: true" in step
    assert "BASE_REF: ${{ github.event.pull_request.base.sha }}" in step
    assert "run: make complexity-check" in step
    assert 'select(startswith("guard-"))' in workflow
    manifest = (REPO_ROOT / ".github" / "soundness-paths.txt").read_text(encoding="utf-8").splitlines()
    assert "file\t_project/scripts/check_complexity.py" in manifest
    assert "file\ttests/unit/scripts/test_check_complexity.py" in manifest


def test_nested_class_statements_count_toward_the_enclosing_function_but_methods_do_not() -> None:
    module = _load_module()
    class_lines = "\n".join(f"        c{i} = {i}" for i in range(98))
    method = "        def m(self):\n" + "\n".join(f"            z{i} = {i}" for i in range(200)) + "\n"
    source = f"def outer():\n    class _Body:\n{class_lines}\n{method}    return _Body\n"
    by_name = {item.qualname: item for item in module.measure_source(MOD, source.encode())}
    assert by_name["outer"].length == 101
    assert by_name["outer.<locals>._Body.m"].length == 200


def test_function_hiding_code_in_a_local_class_body_fails_the_length_cap(tmp_path: Path) -> None:
    module = _load_module()
    class_lines = "\n".join(f"        c{i} = {i}" for i in range(101))
    head = {MOD: f"def f():\n    class _Body:\n{class_lines}\n    return _Body\n"}
    assert _delta(module, tmp_path, {MOD: "x = 1\n"}, head) == [(MOD, "f", "length", 103, None)]


def test_function_moved_in_from_an_ungated_path_is_new(tmp_path: Path) -> None:
    module = _load_module()
    base = {"tests/legacy_moved.py": _fn("f", 150, 12), MOD: "x = 1\n"}
    head = {"tests/legacy_moved.py": None, "benchbox/moved.py": _fn("f", 150, 12)}
    assert _delta(module, tmp_path, base, head) == [
        ("benchbox/moved.py", "f", "arity", 12, None),
        ("benchbox/moved.py", "f", "length", 150, None),
    ]


def test_function_copied_out_of_an_ungated_file_is_new(tmp_path: Path) -> None:
    module = _load_module()
    base = {"tests/legacy.py": _fn("f", 150), MOD: "x = 1\n"}
    head = {MOD: _fn("f", 150)}
    assert _delta(module, tmp_path, base, head) == [(MOD, "f", "length", 150, None)]


def test_unparsable_changed_head_file_fails_instead_of_counting_zero_functions(tmp_path: Path) -> None:
    module = _load_module()
    with pytest.raises(module.DeltaError, match="cannot parse changed file benchbox/mod.py"):
        _delta(module, tmp_path, {MOD: _fn("f", 150)}, {MOD: "def broken(:\n"})


def test_unreadable_changed_head_file_fails_clearly(tmp_path: Path) -> None:
    module = _load_module()
    with pytest.raises(module.DeltaError, match="cannot (read|parse) changed file benchbox/mod.py"):
        _delta(module, tmp_path, {MOD: "x = 1\n"}, {MOD: "x = 2\n"}, commit=False)
        (tmp_path / MOD).write_bytes(b"\xff\xfe\x00bad")
        module.evaluate_delta(tmp_path, "base")


def test_cli_reports_an_unparsable_changed_file_as_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_module()
    _git(tmp_path, "init", "-q", "-b", "main")
    _write_tree(tmp_path, {MOD: "x = 1\n"})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "tag", "base")
    _write_tree(tmp_path, {MOD: "def broken(:\n"})
    monkeypatch.chdir(tmp_path)
    assert module.main(["--delta-vs", "base"]) == 1
    assert "cannot parse changed file" in capsys.readouterr().out


def _commit_all(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", message)


def _pr_merge_ref(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _write_tree(tmp_path, {"benchbox/a.py": _fn("a", 150), "benchbox/b.py": "y = 1\n"})
    _commit_all(tmp_path, "base")
    _git(tmp_path, "tag", "event-base")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    _write_tree(tmp_path, {"benchbox/b.py": "y = 2\n"})
    _commit_all(tmp_path, "pr")
    _git(tmp_path, "checkout", "-q", "main")
    _write_tree(tmp_path, {"benchbox/a.py": _fn("a", 160)})
    _commit_all(tmp_path, "develop moved on")
    _git(tmp_path, "checkout", "-q", "--detach", "main")
    _git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge ref", "pr")


def test_pull_request_merge_ref_does_not_charge_develop_drift_to_the_pr(tmp_path: Path) -> None:
    module = _load_module()
    _pr_merge_ref(tmp_path)
    plain = module.evaluate_delta(tmp_path, "event-base")
    merge_ref = module.evaluate_delta(tmp_path, "event-base", pr_merge_ref=True)
    assert [(f.qualname, f.head, f.base) for f in plain.failures] == [("a", 160, 150)]
    assert merge_ref.failures == ()


def test_pull_request_merge_ref_still_fails_growth_made_by_the_pr(tmp_path: Path) -> None:
    module = _load_module()
    _git(tmp_path, "init", "-q", "-b", "main")
    _write_tree(tmp_path, {"benchbox/a.py": _fn("a", 150)})
    _commit_all(tmp_path, "base")
    _git(tmp_path, "tag", "event-base")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    _write_tree(tmp_path, {"benchbox/a.py": _fn("a", 151)})
    _commit_all(tmp_path, "pr")
    _git(tmp_path, "checkout", "-q", "main")
    _write_tree(tmp_path, {"benchbox/other.py": "z = 1\n"})
    _commit_all(tmp_path, "develop moved on")
    _git(tmp_path, "checkout", "-q", "--detach", "main")
    _git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge ref", "pr")
    result = module.evaluate_delta(tmp_path, "event-base", pr_merge_ref=True)
    assert [(f.qualname, f.head, f.base) for f in result.failures] == [("a", 151, 150)]


def test_merge_base_is_used_unless_the_pull_request_event_flag_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    _pr_merge_ref(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    assert module.main(["--delta-vs", "event-base"]) == 1
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert module.main(["--delta-vs", "event-base"]) == 0
