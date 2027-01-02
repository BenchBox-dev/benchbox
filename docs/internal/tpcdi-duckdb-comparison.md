# TPC-DI comparison with the DuckDB implementation

BenchBox compares its TPC-DI DuckDB warehouse with the one built by
`djouallah/tpcdi`, the only open DuckDB implementation that gates on an audit.
It is a comparison point, not an oracle: it runs PDGF directly, splits
`CustomerMgmt.xml`, rewrites one answer-key file, keeps DOUBLE columns and the
Yield and 52-week defects, and uses a rewritten audit.

Rules set by the owner:

- Where that project and the specification differ, the specification wins. Every
  difference, and every behaviour of the project that is kept, is a row of
  `benchbox/core/tpcdi/etl/DEPARTURES.yaml`, which the owner approves.
- A difference from the DuckDB implementation that is not in
  `scripts/tpcdi/EXPECTED_DIFFERENCES.yaml` is a finding that blocks acceptance.
- Its code runs only from a clone outside the repository, on a copy of the
  staging files, through `make heavy-run`, with output under
  `~/Developer/benchmark_runs`. Nothing from its repository is committed:
  only the facts on this page and the expected-differences list.
- DIGen output, the appendix SQL and the audit SQL are never edited. Staging
  files produced by DIGen are never edited; the copy is.

`benchbox/core/tpcdi/etl/DEPARTURES.yaml` is the catalogue. Every entry of the
expected-differences list cites a row of it in its `departure` field, and the
harness refuses an entry that cites none or cites a row that is not in the
catalogue. A catalogue row whose `status` is `pending` names a behaviour of
BenchBox that a later load step implements; the row exists so the difference is
already accounted for when that step lands.

## Pinned versions

| Item | Value |
|---|---|
| `djouallah/tpcdi` | `5305b1e7f8cc15a4cb80c0633c859d03f8005acb` (2026-07-20, MIT) |
| duckrun | `7043903`, the pin of that project's `requirements.txt` |
| Python | 3.11.17 (the project's CI uses 3.11) |
| dbt-core / dbt-duckdb | 1.12.7 / 1.11.1 |
| duckdb in the clone's environment | 1.5.6 (see below) |
| deltalake / obstore | 1.5.0 / 0.12.1 |
| BenchBox DuckDB (harness, official audit) | the repository lock |

duckrun at that commit requires `duckdb>=1.5.4` and no upper bound. With DuckDB
2.0.1 its first write (`CREATE OR REPLACE TABLE Audit`) raises
`ResourceInUseException`, so the environment pins `duckdb>=1.5.4,<2`.

## Procedure

Everything below lives outside the repository, here under
`~/Developer/benchmark_runs/tpcdi-duckdb-comparison/` (the 2026-11-22 run used
`tpcdi-dj-comparison/`). `$SF` is the scale factor and `$STAGING` is a staging
directory made by BenchBox.

1. Generate the staging with BenchBox through the heavy-work lock. The default
   `benchbox-datagen` backend needs no Java. The 2026-11-22 run used DIGen with
   Java 8, which BenchBox no longer runs (no published BenchBox release
   ran it):

   ```
   GEN='uv run python gen.py <run-dir>'
   make heavy-run CMD="$GEN"
   ```

   where `gen.py` calls `TPCDIBenchmark(scale_factor=SF, output_dir=...).generate_source_data()`.
   The manifest hash of every staging is recorded in the results below.

2. Clone and pin, then build the environment:

   ```
   git clone https://github.com/djouallah/tpcdi.git dj
   git -C dj checkout 5305b1e7f8cc15a4cb80c0633c859d03f8005acb
   uv venv --python 3.11 venv
   VIRTUAL_ENV=$PWD/venv uv pip install "duckrun @ git+https://github.com/djouallah/duckrun.git@7043903" obstore dbt-core pandas pyyaml "duckdb>=1.5.4,<2"
   PATH=$PWD/venv/bin:$PATH dbt deps --project-dir dj/sequential --profiles-dir dj/sequential
   ```

3. Copy the staging (`cp -R $STAGING $RUN/staging`) and apply the two changes
   the project makes to its own generator output, by calling its functions on
   the copy: split `Batch1/CustomerMgmt.xml` into chunks of 20000 actions
   (`generate_data._split_customermgmt`) and recount the Batch 2 and 3
   `C_DOB_TO`/`C_DOB_TY` answer-key values (`fix_audit_key.repair_seed_root`).
   Neither changes a data row: the split keeps every `TPCDI:Action` element, and
   the recount rewrites only `Customer_audit.csv` of the copy. At scales 3 and 5
   the recount changes nothing; at scale 10 it changes Batch 2 `C_DOB_TO` from 1
   to 0.

   The project's data generation step is not used (`--skip-generate`): it runs
   PDGF directly, which BenchBox does not do. Its other expectations (the
   `Batch1`..`Batch3` layout, `*_audit.csv`, `Generator_audit.csv`) are met by
   unmodified DIGen output. The extra `digen_report.txt` and
   `_datagen_manifest.json` in the copy are not read.

4. Build the warehouse through the heavy-work lock:

   ```
   WAREHOUSE_PATH=$RUN/warehouse TPCDI_DIR=$RUN/staging DBT_SCHEMA=tpcdi_seq TPCDI_SF=$SF \
     python dj/sequential/scripts/run.py --sf $SF --skip-generate --staging $RUN/staging --schema tpcdi_seq
   ```

   This creates Delta tables under `$RUN/warehouse/tpcdi_seq`, runs the three
   batches, its `dbt test` (94 tests) and its own audit. Its audit process
   reached 8.79 GiB at scale 10 and the heavy-work watchdog (8 GiB budget)
   stopped it, so the audit is rerun on its own with
   `SET memory_limit = '5GB'` and a temporary directory under the run directory,
   by running `dj/sequential/tools/run_sequential_audit.py` from a wrapper that
   sets both on the connection `duckrun.connect` returns. The SQL is unchanged.

5. Export the Delta tables to one DuckDB file with the `delta` extension
   (`CREATE TABLE "<name>" AS SELECT * FROM delta_scan('<dir>')`) for every table
   except `bronze*`, `stg_customermgmt` and `FinWire`. One type is adapted:
   `Prospect.income` is VARCHAR in the project (it also stores it as text) and
   the official audit's `COALESCE(Income, 0)` does not bind against text on
   DuckDB, so the exported copy has `ALTER TABLE Prospect ALTER income TYPE INTEGER`
   (every value is numeric or NULL). Nothing else is adapted: the official audit
   binds against the project's tables as they are.

6. Run the official audit over the exported file:

   ```
   AUDIT='uv run python scripts/tpcdi/compare_warehouses.py <export.duckdb> --audit-only --memory-limit 5GB --json <out.json>'
   make heavy-run CMD="$AUDIT"
   ```

   The text is the unmodified `tpcdi_audit.sql`, loaded through
   `load_appendix_sql("audit", "duckdb")`.

7. Compare two warehouses built from the same manifest (BenchBox's first):

   ```
   uv run python scripts/tpcdi/compare_warehouses.py <benchbox.duckdb> <implementation.duckdb> --audit --json <out.json>
   ```

   Exit 0 means every difference is on the list, 1 means at least one is not
   (the output names the table), 2 means the list is invalid.

   Comparing the implementation's warehouse with itself under `--audit` exits 1
   with exactly one finding: `DimCustomer customer tier alerts`, Batch 1,
   `Mismatch` vs `Mismatch`. That is expected, because that side carries
   DIGen's uncorrected `C_TIER_INV` key, and no entry accepts a left-side
   Mismatch, so a BenchBox warehouse that skips the correction is refused.

## What the harness compares

Per table present on both sides:

- row counts;
- rows only on one side, matched on the natural key (for the history-tracked
  dimensions with `EffectiveDate`); surrogate keys are compared as columns;
- per column, the rows that differ, after both sides are normalised:
  integer widths and `DECIMAL` precision are ignored, a `DOUBLE` against a
  `DECIMAL(p,s)` is rounded to `s`, a boolean against a number is cast to an
  integer, and any other type difference is compared as text;
- column and type differences, and tables present on one side only;
- a key that is not unique on either side is a finding.

`DImessages` is compared as counts per `(BatchID, MessageType, MessageSource,
MessageText)`, so timestamps and message data are ignored, and the counts per
batch and type are printed for both sides. How often `Visibility_2` runs depends on
how long a batch takes, so a batch whose `Visibility_2` groups are on one side only
is accepted, and named in the output, when the other side has `Visibility_2` in
another batch and none in this one, and this batch's sources and texts are the same
as those the reporting side logs in its other batch. With `--audit` each side runs the
official audit and every `(test, batch, description)` outcome is compared. A
result other than OK on the left side is a finding even when the right side
agrees, unless an `audit` entry accepts that exact pair.

Tables without a natural key in the harness, and tables whose key is not unique, are compared as multisets of
normalised whole rows: a group of identical rows whose count differs is reported, so a duplicated row is a
difference even when the row counts are equal. A row-count mismatch that the reported differences do not account
for is always a finding.

## Expected differences

`scripts/tpcdi/EXPECTED_DIFFERENCES.yaml` holds one entry per known, explained
difference. Every entry has `id`, `kind`, `clause` (the specification clause that
makes BenchBox right), `reason` and `departure` (the id of the catalogue row that
records the difference).

| `kind` | Fields | Accepts |
|---|---|---|
| `table_missing` | `table`, `side` | a table present only on `side` |
| `column_missing` | `table`, `column`, `side` | a column present only on `side` |
| `column_type` | `table`, `column`, `left_type`, `right_type` | that exact pair of types (`*` matches) |
| `column_value` | `table`, `column`, `condition` | differing rows for which `condition` holds, over `l` (left row) and `r` (right row) |
| `rows_only` | `table`, `side`, `condition` | rows only on `side` for which `condition` holds, over `t` |
| `messages` | `condition` | differing message groups for which `condition` holds, over `g` (`batchid`, `messagetype`, `messagesource`, `messagetext`, `left_count`, `right_count`) |
| `audit` | `test`, `batch`, `left_result`, `right_result` | that outcome pair (`*` matches) |

A `column_value` or `rows_only` entry accepts a column or side only when its
condition holds for every differing row; one row outside it leaves the whole
column unaccepted. Entries that accept nothing in a run are printed as unused.

The list holds the differences that follow from the project's known departures
and from the observations below. The entries for the historical dimension tables
have been exercised against a BenchBox warehouse (see the next section); the
others are derived from the project's SQL and from its tables at scales 3, 5 and
10, and the owner's review has to confirm each against the BenchBox build that
first loads their tables.

## Historical dimension tables (2026-11-24)

The implementation can stop after its historical phase
(`sequential/scripts/run.py --batches 1`). Its historical warehouse was built at
scales 3 and 5 from the same DIGen output as BenchBox's (DIGen output is
identical between runs at one scale) and compared with BenchBox's warehouse
after staging and the historical DimCompany, DimSecurity, Financial,
DimCustomer, DimAccount and Prospect transformations. Both sides were reduced
to those tables, the reference tables and the Alert and Status rows of
`DImessages`, because the fact tables and the batch validation are not built
yet.

| Scale | Rows equal on all six tables | Differences | Unaccepted |
|---|---|---|---|
| 3 | yes | `SK_SecurityID` on 2243 rows, BatchDate rows of Batches 2 and 3, alert and status message groups, exact numeric types | 0 |
| 5 | yes | `SK_SecurityID` on 3750 rows, BatchDate rows of Batches 2 and 3, alert and status message groups, exact numeric types | 0 |

The implementation writes its alerts after Batch 3, so its historical warehouse
holds none. Against its full three-batch run, BenchBox's Batch 1 alert counts at
scale 3 are equal for customer tier (252) and date of birth (8) and larger for
SPRating (154 against 113), because the implementation makes repeated alerts
distinct.

The trade and fact tables refer to securities through `SK_SecurityID`. BenchBox
numbers securities by effective date and symbol, the implementation by effective
date alone with ties in no defined order. When both warehouses hold
`DimSecurity`, the harness therefore compares every other table's
`SK_SecurityID` as the `Symbol` and `EffectiveDate` of the security it refers to.

## Historical trade and fact tables (2026-11-25)

The same comparison was repeated after the historical DimTrade,
FactCashBalances, FactHoldings, FactWatches and FactMarketHistory
transformations, with those tables and `DimTime` kept on both sides.

| Scale | Rows equal on all five tables | Differences | Unaccepted |
|---|---|---|---|
| 3 | yes | PERatio on 4538 rows, Yield on 1272413 rows, trade and market alert groups, `DimTime.TimeValue` type | 0 |
| 5 | yes | PERatio on 6192 rows, Yield on 2400580 rows, trade and market alert groups, `DimTime.TimeValue` type | 0 |

DimTrade, FactCashBalances, FactHoldings and FactWatches are equal row for row,
and so are the 52-week highs and lows with their dates. Of the PERatio
differences at scale 3, 4464 are rows where BenchBox has a ratio and the
implementation has none, because the company has no Financial row for the
quarter of the trading date, and 74 are rows where missing quarters change the
sum. BenchBox computes Yield and PERatio exactly and rounds half away from zero
(on DuckDB through the `exact_decimal_quotients` rewrite); the implementation
divides in DOUBLE, so at an exact half cent its value can round the other way.
The yield and price-earnings entries accept a BenchBox value only when it is the
exact half-away rounding, checked in integer arithmetic, and the yield entry
also requires it to lie within half a cent of the scaled implementation value.

## Initialization, historical load and audit (2026-11-25)

`scripts/tpcdi/run_phases.py` runs initialization, the historical load and the
audit on DuckDB in one invocation, through the DuckDB adapter:

```bash
uv run -- python scripts/tpcdi/run_phases.py --scale-factor 3 \
  --staging <DIGen output> --database <new .duckdb> --output <result .json>
```

The CLI was closed during this comparison. The adapter's load phase first checks the staging
manifest, refusing staging that changed or was generated at another scale
factor; that step is not timed. It then runs initialization: it drops and
recreates the warehouse and the raw staging tables, runs Appendix B for BatchID
0 and stores the completion record's timestamp and the monotonic time taken
when it commits. The power phase refuses to start unless initialization ran in
the same invocation. It loads Batch 1 and runs the historical transformations
and Appendix B for BatchID 1.
The measured time is the difference between the two monotonic times. The audit
then loads every `*_audit.csv`, corrects only the attributes the independent
recount finds wrong, runs Appendix A unchanged apart from the recorded
`FROM DUMMY TABLE` substitution, and changes no warehouse table other than
Audit.

The result's `validation_details.tpcdi_audit` block lists every audit row with
its outcome and whether it can be evaluated after Batch 1, the excluded tests,
the answer-key corrections, the DValues too wide for `DECIMAL(15,5)` (stored as
NULL; Appendix A reads no DValue) and both phase records. The status is FAILED
when an evaluable test is not OK and NOT_VALIDATED otherwise; no TPC-DI result
reads PASSED.

Which rows can be evaluated is read from the audit SQL itself: a per-batch row
counts when its batch is no later than the latest loaded batch; a whole-run test
is excluded when it requires 3 batches or 4 completion records, or when it sums
an Audit attribute that has rows for a later batch.

| Scale | Evaluable audit rows OK | Excluded whole-run tests | Answer-key correction | Historical load | Unaccepted differences, 20 Batch 1 tables |
|---|---|---|---|---|---|
| 3 | 135 of 135 | 13 | C_TIER_INV 251 → 252 | 4.79 s | 0 |
| 5 | 135 of 135 | 13 | C_TIER_INV 380 → 381 | 7.41 s | 0 |

The excluded tests are DImessages Phase complete records, DImessages batches,
the eight `<table> batches` tests (DimAccount, DimCustomer, DimTrade,
FactCashBalances, FactHoldings, FactMarketHistory, FactWatches, Prospect), and
DimTrade canceled trades, charge alerts and commission alerts, which sum Audit
attributes that also have rows for Batches 2 and 3. Three negative controls (an
invalid trade type, one suppressed customer-tier alert, one Trade row removed
from a copy of staging with the manifest check bypassed) each make the run
FAILED and are refused by `publish_admission`; the same copy is refused by the
manifest check when it is not bypassed.

## Incremental updates of the dimension tables (2026-11-27)

`phases.run_incremental_update(connection, staging, batch_id)` runs one
incremental update (BatchID 2 or 3). It refuses to run unless the latest
`DImessages` BatchID is the previous batch, loads only that batch's
`BatchDate.txt`, `Prospect.csv`, `Customer.txt` and `Account.txt` into the raw
tables (`ProspectRaw`, `CustomerRaw`, `AccountRaw`, each replaced by the batch),
runs the DimCustomer, DimAccount and Prospect transformations and closes the
phase with Appendix B. Each transformation filters its raw tables on the batch
of its phase and runs as one transaction, so a failed step leaves no expired
record behind. The transformations expire and insert; no column other than
`IsCurrent` and `EndDate` of an existing record is written.

Rules where BenchBox follows the specification and the Databricks project does not:

- a change that comes only from `Prospect.csv` expires the current DimCustomer
  record and inserts a new one, and the customer's current accounts follow it;
- the last row of a customer or account in the CDC file decides its change
  record, and the fields of an Account.txt row are copied as given;
- Prospect rows are updated in place by `AgencyID` and new agencies inserted;
  an agency missing from a later file is kept;
- `Prospect.BatchID` is the batch that inserted the row or last changed one of
  its values, and a row that is only seen again gets a new `SK_RecordDateID`;
- `Prospect.IsCustomer` requires a current DimCustomer record whose status is
  Active, in the historical load as well;
- a customer made inactive makes its accounts inactive.

The warehouses of the implementation that are on disk hold Batch 1 only, so the
incremental dimension tables are not compared with them; the check is the
official audit, run with `latest_batch=3` after both updates
(`tests/integration/core/test_tpcdi_etl_incremental_dims_staging_output.py`).

| Scale | Dimension audit rows not OK | DimCustomer rows added (Batch 2 / 3) | DimAccount rows added | Prospect rows inserted |
|---|---|---|---|---|
| 3 | 0 of 58 | 19 / 22 | 44 / 57 | 18 / 18 |
| 5 | 0 of 58 | 32 / 37 | 69 / 79 | 29 / 30 |

The three `<table> batches` rows are evaluable only after the audit counts every
batch; the full power run below reads them as evaluable.

## Incremental updates of the trade, cash, holding, watch and market tables

`run_incremental_update` also loads `Trade.txt`, `CashTransaction.txt`,
`HoldingHistory.txt`, `WatchHistory.txt` and `DailyMarket.txt` of the batch into
their raw tables (each replaced by the batch) and runs DimTrade, FactCashBalances,
FactHoldings, FactWatches and FactMarketHistory after the dimensions, in that
order. Every raw-table read is filtered on the batch of the phase.

- DimTrade takes the last row of each trade in CDC order as its current values.
  A trade that is already in the table is updated; a trade with an `I` row that is
  not yet in the table is inserted with the current security and account records.
  An update never changes a surrogate key or the create date and time keys, but
  sets `BatchID` to the batch of the update, so a trade created in Batch 1 and
  closed in Batch 2 carries BatchID 2. The specification (4.6.7.2) fixes BatchID
  at creation; Appendix A's `DimTrade date check` requires the later value
  (departure `dimtrade-batchid-of-last-update`).
- FactHoldings joins DimTrade on the trade identifier alone.
- FactCashBalances adds the net of the batch's transactions to the latest balance
  of the account, found through any surrogate key of the account, and is dated at
  the batch date.
- FactWatches inserts a row for each watch activated in the batch and sets the
  removal date of an open row for a watch that is only cancelled, matched through
  any customer and security record.
- FactMarketHistory computes the 52-week values over the batch's rows and the rows
  already in FactMarketHistory (symbol through DimSecurity, date through DimDate),
  with the security, company and dividend of the current records.

The warehouses of the implementation that are on disk hold Batch 1 only, so these
tables are checked by the official audit run with `latest_batch=3`
(`tests/integration/core/test_tpcdi_etl_incremental_facts_staging_output.py`).

## Full three-batch power run (2026-11-28)

`scripts/tpcdi/run_phases.py` now runs initialization, the historical load, both
incremental updates with the visibility queries, and the audit through the DuckDB
adapter, and prints the status, the audit failures, the validity reasons, the
visibility gaps and the three timed rows. The CLI was closed during these runs.

The timed rows are `TDI_HISTORICAL` (historical completion record minus
initialization), `TDI_INCREMENTAL_1` and `TDI_INCREMENTAL_2` (each from the previous
phase's completion record), all differences of monotonic times read when Appendix B
committed. The power-test duration spans initialization to the last update.

Appendix C runs on a second session (a cursor of the DuckDB connection, opened on
the main thread and used only by the visibility thread): Visibility_1 at the start of
update 1, Visibility_2 every 60 seconds and once at the boundary between the
updates, none after the last completion record, and a final Visibility_1 when the
audit phase starts. A start-to-start gap (update 1 start, first Visibility_1, each
Visibility_2, update 2 end) of more than 65 seconds (60 plus 5 seconds of lateness)
is late. A transaction conflict on the visibility session is retried once and the
retry is recorded; none occurred at scales 3 and 5.

A run is not valid when a visibility query is missing, failed or late, or when an
update's time, rounded up to a tenth of a second, is over 3600 seconds; it reads
FAILED and the reasons are in `validation_details.tpcdi_audit.validity`. An update
under 1800 seconds is valid and flagged `below_1800_seconds`. At the time of this
comparison, even valid runs without audit failures read NOT_VALIDATED. The table
below records that historical outcome, not a test of the reopened bundle format.

The audit now counts every batch: the tests that need 3 batches or 4 completion
records are evaluable when the latest batch is 3, and the whole-run sums have no
rows for a later batch, so no test is excluded.

| Scale | Audit rows OK | Excluded tests | Status | Historical load | Update 1 | Update 2 | Visibility gaps |
|---|---|---|---|---|---|---|---|
| 3 | 258 of 258 | 0 | NOT_VALIDATED, valid | 4.67 s | 0.49 s | 0.47 s | 0.01 s, 0.48 s, 0.47 s |
| 5 | 258 of 258 | 0 | NOT_VALIDATED, valid | 7.26 s | 0.65 s | 0.60 s | 0.01 s, 0.64 s, 0.60 s |

The check runs in the release canary on scale factor 3 staging that it generates
natively, with no Java and no TPC download. To check other retained, verified staging
instead, set `BENCHBOX_TPCDI_STAGING_OUTPUTS` to `3=/absolute/path/to/sf3,5=/absolute/path/to/sf5`.
Each directory must contain its staging manifest. Check `make heavy-status`, then run:

```
CHECK='uv run -- python -m pytest -n 0 -q -m tpcdi tests/integration/core/test_tpcdi_phases_staging_output.py'
make heavy-run CMD="$CHECK"
```

The `-m tpcdi` selection is required: the default marker filter deselects these slow
tests. Without `BENCHBOX_TPCDI_STAGING_OUTPUTS` the check generates native scale factor 3
staging itself; a deselection is not audit evidence.

The 22 `Data visibility` audit rows have visibility messages to compare for the first
time (Visibility_1 for Batches 1 and 3, Visibility_2 for Batch 2). Negative controls
in `tests/integration/core/test_tpcdi_phases_staging_output.py` each make the run
FAILED and are refused by `publish_admission`: an invalid trade type, a suppressed
Batch 1 customer-tier alert, an extra Batch 2 customer-tier alert, one Trade row
removed or the Batch 2 Customer file cut to one row in a copy of staging (manifest check
bypassed), the incremental limit lowered to 0.001 s, Visibility_2 never run, and
every gap made late. One missing Batch 2 Customer row is not caught: the audit
requires at least the Audit table's row count and the prospect-only changes add rows.

## Three-batch comparison (2026-12-23)

`djouallah/tpcdi` at the pinned commit was compared with BenchBox `88620e0ecc`
after the historical load and after each incremental update, over all 20 tables,
at scale 3. It is a separate implementation, but it was the reference for
adapting BenchBox's SQL to DuckDB, so a mistake shared by both would not show.

| Item | Value |
|---|---|
| Data | `benchbox-datagen` 0.4.7, manifest `717a22942afaa7eb9197312fdec368c900b89e5526c54f9dd83beeab6a48bfc0` |
| ETL SQL digest | `4d81cd0785ca7cf234d763dc6a169860720a0ba53d6c4fb4dbaa846b4ca6e47a` |
| BenchBox DuckDB | 2.0.1 |
| Their environment | dbt-core 1.12.8, dbt-duckdb 1.12.0, duckdb 1.5.6, otherwise as pinned above |

Their code does not read the staging unchanged: it looks for
`Batch1/CustomerMgmt_*.xml`. A second name, `CustomerMgmt_1.xml`, hard-linked to
the same file was enough for all three batches and all 94 dbt tests; the split and
the recount of step 3 were not applied. BenchBox ran its phase functions and the
visibility queries (258 of 258 audit rows OK); their audit read 257 of 258, the
listed customer tier alert.

The harness exited **1 at all three snapshots**, both before and after the
entries for this comparison were added to the list. With them, these differences
stay unlisted:

| Difference | After historical / update 1 / update 2 | Reading |
|---|---|---|
| `Audit` row `Generator ONE_YEAR_IN_MILLISECONDS`, `DValue` | 1 / 1 / 1 row | Accepted by the owner. Table 3.2.23 types `DValue` `SNUM(15,5)`, which cannot hold 31557600000. BenchBox stores NULL and records the value in `dvalues_not_stored`; the audit reads neither. |
| `Prospect` rows only BenchBox keeps | 0 / 18 / 36 rows | Theirs drops agencies missing from the latest file (4.6.14.1). No entry: the warehouses cannot prove the kept row's columns. |
| `DimCustomer` `CreditRating`, `NetWorth`, `MarketingNameplate` on expired records | 0 / 4 / 11 rows each | Theirs overwrites the record in place (4.4.1.3). No entry: nothing in either warehouse holds the old value. |

Every other difference is accepted by the list: `IsCustomer` for inactive
customers (4.5.15.1), demographics kept after an agency leaves the file
(4.6.4.3), a history record for a change that comes only from the Prospect file
(4.4.1.6.2) with the account, trade, holding, cash and watch keys that follow it,
visibility rows written on another schedule (7.3.2), and alert rows written
inside the phase, one per source row (4.5.11.3 allows that and one per symbol).

The staging was regenerated and the differing rows of the run were checked
against it: all 19 differing customers have BenchBox's demographics from the
Prospect file of the right batch and no `Customer.txt` row; all 25 extra account
records belong to them; the 36 kept prospects are in an earlier file and not in
the latest; `IsCustomer` recomputed from the source files matches BenchBox on all
15018 rows and differs from theirs on 337. **Rows on which both sides agree were
not checked against the source files**, except `IsCustomer`.

Not compared: other scales and engines, the adapter's `run_benchmark` path,
timings, tables outside the 20, `DImessages` timestamps and message data,
visibility row counts, surrogate security keys (compared as symbol and effective
date), and exact column types and constraints.

## Three-batch comparison (2027-01-01)

The comparison of 2026-12-23 was repeated at BenchBox `96cb863164`, after #5655
changed how `DimSecurity` and `Financial` tell a FINWIRE company number from a
company name. It ran on a hosted Linux runner
([run 53221438679](https://github.com/BenchBox-dev/benchbox/actions/runs/53221438679)),
at scale 3, over all 20 tables at the same three snapshots. The head of that run,
`05b28c3d61`, adds only the comparison workflow and scripts to `96cb863164`.

| Item | Value |
|---|---|
| Data | `benchbox-datagen` 0.5.1, manifest `bc30e7d1934bb8b6eda352b2fa67ccb8957668287c4834920ba23221f355f146` |
| ETL SQL digest | `4f119760e60829d2420fd192a7fd354587f298596eec0c430a6c7096bf65f0a7` |
| BenchBox DuckDB | 2.0.1 |
| Their environment | dbt-core 1.12.8, dbt-duckdb 1.12.0, duckdb 1.5.6, duckrun 0.4.24 (`7043903`) |

Their code still does not read the staging unchanged, and the same second name
for `CustomerMgmt.xml` was enough. All 94 dbt tests passed. BenchBox read 258 of
258 audit rows OK and their audit 257 of 258, the listed customer tier alert.

The harness exited **1 at all three snapshots**, and so did the run. No new
unlisted difference appeared.

| Unlisted differences, after historical / update 1 / update 2 | 2026-12-23 | 2027-01-01 |
|---|---|---|
| With the list as it was at `88620e0ecc` | 3 / 19 / 23 | 3 / 19 / 23 |
| With the current list | | 2 / 6 / 6 |

The 2 / 6 / 6 are the differences the 2026-12-23 report left unlisted. The `Audit`
row `ONE_YEAR_IN_MILLISECONDS` counts twice, once on each side (`DValue`
31557600000 in `Generator_audit.csv`). `Prospect` rows that only BenchBox keeps
add one from update 1 (18 and then 36 rows), and the three overwritten
`DimCustomer` columns add three (4 and then 11 rows each).

Every difference has the same row count as on 2026-12-23 except one:
`DimSecurity.SK_SecurityID` differs on 2198 rows instead of 2227, and the list
accepts it. Each effective date holds the same set of keys on both sides, so the
difference is only the order of securities that start on one date, which their
side leaves undefined. For example, `FINWIRE1967Q2` has `SEC` records dated
1967-04-29 for `AAAAAAAAAAAAAAD` and `AAAAAAAAAAAAAAE`; BenchBox numbers them 4
and 5 by symbol, their run 5 and 4.

#5655 changes no row of this data. A `SEC` or `FIN` record is matched differently
only when its company reference converts to a number without being all digits,
and none of the 2400 `SEC` and 98576 `FIN` references does (1173 and 49138 are
all digits, the rest are names).

The differing rows were checked again against the staging of the run: the 19
differing customers have no `Customer.txt` row and BenchBox's credit rating, net
worth and agency match the Prospect file of the right batch; the 25 extra account
records belong to them; the 18 and 36 kept prospects are in an earlier Prospect
file and not in the latest; and `IsCustomer`, recomputed from the source files,
matches BenchBox on all 335, 336 and 337 differing rows. Rows on which both sides
agree were not checked, and the scope left out on 2026-12-23 is left out here too.

## Results of the early run (2026-11-22)

Staging by BenchBox at `24b7592956` with Zulu 8, DIGen 1.1.0, tools SHA-256
`d9c10de5dafa781ddd4df72453f50af2f0c9c7ccfa0cbae99ed0be70a2ede22b`.

| Scale | Manifest hash | Project: batches 1 / 2 / 3 | Project's dbt tests | Project's audit | Official audit over its tables |
|---|---|---|---|---|---|
| 3 | `c9bbe7bc9d20593f17a645271e96e27c0e156670b583b012f76a0316e77dae14` | 11.1 s / 4.9 s / 5.0 s | 94 of 94 | 257 of 258 OK | 257 of 258 OK |
| 5 | `1d96eb6d977c101ca7e8d8669181e81e096b80a96f37a04e56ddbefb11e20ed2` | 14.1 s / 5.7 s / 6.2 s | 94 of 94 | 257 of 258 OK | 257 of 258 OK |
| 10 | `eed88cce0addcf67172b310312a5c14e996fa240a87002e859334634c7dcf749` | 26.7 s / 8.5 s / 7.8 s | 94 of 94 | 258 of 258 OK | 258 of 258 OK |

The only outcome that is not OK, at scales 3 and 5 and in both audits, is
`DimCustomer customer tier alerts`, Batch 1 (`Mismatch`): DIGen's answer key
for `C_TIER_INV` in Batch 1 is off by one. At scale 10 the project's tables pass
that test with the key as generated. The per-test outcomes, the logs and the
exported warehouses are under
`~/Developer/benchmark_runs/tpcdi-dj-comparison/runs/sf{3,5,10}/`
(`official_audit.json`, `official_audit.txt`, `dj_audit.log`, `run.log`).
