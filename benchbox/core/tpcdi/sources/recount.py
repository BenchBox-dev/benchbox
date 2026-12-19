from __future__ import annotations

import csv
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from benchbox.utils.run_deadline import current_run_deadline

BATCH_IDS = (1, 2, 3)
BATCH_DATE_FILE = "BatchDate.txt"
HISTORICAL_SOURCE = "CustomerMgmt.xml"
INCREMENTAL_SOURCE = "Customer.txt"
HISTORICAL_AUDIT = "CustomerMgmt_audit.csv"
INCREMENTAL_AUDIT = "Customer_audit.csv"
DATA_SET = "DimCustomer"
GENERATED_VALUE_KEY = "digen_value"
TIER_ATTRIBUTE = "C_TIER_INV"
DOB_TOO_OLD_ATTRIBUTE = "C_DOB_TO"
DOB_TOO_YOUNG_ATTRIBUTE = "C_DOB_TY"
ATTRIBUTES = (TIER_ATTRIBUTE, DOB_TOO_OLD_ATTRIBUTE, DOB_TOO_YOUNG_ATTRIBUTE)
VALID_TIERS = frozenset({"1", "2", "3"})
CLAUSES = {
    1: {TIER_ATTRIBUTE: "4.5.4.4", DOB_TOO_OLD_ATTRIBUTE: "4.5.4.5", DOB_TOO_YOUNG_ATTRIBUTE: "4.5.4.5"},
    2: {TIER_ATTRIBUTE: "4.6.4.4", DOB_TOO_OLD_ATTRIBUTE: "4.6.4.5", DOB_TOO_YOUNG_ATTRIBUTE: "4.6.4.5"},
    3: {TIER_ATTRIBUTE: "4.6.4.4", DOB_TOO_OLD_ATTRIBUTE: "4.6.4.5", DOB_TOO_YOUNG_ATTRIBUTE: "4.6.4.5"},
}
INCREMENTAL_STATUS_COLUMN = 4
INCREMENTAL_TIER_COLUMN = 9
INCREMENTAL_DOB_COLUMN = 10
INCREMENTAL_ID_COLUMN = 2
INCREMENTAL_NAME_COLUMNS = (6, 5)
INCREMENTAL_ADDRESS_COLUMNS = (11, 12, 13)
INCREMENTAL_COLUMNS = 14
HISTORICAL_LIFETIME_YEARS = 100
CHECK_EVERY_RECORDS = 4096
_ACTION_TAG = "{http://www.tpc.org/tpc-di}Action"
_NEW = "NEW"
_UPDATE = "UPDCUST"
_MATCH_FIELDS = (
    ("Name", "C_F_NAME"),
    ("Name", "C_L_NAME"),
    ("Address", "C_ADLINE1"),
    ("Address", "C_ADLINE2"),
    ("Address", "C_ZIPCODE"),
)


class RecountError(RuntimeError):
    pass


@dataclass(frozen=True)
class Difference:
    data_set: str
    batch: int
    attribute: str
    generated_value: int
    recount_value: int
    clause: str

    def as_record(self) -> dict[str, Any]:
        return {
            "data_set": self.data_set,
            "batch": self.batch,
            "attribute": self.attribute,
            GENERATED_VALUE_KEY: self.generated_value,
            "recount_value": self.recount_value,
            "clause": self.clause,
        }


@dataclass(frozen=True, slots=True)
class CustomerRecord:
    kind: str
    status: str
    tier_invalid: bool
    too_old: bool
    too_young: bool
    match_key: tuple[str, str, str, str, str] | None
    customer_id: str


def check_deadline() -> None:
    deadline = current_run_deadline()
    if deadline is not None:
        deadline.check()


def batch_dir(staging_dir: Path, batch: int) -> Path:
    path = staging_dir / f"Batch{batch}"
    if not path.is_dir():
        raise RecountError(f"{staging_dir} has no Batch{batch} directory")
    return path


def read_batch_date(staging_dir: Path | str, batch: int) -> date:
    path = batch_dir(Path(staging_dir), batch) / BATCH_DATE_FILE
    try:
        return date.fromisoformat(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as error:
        raise RecountError(f"{path} does not hold a YYYY-MM-DD date: {error}") from None


def normalize_match_text(text: str | None) -> str:
    return (text or "").strip().lower()


def _parse_birth_date(text: str, where: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise RecountError(f"{where} holds {text!r}, which is not a YYYY-MM-DD date of birth") from None


def _is_too_old(born: date, batch_date: date) -> bool:
    return (born.year, born.month, born.day) < (
        batch_date.year - HISTORICAL_LIFETIME_YEARS,
        batch_date.month,
        batch_date.day,
    )


def _is_too_young(born: date, batch_date: date) -> bool:
    return born > batch_date


def _historical_tier_is_invalid(action_type: str, tier: str | None) -> bool:
    if action_type == _NEW:
        return tier not in VALID_TIERS
    return action_type == _UPDATE and bool(tier) and tier not in VALID_TIERS


def historical_customers(path: Path) -> Iterator[tuple[str, ElementTree.Element | None]]:
    seen = 0
    root = None
    try:
        for event, element in ElementTree.iterparse(path, events=("start", "end")):
            if root is None:
                root = element
            if event != "end" or element.tag != _ACTION_TAG:
                continue
            yield element.get("ActionType", ""), element.find("Customer")
            root.clear()
            seen += 1
            if seen % CHECK_EVERY_RECORDS == 0:
                check_deadline()
    except ElementTree.ParseError as error:
        raise RecountError(f"{path} is not well-formed XML: {error}") from None


def _historical_match_key(
    states: dict[str, list[str]], action_type: str, customer: ElementTree.Element | None
) -> tuple[str, str, str, str, str] | None:
    if customer is None or action_type not in (_NEW, _UPDATE):
        return None
    customer_id = customer.get("C_ID", "")
    if action_type == _NEW:
        state = states[customer_id] = [""] * len(_MATCH_FIELDS)
    else:
        state = states.get(customer_id)
        if state is None:
            return None
    for index, (group, tag) in enumerate(_MATCH_FIELDS):
        node = customer.find(f"{group}/{tag}")
        if node is not None:
            state[index] = normalize_match_text(node.text)
    first, last, line1, line2, zip_code = state
    return first, last, line1, line2, zip_code


def _historical_records(path: Path, batch_date: date) -> Iterator[CustomerRecord]:
    states: dict[str, list[str]] = {}
    for action_type, customer in historical_customers(path):
        attributes = customer.attrib if customer is not None else {}
        too_old = too_young = False
        birth = attributes.get("C_DOB")
        if birth and action_type in (_NEW, _UPDATE):
            born = _parse_birth_date(birth, f"{path} customer {attributes.get('C_ID')}")
            too_old = _is_too_old(born, batch_date)
            too_young = _is_too_young(born, batch_date)
        yield CustomerRecord(
            action_type,
            "",
            _historical_tier_is_invalid(action_type, attributes.get("C_TIER")),
            too_old,
            too_young,
            _historical_match_key(states, action_type, customer),
            attributes.get("C_ID", ""),
        )


def _incremental_records(path: Path, batch_date: date) -> Iterator[CustomerRecord]:
    first_column, last_column = INCREMENTAL_NAME_COLUMNS
    line1, line2, zip_code = INCREMENTAL_ADDRESS_COLUMNS
    with path.open("r", encoding="utf-8", newline="") as handle:
        for number, line in enumerate(handle, start=1):
            fields = line.rstrip("\r\n").split("|")
            if len(fields) < INCREMENTAL_COLUMNS:
                raise RecountError(
                    f"{path} line {number} has {len(fields)} fields, expected at least {INCREMENTAL_COLUMNS}"
                )
            too_old = too_young = False
            birth = fields[INCREMENTAL_DOB_COLUMN]
            if birth:
                born = _parse_birth_date(birth, f"{path} line {number}")
                too_old = _is_too_old(born, batch_date)
                too_young = _is_too_young(born, batch_date)
            yield CustomerRecord(
                fields[0],
                fields[INCREMENTAL_STATUS_COLUMN],
                fields[INCREMENTAL_TIER_COLUMN] not in VALID_TIERS,
                too_old,
                too_young,
                (
                    normalize_match_text(fields[first_column]),
                    normalize_match_text(fields[last_column]),
                    normalize_match_text(fields[line1]),
                    normalize_match_text(fields[line2]),
                    normalize_match_text(fields[zip_code]),
                ),
                fields[INCREMENTAL_ID_COLUMN],
            )
            if number % CHECK_EVERY_RECORDS == 0:
                check_deadline()


def customer_records(staging_dir: Path | str, batch: int) -> Iterator[CustomerRecord]:
    root = Path(staging_dir)
    directory = batch_dir(root, batch)
    batch_date = read_batch_date(root, batch)
    if batch == 1:
        yield from _historical_records(directory / HISTORICAL_SOURCE, batch_date)
    else:
        yield from _incremental_records(directory / INCREMENTAL_SOURCE, batch_date)


def count_customer_attributes(staging_dir: Path | str, batch: int) -> dict[str, int]:
    counts = dict.fromkeys(ATTRIBUTES, 0)
    for record in customer_records(staging_dir, batch):
        counts[TIER_ATTRIBUTE] += record.tier_invalid
        counts[DOB_TOO_OLD_ATTRIBUTE] += record.too_old
        counts[DOB_TOO_YOUNG_ATTRIBUTE] += record.too_young
    return counts


def read_audit_values(staging_dir: Path | str, batch: int) -> dict[tuple[str, str], int]:
    directory = batch_dir(Path(staging_dir), batch)
    path = directory / (HISTORICAL_AUDIT if batch == 1 else INCREMENTAL_AUDIT)
    if not path.is_file():
        raise RecountError(f"{path} does not exist")
    values: dict[tuple[str, str], int] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = csv.reader(handle)
        next(rows, None)
        for row in rows:
            if not row:
                continue
            if len(row) < 5:
                raise RecountError(f"{path} holds a row with {len(row)} fields: {row}")
            data_set, attribute, value = row[0].strip(), row[3].strip(), row[4].strip()
            try:
                values[(data_set, attribute)] = int(value)
            except ValueError:
                raise RecountError(f"{path} holds a non-integer Value {value!r} for {data_set}/{attribute}") from None
    return values


def recount_answer_key(staging_dir: Path | str) -> list[Difference]:
    root = Path(staging_dir)
    differences: list[Difference] = []
    for batch in BATCH_IDS:
        audit = read_audit_values(root, batch)
        counts = count_customer_attributes(root, batch)
        for attribute in ATTRIBUTES:
            key = (DATA_SET, attribute)
            if key not in audit:
                raise RecountError(f"Batch{batch} audit file has no {DATA_SET}/{attribute} row")
            if counts[attribute] != audit[key]:
                differences.append(
                    Difference(
                        data_set=DATA_SET,
                        batch=batch,
                        attribute=attribute,
                        generated_value=audit[key],
                        recount_value=counts[attribute],
                        clause=CLAUSES[batch][attribute],
                    )
                )
    return differences
