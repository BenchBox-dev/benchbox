import csv
import hashlib
import json
import math
from pathlib import Path

STUDY = Path(__file__).resolve().parent
MANIFEST_SHA256 = "5fff651e50b819258ae4cd4db70545446a565c1399ac420685ad5406faf9a2b5"
INVENTORY_SHA256 = "1bd807057dc66dfdb9b1b98b55d48336ae37f7feaefcb30a8392b4e8726d297e"


def verify_record(record: dict, projection: dict, reference: dict[str, int], iterations: int) -> None:
    benchmark = record["benchmark"]
    expected_benchmark = {"id": benchmark}
    if benchmark == "clickbench":
        expected_benchmark["query_revisions"] = {"Q43": "limit-10-offset-1000"}
    if set(projection) != {"benchmark", "queries"} or projection["benchmark"] != expected_benchmark:
        raise ValueError("unexpected benchmark or query revision")
    expected = {(i, key.split(":")[1]) for i in range(1, iterations + 1) for key in reference}
    final = {}
    rows = projection["queries"]
    if len(rows) != len(expected) or len(rows) != record["query_total"] or iterations != record["measured_iterations"]:
        raise ValueError("incomplete measurement iterations")
    for row in rows:
        if set(row) != {"iter", "stream", "id", "run_type", "ms", "rows", "status"}:
            raise ValueError("measurement fields differ from the public projection")
        i, stream, query = row["iter"], row["stream"], row["id"]
        if type(i) is not int or type(stream) is not int or type(row["rows"]) is not int or row["rows"] < 0:
            raise ValueError("iteration, stream and row count must be nonnegative integers")
        if i != stream or (i, query) not in expected or row["run_type"] != "measurement":
            raise ValueError("duplicate, missing or unexpected stream/query")
        expected.remove((i, query))
        ms = row["ms"]
        if row["status"] != "SUCCESS" or type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0:
            raise ValueError("unsuccessful measurement or invalid duration")
        key = f"{stream}:{query}"
        if key in reference:
            count = reference[key]
            if benchmark == "clickbench" and query == "43":
                count = min(10, max(0, count - 1000))
            if row["rows"] != count:
                raise ValueError(f"{key}: row count disagrees with pinned reference")
        if i == iterations:
            final[key] = {k: row[k] for k in ("ms", "rows", "status")}
    if final != record["queries"]:
        raise ValueError("final measurements disagree with manifest timings, rows or status")


def verify_study(study: Path) -> None:
    raw = (study / "matrix-manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != MANIFEST_SHA256:
        raise ValueError("runner manifest digest mismatch")
    manifest = json.loads(raw)
    raw = (study.parent / "qualification.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["spec"]["qualification_sha256"]:
        raise ValueError("qualification digest mismatch")
    references = json.loads(raw)["reference"]["row_counts"]
    inventory_bytes = (study / "result-digests.tsv").read_bytes()
    inventory = list(csv.DictReader(inventory_bytes.decode("utf-8").splitlines(), delimiter="\t"))
    digests = {r["result_file"]: r for r in inventory}
    filenames = {Path(r["result_path"]).name for r in manifest["records"]}
    stored = {p.name for p in (study / "results").iterdir()}
    if len(inventory) != len(filenames) or set(digests) != filenames or filenames != stored:
        raise ValueError("projection inventory differs from runner manifest")
    for record in manifest["records"]:
        path = study / record["result_path"]
        data = path.read_bytes()
        receipt = digests[path.name]
        matches_digest = hashlib.sha256(data).hexdigest() == receipt["public_measurements_sha256"]
        if not matches_digest or record["outcome"] != receipt["runner_outcome"]:
            raise ValueError(f"{path.name}: projection digest or runner outcome mismatch")
        try:
            projection = json.loads(data.decode("utf-8"))
            verify_record(record, projection, references[record["benchmark"]], manifest["spec"]["iterations"])
        except ValueError as error:
            raise ValueError(f"{path.name}: {error}") from error
    if hashlib.sha256(inventory_bytes).hexdigest() != INVENTORY_SHA256:
        raise ValueError("pinned measurement inventory digest mismatch")


if __name__ == "__main__":
    verify_study(STUDY)
    print("All measured streams, cached timings and reference row counts verified.")
