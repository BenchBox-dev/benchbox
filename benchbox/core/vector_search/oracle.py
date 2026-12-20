from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from numbers import Integral, Real

from benchbox.core.vector_search.workload import VectorQuery


@dataclass(frozen=True, slots=True)
class ExactNeighbors:
    scores: dict[int, float]
    ordered: list[int]
    k: int
    tolerance: float = 2e-6

    def _tied(self, a: float, b: float) -> bool:
        return math.isclose(a, b, abs_tol=self.tolerance, rel_tol=self.tolerance)

    def verify(self, rows: Sequence[Sequence[object]]) -> None:
        if len(rows) != min(self.k, len(self.ordered)):
            raise ValueError("Incorrect number of eligible neighbors")
        seen: set[int] = set()
        for rank, (row_id, score) in enumerate(rows):
            if not isinstance(row_id, Integral) or isinstance(row_id, bool) or row_id not in self.scores:
                raise ValueError(f"Ineligible neighbor at rank {rank + 1}")
            key = int(row_id)
            if key in seen:
                raise ValueError(f"Duplicate neighbor {key}")
            seen.add(key)
            expected = self.scores[key]
            if not isinstance(score, Real) or isinstance(score, bool) or not self._tied(float(score), expected):
                raise ValueError(f"Incorrect score for neighbor {key}")
            if not self._tied(expected, self.scores[self.ordered[rank]]):
                raise ValueError(f"Incorrect neighbor at rank {rank + 1}")

    def unambiguous_ids(self) -> list[int]:
        if len(self.ordered) < self.k:
            raise ValueError("Insufficient eligible neighbors for recall")
        if len(self.ordered) > self.k and self._tied(
            self.scores[self.ordered[self.k - 1]], self.scores[self.ordered[self.k]]
        ):
            raise ValueError("Ambiguous recall cohort: tied cutoff")
        return self.ordered[: self.k]


def exact_neighbors(
    query: VectorQuery,
    vectors: Iterable[tuple[int, Sequence[float], str]],
    probe: Sequence[float],
) -> ExactNeighbors:
    norm = math.hypot(*probe)
    cosine = query.metric == "cosine"
    if not len(probe) or not math.isfinite(norm) or (cosine and not norm):
        raise ValueError("Invalid reference probe")
    scores: dict[int, float] = {}
    for key, embedding, category in vectors:
        if query.categories and category not in query.categories:
            continue
        if key in scores or len(embedding) != len(probe):
            raise ValueError(f"Duplicate ID or wrong vector width for {key}")
        if cosine:
            denominator = norm * math.hypot(*embedding)
            if not denominator or not math.isfinite(denominator):
                raise ValueError(f"Invalid embedding for {key}")
            score = math.fsum(a * b for a, b in zip(embedding, probe, strict=True)) / denominator
        else:
            score = math.dist(embedding, probe)
        if not math.isfinite(score):
            raise ValueError(f"Nonfinite reference score for {key}")
        scores[key] = score
    return ExactNeighbors(scores, sorted(scores, key=scores.__getitem__, reverse=cosine), query.k)
