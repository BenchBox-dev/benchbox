from __future__ import annotations

from dataclasses import replace

import pytest

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.platform_profile import profile_for
from tests.unit.sql_compat.golden_corpus import METADATA, area_cases, outcome, recorded
from tests.unit.sql_compat.golden_corpus._tpcdi_platform import APPENDIX_NAMES
from tests.unit.sql_compat.golden_corpus.area_tpcdi_appendix import AREA, case_id

pytestmark = [pytest.mark.unit, pytest.mark.medium]

PLATFORM = "datafusion"


def test_recorded_appendix_differences_are_exactly_the_profiles_audit_modifications():
    profile = profile_for(PLATFORM)
    assert profile is not None and profile.appendix_modifications
    unmodified = replace(profile, appendix_modifications=())
    legacy = {case.id: outcome(case.legacy) for case in area_cases(AREA)}
    stored = {key: {k: v for k, v in entry.items() if k not in METADATA} for key, entry in recorded(AREA).items()}

    expected = {}
    for name in APPENDIX_NAMES:
        key = case_id(PLATFORM, name)
        original = load_appendix_sql(name, profile=unmodified).sql
        modified = load_appendix_sql(name, profile=profile).sql
        assert original == legacy[key]
        if modified != original:
            expected[key] = {"legacy": original, "fork": modified}

    assert expected
    assert stored == expected
