from __future__ import annotations

import pytest

from benchbox.core.constants import VALID_PHASES
from benchbox.core.run_service import map_phases_to_execution_type, resolve_lifecycle_phases
from benchbox.core.tpc_spec import official_run_needs_qualification

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("name", "official", "phases", "expected"),
    [
        ("tpch", True, ["load", "power"], True),
        ("TPCDS", True, ["power", "throughput", "maintenance"], True),
        ("tpcds", True, None, True),
        ("tpch", True, ["generate", "load"], False),
        ("tpch", False, ["load", "power"], False),
        ("ssb", True, ["load", "power"], False),
        (None, True, ["power"], False),
    ],
)
def test_official_runs_force_qualification_only_for_query_runs_of_full_spec_benchmarks(
    name, official, phases, expected
):
    assert official_run_needs_qualification(name, official, phases) is expected


def test_qualify_is_a_valid_phase_between_generate_and_load():
    assert VALID_PHASES.index("generate") + 1 == VALID_PHASES.index("qualify")
    assert VALID_PHASES.index("qualify") < VALID_PHASES.index("load")


def test_qualify_is_opt_in_in_the_lifecycle_phases():
    assert resolve_lifecycle_phases(["load", "power"]).qualify is False
    assert resolve_lifecycle_phases(["qualify", "load", "power"]).qualify is True


def test_qualify_does_not_make_a_generate_run_data_only():
    assert map_phases_to_execution_type(["generate"]) == "data_only"
    assert map_phases_to_execution_type(["generate", "qualify"]) == "standard"
