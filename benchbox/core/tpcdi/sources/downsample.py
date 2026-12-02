from __future__ import annotations

import csv
import hashlib
import re
import shutil
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi.sources import answer_key, digen, recount
from benchbox.core.tpcdi.sources.recount import BATCH_IDS, RecountError, check_deadline

PROVIDERS = {digen.NATIVE_PROVIDER: "benchbox-datagen-downsampled", digen.PROVIDER: "digen-downsampled"}
DOWNSAMPLER_VERSION = "1"
DEFAULT_SEED = 20261201
SOURCE_SCALE = 3
TARGET_SCALES = (0.01, 0.1, 1.0)
COVERED_TAX_RATES = 301

REFERENCE_FILES = ("Date.txt", "Time.txt", "StatusType.txt", "TaxRate.txt", "TradeType.txt", "Industry.txt")
HISTORICAL_BATCH = 1
INCREMENTAL_BATCHES = tuple(batch for batch in BATCH_IDS if batch != HISTORICAL_BATCH)
BATCH_ROW_KEYS = {1: "historical", 2: "incremental_1", 3: "incremental_2"}

ACTION_BLOCK = re.compile(r"\s*<TPCDI:Action\b.*?</TPCDI:Action>", re.DOTALL)
BLOCK_CUSTOMER = re.compile(r'<Customer\s[^>]*?\bC_ID="([^"]*)"')
BLOCK_ACCOUNT = re.compile(r'<Account\s[^>]*?\bCA_ID="([^"]*)"')
BLOCK_BROKER = re.compile(r"<CA_B_ID>\s*([^<\s]*)\s*</CA_B_ID>")
BLOCK_NEW = re.compile(r'ActionType="NEW"')
BLOCK_LOCAL_TAX = re.compile(r"<C_LCL_TX_ID>\s*([^<]*?)\s*</C_LCL_TX_ID>")

TRADE = {1: (0, 5, 8), 2: (2, 7, 10), 3: (2, 7, 10)}
CASH_ACCOUNT = {1: 0, 2: 2, 3: 2}
HOLDING = {1: (0, 1), 2: (2, 3), 3: (2, 3)}
WATCH = {1: (0, 1), 2: (2, 3), 3: (2, 3)}
MARKET_SYMBOL = {1: 1, 2: 3, 3: 3}
TRADE_HISTORY_ID = 0
ACCOUNT_ID, ACCOUNT_BROKER, ACCOUNT_CUSTOMER = 2, 3, 4
CUSTOMER_ID = recount.INCREMENTAL_ID_COLUMN
HR_ID, HR_MANAGER = 0, 1
FINWIRE_TYPE = slice(15, 18)
COMPANY_NAME = slice(18, 78)
COMPANY_CIK = slice(78, 88)
SECURITY_SYMBOL = slice(18, 33)
SECURITY_REFERENCE = 160
FINANCIAL_REFERENCE = 186
CIK_WIDTH = 10
DELIMITER = "|"


class DownsampleError(RuntimeError):
    pass


@dataclass(frozen=True)
class DownsampleResult:
    output_dir: Path
    target_scale: float
    seed: int
    fraction: float
    manifest_hash: str
    source_manifest_hash: str
    customers_kept: int
    coverage_customers: int
    customers_total: int
    file_count: int
    size_bytes: int
    row_counts: dict[str, int]


def _rank(seed: int, stream: str, identifier: str) -> bytes:
    return hashlib.sha256(f"{seed}:{stream}:{identifier}".encode()).digest()


def _pick(identifiers: Iterable[str], count: int, seed: int, stream: str) -> set[str]:
    ranked = sorted(identifiers, key=lambda identifier: _rank(seed, stream, identifier))
    return set(ranked[:count])


def _scaled(fraction: float, total: int) -> int:
    return round(fraction * total)


def _rows(path: Path, minimum: int, delimiter: str = DELIMITER) -> Iterable[tuple[str, list[str]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        for number, line in enumerate(handle, start=1):
            fields = line.rstrip("\r\n").split(delimiter)
            if len(fields) < minimum:
                raise DownsampleError(f"{path} line {number} has {len(fields)} fields, expected at least {minimum}")
            yield line, fields
            if number % recount.CHECK_EVERY_RECORDS == 0:
                check_deadline()


def _filter(
    source: Path, target: Path, minimum: int, keep: Callable[[list[str]], bool], delimiter: str = DELIMITER
) -> int:
    kept = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as writer:
        for line, fields in _rows(source, minimum, delimiter):
            if keep(fields):
                writer.write(line)
                kept += 1
    return kept


def _line_count(path: Path) -> int:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return sum(1 for _ in handle)


def _read_blocks(path: Path) -> tuple[str, list[str], str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        text = handle.read()
    matches = list(ACTION_BLOCK.finditer(text))
    if not matches:
        raise DownsampleError(f"{path} holds no TPCDI:Action elements")
    return text[: matches[0].start()], [match.group(0) for match in matches], text[matches[-1].end() :]


def _block_customer(block: str, path: Path) -> str:
    match = BLOCK_CUSTOMER.search(block)
    if match is None:
        raise DownsampleError(f"{path} holds an action without a Customer C_ID")
    return match.group(1)


@dataclass
class _Source:
    root: Path
    universe: set[str]
    customer_keys: dict[str, set[tuple[str, ...]]]
    account_owner: dict[str, str]
    trade_account: dict[str, str]
    owners: dict[tuple[str, int], set[str]]
    tax_name: dict[str, str]


def _batch_path(root: Path, batch: int, name: str) -> Path:
    path = root / f"Batch{batch}" / name
    if not path.is_file():
        raise DownsampleError(f"{path} does not exist")
    return path


def _owner_of_account(source: _Source, account: str, path: Path) -> str:
    owner = source.account_owner.get(account)
    if owner is None:
        raise DownsampleError(f"{path} names account {account}, which no customer record creates")
    return owner


def _analyse_accounts(source: _Source, tax_names: dict[str, str]) -> dict[str, int]:
    root = source.root
    xml = _batch_path(root, HISTORICAL_BATCH, recount.HISTORICAL_SOURCE)
    _, blocks, _ = _read_blocks(xml)
    first_account_batch: dict[str, int] = {}
    for block in blocks:
        customer = _block_customer(block, xml)
        if BLOCK_NEW.search(block):
            local = BLOCK_LOCAL_TAX.search(block)
            if local is not None and local.group(1) in tax_names:
                source.tax_name.setdefault(customer, tax_names[local.group(1)])
        for account in BLOCK_ACCOUNT.findall(block):
            source.account_owner[account] = customer
            first_account_batch.setdefault(customer, HISTORICAL_BATCH)
    for batch in INCREMENTAL_BATCHES:
        path = _batch_path(root, batch, answer_key.ACCOUNT_SOURCE)
        for _, fields in _rows(path, answer_key.ACCOUNT_COLUMNS):
            source.account_owner[fields[ACCOUNT_ID]] = fields[ACCOUNT_CUSTOMER]
            source.owners[("Account", batch)].add(fields[ACCOUNT_CUSTOMER])
            first_account_batch.setdefault(fields[ACCOUNT_CUSTOMER], batch)
        customers = _batch_path(root, batch, recount.INCREMENTAL_SOURCE)
        for _, fields in _rows(customers, recount.INCREMENTAL_COLUMNS):
            if fields[0] == "I" and fields[-2] in tax_names:
                source.tax_name.setdefault(fields[CUSTOMER_ID], tax_names[fields[-2]])
    return first_account_batch


def _analyse_customers(source: _Source, batch: int, first_account_batch: dict[str, int]) -> None:
    for record in recount.customer_records(source.root, batch):
        source.universe.add(record.customer_id)
        if record.match_key is not None:
            source.customer_keys[record.customer_id].add(record.match_key)
        if batch != HISTORICAL_BATCH:
            source.owners[("Customer", batch)].add(record.customer_id)
            if record.kind == "U" and first_account_batch.get(record.customer_id, batch) < batch:
                source.owners[("AccountOfUpdatedCustomer", batch)].add(record.customer_id)


def _analyse_facts(source: _Source, batch: int) -> None:
    root = source.root
    trade_id, _, account_column = TRADE[batch]
    trades = _batch_path(root, batch, answer_key.TRADE_SOURCE)
    for _, fields in _rows(trades, account_column + 1):
        source.trade_account[fields[trade_id]] = fields[account_column]
        source.owners[("Trade", batch)].add(_owner_of_account(source, fields[account_column], trades))
    cash = _batch_path(root, batch, answer_key.CASH_SOURCE)
    for _, fields in _rows(cash, CASH_ACCOUNT[batch] + 1):
        source.owners[("Cash", batch)].add(_owner_of_account(source, fields[CASH_ACCOUNT[batch]], cash))
    watch = _batch_path(root, batch, answer_key.WATCH_SOURCE)
    for _, fields in _rows(watch, WATCH[batch][1] + 1):
        source.owners[("Watch", batch)].add(fields[WATCH[batch][0]])


def _analyse(root: Path) -> _Source:
    source = _Source(root, set(), defaultdict(set), {}, {}, defaultdict(set), {})
    tax_names = {fields[0]: fields[1] for _, fields in _rows(_batch_path(root, HISTORICAL_BATCH, "TaxRate.txt"), 2)}
    first_account_batch = _analyse_accounts(source, tax_names)
    for batch in BATCH_IDS:
        _analyse_customers(source, batch, first_account_batch)
        _analyse_facts(source, batch)
    for batch in BATCH_IDS:
        holdings = _batch_path(root, batch, answer_key.HOLDING_SOURCE)
        current = HOLDING[batch][1]
        for _, fields in _rows(holdings, current + 1):
            trade = source.trade_account.get(fields[current])
            if trade is None:
                raise DownsampleError(f"{holdings} names trade {fields[current]}, which no trade file holds")
            source.owners[("Holding", batch)].add(_owner_of_account(source, trade, holdings))
    return source


def _choose_customers(source: _Source, fraction: float, seed: int, covered_tax_rates: int) -> tuple[set[str], int]:
    names = sorted(set(source.tax_name.values()))
    if len(names) < covered_tax_rates:
        raise DownsampleError(
            f"the source customers use {len(names)} distinct local tax rates; {covered_tax_rates} must be covered"
        )
    chosen = sorted(names, key=lambda name: _rank(seed, "taxrate", name))[:covered_tax_rates]
    candidates: dict[str, str] = {}
    for customer, name in sorted(source.tax_name.items()):
        best = candidates.get(name)
        if best is None or _rank(seed, "taxcustomer", customer) < _rank(seed, "taxcustomer", best):
            candidates[name] = customer
    kept = {candidates[name] for name in chosen}
    coverage = len(kept)
    wanted = max(1, _scaled(fraction, len(source.universe)))
    if len(kept) < wanted:
        kept |= _pick(source.universe - kept, wanted - len(kept), seed, "customer")
    for role in sorted(source.owners):
        owners = source.owners[role]
        if not owners & kept:
            kept.add(min(owners, key=lambda customer: _rank(seed, "coverage", customer)))
    return kept, coverage


def _write_customer_xml(source: Path, target: Path, customers: set[str]) -> tuple[int, set[str], set[str]]:
    head, blocks, tail = _read_blocks(source)
    kept = [block for block in blocks if _block_customer(block, source) in customers]
    accounts: set[str] = set()
    brokers: set[str] = set()
    for block in kept:
        accounts.update(BLOCK_ACCOUNT.findall(block))
        brokers.update(BLOCK_BROKER.findall(block))
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as writer:
        writer.write(head + "".join(kept) + tail)
    return len(kept), accounts, brokers


def _company_reference(line: str, offset: int, names: dict[str, str], path: Path) -> str:
    reference = line[offset:]
    if len(reference) <= CIK_WIDTH:
        return reference.strip()
    name = reference.strip()
    company = names.get(name)
    if company is None:
        raise DownsampleError(f"{path} refers to company {name!r}, which no CMP record names")
    return company


def _finwire(source_dir: Path, target_dir: Path, symbols: set[str]) -> dict[str, int]:
    paths = sorted(
        path for path in source_dir.iterdir() if path.is_file() and answer_key.FINWIRE_PATTERN.match(path.name)
    )
    if not paths:
        raise DownsampleError(f"{source_dir} holds no FINWIRE files")
    names: dict[str, str] = {}
    references: list[tuple[Path, str]] = []
    for path in paths:
        for _, fields in _rows(path, 1, "\0"):
            line = fields[0]
            kind = line[FINWIRE_TYPE]
            if kind == "CMP":
                names[line[COMPANY_NAME].strip()] = line[COMPANY_CIK]
            elif kind == "SEC" and line[SECURITY_SYMBOL].strip() in symbols:
                references.append((path, line))
    companies = {_company_reference(line, SECURITY_REFERENCE, names, path) for path, line in references}
    counts: dict[str, int] = {}
    for path in paths:

        def keep(fields: list[str], path: Path = path) -> bool:
            line = fields[0]
            kind = line[FINWIRE_TYPE]
            if kind == "CMP":
                return line[COMPANY_CIK] in companies
            if kind == "SEC":
                return line[SECURITY_SYMBOL].strip() in symbols
            if kind == "FIN":
                return _company_reference(line, FINANCIAL_REFERENCE, names, path) in companies
            raise DownsampleError(f"{path} holds a record of unknown type {kind!r}")

        target = target_dir / path.name
        kept = _filter(path, target, 1, keep, "\0")
        if kept:
            counts[path.name] = kept
        else:
            target.unlink()
    return counts


def _broker_closure(path: Path, brokers: set[str]) -> set[str]:
    managers: dict[str, str] = {}
    for _, fields in _rows(path, HR_MANAGER + 1, ","):
        managers[fields[HR_ID]] = fields[HR_MANAGER]
    closed = set(brokers)
    pending = list(brokers)
    while pending:
        manager = managers.get(pending.pop())
        if manager and manager not in closed and manager in managers:
            closed.add(manager)
            pending.append(manager)
    missing = brokers - managers.keys()
    if missing:
        raise DownsampleError(f"{path} lacks broker {sorted(missing)[0]}, which a kept account names")
    return closed


def _prospect_key(row: list[str]) -> tuple[str, ...]:
    return tuple(recount.normalize_match_text(row[column]) for column in answer_key.PROSPECT_MATCH_COLUMNS)


def _prospect_agencies(root: Path, keys: set[tuple[str, ...]], fraction: float, seed: int) -> set[str]:
    matching: set[str] = set()
    everyone: set[str] = set()
    width = max((answer_key.PROSPECT_AGENCY_COLUMN, *answer_key.PROSPECT_MATCH_COLUMNS)) + 1
    for batch in BATCH_IDS:
        path = _batch_path(root, batch, answer_key.PROSPECT_SOURCE)
        for _, fields in _rows(path, width, ","):
            row = next(csv.reader([",".join(fields)]))
            agency = row[answer_key.PROSPECT_AGENCY_COLUMN]
            everyone.add(agency)
            if _prospect_key(row) in keys:
                matching.add(agency)
    others = everyone - matching
    return matching | _pick(others, _scaled(fraction, len(others)), seed, "prospect")


def _filter_prospects(source: Path, target: Path, agencies: set[str]) -> int:
    def keep(fields: list[str]) -> bool:
        return next(csv.reader([",".join(fields)]))[answer_key.PROSPECT_AGENCY_COLUMN] in agencies

    return _filter(source, target, 1, keep, ",")


def _copy(source: Path, target: Path) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return _line_count(target)


def _check_source(source_dir: Path) -> dict[str, Any]:
    manifest = digen.verify_staging(source_dir)
    provider = manifest.get("source", {}).get("provider")
    if provider not in PROVIDERS:
        raise DownsampleError(f"{source_dir} is {provider!r} staging, not native or DIGen output")
    if float(manifest["scale_factor"]) != float(SOURCE_SCALE):
        raise DownsampleError(
            f"{source_dir} is scale factor {manifest['scale_factor']}; the downsampler reads scale factor {SOURCE_SCALE}"
        )
    return manifest


def downsample(
    source_dir: Path | str,
    output_dir: Path | str,
    target_scale: float,
    seed: int = DEFAULT_SEED,
    covered_tax_rates: int = COVERED_TAX_RATES,
) -> DownsampleResult:
    if target_scale not in TARGET_SCALES:
        raise DownsampleError(f"target scale {target_scale!r} is not one of {', '.join(map(str, TARGET_SCALES))}")
    root = Path(source_dir)
    out = Path(output_dir)
    if out.exists() and any(out.iterdir()):
        raise DownsampleError(f"{out} is not empty; name a new output directory")
    source_manifest = _check_source(root)
    fraction = float(target_scale) / SOURCE_SCALE
    try:
        return _downsample(root, out, float(target_scale), fraction, seed, source_manifest, covered_tax_rates)
    except RecountError as error:
        raise DownsampleError(str(error)) from None


def _downsample(
    root: Path,
    out: Path,
    target_scale: float,
    fraction: float,
    seed: int,
    source_manifest: dict[str, Any],
    covered_tax_rates: int,
) -> DownsampleResult:
    analysed = _analyse(root)
    customers, coverage = _choose_customers(analysed, fraction, seed, covered_tax_rates)
    rows: dict[tuple[int, str], int] = {}

    xml_rows, accounts, brokers = _write_customer_xml(
        _batch_path(root, HISTORICAL_BATCH, recount.HISTORICAL_SOURCE),
        out / "Batch1" / recount.HISTORICAL_SOURCE,
        customers,
    )
    rows[(HISTORICAL_BATCH, recount.HISTORICAL_SOURCE)] = xml_rows
    for batch in INCREMENTAL_BATCHES:
        rows[(batch, recount.INCREMENTAL_SOURCE)] = _filter(
            _batch_path(root, batch, recount.INCREMENTAL_SOURCE),
            out / f"Batch{batch}" / recount.INCREMENTAL_SOURCE,
            recount.INCREMENTAL_COLUMNS,
            lambda fields: fields[CUSTOMER_ID] in customers,
        )

        def keep_account(fields: list[str]) -> bool:
            if fields[ACCOUNT_CUSTOMER] not in customers:
                return False
            accounts.add(fields[ACCOUNT_ID])
            brokers.add(fields[ACCOUNT_BROKER])
            return True

        rows[(batch, answer_key.ACCOUNT_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.ACCOUNT_SOURCE),
            out / f"Batch{batch}" / answer_key.ACCOUNT_SOURCE,
            answer_key.ACCOUNT_COLUMNS,
            keep_account,
        )

    trades: set[str] = set()
    symbols: set[str] = set()
    for batch in BATCH_IDS:
        trade_id, symbol, account = TRADE[batch]

        def keep_trade(
            fields: list[str], trade_id: int = trade_id, symbol: int = symbol, account: int = account
        ) -> bool:
            if fields[account] not in accounts:
                return False
            trades.add(fields[trade_id])
            symbols.add(fields[symbol])
            return True

        rows[(batch, answer_key.TRADE_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.TRADE_SOURCE),
            out / f"Batch{batch}" / answer_key.TRADE_SOURCE,
            account + 1,
            keep_trade,
        )
        cash_account = CASH_ACCOUNT[batch]
        rows[(batch, answer_key.CASH_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.CASH_SOURCE),
            out / f"Batch{batch}" / answer_key.CASH_SOURCE,
            cash_account + 1,
            lambda fields, column=cash_account: fields[column] in accounts,
        )
        owner, watch_symbol = WATCH[batch]

        def keep_watch(fields: list[str], owner: int = owner, watch_symbol: int = watch_symbol) -> bool:
            if fields[owner] not in customers:
                return False
            symbols.add(fields[watch_symbol])
            return True

        rows[(batch, answer_key.WATCH_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.WATCH_SOURCE),
            out / f"Batch{batch}" / answer_key.WATCH_SOURCE,
            watch_symbol + 1,
            keep_watch,
        )
    rows_history = _filter(
        _batch_path(root, HISTORICAL_BATCH, answer_key.TRADE_HISTORY_SOURCE),
        out / "Batch1" / answer_key.TRADE_HISTORY_SOURCE,
        TRADE_HISTORY_ID + 1,
        lambda fields: fields[TRADE_HISTORY_ID] in trades,
    )
    rows[(HISTORICAL_BATCH, answer_key.TRADE_HISTORY_SOURCE)] = rows_history
    for batch in BATCH_IDS:
        held, current = HOLDING[batch]

        def keep_holding(fields: list[str], held: int = held, current: int = current, batch: int = batch) -> bool:
            kept_held, kept_current = fields[held] in trades, fields[current] in trades
            if kept_held != kept_current:
                raise DownsampleError(
                    f"Batch{batch} holding of trade {fields[held]} reaches trade {fields[current]} in another account"
                )
            return kept_current

        rows[(batch, answer_key.HOLDING_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.HOLDING_SOURCE),
            out / f"Batch{batch}" / answer_key.HOLDING_SOURCE,
            current + 1,
            keep_holding,
        )
        market = MARKET_SYMBOL[batch]
        rows[(batch, answer_key.MARKET_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.MARKET_SOURCE),
            out / f"Batch{batch}" / answer_key.MARKET_SOURCE,
            market + 1,
            lambda fields, column=market: fields[column] in symbols,
        )

    hr = _batch_path(root, HISTORICAL_BATCH, answer_key.BROKER_SOURCE)
    broker_rows = _broker_closure(hr, brokers)
    rows[(HISTORICAL_BATCH, answer_key.BROKER_SOURCE)] = _filter(
        hr, out / "Batch1" / answer_key.BROKER_SOURCE, HR_ID + 1, lambda fields: fields[HR_ID] in broker_rows, ","
    )

    keys = {key for customer in customers for key in analysed.customer_keys.get(customer, ())}
    agencies = _prospect_agencies(root, keys, fraction, seed)
    for batch in BATCH_IDS:
        rows[(batch, answer_key.PROSPECT_SOURCE)] = _filter_prospects(
            _batch_path(root, batch, answer_key.PROSPECT_SOURCE),
            out / f"Batch{batch}" / answer_key.PROSPECT_SOURCE,
            agencies,
        )

    for name in REFERENCE_FILES:
        rows[(HISTORICAL_BATCH, name)] = _copy(_batch_path(root, HISTORICAL_BATCH, name), out / "Batch1" / name)
    for batch in BATCH_IDS:
        rows[(batch, recount.BATCH_DATE_FILE)] = _copy(
            _batch_path(root, batch, recount.BATCH_DATE_FILE), out / f"Batch{batch}" / recount.BATCH_DATE_FILE
        )
    for name, count in _finwire(root / "Batch1", out / "Batch1", symbols).items():
        rows[(HISTORICAL_BATCH, name)] = count

    answer_key.write_answer_key(answer_key.build_answer_key(out, target_scale), out)
    row_counts = {BATCH_ROW_KEYS[batch]: 0 for batch in BATCH_IDS}
    for (batch, name), count in rows.items():
        if name != recount.BATCH_DATE_FILE:
            row_counts[BATCH_ROW_KEYS[batch]] += count
    origin = source_manifest.get("source", {})
    source = {
        "provider": PROVIDERS[origin["provider"]],
        "downsampler_version": DOWNSAMPLER_VERSION,
        "seed": seed,
        "target_scale": target_scale,
        "sampling_fraction": fraction,
        "source_scale_factor": SOURCE_SCALE,
        "source_manifest_hash": source_manifest["manifest_hash"],
        "source_provider": origin["provider"],
        "source_library_version": origin.get("library_version"),
        "source_tools_sha256": origin.get("tools_sha256"),
        "customers_kept": len(customers),
        "coverage_customers": coverage,
        "covered_tax_rates": covered_tax_rates,
        "customers_total": len(analysed.universe),
        "row_counts": row_counts,
    }
    _, manifest_hash, file_count, size_bytes = digen.write_manifest(
        out, target_scale, row_counts, source, created_at=source_manifest.get("created_at")
    )
    digen.verify_staging(out)
    return DownsampleResult(
        output_dir=out,
        target_scale=target_scale,
        seed=seed,
        fraction=fraction,
        manifest_hash=manifest_hash,
        source_manifest_hash=str(source_manifest["manifest_hash"]),
        customers_kept=len(customers),
        coverage_customers=coverage,
        customers_total=len(analysed.universe),
        file_count=file_count,
        size_bytes=size_bytes,
        row_counts=row_counts,
    )
