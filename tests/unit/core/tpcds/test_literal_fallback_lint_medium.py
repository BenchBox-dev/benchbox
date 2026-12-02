from __future__ import annotations

import pytest

from tests.unit.core.tpcds.test_literal_fallback_lint import STRUCTURAL_KEYS, _checked_reads, _supplies

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcds]


def test_no_implementation_falls_back_for_a_key_the_adapter_does_not_supply():
    violations = [
        f"Q{read.query_id}: {read.where} falls back for {read.key!r}, which the adapter does not supply"
        for read in _checked_reads()
        if read.fallback and not _supplies(read.query_id, read.key) and (read.query_id, read.key) not in STRUCTURAL_KEYS
    ]
    assert not violations, "\n".join(violations)
