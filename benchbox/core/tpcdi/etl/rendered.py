from __future__ import annotations

import hashlib

from benchbox.core.tpcdi.etl import apply
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS, TransformStep
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import ETL_DIR, INGEST_STEPS, IngestStep, source_relation, source_rewrites
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, TPCDIPlatformProfile
from benchbox.core.tpcdi.schema import TPCDISchemaManager

EXECUTION_ORDER: tuple[IngestStep | TransformStep, ...] = (
    *INGEST_STEPS,
    *HISTORICAL_STEPS,
    *INCREMENTAL_INGEST_STEPS,
    *INCREMENTAL_STEPS,
)


def step_statements(step: IngestStep | TransformStep, profile: TPCDIPlatformProfile) -> list[str]:
    sql = step.path.read_text(encoding="utf-8")
    xml_parameter = step.parameter if isinstance(step, IngestStep) and step.requires_xml else None
    return render_sql(sql, profile, before=source_rewrites(profile, source_relation(step), sql, xml_parameter))


def rendered_sql_sha256(profile: TPCDIPlatformProfile, hooks: TPCDIHooks) -> str:
    runtime = TPCDIRuntime(profile, hooks)
    digest = hashlib.sha256()

    def absorb(label: str, statements: list[str]) -> None:
        for statement in statements:
            for executed in hooks.executed_statements(statement):
                digest.update(label.encode())
                digest.update(b"\0")
                digest.update(executed.encode())
                digest.update(b"\0")

    absorb("#schema", TPCDISchemaManager().get_create_table_ddl(profile.dialect, profile))
    for step in EXECUTION_ORDER:
        label = step.path.relative_to(ETL_DIR).as_posix()
        absorb(label, step_statements(step, profile))
        if getattr(step, "atomic", False) and profile.shadow_swap:
            absorb(f"{label}#shadow", apply.shadow_statements(step.path.read_text(encoding="utf-8"), runtime)[1])
    if profile.strategies["apply"] == APPLY_TRANSACTION:
        absorb(
            "#transaction",
            [
                render_sql(sql, profile)[0]
                for sql in (apply.TRANSACTION_BEGIN, apply.TRANSACTION_COMMIT, apply.TRANSACTION_ROLLBACK)
            ],
        )
    return digest.hexdigest()
