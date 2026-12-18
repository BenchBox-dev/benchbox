from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from random import Random
from typing import NotRequired, TypedDict

_REGIONS = ("us", "eu", "apac")
_PROFILES = ("events", "read", "write", "telemetry", "clickstream", "metadata", "ai")
_EPOCH_US = 1_704_067_200_000_000


@dataclass(frozen=True)
class EventSpec:
    rows: int
    seed: int = 42
    profile: str = "events"
    sparsity: float = 0.1
    drift: float = 0.01
    depth: int = 4
    vocabulary: int = 100
    kinds: int = 10
    evolution: bool = False
    selectivity: float = 0.01

    def __post_init__(self) -> None:
        if self.rows < 0:
            raise ValueError("rows must be nonnegative")
        if self.profile not in _PROFILES:
            raise ValueError(f"Unknown event profile: {self.profile!r}")
        if not 0 <= self.sparsity <= 1 or not 0 <= self.drift <= 1:
            raise ValueError("sparsity and drift must be probabilities in [0, 1]")
        if not 0 <= self.selectivity <= 1:
            raise ValueError("selectivity must be a probability in [0, 1]")
        if self.depth < 1 or self.vocabulary < 1 or self.kinds < 1:
            raise ValueError("depth, vocabulary and kinds must be positive")


class _Item(TypedDict):
    qty: int


class _Nested(TypedDict):
    code: int
    next: NotRequired[_Nested]


class _Payload(TypedDict):
    mirror: int
    cid: str
    nested: _Nested
    items: list[_Item]
    amount: int | str
    text: NotRequired[str]
    coupon: NotRequired[str | None]
    revision: NotRequired[int]
    request: NotRequired[dict[str, object]]
    batch: NotRequired[dict[str, object]]
    device: NotRequired[dict[str, object]]
    page: NotRequired[dict[str, object]]
    schema: NotRequired[dict[str, object]]
    model: NotRequired[dict[str, object]]


class Event(TypedDict):
    event_id: int
    kind: str
    user_id: int
    time_us: int
    region: str
    bucket: int
    payload: _Payload
    attributes: dict[str, int]


def _add_domain(payload: _Payload, profile: str, code: int, token: int, evolved: bool) -> None:
    if profile == "read":
        payload["request"] = {"cache": {"hits": code}, "probe": {"path": f"/objects/{token}"}}
    elif profile == "write":
        payload["batch"] = {"ingest": {"bytes": code}, "mutation": {"operation": ("insert", "update")[token % 2]}}
    elif profile == "telemetry":
        payload["device"] = {"reading": {"value": code, "unit": "mV"}}
        if evolved:
            payload["device"]["tag"] = f"rack_{token}"
    elif profile == "clickstream":
        payload["page"] = {"engagement": {"duration_ms": code}, "params": {f"utm_{token}": f"campaign_{code % 5}"}}
    elif profile == "metadata":
        payload["schema"] = {
            "revision": {"version": code},
            "fields": [{"name": f"metric_{token}", "type": ("int", "string")[code % 2]}],
        }
    elif profile == "ai":
        payload["model"] = {
            "usage": {"tokens": code},
            "tools": [{"name": "lookup", "arguments": [f"topic_{token}", str(code)]}],
        }


def _presence(probability: float, draw: float, event_id: int, witness: int) -> bool:
    if probability in (0, 1):
        return probability == 1
    if event_id < 2:
        return event_id == witness
    return draw < probability


def events(spec: EventSpec) -> Iterator[Event]:
    rng = Random(spec.seed)
    for event_id in range(spec.rows):
        match = _presence(spec.selectivity, rng.random(), event_id, 0)
        bucket = 0 if match else 99 if event_id == 1 else rng.randrange(1, 100)
        token = 0 if event_id == 0 else rng.randrange(spec.vocabulary)
        code = rng.randrange(1000)
        user_id = event_id if event_id < len(_REGIONS) else rng.randrange(32 if rng.random() < 0.8 else 4096)
        kind = 0 if event_id == 0 or rng.random() < 0.65 else rng.randrange(spec.kinds)
        nested: _Nested = {"code": code}
        branch = nested
        for level in range(1, spec.depth):
            child: _Nested = {"code": (code + level) % 1000}
            branch["next"] = child
            branch = child

        item_count = event_id if event_id < 2 else rng.randrange(5)
        if spec.profile == "write" and event_id >= 2:
            item_count *= 4
        amount: int | str = "unknown" if _presence(spec.drift, rng.random(), event_id, 1) else code
        payload: _Payload = {
            "mirror": bucket,
            "cid": f"cid_{event_id}",
            "nested": nested,
            "items": [{"qty": rng.randrange(1, 10)} for _ in range(item_count)],
            "amount": amount,
        }
        if _presence(spec.sparsity, rng.random(), event_id, 0):
            words = 1 + code % (48 if spec.profile == "write" else 12)
            payload["text"] = (f"term_{token} " * (words - 1)) + f"term_{token}"
        if event_id % 3 == 1:
            payload["coupon"] = None
        elif event_id % 3 == 2:
            payload["coupon"] = f"SAVE_{token}"
        evolved = spec.evolution and event_id >= spec.rows // 2
        if evolved:
            payload["revision"] = 2
        _add_domain(payload, spec.profile, code, token, evolved)

        yield {
            "event_id": event_id,
            "kind": f"kind_{kind}",
            "user_id": user_id,
            "time_us": _EPOCH_US + event_id * 1_000_000 + code,
            "region": _REGIONS[user_id % len(_REGIONS)],
            "bucket": bucket,
            "payload": payload,
            "attributes": {f"attr_{token}": code},
        }
