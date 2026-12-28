from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from benchbox.core.tpcdi.sources import answer_key, answer_key_compare, recount
from benchbox.utils.run_deadline import RunTimeoutError, own_run_deadline

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "tpcdi" / "compare_answer_key.py"
ACTIONS_OPEN = '<?xml version="1.0" encoding="UTF-8"?>\n<TPCDI:Actions xmlns:TPCDI="http://www.tpc.org/tpc-di">\n'
ACTIONS_CLOSE = "</TPCDI:Actions>\n"
BATCH_DATES = {1: "2017-07-07", 2: "2017-07-08", 3: "2017-07-09"}
REFERENCE_NAMES = ("Industry.txt", "StatusType.txt", "TaxRate.txt", "Time.txt", "TradeType.txt")
CRLF = "\r\n"


def action(
    kind: str,
    customer: int,
    tier: str | None = None,
    dob: str | None = None,
    name: tuple[str, str] | None = None,
    address: tuple[str, str, str] | None = None,
) -> str:
    attributes = f'C_ID="{customer}"'
    if tier is not None:
        attributes += f' C_TIER="{tier}"'
    if dob is not None:
        attributes += f' C_DOB="{dob}"'
    body = ""
    if name is not None:
        body += f"<Name><C_L_NAME>{name[1]}</C_L_NAME><C_F_NAME>{name[0]}</C_F_NAME></Name>"
    if address is not None:
        line1, line2, zip_code = address
        body += (
            f"<Address><C_ADLINE1>{line1}</C_ADLINE1><C_ADLINE2>{line2}</C_ADLINE2>"
            f"<C_ZIPCODE>{zip_code}</C_ZIPCODE></Address>"
        )
    return (
        f'<TPCDI:Action ActionType="{kind}" ActionTS="2007-07-07T16:07:49">'
        f"<Customer {attributes}>{body}</Customer></TPCDI:Action>"
    )


def customer_row(
    flag: str,
    customer: int,
    status: str,
    tier: str,
    dob: str,
    name: tuple[str, str],
    address: tuple[str, str, str],
) -> str:
    fields = [flag, str(1000 + customer), str(customer), "123-45-6789", status, name[1], name[0], "", "F", tier, dob]
    fields += [address[0], address[1], address[2], "City"]
    return "|".join(fields) + "\n"


def trade_line(trade: int, status: str, kind: str, quantity: int, price: str, charge: str, commission: str) -> str:
    fields = [str(trade), "2012-07-07 00:02:34", status, kind, "0", "SYM", str(quantity), "9.5", "0", "exec"]
    return "|".join([*fields, price, charge, commission, "1" if price else ""]) + "\n"


def incremental_trade(
    flag: str, trade: int, status: str, kind: str, quantity: int, price: str, charge: str, commission: str
) -> str:
    fields = [flag, str(5000 + trade), str(trade), "2017-07-08 00:57:49", status, kind, "0", "SYM", str(quantity)]
    return "|".join([*fields, "4.06", "428", "990", price, charge, commission, "1" if price else ""]) + "\n"


def prospect_row(agency: str, first: str, last: str, line1: str, line2: str, zip_code: str) -> str:
    fields = [agency, last, first, "", "F", line1, line2, zip_code, "City", "ST", "USA", "1-555-0100"]
    return ",".join(fields + ["1", "", "2", "S", "3", "4", "O", "Employer", "", "5"]) + "\n"


def finwire_line(kind: str) -> str:
    return "19670101-154842" + kind + "x" * 40 + CRLF


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def lines(count: int, template: str) -> str:
    return "".join(template.format(i=i) for i in range(count))


ANN = ("Ann", "Lee")
BOB = ("Bob", "Roe")
CAL = ("Cal", "Poe")
ANN_HOME = ("1 Main", "", "11111")
ANN_MOVED = ("2 Side", "", "11111")
BOB_HOME = ("3 Oak", "Apt 2", "22222")
CAL_HOME = ("4 Elm", "", "33333")


def build_staging(root: Path) -> Path:
    for batch, text in BATCH_DATES.items():
        write(root / f"Batch{batch}" / "BatchDate.txt", text + CRLF)
    one = root / "Batch1"
    write(one / "Date.txt", "19500101|1950-01-01|x\n19500102|1950-01-02|x\n20201231|2020-12-31|x\n")
    for name in REFERENCE_NAMES:
        write(one / name, "a|b\n")
    historical = [
        action("NEW", 0, "1", "1980-01-01", ANN, ANN_HOME),
        action("NEW", 1, "5", "1990-01-01", BOB, BOB_HOME),
        action("UPDCUST", 0, None, None, None, ANN_MOVED),
        action("INACT", 1),
        action("ADDACCT", 0),
        action("ADDACCT", 1),
        action("CLOSEACCT", 0),
        action("UPDACCT", 1),
    ]
    write(one / "CustomerMgmt.xml", ACTIONS_OPEN + "\n".join(historical) + "\n" + ACTIONS_CLOSE)
    write(
        one / "Trade.txt",
        trade_line(0, "CMPT", "TLB", 10, "10.0", "1.0", "2000.0")
        + trade_line(1, "CMPT", "TLS", 10, "10.0", "500.0", "1.0")
        + trade_line(2, "CNCL", "TMB", 5, "", "", "")
        + trade_line(3, "CMPT", "TMS", 5, "3.0", "1.0", "1.0"),
    )
    write(
        one / "TradeHistory.txt",
        "0|2012-07-07 00:01:13|PNDG\n0|2012-07-07 00:02:34|CMPT\n1|2012-07-07 00:09:48|SBMT\n"
        "2|2012-07-07 00:10:00|CNCL\n3|2012-07-07 00:11:00|CMPT\n",
    )
    write(one / "CashTransaction.txt", lines(3, "{i}|2012-07-11 08:10:42|-37.14|name\n"))
    write(one / "HoldingHistory.txt", lines(2, "{i}|{i}|0|10\n"))
    write(one / "DailyMarket.txt", lines(4, "2015-07-06|SYM{i}|242.93|284.42|185.08|111904727\n"))
    write(
        one / "WatchHistory.txt",
        "17|SYM|2012-07-07 00:03:44|ACTV\n18|SYM|2012-07-07 00:04:23|CNCL\n19|SYM|2012-07-07 00:09:08|ACTV\n",
    )
    write(
        one / "HR.csv",
        "0,211,Ozkan,Douglas,,314,JOB,OFFICE1,(726) 088-3331\n"
        "1,413,Suer,Candice,,314,JOB,OFFICE2,(344) 999-2652\n"
        "2,246,Some,Jami,P,647,JOB,,(984) 538-5366\n",
    )
    prospects = [
        prospect_row("AG1", "ANN", "lee", " 1 MAIN", "", "11111"),
        prospect_row("AG2", "ann", "Lee", "2 side", "", "11111"),
        prospect_row("AG3", "Cal", "Poe", "4 Elm", "", "33333"),
    ]
    write(one / "Prospect.csv", "".join(prospects))
    write(one / "FINWIRE1967Q1", finwire_line("CMP") + finwire_line("CMP") + finwire_line("SEC"))
    write(one / "FINWIRE1967Q2", finwire_line("FIN") * 3)
    second = root / "Batch2"
    write(
        second / "Customer.txt",
        customer_row("I", 5, "ACTV", "2", "1990-01-01", BOB, BOB_HOME)
        + customer_row("U", 5, "INAC", "1", "1990-01-01", BOB, BOB_HOME)
        + customer_row("U", 0, "ACTV", "", "1900-01-01", ANN, ANN_MOVED),
    )
    write(
        second / "Account.txt",
        "I|1|10|20|5||1|ACTV\nU|2|10|20|5||1|INAC\nU|3|11|20|5||1|ACTV\nU|4|12|20|5||1|ACTV\n",
    )
    write(
        second / "Trade.txt",
        incremental_trade("I", 100, "SBMT", "TLS", 5, "", "", "")
        + incremental_trade("U", 100, "CMPT", "TLS", 5, "4.01", "7.85", "99.0")
        + incremental_trade("I", 101, "CNCL", "TLB", 5, "", "", ""),
    )
    write(second / "CashTransaction.txt", lines(2, "I|{i}|1324|2017-07-08 11:34:20|8913.39|name\n"))
    write(second / "HoldingHistory.txt", lines(5, "I|{i}|1|2|3|4\n"))
    write(second / "DailyMarket.txt", lines(6, "I|{i}|2017-07-07|SYM|1|2|3|4\n"))
    write(
        second / "WatchHistory.txt",
        "I|9|1915|SYM|2017-07-08 00:00:19|ACTV\nI|10|1916|SYM|2017-07-08 00:00:20|CNCL\n",
    )
    write(second / "Prospect.csv", "".join([*prospects, prospect_row("AG4", "Bob", "Roe", "3 Oak", "apt 2", "22222")]))
    third = root / "Batch3"
    write(third / "Customer.txt", customer_row("U", 7, "ACTV", "2", "2017-07-10", CAL, CAL_HOME))
    write(third / "Account.txt", "I|1|10|20|5||1|ACTV\n")
    write(third / "Trade.txt", incremental_trade("I", 200, "SBMT", "TMB", 1, "", "", ""))
    write(third / "CashTransaction.txt", "I|0|1324|2017-07-09 11:34:20|8913.39|name")
    write(third / "HoldingHistory.txt", "")
    write(third / "DailyMarket.txt", "I|0|2017-07-08|SYM|1|2|3|4\n")
    write(third / "WatchHistory.txt", "I|9|1915|SYM|2017-07-09 00:00:19|ACTV\n")
    write(third / "Prospect.csv", "".join([*prospects, prospect_row("AG4", "Bob", "Roe", "3 Oak", "apt 2", "22222")]))
    return root


def build(root: Path, scale_factor: float = 3) -> answer_key.AnswerKey:
    return answer_key.build_answer_key(build_staging(root), scale_factor)


def values(key: answer_key.AnswerKey, name: str) -> dict[tuple[str, str], str]:
    return {(row.data_set, row.attribute): row.value or row.dvalue for row in key[name]}


def test_every_audit_file_the_generator_writes_is_built_under_its_own_name(tmp_path: Path) -> None:
    key = build(tmp_path)
    first = {f"Batch1/{name}_audit.csv" for name in ("CashTransaction", "CustomerMgmt", "DailyMarket", "Date", "HR")}
    first |= {f"Batch1/{name}_audit.csv" for name in ("HoldingHistory", "Industry", "Prospect", "StatusType")}
    first |= {f"Batch1/{name}_audit.csv" for name in ("TaxRate", "Time", "TradeHistory", "TradeType", "Trade")}
    first |= {"Batch1/WatchHistory_audit.csv", "Batch1/FINWIRE1967Q1_audit.csv", "Batch1/FINWIRE1967Q2_audit.csv"}
    later = {
        f"Batch{batch}/{name}_audit.csv"
        for batch in (2, 3)
        for name in (
            "Account",
            "CashTransaction",
            "Customer",
            "DailyMarket",
            "HoldingHistory",
            "Prospect",
            "Trade",
            "WatchHistory",
        )
    }
    top = {"Batch1_audit.csv", "Batch2_audit.csv", "Batch3_audit.csv", "Generator_audit.csv"}
    assert set(key) == first | later | top


def test_reference_tables_have_a_header_and_no_rows(tmp_path: Path) -> None:
    key = build(tmp_path)
    for name in ("Date", "Industry", "StatusType", "TaxRate", "Time", "TradeType"):
        assert key[f"Batch1/{name}_audit.csv"] == ()
    out = tmp_path / "out"
    answer_key.write_answer_key(key, out)
    assert (out / "Batch1" / "Date_audit.csv").read_bytes() == (answer_key.AUDIT_HEADER + CRLF).encode()


def test_batch_rows_name_the_first_and_last_day_of_each_batch(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert [row.line() for row in key["Batch1_audit.csv"]] == [
        "Batch,1,1950-01-01,FirstDay,,",
        "Batch,1,2017-07-07,LastDay,,",
    ]
    assert [row.line() for row in key["Batch3_audit.csv"]] == [
        "Batch,3,2017-07-09,FirstDay,,",
        "Batch,3,2017-07-09,LastDay,,",
    ]


def test_historical_customer_and_account_actions_are_counted_by_type(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert [row.line() for row in key["Batch1/CustomerMgmt_audit.csv"]] == [
        "DimAccount,1,,CA_ADDACCT,2,",
        "DimAccount,1,,CA_CLOSEACCT,1,",
        "DimAccount,1,,CA_UPDACCT,1,",
        "DimAccount,1,,CA_ID_HIST,-1,",
        "DimCustomer,1,,C_NEW,2,",
        "DimCustomer,1,,C_UPDCUST,1,",
        "DimCustomer,1,,C_ID_HIST,0,",
        "DimCustomer,1,,C_INACT,1,",
        "DimCustomer,1,,C_DOB_TO,0,",
        "DimCustomer,1,,C_DOB_TY,0,",
        "DimCustomer,1,,C_TIER_INV,1,",
    ]


def test_incremental_customer_rows_split_updates_from_inactivations(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert values(key, "Batch2/Customer_audit.csv") == {
        ("DimCustomer", "C_NEW"): "1",
        ("DimCustomer", "C_UPDCUST"): "1",
        ("DimCustomer", "C_ID_HIST"): "0",
        ("DimCustomer", "C_INACT"): "1",
        ("DimCustomer", "C_DOB_TO"): "1",
        ("DimCustomer", "C_DOB_TY"): "0",
        ("DimCustomer", "C_TIER_INV"): "1",
    }
    assert values(key, "Batch3/Customer_audit.csv")[("DimCustomer", "C_DOB_TY")] == "1"


def test_customer_counters_equal_the_recount_the_owner_approved(tmp_path: Path) -> None:
    key = build(tmp_path)
    for batch in recount.BATCH_IDS:
        name = f"Batch{batch}/{'CustomerMgmt' if batch == 1 else 'Customer'}_audit.csv"
        built = values(key, name)
        for attribute, count in recount.count_customer_attributes(tmp_path, batch).items():
            assert built[("DimCustomer", attribute)] == str(count)


def test_incremental_account_rows_follow_the_flag_and_status(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert values(key, "Batch2/Account_audit.csv") == {
        ("DimAccount", "CA_ADDACCT"): "1",
        ("DimAccount", "CA_CLOSEACCT"): "1",
        ("DimAccount", "CA_UPDACCT"): "2",
        ("DimAccount", "CA_ID_HIST"): "-1",
    }


def test_historical_trade_counts_cancellations_and_oversized_fees(tmp_path: Path) -> None:
    assert values(build(tmp_path), "Batch1/Trade_audit.csv") == {
        ("DimTrade", "T_Records"): "4",
        ("DimTrade", "T_NEW"): "4",
        ("DimTrade", "T_CanceledTrades"): "1",
        ("DimTrade", "T_InvalidCommision"): "1",
        ("DimTrade", "T_InvalidCharge"): "1",
    }


def test_incremental_trade_counts_only_inserts_as_new(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert values(key, "Batch2/Trade_audit.csv") == {
        ("DimTrade", "T_Records"): "3",
        ("DimTrade", "T_NEW"): "2",
        ("DimTrade", "T_CanceledTrades"): "1",
        ("DimTrade", "T_InvalidCommision"): "1",
        ("DimTrade", "T_InvalidCharge"): "0",
    }
    assert values(key, "Batch3/Trade_audit.csv")[("DimTrade", "T_NEW")] == "1"


def test_trade_history_takes_each_rows_trade_type_from_the_trade_file(tmp_path: Path) -> None:
    assert values(build(tmp_path), "Batch1/TradeHistory_audit.csv") == {
        ("DimTradeHistory", "TH_Records"): "5",
        ("DimTradeHistory", "TH_TLBTrades"): "2",
        ("DimTradeHistory", "TH_TLSTrades"): "1",
        ("DimTradeHistory", "TH_TMBTrades"): "1",
        ("DimTradeHistory", "TH_TMSTrades"): "1",
        ("DimTradeHistory", "TH_CanceledLTrades"): "1",
    }


def test_trade_history_naming_an_unknown_trade_is_refused(tmp_path: Path) -> None:
    staging = build_staging(tmp_path)
    write(staging / "Batch1" / "TradeHistory.txt", "99|2012-07-07 00:01:13|PNDG\n")
    with pytest.raises(recount.RecountError, match="trade 99"):
        answer_key.build_answer_key(staging, 3)


def test_numbered_historical_text_preserves_the_answer_key(tmp_path: Path) -> None:
    staging = build_staging(tmp_path)
    expected = answer_key.build_answer_key(staging, 3)
    batch = staging / "Batch1"
    for name in ("Trade", "TradeHistory", "CashTransaction", "HoldingHistory", "WatchHistory", "DailyMarket"):
        plain = batch / f"{name}.txt"
        first, *rest = plain.read_bytes().splitlines(keepends=True)
        plain.unlink()
        (batch / f"{name}_00.txt").write_bytes(first)
        (batch / f"{name}_01.txt").write_bytes(b"".join(rest))
        (batch / f"{name}_old.txt").write_bytes(b"not part of the source\n")

    assert answer_key.build_answer_key(staging, 3) == expected


def test_cash_holding_and_market_rows_count_records_including_an_unterminated_last_line(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert values(key, "Batch1/CashTransaction_audit.csv") == {
        ("DimTradeHistory", "CT_Records"): "3",
        ("DimTradeHistory", "CT_Trades"): "3",
        ("DimTradeHistory", "CT_AccountsCreations"): "0",
        ("DimTradeHistory", "CT_UpdatedAccounts"): "0",
    }
    assert values(key, "Batch3/CashTransaction_audit.csv")[("DimTradeHistory", "CT_Records")] == "1"
    assert values(key, "Batch1/HoldingHistory_audit.csv") == {("FactHoldings", "HH_RECORDS"): "2"}
    assert values(key, "Batch2/HoldingHistory_audit.csv") == {("FactHoldings", "HH_RECORDS"): "5"}
    assert values(key, "Batch3/HoldingHistory_audit.csv") == {("FactHoldings", "HH_RECORDS"): "0"}
    assert values(key, "Batch1/DailyMarket_audit.csv") == {("FactMarketHistory", "DM_RECORDS"): "4"}
    assert values(key, "Batch2/DailyMarket_audit.csv") == {("FactMarketHistory", "DM_RECORDS"): "6"}


def test_watch_rows_count_records_and_active_actions_in_both_layouts(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert values(key, "Batch1/WatchHistory_audit.csv") == {
        ("FactWatches", "WH_ACTIVE"): "2",
        ("FactWatches", "WH_RECORDS"): "3",
    }
    assert values(key, "Batch2/WatchHistory_audit.csv") == {
        ("FactWatches", "WH_ACTIVE"): "1",
        ("FactWatches", "WH_RECORDS"): "2",
    }


def test_brokers_are_the_hr_rows_with_the_broker_job_code(tmp_path: Path) -> None:
    assert values(build(tmp_path), "Batch1/HR_audit.csv") == {("DimBroker", "HR_BROKERS"): "2"}


def test_prospect_matches_accumulate_over_every_customer_version_seen_so_far(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert values(key, "Batch1/Prospect_audit.csv") == {
        ("Prospect", "P_C_MATCHING"): "2",
        ("Prospect", "P_RECORDS"): "3",
        ("Prospect", "P_NEW"): "3",
    }
    assert values(key, "Batch2/Prospect_audit.csv") == {
        ("Prospect", "P_C_MATCHING"): "3",
        ("Prospect", "P_RECORDS"): "4",
        ("Prospect", "P_NEW"): "1",
    }
    assert values(key, "Batch3/Prospect_audit.csv") == {
        ("Prospect", "P_C_MATCHING"): "4",
        ("Prospect", "P_RECORDS"): "4",
        ("Prospect", "P_NEW"): "0",
    }


def test_finwire_files_count_each_record_type_and_mark_duplicates_not_applicable(tmp_path: Path) -> None:
    key = build(tmp_path)
    assert [row.line() for row in key["Batch1/FINWIRE1967Q1_audit.csv"]] == [
        "DimSecurity,1,,FW_SEC,1,",
        "DimSecurity,1,,FW_SEC_DUP,-1,",
        "DimCompany,1,,FW_CMP,2,",
        "DimCompany,1,,FW_CMP_DUP,-1,",
        "Financial,1,,FW_FIN,0,",
        "Financial,1,,FW_FIN_DUP,-1,",
    ]
    assert values(key, "Batch1/FINWIRE1967Q2_audit.csv")[("Financial", "FW_FIN")] == "3"


@pytest.mark.parametrize(
    ("scale_factor", "expected"),
    [
        (
            3,
            {
                "SF": "3000.0",
                "CMFinalRowCount": "15000",
                "CMminHistoricalSize": "9",
                "CMRowsPerUpdate": "35",
                "CMUpdateLastID": "428",
                "CMHistoricalSize": "20",
                "FWCMPsPerQuarter": "7",
                "FWSECsPerQuarter": "11",
                "TSTradesPerDay": "214",
            },
        ),
        (
            5,
            {
                "SF": "5000.0",
                "CMFinalRowCount": "25000",
                "CMminHistoricalSize": "15",
                "CMRowsPerUpdate": "58",
                "CMUpdateLastID": "430",
                "CMHistoricalSize": "60",
                "FWCMPsPerQuarter": "12",
                "FWSECsPerQuarter": "19",
                "TSTradesPerDay": "356",
            },
        ),
    ],
)
def test_generator_rows_scale_with_the_scale_factor_as_the_generator_computes_them(
    tmp_path: Path, scale_factor: int, expected: dict[str, str]
) -> None:
    rows = {row.attribute: row for row in build(tmp_path, scale_factor)["Generator_audit.csv"]}
    assert {name: rows[name].dvalue for name in expected} == expected


def test_generator_rows_derive_dates_and_fixed_quantities_from_the_batch_dates(tmp_path: Path) -> None:
    rows = build(tmp_path)["Generator_audit.csv"]
    by_name = {row.attribute: row for row in rows}
    assert len(rows) == 90
    assert [row.attribute for row in rows[:2]] == ["SF", "AuditingAndReportingSystemActive"]
    assert rows[-1].line() == "Generator,1,,WHActivePct,,0.8"
    dates = {name: by_name[name].date for name in by_name if by_name[name].date}
    assert dates == {
        "FIRST_BATCH_DATE_START": "2017-07-07",
        "DateBeginDate": "1950-01-01",
        "DateEndDate": "2021-01-01",
        "CMBeginDate": "2007-07-07",
        "CMEndDate": "2017-07-08",
        "FWBeginDate": "1967-07-07",
        "FWEndDate": "2017-07-07",
        "THistBeginDate": "2012-07-06",
        "THistEndDate": "2017-07-07",
        "DMBeginDate": "2012-07-07",
        "DMEndDate": "2017-07-07",
        "WHBeginDate": "2012-07-07",
        "WHEndDate": "2017-07-07",
    }
    assert by_name["FWQuarters"].dvalue == "202"
    assert by_name["TSUpdateCount"].dvalue == "1828.0"
    assert by_name["NUMBER_OF_INCREMENTAL_BATCHES"].dvalue == "2.0"


def test_a_scale_factor_that_is_not_positive_is_refused(tmp_path: Path) -> None:
    staging = build_staging(tmp_path)
    with pytest.raises(recount.RecountError, match="positive"):
        answer_key.build_answer_key(staging, 0)


def test_a_missing_source_file_is_refused_by_name(tmp_path: Path) -> None:
    staging = build_staging(tmp_path)
    (staging / "Batch2" / "WatchHistory.txt").unlink()
    with pytest.raises(recount.RecountError, match="WatchHistory.txt does not exist"):
        answer_key.build_answer_key(staging, 3)


def test_a_short_trade_row_is_refused(tmp_path: Path) -> None:
    staging = build_staging(tmp_path)
    write(staging / "Batch1" / "Trade.txt", "0|2012|CMPT\n")
    with pytest.raises(recount.RecountError, match="line 1 has 3 fields"):
        answer_key.build_answer_key(staging, 3)


def test_building_checks_the_run_deadline_while_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging = build_staging(tmp_path)
    monkeypatch.setattr(recount, "CHECK_EVERY_RECORDS", 1)
    with own_run_deadline(1) as deadline:
        deadline._started -= 10
        with pytest.raises(RunTimeoutError):
            answer_key.build_answer_key(staging, 3)


def test_the_written_key_is_loadable_generator_layout(tmp_path: Path) -> None:
    key = build(tmp_path)
    out = tmp_path / "out"
    paths = answer_key.write_answer_key(key, out)
    assert {path.relative_to(out).as_posix() for path in paths} == set(key)
    text = (out / "Batch2" / "Trade_audit.csv").read_bytes().decode()
    assert text == (
        "DataSet, BatchID ,Date , Attribute , Value, DValue\r\n"
        "DimTrade,2,,T_Records,3,\r\n"
        "DimTrade,2,,T_NEW,2,\r\n"
        "DimTrade,2,,T_CanceledTrades,1,\r\n"
        "DimTrade,2,,T_InvalidCommision,1,\r\n"
        "DimTrade,2,,T_InvalidCharge,0,\r\n"
    )
    assert answer_key_compare.read_generated_audit(out / "Batch2" / "Trade_audit.csv") == list(
        key["Batch2/Trade_audit.csv"]
    )


def stage_generated_files(root: Path) -> answer_key.AnswerKey:
    key = build(root)
    answer_key.write_answer_key(key, root)
    return key


def test_identical_generated_files_compare_clean_and_byte_for_byte(tmp_path: Path) -> None:
    key = stage_generated_files(tmp_path)
    comparison = answer_key_compare.compare_answer_key(tmp_path, key)
    assert comparison.mismatches == ()
    assert comparison.files_compared == len(key)
    assert comparison.byte_identical_files == len(key)
    assert comparison.rows_compared == sum(len(rows) for rows in key.values())


def test_a_differing_generated_value_is_reported_with_file_dataset_batch_and_attribute(tmp_path: Path) -> None:
    key = stage_generated_files(tmp_path)
    path = tmp_path / "Batch2" / "Trade_audit.csv"
    write(path, path.read_text(encoding="utf-8").replace("T_Records,3,", "T_Records,4,"))
    (mismatch,) = answer_key_compare.compare_answer_key(tmp_path, key).mismatches
    assert (mismatch.file, mismatch.data_set, mismatch.batch, mismatch.attribute) == (
        "Batch2/Trade_audit.csv",
        "DimTrade",
        2,
        "T_Records",
    )
    assert (mismatch.generated_value, mismatch.built_value, mismatch.approved) == ("4", "3", False)


def test_a_generator_value_difference_shows_the_dvalue(tmp_path: Path) -> None:
    key = stage_generated_files(tmp_path)
    path = tmp_path / "Generator_audit.csv"
    write(path, path.read_text(encoding="utf-8").replace("SF,,3000.0", "SF,,5000.0"))
    (mismatch,) = answer_key_compare.compare_answer_key(tmp_path, key).mismatches
    assert (mismatch.attribute, mismatch.generated_value, mismatch.built_value) == ("SF", "5000.0", "3000.0")


def test_missing_and_extra_generated_rows_and_files_are_mismatches(tmp_path: Path) -> None:
    key = stage_generated_files(tmp_path)
    (tmp_path / "Batch2" / "Account_audit.csv").unlink()
    path = tmp_path / "Batch3" / "Trade_audit.csv"
    write(path, path.read_text(encoding="utf-8") + "DimTrade,3,,T_Extra,9,\r\n")
    mismatches = answer_key_compare.compare_answer_key(tmp_path, key).mismatches
    assert {(m.file, m.attribute, m.generated_value, m.built_value) for m in mismatches} == {
        ("Batch2/Account_audit.csv", "CA_ADDACCT", "<absent>", "1"),
        ("Batch2/Account_audit.csv", "CA_CLOSEACCT", "<absent>", "1"),
        ("Batch2/Account_audit.csv", "CA_UPDACCT", "<absent>", "2"),
        ("Batch2/Account_audit.csv", "CA_ID_HIST", "<absent>", "-1"),
        ("Batch3/Trade_audit.csv", "T_Extra", "9", "<absent>"),
    }


def test_only_the_owner_approved_customer_corrections_are_classified_as_approved(tmp_path: Path) -> None:
    key = stage_generated_files(tmp_path)
    second = tmp_path / "Batch2" / "Customer_audit.csv"
    write(
        second,
        second.read_text(encoding="utf-8")
        .replace("C_TIER_INV,1,", "C_TIER_INV,0,")
        .replace("C_DOB_TO,1,", "C_DOB_TO,0,"),
    )
    first = tmp_path / "Batch1" / "CustomerMgmt_audit.csv"
    write(first, first.read_text(encoding="utf-8").replace("C_DOB_TO,0,", "C_DOB_TO,7,"))
    third = tmp_path / "Batch3" / "Customer_audit.csv"
    write(third, third.read_text(encoding="utf-8").replace("C_NEW,0,", "C_NEW,9,"))
    comparison = answer_key_compare.compare_answer_key(tmp_path, key)
    approved = {(m.file, m.attribute, m.generated_value, m.built_value) for m in comparison.approved}
    unexpected = {(m.file, m.attribute, m.generated_value, m.built_value) for m in comparison.unexpected}
    assert approved == {
        ("Batch2/Customer_audit.csv", "C_TIER_INV", "0", "1"),
        ("Batch2/Customer_audit.csv", "C_DOB_TO", "0", "1"),
    }
    assert unexpected == {
        ("Batch1/CustomerMgmt_audit.csv", "C_DOB_TO", "7", "0"),
        ("Batch3/Customer_audit.csv", "C_NEW", "9", "0"),
    }


def load_script():
    spec = importlib.util.spec_from_file_location("compare_answer_key_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_reads_the_scale_factor_from_the_manifest_and_exits_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stage_generated_files(tmp_path)
    write(tmp_path / "_datagen_manifest.json", json.dumps({"scale_factor": 3.0}))
    assert load_script().main([str(tmp_path)]) == 0
    assert "mismatches=0 approved_corrections=0 unexpected=0" in capsys.readouterr().out


def test_script_exits_nonzero_and_prints_the_row_for_an_unexpected_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stage_generated_files(tmp_path)
    path = tmp_path / "Batch1" / "HR_audit.csv"
    write(path, path.read_text(encoding="utf-8").replace("HR_BROKERS,2,", "HR_BROKERS,3,"))
    report = tmp_path / "report.json"
    assert load_script().main([str(tmp_path), "--scale-factor", "3", "--json", str(report)]) == 1
    assert (
        "MISMATCH\tBatch1/HR_audit.csv\tDimBroker\tbatch=1\tHR_BROKERS\tgenerated=3\tbuilt=2" in capsys.readouterr().out
    )
    assert json.loads(report.read_text(encoding="utf-8"))["mismatches"][0]["attribute"] == "HR_BROKERS"


def test_script_without_a_manifest_or_scale_factor_refuses(tmp_path: Path) -> None:
    stage_generated_files(tmp_path)
    with pytest.raises(SystemExit, match="pass --scale-factor"):
        load_script().main([str(tmp_path)])
