# Release artifact contract

Release admission consumes the exact wheel and sdist from a successful
push-triggered trunk run on `develop`. It never rebuilds or publishes packages.

## Producer

The `dist-artifact` job of `.github/workflows/trunk.yml` builds the artifact for
each `develop` push that gets a run
([the latest-head trunk decision](../../_project/decisions/trunk-latest-head-runs-2026-10-30.md)).
Its artifact name is
`dist-<full head SHA>-attempt-<positive run attempt>`.

A commit whose run failed is still unreleasable, because admission is unchanged.
`scripts/release_releasable.py newest` prints the newest `develop` commit whose
trunk push run succeeded and whose attempt-bound artifact passes the same
selection admission uses; it examines at most the 40 newest distinct commits
with a successful run. Candidate selection for trunk UAT uses that rule.

When `release_artifact_consumer.py admit` finds no push run at all for the tagged commit (a commit whose run was
replaced or never delivered), it still refuses. The message also names the nearest tested descendant and the nearest
tested ancestor on the line: the commits with a successful run and an admissible artifact that sit closest to the
tagged commit in history, found among the 40 newest successful runs and the local checkout. Tag the descendant, which
contains the replaced commit's changes.

The artifact contains exactly four regular files at its root:

- one wheel (`*.whl`);
- one sdist (`*.tar.gz`);
- `SHA256SUMS`, containing exactly their two SHA-256 hashes and basenames;
- `producer-receipt.json`.

The receipt has schema `1` and records `repository`, `repository_id`,
`head_repository_id`, `workflow_path`, `head_sha`, `run_id`, `run_attempt`,
`job_id`, `job_name`, `artifact_name`, `sha256sums_sha256`, and `files`.
`files` maps each distribution basename to its `size` and `sha256`.
The producer reads its actual job ID from the attempt-scoped GitHub jobs API.
It cannot record the artifact ID or ZIP digest before upload; admission obtains
those values from GitHub and binds them to this receipt.

This replaces the former three-file `dist-<SHA>` format. Older artifacts lack
attempt evidence and are refused. They cannot be upgraded by local metadata or
by choosing an earlier successful run.

## Admission

Run from an exact checkout of an annotated `v*` version tag:

```bash
uv run -- python scripts/release_artifact_consumer.py admit \
  --source . --tag v0.4.2 --output /tmp/benchbox-release-admission
```

The command fetches `develop`, checks tag/version agreement and ancestry, and
selects the latest exact-SHA trunk run. The run must belong to
`BenchBox-dev/BenchBox`, use `.github/workflows/trunk.yml`, and have completed
successfully on a `push` to `develop`. Its exact attempt must have one successful
`dist-artifact` job and one unexpired attempt-qualified artifact.

Admission verifies the API ZIP digest before reading any archive member. It
rejects paths, duplicate names, links, nonregular members, encryption, extra
files, and payloads larger than 256 MiB. It recomputes the distribution hashes,
requires the producer receipt to match the actual run and job attempt, and
checks package/version identity. The exact tagged source's distribution binary
verifier must exist and pass. Metadata is read again before an admission receipt
and verified files appear in the new output directory.

API reads and downloads explicitly use `github.com`, regardless of `GH_HOST`.
Downloads have a 60-second whole-stream deadline, including blocked reads.
Failed downloads reap their child process and remove only their owned partial
file. Verification reads regular files from a private snapshot of the exact
Git commit, not mutable checkout bytes or Git archive export filters. The
snapshot's total size is checked from tree metadata before any blob is written,
and each blob must match its declared size. Downloads use an unbuffered pipe so
closing a timed-out stream cannot wait on a reader's buffered lock. Download
processes own a separate POSIX session whose remaining pipe writers are
terminated during cleanup, including when the direct child has already exited.
The download fails closed on Windows, because tree termination after the direct
child exits needs a Job Object that has no native test yet.

Git children disable replacement objects, hooks, and the filesystem monitor,
ignore system and global configuration, and do not inherit `GIT_CONFIG_*`
variables. The verifier runs from the committed snapshot under `-I -S -B`: no
site packages, `.pth` files, `sitecustomize`, or Python environment. Because
`-I` removes the script directory from the import path, a bootstrap maps the
`benchbox` and `benchbox.utils` packages to the snapshot without running their
`__init__` files, so the committed `binary_manifest` is the one that executes.
Git and verifier children receive only an allowlisted environment (`PATH`,
locale, and temporary-directory variables). Credentials go to the `gh`
transport alone. The checkout is checked again before output publication.

The `fetch` that establishes the develop ancestor uses the fixed repository URL
over HTTPS only. It also forces the local version tag to the hosted tag object,
so a hosted tag that moved after checkout makes the checkout differ from the
tag and admission refuses it. Git is told to deny every non-HTTPS transport by
name and to clear credential and askpass helpers, so a repository-local
`core.sshCommand`, an `ext::` URL rewrite, a proxy command, or a different
`remote.origin` cannot run code or redirect it. `gh` receives the allowlisted
environment plus its own authentication, configuration location, and proxy and
CA settings, and nothing else; `GH_HOST` is ignored because the host is pinned.
Publication requires an output parent that is owned by the caller (or root) and
not group- or world-writable unless sticky, resolves that parent to its real
path, and refuses to publish if the staging directory's device and inode
changed.

Output publication uses an atomic no-replace directory rename: `renameat2` on
Linux, `renamex_np` on macOS, and `os.rename` on Windows. An existing or racing
destination, including an empty directory or dangling symlink, is never
replaced. Platforms without the required operation fail closed. Because the
download is POSIX-only, the Windows rename is not reachable through admission.

An admission receipt is byte and producer evidence. It is not a cryptographic
attestation or permission to release. Admission does not change hosted tag
rules, environments, or publishing workflows.

### Threat model

Admission defends against artifacts and metadata that do not belong to the
tagged commit: another run or attempt, a forged or edited receipt, a tampered
archive or distribution, a tag that moved before the fetch, and a verifier that
is not the committed one. It is not a defense against a hostile writer on the
same filesystem while it runs. Run it on an ephemeral, single-tenant runner,
from a checkout that no other principal can write.

Limits inside that boundary:

- The hosted tag is read once, at the fetch. A move during admission is not
  detected by admission itself; the publishing workflow re-checks the hosted
  tag object and peeled commit after approval, and the tag ruleset forbids
  moves by other collaborators. The ruleset bypass actor is the same account
  the agent runs as, so the workflow re-check is the control that binds that
  account.
- `release_flow.py` and `benchbox/utils/clock.py` are loaded into the
  credential-bearing process from the consumer's own directory, so they are
  trusted exactly as the consumer script is.
- The clean-checkout re-check detects the state at that instant, not an edit
  that is made and reverted.
- The output-parent check covers the immediate parent only. Ancestors that
  others can rename, and access-control lists, are not inspected. The staging
  identity check narrows the swap window; it does not bind file contents.
- Repository configuration that is not an executable transport helper, such as
  proxy settings, CA bundles, includes, and URL rewrites to another HTTPS host,
  is still honored.

## Publish-side gate

An admitted directory crosses a job boundary, an artifact upload and download,
before a publisher uses it. `scripts/release_admitted_dist.py` runs in the job
that publishes and confirms the directory is still the admitted one. It is
offline: it builds, downloads, and publishes nothing.
`.github/workflows/release-v2.yml` calls it in its install, UAT, publish, and
GitHub-release jobs.

The tag and commit come from the publishing run (`github.ref_name` and
`github.sha`), never from the directory. The directory must match its admission
receipt exactly: the five members `admit` writes, the producer receipt, the
receipt's digest of `SHA256SUMS`, and the name, size, hash, package, and version
of the wheel and sdist against the tag. Links, files that are not regular files,
files over the size limit, and receipt names that point outside the directory
are refused.

`--stage` writes only the wheel and sdist, from the bytes it verified, into a
new directory that must not exist, and the upload step publishes that directory
instead of the admitted one. The gate binds bytes to the admission receipt. It
does not repeat the GitHub provenance checks that admission made, and it keeps
the admission threat model above: it reads each file once and compares what it
read, but it does not defend against a hostile writer on the same filesystem.

## Release requirements

A release is four checks on the tagged commit: admit, the install matrix, a check
of UAT evidence, and a fresh release canary. The full UAT run is a fallback, not
part of the normal path.

- **Admit.** The publishing workflow requires the live `v-tag-restricted` rule,
  verifiable provenance attestation, the binary manifest, `make release-check`,
  ruleset drift checks, and no open release-blocking `t3:*` issue (see "Gates").
- **Install matrix.** All eight Python 3.11–3.14 installation and smoke cells
  across Linux and Windows pass against the admitted wheel. GitHub-hosted macOS
  runners are not used; macOS installs are checked on the maintainer's Mac.
- **UAT evidence check.** Continuous UAT on `develop`, run by
  `.github/workflows/trunk-uat.yml` twice weekly on Monday and Thursday at
  17:00 UTC and skipped when nothing relevant changed, produces the evidence. A release reuses the newest
  qualifying trunk UAT run or, for a final tag, the UAT run of its newest release
  candidate, and re-verifies that evidence against the admitted distribution
  instead of trusting it (see "Gates", step 3).
- **Fresh canary.** The newest `release-canary.yml` run on an ancestor of the
  release commit is green and started at most 48 hours before the admit check.
  This applies to every tag, whichever UAT path it takes.
- **Fallback.** When no source qualifies, the release runs the full UAT described
  under "Gates", step 3.

Linux correctness evidence remains separate from the deferred Darwin digest
certification.

The artifact-bound release UAT that `release-v2.yml` gained in #2490, which tied
UAT to the digest of the wheel being released and ran it on every tag, is
superseded: reused evidence is checked against the admitted distribution, and
the full stages run only when no evidence qualifies. A tag on a `release/X.Y.x`
maintenance branch passes the same checks, with no trunk evidence to reuse (see
"Gates", step 3).

TestPyPI rehearsals must exercise refusal paths and verify installed hashes.
Production PyPI retains owner approval.

## Publishing workflow

`.github/workflows/release-v2.yml` starts on a `v*` tag push, or by hand with a
`tag` input to re-run a tag whose first run failed before publishing; start the
manual run from the tag itself (`--ref vX.Y.Z`), because the `pypi` environment
accepts deployments only from `v*` tags. Tags are
PEP 440 with a `v` prefix. Pre-release tags (`v0.5.0rc1`) publish to TestPyPI
only; final tags (`v0.5.0`) publish to PyPI. Tags must be annotated
(`git tag -a`); the admission consumer refuses lightweight tags. The workflow
never rebuilds artifacts, never falls back to an older trunk run, and must not
be run after a trunk rerun on the tagged commit, because a rerun changes the
admitted hashes.

Gates, in order:

1. `admit` runs `make release-check`, the ruleset drift check without the
   readiness override variables, the `release-blocking` issue check
   (`scripts/release_blocker_check.py`; it passes when no maintainer has applied
   that label), the release canary check, then
   `scripts/release_artifact_consumer.py admit`. Admission also checks the
   `benchbox/_binaries` tree committed at the tag against the distributions.

   The canary check (`scripts/release_canary_freshness.py check`) applies to
   every tag and to both the reuse and the full-UAT paths, because it runs
   before either. It reads the newest 30 completed `release-canary.yml` runs,
   takes the commit each run tested from its `release-canary-summary`
   artifact (the run's head commit when the run kept none), and skips runs that
   were cancelled or skipped and runs that tested a commit which is not an
   ancestor of the tag commit. The first remaining run decides: the release is
   refused with a named reason when it concluded anything but `success` (or its
   summary records a non-success component), when it started more than 48 hours
   ago, or when there is no completed run (`missing`) or none on an ancestor
   (`non-ancestor`). An older green run never overrides a newer red one. Only
   a canary run on the tag's own line counts: a tag on `release/X.Y.x` needs a
   canary dispatched on that branch, and a `develop` canary never satisfies it
   (see "Maintenance releases" in [release-guide.md](release-guide.md)).
2. The install matrix installs the staged wheel on Python 3.11 to 3.14 across
   Linux and Windows. GitHub-hosted macOS runners are not used.
3. Release UAT runs each `release-gate-*.yaml` config against the staged wheel
   with the checkout package hidden. A hosted job stops at six hours and the
   full sweep needs more, so each stage is split into parallel shard jobs
   (`uat-stage1`, `uat-stage2`, `uat-stage3`, one `--platforms` subset per
   matrix entry) that all start once admission passes. Every shard uploads
   its run directory. The `release-uat` gate job then downloads all shards and
   runs `make uat-gate-check` over them with the digest of the staged
   distributions. The gate is red when any shard skipped a cell the config does
   not prune by design, lost cells to early-stop pruning, could not reach or
   start a required platform, attempted no cells, or recorded another digest or
   source commit, or when the union of a stage's shard cells is not exactly the
   stage's planned cell set. Docker start ordering is enforced only between
   stage directories with the same host id (machine id plus `RUNNER_NAME`,
   recorded as `[host] id=` in `uat_lifecycle.log`); a missing id counts as the
   same host.

   Every tag may reuse earlier UAT evidence instead of re-running the stages.
   The `uat-reuse` job decides, in this order, and the first source whose
   conditions all hold wins. When none does, the three stages run unchanged
   and the release is no weaker. Each result is a row in the job summary, with
   the run id and the reason a run was disqualified, and an unexpected error
   counts as a failed condition. The job runs `uv sync --locked --no-dev
   --no-install-project` then `uv run --no-sync`; if that cannot run at all, the
   step reports `reuse=false` with a warning and the stages run, so a broken
   decision costs time but never fails the release run.

   1. A trunk UAT run (`.github/workflows/trunk-uat.yml`). Only when the tag
      commit is an ancestor of `origin/develop`; a tag on a `release/X.Y.x`
      maintenance branch has no trunk evidence and goes to source 2 (finals) or
      the full stages. The newest 15 completed runs are examined newest first
      (by creation time) and the first qualifying one wins. A run qualifies
      when all of these hold:
      - its event is `schedule` or `workflow_dispatch`, its branch is
        `develop`, and it concluded `success`;
      - it kept exactly one `trunk-uat-gate-<sha>` artifact, which names its
        source commit; a run that skipped or deferred kept none and is passed
        over;
      - the source commit is an ancestor of the tag commit;
      - `git diff` of `tests/uat`, `tests/utilities`, `tests/__init__.py`,
        `docker`, `.github/actions/release-uat-env`, `scripts/uat-bring-up`, the
        `Makefile` and `.github/workflows/trunk-uat.yml` between the source
        commit and the tag commit is empty, and in `release-v2.yml` the
        workflow-level `env` and the `uat-stage1`, `uat-stage2` and
        `uat-stage3` jobs are equal at both commits once only their `needs` and
        `if` keys are ignored;
      - `.github/workflows/trunk-uat.yml` at the run's own head commit (the
        `develop` tip when the run started, which may be newer than the source
        commit) is identical to the file at the tag commit, because a
        scheduled run executes the workflow from that head commit;
      - the gate artifact holds a green summary for the source commit whose
        digest is the digest recorded in `dist-digest.txt`, and unexpired shard
        artifacts (`release-uat-trunk-<sha>-stage<N>-*`) exist for all three
        stages;
      - the run's wheel and sdist come from its `admitted-v<version>` artifact
        or, when that has expired (90 days), from the trunk
        `dist-<sha>-attempt-<n>` artifact, and reproduce that digest. The
        candidate version is read from those file names, not from a tag;
      - `uv.lock` differs between the two commits only in the `benchbox`
        package version line, with each side's version taken from its own
        release;
      - the wheel and sdist match the tag's admitted wheel and sdist member by
        member (`scripts/release_reuse_uat_evidence.py`): same file set and
        identical bytes, except the `RECORD` content, and lines that carry only
        the version: `Version:` in `METADATA` and `PKG-INFO`, the `__version__`
        assignment in `benchbox/__init__.py`, the `Current release:` line in
        `README.md`, `VERSION_MANAGEMENT.md` and the long description, and the
        `version` line of the sdist `pyproject.toml`. The row for the tag's
        version in `RELEASE_DATES` (`benchbox/core/results/release_history.py`)
        may be missing on one side, because `release-prep` adds it only for a
        final release; any other change to that file counts. The `dist-info` directory
        name and the sdist root directory are compared with the version
        normalized. The sdist `CHANGELOG.md` is not compared; it is
        documentation outside the wheel.

      A disqualified run is named in the summary with one of: not a trunk-uat
      event, not on `develop`, not `success`, no gate artifact, not an
      ancestor, guarded paths changed (with the file names), the
      `trunk-uat.yml` the run executed differs from the tag's, a stage job or
      workflow env changed, `uv.lock` changed beyond the version line, an
      expired artifact (named), a gate verdict that is not green or names
      another commit or digest, a distribution that differs (with the member
      names), or an error (with its type and message).
   2. For a final tag `vX.Y.Z`, the `release-v2.yml` push run of its newest
      release candidate `vX.Y.ZrcN` (newest run for that tag and commit): its
      `release-uat` job concluded `success`, its `release-uat-<rc tag>`
      artifact holds a green gate summary for the candidate commit and its
      admitted digest, unexpired shard artifacts exist for all three stages,
      and the same ancestry, guarded-path (without `trunk-uat.yml`), lock,
      distribution and equivalence conditions as above hold, with the
      distribution taken from the candidate run's `admitted-<rc tag>` artifact
      or the trunk `dist-<sha>-attempt-<n>` artifact.

   When a source wins, the stage jobs are skipped and the summary reads
   `reused trunk UAT run <id> for <sha>` (or `reused release candidate run of
   <tag> <id> for <sha>`). `release-uat` downloads that run's shard artifacts
   (`actions: read`, run id and token), runs `scripts/release_uat_evidence_check.py`
   and `make uat-gate-check` over them with the source's admitted digest, so
   the evidence is re-verified and not trusted, then runs
   `release_reuse_uat_evidence.py verify-gate`. That step checks that the
   resulting summary is green for the source commit and digest, and reads every
   shard's `cells.jsonl`: a cell that failed attempt 1 on an infrastructure
   signature and passed attempt 2 (`retry_outcome` `retry_passed`) is accepted;
   a failed attempt 2, a retry that never started, a missing signature or a
   second attempt without a retry record rejects the evidence. The job is red
   unless the stage jobs were skipped and the reuse job succeeded.
   `install-matrix` and `publish` are unchanged: `publish` still needs
   `release-uat` and `install-matrix`. Trunk evidence is kept 90 days (shards,
   gate); a release-candidate run's shard artifacts are kept 30 days.
4. The publish job waits for environment approval, re-checks the hosted tag
   object and peeled commit against the admission receipt
   (`scripts/release_tag_recheck.py`), stages only the verified files, attests
   their hashes, and publishes them to `test-pypi` or `pypi`.

Verify a published release with `gh attestation verify <file> --repo
BenchBox-dev/benchbox --signer-workflow
BenchBox-dev/benchbox/.github/workflows/release-v2.yml`. The repository name is
lowercase and `--signer-workflow` matches case-sensitively, so the mixed-case
`BenchBox-dev/BenchBox` form exits 1.

PyPI and TestPyPI trusted publishers are bound to the workflow file name, so
the owner must register `release-v2.yml` publishers before the first
rehearsal. Recovery from an expired or superseded artifact is a fresh
qualifying trunk artifact plus full downstream revalidation, never an
older-success fallback.
