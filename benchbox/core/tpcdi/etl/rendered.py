from __future__ import annotations

import hashlib
from collections.abc import Iterable

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.audit import AUDIT_SQL
from benchbox.core.tpcdi.etl import apply
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS, TransformStep
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS, INCREMENTAL_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import (
    ETL_DIR,
    INGEST_STEPS,
    SOURCE_RELATION_PREFIX,
    IngestStep,
    source_relation,
    source_rewrites,
)
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.phases import COMPLETION_RECORD_SQL, LATEST_BATCH_SQL
from benchbox.core.tpcdi.platform_profile import APPLY_TRANSACTION, TPCDIPlatformProfile
from benchbox.core.tpcdi.schema import TPCDISchemaManager

EXECUTION_ORDER: tuple[IngestStep | TransformStep, ...] = (
    *INGEST_STEPS,
    *HISTORICAL_STEPS,
    *INCREMENTAL_INGEST_STEPS,
    *INCREMENTAL_STEPS,
)

AUDIT_RELATIONS = {"dvalues_not_stored": "audit_dvalues", "load_audit": "audit_load"}


def step_statements(step: IngestStep | TransformStep, profile: TPCDIPlatformProfile) -> list[str]:
    sql = step.path.read_text(encoding="utf-8")
    xml_parameter = step.parameter if isinstance(step, IngestStep) and step.requires_xml else None
    return render_sql(sql, profile, before=source_rewrites(profile, source_relation(step), sql, xml_parameter))


def rendered_sql_sha256(profile: TPCDIPlatformProfile, hooks: TPCDIHooks) -> str:
    runtime = TPCDIRuntime(profile, hooks)
    digest = hashlib.sha256()

    def absorb_executed(label: str, statements: Iterable[str]) -> None:
        for statement in statements:
            digest.update(label.encode())
            digest.update(b"\0")
            digest.update(statement.encode())
            digest.update(b"\0")

    def absorb(label: str, statements: Iterable[str]) -> None:
        absorb_executed(
            label, (executed for statement in statements for executed in hooks.executed_statements(statement))
        )

    def absorb_file_ingest(label: str, relation: str, sql: str) -> None:
        if not profile.native_ingest and (spec := parse_ingest_spec(sql)) is not None:
            absorb_executed(f"{label}#file", hooks.file_ingest_statements(relation, spec, ("__tpcdi_input__",)))

    schema = TPCDISchemaManager()
    absorb(
        "#initialize",
        [
            *(
                statement
                for step in (*INGEST_STEPS, *INCREMENTAL_INGEST_STEPS)
                if not step.loads_into_existing_table
                for statement in render_sql(f"DROP TABLE IF EXISTS {step.table}", profile)
            ),
            *(f"DROP TABLE IF EXISTS {table}" for table in reversed(schema.table_order)),
        ],
    )
    absorb("#schema", schema.get_create_table_ddl(profile.dialect, profile))
    absorb(
        "#phase",
        [statement for sql in (LATEST_BATCH_SQL, COMPLETION_RECORD_SQL) for statement in render_sql(sql, profile)],
    )
    for name, sql in AUDIT_SQL.items():
        relation = SOURCE_RELATION_PREFIX + AUDIT_RELATIONS.get(name, name)
        absorb_file_ingest(f"#audit/{name}", relation, sql)
        absorb(f"#audit/{name}", render_sql(sql, profile, before=source_rewrites(profile, relation, sql)))
    absorb("#validation", load_appendix_sql("validation", profile=profile).statements())
    for step in EXECUTION_ORDER:
        label = step.path.relative_to(ETL_DIR).as_posix()
        if isinstance(step, IngestStep):
            absorb_file_ingest(label, source_relation(step), step.path.read_text(encoding="utf-8"))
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
