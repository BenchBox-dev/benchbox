import sys

from check_subscale_result import audited_result

data, block = audited_result(sys.argv[1])
audit = block["audit"]
print("AUDIT", sys.argv[1], data["summary"]["validation"], audit["tests_ok"], "/", audit["tests_total"])
if audit["tests_ok"] != 258:
    sys.exit(1)
