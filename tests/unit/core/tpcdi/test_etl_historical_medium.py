from __future__ import annotations

from datetime import date

import pytest

from benchbox.core.tpcdi.etl import historical, staging
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

duckdb = pytest.importorskip("duckdb")

BATCH_FILES = {
    "Date.txt": "20170707|2017-07-07|July 7, 2017|2017|2017|20173|2017 Q3|201707|2017 July|201727|2017-W27|5|Friday|2017|2017|20173|2017 Q3|false\n",
    "StatusType.txt": "ACTV|Active\nINAC|Inactive\n",
    "Industry.txt": "AM|Advertising|SC\n",
    "TaxRate.txt": "US1|US rate|0.15000\nCN1|CN rate|0.05000\n",
    "BatchDate.txt": "2017-07-07\n",
    "HR.csv": "7,1,Kim,Sam,,314,Branch,OFFICE1,(726) 088-3331\n",
    "Prospect.csv": (
        "AG1,Lee,Ann,,F,1 Main St,,A1A,Town,ON,Canada,555,250000,1,0,S,30,700,O,Acme,2,50000\n"
        "AG2,Nobody,Bob,,M,2 Side St,,B2B,Town,ON,Canada,555,60000,1,0,S,50,700,O,Acme,2,200000\n"
        "AG3,Ray,Bob,,M,9 Far Rd,,A1A,Town,ON,Canada,555,60000,1,0,S,50,700,O,Acme,2,200000\n"
    ),
}

INGEST = ("dim_date", "status_type", "industry", "tax_rate", "batch_date", "dim_broker", "prospect")
DIMENSION_TABLES = ("DimCompany", "DimSecurity", "Financial", "DimCustomer", "DimAccount", "Prospect")
DIMENSION_STEPS = tuple(step for step in HISTORICAL_STEPS if step.table in DIMENSION_TABLES)


def company(name: str, cik: str, rating: str) -> str:
    return (
        name.ljust(60)
        + cik
        + "ACTV"
        + "AM"
        + rating.ljust(4)
        + "19800101"
        + "1 Road".ljust(80)
        + "".ljust(80)
        + "A1A".ljust(12)
        + "Town".ljust(25)
        + "ON".ljust(20)
        + "Canada".ljust(24)
        + "Chief".ljust(46)
        + "Makes things".ljust(150)
    )


def security(symbol: str, company_key: str) -> str:
    return (
        symbol.ljust(15)
        + "COMMON"
        + "ACTV"
        + "Shares".ljust(70)
        + "NYSE".ljust(6)
        + "1000".rjust(13)
        + "19900101"
        + "19900102"
        + "1.25".rjust(12)
        + company_key.ljust(60)
    )


def financial(company_key: str) -> str:
    return (
        "2002"
        + "1"
        + "20020101"
        + "20020401"
        + "1000.00".rjust(17)
        + "100.00".rjust(17)
        + "0.10".rjust(12)
        + "0.09".rjust(12)
        + "0.10".rjust(12)
        + "5.00".rjust(17)
        + "50.00".rjust(17)
        + "20.00".rjust(17)
        + "1000".rjust(13)
        + "1100".rjust(13)
        + company_key.ljust(60)
    )


def finwire(rectype: str, day: date, value: str, time: str = "12:00:00") -> tuple[str, date, str, str]:
    return (rectype, day, value, f"{day.isoformat()} {time}")


FINWIRE = [
    finwire("CMP", date(2000, 1, 3), company("Alpha", "0000000001", "AAA")),
    finwire("CMP", date(2005, 6, 1), company("Alpha", "0000000001", "ZZ")),
    finwire("CMP", date(2005, 6, 1), company("Alpha", "0000000001", "A"), "08:00:00"),
    finwire("CMP", date(2006, 1, 1), company("Beta", "0000000002", "BB")),
    finwire("SEC", date(2001, 1, 1), security("SYM1", "0000000001")),
    finwire("SEC", date(2006, 2, 1), security("SYM2", "Beta")),
    finwire("SEC", date(2006, 2, 1), security("SYM2", "0000000001"), "08:00:00"),
    finwire("FIN", date(2002, 4, 1), financial("0000000001")),
    finwire("FIN", date(2006, 3, 1), financial("Beta")),
]

CUSTOMER_MGMT_COLUMNS = (
    "customerid BIGINT, accountid BIGINT, brokerid BIGINT, taxid VARCHAR, accountdesc VARCHAR, taxstatus SMALLINT, "
    "lastname VARCHAR, firstname VARCHAR, middleinitial VARCHAR, gender VARCHAR, tier SMALLINT, dob DATE, "
    "addressline1 VARCHAR, addressline2 VARCHAR, postalcode VARCHAR, city VARCHAR, stateprov VARCHAR, "
    "country VARCHAR, phone1 VARCHAR, phone2 VARCHAR, phone3 VARCHAR, email1 VARCHAR, email2 VARCHAR, "
    "lcl_tx_id VARCHAR, nat_tx_id VARCHAR, update_ts TIMESTAMP, actiontype VARCHAR"
)


def action(action_type: str, ts: str, customer: int, **fields) -> dict:
    return {"actiontype": action_type, "update_ts": ts, "customerid": customer, **fields}


ANN = {
    "taxid": "111",
    "lastname": "Lee",
    "firstname": "Ann",
    "gender": "f",
    "dob": "1980-01-01",
    "addressline1": "1 Main St",
    "postalcode": "A1A",
    "city": "Town",
    "stateprov": "ON",
    "nat_tx_id": "US1",
    "lcl_tx_id": "CN1",
}
BOB = {**ANN, "taxid": "222", "lastname": "Ray", "firstname": "Bob", "addressline1": "9 Far Rd", "dob": "1900-01-01"}

ACTIONS = [
    action(
        "NEW",
        "2010-01-01 10:00:00",
        1,
        accountid=11,
        brokerid=7,
        accountdesc="Ann main",
        taxstatus=1,
        tier=1,
        email1="a@x",
        **ANN,
    ),
    action("UPDCUST", "2012-05-05 09:00:00", 1, email1="b@x"),
    action("UPDCUST", "2012-05-05 18:00:00", 1, tier=7),
    action("NEW", "2011-01-01 10:00:00", 2, accountid=21, brokerid=7, accountdesc="Bob main", taxstatus=2, **BOB),
    action("ADDACCT", "2013-01-01 10:00:00", 2, accountid=22, brokerid=7, accountdesc="Bob extra", taxstatus=2),
    action("CLOSEACCT", "2014-01-01 10:00:00", 2, accountid=22),
    action("INACT", "2015-01-01 10:00:00", 2),
]


@pytest.fixture
def warehouse(tmp_path):
    from benchbox.core.tpcdi.schema import TPCDISchemaManager

    batch = tmp_path / "Batch1"
    batch.mkdir()
    for name, text in BATCH_FILES.items():
        (batch / name).write_text(text, encoding="utf-8")
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    staging.load_batch(
        connection,
        tmp_path,
        1,
        steps=[STEPS_BY_NAME[name] for name in INGEST],
        allow_third_party_extensions=False,
    )
    connection.executemany("INSERT INTO FinWire VALUES (?, ?, ?, ?)", FINWIRE)
    connection.execute(f"CREATE TABLE CustomerMgmtRaw ({CUSTOMER_MGMT_COLUMNS})")
    for row in ACTIONS:
        columns = ", ".join(row)
        connection.execute(
            f"INSERT INTO CustomerMgmtRaw ({columns}) VALUES ({', '.join('?' for _ in row)})", list(row.values())
        )
    results = historical.load_historical(connection, steps=DIMENSION_STEPS)
    yield connection, results
    connection.close()


def test_steps_report_the_rows_they_insert(warehouse):
    _, results = warehouse
    assert {result.step.table: result.rows for result in results} == {
        "DimCompany": 3,
        "DimSecurity": 3,
        "Financial": 2,
        "DimCustomer": 4,
        "DimAccount": 7,
        "Prospect": 3,
    }
