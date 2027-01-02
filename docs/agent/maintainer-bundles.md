# Maintainer bundles and the pseudonym salt

How a maintainer's local run becomes a corpus bundle, and why the pseudonym
salt is never an owner blocker. The user-facing description is the "Pseudonym
salt" section of `results-data/README.md`.

## The salt is automatic

Resolution order, first hit wins:

1. a value passed in code;
2. the `BENCHBOX_MACHINE_ID_SALT` environment variable (an override);
3. the private file `~/.benchbox/submission_salt`;
4. otherwise a random value is generated and written to that file, but only by
   `benchbox submit`, `benchbox export` and `benchbox publish run`.

Never ask the owner for the salt and never report its absence as a blocker.
Check live state instead, without printing the value:

```bash
test -s ~/.benchbox/submission_salt && echo present || echo missing
```

Never `cat`, `echo`, log, commit or paste the file or the variable. A test or
script that needs to compare pseudonyms recomputes them inside the script and
prints only match or no match.

## Tools that never generate a salt

`scripts/stage_seed_corpus_bundle.py` and
`_project/scripts/results_explorer_corpus_migrate.py` use the variable, then an
existing file, and otherwise refuse naming the file path. The salt feeds the
permanent `result_id` (a digest of the staged bytes), so a silently generated
salt would fork corpus identity. They print a stderr notice when they use the
file. A refusal means neither the variable nor the file exists for the `HOME`
the command ran under: check `HOME`, then run `benchbox export` once or place
the maintainer value in the file, rather than working around the guard.

The CI seed-corpus lane passes the `BENCHBOX_MACHINE_ID_SALT` secret. A runner
has no salt file, so a missing secret fails the lane.

## Staging a local run

```bash
BENCHBOX_HEAVY_MAX_LOAD_RATIO=1 make heavy-run CMD='uv run -- benchbox run ... --capture-plans' HEAVY_ADMIT_WAIT=60
make corpus-stage-local RESULT=~/Developer/benchmark_runs/results/<run>.json OUT=<staging dir>
uv run -- python scripts/validate_submission.py --require-manifest --trust-internal-source <staging dir>/<run>.json
```

The first command waits until the machine is quiet. Staging refuses a local run
that started on a busy machine or did not record its load.

`make corpus-stage-local` wraps
`scripts/stage_seed_corpus_bundle.py`. It writes the
anonymized bundle and an internal manifest into `OUT`. With `--capture-plans`
it also sanitizes the `<run>.plans.json` companion (local paths redacted,
`raw_explain_output` cleared, operator `platform_metadata` emptied), re-scans
it, and stages it with its hash in the manifest. It still refuses if anything
unsafe remains. Keep `OUT` outside the repository. Publish staged files through
a pull request that copies them into `results-data/bundles/`; the
[results policy](../internal/adr/adr-results-policy.md) asks for no separate
approval. Published bundle JSON is never modified.

Public results withhold engine diagnostics in both query rows and plan
companions. They keep failure counts, execution scope and recognized reasons.
Re-stage older bundles from the original local run into a fresh `OUT` even if
they are marked anonymized. Validate the new manifest before submission.
The offline privacy migration also withholds these diagnostics. Migration
stops before writing any files if a plan companion is not a JSON object,
a legacy error map names queries missing from the primary result, or a
private path or diagnostic remains. Use the exact lowercase companion
suffixes the publisher expects. Malformed plan entries and applied
receipts stop migration. Rewriting a plan companion requires a submission
manifest. Migration verifies existing source hashes before updating them.
It adds missing legacy bindings and refuses mismatched or missing files.
Re-stage from the original instead of editing a fingerprinted plan.
Do not rewrite published files.

`--trust-internal-source` is what admits a subscale internal bundle. Without it
the validator answers `only compliance_class=official may be submitted`.
`benchbox publish run` is not needed for the corpus path.

Staging skips a bundle whose `summary.validation` is a non-clean status such as
`failed`, `partial`, `not_run` or `uncertain` (`validation_not_clean`). A run
with no row-count reference at its scale records `no_reference` with the reason
"no row-count reference at this scale factor"; it is staged, ranked and labelled
"Row counts not checked". `passed` requires per-query row-count evidence in the
file. A passed run may carry `SKIPPED` row counts when the skip has a documented
reason and at least one row count was checked: the data was refreshed, the count
was within a tolerance or range, the reference data differs from the run's, or the
query's count depends on the substitution parameters (`parameter sensitive:`), or TPC-DS query 18's
reference is the grand-total row of an empty ROLLUP input that StarRocks does not return
(`empty rollup:`).
SQL and DataFrame runs follow the same rule.

## Stream checks on TPC-H and TPC-DS rows

The measured power and throughput streams use parameters the specification never publishes
answers for, so every TPC-H and TPC-DS row is checked by one decision function shared by the
SQL and DataFrame paths (`benchbox/core/validation/stream_checks.py`), in this order:

1. LIMIT and one-row bounds derived from the templates (`structural_bounds.json`, regenerated with
   `uv run -- python _project/scripts/generate_structural_bounds.py`, checked against every
   template's generated SQL by a unit test). Runs at every scale. Recorded as `check: structural`;
   a violation fails the row. A structural pass alone is never "checked".
2. An exact reference for these exact parameters: the dsqgen RNGSEED plus STREAMS file index, or
   the qgen seed, recorded on the row (`seed`, `streams_index`; a null seed is the generator
   default). Never keyed by stream number. `check: exact`.
3. An invariant count: a count that never varied across the recorded sample. `check: invariant`.
4. An enumerated range (TPC-H SF 1 only: Q11, Q13, Q18, Q20 and the Q16 tolerance). `check: range`.
5. Must return rows: the statement never returned zero rows in the sample. `check: never_empty`.
6. Otherwise a documented `parameter sensitive:` skip.

A query that ran after refresh functions changed the data (a TPC-H power or throughput test with
refresh functions, a TPC-DS throughput test after the Data Maintenance Test) skips the exact
reference, the invariant count and the enumerated range, because all three describe the base data.
Refresh functions add and remove fact rows, which moves grouped counts that never varied across the
base-data sample: TPC-DS Q43 returns 8 rows instead of 6 after the Data Maintenance Test. The
must-return-rows check still runs; anything else records a documented `data refreshed:` skip.

The invariant and must-return-rows checks come from the `integrity` section of each reference
file: at least 512 draws per scale at SF 0.01, 0.1 and 1 (256 above SF 1) spread over the
per-template and STREAMS generation paths, the seedless seeds and load-end-time-style seeds. DuckDB
runs every draw; DataFusion must agree on a 64-draw subset or generation stops. A reference applies
only when the run's data stamp and the query generation identity (generator binary digests,
template set and the below-SF-1 template overrides in `benchbox/core/tpcds/c_tools.py`) equal the
reference's. Otherwise the row records a documented `reference data differs:` skip, the structural
checks still run, and the run records `no_reference`. A unit test fails when the generator stamp or
the query generation identity changes without regenerated references. Written bundles (schema 2.7)
carry `validation.stream_checks` (the reference files applied, with hashes and stamps, and counts
per check kind) and, on each row, `check`, `bound`, `seed` and `streams_index`.

A violation makes the row `FAILED`, so the run is `failed`, refused and never official. The checks
run at write time on new runs only; they are never applied to the outcomes of stored files.

### Qualification receipt (schema 2.8)

Every official TPC-H and TPC-DS run that executes query phases runs the `qualify` phase after
generate and before load; elsewhere it is opt-in (`--phases qualify,...`). It loads a separate scale
factor 1 database and records `validation.qualification` (shared rules in
`benchbox/core/results/query_status.py`). The writer stamps `official` only when the mode is official,
the derived class is `full_spec`, no query or row evidence failed, the receipt status is `passed`, and
`summary.validation` is `passed` or `no_reference` at a scale without a reference. Every run
executes its own qualification; a receipt from another run is refused because its run id and
times must match.

Qualification refuses an existing scratch database. After the check it closes and removes
the scratch database, or clears the separate DataFrame context, even if qualification failed.
After a failed load, BenchBox requires its marker before dropping a server database. It also keeps the
database if the platform reports unrelated objects or a listing error. The check covers only objects
the platform lists. For example, Snowflake lists tables in the current schema, not views or objects in
other schemas. Use a dedicated, unused database name. If cleanup refuses, inspect the named database
before removing it yourself.
Server platforms may require additional privileges to create and drop that database.

### Second performance run (schema 2.9)

An official TPC-H run performs two performance runs (power, throughput, power, throughput) and reports the
run with the lower QphH@Size. Run 2 is stored as `phases.power_test_2` and `phases.throughput_test_2`; its
query rows carry `run: 2` (Run 1 rows carry no `run`). Run 2 throughput streams use ids S+1 to 2S and reuse
the query permutation and seed of Run 1 stream n; refresh update sets continue after Run 1's. The writer
records `summary.tpc_metrics.reported_run` (1 or 2) and takes the power and throughput lanes, Power@Size and
Throughput@Size from that run. The validator requires `power_test_2` and `throughput_test_2` together, equal
stream counts, continuing stream ids and refresh sets that follow Run 1.

### Settling a disputed stream check

A false failure from an invariant or must-return-rows check is possible when a count varies less
often than the sample can show. Settle it, never by editing a stored file or relaxing a check:

1. Take the statement text recorded for the failing row (the row's `seed` and `streams_index`
   regenerate it exactly) and run it on DuckDB against data with the same data stamp.
2. If DuckDB returns the platform's count, the reference was incomplete: add that seed to the
   sample, regenerate the references with the make target below, and re-run the result.
3. If DuckDB disagrees, the platform answer is wrong.

Row-count references live in `benchbox/core/expected_results/reference_row_counts/`, one file per
benchmark and scale factor, read through `row_count_references.py`. Each file lists the exact
streams (TPC-H qgen defaults, TPC-DS per-template RNGSEED 1001-1004 and STREAMS RNGSEED 42 files 0-8,
SSB stream 0) and records how it was made: data generator and stamp, query generation identity, data
checksum, reference engines and versions, date and the agreement result. Every reference is labelled "agreement with <engine versions>"; the TPC-H SF 1 file also records
that its default-parameter counts equal the TPC answer set. Validator output carries the
reference kind (`reference_kind`, `reference_label`; DataFrame evidence lists `reference_kinds`). A
reference is regenerated, never edited:
`make row-count-references-regen BENCHMARK=<tpch|tpcds|ssb> SCALE=<scale factor> WORK_DIR=<durable directory>`
(run it only through `make heavy-run`), then
`uv run -- python scripts/generate_corpus_rule_data.py --write`. The generator stops and reports
the statement and draw when DuckDB and DataFusion disagree; it never omits a query.

The reference counters use two execution threads or partitions per engine,
with a 3 GiB DuckDB buffer limit and a 4 GiB DataFusion spill pool. Allow space
beside each generated database for spilled data. Completed query counts can
be reused from the same work directory only when the engine version, data
checksum, and SQL text match.

DataFrame combinations that validate row counts: TPC-H and TPC-DS at every scale with a reference,
seeded or not, and SSB at every scale with a reference. A scale with no recorded reference records
`no_reference`. Any other combination records `uncertain` or `not_run` and cannot be staged.

## Acceptance bar for corpus-data pull requests

A pull request that adds or changes files under `results-data/bundles/` is
accepted when it shows these five points. They are the minimum evidence: a
review checks each one rather than inventing a different bar, and it still
reports any other correctness, provenance or privacy defect it finds. It never
asks for a corpus note; point 4 keeps limitations out of the corpus notes.

1. **Byte-identical to the canonical staging.** Every bundle, manifest and
   companion in the diff equals the file in the canonical staging directory
   that the measurement archive pins for the run. Compare each file, then
   check each file against the SHA-256 digest the archive records for it:

   ```bash
   cmp <staging dir>/<file> results-data/bundles/<file>
   shasum -a 256 results-data/bundles/<file>
   ```

   The PR body names the staging directory, the archive entry that pins it, and
   one line per file with the digest and the `cmp` result. A published bundle is
   never edited to fit the PR.
2. **Derived files regenerated, every corpus check green.** Regenerate the
   inventory, the rule data, the compliance snapshot and the ledger seed, then
   run the checks:

   ```bash
   uv run -- python scripts/generate_corpus_inventory.py --write
   uv run -- python scripts/generate_corpus_rule_data.py --write
   uv run -- python scripts/corpus_compliance_snapshot.py --write
   make ledger-seed-recut
   uv run -- python scripts/generate_corpus_inventory.py --check
   uv run -- python scripts/generate_corpus_rule_data.py --check
   uv run -- python scripts/corpus_compliance_snapshot.py --check
   uv run -- python results-data/validate_corpus.py
   uv run -- python scripts/check_mirror_validator_parity.py
   uv run -- python scripts/publication/check_artifact_privacy.py results-data/bundles
   make ledger-seed-gates
   ```

3. **Ranking effect.** A section lists every existing result whose rank, total,
   class or lane changes because of the PR, with the old and new value, or
   states that there is none. Take the list from the regenerated inventory and
   compliance snapshot against the base branch:

   ```bash
   git diff origin/develop -- results-data/corpus-inventory.json results-data/compliance-classes.json
   ```

4. **Known limitations.** A section names each field that misdescribes the run
   (for example a recorded setting that is not what the run used). The bundle
   is never edited to correct it, and the text is not added to the corpus
   notes.
5. **Run-manifest exclusions.** The PR body lists every attempt in the run
   manifest that is not published, by attempt id, with the reason it was
   excluded; published plus excluded attempts equal the attempts in the
   manifest. A manifest with no exclusions says so.

## Bundle producer

Every added bundle has a sibling `<stem>.manifest.json` that records `producer`:

- `ci` is stamped only by the `seed-corpus.yml` staging step (`stage_seed_corpus_bundle.py --producer ci`).
  A `ci` claim passes the required `results-data` job only when the `verify` job of
  `.github/workflows/verify-seed-intake.yml` matched the head with the producer artifacts of a
  `seed-corpus.yml` run on `develop`, from the schedule or a dispatch and from any run attempt.
  Any added or modified manifest claiming `ci` without that proof fails `results-data`.
- `manual` is what every other staging path stamps: `stage_seed_corpus_bundle.py` without
  `--producer` (including `make corpus-stage-local`) and `benchbox submit`. It needs no proof.
  `benchbox run` stamps nothing, because nothing reaches the corpus without staging.
- An added bundle with no manifest, or a manifest without a valid `producer`, fails `results-data`.
  A byte-identical move of an existing bundle (the same blob deleted and added) is not an added bundle.
- Existing manifests are not edited. The inventory (`producer` per bundle and `summary.by_producer`)
  report a bundle with no recorded producer as `not_recorded`; nothing is inferred. The Explorer read
  model carries the same value in a follow-up change.

`producer` is separate from `result_source` (`internal`, `community`, `vendor`) and the trust label
derived from it; neither changes.

## Guard refusals

A guard refusal is never worked around: no bypass flag, no edited guard, no
override of a check. Before relaying a refusal as a blocker, verify it against
live repository and machine state (does the file exist, what is `HOME`, what
does the command print now), not against a summary, recap or earlier message.
