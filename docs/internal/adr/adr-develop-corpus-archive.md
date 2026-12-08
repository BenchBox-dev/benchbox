# ADR: Keep the accepted results corpus on `develop`

## Status

Accepted (2026-12-07). The cutover below defines when the decision takes effect.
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
produced the same 481 results. Moving the corpus to a separate repository would
require changing the site's commit ancestry without reducing review load.

## Decision

`develop:results-data/` is the sole accepted corpus archive and the sole source
of Explorer result data. The publication ledger binds accepted and withdrawn
entries to an immutable `develop` commit. Acceptance is distinct from observed
deployment: a merge accepts the bundle, and a matching live observation proves
what the site serves. Withdrawal and readmission change presentation, not the
original acceptance fact. Accepted bytes, including withdrawn results, are
never purged.

External bundle submissions require manual review and must never auto-merge.
Validate the exact candidate data with code from the trusted base. Refuse a fork
that mixes bundles with unrelated files before processing its payload. Keep
separate trust boundaries: a verified scheduled seed receipt may narrow review
of its own added data, but neither a receipt nor a validator pass approves a
community submission. The ordinary hold and required checks still apply.

## Cutover order

1. Enable trusted fork intake on `develop` with the existing merge hold and
   corpus CI. One `pull_request_target` workflow runs trusted base code only. A
   fork PR may change bundle paths and the regenerated corpus inventory only;
   any other changed path is refused before the payload is read. Candidate file modes come from `git ls-tree` on
   the exact candidate commit, and only `100644` regular blobs are extracted to
   a separate candidate root that existence, inventory and parity validation
   read. Symlinks, gitlinks and executable modes fail closed. Fork bundle PRs
   receive the `no-auto-merge` label automatically. The submission validator
   copy-equality drift check is removed in the same change: the `ci.yml` step,
   the nightly call, the weekly workflow and its script and test. Prove the
   intake with an exact-head, non-publishing fork PR: the validator reads the
   candidate bundle and reaches parity, heavy code lanes are not needed, and the
   hold prevents auto-merge. Close the probe unmerged. Separately verify real
   maintainer results through the attested site build and live site.
2. Point `benchbox submit` and the current contributor docs at `develop`. There
   is no compatibility route for older beta CLI instructions and no release
   prerequisite. Historical version docs remain unchanged.
3. Retire legacy intake (a): stop it, then remove the remaining mirror and
   drift automation after the fork probe and the CLI and docs change. Keep at
   least equivalent corpus privacy checks on `develop`. Keep the
   `published-results` ref and history as an inert archive. Do not delete,
   rewrite or change hosted protection for that branch as part of the cutover.
   The ten legacy-only tuning and applied sidecars removed by #2181 stay only
   in `published-results` history by design; they are not restored to `develop`.
4. Migrate the ledger source (b): reconcile paths, digests and dispositions
   across immutable accepted snapshots before switching it. Preserve accepted
   and withdrawn data; unresolved differences stop the migration. Migrate the
   producer, verifier and ledger checks together after the scheduled seed
   receipt path has passed its hosted production proof in January.

[`scripts/site_inputs.py`](../../../scripts/site_inputs.py) keeps taking an exact
core commit. The [site split](adr-site-repo-split.md) still governs deployment;
this decision does not change deploy authority, attestation or rollback.
