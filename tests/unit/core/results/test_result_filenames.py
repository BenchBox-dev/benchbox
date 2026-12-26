from __future__ import annotations

import pytest

from benchbox.core.results.filenames import build_result_filename

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("mode", ["sql", None])
def test_a_deployment_selector_leaves_no_colon_in_the_filename(mode: str | None) -> None:
    name = build_result_filename("tpcdi", 0.01, "databend:self-hosted", "20260101_000000", mode=mode)

    assert ":" not in name
    assert "databend_self_hosted" in name
