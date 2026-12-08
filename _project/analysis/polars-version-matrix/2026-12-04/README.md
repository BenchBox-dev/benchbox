# Replaying the December 4 SSB and ClickBench matrix

This directory contains measurement evidence, not corpus submissions. It does not add any runs to the rankings. The original runner interleaved SSB and ClickBench, so both benchmarks are needed to replay this manifest. It recorded 78 invocations on BenchBox `864f95afb3bcc14e6262dede957b750f54f172ae`. Its SHA-256 is `5fff651e50b819258ae4cd4db70545446a565c1399ac420685ad5406faf9a2b5`.

From the repository root, verify the measurement evidence before calculating the analysis. The verifier checks every public projection against its digest, requires all three complete measured streams, compares the reference-stream row counts to the pinned qualification (including paginated Q43), and compares the final iteration's timings, rows and statuses to the runner's cached values. Use CPython 3.12.15 to reproduce the byte-exact output digests:

Run the commands in a POSIX shell on macOS or Linux (including WSL). Native Windows Python may write the output JSON with CRLF line endings; the output digests below identify LF output.

```sh
study=_project/analysis/polars-version-matrix/2026-12-04
out=$(mktemp -d)
uv run --python cpython@3.12.15 -- python "$study/verify_measurements.py" &&
uv run --python cpython@3.12.15 -- python scripts/analyze_version_matrix.py --engine polars \
  --benchmark ssb --benchmark clickbench "$study/matrix-manifest.json" \
  --qualification "$study/../qualification.json" --output-dir "$out" &&
shasum -a 256 "$out/polars-version-matrix-analysis.json" "$out/polars-version-matrix-comparisons.csv"
```

The analyzer qualifies 24 of 26 version-and-engine cells and reports 40 comparisons. The SHA-256 digests are `98cd01f3b0dc03e21c9a94c8f74a8248b394a77e6975cb42407f205c85b0049e` for the analysis and `0b1bc55dc9458f3f2e92467ffb105cde09b0a1552b6231c9da96c695de95001e` for the comparisons. These are the outputs of the December analysis, not the November findings in the parent directory.

`results/` uses the relative filenames in the original manifest. Each file retains only the benchmark ID and any query revision, plus each measured query's ID, stream, iteration, run type, elapsed milliseconds, row count and status, in source order. No warm-up, hostname or local path is needed. This includes measured rows from the two successful SSB invocations whose host-wide swap-out growth exceeded the matrix limit. A recorded resource outcome is not a failed query or a diagnosis of which process caused the swap.

## Checking a result

`result-digests.tsv` distinguishes three different artifacts. The private source digest identifies the original file retained by the maintainer. The canonical staged digest identifies the full anonymized result from `make corpus-stage-local`; it is not evidence that the result was admitted. The public measurements digest identifies the smaller file here. Different digests are expected. The public replay verifies the numbers and qualification from the checkout; it does **not** independently authenticate the private source bytes or reproduce the machine pseudonym.

To compare a staged corpus result with its public measurement file, set `bundle` to the staged file and use:

```sh
projection='{benchmark:(.benchmark | {id} + (if has("query_revisions") then {query_revisions} else {} end)),queries:[.queries[] | select(.run_type == "measurement") | {id,stream,iter,run_type,ms,rows,status}]}'
jq -eS "$projection" "$bundle" > "$out/from-bundle.json" &&
  jq -eS . "$study/results/$(basename "$bundle")" > "$out/from-study.json" &&
  test -s "$out/from-bundle.json" && test -s "$out/from-study.json" &&
  cmp "$out/from-bundle.json" "$out/from-study.json"
```

A maintainer with the original file can additionally compare its SHA-256 against the private-source column, repeat `make corpus-stage-local RESULT="$original" OUT="$staging"`, compare the full staged digest, and run the same projection comparison. The public calculation needs neither the original files nor the private pseudonym salt.
