# Cross-Platform Validation Triage

When the `t3:cross-engine` domain of the Nightly T3 workflow fails, this runbook
walks you from raw GitHub artifact to resolution.

See also: [Cross-Platform Result Validation](https://benchbox.dev/docs/development/result-validation.html) for
background on the comparator and tolerance model.

## TPC specification qualification

The SF 1 qualification library compares fixed-parameter SQL results with the
TPC printed answer sets, separately from measured-stream row-count checks.
`benchbox.core.tpcds.qualification.library.qualify_tpcds` uses the pinned
Appendix B parameters and answer inventory; `benchbox.core.tpch.qualification.qualify_tpch`
uses qgen defaults and the pinned TPC-H answers. Both accept an executor and
the target SQL dialect and return a receipt containing statement verdicts and
input, generator, database and run identity information.

TPC-DS printed-answer classifications are distinct from the DataFrame-to-SQL
parity verdict used by the existing qualification matrix. The pinned TPC-DS Q17
answer has a merged column heading and one wrapped row. The matrix retains its
malformed-answer classification and still requires DataFrame-to-SQL parity.
The SQL-only qualification has no parity side, so it restores the boundaries
in the pinned answer and compares every returned value, including the null cells.
For Q78, the rounding exception applies only when the source quantities give
an exact halfway ratio and the returned value is the opposite rounded result.
The source-checkout matrix verifies the specification PDF; the installed library
verifies the pinned parameters and answers without needing the PDF.
For computed `ORDER BY` terms, install `benchbox[duckdb]`. This uses DuckDB
only to check the order of returned rows, not to execute qualification queries
against the benchmark data.

TPC-H comparisons apply the specification's aggregate tolerances. Q17 must meet
both the SUM and ratio limits, and exact numeric fields are not rounded.
A passing library receipt is not by itself a claim that a benchmark run is
officially compliant.

TPC-DS Q78 DataFrame-to-SQL parity assumes the DuckDB version locked in
`uv.lock` (2.0.1). It rounds a `DOUBLE` by its stored binary value, so
`round(19::double/40, 2)` returns 0.47. DuckDB 2.0.0 and 1.5.0 return 0.48
for the same expression; both versions satisfy the core, `duckdb` and
`ducklake` requirement `duckdb>=1.5.0,<3.0.0`, and the `explorer` extra allows
`duckdb>=1.0.0,<3.0.0`. On those older installs, Q78 can report a parity
difference when a ratio falls exactly halfway between two rounded values.
Treat that difference as this known version exception, not as a translation
defect. It does not occur on the locked version. Other versions in the ranges
have not been checked.

## 1. Locate the failure

On a failed run:

1. Open **Actions → Nightly T3** in the private repo.
2. Expand the failed `t3:cross-engine` matrix leg (e.g., `t3:cross-engine | tpch sf0.01 duckdb x datafusion`).
3. Click **Summary → Artifacts** and download the relevant artifact:

```
t3-cross-engine-tpch-<platform>.zip
```

The zip contains two files:

| File | Contents |
|------|----------|
| `validation-report-<platform>.json` | Full pytest-json-report - all tests, outcomes, tracebacks |
| `diff-artifact-<platform>.json` | Structured summary: failed query IDs + failure summaries |

## 2. Read the diff artifact

Open `diff-artifact-<platform>.json`:

```json
{
  "benchmark": "tpch",
  "scale_factor": 0.01,
  "reference_platform": "duckdb",
  "comparison_platform": "datafusion",
  "failed_queries": [
    {
      "query_id": "Q14",
      "longrepr": "AssertionError: DuckDB × DataFusion diverged for Q14:\nQ14: DIVERGED (duckdb vs datafusion, ref=1 rows, cmp=1 rows)\n  - row 0, col 0: reference=16.380... comparison=16.38..."
    }
  ]
}
```

Key fields:

- **`query_id`** - which TPC-H query failed (e.g. `Q14`)
- **`longrepr`** - the raw comparator output. Includes row/col locators and
  the first five cell mismatches (from `ComparisonReport.summary()`).

If `longrepr` shows `row -1, col -1` with messages like `"4 rows" vs "3 rows"`,
the row counts themselves diverged - a structural error, not a precision
issue. See §5 below.

## 3. Classify the divergence

There are three categories. Pick exactly one.

### A - Numeric precision, spec-permitted

The values agree within the TPC-H tolerance but the platforms use
different internal numeric types (e.g., DuckDB `float64` vs DataFusion
`Decimal(n,6)`).

Indicators:
- Divergence appears only in aggregate columns (SUM, AVG, percentage).
- The `reference_value` and `comparison_value` differ by less than `1e-4`
  (or proportionally by less than 0.01%).
- Query involves floating-point arithmetic: `100.00 *`, `SUM(...) / SUM(...)`,
  `AVG(...)` over DECIMAL columns.

**Resolution**: register a tolerance override - see §4.

### B - Bug in a platform adapter or query transformer

The values differ significantly, or row counts don't match, or a wrong
column value appears.

Indicators:
- Differences are large (e.g., an order of magnitude).
- Row counts differ.
- A date, string, or integer column is wrong (not just floating-point drift).
- The failure appeared after a recent adapter commit.

**Resolution**: roll back or fix the adapter - see §5.

### C - New unsupported query on a non-SQL platform

A Polars-DF or expression-runner test fails because the expression
translation doesn't yet support a particular SQL construct.

Indicators:
- The test fails with an exception, not a comparator assertion.
- The traceback identifies the missing expression or unsupported operation.
- The query is newly added or the expression runner was modified.

**Resolution**: fix the expression translation. Each selected engine must
pass Q1 through Q22. Skips and expected failures do not count as comparisons.
Do not register a tolerance override for a structural gap.

## 4. Registering a tolerance override (Category A)

A tolerance override is the correct fix when the divergence is numeric
precision permitted by the TPC-H specification.

**Step 1 - Identify the spec rule.**

| Column type | Spec rule |
|-------------|-----------|
| AVG / SUM of DECIMAL | TPC-H §2.6.4 - aggregate floating-point epsilon |
| Percentage ratio (`100.00 * SUM(a) / SUM(b)`) | TPC-H §2.6.4 - percentage aggregate |
| Unordered query result | TPC-H §2.6.3 - no ORDER BY implies no required ordering |

If you cannot map the divergence to a spec rule, it is Category B.

**Step 2 - Measure the actual delta.**

Run the two queries directly and record the maximum absolute difference:

```python
import duckdb, datafusion
duck_val = float(duck_rows[0][0])
df_val   = float(df_rows[0][0])
print(abs(duck_val - df_val))
```

Set up the two connections and fetch `duck_rows` and `df_rows` before this code (see the fixtures in `test_cross_platform.py`). A typical printed delta is `6.2e-07`.

Round the epsilon up to the nearest power of ten that comfortably covers
the observed delta:

| Observed delta | Use epsilon |
|----------------|-------------|
| < 1e-6         | 1e-6        |
| < 1e-4         | 1e-4        |
| < 1e-2         | 1e-2        |
| ≥ 1e-2         | re-classify as Category B |

**Step 3 - Add the override in the test module.**

Edit `tests/integration/validation/test_cross_platform.py`, in the
*Tolerance overrides* section at the top of the file:

```python
register_query_tolerance(
    "tpch",
    "Q14",
    Tolerance(
        epsilon=1e-4,
        rationale="TPC-H §2.6.4: percentage aggregate floating-point epsilon; "
                  "CASE SUM ratio differs in last 4-5 decimal places between "
                  "DuckDB float64 and DataFusion Decimal result.",
    ),
)
```

Rules:
- `rationale` MUST start with a spec section reference (`TPC-H §...`).
- Include the maximum observed delta in the rationale comment.
- Do NOT raise `epsilon` above what is needed to cover the observed delta.

**Step 4 - Open a pull request.**

```
git checkout -b fix/tpch-q14-datafusion-tolerance
# edit the test file
git add tests/integration/validation/test_cross_platform.py
git commit -m "fix(validation): register Q14 tolerance override for DuckDB × DataFusion"
gh pr create --repo joeharris76/benchbox-private \
  --title "fix(validation): Q14 DataFusion tolerance override" \
  --body "$(cat <<'EOF'
## Summary
- Registers epsilon=1e-4 tolerance for Q14 DuckDB × DataFusion.
- Observed delta: <cite actual value>.
- Spec anchor: TPC-H §2.6.4 (percentage aggregate floating-point epsilon).

## Verification
Run the nightly matrix locally:
    uv run -- python -m pytest tests/integration/validation/test_cross_platform.py \
        -v -m live_integration -k TestDuckDBDataFusion
EOF
)"
```

## 5. Rolling back an adapter change (Category B)

When a correct query produces wrong values or wrong row counts, a recent
adapter or query-transformer change broke something.

**Step 1 - Identify the culprit commit.**

```bash
git log --oneline --since="7 days ago" -- benchbox/platforms/datafusion/ \
    benchbox/platforms/clickhouse/ benchbox/platforms/dataframe/polars_df.py
```

This lists the commits that touched the comparison platform's adapter. Narrow the list to the date the failure first appeared; the nightly run history shows it.

**Step 2 - Reproduce locally.**

```bash
uv run -- python -m pytest \
    "tests/integration/validation/test_cross_platform.py::TestDuckDBDataFusion::test_query_results_match[Q14]" \
    -v -m live_integration

uv run -- python -m pytest tests/integration/validation/test_cross_platform.py \
    -v -m live_integration -k "TestDuckDBDataFusion and Q14"
```

The first command uses the full node ID, which is fastest because it runs one parametrized case. The second uses `-k` keyword matching and runs all Q14 cases across classes.

The comparator output shows which cell is wrong:
```
Q14: DIVERGED (duckdb vs datafusion, ref=1 rows, cmp=1 rows)
  - row 0, col 0: reference=16.380... comparison=0.0
```

**Step 3 - Fix forward or revert.**

Prefer a targeted fix in the adapter. Only revert if the fix is not
straightforward or the change needs more context.

Option A, fix forward, is preferred: edit the relevant platform module, verify locally, and open a PR. Option B reverts the offending commit:

```bash
git revert <commit-sha> --no-edit
git push private fix/revert-datafusion-regression
gh pr create --repo joeharris76/benchbox-private \
    --title "fix(datafusion): revert Q14 regression from <commit>"
```

**Step 4 - Add a regression test.**

Once the fix is in, add a focused unit test to
`tests/unit/core/test_cross_platform_validation.py` (or the platform's
own unit suite) that pins the specific row/column values that regressed.
The nightly matrix catches systemic drift; targeted unit tests catch this
specific regression from coming back.

## 6. After the fix lands

1. Trigger the nightly workflow manually via **Actions → Nightly T3 →
   Run workflow** to confirm the fix.
2. If the fix is a tolerance override, updating
   `docs/internal/duplication-residuals.md` is NOT required, but
   consider updating the [result validation](https://benchbox.dev/docs/development/result-validation.html)
   tolerance table if the pattern is new.
3. Monitor the next two automated nightly runs to confirm stability.

## 7. When to file a TODO instead of fixing inline

File a TODO (see the `_project/TODO/` directory) rather than merging
an inline fix when:

- The divergence reveals a fundamental incompatibility in how a platform
  handles a SQL construct (e.g., `INTERVAL` literals, `EXTRACT`, date
  arithmetic) - the right fix is a new named rewrite in the bundled SQLGlot
  runtime applied through `apply_rewrite`, which deserves its own scoped item.
- The fix requires changes outside the validation layer (e.g., the
  platform adapter's `execute_query` path or the `TPCHDataFrameQueries`
  translation).
- The investigation uncovers multiple affected queries - batch the fix
  into a single scoped TODO rather than sprinkling tolerances.

TODO format for a comparator divergence:

```yaml
title: "Fix Q<n> <platform> divergence: <root cause>"
category: Testing and Quality Assurance
description: |
  Nightly validation (DuckDB × <platform>, TPC-H SF=0.01) reports divergence
  on Q<n>.  Root cause: <describe>.
  Spec anchor: TPC-H §<section>.
  Observed delta: <value>.
  Workaround: epsilon=<X> tolerance override in test_cross_platform.py
              (must be removed when this is fixed).
anti_patterns:
  - "DO NOT leave the epsilon workaround in place after the root cause is fixed"
```
