import json
import unittest
from copy import deepcopy

from verify_measurements import STUDY, verify_record


class ProjectionEvidenceTest(unittest.TestCase):
    def test_rejects_invalid_measurements_even_with_a_new_projection_digest(self):
        manifest = json.loads((STUDY / "matrix-manifest.json").read_bytes())
        record = manifest["records"][0]
        projection = json.loads((STUDY / record["result_path"]).read_bytes())
        reference = json.loads((STUDY.parent / "qualification.json").read_bytes())["reference"]["row_counts"]
        args = (reference[record["benchmark"]], manifest["spec"]["iterations"])
        verify_record(record, projection, *args)
        for kind in ("empty", "duplicate", "reference rows", "final timing", "final rows", "status", "revision"):
            with self.subTest(kind=kind):
                changed = deepcopy(projection)
                rows = changed["queries"]
                if kind == "empty":
                    rows.clear()
                elif kind == "duplicate":
                    rows[1] = rows[0]
                elif kind == "reference rows":
                    rows[0]["rows"] += 1
                elif kind == "final timing":
                    rows[-1]["ms"] += 1
                elif kind == "final rows":
                    rows[-1]["rows"] += 1
                elif kind == "status":
                    rows[0]["status"] = "FAILED"
                else:
                    changed["benchmark"].pop("query_revisions")
                with self.assertRaises(ValueError):
                    verify_record(record, changed, *args)
