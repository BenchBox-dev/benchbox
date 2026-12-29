from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from benchbox.core.native_parts import PartSetError, require_verified_part_set


def verified_part_set_in(output_dir: Path, *, manifest: dict[str, Any] | None = None) -> bool:
    return require_verified_part_set(output_dir, manifest=manifest)


def refuse_part_set_rewrite(output_dir: Path, issues: Sequence[str] = ()) -> NoReturn:
    detail = "; ".join(issues) or "the stored manifest does not match this run's backend, layout, or options"
    raise PartSetError(
        f"{output_dir} holds a verified datagen part set that cannot be reused as requested ({detail}); "
        "part sets are never regenerated or modified in place, so run with options matching the part set "
        "(backend, compression, table format) or choose a different output directory"
    )
