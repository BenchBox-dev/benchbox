from __future__ import annotations

import sys

from check_subscale_result import audited_result

data, block = audited_result(sys.argv[1])
audit = block["audit"]
print("AUDIT", data["summary"]["validation"], audit["tests_ok"], audit["tests_total"], audit["approved_modifications"])
