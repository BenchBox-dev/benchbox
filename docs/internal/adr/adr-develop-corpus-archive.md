# ADR: Keep the accepted results corpus on `develop`

## Status

Accepted (2026-12-07). The cutover below defines when the decision takes effect.
Amended (2026-12-10): the reasons for staying in core, the data threat model,
the data review policy, the extraction trigger and the fork intake freeze below
replace the earlier review-load rationale and the scheduled-receipt review rule.
This decision supersedes only the separate accepted archive and corpus authority
clauses of [the slim corpus branch ADR](adr-published-results-slim-corpus-branch.md)
and [the independent publication authorities ADR](adr-independent-publication-authorities.md).
The [history retention decision](adr-published-results-history-retention.md) still applies.

## Context

The attested site-inputs bundle already builds Explorer from `results-data/` at
an exact `develop` commit. A bundle accepted only on `published-results` does not
reach that build. Maintaining two accepted trees leaves those contributions
without a defined path to Explorer and requires mirrors, drift checks and ledger
reconciliation. Replaying the December seed batch across both proposed layouts
produced the same 481 results.

### Why the corpus stays in core

The original rationale said a separate repository would not reduce review load.
That held the review policy fixed and was wrong as stated: a repository without
a model-review gate does reduce review load. Review load is a policy question,
answered under "Data review policy" below. The reasons the corpus belongs with
the code are structural:

- **The corpus is the rule engine's regression fixture.** About 74 test files
  build paths into the live corpus (score, rule, schema and privacy tests). A
  separate repository needs a fixture strategy for each, or a cross-repository
  checkout in required code CI.
- **Outcome changes land in the commit that causes them.** The
  [derived outcome rule](adr-corpus-derived-outcome-rule.md) requires that every
  change to a stored result's class, lane, label or score appears in the
  committed outcome snapshot diff of the change that causes it, and the site
  derives nothing. With the corpus elsewhere, a rule change and its effect on
  data land in two repositories in two phases, or the snapshot is checked
  against a pinned data revision.
- **Site deploys check core-commit ancestry.** The site builds only from the
  attested site-inputs bundle of an exact core commit and checks that commit's
  ancestry. A data-only change in another repository produces no core commit,
  hence no CI run, attestation or deploy, unless a pointer bump adds a second
  pull request for every batch of data.
- **Language boundary.** The validators and the Explorer data pipeline are
  Python, and the site repository carries no Python.

Repository weight is not a reason: the corpus is about 42 MB of a 269 MB tree.

### What a separation costs

The earlier slim-branch design vendored the validator beside the data and needed
mirrors, drift checks and parity checks, which produced a long run of incidents.
Running the validator from a pinned core commit instead creates version skew.
Either way the corpus still needs an answer to what independent check data
bytes receive.

## Decision

`develop:results-data/` is the sole accepted corpus archive and the sole source
of Explorer result data. The publication ledger binds accepted and withdrawn
entries to an immutable `develop` commit. Acceptance is distinct from observed
deployment: a merge accepts the bundle, and a matching live observation proves
what the site serves. Withdrawal and readmission change presentation, not the
original acceptance fact. Accepted bytes, including withdrawn results, are
never purged.

External bundle submissions require manual review and must never auto-merge.
Validate the exact candidate data with code from the trusted base. Refuse a
fork that mixes bundles with unrelated files before processing its payload.
Neither a provenance label nor a validator pass approves a community
submission. The ordinary hold and required checks still apply.

## Data threat model

Data pull requests need protection from five threats, plus two residual risks
that the controls reduce but cannot remove. Each is covered by a control that
does not depend on a model reading the payload.

| Threat | Control |
|---|---|
| Unapproved data enters the corpus | Manual review and the merge hold for external submissions; the required `results-data` check and merge rules for maintainer data; mixed code and data pull requests get full review |
| Malformed data | Schema and integrity validators run by the required `results-data` job; regeneration checks for the inventory, outcome snapshot and ledger seed |
| Private data (paths, hostnames, credentials) | The whole-corpus privacy invariant in required code CI, applied to every bundle |
| Data that violates the ranking or admission rule | The derived outcome rule; the outcome snapshot is committed with the change and its diff is reviewed |
| Falsely labelled origin (hand-made data presented as produced by CI) | The verified `producer` field below |
| Residual: choosing which dispatch run to publish (running the seed workflow repeatedly and publishing only the favourable run) | The `producer` check proves origin, not selection. Controls: every run is recorded in the workflow history, the pull request description must name the run it publishes, the outcome snapshot diff shows the ranking effect for review, and withdrawal and readmission stay available if a selection is found to be biased |
| Residual: an agent adding fabricated bundles labelled `manual` under the maintainer's identity | A `manual` label asserts nothing about measurement. Controls: the Explorer states "Submitted by maintainer" rather than implying CI measurement, the schema, integrity and privacy validators still run, the outcome snapshot diff is reviewed, and the added bundles are listed in the pull request metadata review. Closing the gap needs a distinct agent identity, which also gates CODEOWNERS below |

A model reading bundle JSON cannot tell real timings from wrong ones. The
defects found in the corpus so far, including untuned results labelled tuned,
leaked private paths, integrity failures and zero-row results, were found by
validators and audits. In sampled data pull requests, reading the full payload
produced no upheld finding against bundle bytes, while exceeding reviewer
capacity and forcing slicing and stand-in approvals.

## Data review policy

The [independent publication authorities ADR](adr-independent-publication-authorities.md)
already permits data-only submissions a separately defined validation and merge
policy, provided no data pull request modifies trusted executable code or
policy. This decision defines it.

- **Metadata-only review.** For an eligible maintainer PR adding bundles,
  plans and manifests under `results-data/bundles/<registered benchmark>/<platform>/sf*/`,
  the reviewer reads the PR description, metadata and reviewed corpus diffs
  described below. The payload is attested by the required `results-data` job
  and is not read by the model. Abbreviated review is available only after
  that job succeeds on the exact head. If the job is missing, pending or
  failed when review starts, the pull request gets ordinary full review.
- **Verified provenance.** The sidecar manifest of every new addition carries a
  required `producer` field, `ci` or `manual`. `result_source` (`internal`,
  `community`, `vendor`) is unchanged and describes who submitted, not how the
  bytes were made. A bundle claiming `producer: ci` must match a
  `seed-corpus.yml` run on `develop`, from a schedule or a dispatch and on any
  attempt, or `results-data` fails; a false claim of CI origin cannot merge.
  `manual` needs no proof and merges under the same metadata-only review. The
  seed workflow stamps `ci`; a manifest written any other way records `manual`.
  Dispatches run the same workflow file at the same commit as the schedule, so
  they prove origin equally.
- **Explorer wording.** Each result's detail page shows one origin label, chosen
  in this order: when `producer` is absent, "Origin not recorded", whatever
  `result_source` says; otherwise `producer: ci` shows "Produced by CI";
  `result_source: internal` with `producer: manual` shows "Submitted by
  maintainer"; `community` shows "Community submission"; `vendor` shows
  "Vendor submission".
- **Read model.** Explorer read model 25 adds a `result_producer` table with one
  row per published result, `producer` being `ci`, `manual` or `not_recorded`
  (absent, unrecognised or unreadable). Duplicate result IDs whose manifests
  record different producers fail the build. Version 25 is the default once the
  deployed site reads the table; the site-inputs bundle schema and its
  adjacent-major support are unchanged.
- **External tables.** Read model 27 ranks results that read external files
  apart from native ones. `results` and `result_detail_metrics` carry
  `table_mode` (`native` or `external`) and `external_format`, null for native
  results or when no format was recorded. `benchmark_rankings`,
  `benchmark_matrix_cells`, `cohort_metadata` and `meta_leaderboard` carry
  `table_mode`. External cohort keys end in `external`, after any money-type
  suffix, so the two table modes stay apart within each money type. A bundle
  that records no table mode is native. Read models 26 and earlier cannot
  separate table modes and rank external results in the same cohorts as native
  ones.
- **Timing method.** Read model 28 adds `timing_method` to `results` and
  `result_detail_metrics`. It is the version of the rules that say when a
  query's clock starts and stops, so a ranking row can show it. It does not
  change any cohort or rank. Version 28 is the default now that the deployed
  site reads this column.
- **Existing bundles.** Bundles accepted before `producer` existed have no
  value and show "Origin not recorded". They are not rewritten and no origin is
  inferred for them.
- **Full review** remains for modified or deleted bundles, `.override.json`
  files, `vendor/` bundles, mixed code and data pull requests, and fork pull
  requests. The 200-added-file limit per pull request stays.
- **Inventory, ledger and outcome.** The regenerated corpus inventory is
  attested by CI and not read during metadata review. The publication ledger
  seed and compliance outcome snapshot remain reviewed paths even when CI
  checks their regeneration: their diffs expose publication dispositions and
  classification effects.
- **No standing exception for agents.** Agents author pull requests under the
  maintainer's identity, so provenance is verified rather than asserted: no
  approval or label by the author counts as proof of origin.

## Extraction trigger

Re-evaluate moving the corpus out of core, using the
[extraction template](TEMPLATE-results-data-extraction.md), when any one signal
holds. The monthly workflow computes and reports the signals. If any signal
holds, it opens or updates one issue to prompt evaluation; it does not publish
results or initiate extraction. Each signal is measured as follows:

| Signal | Threshold | Measurement |
|---|---|---|
| External submissions | At least five fork data PRs in each of the last three complete calendar months | PRs targeting `develop`, of any state, opened in the month, from another repository and touching `results-data/`. Same-repository mirror and bot branches do not count. |
| Corpus size | Over 250 MB (250,000,000 bytes) | Sum of regular, non-symlink file sizes under `results-data/` at the measured `develop` commit. |
| Code CI timing | In each of the last two complete calendar months, the median is at least 25% higher in weeks with three or more data merges into `develop` than in weeks with none, with at least five usable code PRs per group in each month | Actions API: from creation of the first full `ci.yml` run for that PR and head to the earliest complete set of successful required jobs in any matching run. No optional jobs, text-edit runs, other workflows or review time. |

A partial rerun replaces only the jobs it repeats. Successes never carry
between run IDs. Count only runs linked to the PR during its final period
targeting `develop`. A branch name alone cannot identify a PR. If a matching
run starts in the same second as the last target change, the API cannot
establish the first start. Report the timing as unavailable even if a later
run succeeds. An ambiguous run that could affect the timing also makes it
unavailable. Required jobs must finish strictly before the merge. The workflow
retains `ci-evidence.json` with each candidate's cohort and run and job evidence
or the reason no timing was used. For changes beyond the file-list limit,
compare the corpus tree at the PR merge base and head, not the eventual squash commit.

Code PRs touch no `results-data/` path; mixed data and code PRs count as data
merges. Merge weeks are assigned to the month containing their Monday (UTC).
Incomplete weeks and weeks with one or two data merges are excluded. A PR with
no matching run or without successful, timed results for all required CI jobs
before merge is counted as missing evidence, not timed as zero. If either
group has fewer than five eligible PRs even before checking CI, the monitor
reports those candidate counts as not collected and makes no CI timing
requests for the month. A month without both minimum samples and a positive
quiet median has no CI verdict. If CI lookup fails, the CI signal is unknown;
independently measured fork volume and corpus size still report normally.
The ratio measures association, not whether the data merges caused a slowdown.

The earlier trigger counted all pull requests into `published-results`, which
mirror bots satisfy without any contributor demand, so it is withdrawn. A
re-evaluation is also due if bounded verification of data ever requires
weakening general code review.

The older [trigger analysis](../../../_project/analysis/results-data-extraction-trigger.md)
is superseded by this section.

## Answer to the May 2026 objection

The [slim corpus branch decision](adr-published-results-slim-corpus-branch.md)
rejected keeping the corpus on `develop` because its CI surface is much heavier
and the corpus needs its own lightweight gate. That objection was correct about
the cost and wrong about the remedy. The gate it feared did appear: data pull
requests were read in full by a code-oriented reviewer, sliced to fit and
approved by stand-ins. The data review policy above is that lightweight gate,
applied inside core: add-only data gets metadata review, deterministic
validators and a verified `producer`, while code CI is unchanged. Separating the
branch instead produced a vendored validator, mirrors and drift checks, which
cost more than the gate. The extraction trigger measures exactly this objection:
if code CI is measurably slower in data-heavy weeks, re-evaluate the corpus
location; the signal does not authorize migration.

## Fork intake

The trusted fork intake workflow is built and proven with a non-publishing
probe. Development of it is frozen: add no further work to it, and do not let it
drive the location decision, until real fork submissions arrive. The
contributor documentation for submitting to `develop` is published now and is
not part of the freeze. The extraction trigger
above is the signal that submission volume has become real.

## Rejected options

- **Corpus in the site repository.** It breaks the language boundary, creates a
  cycle (core would build the bundle from site data while the site reads only
  that bundle), loses the regression fixture and the same-commit outcome
  snapshot, and is hard to reverse. It would remove model review only because
  that repository has none, which core can grant directly through policy.
- **A new results repository.** It needs a vendored or pinned validator (the
  recurring cost of the retired slim branch), two-phase rule changes, a bundle
  schema transition, a new cross-repository write credential, a fixture
  strategy for the corpus-reading tests, and a pointer bump per data batch for
  deploys. It still has to decide what check data bytes get. It is justified
  only if the extraction trigger fires.
- **CODEOWNERS with required approval.** Agents author pull requests under the
  maintainer's identity, the author cannot approve their own pull request, and
  the ruleset requires zero approving reviews. It becomes feasible only when
  agents have a distinct identity.
- **Listing `results-data/bundles/**` as inert.** It would also exempt modified
  and deleted bundles. The add-only validated-additions plan is the right tool.

## Cutover order

1. Enable trusted fork intake on `develop` with the existing merge hold and
   corpus CI. Prove it with an exact-head, non-publishing fork PR: the validator
   reads the candidate bundle and reaches parity, heavy code lanes are not
   needed, and the hold prevents auto-merge. Close the probe unmerged. Separately
   verify real maintainer results through the attested site build and live site.
2. Point `benchbox submit` and the current contributor docs at `develop`. There
   is no compatibility route for older beta CLI instructions and no release
   prerequisite. Historical version docs remain unchanged.
3. Reconcile paths, digests and dispositions across immutable accepted snapshots
   before switching the ledger's source. Preserve accepted and withdrawn data;
   unresolved differences stop retirement. Migrate the producer, verifier and
   ledger checks together after the verified provenance label has passed a
   hosted proof: the next real data pull request, or a `develop` dispatch of the
   seed workflow, with the scheduled run as the first natural proof.
4. Stop legacy intake and remove the mirror and drift automation. Keep at least
   equivalent corpus privacy checks on `develop`. Keep the `published-results`
   ref and history as an inert archive. Do not delete, rewrite or change hosted
   protection for that branch as part of the cutover.

[`scripts/site_inputs.py`](../../../scripts/site_inputs.py) keeps taking an exact
core commit. The [site split](adr-site-repo-split.md) still governs deployment;
this decision does not change deploy authority, attestation or rollback.
