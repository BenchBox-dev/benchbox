from __future__ import annotations

import re
from collections.abc import Callable
from functools import cache

from benchbox.core.tpcdi.appendix import APPENDIX_FILES, load_appendix_sql
from benchbox.core.tpcdi.audit import AUDIT_SQL
from benchbox.core.tpcdi.etl.apply import shadow_statements
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS, TransformStep
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_DIR, INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, IngestStep, prepare_step
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.phases import COMPLETION_RECORD_SQL, LATEST_BATCH_SQL
from benchbox.core.tpcdi.platform_profile import SHADOW_APPLY_STRATEGIES, profile_for
from benchbox.utils.dialect_utils import split_sql_statements

STEPS = (
    *((step.name, step) for step in INGEST_STEPS),
    *(("historical:" + step.name, step) for step in HISTORICAL_STEPS),
    *(("incremental:" + step.name, step) for step in INCREMENTAL_STEPS),
    *(
        ("incremental-ingest:" + step.name, step)
        for step in INCREMENTAL_INGEST_STEPS
        if step.directory == INCREMENTAL_INGEST_DIR
    ),
)

PHASE_STATEMENTS = {
    **AUDIT_SQL,
    "latest_batch": LATEST_BATCH_SQL,
    "completion_record": COMPLETION_RECORD_SQL,
}

APPENDIX_NAMES = tuple(APPENDIX_FILES)


def render_etl_step(step: IngestStep | TransformStep, platform: str) -> Callable[[], str]:
    def render() -> str:
        profile = profile_for(platform, "sql")
        assert profile is not None
        runtime = TPCDIRuntime(profile, TPCDIHooks(), visibility_active=True)
        sql = step.path.read_text(encoding="utf-8")
        if isinstance(step, TransformStep) and step.atomic and profile.strategies["apply"] in SHADOW_APPLY_STRATEGIES:
            _, statements = shadow_statements(sql, runtime)
        else:
            parameters = {step.parameter: step.source} if isinstance(step, IngestStep) else {}
            statements = prepare_step(step, runtime, sql, parameters).statements
        return ";\n".join(statements)

    return render


def render_phase_statement(sql: str, platform: str) -> Callable[[], str]:
    return lambda: ";\n".join(render_sql(sql, profile_for(platform, "sql")))


def render_appendix(name: str, platform: str) -> Callable[[], str]:
    return lambda: load_appendix_sql(name, platform).sql


_BOUNDARY = re.compile(r"\bUNION\b")


def appendix_chunks(sql: str, platform: str) -> tuple[str, ...]:
    dialect = profile_for(platform, "sql").dialect
    return tuple(
        part.strip() for statement in split_sql_statements(sql, dialect) for part in _BOUNDARY.split(statement)
    )


@cache
def rendered_appendix_chunks(name: str, platform: str) -> tuple[str, ...]:
    return appendix_chunks(load_appendix_sql(name, platform).sql, platform)
