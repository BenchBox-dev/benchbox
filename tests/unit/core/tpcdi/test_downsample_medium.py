from __future__ import annotations

import csv
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from benchbox.core.tpcdi.sources import answer_key, answer_key_compare, downsample, recount, staging

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CRLF = "\r\n"
MANIFEST = "_datagen_manifest.json"
CUSTOMERS = 64
HISTORICAL_CUSTOMERS = 60
TAX_RATES = 12
SYMBOLS = 20
COMPANIES = 10
BATCH_DATES = {1: "2017-07-07", 2: "2017-07-08", 3: "2017-07-09"}
ACTIONS_OPEN = '<?xml version="1.0" encoding="UTF-8"?>\n<TPCDI:Actions xmlns:TPCDI="http://www.tpc.org/tpc-di">\n'
ACTIONS_CLOSE = "</TPCDI:Actions>\n"
INCREMENTAL_FILES = (
    "Customer.txt",
    "Account.txt",
    "Trade.txt",
    "CashTransaction.txt",
    "HoldingHistory.txt",
    "WatchHistory.txt",
    "DailyMarket.txt",
    "Prospect.csv",
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def name_of(customer: int) -> tuple[str, str]:
    return f"First{customer}", f"Last{customer}"


def address_of(customer: int) -> tuple[str, str, str]:
    return f"{customer} Main St", "", str(10000 + customer)


RARE_HISTORICAL_CUSTOMERS = {7: {"tier": "9"}, 11: {"birth": "1800-01-01"}, 13: {"birth": "2030-01-01"}}
RARE_INCREMENTAL_CUSTOMERS = {
    (2, 60): {"tier": "9"},
    (2, 61): {"birth": "1800-01-01"},
    (3, 62): {"birth": "2030-01-01"},
    (3, 63): {"tier": "9"},
    (2, 7): {"status": "INAC"},
    (3, 9): {"status": "INAC"},
    (2, 5): {"birth": "2030-01-01"},
    (3, 60): {"birth": "1800-01-01"},
}
RARE_HISTORICAL_TRADES = {17: {"status": "CNCL"}, 23: {"commission": "500.0"}, 29: {"charge": "500.0"}}
RARE_INCREMENTAL_TRADES = {
    (2, 201): {"status": "CNCL"},
    (2, 202): {"commission": "500.0"},
    (2, 203): {"charge": "500.0"},
    (3, 221): {"status": "CNCL"},
    (3, 222): {"commission": "500.0"},
    (3, 223): {"charge": "500.0"},
}


def xml_action(
    kind: str,
    customer: int,
    account: int | None = None,
    broker: int | None = None,
    tax_count: int = 12,
    tier: str = "1",
    birth: str = "1980-01-01",
) -> str:
    first, last = name_of(customer)
    line1, line2, zip_code = address_of(customer)
    body = ""
    if kind == "NEW":
        body += (
            f"<Name><C_L_NAME>{last}</C_L_NAME><C_F_NAME>{first}</C_F_NAME></Name>"
            f"<Address><C_ADLINE1>{line1}</C_ADLINE1><C_ADLINE2>{line2}</C_ADLINE2><C_ZIPCODE>{zip_code}</C_ZIPCODE></Address>"
            f"<TaxInfo><C_LCL_TX_ID>T{customer % tax_count}</C_LCL_TX_ID><C_NAT_TX_ID>N1</C_NAT_TX_ID></TaxInfo>"
        )
    if account is not None:
        body += f'<Account CA_ID="{account}" CA_TAX_ST="1"><CA_B_ID>{broker}</CA_B_ID><CA_NAME>n</CA_NAME></Account>'
    if kind == "NEW":
        attributes = f'C_ID="{customer}" C_TIER="{tier}" C_DOB="{birth}"'
    elif tier != "1":
        attributes = f'C_ID="{customer}" C_TIER="{tier}"'
    else:
        attributes = f'C_ID="{customer}"'
    return (
        f'\t<TPCDI:Action ActionType="{kind}" ActionTS="2007-07-07T16:07:49">\n'
        f"\t\t<Customer {attributes}>{body}</Customer>\n\t</TPCDI:Action>\n"
    )


def customer_row(flag: str, customer: int, tier: str = "1", birth: str = "1980-01-01", status: str = "ACTV") -> str:
    first, last = name_of(customer)
    line1, line2, zip_code = address_of(customer)
    fields = [flag, str(1000 + customer), str(customer), "123-45-6789", status, last, first, "", "F", tier, birth]
    return "|".join([*fields, line1, line2, zip_code, "City", f"T{customer % TAX_RATES}", "N1"]) + "\n"


def trade_row(
    batch: int,
    trade: int,
    account: int,
    flag: str = "I",
    status: str | None = None,
    commission: str = "",
    charge: str = "",
) -> str:
    symbol = f"S{trade % SYMBOLS:02d}"
    if batch == 1:
        fields = [str(trade), "2012-07-07 00:02:34", status or "CMPT", "TLB", "0", symbol, "10", "9.5", str(account)]
        return "|".join([*fields, "exec", "10.0", charge or "1.0", commission or "1.0", "1.0"]) + "\n"
    fields = [flag, str(5000 + trade), str(trade), "2017-07-08 00:57:49", status or "SBMT", "TLB", "0", symbol, "10"]
    rare = bool(commission or charge)
    money = ["10.0", charge or "1.0", commission or "1.0"] if rare else ["", "", ""]
    return "|".join([*fields, "9.5", str(account), "exec", *money, ""]) + "\n"


def prospect_row(agency: str, customer: int | None, index: int) -> str:
    first, last = name_of(customer) if customer is not None else (f"Other{index}", f"Person{index}")
    line1, line2, zip_code = address_of(customer) if customer is not None else (f"{index} Elm", "", str(90000 + index))
    fields = [agency, last, first, "", "F", line1, line2, zip_code, "City", "ST", "USA", "1-555-0100"]
    return ",".join([*fields, "1", "", "2", "S", "3", "4", "O", "Employer", "", "5"]) + "\n"


def pad(text: str, width: int) -> str:
    return text.ljust(width)


def finwire_company(company: int) -> str:
    return "19670101-154842CMP" + pad(f"Company {company}", 60) + f"{company:010d}" + pad("ACTV", 200) + CRLF


def finwire_security(symbol: int, by_cik: bool) -> str:
    company = symbol % COMPANIES + 1
    reference = f"{company:010d}" if by_cik else pad(f"Company {company}", 60)
    body = pad(f"S{symbol:02d}", 15) + pad("COMMON", 6) + "ACTV" + pad("Name", 70) + pad("NYSE", 6) + pad("1", 13)
    return "19670101-154842SEC" + body + pad("19670101", 8) + pad("19670101", 8) + pad("1.0", 12) + reference + CRLF


def finwire_financial(company: int, by_cik: bool) -> str:
    reference = f"{company:010d}" if by_cik else pad(f"Company {company}", 60)
    return "19670101-154842FIN" + pad("19671", 168) + reference + CRLF


def build_source(root: Path, historical: int = HISTORICAL_CUSTOMERS, tax_count: int = TAX_RATES) -> Path:
    for batch, text in BATCH_DATES.items():
        write(root / f"Batch{batch}" / "BatchDate.txt", text + CRLF)
    one = root / "Batch1"
    for name in ("Date.txt", "Time.txt", "StatusType.txt", "TaxRate.txt", "TradeType.txt", "Industry.txt"):
        write(one / name, "a|b\n")
    write(one / "TaxRate.txt", "".join(f"T{rate}|Rate name {rate}|0.1\n" for rate in range(tax_count)))
    write(one / "Date.txt", "19500101|1950-01-01|x\n20201231|2020-12-31|x\n")
    actions = [
        xml_action(
            "NEW", customer, customer, 100 + customer % 10, tax_count, **RARE_HISTORICAL_CUSTOMERS.get(customer, {})
        )
        for customer in range(historical)
    ]
    actions += [xml_action("ADDACCT", customer, 100 + customer, 100 + (customer + 3) % 10) for customer in range(10)]
    actions += [xml_action("UPDACCT", customer, customer, 100 + (customer + 1) % 10) for customer in range(10, 20)]
    actions += [xml_action("UPDCUST", customer, tier="9" if customer == 4 else "1") for customer in (3, 4)]
    actions += [xml_action("INACT", 8)]
    write(one / "CustomerMgmt.xml", ACTIONS_OPEN + "".join(actions) + ACTIONS_CLOSE)
    accounts = [f"I|1|{account}|{100 + account % 10}|{account}||1|ACTV\n" for account in (60, 61)]
    accounts += [f"U|2|5|{100 + 6}|5||1|INAC\n", "U|3|7|107|7||1|ACTV\n"]
    write(root / "Batch2" / "Account.txt", "".join(accounts))
    accounts = [f"I|1|{account}|{100 + account % 10}|{account}||1|ACTV\n" for account in (62, 63)]
    write(root / "Batch3" / "Account.txt", "".join(accounts) + "U|3|9|109|9||1|INAC\n")
    write(
        root / "Batch2" / "Customer.txt",
        "".join(
            customer_row(f, c, **RARE_INCREMENTAL_CUSTOMERS.get((2, c), {}))
            for f, c in (("I", 60), ("I", 61), ("U", 5), ("U", 7))
        ),
    )
    write(
        root / "Batch3" / "Customer.txt",
        "".join(
            customer_row(f, c, **RARE_INCREMENTAL_CUSTOMERS.get((3, c), {}))
            for f, c in (("I", 62), ("I", 63), ("U", 60), ("U", 9))
        ),
    )
    write(
        one / "Trade.txt",
        "".join(trade_row(1, t, t % HISTORICAL_CUSTOMERS, **RARE_HISTORICAL_TRADES.get(t, {})) for t in range(200)),
    )
    write(
        one / "TradeHistory.txt",
        "".join(
            f"{trade}|2012-07-07 00:0{state}:13|{name}\n"
            for trade in range(200)
            for state, name in ((1, "PNDG"), (2, "CMPT"))
        ),
    )
    write(
        one / "CashTransaction.txt",
        "".join(f"{trade % HISTORICAL_CUSTOMERS}|2012-07-11 08:10:42|-3.14|n\n" for trade in range(120)),
    )
    write(one / "HoldingHistory.txt", "".join(f"{trade}|{trade}|0|10\n" for trade in range(200)))
    write(
        one / "WatchHistory.txt",
        "".join(f"{i % HISTORICAL_CUSTOMERS}|S{i % SYMBOLS:02d}|2012-07-07 00:03:44|ACTV\n" for i in range(100)),
    )
    write(
        one / "DailyMarket.txt",
        "".join(f"2015-07-0{day}|S{s:02d}|1.0|2.0|0.5|10\n" for s in range(SYMBOLS) for day in (4, 5, 6)),
    )
    hr = [f"{i},{110 + i % 2},Last,First,,314,JOB,OFFICE,(1) 555\n" for i in range(100, 110)]
    hr += ["110,112,Last,First,,47,JOB,OFFICE,(1) 555\n", "111,112,Last,First,,47,JOB,OFFICE,(1) 555\n"]
    hr += ["112,113,Last,First,,47,JOB,OFFICE,(1) 555\n", "113,,Last,First,,47,JOB,OFFICE,(1) 555\n"]
    hr += [f"{i},112,Last,First,,47,JOB,OFFICE,(1) 555\n" for i in range(120, 140)]
    write(one / "HR.csv", "".join(hr))
    prospects = [prospect_row(f"A{i:02d}", i, i) for i in range(20)] + [
        prospect_row(f"A{i:02d}", None, i) for i in range(20, 30)
    ]
    write(one / "Prospect.csv", "".join(prospects))
    write(root / "Batch2" / "Prospect.csv", "".join([*prospects, prospect_row("A30", 60, 30)]))
    write(
        root / "Batch3" / "Prospect.csv",
        "".join([*prospects, prospect_row("A30", 60, 30), prospect_row("A31", 62, 31)]),
    )
    for batch, first in ((2, 200), (3, 220)):
        directory = root / f"Batch{batch}"
        trades = [
            trade_row(batch, t, t % CUSTOMERS, **RARE_INCREMENTAL_TRADES.get((batch, t), {}))
            for t in range(first, first + 20)
        ]
        trades.append(trade_row(batch, 5, 5, "U"))
        write(directory / "Trade.txt", "".join(trades))
        write(
            directory / "CashTransaction.txt",
            "".join(f"I|{n}|{n % CUSTOMERS}|2017-07-08 11:34:20|8.39|n\n" for n in range(30)),
        )
        write(
            directory / "HoldingHistory.txt",
            "".join(f"I|{n}|{t}|{t}|0|10\n" for n, t in enumerate(range(first, first + 20))),
        )
        write(
            directory / "WatchHistory.txt",
            "".join(f"I|{n}|{n % CUSTOMERS}|S{n % SYMBOLS:02d}|2017-07-08 00:00:19|ACTV\n" for n in range(40)),
        )
        write(directory / "DailyMarket.txt", "".join(f"I|{s}|2017-07-07|S{s:02d}|1|2|3|4\n" for s in range(SYMBOLS)))
    write(
        one / "FINWIRE1967Q1",
        "".join(finwire_company(c) for c in range(1, 6))
        + "".join(finwire_security(s, s % 2 == 0) for s in range(10))
        + "".join(finwire_financial(c, c % 2 == 0) for c in range(1, 11)),
    )
    write(
        one / "FINWIRE1967Q2",
        "".join(finwire_company(c) for c in (1, *range(6, 11)))
        + "".join(finwire_security(s, s % 2 == 0) for s in (0, *range(10, SYMBOLS)))
        + "".join(finwire_financial(c, c % 2 == 1) for c in range(1, 11)),
    )
    write(one / "FINWIRE1967Q3", "")
    staging.write_manifest(
        root,
        3,
        {"historical": 0, "incremental_1": 0, "incremental_2": 0},
        {"provider": staging.NATIVE_PROVIDER, "library_version": "1.2.3"},
    )
    return root


def lines(path: Path) -> list[list[str]]:
    delimiter = "," if path.suffix == ".csv" else "|"
    return [line.split(delimiter) for line in path.read_text(encoding="utf-8").splitlines()]


def xml_customers(path: Path) -> tuple[set[str], dict[str, str], set[str]]:
    customers: set[str] = set()
    accounts: dict[str, str] = {}
    brokers: set[str] = set()
    for action in ElementTree.parse(path).getroot():
        customer = action.find("Customer")
        customers.add(customer.get("C_ID"))
        for account in customer.findall("Account"):
            accounts[account.get("CA_ID")] = customer.get("C_ID")
            brokers.add(account.find("CA_B_ID").text)
    return customers, accounts, brokers


def finwire_records(directory: Path) -> tuple[set[str], set[str], set[str], set[str]]:
    companies, symbols, security_refs, financial_refs = set(), set(), set(), set()
    names = {}
    for path in sorted(directory.glob("FINWIRE*")):
        if path.name.endswith("_audit.csv"):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line[15:18] == "CMP":
                companies.add(line[78:88])
                names[line[18:78].strip()] = line[78:88]
    for path in sorted(directory.glob("FINWIRE*")):
        if path.name.endswith("_audit.csv"):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line[15:18] == "SEC":
                symbols.add(line[18:33].strip())
                reference = line[160:]
                security_refs.add(reference if len(reference) == 10 else names[reference.strip()])
            elif line[15:18] == "FIN":
                reference = line[186:]
                financial_refs.add(reference if len(reference) == 10 else names[reference.strip()])
    return companies, symbols, security_refs, financial_refs


def assert_closed(root: Path) -> dict[str, set[str]]:
    one = root / "Batch1"
    customers, accounts, brokers = xml_customers(one / "CustomerMgmt.xml")
    kept_accounts = set(accounts)
    kept_customers = set(customers)
    trades: set[str] = set()
    companies, symbols, security_refs, financial_refs = finwire_records(one)
    assert security_refs <= companies
    assert financial_refs <= companies
    hr = {row[0]: row[1] for row in lines(one / "HR.csv")}
    for batch in recount.BATCH_IDS:
        directory = root / f"Batch{batch}"
        if batch > 1:
            for row in lines(directory / "Customer.txt"):
                kept_customers.add(row[2])
            for row in lines(directory / "Account.txt"):
                assert row[4] in kept_customers
                kept_accounts.add(row[2])
                brokers.add(row[3])
        assert {owner for account, owner in accounts.items()} <= kept_customers
        trade_id, symbol, account = downsample.TRADE[batch]
        for row in lines(directory / "Trade.txt"):
            assert row[account] in kept_accounts, (batch, row)
            assert row[symbol] in symbols
            trades.add(row[trade_id])
        for row in lines(directory / "CashTransaction.txt"):
            assert row[downsample.CASH_ACCOUNT[batch]] in kept_accounts
        held, current = downsample.HOLDING[batch]
        for row in lines(directory / "HoldingHistory.txt"):
            assert row[held] in trades and row[current] in trades
        owner, watched = downsample.WATCH[batch]
        for row in lines(directory / "WatchHistory.txt"):
            assert row[owner] in kept_customers
            assert row[watched] in symbols
        for row in lines(directory / "DailyMarket.txt"):
            assert row[downsample.MARKET_SYMBOL[batch]] in symbols
        if batch == 1:
            for row in lines(directory / "TradeHistory.txt"):
                assert row[0] in trades
    assert brokers <= hr.keys()
    assert {manager for manager in hr.values() if manager} <= hr.keys()
    return {
        "customers": kept_customers,
        "accounts": kept_accounts,
        "trades": trades,
        "symbols": symbols,
        "companies": companies,
    }


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return build_source(tmp_path / "source")


def run(
    source: Path,
    tmp_path: Path,
    name: str,
    scale: float = 1.0,
    seed: int = downsample.DEFAULT_SEED,
    covered_tax_rates: int = 3,
):
    return downsample.downsample(source, tmp_path / name, scale, seed, covered_tax_rates)


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_every_foreign_key_in_the_kept_rows_resolves_within_the_kept_set(
    source: Path, tmp_path: Path, scale: float
) -> None:
    run(source, tmp_path, "out", scale)
    kept = assert_closed(tmp_path / "out")
    assert kept["customers"] and kept["accounts"] and kept["trades"]


def test_every_incremental_file_keeps_at_least_one_row_even_at_the_smallest_scale(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 0.01)
    for batch in downsample.INCREMENTAL_BATCHES:
        for name in INCREMENTAL_FILES:
            assert (tmp_path / "out" / f"Batch{batch}" / name).stat().st_size > 0, (batch, name)
    for name in ("Trade.txt", "TradeHistory.txt", "CashTransaction.txt", "HoldingHistory.txt", "WatchHistory.txt"):
        assert (tmp_path / "out" / "Batch1" / name).stat().st_size > 0, name


def test_the_sample_is_proportional_to_the_scale(source: Path, tmp_path: Path) -> None:
    small = run(source, tmp_path, "small", 0.1)
    large = run(source, tmp_path, "large", 1.0)
    assert small.customers_total == large.customers_total == CUSTOMERS
    assert large.customers_kept >= round(CUSTOMERS / 3)
    assert small.customers_kept >= round(CUSTOMERS * 0.1 / 3)


def test_reference_tables_and_batch_dates_are_kept_whole(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 0.01)
    for name in ("Date.txt", "Time.txt", "StatusType.txt", "TaxRate.txt", "TradeType.txt", "Industry.txt"):
        assert (tmp_path / "out" / "Batch1" / name).read_bytes() == (source / "Batch1" / name).read_bytes()
    for batch in recount.BATCH_IDS:
        name = f"Batch{batch}/BatchDate.txt"
        assert (tmp_path / "out" / name).read_bytes() == (source / name).read_bytes()


def test_a_kept_company_keeps_every_version_and_every_financial_and_unreached_ones_are_dropped(
    source: Path, tmp_path: Path
) -> None:
    run(source, tmp_path, "out", 0.01)
    companies, symbols, security_refs, financial_refs = finwire_records(tmp_path / "out" / "Batch1")
    assert companies == security_refs
    assert financial_refs <= companies
    reached: set[str] = set()
    for batch in recount.BATCH_IDS:
        reached |= {row[downsample.TRADE[batch][1]] for row in lines(tmp_path / "out" / f"Batch{batch}" / "Trade.txt")}
        reached |= {
            row[downsample.WATCH[batch][1]] for row in lines(tmp_path / "out" / f"Batch{batch}" / "WatchHistory.txt")
        }
    assert symbols == reached
    source_versions = sum(
        line[15:18] == "CMP" and line[78:88] in companies
        for path in (source / "Batch1").glob("FINWIRE*")
        for line in path.read_text(encoding="utf-8").splitlines()
    )
    kept_versions = sum(
        line[15:18] == "CMP"
        for path in (tmp_path / "out" / "Batch1").glob("FINWIRE*[0-9]")
        for line in path.read_text(encoding="utf-8").splitlines()
    )
    assert kept_versions == source_versions


def test_empty_finwire_quarters_are_not_written_and_get_no_audit(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 0.01)
    names = {path.name for path in (tmp_path / "out" / "Batch1").glob("FINWIRE*")}
    assert not any(name.startswith("FINWIRE1967Q3") for name in names)
    assert {name for name in names if not name.endswith("_audit.csv")} == {
        name.removesuffix("_audit.csv") for name in names if name.endswith("_audit.csv")
    }


def test_brokers_of_kept_accounts_and_their_managers_are_kept_and_other_brokers_are_not(
    source: Path, tmp_path: Path
) -> None:
    run(source, tmp_path, "out", 0.01)
    kept = {row[0] for row in lines(tmp_path / "out" / "Batch1" / "HR.csv")}
    _, _, brokers = xml_customers(tmp_path / "out" / "Batch1" / "CustomerMgmt.xml")
    for batch in downsample.INCREMENTAL_BATCHES:
        brokers |= {row[3] for row in lines(tmp_path / "out" / f"Batch{batch}" / "Account.txt")}
    assert brokers <= kept
    assert len(kept) < len(lines(source / "Batch1" / "HR.csv"))
    assert not {str(i) for i in range(120, 140)} & kept


def test_prospects_matching_a_kept_customer_are_kept_with_a_proportional_sample_of_the_rest(
    source: Path, tmp_path: Path
) -> None:
    result = run(source, tmp_path, "out", 1.0)
    kept_customers = assert_closed(tmp_path / "out")["customers"]
    keys = {record.match_key for record in recount.customer_records(tmp_path / "out", 1) if record.match_key}
    assert result.customers_kept == len(kept_customers)
    agencies = {row[0] for row in lines(tmp_path / "out" / "Batch1" / "Prospect.csv")}
    matching = {
        row[0]
        for row in lines(source / "Batch1" / "Prospect.csv")
        if (row[2].lower(), row[1].lower(), row[5].lower(), row[6].lower(), row[7].lower()) in keys
    }
    assert matching <= agencies
    unmatched = {row[0] for row in lines(source / "Batch1" / "Prospect.csv")} - matching
    assert 0 < len(agencies - matching) <= len(unmatched)


def test_the_same_agencies_are_kept_in_every_batch(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 1.0)
    first = {row[0] for row in lines(tmp_path / "out" / "Batch1" / "Prospect.csv")}
    for batch in downsample.INCREMENTAL_BATCHES:
        later = {row[0] for row in lines(tmp_path / "out" / f"Batch{batch}" / "Prospect.csv")}
        assert first <= later


def test_customer_xml_keeps_its_shape_and_only_kept_customers(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 0.1)
    text = (tmp_path / "out" / "Batch1" / "CustomerMgmt.xml").read_text(encoding="utf-8")
    assert text.startswith(ACTIONS_OPEN)
    assert text.endswith("</TPCDI:Actions>\n")
    customers, _, _ = xml_customers(tmp_path / "out" / "Batch1" / "CustomerMgmt.xml")
    assert 0 < len(customers) < HISTORICAL_CUSTOMERS


def test_the_audit_files_are_written_by_the_builder_from_the_sampled_files(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 0.1)
    out = tmp_path / "out"
    key = answer_key.build_answer_key(out, downsample.SOURCE_SCALE)
    comparison = answer_key_compare.compare_answer_key(out, key)
    assert comparison.mismatches == ()
    assert comparison.byte_identical_files == len(key)


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_generator_audit_states_the_source_generator_parameters_and_the_manifest_says_so(
    source: Path, tmp_path: Path, scale: float
) -> None:
    result = run(source, tmp_path, "out", scale)
    manifest = staging.verify_staging(result.output_dir)
    source_rows = answer_key.build_answer_key(source, downsample.SOURCE_SCALE)["Generator_audit.csv"]
    written = (result.output_dir / "Generator_audit.csv").read_bytes().decode("utf-8")
    assert written == answer_key.render_audit_file(source_rows)
    declared = manifest["source"]["generator_audit_scale_factor"]
    stated = {row.attribute: row.dvalue for row in source_rows}
    assert declared == downsample.SOURCE_SCALE
    assert float(stated["SF"]) == declared * answer_key.SCALE_FACTOR_UNITS
    assert float(stated["SF"]) != scale * answer_key.SCALE_FACTOR_UNITS


def test_a_failure_while_writing_leaves_no_output_and_an_ordinary_retry_succeeds(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = answer_key.write_answer_key

    def failing(key, output_dir):
        real(key, output_dir)
        raise OSError("disk full")

    monkeypatch.setattr(answer_key, "write_answer_key", failing)
    with pytest.raises(OSError, match="disk full"):
        run(source, tmp_path, "out", 0.1)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["source"]
    monkeypatch.setattr(answer_key, "write_answer_key", real)
    result = run(source, tmp_path, "out", 0.1)
    assert staging.verify_staging(result.output_dir)["manifest_hash"] == result.manifest_hash
    assert sorted(path.name for path in tmp_path.iterdir()) == ["out", "source"]


def test_an_existing_empty_output_directory_is_replaced_and_its_siblings_are_untouched(
    source: Path, tmp_path: Path
) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "keep.txt").write_text("keep", encoding="utf-8")
    result = run(source, tmp_path, "out", 0.1)
    assert (result.output_dir / MANIFEST).is_file()
    assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_same_seed_gives_byte_identical_staging_and_audit_files(source: Path, tmp_path: Path) -> None:
    first = run(source, tmp_path, "first", 0.1)
    second = run(source, tmp_path, "second", 0.1)
    files = sorted(
        path.relative_to(first.output_dir).as_posix() for path in first.output_dir.rglob("*") if path.is_file()
    )
    assert files == sorted(
        path.relative_to(second.output_dir).as_posix() for path in second.output_dir.rglob("*") if path.is_file()
    )
    assert any(name.endswith("_audit.csv") for name in files)
    assert MANIFEST in files
    for name in files:
        assert (first.output_dir / name).read_bytes() == (second.output_dir / name).read_bytes(), name
    assert first.manifest_hash == second.manifest_hash


def test_a_different_seed_keeps_a_different_customer_set(source: Path, tmp_path: Path) -> None:
    first = run(source, tmp_path, "first", 0.1, seed=1)
    second = run(source, tmp_path, "second", 0.1, seed=2)
    first_customers = xml_customers(first.output_dir / "Batch1" / "CustomerMgmt.xml")[0]
    second_customers = xml_customers(second.output_dir / "Batch1" / "CustomerMgmt.xml")[0]
    assert first_customers != second_customers
    assert first.manifest_hash != second.manifest_hash


def test_the_manifest_records_provider_seed_scale_version_and_source_hash(source: Path, tmp_path: Path) -> None:
    source_manifest = staging.verify_staging(source)
    result = run(source, tmp_path, "out", 0.01, seed=7)
    manifest = staging.verify_staging(result.output_dir)
    recorded = manifest["source"]
    assert recorded["provider"] == "benchbox-datagen-downsampled"
    assert recorded["seed"] == 7
    assert recorded["target_scale"] == 0.01
    assert recorded["downsampler_version"] == downsample.DOWNSAMPLER_VERSION
    assert recorded["source_data_sha256"] == staging.source_data_sha256(source_manifest)
    assert recorded["source_scale_factor"] == 3
    assert manifest["scale_factor"] == 0.01
    assert manifest["manifest_hash"] == result.manifest_hash
    on_disk = json.loads((result.output_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert on_disk["source"]["provider"] == "benchbox-datagen-downsampled"


def test_the_default_seed_is_recorded_when_none_is_given(source: Path, tmp_path: Path) -> None:
    result = downsample.downsample(source, tmp_path / "out", 0.1, covered_tax_rates=3)
    assert staging.verify_staging(result.output_dir)["source"]["seed"] == downsample.DEFAULT_SEED


def test_distinct_scales_have_distinct_identities_even_though_they_round_to_zero(source: Path, tmp_path: Path) -> None:
    small = run(source, tmp_path, "small", 0.01)
    middle = run(source, tmp_path, "middle", 0.1)
    assert small.manifest_hash != middle.manifest_hash


@pytest.mark.parametrize("scale", [0.5, 3.0, 0.011, 10.0])
def test_only_the_three_test_scales_are_accepted(source: Path, tmp_path: Path, scale: float) -> None:
    with pytest.raises(downsample.DownsampleError, match="not one of"):
        run(source, tmp_path, "out", scale)


def test_a_source_that_is_not_scale_three_native_output_is_refused(tmp_path: Path) -> None:
    other = build_source(tmp_path / "other")
    (other / "_datagen_manifest.json").unlink()
    staging.write_manifest(
        other, 5, {"historical": 0}, {"provider": staging.NATIVE_PROVIDER, "library_version": "1.2.3"}
    )
    with pytest.raises(downsample.DownsampleError, match="scale factor 5"):
        run(other, tmp_path, "out")
    third = build_source(tmp_path / "third")
    (third / "_datagen_manifest.json").unlink()
    staging.write_manifest(third, 3, {"historical": 0}, {"provider": "other"})
    with pytest.raises(staging.StagingOutputError, match="no longer supports"):
        run(third, tmp_path, "out2")


def test_a_modified_source_file_is_refused_before_anything_is_written(source: Path, tmp_path: Path) -> None:
    write(source / "Batch2" / "Trade.txt", "tampered\n")
    with pytest.raises(staging.StagingTamperedError):
        run(source, tmp_path, "out")
    assert not (tmp_path / "out").exists()


def test_a_non_empty_output_directory_is_refused(source: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "x").write_text("x", encoding="utf-8")
    with pytest.raises(downsample.DownsampleError, match="not empty"):
        run(source, tmp_path, "out")


def test_a_trade_naming_an_account_no_customer_creates_is_refused(tmp_path: Path) -> None:
    source = build_source(tmp_path / "source")
    write(source / "Batch2" / "Trade.txt", trade_row(2, 300, 9999))
    (source / "_datagen_manifest.json").unlink()
    staging.write_manifest(
        source, 3, {"historical": 0}, {"provider": staging.NATIVE_PROVIDER, "library_version": "1.2.3"}
    )
    with pytest.raises(downsample.DownsampleError, match="account 9999"):
        run(source, tmp_path, "out")


def test_the_output_loads_through_the_recount_and_answer_key_readers(source: Path, tmp_path: Path) -> None:
    run(source, tmp_path, "out", 0.1)
    out = tmp_path / "out"
    assert recount.recount_answer_key(out) == []
    assert re.fullmatch(r"[0-9a-f]{64}", staging.verify_staging(out)["manifest_hash"])
    assert (
        next(csv.reader([(out / "Batch1" / "Prospect_audit.csv").read_text(encoding="utf-8").splitlines()[1]]))[0]
        == "Prospect"
    )


def test_each_incremental_batch_keeps_an_update_of_a_customer_whose_account_already_exists(
    source: Path, tmp_path: Path
) -> None:
    run(source, tmp_path, "out", 0.01)
    _, accounts, _ = xml_customers(tmp_path / "out" / "Batch1" / "CustomerMgmt.xml")
    created = set(accounts.values())
    for batch in downsample.INCREMENTAL_BATCHES:
        updated = {row[2] for row in lines(tmp_path / "out" / f"Batch{batch}" / "Customer.txt") if row[0] == "U"}
        assert updated & created, batch
        created |= {row[4] for row in lines(tmp_path / "out" / f"Batch{batch}" / "Account.txt") if row[0] == "I"}


def local_tax_rates(root: Path, incremental: bool = True) -> set[str]:
    names = {row[0]: row[1] for row in lines(root / "Batch1" / "TaxRate.txt")}
    found: set[str] = set()
    for action in ElementTree.parse(root / "Batch1" / "CustomerMgmt.xml").getroot():
        local = action.find("Customer/TaxInfo/C_LCL_TX_ID")
        if action.get("ActionType") == "NEW" and local is not None:
            found.add(names[local.text])
    for batch in downsample.INCREMENTAL_BATCHES if incremental else ():
        found |= {names[row[-2]] for row in lines(root / f"Batch{batch}" / "Customer.txt") if row[0] == "I"}
    return found


@pytest.mark.parametrize("scale", [0.01, 0.1])
def test_the_kept_customers_cover_more_than_three_hundred_local_tax_rates(tmp_path: Path, scale: float) -> None:
    source = build_source(tmp_path / "source", historical=400, tax_count=330)
    result = downsample.downsample(source, tmp_path / "out", scale)
    assert len(local_tax_rates(result.output_dir)) > 300
    recorded = staging.verify_staging(result.output_dir)["source"]
    assert 0 < result.coverage_customers == recorded["coverage_customers"] <= downsample.COVERED_TAX_RATES == 301
    assert result.customers_kept >= result.coverage_customers
    assert_closed(result.output_dir)


def test_coverage_customers_are_added_only_for_the_tax_rates_the_sample_still_misses(tmp_path: Path) -> None:
    source = build_source(tmp_path / "source", historical=400, tax_count=330)
    natural = downsample.downsample(source, tmp_path / "natural", 0.01, covered_tax_rates=0)
    reached = len(local_tax_rates(natural.output_dir, incremental=False))
    exact = downsample.downsample(source, tmp_path / "exact", 0.01, covered_tax_rates=reached)
    one_more = downsample.downsample(source, tmp_path / "more", 0.01, covered_tax_rates=reached + 1)

    assert natural.coverage_customers == exact.coverage_customers == 0
    assert one_more.coverage_customers == 1
    assert one_more.customers_kept == exact.customers_kept + 1


def test_coverage_customers_are_chosen_from_the_seed(tmp_path: Path) -> None:
    source = build_source(tmp_path / "source", historical=400, tax_count=330)
    first = downsample.downsample(source, tmp_path / "a", 0.01, seed=1)
    second = downsample.downsample(source, tmp_path / "b", 0.01, seed=2)
    assert (
        xml_customers(first.output_dir / "Batch1" / "CustomerMgmt.xml")[0]
        != xml_customers(second.output_dir / "Batch1" / "CustomerMgmt.xml")[0]
    )


def test_fewer_distinct_tax_rates_than_the_coverage_target_is_refused(source: Path, tmp_path: Path) -> None:
    with pytest.raises(downsample.DownsampleError, match="12 distinct local tax rates; 301 must be covered"):
        downsample.downsample(source, tmp_path / "out", 0.01)


def kept_trades(root: Path) -> set[str]:
    trades: set[str] = set()
    for batch in recount.BATCH_IDS:
        trade_id = downsample.TRADE[batch][0]
        trades |= {row[trade_id] for row in lines(root / f"Batch{batch}" / "Trade.txt")}
    return trades


def fact_rows(root: Path) -> dict[str, int]:
    names = ("Trade", "TradeHistory", "CashTransaction", "HoldingHistory", "WatchHistory", "DailyMarket")
    counts = dict.fromkeys(names, 0)
    for batch in recount.BATCH_IDS:
        for name in names:
            path = root / f"Batch{batch}" / f"{name}.txt"
            if path.is_file():
                counts[name] += len(lines(path))
    return counts


def test_fact_rows_shrink_with_the_scale_and_closure_still_holds(source: Path, tmp_path: Path) -> None:
    counts = {}
    for scale in (0.01, 0.1, 1.0):
        result = run(source, tmp_path, f"s{scale}", scale, covered_tax_rates=12)
        assert_closed(result.output_dir)
        counts[scale] = fact_rows(result.output_dir)
    full = fact_rows(source)
    for name in ("Trade", "CashTransaction", "WatchHistory", "DailyMarket"):
        assert counts[0.01][name] <= counts[0.1][name] <= counts[1.0][name] <= full[name], name
    for name in ("Trade", "CashTransaction", "WatchHistory"):
        assert counts[1.0][name] < full[name], name
        assert counts[0.01][name] < counts[1.0][name], name
    assert counts[0.01]["Trade"] < full["Trade"] * 0.2


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_each_batch_keeps_its_whole_proportional_trade_budget_and_every_excess_is_recorded(
    source: Path, tmp_path: Path, scale: float
) -> None:
    result = run(source, tmp_path, "out", scale)
    recorded = staging.verify_staging(result.output_dir)["source"]
    fraction = scale / downsample.SOURCE_SCALE
    for batch, key in downsample.BATCH_ROW_KEYS.items():
        budget = recorded["trade_budget"][key]
        id_column = downsample.TRADE[batch][0]
        written = {row[id_column] for row in lines(result.output_dir / f"Batch{batch}" / "Trade.txt")}
        assert budget["target"] == max(1, round(fraction * budget["source_trades"])), key
        assert budget["kept"] == len(written), key
        assert budget["sampled"] == budget["target"], key
        assert (
            budget["kept"]
            == budget["sampled"]
            + budget["forced_by_holdings"]
            + budget["forced_by_rare_cases"]
            + budget["shared_with_other_batches"]
        )
        assert budget["shared_with_other_batches"] >= 0, key
        source_trades = lines(source / f"Batch{batch}" / "Trade.txt")
        offset = 0 if batch == 1 else answer_key.INCREMENTAL_OFFSET
        rare_symbols = {
            row[downsample.TRADE[batch][1]]
            for row in source_trades
            if any(answer_key.trade_flags(row, offset, Path("Trade.txt")))
        }
        ranked = sorted(
            {row[downsample.TRADE[batch][1]] for row in source_trades},
            key=lambda symbol: (
                symbol not in rare_symbols,
                downsample._rank(downsample.DEFAULT_SEED, "security", symbol),
            ),
        )
        kept_symbols = {
            row[downsample.TRADE[batch][1]] for row in lines(result.output_dir / f"Batch{batch}" / "Trade.txt")
        }
        outside_prefix = kept_symbols - set(ranked[: budget["securities"]])
        assert (
            len(outside_prefix)
            <= budget["forced_by_holdings"] + budget["forced_by_rare_cases"] + budget["shared_with_other_batches"]
        ), key
        watch = recorded["watch_budget"][key]
        assert watch["target"] == max(1, round(fraction * watch["source_pairs"])), key
        assert watch["sampled"] == watch["target"], key
        assert watch["kept"] == watch["sampled"] + watch["shared_with_other_batches"], key
        cash = recorded["cash_budget"][key]
        written_cash = len(lines(result.output_dir / f"Batch{batch}" / "CashTransaction.txt"))
        assert cash["target"] == max(1, round(fraction * cash["source_rows"])), key
        assert cash["kept"] == cash["sampled"] == cash["target"] == written_cash, key
    assert recorded["trades_kept"] == result.trades_kept == len(kept_trades(result.output_dir))
    assert recorded["proportional_customers"] == round(fraction * recorded["customers_total"])
    _, accounts, _ = xml_customers(result.output_dir / "Batch1" / "CustomerMgmt.xml")
    added = {
        row[2]
        for batch in downsample.INCREMENTAL_BATCHES
        for row in lines(result.output_dir / f"Batch{batch}" / "Account.txt")
    }
    assert result.accounts_kept == len(set(accounts) | added)


def test_a_kept_trade_keeps_its_whole_history_and_a_dropped_trade_keeps_none(source: Path, tmp_path: Path) -> None:
    result = run(source, tmp_path, "out", 0.1)
    trades = kept_trades(result.output_dir)
    source_history = lines(source / "Batch1" / "TradeHistory.txt")
    expected = [row for row in source_history if row[0] in trades]
    assert lines(result.output_dir / "Batch1" / "TradeHistory.txt") == expected
    for batch in recount.BATCH_IDS:
        held, current = downsample.HOLDING[batch]
        source_rows = lines(source / f"Batch{batch}" / "HoldingHistory.txt")
        want = [row for row in source_rows if row[held] in trades and row[current] in trades]
        assert lines(result.output_dir / f"Batch{batch}" / "HoldingHistory.txt") == want


def test_a_kept_customer_keeps_at_least_one_account_but_not_necessarily_all(source: Path, tmp_path: Path) -> None:
    result = run(source, tmp_path, "out", 0.01, covered_tax_rates=12)
    kept, accounts, _ = xml_customers(result.output_dir / "Batch1" / "CustomerMgmt.xml")
    _, source_accounts, _ = xml_customers(source / "Batch1" / "CustomerMgmt.xml")
    for customer in kept:
        if customer in set(source_accounts.values()):
            assert customer in set(accounts.values()), customer
    thinned = {account for account, owner in source_accounts.items() if owner in kept} - set(accounts)
    assert thinned


def test_securities_market_rows_and_companies_are_exactly_what_the_kept_rows_reach(
    source: Path, tmp_path: Path
) -> None:
    result = run(source, tmp_path, "out", 0.01, covered_tax_rates=12)
    out = result.output_dir
    reached: set[str] = set()
    market: set[str] = set()
    for batch in recount.BATCH_IDS:
        reached |= {row[downsample.TRADE[batch][1]] for row in lines(out / f"Batch{batch}" / "Trade.txt")}
        reached |= {row[downsample.WATCH[batch][1]] for row in lines(out / f"Batch{batch}" / "WatchHistory.txt")}
        market |= {row[downsample.MARKET_SYMBOL[batch]] for row in lines(out / f"Batch{batch}" / "DailyMarket.txt")}
    assert market == reached
    companies, symbols, security_refs, financial_refs = finwire_records(out / "Batch1")
    assert symbols == reached
    assert companies == security_refs
    assert financial_refs <= companies


def test_a_kept_historical_customer_update_reaches_at_least_two_kept_accounts(source: Path, tmp_path: Path) -> None:
    result = run(source, tmp_path, "out", 0.01)
    text = (result.output_dir / "Batch1" / "CustomerMgmt.xml").read_text(encoding="utf-8")
    updated = {
        action.find("Customer").get("C_ID")
        for action in ElementTree.fromstring(text)
        if action.get("ActionType") == "UPDCUST"
    }
    _, accounts, _ = xml_customers(result.output_dir / "Batch1" / "CustomerMgmt.xml")
    per_customer = {customer: sum(owner == customer for owner in accounts.values()) for customer in updated}
    assert updated
    assert max(per_customer.values()) >= 2


NATIVE_VERSION = "9.9.9"


def as_native(source: Path, version: str = NATIVE_VERSION) -> None:
    staging.write_manifest(
        source,
        3,
        {"historical": 0, "incremental_1": 0, "incremental_2": 0},
        {"provider": staging.NATIVE_PROVIDER, "library_version": version},
    )


@pytest.fixture
def native_calls(source: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    calls: list[tuple[object, ...]] = []
    as_native(source)

    def fake_generate(scale, output):
        calls.append((scale, Path(output)))
        return staging.result_from_manifest(source, staging.verify_staging(source), 0.0, reused=True)

    monkeypatch.setattr(staging, "generate", fake_generate)
    monkeypatch.setattr(staging, "load_benchbox_datagen", lambda: SimpleNamespace(__version__=NATIVE_VERSION))
    return calls


def test_generate_builds_the_test_scale_from_the_scale_three_native_source(
    native_calls: list[tuple[object, ...]], tmp_path: Path
) -> None:
    result = downsample.generate(0.1, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)

    assert native_calls == [(3, tmp_path / "sf3")]
    assert result.scale_factor == 0.1
    assert result.reused is False
    assert staging.verify_staging(tmp_path / "out")["manifest_hash"] == result.manifest_hash


def test_generate_reuses_matching_output_and_rebuilds_when_the_seed_or_scale_differs(
    native_calls: list[tuple[object, ...]], tmp_path: Path
) -> None:
    first = downsample.generate(0.1, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)
    again = downsample.generate(0.1, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)
    other_seed = downsample.generate(0.1, tmp_path / "out", tmp_path / "sf3", seed=5, covered_tax_rates=3)
    other_scale = downsample.generate(0.01, tmp_path / "out", tmp_path / "sf3", seed=5, covered_tax_rates=3)

    assert again.reused and again.manifest_hash == first.manifest_hash
    assert len(native_calls) == 3
    assert not other_seed.reused and other_seed.manifest_hash != first.manifest_hash
    assert not other_scale.reused and other_scale.scale_factor == 0.01


def test_generate_never_clears_a_directory_holding_files_it_did_not_write(
    native_calls: list[tuple[object, ...]], tmp_path: Path
) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "mine.txt").write_text("mine", encoding="utf-8")

    with pytest.raises(staging.StagingOutputError, match="refusing to write"):
        downsample.generate(0.1, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)

    assert (tmp_path / "out" / "mine.txt").read_text(encoding="utf-8") == "mine"


def test_a_warm_run_reuses_a_valid_sample_without_touching_the_source(
    native_calls: list[tuple[object, ...]], tmp_path: Path
) -> None:
    downsample.generate(0.01, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)
    native_calls.clear()

    again = downsample.generate(0.01, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)

    assert again.reused
    assert native_calls == []


def test_a_new_library_version_rebuilds_the_sample_but_keeps_its_identity(
    native_calls: list[tuple[object, ...]], source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = downsample.generate(0.01, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)
    as_native(source, "9.9.10")
    monkeypatch.setattr(staging, "load_benchbox_datagen", lambda: SimpleNamespace(__version__="9.9.10"))

    second = downsample.generate(0.01, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3)

    assert not second.reused
    assert second.manifest_hash == first.manifest_hash
    assert staging.verify_staging(tmp_path / "out")["source"]["source_library_version"] == "9.9.10"


def test_concurrent_cold_runs_build_the_shared_source_and_the_sample_once(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_native(source)
    monkeypatch.setattr(staging, "load_benchbox_datagen", lambda: SimpleNamespace(__version__=NATIVE_VERSION))
    state = {"active": 0, "peak": 0, "builds": 0}
    guard = threading.Lock()

    def slow_generate(scale, output):
        with guard:
            state["active"] += 1
            state["builds"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with guard:
            state["active"] -= 1
        return staging.result_from_manifest(source, staging.verify_staging(source), 0.0, reused=True)

    monkeypatch.setattr(staging, "generate", slow_generate)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(
            pool.map(
                lambda _: downsample.generate(0.01, tmp_path / "out", tmp_path / "sf3", covered_tax_rates=3),
                range(3),
            )
        )

    assert state["peak"] == 1
    assert state["builds"] == 1
    assert sorted(result.reused for result in results) == [False, True, True]
    assert len({result.manifest_hash for result in results}) == 1


def test_generate_refuses_a_scale_other_than_the_test_scales(
    native_calls: list[tuple[object, ...]], tmp_path: Path
) -> None:
    with pytest.raises(downsample.DownsampleError, match="not one of"):
        downsample.generate(0.5, tmp_path / "out", tmp_path / "sf3")
    assert native_calls == []


def test_trade_fees_equal_to_the_exact_trade_value_are_not_rare(source: Path, tmp_path: Path) -> None:
    for batch in (1, 2):
        path = source / f"Batch{batch}" / "Trade.txt"
        trades = lines(path)
        offset = 0 if batch == 1 else answer_key.INCREMENTAL_OFFSET
        row = trades[0 if batch == 1 else 4]
        row[answer_key.TRADE_QUANTITY_COLUMN + offset] = "100"
        row[answer_key.TRADE_PRICE_COLUMN + offset : answer_key.TRADE_COMMISSION_COLUMN + offset + 1] = [
            "0.29",
            "29.00",
            "29.00",
        ]
        write(path, "".join("|".join(trade) + "\n" for trade in trades))
    staging.write_manifest(
        source,
        3,
        {"historical": 0, "incremental_1": 0, "incremental_2": 0},
        {"provider": staging.NATIVE_PROVIDER, "library_version": "1.2.3"},
    )

    result = run(source, tmp_path, "out", 1.0)
    rare = staging.verify_staging(result.output_dir)["source"]["rare_cases"]
    attributes = ("T_InvalidCommision", "T_InvalidCharge")
    for batch in (1, 2):
        for attribute in attributes:
            assert rare["source_candidates"][f"{attribute}.Batch{batch}"] == 1
    key = answer_key.build_answer_key(result.output_dir, downsample.SOURCE_SCALE)
    for batch in recount.BATCH_IDS:
        rows = key[f"Batch{batch}/Trade_audit.csv"]
        counts = {row.attribute: int(row.value) for row in rows if row.attribute in attributes}
        assert counts == dict.fromkeys(attributes, 1)


def test_trade_flags_keep_nonfinite_and_malformed_input_behavior(tmp_path: Path) -> None:
    path = tmp_path / "Trade.txt"
    fields = trade_row(1, 1, 1, commission="NaN", charge="Inf").split("|")
    assert answer_key.trade_flags(fields, 0, path) == (False, False, True)
    fields[answer_key.TRADE_PRICE_COLUMN] = "NaN"
    assert answer_key.trade_flags(fields, 0, path) == (False, False, False)
    fields[answer_key.TRADE_PRICE_COLUMN] = "Infinity"
    fields[answer_key.TRADE_QUANTITY_COLUMN] = "0"
    assert answer_key.trade_flags(fields, 0, path) == (False, False, False)
    for malformed in ("1__2", "sNaN", "NaN12"):
        fields[answer_key.TRADE_CHARGE_COLUMN] = malformed
        with pytest.raises(recount.RecountError, match=f"'{malformed}' where T_CHRG must be a number"):
            answer_key.trade_flags(fields, 0, path)


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_every_rare_audit_case_the_source_has_survives_the_sample(source: Path, tmp_path: Path, scale: float) -> None:
    result = run(source, tmp_path, "out", scale)
    rare = staging.verify_staging(result.output_dir)["source"]["rare_cases"]

    assert len(rare["source_candidates"]) == len(downsample.RARE_ATTRIBUTES) * len(recount.BATCH_IDS)
    assert rare["source_candidates"]["C_TIER_INV.Batch1"] == 2
    for name in rare["source_candidates"]:
        assert rare["kept_rows"][name] > 0, name
    for batch in recount.BATCH_IDS:
        records = list(recount.customer_records(result.output_dir, batch))
        assert any(record.tier_invalid for record in records), batch
        assert any(record.too_old for record in records), batch
        assert any(record.too_young for record in records), batch
        offset = 0 if batch == 1 else answer_key.INCREMENTAL_OFFSET
        trades = lines(result.output_dir / f"Batch{batch}" / "Trade.txt")
        flags = [answer_key.trade_flags(fields, offset, Path("Trade.txt")) for fields in trades]
        for position in range(3):
            assert any(flag[position] for flag in flags), (batch, position)


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_every_alert_check_has_a_positive_answer_key_row_in_every_batch(
    source: Path, tmp_path: Path, scale: float
) -> None:
    result = run(source, tmp_path, "out", scale)
    alerts = {*downsample.RARE_ATTRIBUTES}
    rows = [
        row
        for audit_rows in answer_key.build_answer_key(result.output_dir, downsample.SOURCE_SCALE).values()
        for row in audit_rows
        if row.attribute in alerts
    ]

    assert {(row.attribute, row.batch) for row in rows} == {
        (attribute, batch) for attribute in alerts for batch in recount.BATCH_IDS
    }
    assert all(int(row.value) > 0 for row in rows)


def test_a_corrupted_answer_key_is_refused_and_leaves_no_output(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = answer_key.build_answer_key

    def corrupted(staging: Path, scale: float) -> answer_key.AnswerKey:
        key = real(staging, scale)
        file = "Batch1/Trade_audit.csv"
        key[file] = tuple(
            replace(row, value=str(int(row.value) + 1)) if row.attribute == "T_Records" else row for row in key[file]
        )
        return key

    monkeypatch.setattr(answer_key, "build_answer_key", corrupted)

    with pytest.raises(downsample.DownsampleError, match="T_Records for Batch1"):
        run(source, tmp_path, "out", 0.1)
    assert not (tmp_path / "out").exists()


def test_a_key_whose_generator_rows_differ_from_the_source_generator_audit_is_refused(tmp_path: Path) -> None:
    (tmp_path / answer_key.GENERATOR_AUDIT).write_bytes(b"DataSet, BatchID ,Date , Attribute , Value, DValue\r\n")
    key = {answer_key.GENERATOR_AUDIT: (answer_key.AuditRow("Generator", 1, "", "SF", "", "3000.0"),)}

    with pytest.raises(downsample.DownsampleError, match="Generator_audit.csv differs"):
        downsample._check_key(tmp_path, key, {})


def test_a_zero_tax_rate_floor_drops_the_coverage_customers_and_keeps_the_sample_closed(
    source: Path, tmp_path: Path
) -> None:
    padded = run(source, tmp_path, "padded", 0.01, covered_tax_rates=12)
    bare = run(source, tmp_path, "bare", 0.01, covered_tax_rates=0)

    assert bare.coverage_customers == 0
    assert bare.customers_kept < padded.customers_kept
    assert_closed(bare.output_dir)
