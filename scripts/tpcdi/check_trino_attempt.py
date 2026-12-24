from __future__ import annotations

import sys

import check_sf3_evidence as check


def main(root: str) -> int:
    cells = [cell for cell in check.admitted_ci_cells() if cell.run_platform in ("duckdb", "trino")]
    assert len(cells) == 2, cells
    check.admitted_ci_cells = lambda: cells
    return check.main(root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
