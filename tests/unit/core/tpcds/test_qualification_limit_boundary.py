from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.tpcds.dataframe_queries.parameter_adapters import dsqgen_for_backend
from benchbox.core.tpcds.qualification import library
from benchbox.tpcds import TPCDS

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

_ANSWERS = Path(__file__).resolve().parents[4] / "_sources/tpc-ds/answer_sets"
_MEASURES = ["DOUBLE", "DECIMAL(38,2)", "DECIMAL(38,2)", "DECIMAL(38,2)"]
_TYPES = {
    "47": ["VARCHAR"] * 4 + ["INTEGER", "INTEGER", *_MEASURES],
    "57": ["VARCHAR"] * 3 + ["INTEGER", "INTEGER", *_MEASURES],
}


@pytest.mark.parametrize("query", ["47", "57"])
def test_changed_measure_in_a_limited_official_answer_is_a_mismatch(query):
    values = library.qualification_parameters()["values"][query]
    raw = dsqgen_for_backend(None).generate_with_parameters(query, values, scale_factor=1.0, seed=1)
    sql = TPCDS(scale_factor=1.0)._impl.translate_query_text(raw, "netezza", "duckdb")
    (block,) = library.parse_tpcds_answer_values(_ANSWERS / f"{query}.ans")
    answer = {"columns": block.columns, "rows": block.rows, "null_tokens": []}
    expected = library.convert_rows(answer, _TYPES[query])
    changed = [(*expected[0][:-1], expected[0][-1] + 1), *expected[1:]]

    assert library.compare_rows(expected, expected, query, sql)["status"] == "match"
    assert library.compare_rows(expected, changed, query, sql)["status"] == "mismatch"
