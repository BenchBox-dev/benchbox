from __future__ import annotations

import csv
import hashlib
import itertools
import os
import re
import shutil
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi.sources import answer_key, digen, recount
from benchbox.core.tpcdi.sources.recount import BATCH_IDS, RecountError, check_deadline
from benchbox.utils import host_lock
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD

PROVIDERS = {
    digen.NATIVE_PROVIDER: digen.NATIVE_DOWNSAMPLED_PROVIDER,
    digen.PROVIDER: digen.DIGEN_DOWNSAMPLED_PROVIDER,
}
DOWNSAMPLER_VERSION = "8"
DEFAULT_SEED = 20261201
SOURCE_SCALE = 3
TARGET_SCALES = (0.01, 0.1, 1.0)
COVERED_TAX_RATES = 301
RARE_TRADE_ATTRIBUTES = ("T_CanceledTrades", "T_InvalidCommision", "T_InvalidCharge")
INACTIVE_ATTRIBUTE = "C_INACT"
RARE_ATTRIBUTES = (*recount.ATTRIBUTES, INACTIVE_ATTRIBUTE, *RARE_TRADE_ATTRIBUTES)
RECORD_ATTRIBUTE_FILES = {
    "T_Records": answer_key.TRADE_SOURCE,
    "TH_Records": answer_key.TRADE_HISTORY_SOURCE,
    "CT_Records": answer_key.CASH_SOURCE,
    "WH_RECORDS": answer_key.WATCH_SOURCE,
    "HH_RECORDS": answer_key.HOLDING_SOURCE,
    "DM_RECORDS": answer_key.MARKET_SOURCE,
    "P_RECORDS": answer_key.PROSPECT_SOURCE,
}

REFERENCE_FILES = ("Date.txt", "Time.txt", "StatusType.txt", "TaxRate.txt", "TradeType.txt", "Industry.txt")
HISTORICAL_BATCH = 1
INCREMENTAL_BATCHES = tuple(batch for batch in BATCH_IDS if batch != HISTORICAL_BATCH)
BATCH_ROW_KEYS = {1: "historical", 2: "incremental_1", 3: "incremental_2"}

ACTION_BLOCK = re.compile(r"\s*<TPCDI:Action\b.*?</TPCDI:Action>", re.DOTALL)
BLOCK_CUSTOMER = re.compile(r'<Customer\s[^>]*?\bC_ID="([^"]*)"')
BLOCK_ACCOUNT = re.compile(r'<Account\s[^>]*?\bCA_ID="([^"]*)"')
BLOCK_BROKER = re.compile(r"<CA_B_ID>\s*([^<\s]*)\s*</CA_B_ID>")
BLOCK_NEW = re.compile(r'ActionType="NEW"')
BLOCK_KIND = re.compile(r'ActionType="(\w+)"')
NEW_ACTION, ADD_ACTION, CLOSE_ACTION = "NEW", "ADDACCT", "CLOSEACCT"
UPDATE_ACTION, INACTIVE_ACTION = "UPDCUST", "INACT"
CASCADE_ACCOUNTS = 2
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
LOCK_POLL_SECONDS = 0.25


class DownsampleError(RuntimeError):
    pass


@dataclass(frozen=True)
class DownsampleResult:
    output_dir: Path
    target_scale: float
    seed: int
    fraction: float
    manifest_hash: str
    source_data_sha256: str
    customers_kept: int
    coverage_customers: int
    customers_total: int
    accounts_kept: int
    trades_kept: int
    file_count: int
    size_bytes: int
    row_counts: dict[str, int]


def _rank(seed: int, stream: str, identifier: str) -> bytes:
    return hashlib.sha256(f"{seed}:{stream}:{identifier}".encode()).digest()


def _first(identifiers: Iterable[str], seed: int, stream: str) -> str:
    return min(identifiers, key=lambda identifier: _rank(seed, stream, identifier))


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


def _batch_path(root: Path, batch: int, name: str) -> Path:
    path = root / f"Batch{batch}" / name
    if not path.is_file():
        raise DownsampleError(f"{path} does not exist")
    return path


@dataclass
class _Source:
    root: Path
    universe: set[str] = field(default_factory=set)
    customer_keys: dict[str, set[tuple[str, ...]]] = field(default_factory=lambda: defaultdict(set))
    tax_name: dict[str, str] = field(default_factory=dict)
    account_owner: dict[str, str] = field(default_factory=dict)
    new_accounts: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    accounts_of: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    owners: dict[tuple[str, int], set[str]] = field(default_factory=lambda: defaultdict(set))
    account_rows: dict[int, list[tuple[str, str]]] = field(default_factory=lambda: defaultdict(list))
    trade_account: dict[str, str] = field(default_factory=dict)
    trade_symbol: dict[str, str] = field(default_factory=dict)
    trade_batches: dict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    trades_by_symbol: dict[int, dict[str, list[str]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(list))
    )
    holdings: dict[int, list[tuple[str, str]]] = field(default_factory=lambda: defaultdict(list))
    cash_accounts: dict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    watch_pairs: dict[int, set[tuple[str, str]]] = field(default_factory=lambda: defaultdict(set))
    first_account_batch: dict[str, int] = field(default_factory=dict)
    cascade: dict[str, tuple[str, ...]] = field(default_factory=dict)
    rare_customers: dict[tuple[int, str], set[str]] = field(default_factory=lambda: defaultdict(set))
    rare_trades: dict[tuple[int, str], set[str]] = field(default_factory=lambda: defaultdict(set))


def _owner_of_account(source: _Source, account: str, path: Path) -> str:
    owner = source.account_owner.get(account)
    if owner is None:
        raise DownsampleError(f"{path} names account {account}, which no customer record creates")
    return owner


def _register_account(source: _Source, account: str, customer: str, batch: int) -> None:
    if account not in source.account_owner:
        source.accounts_of[customer].append(account)
    source.account_owner[account] = customer
    source.first_account_batch.setdefault(customer, batch)


def _track_cascade(
    source: _Source, open_accounts: dict[str, list[str]], kind: str, customer: str, ids: list[str]
) -> None:
    if kind in (NEW_ACTION, ADD_ACTION):
        open_accounts[customer].extend(ids)
    elif kind == CLOSE_ACTION:
        open_accounts[customer] = [a for a in open_accounts[customer] if a not in ids]
    elif kind in (UPDATE_ACTION, INACTIVE_ACTION) and len(open_accounts[customer]) >= CASCADE_ACCOUNTS:
        source.cascade.setdefault(customer, tuple(open_accounts[customer][:CASCADE_ACCOUNTS]))


def _analyse_accounts(source: _Source, tax_names: dict[str, str]) -> None:
    root = source.root
    xml = _batch_path(root, HISTORICAL_BATCH, recount.HISTORICAL_SOURCE)
    _, blocks, _ = _read_blocks(xml)
    open_accounts: dict[str, list[str]] = defaultdict(list)
    for block in blocks:
        customer = _block_customer(block, xml)
        is_new = bool(BLOCK_NEW.search(block))
        if is_new:
            local = BLOCK_LOCAL_TAX.search(block)
            if local is not None and local.group(1) in tax_names:
                source.tax_name.setdefault(customer, tax_names[local.group(1)])
        ids = BLOCK_ACCOUNT.findall(block)
        for account in ids:
            _register_account(source, account, customer, HISTORICAL_BATCH)
            if is_new:
                source.new_accounts[customer].add(account)
        kind = BLOCK_KIND.search(block)
        _track_cascade(source, open_accounts, kind.group(1) if kind else "", customer, ids)
    for batch in INCREMENTAL_BATCHES:
        path = _batch_path(root, batch, answer_key.ACCOUNT_SOURCE)
        for _, fields in _rows(path, answer_key.ACCOUNT_COLUMNS):
            account, customer = fields[ACCOUNT_ID], fields[ACCOUNT_CUSTOMER]
            _register_account(source, account, customer, batch)
            source.owners[("Account", batch)].add(customer)
            source.account_rows[batch].append((account, customer))
        customers = _batch_path(root, batch, recount.INCREMENTAL_SOURCE)
        for _, fields in _rows(customers, recount.INCREMENTAL_COLUMNS):
            if fields[0] == "I" and fields[-2] in tax_names:
                source.tax_name.setdefault(fields[CUSTOMER_ID], tax_names[fields[-2]])


def _analyse_customers(source: _Source, batch: int) -> None:
    for record in recount.customer_records(source.root, batch):
        inactive = record.kind == INACTIVE_ACTION if batch == HISTORICAL_BATCH else record.status == answer_key.INACTIVE
        for attribute, present in (
            (recount.TIER_ATTRIBUTE, record.tier_invalid),
            (recount.DOB_TOO_OLD_ATTRIBUTE, record.too_old),
            (recount.DOB_TOO_YOUNG_ATTRIBUTE, record.too_young),
            (INACTIVE_ATTRIBUTE, inactive),
        ):
            if present:
                source.rare_customers[(batch, attribute)].add(record.customer_id)
        source.universe.add(record.customer_id)
        if record.match_key is not None:
            source.customer_keys[record.customer_id].add(record.match_key)
        if batch != HISTORICAL_BATCH:
            source.owners[("Customer", batch)].add(record.customer_id)
            if record.kind == "U" and source.first_account_batch.get(record.customer_id) == HISTORICAL_BATCH:
                source.owners[("AccountOfUpdatedCustomer", batch)].add(record.customer_id)


def _analyse_facts(source: _Source, batch: int) -> None:
    root = source.root
    trade_id, symbol, account_column = TRADE[batch]
    trades = _batch_path(root, batch, answer_key.TRADE_SOURCE)
    seen: set[str] = set()
    offset = 0 if batch == HISTORICAL_BATCH else answer_key.INCREMENTAL_OFFSET
    for _, fields in _rows(trades, answer_key.TRADE_COLUMNS + offset):
        tid = fields[trade_id]
        _owner_of_account(source, fields[account_column], trades)
        source.trade_account[tid] = fields[account_column]
        source.trade_symbol[tid] = fields[symbol]
        for name, present in zip(RARE_TRADE_ATTRIBUTES, answer_key.trade_flags(fields, offset, trades), strict=True):
            if present:
                source.rare_trades[(batch, name)].add(tid)
        if tid not in seen:
            seen.add(tid)
            source.trade_batches[batch].append(tid)
            source.trades_by_symbol[batch][fields[symbol]].append(tid)
    cash = _batch_path(root, batch, answer_key.CASH_SOURCE)
    for _, fields in _rows(cash, CASH_ACCOUNT[batch] + 1):
        _owner_of_account(source, fields[CASH_ACCOUNT[batch]], cash)
        source.cash_accounts[batch].append(fields[CASH_ACCOUNT[batch]])
    holdings = _batch_path(root, batch, answer_key.HOLDING_SOURCE)
    held, current = HOLDING[batch]
    for _, fields in _rows(holdings, current + 1):
        source.holdings[batch].append((fields[held], fields[current]))
    owner, watched = WATCH[batch]
    watch = _batch_path(root, batch, answer_key.WATCH_SOURCE)
    for _, fields in _rows(watch, watched + 1):
        source.watch_pairs[batch].add((fields[owner], fields[watched]))


def _analyse(root: Path) -> _Source:
    source = _Source(root)
    tax_names = {fields[0]: fields[1] for _, fields in _rows(_batch_path(root, HISTORICAL_BATCH, "TaxRate.txt"), 2)}
    _analyse_accounts(source, tax_names)
    for batch in BATCH_IDS:
        _analyse_customers(source, batch)
        _analyse_facts(source, batch)
    for batch in BATCH_IDS:
        for held, current in source.holdings[batch]:
            for tid in (held, current):
                if tid not in source.trade_account:
                    raise DownsampleError(f"Batch{batch} holding names trade {tid}, which no trade file holds")
    return source


@dataclass(frozen=True)
class _Budget:
    target: int
    securities: int
    sampled: frozenset[Any]


@dataclass
class _Plan:
    customers: set[str]
    coverage: int
    accounts: set[str] = field(default_factory=set)
    trades: set[str] = field(default_factory=set)
    cash: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    watches: set[tuple[str, str]] = field(default_factory=set)
    budgets: dict[str, dict[int, _Budget]] = field(default_factory=lambda: defaultdict(dict))
    forced_trades: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    rare_customers_added: int = 0
    rare_trades_added: int = 0

    def symbols(self, source: _Source) -> set[str]:
        return {source.trade_symbol[tid] for tid in self.trades} | {symbol for _, symbol in self.watches}


def _choose_customers(source: _Source, fraction: float, seed: int) -> set[str]:
    kept = _pick(source.universe, max(1, _scaled(fraction, len(source.universe))), seed, "customer")
    for role in sorted(source.owners):
        owners = source.owners[role]
        if not owners & kept:
            kept.add(_first(owners, seed, "coverage"))
    return kept


def _security_prefix(
    rows_by_symbol: dict[str, list[Any]], target: int, seed: int, first: frozenset[str] = frozenset()
) -> tuple[list[Any], int]:
    pool: list[Any] = []
    securities = 0
    ranked = sorted(rows_by_symbol, key=lambda symbol: (symbol not in first, _rank(seed, "security", symbol)))
    for symbol in ranked:
        pool.extend(rows_by_symbol[symbol])
        securities += 1
        if len(pool) >= target:
            break
    return pool, securities


class _Planner:
    def __init__(self, source: _Source, fraction: float, seed: int, customers: set[str]) -> None:
        self.source = source
        self.fraction = fraction
        self.seed = seed
        self.plan = _Plan(set(), 0)
        for customer in sorted(customers):
            self.add_customer(customer)

    def cover_tax_rates(self, covered_tax_rates: int) -> None:
        source, plan = self.source, self.plan
        by_name: dict[str, list[str]] = defaultdict(list)
        for customer, name in source.tax_name.items():
            by_name[name].append(customer)
        if len(by_name) < covered_tax_rates:
            raise DownsampleError(
                f"the source customers use {len(by_name)} distinct local tax rates; {covered_tax_rates} must be covered"
            )
        covered = {source.tax_name[customer] for customer in plan.customers if customer in source.tax_name}
        missing = sorted(set(by_name) - covered, key=lambda name: _rank(self.seed, "taxrate", name))
        for name in missing:
            if len(covered) >= covered_tax_rates:
                break
            self.add_customer(_first(by_name[name], self.seed, "taxcustomer"))
            covered.add(name)
            plan.coverage += 1

    def add_customer(self, customer: str) -> None:
        plan, source = self.plan, self.source
        if customer in plan.customers:
            return
        plan.customers.add(customer)
        plan.accounts |= source.new_accounts.get(customer, set())
        owned = source.accounts_of.get(customer, [])
        if owned and not plan.accounts & set(owned):
            plan.accounts.add(_first(owned, self.seed, "account-minimum"))

    def require_account(self, account: str) -> None:
        self.add_customer(self.source.account_owner[account])
        self.plan.accounts.add(account)

    def require_trade(self, trade: str, reason: str | None = None) -> None:
        if reason is not None and trade not in self.plan.trades:
            self.plan.forced_trades[reason].add(trade)
        self.require_account(self.source.trade_account[trade])
        self.plan.trades.add(trade)

    def require_pair(self, pair: tuple[str, str]) -> None:
        self.add_customer(pair[0])
        self.plan.watches.add(pair)

    def thin_accounts(self) -> None:
        for batch in INCREMENTAL_BATCHES:
            rows = self.source.account_rows[batch]
            if not any(account in self.plan.accounts for account, _ in rows):
                kept_owner = [account for account, owner in rows if owner in self.plan.customers]
                self.require_account(_first(kept_owner or [a for a, _ in rows], self.seed, "account-batch"))

    def thin_cascade(self) -> None:
        plan, cascade = self.plan, self.source.cascade
        if not cascade or any(c in plan.customers and set(a) <= plan.accounts for c, a in cascade.items()):
            return
        customer = _first(cascade, self.seed, "cascade")
        self.add_customer(customer)
        plan.accounts.update(cascade[customer])

    def thin_trades(self) -> None:
        source, plan = self.source, self.plan
        for batch in BATCH_IDS:
            first = frozenset(
                source.trade_symbol[tid]
                for (rare_batch, _), ids in source.rare_trades.items()
                if rare_batch == batch
                for tid in ids
            )
            target = max(1, _scaled(self.fraction, len(source.trade_batches[batch])))
            pool, securities = _security_prefix(source.trades_by_symbol[batch], target, self.seed, first)
            pool.sort(key=lambda tid: _rank(self.seed, "trade", f"{batch}:{tid}"))
            chosen = pool[:target]
            for tid in chosen:
                self.require_trade(tid)
            plan.budgets["trade"][batch] = _Budget(target, securities, frozenset(chosen))

    def keep_rare_customers(self) -> None:
        for (batch, attribute), ids in sorted(self.source.rare_customers.items()):
            if not ids & self.plan.customers:
                self.add_customer(_first(ids, self.seed, f"rare-customer-{batch}-{attribute}"))
                self.plan.rare_customers_added += 1

    def keep_rare_trades(self) -> None:
        for (batch, name), ids in sorted(self.source.rare_trades.items()):
            if not ids & self.plan.trades:
                self.require_trade(_first(ids, self.seed, f"rare-trade-{batch}-{name}"), "rare")
                self.plan.rare_trades_added += 1

    def thin_holdings(self) -> None:
        for batch in BATCH_IDS:
            rows = self.source.holdings[batch]
            if not any(held in self.plan.trades and current in self.plan.trades for held, current in rows):
                held, current = min(rows, key=lambda row: _rank(self.seed, "holding-batch", f"{row[0]}:{row[1]}"))
                self.require_trade(held, "holding")
                self.require_trade(current, "holding")

    def thin_cash(self) -> None:
        source, plan = self.source, self.plan
        for batch in BATCH_IDS:
            accounts = source.cash_accounts[batch]
            target = max(1, _scaled(self.fraction, len(accounts)))
            lines: dict[str, list[int]] = defaultdict(list)
            for number, account in enumerate(accounts, start=1):
                lines[account].append(number)
            pool = sum(len(lines[account]) for account in plan.accounts if account in lines)
            if pool < target:
                outside = sorted(
                    (account for account in lines if account not in plan.accounts),
                    key=lambda account: _rank(self.seed, "cash-account", account),
                )
                for account in outside:
                    self.require_account(account)
                    pool += len(lines[account])
                    if pool >= target:
                        break
            candidates = [number for account in plan.accounts for number in lines.get(account, ())]
            candidates.sort(key=lambda number: _rank(self.seed, "cash", f"{batch}:{number}"))
            chosen = candidates[:target]
            plan.cash[batch].update(chosen)
            plan.budgets["cash"][batch] = _Budget(target, 0, frozenset(chosen))

    def thin_watches(self) -> None:
        source, plan = self.source, self.plan
        for batch in BATCH_IDS:
            pairs = source.watch_pairs[batch]
            target = max(1, _scaled(self.fraction, len(pairs)))
            by_symbol: dict[str, list[tuple[str, str]]] = defaultdict(list)
            for pair in pairs:
                by_symbol[pair[1]].append(pair)
            pool, securities = _security_prefix(by_symbol, target, self.seed)
            pool.sort(key=lambda pair: _rank(self.seed, "watch", f"{batch}:{pair[0]}:{pair[1]}"))
            chosen = pool[:target]
            for pair in chosen:
                self.require_pair(pair)
            plan.budgets["watch"][batch] = _Budget(target, securities, frozenset(chosen))


def _plan(source: _Source, fraction: float, seed: int, covered_tax_rates: int) -> _Plan:
    planner = _Planner(source, fraction, seed, _choose_customers(source, fraction, seed))
    planner.keep_rare_customers()
    planner.thin_accounts()
    planner.thin_cascade()
    planner.thin_trades()
    planner.keep_rare_trades()
    planner.thin_holdings()
    planner.thin_cash()
    planner.thin_watches()
    planner.cover_tax_rates(covered_tax_rates)
    return planner.plan


def _write_customer_xml(source: Path, target: Path, plan: _Plan) -> tuple[int, set[str]]:
    head, blocks, tail = _read_blocks(source)
    kept: list[str] = []
    brokers: set[str] = set()
    for block in blocks:
        if _block_customer(block, source) not in plan.customers:
            continue
        accounts = BLOCK_ACCOUNT.findall(block)
        if accounts and not BLOCK_NEW.search(block) and not all(account in plan.accounts for account in accounts):
            continue
        kept.append(block)
        brokers.update(BLOCK_BROKER.findall(block))
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as writer:
        writer.write(head + "".join(kept) + tail)
    return len(kept), brokers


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


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        while not host_lock.try_lock(descriptor):
            check_deadline()
            time.sleep(LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            host_lock.unlock(descriptor)
    finally:
        os.close(descriptor)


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
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.", suffix=".partial", dir=out.parent))
    try:
        result = _downsample(root, staging, float(target_scale), fraction, seed, source_manifest, covered_tax_rates)
        if out.exists():
            out.rmdir()
        staging.rename(out)
    except RecountError as error:
        raise DownsampleError(str(error)) from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return replace(result, output_dir=out)


def _reusable(
    out: Path, library_version: str, target_scale: float, seed: int, covered_tax_rates: int
) -> dict[str, Any] | None:
    if not (out / digen.MANIFEST_FILENAME).is_file():
        return None
    try:
        manifest = digen.verify_staging(out)
    except (OSError, ValueError, KeyError, digen.DigenError):
        return None
    recorded = manifest.get("source", {})
    same = (
        recorded.get("provider") == digen.NATIVE_DOWNSAMPLED_PROVIDER
        and recorded.get("downsampler_version") == DOWNSAMPLER_VERSION
        and recorded.get("seed") == seed
        and recorded.get("target_scale") == target_scale
        and recorded.get("covered_tax_rates") == covered_tax_rates
        and recorded.get("source_library_version") == library_version
    )
    return manifest if same else None


def generate(
    scale_factor: float,
    output_dir: Path | str,
    source_dir: Path | str,
    seed: int = DEFAULT_SEED,
    covered_tax_rates: int = COVERED_TAX_RATES,
) -> digen.DigenResult:
    started = mono_time()
    target = float(scale_factor)
    if target not in TARGET_SCALES:
        raise DownsampleError(f"target scale {scale_factor!r} is not one of {', '.join(map(str, TARGET_SCALES))}")
    out = Path(output_dir).resolve()
    shared = Path(source_dir).resolve()
    library_version = str(digen.load_benchbox_datagen().__version__)
    manifest = _reusable(out, library_version, target, seed, covered_tax_rates)
    reused = manifest is not None
    if manifest is None:
        with _exclusive(shared.with_name(f".{shared.name}.lock")):
            manifest = _reusable(out, library_version, target, seed, covered_tax_rates)
            reused = manifest is not None
            if manifest is None:
                source = digen.generate(SOURCE_SCALE, shared, backend="native")
                digen.prepare_output_dir(out)
                downsample(source.output_dir, out, target, seed, covered_tax_rates)
                manifest = digen.verify_staging(out)
    return digen.result_from_manifest(out, manifest, elapsed_seconds(started), reused=reused)


def _write_facts(
    root: Path, out: Path, plan: _Plan, symbols: set[str], brokers: set[str]
) -> dict[tuple[int, str], int]:
    rows: dict[tuple[int, str], int] = {}
    for batch in INCREMENTAL_BATCHES:

        def keep_account(fields: list[str]) -> bool:
            if fields[ACCOUNT_ID] not in plan.accounts:
                return False
            brokers.add(fields[ACCOUNT_BROKER])
            return True

        rows[(batch, recount.INCREMENTAL_SOURCE)] = _filter(
            _batch_path(root, batch, recount.INCREMENTAL_SOURCE),
            out / f"Batch{batch}" / recount.INCREMENTAL_SOURCE,
            recount.INCREMENTAL_COLUMNS,
            lambda fields: fields[CUSTOMER_ID] in plan.customers,
        )
        rows[(batch, answer_key.ACCOUNT_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.ACCOUNT_SOURCE),
            out / f"Batch{batch}" / answer_key.ACCOUNT_SOURCE,
            answer_key.ACCOUNT_COLUMNS,
            keep_account,
        )
    for batch in BATCH_IDS:
        directory = out / f"Batch{batch}"
        trade_id, _, account = TRADE[batch]
        rows[(batch, answer_key.TRADE_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.TRADE_SOURCE),
            directory / answer_key.TRADE_SOURCE,
            account + 1,
            lambda fields, trade_id=trade_id: fields[trade_id] in plan.trades,
        )
        counter = itertools.count(1)
        kept_lines = plan.cash[batch]
        rows[(batch, answer_key.CASH_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.CASH_SOURCE),
            directory / answer_key.CASH_SOURCE,
            CASH_ACCOUNT[batch] + 1,
            lambda fields, counter=counter, kept_lines=kept_lines: next(counter) in kept_lines,
        )
        owner, watched = WATCH[batch]
        rows[(batch, answer_key.WATCH_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.WATCH_SOURCE),
            directory / answer_key.WATCH_SOURCE,
            watched + 1,
            lambda fields, owner=owner, watched=watched: (fields[owner], fields[watched]) in plan.watches,
        )
        held, current = HOLDING[batch]
        rows[(batch, answer_key.HOLDING_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.HOLDING_SOURCE),
            directory / answer_key.HOLDING_SOURCE,
            current + 1,
            lambda fields, held=held, current=current: fields[held] in plan.trades and fields[current] in plan.trades,
        )
        market = MARKET_SYMBOL[batch]
        rows[(batch, answer_key.MARKET_SOURCE)] = _filter(
            _batch_path(root, batch, answer_key.MARKET_SOURCE),
            directory / answer_key.MARKET_SOURCE,
            market + 1,
            lambda fields, column=market: fields[column] in symbols,
        )
        if not rows[(batch, answer_key.MARKET_SOURCE)]:
            raise DownsampleError(f"Batch{batch} {answer_key.MARKET_SOURCE} holds no row for a kept security")
    rows[(HISTORICAL_BATCH, answer_key.TRADE_HISTORY_SOURCE)] = _filter(
        _batch_path(root, HISTORICAL_BATCH, answer_key.TRADE_HISTORY_SOURCE),
        out / "Batch1" / answer_key.TRADE_HISTORY_SOURCE,
        TRADE_HISTORY_ID + 1,
        lambda fields: fields[TRADE_HISTORY_ID] in plan.trades,
    )
    return rows


def _trade_budget(trade_ids: list[str], plan: _Plan, batch: int) -> dict[str, int]:
    present = plan.trades.intersection(trade_ids)
    budget = plan.budgets["trade"][batch]
    sampled = len(budget.sampled)
    holdings = len(plan.forced_trades["holding"].intersection(trade_ids))
    rare = len(plan.forced_trades["rare"].intersection(trade_ids))
    return {
        "source_trades": len(trade_ids),
        "target": budget.target,
        "securities": budget.securities,
        "kept": len(present),
        "sampled": sampled,
        "forced_by_holdings": holdings,
        "forced_by_rare_cases": rare,
        "shared_with_other_batches": len(present) - sampled - holdings - rare,
    }


def _watch_budget(pairs: set[tuple[str, str]], plan: _Plan, batch: int) -> dict[str, int]:
    budget = plan.budgets["watch"][batch]
    kept = len(plan.watches & pairs)
    return {
        "source_pairs": len(pairs),
        "target": budget.target,
        "securities": budget.securities,
        "kept": kept,
        "sampled": len(budget.sampled),
        "shared_with_other_batches": kept - len(budget.sampled),
    }


def _cash_budget(rows: int, plan: _Plan, batch: int) -> dict[str, int]:
    budget = plan.budgets["cash"][batch]
    return {
        "source_rows": rows,
        "target": budget.target,
        "kept": len(plan.cash[batch]),
        "sampled": len(budget.sampled),
    }


def _rare_cases(key: answer_key.AnswerKey, source: _Source) -> dict[str, dict[str, int]]:
    kept = {
        f"{row.attribute}.Batch{row.batch}": int(row.value)
        for rows in key.values()
        for row in rows
        if row.attribute in RARE_ATTRIBUTES
    }
    found = {
        f"{attribute}.Batch{batch}": len(ids)
        for (batch, attribute), ids in {**source.rare_customers, **source.rare_trades}.items()
    }
    return {"source_candidates": dict(sorted(found.items())), "kept_rows": dict(sorted(kept.items()))}


def _check_key(root: Path, key: answer_key.AnswerKey, rows: dict[tuple[int, str], int]) -> None:
    for audit_rows in key.values():
        for row in audit_rows:
            name = RECORD_ATTRIBUTE_FILES.get(row.attribute)
            written = rows.get((row.batch, name)) if name is not None else None
            if written is not None and int(row.value) != written:
                raise DownsampleError(
                    f"the answer key states {row.value} {row.attribute} for Batch{row.batch}, "
                    f"but {written} {name} rows were written"
                )
    generator = root / answer_key.GENERATOR_AUDIT
    if generator.is_file():
        expected = answer_key.render_audit_file(key[answer_key.GENERATOR_AUDIT])
        if generator.read_bytes().decode("utf-8") != expected:
            raise DownsampleError(f"the answer key's {answer_key.GENERATOR_AUDIT} differs from the source's")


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
    plan = _plan(analysed, fraction, seed, covered_tax_rates)
    symbols = plan.symbols(analysed)
    xml_rows, brokers = _write_customer_xml(
        _batch_path(root, HISTORICAL_BATCH, recount.HISTORICAL_SOURCE),
        out / "Batch1" / recount.HISTORICAL_SOURCE,
        plan,
    )
    rows = _write_facts(root, out, plan, symbols, brokers)
    rows[(HISTORICAL_BATCH, recount.HISTORICAL_SOURCE)] = xml_rows

    hr = _batch_path(root, HISTORICAL_BATCH, answer_key.BROKER_SOURCE)
    broker_rows = _broker_closure(hr, brokers)
    rows[(HISTORICAL_BATCH, answer_key.BROKER_SOURCE)] = _filter(
        hr, out / "Batch1" / answer_key.BROKER_SOURCE, HR_ID + 1, lambda fields: fields[HR_ID] in broker_rows, ","
    )

    keys = {key for customer in plan.customers for key in analysed.customer_keys.get(customer, ())}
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

    key = answer_key.build_answer_key(out, SOURCE_SCALE)
    answer_key.write_answer_key(key, out)
    _check_key(root, key, rows)
    row_counts = {BATCH_ROW_KEYS[batch]: 0 for batch in BATCH_IDS}
    for (batch, name), count in rows.items():
        if name != recount.BATCH_DATE_FILE:
            row_counts[BATCH_ROW_KEYS[batch]] += count
    origin = source_manifest.get("source", {})
    source = {
        "provider": PROVIDERS[origin["provider"]],
        "data_generation_version": origin.get("data_generation_version"),
        "downsampler_version": DOWNSAMPLER_VERSION,
        "seed": seed,
        "target_scale": target_scale,
        "sampling_fraction": fraction,
        "trade_budget": {
            BATCH_ROW_KEYS[batch]: _trade_budget(analysed.trade_batches[batch], plan, batch) for batch in BATCH_IDS
        },
        "watch_budget": {
            BATCH_ROW_KEYS[batch]: _watch_budget(analysed.watch_pairs[batch], plan, batch) for batch in BATCH_IDS
        },
        "cash_budget": {
            BATCH_ROW_KEYS[batch]: _cash_budget(len(analysed.cash_accounts[batch]), plan, batch) for batch in BATCH_IDS
        },
        "securities_kept": len(symbols),
        "rare_customers_added": plan.rare_customers_added,
        "rare_trades_added": plan.rare_trades_added,
        "rare_cases": _rare_cases(key, analysed),
        "proportional_customers": _scaled(fraction, len(analysed.universe)),
        "source_scale_factor": SOURCE_SCALE,
        "generator_audit_scale_factor": SOURCE_SCALE,
        "source_data_sha256": digen.source_data_sha256(source_manifest),
        "source_provider": origin["provider"],
        "source_library_version": origin.get("library_version"),
        **{key: origin[key] for key in (ENTRIES_FIELD, EVIDENCE_CLASS_FIELD) if key in origin},
        "source_tools_sha256": origin.get("tools_sha256"),
        "customers_kept": len(plan.customers),
        "coverage_customers": plan.coverage,
        "covered_tax_rates": covered_tax_rates,
        "customers_total": len(analysed.universe),
        "accounts_kept": len(plan.accounts),
        "trades_kept": len(plan.trades),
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
        source_data_sha256=digen.source_data_sha256(source_manifest),
        customers_kept=len(plan.customers),
        coverage_customers=plan.coverage,
        customers_total=len(analysed.universe),
        accounts_kept=len(plan.accounts),
        trades_kept=len(plan.trades),
        file_count=file_count,
        size_bytes=size_bytes,
        row_counts=row_counts,
    )
