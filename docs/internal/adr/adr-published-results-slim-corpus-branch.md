# ADR: published-results as a Slim Corpus-Only Branch

## Status

Superseded in part (2026-12-07): [the `develop` corpus archive decision](adr-develop-corpus-archive.md)
replaces the separate accepted archive and corpus authority clauses at cutover.
The historical decision and its rationale are retained below.

Accepted (2026-05-03) and implemented. `published-results` was reset to the slim
orphan commit `00260bd46` (pre-slim tip preserved as
`refs/backups/published-results-pre-slim-20260503` on origin), the initial corpus
mirror landed, and `.github/workflows/sync-results-data-to-published.yml` keeps
the mirrored corpus and validation runtime synced from `develop`. Historical
paragraphs in Context below describe the branch as it stood on 2026-05-03.

Amended 2026-11-22: the vendored runtime gains the stdlib-only corpus-rule
module, its data file, the score module and the comparison-identity module
and file (see "Corpus rule file set"). The rule itself is
recorded in [adr-corpus-derived-outcome-rule.md](adr-corpus-derived-outcome-rule.md).

## Date

2026-05-03

## Context

`published-results` is the long-lived branch the Phase 2 contributor flow
targets (see [`docs/internal/results-phase-2-runbook.md`](../results-phase-2-runbook.md)).
The runbook and `docs/contributing-results.md` both tell external
submitters to open PRs against it. The submission validator workflow
(`.github/workflows/validate-submission.yml`) is wired to fire only on
PRs whose base ref is `published-results`.

The branch was originally created by forking `develop` at
`520d7055d` (2026-05-01, "fix(results): support per-bundle published
manifests" PR #95). Since then `develop` has accumulated 1,674 commits
(~3 months of work spanning every part of BenchBox) without any of those
commits being mirrored to `published-results`. As a consequence:

- `published-results` currently tracks 13,809 files, the overwhelming
  majority of which (`benchbox/`, `tests/`, `_project/`, `_binaries/`,
  every `.github/workflows/*.yml` other than the submission validator)
  have nothing to do with the corpus.
- Opening a corpus PR against `published-results` from a `develop`-based
  branch produces a 1,678-commit diff dominated by unrelated develop
  drift, which is unreviewable.
- The actual explorer build pipelines (`docs.yml` and
  `results-explorer-browser.yml`) trigger only on `main` (push and
  pull-request). `published-results` does not feed any explorer build
  today; merges to it are convention-only.

The 2026-05-02 UAT corpus integration TODO
(`results-explorer-uat-corpus-integrate-validated-bundles`) ran into all
three problems and ultimately landed via a develop PR (#164) with the
slim-down deferred to this ADR's parent TODO. We now need a durable
shape for `published-results` so the runbook's contributor flow becomes
practically usable instead of inheriting develop drift.

## Decision

`published-results` is a **slim corpus-only branch**. Its tracked
contents are fixed by allowlist; everything else is excluded.

### Authority by surface

The branches have deliberately different authority. This is not bidirectional
replication:

| Surface | Authoritative branch |
| --- | --- |
| BenchBox code, validators, and corpus generators | `develop` |
| Recurring maintainer seed and curated release-preview corpus | `develop` |
| Complete accepted Phase 2 archive, including direct operator and community submissions | `published-results` |
| Corpus inventory | Generated independently from each branch's own bundle tree |
| Independent publication manifest *(retired)* | Retired by [`adr-site-repo-split.md`](adr-site-repo-split.md) D12; the legacy publication manifest control plane was removed |
| Explorer code, admission policy, visibility, trust, withdrawal, and ranking policy | `develop` |
| Public Results Explorer | Built and deployed from `BenchBox-dev/benchbox-site` using the attested core site-inputs bundle, which currently reads `results-data/` on `develop` (`scripts/site_inputs.py`; see [`adr-site-repo-split.md`](adr-site-repo-split.md)) |

Published-only bundles are therefore expected archive growth, not missing
backports. There is no automatic `published-results` to `develop` sync.
**Current implementation gap:** today's attested site-inputs bundle
(`scripts/site_inputs.py`) reads `results-data/` on `develop` rather than
pinning a `published-results` commit (the legacy publication manifest control
plane was retired under [`adr-site-repo-split.md`](adr-site-repo-split.md) D12),
so results accepted only on `published-results` are not currently included in
the deployed Explorer bundle. Acceptance, withdrawal, and readmission rules
still reference
[`adr-independent-publication-authorities.md`](adr-independent-publication-authorities.md);
reconciling `scripts/site_inputs.py` with the `published-results` archive (or
formally superseding published-only Explorer ingestion) requires an explicit
owner decision and is tracked separately.

### Allowlist

| Path | Why it lives on `published-results` |
| --- | --- |
| `results-data/bundles/` | The corpus itself: schema-v2 bundle JSONs and per-bundle manifest sidecars. |
| `results-data/corpus-inventory.json` | Generated index, regenerated by the contributor on every submission. |
| `results-data/README.md` | Corpus-flow guidance distinct from the develop README. |
| `results-data/CORPUS_NOTES.md` | Per-cohort curation notes accumulated over time. |
| `results-data/SEED_CORPUS_SPEC.md` | Maintainer-run seed lane spec. |
| `results-data/validate_corpus.py` | The cohort-depth gate enforced by CI. |
| `results-data/.gitignore` | Local-clone hygiene for the corpus directory. |
| Validation and inventory runtime (`scripts/validate_submission.py`, `scripts/generate_corpus_inventory.py`, `scripts/publication/validator_parity.py`, plus mirrored stdlib modules/data under `benchbox/validation/` and `benchbox/core/results/`) | Exact mirrored file set is defined in `.github/workflows/sync-results-data-to-published.yml` (and guarded by `.github/workflows/validate-submission.yml`) so submission CI runs the shared validator without installing BenchBox. |
| `.github/workflows/validate-submission.yml` | The submission CI gate. |
| `.gitignore` | Repository-root ignore — kept minimal. |
| `LICENSE`, `COPYRIGHT.md`, `DISCLAIMER.md` | Required for any public repo branch; near-zero churn. |
| `CONTRIBUTING.md` | Slim; points contributors at `https://benchbox.dev/docs/contributing-results.html` for the full guide. |
| `README.md` | A `published-results`-specific README (not the develop one) explaining what the branch is, why it is slim, and how to contribute. |

Total expected file count: **on the order of hundreds**, dominated by
the `results-data/bundles/*` set. Anything not on this list is removed
in the slim-down.

### Explicit exclusions (deleted in the slim-down)

- `benchbox/` (the package source) — **except** the mirrored validation
  runtime files defined in `.github/workflows/sync-results-data-to-published.yml`.
  The rest of the package is not needed to validate or display bundles;
  `validate_submission.py` is a thin wrapper over the shared validation module.
- `tests/` — the develop-side test suite. The corpus depth and
  per-bundle validators run against `results-data/` directly.
- `_project/` — project tracking, scripts, and internal records belong on `develop`.
- `_binaries/` — TPC-H/DS binaries. Not required for corpus validation.
- `_sources/` — vendored upstream sources. Not required for corpus
  validation.
- `_blog/`, `landing/`, `results-explorer/`, `docs/`, `examples/`,
  `docker/` — not part of the slim corpus branch *(historical slim-down list;
  `_blog/`, `landing/`, `results-explorer/`, and published user docs later
  moved to `BenchBox-dev/benchbox-site`)*.
- All other `.github/workflows/*.yml` except `validate-submission.yml`
  — the slim branch only needs the submission validator workflow.
- All other top-level dotfiles, `Makefile`, `pyproject.toml`,
  `uv.lock`, etc. — develop's tooling is irrelevant to a corpus-only
  branch.

### Validator invocation contract

`generate_corpus_inventory.py`, `validate_submission.py`, and
`scripts/publication/validator_parity.py` use the same stdlib-only runtime on
both branches. The validator entry points import `benchbox/validation/bundle.py`,
which loads its mirrored policy and data modules from `benchbox/core/results/`.
File-loader fallbacks support the slim checkout without an installed BenchBox;
they load those same shared policy files rather than substitute inline rules.
The mirror must carry the complete runtime file set defined in
`.github/workflows/sync-results-data-to-published.yml` together. CI invokes the scripts
with `uv run --no-project --python 3.11 -- python`, so neither project metadata
nor an installed BenchBox is required.

The current `validate-submission.yml` invokes them via
`uv run -- python scripts/<script>.py`, which expects a `pyproject.toml`
in the working directory. To keep `published-results` slim **and** keep
CI working on day one, the slim-down changes the workflow on
`published-results` to invoke the validators with `uv run --no-project
--python 3.11 -- python scripts/<script>.py`. The `--no-project` flag
tells `uv` not to look for or install a project; `--python 3.11` pins
the Python version (the develop-side workflow today gets this from
`actions/setup-python@v5` and an unpinned `uv run`, which is fragile
even there).

This means `pyproject.toml` and `uv.lock` are **not** added to the
allowlist and stay excluded. The on-branch copy of
`validate-submission.yml` is the one that has to change; that change
landed together with the orphan-branch reset.

### Python version pinning

`.python-version` is **not** in the allowlist because it does not
exist in the develop tree today. After the slim-down, the Python
version `validate-submission.yml` runs against is pinned by the
workflow file itself (`actions/setup-python@v5` with
`python-version: "3.11"` and the matching `--python 3.11` flag passed
to `uv run --no-project`). If a future change adds a
`.python-version` file to develop, the slim-branch maintenance plan
needs to be updated to mirror it.

### Trust labels

The trust-label resolver in `scripts/generate_corpus_inventory.py`
already derives the label from the presence of a per-bundle
`<stem>.manifest.json` sidecar. This decision does not change that
contract. After the slim-down, `published-results` will continue to
host the same mix of `maintainer-run` (seed corpus, no sidecar) and
`community-submission` (manifest sidecar present) entries.

### Vendored scripts: source of truth and divergence detection

The authoritative mirrored runtime file set lives in
[`.github/workflows/sync-results-data-to-published.yml`](https://github.com/BenchBox-dev/BenchBox/blob/develop/.github/workflows/sync-results-data-to-published.yml)
(`on.push.paths` and the `DIFFED` list) on `develop` and is vendored to
`published-results` for self-contained CI. Whenever `develop`'s copy of any
mirrored runtime file changes, the sync workflow opens a mirror PR against
`published-results` carrying the change and squash-merges it once validation
and freshness checks pass.

The corpus-rule module, its data file and the stdlib-only score function
(`benchbox/core/results/corpus_score.py`, which recomputes Power@Size and
throughput from a result's timings) are covered by that workflow:
`benchbox/core/results/corpus_rule.py`,
`benchbox/core/results/corpus_rule_data.json` and
`benchbox/core/results/corpus_score.py` are in the workflow's push
trigger paths, its drift comparison paths, its copy list and its `git add`
list.

The comparison-identity module and its table, `benchbox/core/results/comparison_identity.py`
and `benchbox/core/results/comparison_identity.json`, travel the same way. The
module is stdlib-only, so `validate_corpus.py` and `generate_corpus_inventory.py`
resolve the same comparison version on `develop` and on `published-results`.

This means `published-results` will normally be at most one mirror PR
behind `develop` on the vendored runtime. If a `develop` PR modifies one
of these files and the mirror PR is still open or failing validation,
divergence is bounded and visible in the open-PR list against
`published-results`.

If the workflow itself ever misfires (e.g. detects no drift when there
is one), the manual recovery is to trigger it via `workflow_dispatch`
from the `develop` branch. In the absence of any sync at all, `develop`
remains authoritative for these vendored implementation files —
`published-results` copies are treated as read-only mirrors, and any
develop-side validator or generator bug fix is the canonical fix. This does
not make `develop` authoritative for published-only archive bundles.

### Corpus rule file set

The corpus-rule module and its data file are vendored together, as one unit,
under the sync workflow. The ordering below is the delivery order the
corpus rule requires so the slim branch never runs a mismatched rule; it is
not an owner decision. Mirror-ordering rule:

- The module and its data file always travel in the same mirror pull request;
  neither is mirrored without the other, so the branch never holds a module
  and a data file from different `develop` revisions.
- A mirrored file that imports the module (a validator, the inventory
  generator or the parity entry point) never reaches `published-results`
  before the module and data file it needs. When one `develop` change
  touches both, they go in the same mirror pull request; when they land
  separately, the rule file set is mirrored first.
- The module is stdlib-only and reads its data file without an installed
  BenchBox, so the slim checkout can run it.
- `develop` remains authoritative; the copies on `published-results` are
  read-only mirrors, like the six runtime files.
- The slim validator calls the rule and the score function for every
  outcome and has no fallback to the stamp a writer recorded or to a value
  the scale registry owns. The data file carries the standard scales, the
  stream minima and the minimum throughput stream count;
  `scripts/generate_corpus_rule_data.py --check` fails CI on `develop` when
  the registry or `tpc_spec.py` and the data file differ.
- `scripts/check_mirror_validator_parity.py` is a required check on
  `develop`. It builds a checkout holding only the mirrored files, runs the
  validator there with `python -I -S` (standard library only), runs the
  `develop` validator over the same stored bundles, and fails when any
  bundle differs in admission, lane, class, label, score or submission
  findings.
- Every mirrored runtime file, and the workflow file itself, is on the
  "reject validator changes" list of `validate-submission.yml`;
  `tests/unit/scripts/test_check_mirror_validator_parity.py` fails when the
  list and the sync workflow's file list differ.

### The workflow file itself is NOT auto-mirrored — this is permanent, not a gap to close

`sync-results-data-to-published.yml`'s automated mirror covers the corpus paths
and validation runtime files enumerated in that workflow. It deliberately does
**not** include `.github/workflows/validate-submission.yml` itself, and never will:
`GITHUB_TOKEN` cannot push changes under `.github/workflows/` regardless
of the `permissions:` block granted to it — this is a hard-coded GitHub
Actions restriction (the token needs an actual `workflows` OAuth scope,
which `GITHUB_TOKEN` never carries), not a configuration choice that
could be relaxed by editing the sync workflow.

Practical effect: whenever `validate-submission.yml` changes on `develop`
(new CI logic, a new guard step, an invocation change), a maintainer
must **manually** diff and re-apply it onto `published-results`
(`git diff origin/develop:.github/workflows/validate-submission.yml
origin/published-results:.github/workflows/validate-submission.yml`),
preserving the slim-branch's `--no-project --python 3.11` invocation —
exactly as sync PR #985 did. Automated drift detection is provided by
`.github/workflows/submission-validator-drift-check.yml`
(`scripts/check_submission_validator_sync.py`), which runs weekly and on every
`develop` push touching `.github/workflows/validate-submission.yml` and fails
whenever the two copies diverge outside the permitted slim-branch invocation
differences.

## Consequences

**Positive**

- Future contributor PRs vs `published-results` produce small,
  reviewable diffs (typically a handful of bundle JSONs + manifests +
  inventory regen).
- The runbook's claim that "contributor PRs target `published-results`"
  matches reality; the convention becomes practical.
- `published-results` history becomes corpus-only over time, making it
  trivially auditable for what has shipped to the public corpus.
- Removing the develop drift eliminates a class of merge surprise where
  unrelated develop refactors landed on a branch external contributors
  were expected to base off.

**Negative**

- The slim-down is a force-push to a shared branch. Any in-flight
  contributor PR or local fork referencing the old `published-results`
  history will need to rebase. We will announce the change in
  `CONTRIBUTING.md` on the slim branch, in `docs/contributing-results.md`
  on `develop`, and in the runbook before the force-push.
- Vendoring `validate_submission.py` and `generate_corpus_inventory.py`
  introduces a sync surface. Mitigated by `.github/workflows/sync-results-data-to-published.yml`
  and by treating `develop` as authoritative for vendored validation tooling.
- The branch loses the May-1 history. Project history overall is
  preserved on `develop` (and was preserved on `main` before that branch was
  retired); `published-results`'s own log is intentionally short and
  corpus-focused.

## Alternatives considered

1. **Leave `published-results` as a stale develop snapshot.** Status
   quo. Rejected because the contributor flow is broken in practice
   (giant unreviewable diffs) and the disparity will only grow.
2. **Keep `published-results` synced with develop continuously.**
   Rejected because the branch then carries develop's full surface
   permanently, defeating the slim-corpus design intent and forcing
   contributors to clone the entire BenchBox source tree just to add a
   bundle. Also conflates corpus PR review with code PR review.
3. **Retire `published-results`; route all submissions through
   `develop`.** Rejected because `develop`'s CI surface is much heavier
   (lint, typecheck, fast-test) and would gate corpus contributions on
   passing develop-side checks that have nothing to do with the
   bundle. The corpus needs its own lightweight CI gate.
4. **Define the slim contents but skip the force-push, slimming
   incrementally via `git rm` PRs.** Rejected because the interim state is
   worse than either endpoint — contributors would still see drift,
   and incremental cleanup PRs are bigger maintainer toil than a
   one-time orphan-branch reset.
5. **Drop `uv run` from `validate-submission.yml` and call `python3
   scripts/<script>.py` directly.** Stronger expression of slim intent
   than the chosen approach: the validator's shared module is stdlib-only, so
   plain `python3` works without `uv`, `pyproject.toml`, or `uv.lock`.
   *Considered but not chosen* because the project-wide convention
   (`CLAUDE.md` / `AGENTS.md`) is "always use `uv` for Python execution"
   and breaking that convention on a single workflow file would be
   surprising for maintainers. The chosen approach (`uv run --no-project
   --python 3.11`) preserves the convention while still keeping the
   slim branch free of project metadata. If the convention ever
   changes, this alternative becomes the natural follow-up.

## Operational footprint

- One-time force-push of `published-results` to the slim orphan commit
  containing only the allowlisted paths (completed 2026-05-03).
- Initial corpus mirror of the UAT-20260502 delta (188 community-submission
  bundles + 188 manifests + regenerated inventory + slim README) onto the
  post-slim `published-results` (completed).
- Ongoing sync via `.github/workflows/sync-results-data-to-published.yml`. The
  workflow watches `develop` for changes under the mirrored allowlist paths
  (`results-data/bundles/`, the corpus docs, and the mirrored validation runtime
  files listed in that workflow) and opens a mirror PR against
  `published-results`. Since 2026-11-17 the workflow squash-merges the mirror PR
  itself once it passes validation and the freshness check: its content was
  already reviewed on `develop`, and manual merging left the public branch
  behind for weeks.

## Maintenance protocol

Re-review this ADR when:

- The corpus inventory schema changes (new top-level field that needs
  to live alongside `bundles/`).
- A new validator or generator script becomes load-bearing for
  submission CI and would need to be vendored.
- The Phase 2 contributor flow is replaced by a hosted ingest service
  (Phase 3) — at which point `published-results` may be retired
  rather than maintained.

## References

- Historical provenance: parent TODO `published-results-slim-down-and-corpus-mirror` and originating handoff `results-explorer-uat-corpus-integration-20260503` (both retired after tracker migration)
- Runbook: `docs/internal/results-phase-2-runbook.md`
- Contributor guide: `https://benchbox.dev/docs/contributing-results.html`
- Sync workflow (authoritative mirror list): `.github/workflows/sync-results-data-to-published.yml`
- Workflow drift check: `.github/workflows/submission-validator-drift-check.yml` (`scripts/check_submission_validator_sync.py`)
- Submission validator: `scripts/validate_submission.py`
- Inventory generator: `scripts/generate_corpus_inventory.py`
- Corpus depth gate: `results-data/validate_corpus.py`
