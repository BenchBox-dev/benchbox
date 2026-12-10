# ADR: DuckDB datasketches extension — vendoring vs HLL fallback

## Status

Accepted (2026-05-06). Path: **smoke + monitor**, do not vendor.

*(Note 2026-11-23: on DuckDB 2.x, `benchbox.utils.duckdb_extensions` skips
`datasketches` by default and installs from the third-party Query.Farm
repository only when the user opts in via
`--platform-option allow_third_party_extensions=true`. Context and Option C
below describe the DuckDB 1.x community-extension behavior at decision time.)*

**Maintenance protocol**: Re-review if `extension-smoke.yml` (on relevant PRs)
or the daily `t3:extension` job in `.github/workflows/nightly-v2.yml` catches
new family drift more than once per quarter, if the upstream extension
version changes while `theta` / `frequent_items` are still absent, or if
the upstream community-extensions repo formally drops a family BenchBox
depends on.

## Date

2026-05-06

## Context

The DuckDB community `datasketches` extension is loaded on demand via
`INSTALL datasketches FROM community`. Blind-spot
`2026-05-02-155524` recorded that the extension build silently dropped
the `theta` and `frequent_items` families between PR #114 morning and an
audit later that day -- both families are referenced by four ops in
`benchbox/core/write_primitives/catalog/operations.yaml`. The artifact
the extension resolves to is opaque (commit hash only), and the build
pipeline upstream is owned by duckdb-community-extensions, not BenchBox.

`scripts/duckdb_datasketches_smoke.py` probes one representative function per
family on every relevant primitive/script/workflow/dependency PR via
`extension-smoke.yml`, and on a daily cron via `.github/workflows/nightly-v2.yml`'s
`t3:extension` job, so future drift is caught at PR or within 24h rather than
at benchmark time.
The current `2e38607` missing-family state is an explicit known-drift
allowance, not a permanent blanket exemption: new missing families, a
different extension version with the same missing families, or a
different error shape still fails the smoke.

## Options Considered

### A. Vendor `_binaries/datasketches/`

Pin a known-good extension build per platform under `_binaries/`,
bypass `INSTALL ... FROM community`, and load from disk.

- Pro: full version control; immune to upstream rebuilds.
- Pro: reproducible benchmark runs across the BenchBox release window.
- Con: ~5 MB per platform per supported DuckDB version in the artifact
  tree (4-6 platforms × 2-3 DuckDB versions = 40-90 MB before
  compression).
- Con: BenchBox does not currently vendor any DuckDB extension; this
  introduces a new artifact-management surface (where do new builds
  come from? who refreshes them?).
- Con: pinning hides upstream regressions instead of routing them to
  upstream repair.

### B. Fall back to HLL-only sketch coverage

Drop the four `theta` / `frequent_items` ops from `operations.yaml`
and rely on HLL for distinct-counting where any community engine ships
HLL.

- Pro: matches the Redshift sketch ceiling already documented.
- Pro: zero artifact weight.
- Con: BenchBox has CPC + REQ + KLL + HLL working today (PR #182);
  rolling back to HLL-only is a real coverage regression for the
  cross-engine sketch story.
- Con: Theta sketches' intersection support has no equivalent in HLL;
  any benchmark exercising set intersection loses signal.

### C. Smoke + monitor (chosen)

Keep `INSTALL ... FROM community`. Run the daily smoke. If a new family
disappears, the smoke fires, and we file an issue against the upstream
extension repository. If the upstream fix lands fast (the 2026-05-02 audit
suggests builds change daily), that is sufficient. If it does not, escalate to
A (vendor) or B (drop) per the maintenance trigger. The reviewed `2e38607`
`theta` / `frequent_items` gap remains visible in CI output as known drift
without blocking unrelated PRs.

- Pro: zero artifact weight; routes regressions upstream where they can
  be fixed for everyone.
- Pro: matches BenchBox's existing posture for third-party extensions.
- Con: a benchmark run during the reviewed `2e38607` drift window will
  still fail for `theta` and `frequent_items`; the smoke records that
  state but does not heal it.
- Con: relies on upstream responsiveness.

## Decision

**Option C.** The 2026-05-02 evidence is one drop event in nine months
of operation; current measurement frequency is "daily cron + relevant
PR." If the cron flips red repeatedly across consecutive weeks the
maintenance trigger above promotes us to A or B; until then, smoke +
monitor is enough.

The four affected ops stay in `operations.yaml` and are documented under
"DuckDB community-extension status" in
`https://benchbox.dev/docs/benchmarks/write-primitives-sketch-functions.html`
as not running on DuckDB with extension build `2e38607` (which dropped the
`theta` and `frequent_items` families).

## Consequences

- BenchBox carries one new CI workflow and one new script.
- Releases cut during a drift window will exclude `theta` and
  `frequent_items` results for DuckDB until the smoke goes green
  again. Other engines' sketch coverage is unaffected.
- Known `2e38607` `theta` / `frequent_items` drift is non-blocking for
  unrelated PRs; any new missing family, new affected extension
  version, or non-missing-function error remains merge-blocking.
- If we ever need to revisit, the smoke output (with extension version
  printed on every run) doubles as the longitudinal evidence.

## Appendix: archived upstream issue draft

*(Archived draft from 2026-05-06; no upstream issue URL is recorded on file,
and DuckDB 2.x now installs `datasketches` from Query.Farm rather than
`duckdb-community-extensions`.)*

Smoke against extension version `2e38607` (2026-05-06) confirms drift:

```text
extension_version: 2e38607
theta: FAIL (Catalog Error: Scalar Function with name datasketch_theta does not exist!)
frequent_items: FAIL (Catalog Error: Scalar Function with name datasketch_frequent_items does not exist!)
cpc: OK
req: OK
kll: OK
hll: OK
```

The CI smoke reports the two `2e38607` failures as `KNOWN-DRIFT`
and exits zero only for that reviewed version/error combination.

Suggested issue title: "datasketches community build drops theta and
frequent_items families".

Suggested body: link to BenchBox's
`scripts/duckdb_datasketches_smoke.py`, list the dropped families,
quote the Catalog Errors above, ask whether the omission is
intentional (cmake guard, missing dep) or a build regression and
whether a fix or workaround is planned. This appendix preserves the
observed smoke output as a historical record.
