from __future__ import annotations

import csv
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Context, Decimal, DecimalException
from math import isfinite, isnan
from pathlib import Path
from sys import float_info

from benchbox.core.tpcdi.sources import recount
from benchbox.core.tpcdi.sources.recount import BATCH_IDS, RecountError, batch_dir, check_deadline, read_batch_date

AUDIT_HEADER = "DataSet, BatchID ,Date , Attribute , Value, DValue"
LINE_END = "\r\n"
AUDIT_SUFFIX = "_audit.csv"
GENERATOR_AUDIT = f"Generator{AUDIT_SUFFIX}"
FINWIRE_PATTERN = re.compile(r"^FINWIRE\d{4}Q[1-4]$")

REFERENCE_SOURCES = ("Date.txt", "Industry.txt", "StatusType.txt", "TaxRate.txt", "Time.txt", "TradeType.txt")
DATE_SOURCE = "Date.txt"
DATE_COLUMN = 1

TRADE_SOURCE = "Trade.txt"
TRADE_HISTORY_SOURCE = "TradeHistory.txt"
CASH_SOURCE = "CashTransaction.txt"
HOLDING_SOURCE = "HoldingHistory.txt"
WATCH_SOURCE = "WatchHistory.txt"
MARKET_SOURCE = "DailyMarket.txt"
PROSPECT_SOURCE = "Prospect.csv"
BROKER_SOURCE = "HR.csv"
ACCOUNT_SOURCE = "Account.txt"

BROKER_JOB_CODE = 314
BROKER_JOB_COLUMN = 5
CANCELED = "CNCL"
INACTIVE = "INAC"
ACTIVE = "ACTV"
INSERT = "I"
UPDATE = "U"
NOT_APPLICABLE = -1

TRADE_COLUMNS = 14
TRADE_STATUS_COLUMN = 2
TRADE_TYPE_COLUMN = 3
TRADE_QUANTITY_COLUMN = 6
TRADE_PRICE_COLUMN = 10
TRADE_CHARGE_COLUMN = 11
TRADE_COMMISSION_COLUMN = 12
INCREMENTAL_OFFSET = 2
TRADE_HISTORY_COLUMNS = 3
WATCH_ACTION_COLUMN = 3
ACCOUNT_COLUMNS = 8
ACCOUNT_STATUS_COLUMN = 7
PROSPECT_AGENCY_COLUMN = 0
PROSPECT_MATCH_COLUMNS = (2, 1, 5, 6, 7)
FINWIRE_TYPE_OFFSET = 15
MAX_TRADE_ID = 1 << 31
TRADE_VALUE_CONTEXT = Context(prec=MAX_PREC, Emin=MIN_EMIN, Emax=MAX_EMAX)
TRADE_VALUE_LOWER_BOUND_FACTOR = 1 - 8 * float_info.epsilon

ONE_DAY_MS = 86_400_000
ONE_QUARTER_MS = 7_889_400_000
ONE_YEAR_MS = 31_557_600_000
MAX_JAVA_PLAIN_DOUBLE = 10_000_000.0
FIRST_FINWIRE_DATE = date(1967, 1, 1)
SCALE_FACTOR_UNITS = 1000.0

GENERATOR_LAYOUT: tuple[tuple[str, str | None], ...] = (
    ("SF", None),
    ("AuditingAndReportingSystemActive", "1.0"),
    ("PermuationReferenceGenerator_ErrorCheckDisabled", "0.0"),
    ("ONE_DAY_IN_MILLISECONDS", "86400000"),
    ("ONE_QUARTER_IN_MILLISECONDS", "7889400000"),
    ("ONE_YEAR_IN_MILLISECONDS", "31557600000"),
    ("PERCENT_NULL", "0.05"),
    ("FIRST_BATCH_DATE_START", None),
    ("NUMBER_OF_INCREMENTAL_BATCHES", None),
    ("DateBeginDate", None),
    ("DateEndDate", None),
    ("HRScaling", "5.0"),
    ("HRBrokerScale", "0.3"),
    ("CScaling", "0.005"),
    ("CInsertPct", "0.7"),
    ("CInactPct", "0.1"),
    ("CUpdatePct", "0.2"),
    ("CFieldUpdatePct", "0.2"),
    ("CMultipleRecPerDayPct", "0.1"),
    ("AScaling", "0.01"),
    ("AInsertPct", "0.7"),
    ("AInactPct", "0.1"),
    ("AUpdatePct", "0.2"),
    ("AFieldUpdatePct", "0.2"),
    ("CMScaling", "5.0"),
    ("CMNewCustPct", "0.6"),
    ("CMInactCustPct", "0.02"),
    ("CMUpdateCustPct", "0.08"),
    ("CMAddAcctPct", "0.2"),
    ("CMCloseAcctPct", "0.02"),
    ("CMUpdateAcctPct", "0.08"),
    ("CMAcctCTierErrPct", "0.001"),
    ("CMAcctDOBErrPct", "0.001"),
    ("CMFieldUpdatePct", "0.5"),
    ("CMExcPct", "0.02"),
    ("CMAcctPerCustomerMax", "3.0"),
    ("CMMultipleRecPerDayPct", "0.01"),
    ("CMFinalRowCount", None),
    ("CMminHistoricalSize", None),
    ("CMRowsPerUpdate", None),
    ("CMUpdateLastID", None),
    ("CMHistoricalSize", None),
    ("CMBeginDate", None),
    ("CMEndDate", None),
    ("PHistScaling", "5.0"),
    ("PNewPct", "0.3"),
    ("PUpdatedPct", "0.4"),
    ("PDeletedPct", "0.3"),
    ("PIncScaling", "5.0"),
    ("PMatchPct", "0.25"),
    ("FWCMPScaling", "0.5"),
    ("FWSECScaling", "0.8"),
    ("FWBeginDate", None),
    ("FWEndDate", None),
    ("FWSPRatingErrPct", "0.1"),
    ("FWCIKPct", "0.5"),
    ("FWQuarters", None),
    ("FWCMPsPerQuarter", None),
    ("FWSECsPerQuarter", None),
    ("THistScaling", "130.0"),
    ("TIncScaling", "1.3"),
    ("TLBRatio", "0.2"),
    ("TLSRatio", "0.3"),
    ("TMBRatio", "0.2"),
    ("TMSRatio", "0.3"),
    ("TPNDGRatio", "0.2"),
    ("TSMBDRatio", "0.3"),
    ("TCMPLRatio", "0.2"),
    ("TSETLRatio", "0.3"),
    ("TLBCNCLRatio", "0.1"),
    ("TCommInvalidRatio", "0.0001"),
    ("TChargeInvalidRatio", "0.0001"),
    ("TMaxSubmitTime", "7776000.0"),
    ("TMaxCompleteTime", "300.0"),
    ("TMaxCashedTime", "432000.0"),
    ("THistBeginDate", None),
    ("THistEndDate", None),
    ("TLBPerc", "0.3"),
    ("TLSPerc", "0.3"),
    ("TMBPerc", "0.2"),
    ("TMSPerc", "0.2"),
    ("TSUpdateCount", None),
    ("TSTradesPerDay", None),
    ("DMBeginDate", None),
    ("DMEndDate", None),
    ("WHScalingH", "300.0"),
    ("WHScalingI", "100.0"),
    ("WHBeginDate", None),
    ("WHEndDate", None),
    ("WHActivePct", "0.8"),
)


@dataclass(frozen=True, slots=True)
class AuditRow:
    data_set: str
    batch: int
    date: str
    attribute: str
    value: str
    dvalue: str

    def line(self) -> str:
        return ",".join((self.data_set, str(self.batch), self.date, self.attribute, self.value, self.dvalue))


AnswerKey = dict[str, tuple[AuditRow, ...]]


def _count_row(data_set: str, batch: int, attribute: str, count: int) -> AuditRow:
    return AuditRow(data_set, batch, "", attribute, str(count), "")


def _source(directory: Path, name: str) -> Path:
    path = directory / name
    if not path.is_file():
        raise RecountError(f"{path} does not exist")
    return path


def _count_records(path: Path) -> int:
    total = 0
    last = b"\n"
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            total += chunk.count(b"\n")
            last = chunk[-1:]
            check_deadline()
    return total + (last != b"\n")


def _fields(path: Path, minimum: int, delimiter: str = "|") -> Iterator[list[str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        for number, line in enumerate(handle, start=1):
            fields = line.rstrip("\r\n").split(delimiter)
            if len(fields) < minimum:
                raise RecountError(f"{path} line {number} has {len(fields)} fields, expected at least {minimum}")
            yield fields
            if number % recount.CHECK_EVERY_RECORDS == 0:
                check_deadline()


def _integer(text: str, path: Path, what: str) -> int:
    try:
        return int(text)
    except ValueError:
        raise RecountError(f"{path} holds {text!r} where {what} must be an integer") from None


def _decimal(text: str, path: Path, what: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise RecountError(f"{path} holds {text!r} where {what} must be a number") from None


def _trade_type_code(trade_type: str, path: Path) -> int:
    if len(trade_type) != 3 or trade_type[1] not in "LM" or trade_type[2] not in "BS":
        raise RecountError(f"{path} holds trade type {trade_type!r}, expected TLB, TLS, TMB or TMS")
    return (1 if trade_type[1] == "L" else 3) + (0 if trade_type[2] == "B" else 1)


def _remember_trade_type(codes: bytearray, trade_id: int, code: int, path: Path) -> None:
    if not 0 <= trade_id < MAX_TRADE_ID:
        raise RecountError(f"{path} holds trade id {trade_id}, outside 0..{MAX_TRADE_ID - 1}")
    if trade_id >= len(codes):
        codes.extend(bytes(max(trade_id + 1, 2 * len(codes)) - len(codes)))
    codes[trade_id] = code


def trade_flags(fields: list[str], offset: int, path: Path) -> tuple[bool, bool, bool]:
    canceled = fields[TRADE_STATUS_COLUMN + offset] == CANCELED
    price = fields[TRADE_PRICE_COLUMN + offset]
    if not price:
        return canceled, False, False
    approx_price = _decimal(price, path, "T_TRADE_PRICE")
    quantity = _integer(fields[TRADE_QUANTITY_COLUMN + offset], path, "T_QTY")
    value = approx_price * quantity
    commission = fields[TRADE_COMMISSION_COLUMN + offset]
    charge = fields[TRADE_CHARGE_COLUMN + offset]
    approx_commission = _decimal(commission, path, "T_COMM")
    approx_charge = _decimal(charge, path, "T_CHRG")
    lower_bound = value * TRADE_VALUE_LOWER_BOUND_FACTOR
    if (
        approx_commission < lower_bound
        and approx_charge < lower_bound
        and approx_price >= float_info.min
        and quantity > 0
        and isfinite(value)
    ):
        return canceled, False, False
    try:
        exact_price = Decimal(price)
        if exact_price.is_finite():
            exact_value = TRADE_VALUE_CONTEXT.multiply(exact_price, quantity)
            return (
                canceled,
                not isnan(approx_commission) and Decimal(commission) > exact_value,
                not isnan(approx_charge) and Decimal(charge) > exact_value,
            )
    except DecimalException:
        pass
    return canceled, approx_commission > value, approx_charge > value


def _trade_rows(path: Path, batch: int, codes: bytearray | None) -> tuple[AuditRow, ...]:
    offset = 0 if batch == 1 else INCREMENTAL_OFFSET
    records = new = canceled = invalid_commission = invalid_charge = 0
    for fields in _fields(path, TRADE_COLUMNS + offset):
        records += 1
        if batch == 1 or fields[0] == INSERT:
            new += 1
        flags = trade_flags(fields, offset, path)
        canceled += flags[0]
        invalid_commission += flags[1]
        invalid_charge += flags[2]
        if codes is not None:
            _remember_trade_type(
                codes,
                _integer(fields[0], path, "T_ID"),
                _trade_type_code(fields[TRADE_TYPE_COLUMN + offset], path),
                path,
            )
    return (
        _count_row("DimTrade", batch, "T_Records", records),
        _count_row("DimTrade", batch, "T_NEW", new),
        _count_row("DimTrade", batch, "T_CanceledTrades", canceled),
        _count_row("DimTrade", batch, "T_InvalidCommision", invalid_commission),
        _count_row("DimTrade", batch, "T_InvalidCharge", invalid_charge),
    )


def _trade_history_rows(path: Path, codes: bytearray) -> tuple[AuditRow, ...]:
    records = canceled = 0
    by_type = [0, 0, 0, 0, 0]
    for fields in _fields(path, TRADE_HISTORY_COLUMNS):
        records += 1
        canceled += fields[2] == CANCELED
        trade_id = _integer(fields[0], path, "TH_T_ID")
        code = codes[trade_id] if 0 <= trade_id < len(codes) else 0
        if not code:
            raise RecountError(f"{path} names trade {trade_id}, which {TRADE_SOURCE} does not hold")
        by_type[code] += 1
    return (
        _count_row("DimTradeHistory", 1, "TH_Records", records),
        _count_row("DimTradeHistory", 1, "TH_TLBTrades", by_type[1]),
        _count_row("DimTradeHistory", 1, "TH_TLSTrades", by_type[2]),
        _count_row("DimTradeHistory", 1, "TH_TMBTrades", by_type[3]),
        _count_row("DimTradeHistory", 1, "TH_TMSTrades", by_type[4]),
        _count_row("DimTradeHistory", 1, "TH_CanceledLTrades", canceled),
    )


def _cash_rows(path: Path, batch: int) -> tuple[AuditRow, ...]:
    records = _count_records(path)
    return (
        _count_row("DimTradeHistory", batch, "CT_Records", records),
        _count_row("DimTradeHistory", batch, "CT_Trades", records),
        _count_row("DimTradeHistory", batch, "CT_AccountsCreations", 0),
        _count_row("DimTradeHistory", batch, "CT_UpdatedAccounts", 0),
    )


def _watch_rows(path: Path, batch: int) -> tuple[AuditRow, ...]:
    column = WATCH_ACTION_COLUMN + (0 if batch == 1 else INCREMENTAL_OFFSET)
    records = active = 0
    for fields in _fields(path, column + 1):
        records += 1
        active += fields[column].startswith("A")
    return (
        _count_row("FactWatches", batch, "WH_ACTIVE", active),
        _count_row("FactWatches", batch, "WH_RECORDS", records),
    )


def _broker_rows(path: Path) -> tuple[AuditRow, ...]:
    brokers = 0
    with path.open("r", encoding="utf-8", newline="") as handle:
        for number, row in enumerate(csv.reader(handle), start=1):
            if len(row) <= BROKER_JOB_COLUMN:
                raise RecountError(f"{path} line {number} has {len(row)} fields, expected {BROKER_JOB_COLUMN + 1}")
            job = row[BROKER_JOB_COLUMN].strip()
            brokers += bool(job) and _integer(job, path, "HR_JOB_CODE") == BROKER_JOB_CODE
            if number % recount.CHECK_EVERY_RECORDS == 0:
                check_deadline()
    return (_count_row("DimBroker", 1, "HR_BROKERS", brokers),)


def _prospect_rows(
    path: Path, batch: int, customer_keys: set[tuple[str, ...]], seen_agencies: set[str]
) -> tuple[AuditRow, ...]:
    records = matching = new = 0
    agencies: set[str] = set()
    first, last, line1, line2, zip_code = PROSPECT_MATCH_COLUMNS
    width = max((PROSPECT_AGENCY_COLUMN, *PROSPECT_MATCH_COLUMNS)) + 1
    with path.open("r", encoding="utf-8", newline="") as handle:
        for number, row in enumerate(csv.reader(handle), start=1):
            if len(row) < width:
                raise RecountError(f"{path} line {number} has {len(row)} fields, expected at least {width}")
            records += 1
            key = (
                recount.normalize_match_text(row[first]),
                recount.normalize_match_text(row[last]),
                recount.normalize_match_text(row[line1]),
                recount.normalize_match_text(row[line2]),
                recount.normalize_match_text(row[zip_code]),
            )
            matching += key in customer_keys
            agency = row[PROSPECT_AGENCY_COLUMN]
            new += agency not in seen_agencies
            agencies.add(agency)
            if number % recount.CHECK_EVERY_RECORDS == 0:
                check_deadline()
    seen_agencies |= agencies
    return (
        _count_row("Prospect", batch, "P_C_MATCHING", matching),
        _count_row("Prospect", batch, "P_RECORDS", records),
        _count_row("Prospect", batch, "P_NEW", new),
    )


def _customer_rows(staging_dir: Path, batch: int, customer_keys: set[tuple[str, ...]]) -> tuple[AuditRow, ...]:
    kinds: dict[str, int] = {}
    inactive = updated = new = 0
    attributes = dict.fromkeys(recount.ATTRIBUTES, 0)
    for record in recount.customer_records(staging_dir, batch):
        kinds[record.kind] = kinds.get(record.kind, 0) + 1
        if batch > 1:
            new += record.kind == INSERT
            updated += record.kind == UPDATE and record.status != INACTIVE
            inactive += record.status == INACTIVE
        attributes[recount.TIER_ATTRIBUTE] += record.tier_invalid
        attributes[recount.DOB_TOO_OLD_ATTRIBUTE] += record.too_old
        attributes[recount.DOB_TOO_YOUNG_ATTRIBUTE] += record.too_young
        if record.match_key is not None:
            customer_keys.add(record.match_key)
    if batch == 1:
        new, updated, inactive = kinds.get("NEW", 0), kinds.get("UPDCUST", 0), kinds.get("INACT", 0)
    customer = recount.DATA_SET
    rows = (
        _count_row(customer, batch, "C_NEW", new),
        _count_row(customer, batch, "C_UPDCUST", updated),
        _count_row(customer, batch, "C_ID_HIST", 0),
        _count_row(customer, batch, "C_INACT", inactive),
        _count_row(customer, batch, recount.DOB_TOO_OLD_ATTRIBUTE, attributes[recount.DOB_TOO_OLD_ATTRIBUTE]),
        _count_row(customer, batch, recount.DOB_TOO_YOUNG_ATTRIBUTE, attributes[recount.DOB_TOO_YOUNG_ATTRIBUTE]),
        _count_row(customer, batch, recount.TIER_ATTRIBUTE, attributes[recount.TIER_ATTRIBUTE]),
    )
    if batch > 1:
        return rows
    accounts = (
        _count_row("DimAccount", batch, "CA_ADDACCT", kinds.get("ADDACCT", 0)),
        _count_row("DimAccount", batch, "CA_CLOSEACCT", kinds.get("CLOSEACCT", 0)),
        _count_row("DimAccount", batch, "CA_UPDACCT", kinds.get("UPDACCT", 0)),
        _count_row("DimAccount", batch, "CA_ID_HIST", NOT_APPLICABLE),
    )
    return accounts + rows


def _account_rows(path: Path, batch: int) -> tuple[AuditRow, ...]:
    added = closed = updated = 0
    for fields in _fields(path, ACCOUNT_COLUMNS):
        status = fields[ACCOUNT_STATUS_COLUMN]
        if fields[0] == INSERT:
            added += 1
        elif fields[0] == UPDATE:
            closed += status == INACTIVE
            updated += status == ACTIVE
    return (
        _count_row("DimAccount", batch, "CA_ADDACCT", added),
        _count_row("DimAccount", batch, "CA_CLOSEACCT", closed),
        _count_row("DimAccount", batch, "CA_UPDACCT", updated),
        _count_row("DimAccount", batch, "CA_ID_HIST", NOT_APPLICABLE),
    )


def _finwire_rows(path: Path) -> tuple[AuditRow, ...]:
    counts = {"S": 0, "C": 0, "F": 0}
    for fields in _fields(path, 1, delimiter="\0"):
        kind = fields[0][FINWIRE_TYPE_OFFSET : FINWIRE_TYPE_OFFSET + 1]
        if kind in counts:
            counts[kind] += 1
    return (
        _count_row("DimSecurity", 1, "FW_SEC", counts["S"]),
        _count_row("DimSecurity", 1, "FW_SEC_DUP", NOT_APPLICABLE),
        _count_row("DimCompany", 1, "FW_CMP", counts["C"]),
        _count_row("DimCompany", 1, "FW_CMP_DUP", NOT_APPLICABLE),
        _count_row("Financial", 1, "FW_FIN", counts["F"]),
        _count_row("Financial", 1, "FW_FIN_DUP", NOT_APPLICABLE),
    )


def _date_bounds(path: Path) -> tuple[date, date]:
    first = last = None
    for fields in _fields(path, DATE_COLUMN + 1):
        try:
            value = date.fromisoformat(fields[DATE_COLUMN])
        except ValueError:
            raise RecountError(f"{path} holds {fields[DATE_COLUMN]!r}, which is not a YYYY-MM-DD date") from None
        if first is None:
            first = value
        last = value
    if first is None or last is None:
        raise RecountError(f"{path} holds no dates")
    return first, last


def _batch_rows(batch: int, first_day: date, last_day: date) -> tuple[AuditRow, ...]:
    return (
        AuditRow("Batch", batch, first_day.isoformat(), "FirstDay", "", ""),
        AuditRow("Batch", batch, last_day.isoformat(), "LastDay", "", ""),
    )


def _years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=day.day - 1)


def _before_by_milliseconds(day: date, milliseconds: int) -> date:
    moment = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(milliseconds=milliseconds)
    return moment.date()


def _long_up(value: float) -> int:
    whole = int(value)
    return whole + 1 if value > whole else whole


def _java_double(value: float) -> str:
    if not 0 < abs(value) < MAX_JAVA_PLAIN_DOUBLE:
        raise RecountError(f"scale factor value {value!r} is outside the range the generator prints as a plain decimal")
    return repr(float(value))


def _days_between(earlier: date, later: date) -> int:
    return (later - earlier).days


def generator_rows(
    scale_factor: float, first_batch_date: date, date_begin: date, date_end: date, incremental_batches: int
) -> tuple[AuditRow, ...]:
    if not scale_factor > 0:
        raise RecountError(f"scale factor must be positive, got {scale_factor!r}")
    sf = float(scale_factor) * SCALE_FACTOR_UNITS
    first_batch_end = first_batch_date + timedelta(days=1)
    hist_begin = _years_before(first_batch_date, 5)
    final_rows = int(5.0 * sf)
    min_historical = int((1 - 0.7) * 0.01 * sf)
    rows_per_update = _long_up((1 - 0.7) * 0.005 * sf + 0.01 * sf)
    update_last_id = int((final_rows - min_historical) / rows_per_update)
    historical_size = final_rows - rows_per_update * update_last_id
    quarters = int((_days_between(FIRST_FINWIRE_DATE, first_batch_end) * ONE_DAY_MS + ONE_DAY_MS) / ONE_QUARTER_MS)
    update_days = _days_between(hist_begin, first_batch_end)
    computed: dict[str, tuple[str, str]] = {
        "SF": ("", _java_double(sf)),
        "FIRST_BATCH_DATE_START": (first_batch_date.isoformat(), ""),
        "NUMBER_OF_INCREMENTAL_BATCHES": ("", _java_double(float(incremental_batches))),
        "DateBeginDate": (date_begin.isoformat(), ""),
        "DateEndDate": ((date_end + timedelta(days=1)).isoformat(), ""),
        "CMFinalRowCount": ("", str(final_rows)),
        "CMminHistoricalSize": ("", str(min_historical)),
        "CMRowsPerUpdate": ("", str(rows_per_update)),
        "CMUpdateLastID": ("", str(update_last_id)),
        "CMHistoricalSize": ("", str(historical_size)),
        "CMBeginDate": (_years_before(first_batch_date, 10).isoformat(), ""),
        "CMEndDate": (first_batch_end.isoformat(), ""),
        "FWBeginDate": (_before_by_milliseconds(first_batch_date, 50 * ONE_YEAR_MS).isoformat(), ""),
        "FWEndDate": (first_batch_date.isoformat(), ""),
        "FWQuarters": ("", str(quarters)),
        "FWCMPsPerQuarter": ("", str(int(0.5 * sf / quarters))),
        "FWSECsPerQuarter": ("", str(int(0.8 * sf / (quarters - 1)))),
        "THistBeginDate": (_before_by_milliseconds(first_batch_date, 5 * ONE_YEAR_MS).isoformat(), ""),
        "THistEndDate": (first_batch_date.isoformat(), ""),
        "TSUpdateCount": ("", _java_double(float(update_days + 1))),
        "TSTradesPerDay": ("", str(_long_up(130.0 * sf / update_days))),
        "DMBeginDate": (hist_begin.isoformat(), ""),
        "DMEndDate": (first_batch_date.isoformat(), ""),
        "WHBeginDate": (hist_begin.isoformat(), ""),
        "WHEndDate": (first_batch_date.isoformat(), ""),
    }
    rows = []
    for attribute, literal in GENERATOR_LAYOUT:
        day, number = computed[attribute] if literal is None else ("", literal)
        rows.append(AuditRow("Generator", 1, day, attribute, "", number))
    return tuple(rows)


def _incremental_batches(staging_dir: Path) -> int:
    return sum(1 for batch in BATCH_IDS if batch > 1 and (staging_dir / f"Batch{batch}").is_dir())


def _historical_files(
    directory: Path, customer_keys: set[tuple[str, ...]], seen_agencies: set[str], staging_dir: Path
) -> AnswerKey:
    files: AnswerKey = {}
    codes = bytearray()
    files["Trade"] = _trade_rows(_source(directory, TRADE_SOURCE), 1, codes)
    files["TradeHistory"] = _trade_history_rows(_source(directory, TRADE_HISTORY_SOURCE), codes)
    files["CashTransaction"] = _cash_rows(_source(directory, CASH_SOURCE), 1)
    files["HoldingHistory"] = (
        _count_row("FactHoldings", 1, "HH_RECORDS", _count_records(_source(directory, HOLDING_SOURCE))),
    )
    files["WatchHistory"] = _watch_rows(_source(directory, WATCH_SOURCE), 1)
    files["DailyMarket"] = (
        _count_row("FactMarketHistory", 1, "DM_RECORDS", _count_records(_source(directory, MARKET_SOURCE))),
    )
    files["HR"] = _broker_rows(_source(directory, BROKER_SOURCE))
    files["CustomerMgmt"] = _customer_rows(staging_dir, 1, customer_keys)
    files["Prospect"] = _prospect_rows(_source(directory, PROSPECT_SOURCE), 1, customer_keys, seen_agencies)
    for name in REFERENCE_SOURCES:
        _source(directory, name)
        files[Path(name).stem] = ()
    for path in sorted(directory.iterdir()):
        if FINWIRE_PATTERN.match(path.name) and path.is_file():
            files[path.name] = _finwire_rows(path)
    return files


def _incremental_files(
    directory: Path, staging_dir: Path, batch: int, customer_keys: set[tuple[str, ...]], seen_agencies: set[str]
) -> AnswerKey:
    files: AnswerKey = {}
    files["Account"] = _account_rows(_source(directory, ACCOUNT_SOURCE), batch)
    files["Customer"] = _customer_rows(staging_dir, batch, customer_keys)
    files["Trade"] = _trade_rows(_source(directory, TRADE_SOURCE), batch, None)
    files["CashTransaction"] = _cash_rows(_source(directory, CASH_SOURCE), batch)
    files["HoldingHistory"] = (
        _count_row("FactHoldings", batch, "HH_RECORDS", _count_records(_source(directory, HOLDING_SOURCE))),
    )
    files["WatchHistory"] = _watch_rows(_source(directory, WATCH_SOURCE), batch)
    files["DailyMarket"] = (
        _count_row("FactMarketHistory", batch, "DM_RECORDS", _count_records(_source(directory, MARKET_SOURCE))),
    )
    files["Prospect"] = _prospect_rows(_source(directory, PROSPECT_SOURCE), batch, customer_keys, seen_agencies)
    return files


def build_answer_key(staging_dir: Path | str, scale_factor: float) -> AnswerKey:
    root = Path(staging_dir)
    key: AnswerKey = {}
    customer_keys: set[tuple[str, ...]] = set()
    seen_agencies: set[str] = set()
    first_directory = batch_dir(root, 1)
    date_begin, date_end = _date_bounds(_source(first_directory, DATE_SOURCE))
    for batch in BATCH_IDS:
        directory = batch_dir(root, batch)
        batch_date = read_batch_date(root, batch)
        if batch == 1:
            files = _historical_files(directory, customer_keys, seen_agencies, root)
            key[f"Batch{batch}_audit.csv"] = _batch_rows(batch, date_begin, batch_date)
        else:
            files = _incremental_files(directory, root, batch, customer_keys, seen_agencies)
            key[f"Batch{batch}_audit.csv"] = _batch_rows(batch, batch_date, batch_date)
        for name, rows in files.items():
            key[f"Batch{batch}/{name}{AUDIT_SUFFIX}"] = rows
    first_batch_date = read_batch_date(root, 1)
    key[GENERATOR_AUDIT] = generator_rows(
        scale_factor, first_batch_date, date_begin, date_end, _incremental_batches(root)
    )
    return dict(sorted(key.items()))


def render_audit_file(rows: tuple[AuditRow, ...]) -> str:
    return AUDIT_HEADER + LINE_END + "".join(row.line() + LINE_END for row in rows)


def write_answer_key(key: AnswerKey, output_dir: Path | str) -> list[Path]:
    root = Path(output_dir)
    written: list[Path] = []
    for relative, rows in key.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.write(render_audit_file(rows))
        written.append(path)
    return written
