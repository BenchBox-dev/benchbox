from __future__ import annotations

import pytest

from scripts import release_artifact_consumer as consumer
from tests.unit.scripts.test_release_line_carried_tests import NOT_CARRIED, _referencing_tests

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_every_test_that_names_a_carried_file_is_carried_or_declared_unrelated() -> None:
    carried_tests = set(consumer.CREATION_REVIEW_TESTS) | set(consumer.CREATION_LANDING_TESTS)
    unclassified = _referencing_tests() - carried_tests - set(NOT_CARRIED)
    assert not unclassified, (
        f"{sorted(unclassified)} name a file a release line carries from develop; add each to "
        "CREATION_REVIEW_TESTS in scripts/release_artifact_consumer.py when it pins that file's content, "
        "or to NOT_CARRIED here when its subject is something else"
    )
