from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from benchbox.core.tpch.queries import clean_qgen_sql
from benchbox.utils.datagen_contract import verify_installed_contract
from benchbox.utils.datagen_contract_registry import PURPOSE_QUERY_GENERATION
from benchbox.utils.native_datagen import load_benchbox_datagen
from benchbox.utils.query_generation import NativeQueryProvenance
from benchbox.utils.tpc_compilation import get_tpc_templates_dir


@dataclass(frozen=True)
class NativeQuery:
    text: str
    parameters: tuple[str, ...]


def template_name(query_id: int) -> str:
    return "15a" if query_id == 15 else str(query_id)


class NativeQGen:
    def __init__(self) -> None:
        self._library = load_benchbox_datagen()
        verify_installed_contract("tpch", (PURPOSE_QUERY_GENERATION,))
        self.templates_dir: Path = get_tpc_templates_dir("tpc-h")
        self._distributions = (self.templates_dir / "dists.dss").read_text(encoding="utf-8")
        self._templates: dict[str, str] = {}
        self.provenance = NativeQueryProvenance(str(self._library.__version__), "tpch")

    def _template(self, name: str) -> str:
        if name not in self._templates:
            directory = "variants" if name == "15a" else "queries"
            self._templates[name] = (self.templates_dir / directory / f"{name}.sql").read_text(encoding="utf-8")
        return self._templates[name]

    def generate_with_parameters(
        self, query_id: int, *, seed: int | None = None, scale_factor: float = 1.0
    ) -> NativeQuery:
        name = template_name(query_id)
        text, parameters = self._library.generate_query(
            "tpch",
            name,
            self._template(name),
            self._distributions,
            float(scale_factor),
            seed,
            default_params=seed is None,
        )
        self.provenance.record_draw()
        return NativeQuery(text=clean_qgen_sql(text), parameters=tuple(parameters))

    def generate(self, query_id: int, *, seed: int | None = None, scale_factor: float = 1.0) -> str:
        return self.generate_with_parameters(query_id, seed=seed, scale_factor=scale_factor).text
