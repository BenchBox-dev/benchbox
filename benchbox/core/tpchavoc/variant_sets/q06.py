from __future__ import annotations

from benchbox.core.tpchavoc.revenue import q6_bindings

from .loader import load_variants

VARIANTS = load_variants(__file__, q6_bindings)
