from __future__ import annotations

from dataclasses import replace

import pytest

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.platform_profile import profile_for
from tests.unit.sql_compat.golden_corpus import METADATA, recorded
from tests.unit.sql_compat.golden_corpus._tpcdi_platform import APPENDIX_NAMES, appendix_chunks
from tests.unit.sql_compat.golden_corpus.area_tpcdi_appendix import AREA, chunk_id, frozen_chunks

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def test_recorded_datafusion_appendix_differences_are_exactly_the_profile_modifications():
    profile = profile_for("datafusion")
    assert profile is not None and profile.appendix_modifications
    unmodified = replace(profile, appendix_modifications=())
    stored = {
        key: {k: v for k, v in entry.items() if k not in METADATA}
        for key, entry in recorded(AREA).items()
        if key.startswith("tpcdi-appendix:datafusion:")
    }

    expected = {}
    for name in APPENDIX_NAMES:
        legacy = frozen_chunks("datafusion", name)
        original = appendix_chunks(load_appendix_sql(name, profile=unmodified).sql, "datafusion")
        modified = appendix_chunks(load_appendix_sql(name, profile=profile).sql, "datafusion")
        assert original == legacy
        assert len(modified) == len(original)
        for position, (before, after) in enumerate(zip(original, modified, strict=True)):
            if before != after:
                expected[chunk_id("datafusion", name, position)] = {"legacy": before, "fork": after}

    assert expected
    assert stored == expected
