from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchbox.core.tpcdi.sources import recount
from benchbox.core.tpcdi.sources.answer_key import AUDIT_SUFFIX, AnswerKey, AuditRow, render_audit_file
from benchbox.core.tpcdi.sources.recount import RecountError

ABSENT = "<absent>"
APPROVED_CORRECTIONS = frozenset(
    {(recount.DATA_SET, batch, recount.TIER_ATTRIBUTE) for batch in recount.BATCH_IDS}
    | {
        (recount.DATA_SET, batch, attribute)
        for batch in (2, 3)
        for attribute in (recount.DOB_TOO_OLD_ATTRIBUTE, recount.DOB_TOO_YOUNG_ATTRIBUTE)
    }
)
FILE_COLUMNS = 5


@dataclass(frozen=True)
class Mismatch:
    file: str
    data_set: str
    batch: int
    attribute: str
    generated_value: str
    built_value: str
    approved: bool

    def as_record(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "data_set": self.data_set,
            "batch": self.batch,
            "attribute": self.attribute,
            recount.GENERATED_VALUE_KEY: self.generated_value,
            "built_value": self.built_value,
            "approved_correction": self.approved,
        }


@dataclass(frozen=True)
class Comparison:
    files_compared: int
    rows_compared: int
    byte_identical_files: int
    mismatches: tuple[Mismatch, ...]

    @property
    def approved(self) -> tuple[Mismatch, ...]:
        return tuple(mismatch for mismatch in self.mismatches if mismatch.approved)

    @property
    def unexpected(self) -> tuple[Mismatch, ...]:
        return tuple(mismatch for mismatch in self.mismatches if not mismatch.approved)


def describe(row: AuditRow | None) -> str:
    if row is None:
        return ABSENT
    if not row.date and not row.dvalue:
        return row.value
    if not row.date and not row.value:
        return row.dvalue
    return " ".join(
        f"{name}={text}" for name, text in (("date", row.date), ("value", row.value), ("dvalue", row.dvalue)) if text
    )


def read_generated_audit(path: Path) -> list[AuditRow]:
    rows: list[AuditRow] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        for number, cells in enumerate(reader, start=2):
            if not cells:
                continue
            if len(cells) < FILE_COLUMNS:
                raise RecountError(f"{path} line {number} has {len(cells)} fields: {cells}")
            cells = [cell.strip() for cell in cells] + [""] * (FILE_COLUMNS + 1 - len(cells))
            try:
                batch = int(cells[1])
            except ValueError:
                raise RecountError(f"{path} line {number} holds BatchID {cells[1]!r}") from None
            rows.append(AuditRow(cells[0], batch, cells[2], cells[3], cells[4], cells[5]))
    return rows


def generated_audit_files(staging_dir: Path) -> list[str]:
    found = [path.relative_to(staging_dir).as_posix() for path in staging_dir.glob(f"*{AUDIT_SUFFIX}")]
    found += [path.relative_to(staging_dir).as_posix() for path in staging_dir.glob(f"Batch*/*{AUDIT_SUFFIX}")]
    return sorted(found)


def _indexed(rows: list[AuditRow]) -> dict[tuple[str, int, str, int], AuditRow]:
    seen: dict[tuple[str, int, str], int] = {}
    indexed: dict[tuple[str, int, str, int], AuditRow] = {}
    for row in rows:
        base = (row.data_set, row.batch, row.attribute)
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        indexed[(*base, occurrence)] = row
    return indexed


def _recount_corrections(staging_dir: Path) -> dict[tuple[str, int, str], tuple[int, int]]:
    return {
        (difference.data_set, difference.batch, difference.attribute): (
            difference.generated_value,
            difference.recount_value,
        )
        for difference in recount.recount_answer_key(staging_dir)
    }


def _is_approved(
    corrections: dict[tuple[str, int, str], tuple[int, int]],
    data_set: str,
    batch: int,
    attribute: str,
    generated: AuditRow | None,
    built: AuditRow | None,
) -> bool:
    key = (data_set, batch, attribute)
    if key not in APPROVED_CORRECTIONS or generated is None or built is None:
        return False
    try:
        return corrections.get(key) == (int(generated.value), int(built.value))
    except ValueError:
        return False


def compare_answer_key(staging_dir: Path | str, key: AnswerKey) -> Comparison:
    root = Path(staging_dir)
    corrections = _recount_corrections(root)
    files = sorted(set(generated_audit_files(root)) | set(key))
    rows_compared = identical = 0
    mismatches: list[Mismatch] = []
    for relative in files:
        path = root / relative
        generated_rows = read_generated_audit(path) if path.is_file() else []
        built_rows = key.get(relative)
        if (
            path.is_file()
            and built_rows is not None
            and path.read_bytes() == render_audit_file(built_rows).encode("utf-8")
        ):
            identical += 1
        generated_index = _indexed(generated_rows)
        built_index = _indexed(list(built_rows or ()))
        for index in {*generated_index, *built_index}:
            generated, built = generated_index.get(index), built_index.get(index)
            rows_compared += 1
            if (
                generated is not None
                and built is not None
                and (generated.date, generated.value, generated.dvalue)
                == (
                    built.date,
                    built.value,
                    built.dvalue,
                )
            ):
                continue
            data_set, batch, attribute, _ = index
            mismatches.append(
                Mismatch(
                    file=relative,
                    data_set=data_set,
                    batch=batch,
                    attribute=attribute,
                    generated_value=describe(generated),
                    built_value=describe(built),
                    approved=_is_approved(corrections, data_set, batch, attribute, generated, built),
                )
            )
    mismatches.sort(key=lambda m: (m.file, m.data_set, m.batch, m.attribute))
    return Comparison(len(files), rows_compared, identical, tuple(mismatches))
