from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from scripts.tpcdi import compare_warehouses as harness

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCHEMA = """
CREATE TABLE DimCustomer (
  SK_CustomerID BIGINT, CustomerID BIGINT, TaxID VARCHAR, Status VARCHAR, LastName VARCHAR, FirstName VARCHAR,
  MiddleInitial VARCHAR, Gender VARCHAR, Tier SMALLINT, DOB DATE, AddressLine1 VARCHAR, AddressLine2 VARCHAR,
  PostalCode VARCHAR, City VARCHAR, StateProv VARCHAR, Country VARCHAR, Phone1 VARCHAR, Phone2 VARCHAR,
  Phone3 VARCHAR, Email1 VARCHAR, Email2 VARCHAR, NationalTaxRateDesc VARCHAR, NationalTaxRate DECIMAL(6,5),
  LocalTaxRateDesc VARCHAR, LocalTaxRate DECIMAL(6,5), AgencyID VARCHAR, CreditRating INTEGER, NetWorth BIGINT,
  MarketingNameplate VARCHAR, IsCurrent BOOLEAN, BatchID INTEGER, EffectiveDate DATE, EndDate DATE);
CREATE TABLE DimAccount (
  SK_AccountID BIGINT, AccountID BIGINT, SK_BrokerID BIGINT, SK_CustomerID BIGINT, Status VARCHAR,
  AccountDesc VARCHAR, TaxStatus INTEGER, IsCurrent BOOLEAN, BatchID INTEGER, EffectiveDate DATE, EndDate DATE);
CREATE TABLE DimTrade (
  TradeID BIGINT, SK_CreateDateID BIGINT, SK_CreateTimeID BIGINT, SK_CustomerID BIGINT, SK_AccountID BIGINT);
CREATE TABLE FactHoldings (TradeID BIGINT, CurrentTradeID BIGINT, SK_CustomerID BIGINT, SK_AccountID BIGINT);
CREATE TABLE FactCashBalances (
  SK_CustomerID BIGINT, SK_AccountID BIGINT, SK_DateID BIGINT, Cash DECIMAL(15,2), BatchID INTEGER);
CREATE TABLE FactWatches (
  SK_CustomerID BIGINT, SK_SecurityID VARCHAR, SK_DateID_DatePlaced BIGINT, SK_DateID_DateRemoved BIGINT,
  BatchID INTEGER);
CREATE TABLE FactMarketHistory (SK_SecurityID VARCHAR, SK_DateID BIGINT, PERatio DECIMAL(10,2), BatchID INTEGER);
CREATE TABLE Prospect (
  AgencyID VARCHAR, SK_RecordDateID BIGINT, IsCustomer BOOLEAN, LastName VARCHAR, FirstName VARCHAR,
  AddressLine1 VARCHAR, AddressLine2 VARCHAR, PostalCode VARCHAR, CreditRating INTEGER, NetWorth BIGINT,
  MarketingNameplate VARCHAR);
CREATE TABLE DImessages (
  BatchID INTEGER, MessageType VARCHAR, MessageSource VARCHAR, MessageText VARCHAR, MessageData VARCHAR);
"""

FOREVER = "9999-12-31"
CHANGE = "2017-07-08"


def customer(
    key, customer_id, name, *, agency, rating, current=True, batch=1, start="2011-01-01", end=FOREVER, **other
):
    row = {
        "SK_CustomerID": key,
        "CustomerID": customer_id,
        "Status": "Active",
        "LastName": name,
        "FirstName": "Ann",
        "AddressLine1": "1 Road",
        "PostalCode": "111",
        "Tier": 1,
        "AgencyID": agency,
        "CreditRating": rating,
        "NetWorth": 500 if agency else None,
        "MarketingNameplate": "MoneyAlert" if agency else None,
        "IsCurrent": current,
        "BatchID": batch,
        "EffectiveDate": start,
        "EndDate": end,
    }
    return {**row, **other}


def account(key, customer_key, *, current=True, batch=1, start="2011-01-01", end=FOREVER):
    return (key, 100, 5, customer_key, "Active", "desc", 1, current, batch, start, end)


def prospect(agency, record_date, name, rating, *, is_customer):
    return (agency, record_date, is_customer, name, "Ann", "1 Road", None, "111", rating, 500, "MoneyAlert")


MESSAGES_BOTH = [(batch, "Validation", "DimAccount", "Row count", "2") for batch in (2, 3)]


def build(path: Path, benchbox: bool) -> Path:
    shared = [
        customer(30, 3, "Cole", agency="A3", rating=640, Status="Inactive"),
        customer(40, 4, "Dunn", agency=None, rating=None, batch=2, start=CHANGE, Tier=None),
    ]
    if benchbox:
        customers = [
            customer(10, 1, "Abel", agency="A1", rating=600, current=False, end=CHANGE),
            customer(20, 1, "Abel", agency="A1", rating=700, batch=2, start=CHANGE),
            customer(50, 2, "Boyd", agency="A2", rating=650),
            *shared,
        ]
        accounts = [account(1000, 10, current=False, end=CHANGE), account(1001, 20, batch=2, start=CHANGE)]
        keys = (20, 1001)
    else:
        customers = [
            customer(10, 1, "Abel", agency="A1", rating=700),
            customer(50, 2, "Boyd", agency=None, rating=None),
            *shared,
        ]
        accounts = [account(1000, 10)]
        keys = (10, 1000)
    prospects = [
        prospect("A1", 20170708, "Abel", 700, is_customer=True),
        prospect("A3", 20170708, "Cole", 640, is_customer=not benchbox),
    ]
    if benchbox:
        prospects.append(prospect("A2", 20170707, "Boyd", 650, is_customer=True))
    messages = list(MESSAGES_BOTH)
    if benchbox:
        messages += [
            (2, "Visibility_2", "DimAccount", "Row count", "2"),
            (3, "Visibility_1", "DimAccount", "Row count", "2"),
            (2, "Alert", "DimCustomer", "Invalid customer tier", "C_ID = 4, C_TIER = "),
            (2, "Alert", "FactMarketHistory", "No earnings for company", "DM_S_SYMB = AAA"),
        ]
    else:
        messages += [(3, "Visibility_2", "DimAccount", "Row count", "2")]
    connection = duckdb.connect(str(path))
    connection.execute(SCHEMA)
    for row in customers:
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        connection.execute(f"INSERT INTO DimCustomer ({columns}) VALUES ({marks})", list(row.values()))
    for table, rows in {
        "DimAccount": accounts,
        "DimTrade": [(500, 20170708, 1, *keys)],
        "FactHoldings": [(500, 500, *keys)],
        "FactCashBalances": [(*keys, 20170708, 5, 2)],
        "FactWatches": [(keys[0], "AAA 2000-01-01", 20170708, None, 2)],
        "FactMarketHistory": [("AAA 2000-01-01", 20170708, None, 2)],
        "Prospect": prospects,
        "DImessages": messages,
    }.items():
        marks = ", ".join("?" for _ in rows[0])
        connection.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    connection.close()
    return path


def change(path: Path, statement: str | None) -> Path:
    if statement:
        connection = duckdb.connect(str(path))
        connection.execute(statement)
        connection.close()
    return path


def unexplained(tmp_path: Path, broken: str | None = None, other: str | None = None) -> dict[tuple[str, str], int]:
    report = harness.compare(
        change(build(tmp_path / "left.duckdb", True), broken),
        change(build(tmp_path / "right.duckdb", False), other),
        harness.load_expected(harness.DEFAULT_EXPECTED),
    )
    return {(d.table, d.subject if d.kind == "column_value" else d.kind): d.unexplained for d in report.unaccepted()}


UNPROVABLE = {("DimCustomer", "CreditRating"): 1, ("Prospect", "rows_only_left"): 1}


def test_a_prospect_only_change_leaves_only_what_the_warehouses_cannot_prove(tmp_path):
    assert unexplained(tmp_path) == UNPROVABLE


@pytest.mark.parametrize(
    ("broken", "finding"),
    [
        (
            "UPDATE Prospect SET IsCustomer = TRUE WHERE AgencyID = 'A3'; "
            "UPDATE Prospect SET IsCustomer = FALSE WHERE AgencyID = 'A1'",
            ("Prospect", "IsCustomer"),
        ),
        ("UPDATE DimCustomer SET AgencyID = 'ZZ' WHERE CustomerID = 2", ("DimCustomer", "AgencyID")),
        ("UPDATE DimCustomer SET CreditRating = 651 WHERE CustomerID = 2", ("DimCustomer", "CreditRating")),
        ("UPDATE DimCustomer SET NetWorth = 501 WHERE CustomerID = 2", ("DimCustomer", "NetWorth")),
        (
            "UPDATE DimCustomer SET MarketingNameplate = 'Boomer' WHERE CustomerID = 2",
            ("DimCustomer", "MarketingNameplate"),
        ),
        ("UPDATE DimCustomer SET City = 'Elsewhere' WHERE SK_CustomerID = 20", ("DimCustomer", "rows_only_left")),
        ("UPDATE DimCustomer SET IsCurrent = FALSE WHERE CustomerID = 3", ("DimCustomer", "IsCurrent")),
        ("UPDATE DimCustomer SET EndDate = DATE '2017-07-09' WHERE SK_CustomerID = 10", ("DimCustomer", "EndDate")),
        ("UPDATE DimAccount SET AccountDesc = 'other' WHERE SK_AccountID = 1001", ("DimAccount", "rows_only_left")),
        ("UPDATE DimAccount SET EndDate = DATE '2017-07-10' WHERE SK_AccountID = 1000", ("DimAccount", "EndDate")),
        ("UPDATE DimAccount SET EndDate = DATE '2017-07-10' WHERE SK_AccountID = 1000", ("DimAccount", "IsCurrent")),
        ("UPDATE DimTrade SET SK_CustomerID = 30", ("DimTrade", "SK_CustomerID")),
        ("UPDATE DimTrade SET SK_AccountID = 999", ("DimTrade", "SK_AccountID")),
        ("UPDATE FactHoldings SET SK_CustomerID = 30", ("FactHoldings", "SK_CustomerID")),
        ("UPDATE FactHoldings SET SK_AccountID = 999", ("FactHoldings", "SK_AccountID")),
        ("UPDATE FactCashBalances SET Cash = 6", ("FactCashBalances", "rows_only_left")),
        ("UPDATE FactCashBalances SET Cash = 6", ("FactCashBalances", "rows_only_right")),
        ("UPDATE FactWatches SET SK_DateID_DateRemoved = 20170709", ("FactWatches", "rows_only_left")),
        ("UPDATE FactWatches SET SK_DateID_DateRemoved = 20170709", ("FactWatches", "rows_only_right")),
        ("UPDATE DImessages SET MessageData = '3' WHERE MessageType = 'Visibility_2'", ("DImessages", "messages")),
        ("UPDATE DImessages SET MessageData = '3' WHERE MessageType = 'Visibility_1'", ("DImessages", "messages")),
        (
            "UPDATE DImessages SET MessageData = 'C_ID = 9, C_TIER = ' WHERE MessageText = 'Invalid customer tier'",
            ("DImessages", "messages"),
        ),
        (
            "UPDATE DImessages SET MessageData = 'DM_S_SYMB = BBB' WHERE MessageText = 'No earnings for company'",
            ("DImessages", "messages"),
        ),
    ],
)
def test_a_wrong_benchbox_value_is_refused(tmp_path, broken, finding):
    assert unexplained(tmp_path, broken).get(finding, 0) > UNPROVABLE.get(finding, 0)


ALERT = "(2, 'Alert', 'FactMarketHistory', 'No earnings for company', 'DM_S_SYMB = {}')"


@pytest.mark.parametrize(("symbols", "is_refused"), [(["AAA"], False), (["ZZZ"], True), (["AAA", "ZZZ", "QQQ"], True)])
def test_the_other_side_may_alert_only_the_symbols_it_has_no_ratio_for(tmp_path, symbols, is_refused):
    other = "INSERT INTO DImessages VALUES " + ", ".join(ALERT.format(symbol) for symbol in symbols)
    broken = "INSERT INTO DImessages VALUES " + ALERT.format("AAA")
    broken += "; INSERT INTO FactMarketHistory VALUES ('AAA 2000-01-01', 20170709, NULL, 2)"
    other += "; INSERT INTO FactMarketHistory VALUES ('AAA 2000-01-01', 20170709, NULL, 2)"
    assert (("DImessages", "messages") in unexplained(tmp_path, broken, other)) is is_refused


def test_entries_naming_absent_tables_are_not_bound_when_nothing_differs(tmp_path):
    left, right = tmp_path / "left.duckdb", tmp_path / "right.duckdb"
    for path in (left, right):
        connection = duckdb.connect(str(path))
        connection.execute(
            "CREATE TABLE FactCashBalances AS SELECT 1 AS SK_CustomerID, 2 AS SK_AccountID, 20170708 AS SK_DateID"
        )
        connection.execute(
            "CREATE TABLE FactWatches AS SELECT 1 AS SK_CustomerID, 2 AS SK_SecurityID, 20170708 AS SK_DateID_DatePlaced"
        )
        connection.close()
    assert harness.compare(left, right, harness.load_expected(harness.DEFAULT_EXPECTED)).unaccepted() == []
