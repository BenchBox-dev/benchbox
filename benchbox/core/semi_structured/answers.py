from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from heapq import nsmallest
from itertools import zip_longest
from typing import Any

from benchbox.core.semi_structured.queries import _DOMAIN_PATHS, _EPOCH_HOUR_US, _REGIONS


def _first_three(rows: list[tuple], row: tuple) -> None:
    if len(rows) < 3 or row[0] < rows[-1][0]:
        rows.append(row)
        rows.sort(key=lambda item: item[0])
        del rows[3:]


def answers(records: Iterable[dict[str, Any]], profile: str = "events") -> dict[str, list[tuple]]:
    if profile != "events" and profile not in _DOMAIN_PATHS:
        raise ValueError(f"Unknown semi-structured profile: {profile}")
    domain_path = () if profile == "events" else _DOMAIN_PATHS[profile].split(".")
    kind_counts: Counter[str] = Counter()
    hour_counts: Counter[int] = Counter()
    region_counts: Counter[str] = Counter()
    coupon_counts: Counter[str] = Counter()
    domain_totals: Counter[str] = Counter()
    attr_counts: Counter[str] = Counter()
    attr_totals: Counter[str] = Counter()
    users_by_kind: dict[str, set[int]] = defaultdict(set)
    user_ranges: dict[int, tuple[int, int]] = {}
    bucket_users: set[int] = set()
    mirror_users: set[int] = set()
    max_cid: str | None = None
    hot: list[tuple] = []
    documents: list[tuple] = []
    total = bucket_count = mirror_count = text_count = text_length = 0
    mirror_sum = code_sum = qty_count = qty_sum = amount_count = amount_sum = 0

    for event in records:
        event_id = event["event_id"]
        kind, user, time = event["kind"], event["user_id"], event["time_us"]
        region, bucket = event["region"], event["bucket"]
        payload = event["payload"]
        mirror, cid = payload["mirror"], payload["cid"]

        total += 1
        kind_counts[kind] += 1
        users_by_kind[kind].add(user)
        hour_counts[time // _EPOCH_HOUR_US] += 1
        earliest, latest = user_ranges.get(user, (time, time))
        user_ranges[user] = min(earliest, time), max(latest, time)
        if region in _REGIONS:
            region_counts[_REGIONS[region]] += 1
        if bucket == 0:
            bucket_count += 1
            bucket_users.add(user)
            if max_cid is None or cid > max_cid:
                max_cid = cid
        if mirror == 0:
            mirror_count += 1
            mirror_users.add(user)
        if len(hot) < 3 or event_id < hot[-1][0]:
            _first_three(hot, (event_id, kind, user, time, region, bucket))
            _first_three(documents, (event_id, json.dumps(event)))

        text = payload.get("text")
        if text is not None:
            text_count += 1
            text_length += len(text)
        mirror_sum += mirror
        code_sum += payload["nested"]["code"]
        items = payload["items"]
        qty_count += len(items)
        qty_sum += sum(item["qty"] for item in items)
        amount = payload["amount"]
        if isinstance(amount, int):
            amount_count += 1
            amount_sum += amount
        coupon_counts["missing" if "coupon" not in payload else "null" if payload["coupon"] is None else "value"] += 1
        for key, value in event["attributes"].items():
            attr_counts[key] += 1
            attr_totals[key] += value
        if domain_path:
            metric = payload
            for key in domain_path:
                metric = metric[key]
            domain_totals[kind] += metric

    earliest_users = ((user, start) for user, (start, _) in user_ranges.items())
    user_spans = ((user, end - start) for user, (start, end) in user_ranges.items())
    overall = (total, len(user_ranges))
    expected = {
        "SS01": sorted(kind_counts.items()),
        "SS02": sorted((kind, len(users)) for kind, users in users_by_kind.items()),
        "SS03": sorted(hour_counts.items()),
        "SS04": nsmallest(3, earliest_users, key=lambda row: (row[1], row[0])),
        "SS05": nsmallest(3, user_spans, key=lambda row: (-row[1], row[0])),
        "SS06": [(text_count, text_length)],
        "SS07": [(bucket_count, max_cid)],
        "SS08": hot,
        "SS09": [(bucket_count, len(bucket_users))],
        "SS10": [(mirror_count, len(mirror_users))],
        "SS11": [(total, mirror_sum)],
        "SS12": [(total, code_sum)],
        "SS13": [(qty_count, qty_sum)],
        "SS14": sorted(region_counts.items()),
        "SS15": [(amount_count, total - amount_count, amount_sum)],
        "SS16": sorted(coupon_counts.items()),
        "SS17": documents,
        "SS18": [(key, attr_counts[key], attr_totals[key]) for key in sorted(attr_counts)],
        "SS19": [overall],
        "SS20": [overall],
    }
    if domain_path:
        expected["SS21"] = sorted(domain_totals.items())
    return expected


def _document(value: Any) -> str:
    if isinstance(value, str):
        value = json.loads(value)
    return json.dumps(value, sort_keys=True)


def validate(query_id: str, rows: Iterable[Sequence[Any]], expected: Iterable[Sequence[Any]]) -> bool:
    for actual_row, expected_row in zip_longest(rows, expected):
        if actual_row is None or expected_row is None or len(actual_row) != len(expected_row):
            return False
        for index, (actual, target) in enumerate(zip(actual_row, expected_row, strict=True)):
            if query_id == "SS17" and index == 1:
                try:
                    if _document(actual) != _document(target):
                        return False
                except (ValueError, TypeError):
                    return False
            elif type(actual) is not type(target) or actual != target:
                return False
    return True
