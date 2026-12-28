from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class VectorQuery:
    query_id: str
    metric: Literal["cosine", "l2"]
    probe_id: int
    k: int
    categories: tuple[str, ...] = ()
    indexed: bool = False


QUERIES = {
    query.query_id: query
    for query in (
        VectorQuery("Q1", "cosine", 1, 10),
        VectorQuery("Q2", "l2", 1, 10),
        VectorQuery("Q3", "cosine", 1, 10, ("category_01",)),
        VectorQuery("Q4", "cosine", 1, 100),
        VectorQuery("Q5", "cosine", 1, 10, indexed=True),
        VectorQuery("Q6", "cosine", 2, 20, ("category_01", "category_02", "category_03")),
    )
}
