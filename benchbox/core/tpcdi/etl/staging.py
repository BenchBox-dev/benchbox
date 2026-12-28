from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from benchbox.core.tpcdi import step_timings, xml_client
from benchbox.core.tpcdi.etl import apply
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN, parse_ingest_spec, prepared_paths, resolve_paths
from benchbox.core.tpcdi.etl.render import SOURCE_DIALECT, execute_statements, render_sql, statement_parameters
from benchbox.core.tpcdi.hooks import TPCDIRuntime, default_runtime
from benchbox.core.tpcdi.platform_profile import TPCDIPlatformProfile
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import parse_sql_statements, sql_expressions
from benchbox.utils.duckdb_paths import duckdb_hidden_compression, duckdb_path

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.historical import TransformStep

ETL_DIR = Path(__file__).resolve().parent
INGEST_DIR = ETL_DIR / "ingest"
SOURCE_RELATION_PREFIX = "tpcdi_src_"
REPLACE_TABLE_FUNCTION = "replace_table_function"
REPLACE_CTE = "replace_cte"
XML_FIELDS_CTE = "fields"


@dataclass(frozen=True)
class IngestStep:
    name: str
    table: str
    parameter: str
    source: str
    loads_into_existing_table: bool
    requires_xml: bool = False
    directory: Path = INGEST_DIR

    @property
    def path(self) -> Path:
        return self.directory / f"{self.name}.sql"


class StepLabel(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def table(self) -> str: ...


@dataclass(frozen=True)
class StepResult:
    step: StepLabel
    rows: int
    seconds: float


@dataclass(frozen=True)
class PreparedSql:
    statements: list[str]
    load: Callable[[Any], None] | None = None
    cleanup: Callable[[Any], None] | None = None
    bound: Mapping[str, Any] = field(default_factory=dict)


INGEST_STEPS: tuple[IngestStep, ...] = (
    IngestStep("dim_date", "DimDate", "date_path", "Date.txt", True),
    IngestStep("dim_time", "DimTime", "time_path", "Time.txt", True),
    IngestStep("industry", "Industry", "industry_path", "Industry.txt", True),
    IngestStep("status_type", "StatusType", "status_type_path", "StatusType.txt", True),
    IngestStep("tax_rate", "TaxRate", "tax_rate_path", "TaxRate.txt", True),
    IngestStep("trade_type", "TradeType", "trade_type_path", "TradeType.txt", True),
    IngestStep("batch_date", "BatchDate", "batch_date_path", "BatchDate.txt", True),
    IngestStep("dim_broker", "DimBroker", "hr_path", "HR.csv", True),
    IngestStep("finwire", "FinWire", "finwire_path", FINWIRE_PATTERN, True),
    IngestStep("customer_mgmt", "CustomerMgmtRaw", "customer_mgmt_path", "CustomerMgmt.xml", False, requires_xml=True),
    IngestStep("prospect", "ProspectRaw", "prospect_path", "Prospect.csv", False),
    IngestStep("trade", "TradeRaw", "trade_path", "Trade.txt", False),
    IngestStep("trade_history", "TradeHistoryRaw", "trade_history_path", "TradeHistory.txt", False),
    IngestStep("holding_history", "HoldingHistoryRaw", "holding_history_path", "HoldingHistory.txt", False),
    IngestStep("watch_history", "WatchHistoryRaw", "watch_history_path", "WatchHistory.txt", False),
    IngestStep("cash_transaction", "CashTransactionRaw", "cash_transaction_path", "CashTransaction.txt", False),
    IngestStep("daily_market", "DailyMarketRaw", "daily_market_path", "DailyMarket.txt", False),
)

STEPS_BY_NAME = {step.name: step for step in INGEST_STEPS}
STEPS_BY_TABLE = {step.table: step for step in INGEST_STEPS}


def batch_directory(source_dir: str | Path, batch_id: int) -> Path:
    return Path(source_dir) / f"Batch{batch_id}"


def step_parameters(source_dir: str | Path, step: IngestStep, batch_id: int) -> dict[str, str | list[str]]:
    path = batch_directory(source_dir, batch_id).resolve() / step.source
    return {step.parameter: prepared_paths(path) or str(path)}


def render_step(step: IngestStep | TransformStep, profile: TPCDIPlatformProfile | None = None) -> list[str]:
    return render_sql(step.path.read_text(encoding="utf-8"), profile)


def source_relation(step: IngestStep | TransformStep) -> str:
    return SOURCE_RELATION_PREFIX + "_".join((*step.path.parent.relative_to(ETL_DIR).parts, step.name))


def _count(connection: Any, table: str) -> int:
    return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def _names_parquet(parameters: Mapping[str, Any]) -> bool:
    return any(
        str(path).endswith(".parquet")
        for value in parameters.values()
        for path in (value if isinstance(value, list) else [value])
    )


def _prepare_files(runtime: TPCDIRuntime, relation: str, sql: str, parameters: Mapping[str, Any]) -> PreparedSql | None:
    spec = parse_ingest_spec(sql)
    if spec is None:
        return None
    paths = resolve_paths(parameters[spec.parameter])
    hooks = runtime.hooks
    return PreparedSql(
        render_sql(
            sql, runtime.profile, before=[(REPLACE_TABLE_FUNCTION, {"function": "read_csv", "table": relation})]
        ),
        lambda connection: hooks.load_files(connection, relation, spec, paths),
        lambda connection: hooks.drop_table(connection, relation),
    )


def _duckdb_file_pattern(value: str) -> str:
    path = Path(value)
    if path.name == FINWIRE_PATTERN:
        return str(Path(duckdb_path(path.parent)) / FINWIRE_PATTERN)
    return duckdb_path(value)


def _read_csv_with_compression(sql: str, codec: str) -> str:
    exp = sql_expressions()
    statements = parse_sql_statements(sql, SOURCE_DIALECT)
    for call in [call for statement in statements for call in statement.find_all(exp.ReadCSV)]:
        option = exp.EQ(this=exp.column("compression"), expression=exp.Literal.string(codec))
        call.append("expressions", option)
    return ";\n".join(statement.sql(dialect=SOURCE_DIALECT) for statement in statements)


def _prepare_native(profile: TPCDIPlatformProfile, sql: str, parameters: Mapping[str, Any]) -> PreparedSql:
    spec = parse_ingest_spec(sql)
    if spec is None:
        return PreparedSql(render_sql(sql, profile))
    value = parameters[spec.parameter]
    codec = duckdb_hidden_compression(value if isinstance(value, list) else [value])
    if codec:
        sql = _read_csv_with_compression(sql, codec)
    pattern = [duckdb_path(path) for path in value] if isinstance(value, list) else _duckdb_file_pattern(value)
    return PreparedSql(render_sql(sql, profile), bound={spec.parameter: pattern})


def _prepare_xml(
    runtime: TPCDIRuntime, relation: str, sql: str, parameters: Mapping[str, Any], parameter: str
) -> PreparedSql:
    hooks = runtime.hooks
    path = parameters[parameter]
    return PreparedSql(
        render_sql(sql, runtime.profile, before=[(REPLACE_CTE, {"name": XML_FIELDS_CTE, "table": relation})]),
        lambda connection: hooks.load_arrow(connection, relation, xml_client.parse(sql, path)),
        lambda connection: hooks.drop_table(connection, relation),
    )


def prepare_sql(
    runtime: TPCDIRuntime,
    relation: str,
    sql: str,
    parameters: Mapping[str, Any],
    *,
    xml_parameter: str | None = None,
) -> PreparedSql:
    profile = runtime.profile
    if xml_parameter is not None:
        return _prepare_xml(runtime, relation, sql, parameters, xml_parameter)
    if profile.native_ingest and not _names_parquet(parameters):
        return _prepare_native(profile, sql, parameters)
    return _prepare_files(runtime, relation, sql, parameters) or PreparedSql(render_sql(sql, profile))


def execute_with_files(
    connection: Any,
    runtime: TPCDIRuntime | None,
    name: str,
    sql: str,
    parameters: Mapping[str, Any],
    *,
    fetch: bool = False,
) -> list[Any]:
    runtime = runtime or default_runtime()
    prepared = prepare_sql(runtime, f"{SOURCE_RELATION_PREFIX}{name}", sql, parameters)
    try:
        if prepared.load is not None:
            prepared.load(connection)
        cursor = None
        values = {**parameters, **prepared.bound}
        for statement in prepared.statements:
            bound = statement_parameters(statement, runtime.dialect, values)
            cursor = runtime.hooks.execute(connection, statement, bound)
        return cursor.fetchall() if fetch else []
    finally:
        if prepared.cleanup is not None:
            prepared.cleanup(connection)


def run_prepared(
    connection: Any,
    prepared: PreparedSql,
    runtime: TPCDIRuntime,
    parameters: Mapping[str, Any],
    *,
    sql: str,
    atomic: bool,
    part: str = "execution",
) -> float:
    started = mono_time()
    values = {**parameters, **prepared.bound}
    try:
        if prepared.load is not None:
            with step_timings.timed("ingest"):
                prepared.load(connection)
        with step_timings.timed(part):
            if atomic:
                apply.run(connection, sql, prepared.statements, runtime, values)
            else:
                execute_statements(connection, prepared.statements, runtime, values)
        return elapsed_seconds(started)
    finally:
        if prepared.cleanup is not None:
            prepared.cleanup(connection)


def prepare_step(
    step: IngestStep | TransformStep, runtime: TPCDIRuntime, sql: str, parameters: Mapping[str, Any]
) -> PreparedSql:
    xml_parameter = step.parameter if isinstance(step, IngestStep) and step.requires_xml else None
    return prepare_sql(runtime, source_relation(step), sql, parameters, xml_parameter=xml_parameter)


def run_step(
    connection: Any,
    step: IngestStep | TransformStep,
    runtime: TPCDIRuntime | None,
    parameters: Mapping[str, Any],
    *,
    table_exists: bool,
) -> StepResult:
    runtime = runtime or default_runtime()
    with step_timings.step(step.name):
        with step_timings.timed("row_counts"):
            before = _count(connection, step.table) if table_exists else 0
        sql = step.path.read_text(encoding="utf-8")
        with step_timings.timed("preparation"):
            prepared = prepare_step(step, runtime, sql, parameters)
        seconds = run_prepared(
            connection,
            prepared,
            runtime,
            parameters,
            sql=sql,
            atomic=bool(getattr(step, "atomic", False)),
            part="ingest" if isinstance(step, IngestStep) else "execution",
        )
        with step_timings.timed("row_counts"):
            rows = _count(connection, step.table) - before
    return StepResult(step, rows, seconds)


def _run_ingest_step(
    connection: Any, source_dir: str | Path, step: IngestStep, batch_id: int, runtime: TPCDIRuntime
) -> StepResult:
    parameters = step_parameters(source_dir, step, batch_id)
    return run_step(connection, step, runtime, parameters, table_exists=step.loads_into_existing_table)


def load_batch(
    connection: Any,
    source_dir: str | Path,
    batch_id: int,
    *,
    steps: Sequence[IngestStep],
    runtime: TPCDIRuntime | None = None,
) -> list[StepResult]:
    runtime = runtime or default_runtime()
    return [_run_ingest_step(connection, source_dir, step, batch_id, runtime) for step in steps]
