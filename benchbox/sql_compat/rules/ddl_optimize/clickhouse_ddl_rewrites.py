from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, RewriteDDLPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY
from benchbox.sql_compat.rules._registration import register_ddl_rewrite

LOWERCASE_IDENTIFIERS = "lowercase_identifiers"

register_ddl_rewrite(
    platform="clickhouse",
    rule_name="optimize_table_definition",
    transformer_id="translate_ddl:clickhouse_layout",
    description="Fork translate_ddl writes the ClickHouse table DDL: Nullable only for the listed columns, "
    "ENGINE = MergeTree(), PARTITION BY / ORDER BY / PRIMARY KEY from the tuned layout, ORDER BY tuple() or "
    "the primary-key columns otherwise",
    reason="ClickHouse rejects Nullable(Type) NOT NULL combinations, requires an explicit "
    "ENGINE clause, and MergeTree tables must declare ORDER BY.",
)

REGISTRY.register(
    CompatibilityDecision(
        rule_id="ddl_optimize.clickhouse-local.tpcdi.lowercase_identifiers",
        action=CompatAction.REWRITE_DDL,
        support_level=SupportLevel.REWRITTEN,
        failure_mode=FailureMode.UNSUPPORTED_FEATURE,
        payload=RewriteDDLPayload(
            transformer_id=f"apply_rewrite:{LOWERCASE_IDENTIFIERS}",
            description="Lowercase table and column identifiers in the TPC-DI warehouse DDL.",
            governance_only=True,
        ),
        reason="ClickHouse Local resolves identifiers case-sensitively; TPC-DI queries use lowercase names.",
    ),
    Phase.DDL_OPTIMIZE,
    "clickhouse-local",
    benchmark="tpcdi",
)
