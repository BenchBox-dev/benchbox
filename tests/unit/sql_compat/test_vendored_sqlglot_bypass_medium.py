from __future__ import annotations

import pytest

from tests.unit.sql_compat.test_vendored_sqlglot_bypass import repository_fork_rewrite_scan

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_only_the_wrapper_imports_fork_rewrites():
    offenders = repository_fork_rewrite_scan()
    assert not offenders, (
        f"Fork rewrite functions are imported outside benchbox/utils/dialect_utils.py: {offenders}. "
        "Call apply_rewrite instead."
    )
