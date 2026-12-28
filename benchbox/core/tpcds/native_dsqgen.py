from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from benchbox.core.tpc_spec import generator_seed
from benchbox.core.tpcds.c_tools import (
    _PARAMETER_NAME_RE,
    _resolve_tpcds_tool_and_template_paths,
    subscale_template_text,
)
from benchbox.core.tpcds.parameter_log import TemplateParameters
from benchbox.core.tpcds.query_templates import MULTI_PART_QUERY_IDS, QueryTemplateCatalog, TPCDSError
from benchbox.core.tpcds.streams import StreamQuery, _split_dsqgen_stream_sql
from benchbox.utils.datagen_contract import verify_installed_contract
from benchbox.utils.datagen_contract_registry import PURPOSE_QUERY_GENERATION
from benchbox.utils.native_datagen import load_benchbox_datagen
from benchbox.utils.query_generation import NativeQueryProvenance

_STREAM_TEMPLATE_NAME = re.compile(r"^query(\d+)([ab]?)\.tpl$")


@dataclass(frozen=True)
class NativeDraw:
    sql: str
    parameters: TemplateParameters


class NativeDSQGen(QueryTemplateCatalog):
    def __init__(self) -> None:
        self._library = load_benchbox_datagen()
        verify_installed_contract("tpcds", (PURPOSE_QUERY_GENERATION,))
        tools_dir, templates_path = _resolve_tpcds_tool_and_template_paths()
        if not templates_path.exists():
            raise RuntimeError(
                f"TPC-DS query templates required but not found at {templates_path}. "
                "Please ensure the TPC-DS templates are properly installed."
            )
        super().__init__(templates_path)
        distributions = tools_dir / "tpcds.idx"
        if not distributions.is_file():
            raise RuntimeError(f"TPC-DS distribution index tpcds.idx not found at {distributions}.")
        self._distributions = distributions.read_bytes()
        from benchbox_datagen import _native

        self.dsqgen_path = Path(_native.__file__)
        self._dialect_texts: dict[str, str] = {}
        self._template_texts: dict[Path, str] = {}
        self.provenance = NativeQueryProvenance(str(self._library.__version__), "tpcds")

    def _dialect_text(self, dialect: str) -> str:
        if dialect not in self._dialect_texts:
            path = self.templates_dir / f"{dialect}.tpl"
            if not path.is_file():
                raise TPCDSError(f"TPC-DS dialect template {path.name} not found at {path}")
            self._dialect_texts[dialect] = path.read_text(encoding="utf-8")
        return self._dialect_texts[dialect]

    def _read_template(self, path: Path) -> str:
        if path not in self._template_texts:
            self._template_texts[path] = path.read_text(encoding="utf-8")
        return self._template_texts[path]

    def _template(
        self, query_id: int, variant: Optional[str], multi_part: bool, scale_factor: float
    ) -> tuple[str, str]:
        name = f"query{query_id}.tpl" if multi_part else f"query{query_id}{variant or ''}.tpl"
        main_path = self.templates_dir / name
        alt_path = self.templates_dir.parent / "query_variants" / name
        path = alt_path if (alt_path.exists() and variant and not multi_part) or not main_path.exists() else main_path
        return name, subscale_template_text(name, self._read_template(path), scale_factor)

    def draw(
        self,
        query_id: Union[int, str],
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: Optional[int] = None,
        dialect: str = "netezza",
        parameters: Optional[Mapping[str, Any]] = None,
    ) -> NativeDraw:
        query_number, variant = self._checked_query_id(query_id)
        if stream_id is not None and stream_id < 0:
            raise ValueError(f"Stream ID must be >= 0, got {stream_id}")
        dialect = self._validate_dialect(dialect)
        multi_part = query_number in MULTI_PART_QUERY_IDS and variant in ("a", "b")
        _, template = self._template(query_number, variant, multi_part, scale_factor)
        label = f"{query_number}{variant or ''}"
        explicit = None if parameters is None else [(name, str(value)) for name, value in parameters.items()]
        try:
            text, values, wrapped = self._library.generate_query(
                "tpcds",
                label,
                template,
                self._distributions,
                float(scale_factor),
                generator_seed(seed),
                stream_id,
                False,
                dialect_text=self._dialect_text(dialect),
                parameters=explicit,
            )
        except ValueError as exc:
            raise TPCDSError(f"benchbox-datagen failed for query {label}: {exc}") from exc
        self.provenance.record_draw()
        if wrapped:
            self.provenance.record_wrapped(label, scale_factor, seed, stream_id)
        sql = text.strip()
        if not sql:
            raise TPCDSError(f"benchbox-datagen returned empty output for query {label}")
        return NativeDraw(
            sql=sql,
            parameters=TemplateParameters(
                stream=stream_id or 0,
                query_id=query_number,
                variant=None if multi_part else variant,
                values=values,
                wrapped=wrapped,
            ),
        )

    def generate(
        self,
        query_id: Union[int, str],
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: Optional[int] = None,
        dialect: str = "netezza",
    ) -> str:
        return self.draw(query_id, seed=seed, scale_factor=scale_factor, stream_id=stream_id, dialect=dialect).sql

    def generate_parameter_log(
        self,
        query_id: Union[int, str],
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: int = 0,
        dialect: str = "netezza",
    ) -> TemplateParameters:
        return self.draw(
            query_id, seed=seed, scale_factor=scale_factor, stream_id=stream_id or None, dialect=dialect
        ).parameters

    def generate_with_parameters(
        self,
        query_id: Union[int, str],
        parameters: dict[str, Any],
        *,
        scale_factor: float = 1.0,
        dialect: str = "netezza",
        seed: Optional[int] = 1,
    ) -> str:
        for name in parameters:
            if not _PARAMETER_NAME_RE.match(name):
                raise ValueError(f"Parameter name must look like 'YEAR.01' (as dsqgen -LOG writes it), got {name!r}")
        return self.draw(query_id, seed=seed, scale_factor=scale_factor, dialect=dialect, parameters=parameters).sql

    def generate_streams(
        self, num_streams: int, *, scale_factor: float, seed: Optional[int], dialect: str
    ) -> dict[int, list[StreamQuery]]:
        dialect = self._validate_dialect(dialect)
        listing = (self.templates_dir / "templates.lst").read_text(encoding="utf-8")
        names = [line for line in listing.splitlines() if line and not line.startswith("--")]
        templates = [
            (name, subscale_template_text(name, self._read_template(self.templates_dir / name), scale_factor))
            for name in names
        ]
        try:
            _, streams = self._library.generate_tpcds_streams(
                templates,
                self._dialect_text(dialect),
                self._distributions,
                float(scale_factor),
                generator_seed(seed),
                num_streams,
                False,
            )
        except ValueError as exc:
            raise TPCDSError(f"benchbox-datagen failed for {num_streams} streams: {exc}") from exc

        self.provenance.record_draw()
        result: dict[int, list[StreamQuery]] = {}
        for stream_id, queries in streams:
            entries: list[StreamQuery] = []
            for template_name, text, template_parameters, wrapped in queries:
                match = _STREAM_TEMPLATE_NAME.match(template_name)
                if match is None:
                    raise TPCDSError(f"Unrecognised template name {template_name!r} in stream {stream_id}")
                query_id, suffix = int(match.group(1)), match.group(2)
                labels = (
                    [(query_id, "a"), (query_id, "b")]
                    if query_id in MULTI_PART_QUERY_IDS
                    else [(query_id, suffix or None)]
                )
                statements = _split_dsqgen_stream_sql(text)
                if len(statements) != len(labels):
                    raise TPCDSError(
                        f"stream {stream_id} template {template_name}: expected {len(labels)} statements, "
                        f"found {len(statements)}"
                    )
                if wrapped:
                    for label_id, label_variant in labels:
                        self.provenance.record_wrapped(
                            f"{label_id}{label_variant or ''}", scale_factor, seed, stream_id
                        )
                for (label_id, label_variant), statement in zip(labels, statements):
                    entries.append(
                        StreamQuery(
                            stream_id=stream_id,
                            position=len(entries),
                            query_id=label_id,
                            variant=label_variant,
                            parameters=dict(template_parameters),
                            sql=statement,
                            wrapped=wrapped,
                        )
                    )
            result[stream_id] = entries
        return result
