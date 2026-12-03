from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_data_only_consumers_never_construct_a_query_generator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from benchbox import TPCDS, TPCH
    from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark
    from benchbox.utils.native_datagen import bind_datagen_backend

    constructed: list[str] = []

    def refuse(name: str) -> Any:
        def build(*args: Any, **kwargs: Any) -> None:
            constructed.append(name)
            raise AssertionError(f"{name} is absent in a data-only run")

        return build

    monkeypatch.setattr("benchbox.core.tpch.queries.QGenBinary", refuse("qgen"))
    monkeypatch.setattr("benchbox.core.tpcds.queries.DSQGenBinary", refuse("dsqgen"))

    tpch = TPCH(scale_factor=1.0, output_dir=tmp_path / "tpch")
    tpcds = TPCDS(scale_factor=1.0, output_dir=tmp_path / "tpcds")
    ai = AIPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path / "ai")
    for benchmark in (tpch, tpcds):
        assert benchmark.get_schema()
        assert (
            benchmark.query_generator_provenance() is None if hasattr(benchmark, "query_generator_provenance") else True
        )
    assert ai.generate_data()
    assert constructed == []

    bind_datagen_backend(tpch, "legacy", None)
    with pytest.raises(AssertionError, match="absent in a data-only run"):
        tpch._impl.query_manager.get_query(1, seed=1)
    assert constructed == ["qgen"]
