from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from benchbox.core.tpcdi.etl.historical import TransformStep
from benchbox.core.tpcdi.etl.staging import ETL_DIR, STEPS_BY_NAME, IngestStep, StepResult, run_step
from benchbox.core.tpcdi.hooks import TPCDIRuntime

INCREMENTAL_DIR = ETL_DIR / "incremental"
INCREMENTAL_INGEST_DIR = INCREMENTAL_DIR / "ingest"

INCREMENTAL_INGEST_STEPS: tuple[IngestStep, ...] = (
    STEPS_BY_NAME["batch_date"],
    STEPS_BY_NAME["prospect"],
    IngestStep("customer", "CustomerRaw", "customer_path", "Customer.txt", False, directory=INCREMENTAL_INGEST_DIR),
    IngestStep("account", "AccountRaw", "account_path", "Account.txt", False, directory=INCREMENTAL_INGEST_DIR),
    IngestStep("trade", "TradeRaw", "trade_path", "Trade.txt", False, directory=INCREMENTAL_INGEST_DIR),
    IngestStep(
        "cash_transaction",
        "CashTransactionRaw",
        "cash_transaction_path",
        "CashTransaction.txt",
        False,
        directory=INCREMENTAL_INGEST_DIR,
    ),
    IngestStep(
        "holding_history",
        "HoldingHistoryRaw",
        "holding_history_path",
        "HoldingHistory.txt",
        False,
        directory=INCREMENTAL_INGEST_DIR,
    ),
    IngestStep(
        "watch_history",
        "WatchHistoryRaw",
        "watch_history_path",
        "WatchHistory.txt",
        False,
        directory=INCREMENTAL_INGEST_DIR,
    ),
    IngestStep(
        "daily_market",
        "DailyMarketRaw",
        "daily_market_path",
        "DailyMarket.txt",
        False,
        directory=INCREMENTAL_INGEST_DIR,
    ),
)

INCREMENTAL_STEPS: tuple[TransformStep, ...] = (
    TransformStep("dim_customer", "DimCustomer", INCREMENTAL_DIR, atomic=True),
    TransformStep("dim_account", "DimAccount", INCREMENTAL_DIR, atomic=True),
    TransformStep("prospect", "Prospect", INCREMENTAL_DIR, atomic=True),
    TransformStep("dim_trade", "DimTrade", INCREMENTAL_DIR, atomic=True),
    TransformStep("fact_cash_balances", "FactCashBalances", INCREMENTAL_DIR),
    TransformStep("fact_holdings", "FactHoldings", INCREMENTAL_DIR),
    TransformStep("fact_watches", "FactWatches", INCREMENTAL_DIR, atomic=True),
    TransformStep("fact_market_history", "FactMarketHistory", INCREMENTAL_DIR),
)


def load_incremental(
    connection: Any,
    batch_id: int,
    *,
    runtime: TPCDIRuntime | None = None,
    steps: Sequence[TransformStep] = INCREMENTAL_STEPS,
    row_counts: dict[str, int] | None = None,
) -> list[StepResult]:
    parameters = {"batch_id": batch_id}
    return [run_step(connection, step, runtime, parameters, table_exists=True, row_counts=row_counts) for step in steps]
