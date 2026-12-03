import pytest

from benchbox.core.read_primitives.catalog import load_primitives_catalog
from benchbox.core.read_primitives.variant_contracts import collect_variant_contract_issues

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_doris_variants_keep_the_declared_result_columns():
    issues = [issue for issue in collect_variant_contract_issues(load_primitives_catalog()) if issue.dialect == "doris"]

    assert issues == []
