import json

import pytest

from benchbox.core.semi_structured.answers import answers, validate
from benchbox.core.semi_structured.queries import queries

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_STRUCT = """
STRUCT(event_id BIGINT, kind VARCHAR, user_id BIGINT, time_us BIGINT, region VARCHAR, bucket BIGINT,
       payload STRUCT(mirror BIGINT, cid VARCHAR, nested STRUCT(code BIGINT), items STRUCT(qty BIGINT)[],
                      amount VARCHAR, text VARCHAR, coupon VARCHAR, device STRUCT(reading STRUCT(value BIGINT))),
       attributes MAP(VARCHAR, BIGINT))
"""


def _records():
    return [
        {
            "event_id": row_id,
            "kind": "b" if row_id == 2 else "a",
            "user_id": (8, 5, 5, 8, 1)[row_id],
            "time_us": (3_599_999_999, 3_600_000_000, 3_599_999_999, 3_600_000_012, 3_600_000_000)[row_id],
            "region": "eu" if row_id < 2 else "us",
            "bucket": row_id % 3,
            "payload": {
                "mirror": row_id % 3,
                "cid": f"cid_{row_id}",
                "nested": {"code": row_id},
                "items": [{"qty": 4}, {"qty": 2}] if row_id == 1 else [],
                "amount": "N/A" if row_id == 1 else row_id,
                "device": {"reading": {"value": row_id + 10}},
                **({"text": "é茶"} if row_id == 0 else {}),
                **({"coupon": None} if row_id == 1 else {"coupon": "A"} if row_id == 2 else {}),
            },
            "attributes": {"attr_0": row_id, "special.key": -1} if row_id == 4 else {"attr_0": row_id},
        }
        for row_id in (4, 2, 0, 3, 1)
    ]


@pytest.mark.parametrize("layout,storage", [("unshredded", "VARIANT"), ("json", "VARCHAR"), ("struct", _STRUCT)])
@pytest.mark.parametrize("empty", [False, True])
def test_query_results_match_streamed_answers(layout, storage, empty):
    duckdb = pytest.importorskip("duckdb")
    records = [] if empty else _records()
    expected = answers(iter(records), profile="telemetry")
    cases = queries(layout, "telemetry", platform_version=duckdb.__version__)
    assert set(expected) - set(cases) == ({"SS15", "SS16", "SS17"} if layout == "struct" else set())
    with duckdb.connect() as connection:
        connection.execute(f"CREATE TABLE events (event_id BIGINT, data {storage})")
        if records:
            if layout == "struct":
                records = [
                    {**event, "payload": {"text": None, "coupon": None, **event["payload"]}} for event in records
                ]
            connection.executemany(
                f"INSERT INTO events VALUES (?, CAST(?::JSON AS {storage}))",
                [(event["event_id"], json.dumps(event)) for event in records],
            )
        for query_id, statement in cases.items():
            rows = connection.execute(statement).fetchall()
            assert validate(query_id, rows, expected[query_id]), (query_id, rows, expected[query_id])


@pytest.mark.parametrize(
    "profile,domain",
    [
        ("read", {"request": {"cache": {"hits": 17}}}),
        ("write", {"batch": {"ingest": {"bytes": 17}}}),
        ("telemetry", {"device": {"reading": {"value": 17}}}),
        ("clickstream", {"page": {"engagement": {"duration_ms": 17}}}),
        ("metadata", {"schema": {"revision": {"version": 17}}}),
        ("ai", {"model": {"usage": {"tokens": 17}}}),
    ],
)
def test_opt_in_domain_query_reads_its_nested_metric(profile, domain):
    duckdb = pytest.importorskip("duckdb")
    event = _records()[0]
    event["payload"].update(domain)
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE events (event_id BIGINT, data VARIANT)")
        connection.execute("INSERT INTO events VALUES (?, ?::JSON::VARIANT)", [event["event_id"], json.dumps(event)])
        rows = connection.execute(queries("unshredded", profile)["SS21"]).fetchall()
    assert rows == answers(iter([event]), profile)["SS21"] == [("a", 17)]


def test_independent_answers_handle_boundaries_and_out_of_order_inputs():
    results = answers(iter(_records()), "telemetry")
    assert results["SS02"] == [("a", 3), ("b", 1)]
    assert results["SS03"] == [(0, 2), (1, 3)]
    assert results["SS04"] == [(5, 3_599_999_999), (8, 3_599_999_999), (1, 3_600_000_000)]
    assert results["SS05"] == [(8, 13), (5, 1), (1, 0)]
    assert results["SS06"] == [(1, 2)]
    assert results["SS07"] == [(2, "cid_3")]
    assert results["SS09"] == results["SS10"] == [(2, 1)]
    assert results["SS13"] == [(2, 6)]
    assert results["SS15"] == [(4, 1, 9)]
    assert results["SS16"] == [("missing", 3), ("null", 1), ("value", 1)]
    assert [event_id for event_id, _ in results["SS17"]] == [0, 1, 2]
    assert results["SS18"] == [("attr_0", 5, 10), ("special.key", 1, -1)]
    assert results["SS19"] == results["SS20"] == [(5, 3)]
    assert results["SS21"] == [("a", 48), ("b", 12)]


def test_validation_requires_complete_ordered_rows_and_semantic_documents():
    assert not validate("SS01", [("a", 1)], [("a", 1), ("b", 1)])
    assert not validate("SS01", [("a", 1), ("b", 1)], [("a", 1)])
    assert not validate("SS01", [("a", True)], [("a", 1)])
    assert not validate("SS01", [("b", 1), ("a", 1)], [("a", 1), ("b", 1)])
    target = [(0, '{"a":null,"b":[2,1]}')]
    assert validate("SS17", [(0, '{"b": [2, 1], "a": null}')], target)
    assert not validate("SS17", [(0, '{"b":[2,1]}')], target)
    assert not validate("SS17", [(0, '{"a":null,"b":[1,2]}')], target)
    assert not validate("SS17", [(0, "malformed")], target)
