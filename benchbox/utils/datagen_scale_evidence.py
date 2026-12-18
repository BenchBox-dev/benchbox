from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

RELEASE_SCALE_EVIDENCE: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType({})
