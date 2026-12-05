from __future__ import annotations

from collections.abc import Callable

from benchbox.core.tpcdi.appendix import APPENDIX_FILES, load_appendix_sql
from benchbox.core.tpcdi.audit import AUDIT_SQL
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_DIR, INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, render_step
from benchbox.core.tpcdi.phases import COMPLETION_RECORD_SQL, LATEST_BATCH_SQL
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.platforms.duckdb_tpcdi import WEBBED_LOADED_SQL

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
    "webbed_loaded": WEBBED_LOADED_SQL,
}

APPENDIX_NAMES = tuple(APPENDIX_FILES)


def render_etl_step(step: object, platform: str) -> Callable[[], str]:
    return lambda: ";\n".join(render_step(step, profile_for(platform)))


def render_phase_statement(sql: str, platform: str) -> Callable[[], str]:
    return lambda: ";\n".join(render_sql(sql, profile_for(platform)))


def render_appendix(name: str, platform: str) -> Callable[[], str]:
    return lambda: load_appendix_sql(name, platform).sql
