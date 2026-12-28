from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow as pa

from benchbox.core.tpcdi.dataframe.common import OPEN_END, arrow_type, conform, empty_table, table_schema
from benchbox.core.tpcdi.schema import CORE_TABLES

BATCH_DATES = {1: date(2017, 7, 7), 2: date(2017, 7, 8), 3: date(2017, 7, 9)}

XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n<TPCDI:Actions xmlns:TPCDI="http://www.tpc.org/tpc-di">\n'
XML_TAIL = "</TPCDI:Actions>\n"


def action(kind: str, stamp: str, customer: int, account: int | None = None, **fields: object) -> str:
    account_attributes = f' CA_ID="{account}"' if account is not None else ""
    if "taxstatus" in fields:
        account_attributes += f' CA_TAX_ST="{fields["taxstatus"]}"'
    children = ""
    if "brokerid" in fields:
        children += f"<CA_B_ID>{fields['brokerid']}</CA_B_ID>"
    if "accountdesc" in fields:
        children += f"<CA_NAME>{fields['accountdesc']}</CA_NAME>"
    account_xml = f"<Account{account_attributes}>{children}</Account>" if account is not None else ""
    return (
        f'  <TPCDI:Action ActionType="{kind}" ActionTS="{stamp}">\n'
        f'    <Customer C_ID="{customer}">{account_xml}</Customer>\n'
        "  </TPCDI:Action>\n"
    )


CUSTOMER_MANAGEMENT = (
    XML_HEAD
    + "".join(
        [
            action("NEW", "2010-01-01T10:00:00", 1, 11, brokerid=7, accountdesc="Ann main", taxstatus=1),
            action("UPDACCT", "2012-02-29T09:00:00", 1, 11, accountdesc="Ann leap day"),
            action("UPDACCT", "2013-06-01T09:00:00", 1, 11, taxstatus=2),
            action("NEW", "2011-01-01T10:00:00", 2, 21, brokerid=7, accountdesc="Bob main", taxstatus=2),
            action("ADDACCT", "2013-01-01T10:00:00", 2, 22, brokerid=7, accountdesc="Bob extra", taxstatus=2),
            action("CLOSEACCT", "2014-01-01T10:00:00", 2, 22),
            action("INACT", "2015-01-01T10:00:00", 2),
            action("NEW", "2018-01-01T10:00:00", 3, 31, brokerid=7, accountdesc="Late", taxstatus=1),
        ]
    )
    + XML_TAIL
)


def customer_row(
    customer: int, status: str, effective: date, end: date, batch: int = 1, current: bool | None = None
) -> dict:
    return {
        "SK_CustomerID": int(f"{effective:%Y%m%d}{customer}"),
        "CustomerID": customer,
        "Status": status,
        "IsCurrent": end == OPEN_END if current is None else current,
        "BatchID": batch,
        "EffectiveDate": effective,
        "EndDate": end,
    }


CUSTOMERS_AFTER = {
    1: [
        customer_row(1, "Active", date(2010, 1, 1), OPEN_END),
        customer_row(2, "Active", date(2011, 1, 1), date(2015, 1, 1)),
        customer_row(2, "Inactive", date(2015, 1, 1), OPEN_END),
    ],
    2: [
        customer_row(1, "Active", date(2010, 1, 1), BATCH_DATES[2], current=False),
        customer_row(1, "Inactive", BATCH_DATES[2], OPEN_END, batch=2),
        customer_row(2, "Active", date(2011, 1, 1), date(2015, 1, 1)),
        customer_row(2, "Inactive", date(2015, 1, 1), OPEN_END),
        customer_row(4, "Active", BATCH_DATES[2], OPEN_END, batch=2),
    ],
    3: [
        customer_row(1, "Active", BATCH_DATES[3], OPEN_END, batch=3),
        customer_row(1, "Inactive", BATCH_DATES[2], BATCH_DATES[3], batch=2, current=False),
        customer_row(1, "Active", date(2010, 1, 1), BATCH_DATES[2], current=False),
        customer_row(2, "Active", date(2011, 1, 1), date(2015, 1, 1)),
        customer_row(2, "Inactive", date(2015, 1, 1), OPEN_END),
        customer_row(4, "Active", BATCH_DATES[2], OPEN_END, batch=2),
    ],
}

ACCOUNT_CHANGES = {
    2: "U|2|11|7|1|Ann renamed|2|ACTV\nU|1|11|7|1|Ann stale|2|ACTV\nI|3|41|7|4||1|ACTV\n",
    3: "U|2|21|7|2|Bob closed|2|INAC\nU|1|21|7|2|Bob stale|2|ACTV\n",
}

SYMBOLS = {
    "AAA": {"sk": 1, "company": 100, "company_id": 1000, "dividend": Decimal("0.01")},
    "BBB": {"sk": 2, "company": 200, "company_id": 2000, "dividend": Decimal("0.25")},
    "CCC": {"sk": 3, "company": 300, "company_id": 3000, "dividend": Decimal("0.10")},
}

MARKET_HISTORY = [
    ("2016-01-04", "AAA", "8.00", "9.00", "7.00", 100),
    ("2016-02-29", "AAA", "8.00", "9.50", "6.50", 200),
    ("2016-08-15", "AAA", "1.00", "9.50", "6.50", 300),
    ("2016-08-15", "BBB", "1.00", "2.00", "0.50", 750),
    ("2017-02-28", "AAA", "8.00", "9.00", "6.50", 400),
    ("2017-03-01", "AAA", "8.00", "8.25", "7.50", 500),
    ("2017-06-30", "AAA", "8.00", "8.00", "7.00", 600),
    ("2016-03-01", "BBB", "16.00", "17.00", "15.00", 700),
    ("2017-07-03", "BBB", "16.00", "18.00", "14.00", 800),
    ("2017-07-03", "BBB", "16.00", "18.00", "14.00", 810),
    ("2017-01-03", "CCC", "5.00", "5.50", "4.50", 900),
]

MARKET_INCREMENTS = {
    2: [
        ("2017-07-08", "AAA", "8.00", "9.75", "6.00", 1000),
        ("2017-07-08", "BBB", "16.00", "16.50", "15.50", 1100),
        ("2017-07-10", "CCC", "5.00", "5.00", "5.00", 1200),
    ],
    3: [
        ("2017-07-09", "AAA", "8.00", "8.10", "7.90", 1300),
        ("2018-03-01", "AAA", "9.00", "9.10", "8.90", 1400),
    ],
}

QUARTER_EPS = {
    100: [("2015-04-01", "4.00"), ("2015-07-01", "4.00"), ("2016-01-01", "2.00"), ("2016-04-01", "2.00")],
    200: [("2016-01-01", "-8.00")],
    300: [("2016-04-01", "1.00"), ("2016-07-01", "-1.00")],
}


def required_defaults(name: str) -> dict[str, object]:
    defaults: dict[str, object] = {}
    for column in CORE_TABLES[name]["columns"]:
        if not column.get("not_null"):
            continue
        kind = arrow_type(column["type"])
        if pa.types.is_boolean(kind):
            defaults[column["name"]] = False
        elif pa.types.is_integer(kind):
            defaults[column["name"]] = 0
        elif pa.types.is_date(kind):
            defaults[column["name"]] = date(2000, 1, 1)
        elif pa.types.is_decimal(kind):
            defaults[column["name"]] = Decimal(0)
        else:
            defaults[column["name"]] = "x"
    return defaults


def rows_table(name: str, rows: list[dict]) -> pa.Table:
    if not rows:
        return empty_table(name)
    filled = [{**required_defaults(name), **row} for row in rows]
    return conform(pa.Table.from_pylist(filled, schema=table_schema(name)), name)


def dim_date_table() -> pa.Table:
    days = [
        date(2015, 1, 1) + timedelta(days=offset) for offset in range((date(2018, 12, 31) - date(2015, 1, 1)).days + 1)
    ]
    return rows_table("DimDate", [{"SK_DateID": int(f"{day:%Y%m%d}"), "DateValue": day} for day in days])


def prerequisite_tables() -> dict[str, pa.Table]:
    securities = [
        {
            "SK_SecurityID": spec["sk"],
            "Symbol": symbol,
            "SK_CompanyID": spec["company"],
            "Dividend": spec["dividend"],
            "IsCurrent": True,
            "BatchID": 1,
            "EffectiveDate": date(2010, 1, 1),
            "EndDate": OPEN_END,
        }
        for symbol, spec in SYMBOLS.items()
    ]
    companies = [{"SK_CompanyID": spec["company"], "CompanyID": spec["company_id"]} for spec in SYMBOLS.values()]
    financial = [
        {"SK_CompanyID": company, "FI_QTR_START_DATE": date.fromisoformat(day), "FI_BASIC_EPS": Decimal(eps)}
        for company, quarters in QUARTER_EPS.items()
        for day, eps in quarters
    ]
    brokers = [
        {
            "SK_BrokerID": 70,
            "BrokerID": 7,
            "IsCurrent": True,
            "BatchID": 1,
            "EffectiveDate": date(2017, 7, 7),
            "EndDate": OPEN_END,
        }
    ]
    return {
        "StatusType": rows_table(
            "StatusType", [{"ST_ID": "ACTV", "ST_NAME": "Active"}, {"ST_ID": "INAC", "ST_NAME": "Inactive"}]
        ),
        "DimBroker": rows_table("DimBroker", brokers),
        "DimSecurity": rows_table("DimSecurity", securities),
        "DimCompany": rows_table("DimCompany", companies),
        "Financial": rows_table("Financial", financial),
        "DimDate": dim_date_table(),
    }


def customers_after(batch: int) -> pa.Table:
    return rows_table("DimCustomer", CUSTOMERS_AFTER[batch])


def write_staging(
    root: Path,
    management: str = CUSTOMER_MANAGEMENT,
    accounts: dict[int, str] | None = None,
    increments: dict[int, list[tuple]] | None = None,
) -> Path:
    accounts = ACCOUNT_CHANGES if accounts is None else accounts
    increments = MARKET_INCREMENTS if increments is None else increments
    batch = root / "Batch1"
    batch.mkdir(parents=True)
    (batch / "CustomerMgmt.xml").write_text(management, encoding="utf-8")
    (batch / "DailyMarket.txt").write_text(
        "".join("|".join(map(str, row)) + "\n" for row in MARKET_HISTORY), encoding="utf-8"
    )
    (batch / "BatchDate.txt").write_text(f"{BATCH_DATES[1]}\n", encoding="utf-8")
    for number in (2, 3):
        directory = root / f"Batch{number}"
        directory.mkdir()
        (directory / "Account.txt").write_text(accounts[number], encoding="utf-8")
        rows = increments[number]
        (directory / "DailyMarket.txt").write_text(
            "".join(f"I|{index}|" + "|".join(map(str, row)) + "\n" for index, row in enumerate(rows, 1)),
            encoding="utf-8",
        )
        (directory / "BatchDate.txt").write_text(f"{BATCH_DATES[number]}\n", encoding="utf-8")
    return root
