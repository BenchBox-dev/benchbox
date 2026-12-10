# Copyright 2026 Joe Harris / BenchBox Project

# TPC Benchmark™ DS (TPC-DS) - Copyright © Transaction Processing Performance Council
# This implementation is based on the TPC-DS specification.

# Licensed under the MIT License. See LICENSE file in the project root for details.

import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Optional, Union

from benchbox.core.tpc_spec import generator_seed
from benchbox.core.tpcds.parameter_log import TemplateParameters, parse_dsqgen_parameter_log
from benchbox.core.tpcds.query_templates import QueryTemplateCatalog, TPCDSError
from benchbox.utils.run_deadline import current_run_deadline, run_child
from benchbox.utils.tpc_compilation import (
    CompilationStatus,
    ensure_tpc_binaries,
    get_tpc_compiler,
)


def _option_prefix() -> str:
    return "/" if sys.platform == "win32" else "-"


def tpcds_option(name: str) -> str:
    return f"{_option_prefix()}{name.upper()}"


_WINDOWS_DSQGEN_CITIES_OVERRUN_FRAGMENTS = (
    "Runtime ERROR: Distribution over-run/under-run",
    "Check distribution definitions and usage for cities.",
    "index = -1, length=1000.",
)
_WINDOWS_DSQGEN_MAX_ATTEMPTS = 10


def run_dsqgen_process(
    cmd: list[str],
    *,
    cwd: Union[str, Path],
    tool: str,
    env: dict[str, str],
    discard_partial_output: Optional[Callable[[], None]] = None,
) -> subprocess.CompletedProcess[str]:
    max_attempts = _WINDOWS_DSQGEN_MAX_ATTEMPTS if sys.platform == "win32" else 1

    for attempt in range(max_attempts):
        result = run_child(
            cmd,
            tool=tool,
            deadline=current_run_deadline(),
            cwd=cwd,
            capture_output=True,
            text=True,
            env=env,
        )
        is_transient_windows_overrun = sys.platform == "win32" and all(
            fragment in result.stderr for fragment in _WINDOWS_DSQGEN_CITIES_OVERRUN_FRAGMENTS
        )
        if result.returncode == 0 or not is_transient_windows_overrun or attempt == max_attempts - 1:
            return result
        if discard_partial_output is not None:
            discard_partial_output()

    raise AssertionError("unreachable")


def _resolve_tpcds_tool_and_template_paths() -> tuple[Path, Path]:
    from benchbox.utils.tpc_compilation import get_tpc_templates_dir

    compiler = get_tpc_compiler(auto_compile=False)

    templates_root = get_tpc_templates_dir("tpc-ds")
    templates_path = templates_root / "query_templates"

    if compiler.precompiled_base:
        platform_str = compiler._get_platform_string()
        bundle_root = compiler.precompiled_base / "tpc-ds" / platform_str
        if bundle_root.exists():
            return bundle_root, templates_path

    import benchbox

    repo_root = Path(benchbox.__file__).parent.parent
    tools_path = repo_root / "_sources/tpc-ds/tools"
    return tools_path, templates_path


_PARAMETER_NAME_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\.(\d+)$")


def _substitute_parameters(template: str, parameters: dict[str, Any], query: str) -> str:
    for key, value in parameters.items():
        name, index = _PARAMETER_NAME_RE.match(key).groups()
        position = int(index)
        text = str(value)
        patterns = [rf"\[{re.escape(name)}\.{position}\]"]
        if position == 1:
            patterns.append(rf"\[{re.escape(name)}\]")
        template, count = re.subn("|".join(patterns), lambda _match, text=text: text, template)
        if count == 0 and not re.search(rf"\bdefine\s+{re.escape(name)}\s*=", template):
            raise ValueError(f"Query {query} has no substitution for parameter {key!r}")
    return template


SUBSCALE_TEMPLATE_OVERRIDES: dict[str, tuple[str, str]] = {
    "query93.tpl": (
        "define REASON= dist(return_reasons, 1, 1);",
        'define REASON= distmember(return_reasons, random(1, rowcount("reason"), uniform), 1);',
    ),
}


def subscale_template_text(template_name: str, text: str, scale_factor: float) -> str:
    override = SUBSCALE_TEMPLATE_OVERRIDES.get(template_name)
    if scale_factor >= 1 or override is None:
        return text
    official, replacement = override
    if text.count(official) != 1:
        raise TPCDSError(
            f"{template_name} must contain the line its sub-SF1 override replaces exactly once: {official}"
        )
    return text.replace(official, replacement, 1)


def apply_subscale_template_overrides(
    query_dir: Path, scale_factor: float, template_names: Optional[Iterable[str]] = None
) -> None:
    if scale_factor >= 1:
        return
    selected = SUBSCALE_TEMPLATE_OVERRIDES.keys() if template_names is None else set(template_names)
    for template_name in SUBSCALE_TEMPLATE_OVERRIDES:
        if template_name not in selected:
            continue
        template = query_dir / template_name
        template.write_text(
            subscale_template_text(template_name, template.read_text(encoding="utf-8"), scale_factor), encoding="utf-8"
        )


class TPCDSCTools:
    def __init__(self) -> None:
        self.tools_path, self.templates_path = _resolve_tpcds_tool_and_template_paths()

        self.dsdgen_path = self.tools_path / "dsdgen"
        self.dsqgen_path = self.tools_path / "dsqgen"
        self._query_generator: Optional[DSQGenBinary] = None

    @property
    def query_generator(self) -> "DSQGenBinary":
        if self._query_generator is None:
            self._query_generator = DSQGenBinary()
        return self._query_generator

    def is_available(self) -> bool:
        return self.tools_path.exists() and self.templates_path.exists() and self.dsqgen_path.exists()

    def generate_query(self, query_id: int, **kwargs: Union[str, int, float]) -> str:
        return self.query_generator.generate(query_id, **kwargs)

    def get_tools_info(self) -> dict[str, Any]:
        dsdgen_results = ensure_tpc_binaries(["dsdgen"])
        dsqgen_results = ensure_tpc_binaries(["dsqgen"])

        dsdgen_status = dsdgen_results.get("dsdgen")
        dsqgen_status = dsqgen_results.get("dsqgen")

        dsdgen_available = dsdgen_status and dsdgen_status.status in [
            CompilationStatus.PRECOMPILED,
            CompilationStatus.SUCCESS,
        ]
        dsqgen_available = dsqgen_status and dsqgen_status.status in [
            CompilationStatus.PRECOMPILED,
            CompilationStatus.SUCCESS,
        ]

        return {
            "tools_path": str(self.tools_path),
            "templates_path": str(self.templates_path),
            "available_tools": [
                {
                    "name": "dsdgen",
                    "path": str(dsdgen_status.binary_path) if dsdgen_available else str(self.dsdgen_path),
                    "exists": dsdgen_available,
                },
                {
                    "name": "dsqgen",
                    "path": str(dsqgen_status.binary_path) if dsqgen_available else str(self.dsqgen_path),
                    "exists": dsqgen_available,
                },
            ],
            "dsqgen_available": dsqgen_available,
            "templates_available": self.templates_path.exists(),
        }

    def get_available_tables(self) -> list[str]:
        from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES

        return list(TPCDS_TABLE_NAMES)


class DSQGenBinary(QueryTemplateCatalog):
    def __init__(self) -> None:
        tools_path, templates_path = _resolve_tpcds_tool_and_template_paths()
        super().__init__(self._find_templates_or_fail(templates_path))
        self.tools_dir = tools_path
        self.dsqgen_path = self._find_dsqgen_or_fail()
        self._query_cache = {}

    def generate(
        self,
        query_id: Union[int, str],
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: Optional[int] = None,
        dialect: str = "netezza",
    ) -> str:
        base_query_id, variant = self._checked_query_id(query_id)

        dialect = self._validate_dialect(dialect)

        cache_key = self._get_cache_key(base_query_id, variant, seed, scale_factor, stream_id, dialect)
        if cache_key in self._query_cache:
            return self._query_cache[cache_key]

        result = self._generate_with_binary(
            base_query_id,
            variant=variant,
            seed=seed,
            scale_factor=scale_factor,
            stream_id=stream_id,
            dialect=dialect,
        )

        self._query_cache[cache_key] = result
        return result

    def generate_parameter_log(
        self,
        query_id: Union[int, str],
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: int = 0,
        dialect: str = "netezza",
    ) -> TemplateParameters:
        base_query_id, variant = self._checked_query_id(query_id)
        if stream_id < 0:
            raise ValueError(f"Stream ID must be >= 0, got {stream_id}")
        dialect = self._validate_dialect(dialect)
        is_multi_part = base_query_id in (14, 23, 24, 39) and variant in ("a", "b")
        cmd, opt = self._build_dsqgen_cmd(
            base_query_id,
            variant,
            seed,
            scale_factor,
            dialect,
            is_multi_part,
            streams=stream_id + 1 if stream_id else None,
        )
        try:
            _, log_text = self._run_dsqgen_with_log(
                cmd, opt, base_query_id, variant, scale_factor=scale_factor, capture_log=True
            )
        except FileNotFoundError:
            raise TPCDSError(f"dsqgen binary not found at {self.dsqgen_path}") from None

        try:
            streams = parse_dsqgen_parameter_log(log_text or "")
        except ValueError as e:
            raise TPCDSError(f"Unreadable dsqgen parameter log for query {base_query_id}{variant or ''}: {e}") from e
        templates = streams.get(stream_id, [])
        if len(templates) != 1:
            raise TPCDSError(
                f"dsqgen parameter log for query {base_query_id}{variant or ''} has {len(templates)} templates "
                f"in stream {stream_id}; expected 1"
            )
        return templates[0]

    def _resolve_template_arg(self, query_id: int, variant: Optional[str], is_multi_part: bool) -> str:
        template_name = f"query{query_id}.tpl" if is_multi_part else f"query{query_id}{variant or ''}.tpl"
        template_rel = f"query_templates/{template_name}"
        try:
            variants_dir = self.templates_dir.parent / "query_variants"
            main_path = self.templates_dir / template_name
            alt_path = variants_dir / template_name
            if alt_path.exists() and (variant and not is_multi_part) or (not main_path.exists()):
                template_rel = f"query_variants/{template_name}"
        except Exception:
            template_rel = f"query_templates/{template_name}"

        if "query_variants/" in template_rel:
            return f"../{template_rel}"
        return template_rel.replace("query_templates/", "")

    def _build_dsqgen_cmd(
        self,
        query_id: int,
        variant: Optional[str],
        seed: Optional[int],
        scale_factor: float,
        dialect: str,
        is_multi_part: bool,
        streams: Optional[int] = None,
    ) -> tuple[list[str], str]:
        _opt = _option_prefix()
        template_arg = self._resolve_template_arg(query_id, variant, is_multi_part)

        cmd = [str(self.dsqgen_path)]
        cmd.extend([f"{_opt}TEMPLATE", template_arg])
        cmd.extend([f"{_opt}DIALECT", dialect])
        cmd.extend([f"{_opt}SCALE", str(scale_factor)])
        if seed is not None:
            cmd.extend([f"{_opt}RNGSEED", str(generator_seed(seed))])
        cmd.extend([f"{_opt}FILTER", "Y"])
        cmd.extend([f"{_opt}VERBOSE", "N"])
        if streams is not None:
            cmd.extend([f"{_opt}STREAMS", str(streams)])
        return cmd, _opt

    def _stage_dsqgen_workdir(
        self, temp_path: Path, scale_factor: float, query_id: int, template_arg: str
    ) -> dict[str, str]:
        import os
        import shutil as _shutil

        query_dir = temp_path / "q"
        query_dir.mkdir()
        for support in self.templates_dir.iterdir():
            if support.is_file() and not (support.name.startswith("query") and support.suffix == ".tpl"):
                _shutil.copy2(support, query_dir / support.name)
        template_src = Path(os.path.normpath(self.templates_dir / template_arg))
        template_dest = Path(os.path.normpath(query_dir / template_arg))
        if template_src.is_file():
            template_dest.parent.mkdir(parents=True, exist_ok=True)
            _shutil.copy2(template_src, template_dest)
        override_names = {name for name in (f"query{query_id}.tpl",) if (query_dir / name).exists()}
        apply_subscale_template_overrides(query_dir, scale_factor, override_names)

        env = os.environ.copy()
        env["DSS_QUERY"] = str(temp_path)

        dsqgen_dir = Path(self.dsqgen_path).parent
        for dist_file in ("tpcds.dst", "tpcds.idx"):
            dist_src = dsqgen_dir / dist_file
            if dist_src.exists():
                _shutil.copy2(dist_src, temp_path / dist_file)
            dist_src_alt = self.tools_dir / dist_file
            if not (temp_path / dist_file).exists() and dist_src_alt.exists():
                _shutil.copy2(dist_src_alt, temp_path / dist_file)
        return env

    def _run_dsqgen(
        self, cmd: list[str], opt: str, query_id: int, variant: Optional[str], scale_factor: float
    ) -> subprocess.CompletedProcess:
        return self._run_dsqgen_with_log(cmd, opt, query_id, variant, scale_factor=scale_factor, capture_log=False)[0]

    def _run_dsqgen_with_log(
        self,
        cmd: list[str],
        opt: str,
        query_id: int,
        variant: Optional[str],
        *,
        scale_factor: float,
        capture_log: bool,
        edit_workdir: Optional[Callable[[Path], None]] = None,
    ) -> tuple[subprocess.CompletedProcess, Optional[str]]:
        import tempfile

        log_text: Optional[str] = None
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            env = self._stage_dsqgen_workdir(temp_path, scale_factor, query_id, cmd[cmd.index(f"{opt}TEMPLATE") + 1])
            if edit_workdir is not None:
                edit_workdir(temp_path)

            cmd.extend([f"{opt}INPUT", "q/templates.lst"])
            cmd.extend([f"{opt}DIRECTORY", "q"])
            log_path = temp_path / "parameters.log"
            if capture_log:
                cmd.extend([f"{opt}LOG", str(log_path)])

            result = run_dsqgen_process(
                cmd,
                cwd=temp_dir,
                tool=f"dsqgen (query {query_id}{variant or ''}, scale factor {scale_factor:g})",
                env=env,
                discard_partial_output=lambda: log_path.unlink(missing_ok=True),
            )
            if capture_log and result.returncode == 0:
                if not log_path.exists():
                    raise TPCDSError(f"dsqgen wrote no parameter log for query {query_id}{variant or ''}")
                log_text = log_path.read_text(encoding="utf-8")

        if result.returncode != 0:
            error_output = result.stderr.strip() if result.stderr else "Unknown error"
            stdout_output = result.stdout.strip() if result.stdout else ""
            cmd_str = " ".join(cmd)
            raise TPCDSError(
                f"dsqgen failed for query {query_id}{variant or ''} (exit code {result.returncode}): "
                f"Command: {cmd_str}\n"
                f"Stderr: {error_output}\n"
                f"Stdout: {stdout_output}"
            )
        return result, log_text

    def _extract_sql_from_output(self, stdout: str, query_id: int, variant: Optional[str]) -> str:
        sql_output = stdout.strip()
        if not sql_output:
            raise TPCDSError(f"dsqgen returned empty output for query {query_id}{variant or ''}")

        sql_lines: list[str] = []
        for line in sql_output.split("\n"):
            if "qgen2 Query Generator" in line or "Copyright Transaction" in line:
                break
            sql_lines.append(line)

        sql_query = "\n".join(sql_lines).strip()
        if not sql_query:
            raise TPCDSError(f"No SQL query found in dsqgen output for query {query_id}{variant or ''}")
        return sql_query

    def _wrap_dsqgen_called_process_error(
        self, exc: subprocess.CalledProcessError, query_id: int, variant: Optional[str]
    ) -> TPCDSError:
        error_msg = exc.stderr.strip() if exc.stderr else "Unknown error"
        error_lower = error_msg.lower()
        q = f"{query_id}{variant or ''}"

        if "File '" in error_msg and "not found" in error_msg:
            return TPCDSError(f"Template not found for query {q}: {error_msg}")
        if "Substitution" in error_msg and "is used before being initialized" in error_msg:
            return TPCDSError(
                f"Template substitution error for query {q}: {error_msg}. "
                "This indicates an issue with the TPC-DS template or dsqgen configuration that needs to be fixed."
            )
        if "template" in error_lower:
            return TPCDSError(f"Template error for query {q}: {error_msg}")
        if "parameter" in error_lower:
            return TPCDSError(f"Parameter generation failed for query {q}: {error_msg}")
        return TPCDSError(f"dsqgen failed for query {q}: {error_msg}")

    def _generate_with_binary(
        self,
        query_id: int,
        *,
        variant: Optional[str] = None,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: Optional[int] = None,
        dialect: str = "netezza",
    ) -> str:
        is_multi_part = query_id in (14, 23, 24, 39) and variant in ("a", "b")
        cmd, opt = self._build_dsqgen_cmd(query_id, variant, seed, scale_factor, dialect, is_multi_part)

        try:
            result = self._run_dsqgen(cmd, opt, query_id, variant, scale_factor)
            sql_query = self._extract_sql_from_output(result.stdout, query_id, variant)
            if is_multi_part:
                return self._select_multi_part(sql_query, query_id, variant)
            return sql_query
        except subprocess.CalledProcessError as e:
            raise self._wrap_dsqgen_called_process_error(e, query_id, variant) from e
        except FileNotFoundError:
            raise TPCDSError(f"dsqgen binary not found at {self.dsqgen_path}") from None

    def _get_cache_key(
        self,
        query_id: int,
        variant: Optional[str],
        seed: Optional[int],
        scale_factor: float,
        stream_id: Optional[int],
        dialect: str,
    ) -> str:
        return f"{query_id}{variant or ''}_{seed}_{scale_factor}_{stream_id}_{dialect}"

    def clear_cache(self) -> None:
        self._query_cache.clear()

    def _find_templates_or_fail(self, templates_path: Optional[Path] = None) -> Path:
        if templates_path is None:
            _, templates_path = _resolve_tpcds_tool_and_template_paths()

        if not templates_path.exists():
            raise RuntimeError(
                f"TPC-DS query templates required but not found at {templates_path}. "
                "TPC-DS requires the query template files to function. "
                "Please ensure the TPC-DS templates are properly installed."
            )
        return templates_path

    def _find_dsqgen_or_fail(self) -> Path:
        import logging

        logger = logging.getLogger(__name__)

        results = ensure_tpc_binaries(["dsqgen"], auto_compile=True)
        dsqgen_result = results.get("dsqgen")

        if (
            dsqgen_result
            and dsqgen_result.status
            in [
                CompilationStatus.SUCCESS,
                CompilationStatus.NOT_NEEDED,
                CompilationStatus.PRECOMPILED,
            ]
            and dsqgen_result.binary_path
            and dsqgen_result.binary_path.exists()
        ):
            logger.info(f"Using dsqgen binary: {dsqgen_result.binary_path}")
            return dsqgen_result.binary_path

        dsqgen_path = self.tools_dir / "dsqgen"

        if dsqgen_path.exists():
            return dsqgen_path

        error_msg = f"dsqgen binary required but not found at {dsqgen_path}."
        if dsqgen_result and dsqgen_result.error_message:
            error_msg += f" Auto-compilation failed: {dsqgen_result.error_message}"
        error_msg += " TPC-DS requires the compiled dsqgen tool to function."

        raise RuntimeError(error_msg)

    def generate_with_parameters(
        self,
        query_id: Union[int, str],
        parameters: dict[str, Any],
        *,
        scale_factor: float = 1.0,
        dialect: str = "netezza",
        seed: Optional[int] = 1,
    ) -> str:
        base_query_id, variant = self._checked_query_id(query_id)
        for name in parameters:
            if not _PARAMETER_NAME_RE.match(name):
                raise ValueError(f"Parameter name must look like 'YEAR.01' (as dsqgen -LOG writes it), got {name!r}")

        dialect = self._validate_dialect(dialect)
        is_multi_part = base_query_id in (14, 23, 24, 39) and variant in ("a", "b")
        cmd, opt = self._build_dsqgen_cmd(base_query_id, variant, seed, scale_factor, dialect, is_multi_part)
        q = f"{base_query_id}{variant or ''}"

        def substitute(temp_path: Path) -> None:
            template = (temp_path / "q" / self._resolve_template_arg(base_query_id, variant, is_multi_part)).resolve()
            template.write_text(
                _substitute_parameters(template.read_text(encoding="utf-8"), parameters, q), encoding="utf-8"
            )

        try:
            result, _ = self._run_dsqgen_with_log(
                cmd,
                opt,
                base_query_id,
                variant,
                scale_factor=scale_factor,
                capture_log=False,
                edit_workdir=substitute,
            )
        except FileNotFoundError:
            raise TPCDSError(f"dsqgen binary not found at {self.dsqgen_path}") from None

        sql_query = self._extract_sql_from_output(result.stdout, base_query_id, variant)
        return self._select_multi_part(sql_query, base_query_id, variant) if is_multi_part else sql_query


class TPCDSQueries:
    def __init__(self) -> None:
        self.dsqgen = DSQGenBinary()

    def get_query(
        self,
        query_id: Union[int, str],
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: Optional[int] = None,
        dialect: str = "netezza",
    ) -> str:
        if isinstance(query_id, int) and not (1 <= query_id <= 99):
            raise ValueError(f"Query ID must be 1-99, got {query_id}")
        return self.dsqgen.generate(
            query_id,
            seed=seed,
            scale_factor=scale_factor,
            stream_id=stream_id,
            dialect=dialect,
        )

    def get_all_queries(self, **kwargs: Union[str, int, float]) -> dict[Union[int, str], str]:
        results = {}

        for i in range(1, 100):
            try:
                results[i] = self.get_query(i, **kwargs)
            except (ValueError, TPCDSError):
                continue

        for query_id in self.dsqgen.get_available_queries():
            if not query_id.isdigit():
                try:
                    results[query_id] = self.get_query(query_id, **kwargs)
                except (ValueError, TPCDSError):
                    continue

        return results

    def get_stream_queries(self, stream_count: int = 1, **kwargs) -> dict[int, dict[Union[int, str], str]]:
        streams = {}

        for stream_id in range(1, stream_count + 1):
            stream_kwargs = kwargs.copy()
            stream_kwargs["stream_id"] = stream_id

            if "seed" in stream_kwargs and stream_kwargs["seed"] is not None:
                stream_kwargs["seed"] = stream_kwargs["seed"] + stream_id

            streams[stream_id] = self.get_all_queries(**stream_kwargs)

        return streams

    def get_supported_dialects(self) -> set[str]:
        return self.dsqgen.get_supported_dialects()

    def get_available_queries(self) -> list[str]:
        return self.dsqgen.get_available_queries()

    def validate_query_id(self, query_id: Union[int, str]) -> bool:
        return self.dsqgen.validate_query_id(query_id)

    def clear_cache(self) -> None:
        self.dsqgen.clear_cache()
