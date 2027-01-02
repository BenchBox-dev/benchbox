from __future__ import annotations

import json
from pathlib import Path

import pytest

import scripts.check_corpus_rule_readers as guard
from _project.scripts.explorer_pipeline.models import CohortKey

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REASON = "The writer records this value as information only."


def _allowlist(tmp_path: Path, entries: list[dict[str, str]]) -> Path:
    path = tmp_path / "allowlist.json"
    path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
    return path


def _check(tmp_path: Path, relative: str, source: str, entries: list[dict[str, str]] | None = None) -> list[str]:
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    return guard.check(tmp_path, _allowlist(tmp_path, entries or []), [relative])


@pytest.mark.parametrize(
    "source",
    [
        'if result["benchmark"]["compliance_class"] == "official":\n    rank()\n',
        'cls = data["benchmark"].get("compliance_class")\nif cls in {"official", "subscale"}:\n    rank()\n',
        'if getattr(result, "conformance_class", None) != "official":\n    hide()\n',
        'if data["summary"]["tpc_metrics"].get("suppressed"):\n    hide()\n',
        'if outcome.class_name in ("power_only", "partial"):\n    rank()\n',
        'if lane == "throughput":\n    rank()\n',
        'SCORES = {"power_only": "power_at_size"}\n',
        'if str(result.compliance_class) == "official":\n    rank()\n',
        'if data["benchmark"]["compliance_class"].strip().lower() == "official":\n    rank()\n',
        'if result.compliance_class.value == "official":\n    rank()\n',
        'cls = result.compliance_class\nif str(getattr(cls, "value", cls)) == "official":\n    rank()\n',
        'if (data.get("compliance_class") or "") == "official":\n    rank()\n',
        'match result.compliance_class:\n    case "official":\n        rank()\n',
        'if result.compliance_class.startswith("unofficial"):\n    hide()\n',
    ],
    ids=[
        "stored-equality",
        "stored-membership",
        "getattr",
        "suppressed",
        "class-set",
        "lane-word",
        "class-table",
        "str-wrapped",
        "normalized",
        "enum-value",
        "getattr-value",
        "defaulted",
        "match",
        "prefix-test",
    ],
)
def test_a_new_python_reader_fails(tmp_path: Path, source: str) -> None:
    problems = _check(tmp_path, "benchbox/reader.py", source)

    assert len(problems) == 1
    assert problems[0].startswith("benchbox/reader.py:")


@pytest.mark.parametrize(
    "source",
    [
        "if (row.compliance_class === 'official') { rank(row); }\n",
        "const ranked = row.lanes.includes('power_only');\n",
        "if (lane === 'combined') { rank(row); }\n",
        "const words = { power_only: 'Power test only' };\n",
        "const words = { \"power_only\": 'Power test only' };\n",
    ],
    ids=["stored-equality", "class-membership", "lane-word", "class-table", "quoted-class-table"],
)
def test_a_new_typescript_reader_fails(tmp_path: Path, source: str) -> None:
    problems = _check(tmp_path, "site/reader.ts", source)

    assert len(problems) == 1
    assert problems[0].startswith("site/reader.ts:1:")


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        ("benchbox/phase.py", 'if phase == "throughput":\n    run()\n'),
        (
            "benchbox/writer.py",
            "if compliance_class is not None:\n    section['compliance_class'] = compliance_class\n",
        ),
        ("site/phase.ts", "if (phase === 'combined') { run(); }\n"),
        ("benchbox/core/results/corpus_rule.py", 'if lane == "power_only":\n    rank()\n'),
        ("docs/example.py", 'if outcome.class_name == "full_spec":\n    rank()\n'),
    ],
    ids=["phase-word", "presence-check", "ts-phase-word", "rule-module", "documentation"],
)
def test_phase_words_presence_checks_and_allowed_locations_pass(tmp_path: Path, relative: str, source: str) -> None:
    assert _check(tmp_path, relative, source) == []


@pytest.mark.parametrize("path", sorted(guard.RANKING_PATHS))
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('HELD = (("apply", "shadow_swap", "StarRocks"),)\n', "names a platform"),
        ('held = row.platform_id == "apache-doris"\n', "names a platform"),
        ('held = row.platform == "ClickHouse Local"\n', "names a platform"),
        ('held = row.platform == "clickhouse_local"\n', "names a platform"),
        ('RUNS = {"5484ad8d"}\n', "names a run"),
        ('RUN = "2026-12-20T05:41:57.761620"\n', "names a run"),
        ("class CohortKey(NamedTuple):\n    benchmark: str\n    file_format: str\n", "new field splits rankings"),
    ],
    ids=["platform", "platform-id", "display-name", "underscores", "run-id", "run-timestamp", "ranking-field"],
)
def test_ranking_code_may_not_single_out_results(tmp_path: Path, path: str, source: str, expected: str) -> None:
    problems = _check(tmp_path, path, source)

    assert len(problems) == 1
    assert expected in problems[0]


def test_the_guard_reads_the_class_that_separates_rankings() -> None:
    assert (CohortKey.__name__, CohortKey._fields) == (guard.RANKING_KEY_CLASS, guard.RANKING_FIELDS)
    for path in guard.RANKING_PATHS:
        assert (guard.REPO_ROOT / path).is_file()


def test_an_allowlisted_reader_passes(tmp_path: Path) -> None:
    entries = [{"path": "benchbox/reader.py", "pattern": "compliance_class ==", "reason": REASON}]

    assert _check(tmp_path, "benchbox/reader.py", 'if compliance_class == "official":\n    stamp()\n', entries) == []


def test_an_allowlist_entry_covers_one_site_and_a_second_copy_fails(tmp_path: Path) -> None:
    entries = [{"path": "benchbox/reader.py", "pattern": "compliance_class ==", "reason": REASON}]
    source = 'if compliance_class == "official":\n    stamp()\nif compliance_class == "official":\n    rank()\n'

    problems = _check(tmp_path, "benchbox/reader.py", source, entries)

    assert len(problems) == 1
    assert problems[0].startswith("benchbox/reader.py:3:")
    assert "already covers line 1" in problems[0]


def test_an_allowlist_entry_without_a_reason_fails(tmp_path: Path) -> None:
    entries = [{"path": "benchbox/reader.py", "pattern": "compliance_class ==", "reason": " "}]

    problems = _check(tmp_path, "benchbox/reader.py", 'if compliance_class == "official":\n    stamp()\n', entries)

    assert problems == ["allowlist entry 0 (benchbox/reader.py) has no reason"]


def test_an_allowlist_with_more_than_fifteen_entries_fails(tmp_path: Path) -> None:
    entries = [{"path": f"benchbox/reader_{index}.py", "pattern": "x", "reason": REASON} for index in range(16)]

    _, problems = guard.load_allowlist(_allowlist(tmp_path, entries))

    assert len(problems) == 1
    assert "16 entries, more than 15" in problems[0]


def test_a_stale_allowlist_entry_fails() -> None:
    entry = guard.AllowlistEntry("benchbox/reader.py", "compliance_class ==", REASON)

    assert guard.evaluate([], [entry]) == [
        "stale allowlist entry 0: benchbox/reader.py no longer contains 'compliance_class =='"
    ]
