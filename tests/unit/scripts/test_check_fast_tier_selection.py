from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.check_fast_tier_selection import main
from scripts.fast_tier_calibration import write_head_ids

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _check(tmp_path: Path, selected: set[str], parts: list[tuple[set[str], set[str]]], expected_parts: int) -> int:
    write_head_ids(tmp_path / "run.json", selected, set())
    (tmp_path / "full").mkdir()
    for index, (collected, deselected) in enumerate(parts):
        write_head_ids(tmp_path / "full" / f"{index}.json", collected, deselected)
    return main(
        [
            "--selected",
            str(tmp_path / "run.json"),
            "--full-dir",
            str(tmp_path / "full"),
            "--full-parts",
            str(expected_parts),
        ]
    )


def test_matching_selection_passes_and_restores_deselected_ids_of_skipped_files(tmp_path: Path) -> None:
    status = _check(tmp_path, {"a::x", "b::x"}, [({"a::x"}, {"a::slow"}), ({"b::x"}, {"c::unmarked"})], 2)

    assert status == 0
    payload = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert payload["collected"] == ["a::x", "b::x"]
    assert payload["deselected"] == ["a::slow", "c::unmarked"]


@pytest.mark.parametrize(
    ("selected", "named"),
    [({"a::x"}, "missing from the fast run: b::x"), ({"a::x", "b::x", "d::x"}, "only in the fast run: d::x")],
)
def test_any_difference_fails_and_names_the_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], selected: set[str], named: str
) -> None:
    assert _check(tmp_path, selected, [({"a::x", "b::x"}, set())], 1) == 1
    assert named in capsys.readouterr().out


def test_an_incomplete_full_collection_fails(tmp_path: Path) -> None:
    assert _check(tmp_path, {"a::x"}, [({"a::x"}, set())], 2) == 1
