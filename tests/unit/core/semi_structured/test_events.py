from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from itertools import islice

import pytest

from benchbox.core.semi_structured.events import EventSpec, events

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_seeded_stream_is_independent_of_consumer_chunking():
    spec = EventSpec(rows=30, seed=123)
    stream = events(spec)
    chunked = [*islice(stream, 7), *islice(stream, 12), *stream]
    assert chunked == list(events(spec))
    assert chunked == list(islice(events(replace(spec, rows=50)), spec.rows))
    assert [row["event_id"] for row in chunked] == list(range(spec.rows))
    assert [row["payload"]["amount"] for row in chunked] != [
        row["payload"]["amount"] for row in events(replace(spec, seed=124))
    ]


def test_default_smoke_has_both_types_and_distinguishes_missing_from_null():
    rows = list(events(EventSpec(rows=3)))
    first, second, third = (row["payload"] for row in rows)
    assert type(first["amount"]) is int
    assert second["amount"] == "unknown"
    assert "coupon" not in first
    assert second["coupon"] is None
    assert isinstance(third["coupon"], str)
    assert "text" in first and "text" not in second
    assert first["items"] == []
    assert second["items"][0]["qty"] > 0
    assert [row["bucket"] for row in rows[:2]] == [0, 99]
    assert {row["region"] for row in rows} == {"us", "eu", "apac"}
    assert all(row["bucket"] == row["payload"]["mirror"] for row in rows)


@pytest.mark.parametrize("probability", [0.0, 1.0])
def test_probability_endpoints(probability):
    spec = EventSpec(rows=12, sparsity=probability, drift=probability)
    for row in events(spec):
        payload = row["payload"]
        assert ("text" in payload) == bool(probability)
        assert isinstance(payload["amount"], str) == bool(probability)


def test_event_knobs_control_density_depth_and_key_cardinality():
    spec = EventSpec(rows=512, sparsity=0.25, vocabulary=1, kinds=1, depth=3)
    rows = list(events(spec))
    assert 100 < sum("text" in row["payload"] for row in rows) < 160
    assert {row["kind"] for row in rows} == {"kind_0"}
    assert {key for row in rows for key in row["attributes"]} == {"attr_0"}
    assert "next" not in rows[0]["payload"]["nested"]["next"]["next"]
    assert len({key for row in events(replace(spec, vocabulary=4)) for key in row["attributes"]}) == 4
    assert len({row["kind"] for row in events(replace(spec, kinds=4))}) == 4
    assert "next" not in next(events(replace(spec, depth=1)))["payload"]["nested"]


def test_kind_and_user_populations_are_skewed_and_regions_correlate_with_users():
    rows = list(events(EventSpec(rows=512)))
    regions_by_user: dict[int, set[str]] = {}
    for row in rows:
        regions_by_user.setdefault(row["user_id"], set()).add(row["region"])
    assert all(len(regions) == 1 for regions in regions_by_user.values())
    assert 300 < sum(row["kind"] == "kind_0" for row in rows) < 450
    assert 350 < sum(row["user_id"] < 32 for row in rows) < 480


@pytest.mark.parametrize(
    ("profile", "root", "path", "extra"),
    [
        ("read", "request", ("cache", "hits"), "probe"),
        ("write", "batch", ("ingest", "bytes"), "mutation"),
        ("telemetry", "device", ("reading", "value"), "tag"),
        ("clickstream", "page", ("engagement", "duration_ms"), "params"),
        ("metadata", "schema", ("revision", "version"), "fields"),
        ("ai", "model", ("usage", "tokens"), "tools"),
    ],
)
def test_profile_has_its_own_nested_data_and_evolves_halfway(profile, root, path, extra):
    spec = EventSpec(rows=6, profile=profile, evolution=True)
    before, after = list(events(spec))[2:4]
    assert "revision" not in before["payload"]
    assert after["payload"]["revision"] == 2
    payload: Mapping[str, object] = after["payload"]
    domain = payload[root]
    assert isinstance(domain, dict)
    assert 0 <= domain[path[0]][path[1]] < 1000
    assert domain[extra]
    assert root not in next(events(replace(spec, profile="events")))["payload"]
    assert "revision" not in list(events(replace(spec, evolution=False)))[3]["payload"]
    if profile == "telemetry":
        device = before["payload"]["device"]
        assert "tag" not in device


def test_write_events_have_larger_arrays_than_read_events():
    spec = EventSpec(rows=40, profile="read")
    read = list(events(spec))
    write = list(events(replace(spec, profile="write")))
    assert max(len(row["payload"]["items"]) for row in write) > max(len(row["payload"]["items"]) for row in read)


@pytest.mark.parametrize(
    "options",
    [
        {"rows": -1},
        {"profile": "invalid"},
        {"sparsity": -0.1},
        {"drift": float("nan")},
        {"depth": 0},
        {"vocabulary": 0},
        {"kinds": 0},
    ],
)
def test_invalid_event_spec_is_rejected(options):
    with pytest.raises(ValueError):
        replace(EventSpec(rows=0), **options)


def test_zero_rows_yields_no_events():
    assert list(events(EventSpec(rows=0))) == []
