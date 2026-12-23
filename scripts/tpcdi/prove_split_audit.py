from __future__ import annotations

import itertools
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))

import compare_warehouses as compare

from benchbox.core.tpcdi.audit import audit_statements
from benchbox.core.tpcdi.platform_profile import profile_for


def split_rows(path: Path, modifications: tuple[str, ...]) -> list[tuple]:
    profile = replace(compare.audit_profile(modifications), split_audit=True)
    connection = duckdb.connect(str(path), read_only=True)
    try:
        rows: dict[tuple, None] = {}
        statements = audit_statements(profile)
        for statement in statements:
            rows.update(dict.fromkeys(connection.execute(statement).fetchall()))
        assert len(statements) == 130, len(statements)
        return list(rows)
    finally:
        connection.close()


def main(export: Path) -> int:
    targeted = compare.targeted_broken_cases()
    mutations = compare.broken_warehouse_cases()
    mutations.update({case: statements for case, (statements, _) in targeted.items()})
    different = 0
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        copied = scratch / "export"
        shutil.copytree(export, copied)
        base = compare.load_export(copied, scratch / "base.duckdb")
        cases = itertools.chain([("good", base)], compare.build_broken_warehouses(base, scratch, mutations))
        print(f"PROOF broken cases: {len(mutations)}")
        variants = (("unmodified", ()), ("trino-modifications", profile_for("trino").appendix_modifications))
        for case, path in cases:
            for label, modifications in variants:
                single = compare.run_official_audit(path, None, modifications)
                split = split_rows(path, modifications)
                equal = sorted(single, key=repr) == sorted(split, key=repr)
                different += not equal
                not_ok = sum(row[2] != "OK" for row in single)
                print(
                    f"PROOF {label} {case}: single {len(single)} rows, split {len(split)} rows, "
                    f"{not_ok} not OK, {'equal' if equal else 'DIFFERENT'}"
                )
    print(f"PROOF different cases: {different}")
    return 1 if different else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
