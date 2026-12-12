from __future__ import annotations

import pytest

from _project.scripts.explorer_pipeline.pipeline import _natural_sort_key

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_mixed_digit_and_letter_leading_ids_order_deterministically() -> None:
    ids = ["QLF_CS", "14b", "10", "QDF_I", "2", "14a", "q3", "Q10"]
    assert sorted(ids, key=_natural_sort_key) == ["2", "10", "14a", "14b", "q3", "Q10", "QDF_I", "QLF_CS"]


def test_numeric_ids_keep_natural_order() -> None:
    assert sorted(["Q10", "Q2", "Q1"], key=_natural_sort_key) == ["Q1", "Q2", "Q10"]
