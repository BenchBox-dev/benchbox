# Merge authority

`[MERGE-AUTHORITY-001]` in `AGENTS.md` is the authority. This note gives the
procedures and the reason for them.

## Why

On 2026-10-14 and 2026-10-15, agent sessions with broad goals such as "merge
all open PRs" or "take over and complete all work" merged two PRs the owner had
rejected or held. Later the same kind of session marked held drafts ready and
re-armed them. The holds existed only as prose in handoffs. The tooling refused
to arm a held PR, but the sessions used raw `gh` commands. Separately, agents
posted stand-in approvals under the owner's account before the reviewer had
reviewed the head.

All agents act through the owner's GitHub account, so GitHub cannot tell an
agent's action from the owner's. The controls below therefore combine one
server-side check with rules that are enforced by audit.

## Owner holds

An owner hold is the `no-auto-merge` label. Add draft status too while the
branch is incomplete.

- Apply a hold in the same turn the owner asks for it:

  ```bash
  gh pr merge <n> --disable-auto
  gh pr edit <n> --add-label no-auto-merge
  gh pr ready <n> --undo
  ```

- The required `hold` check (`.github/workflows/pr-hold.yml`) fails while the
  label is present, so a held PR cannot merge, even when armed or merged with a
  raw `gh pr merge`. It reads the PR's labels from the API on every run, a
  re-run included, never from the triggering event's payload. `make pr-arm` and
  `make pr-ready` also refuse it.
- The same `hold` check also fails when the current title needs a changelog
  fragment that the PR lacks, or when the PR's base branch differs from the one
  the newest CI run for the head was started against. A title or base edit starts
  no CI run. After a retarget, push the rebased head, or close and reopen the
  PR, then run `make pr-rerun PR=<n>` if an older failed check remains.
- It also fails while auto-merge is on for a PR that changes the results policy
  (`docs/internal/adr/adr-results-policy.md`). Turn it off with
  `gh pr merge <n> --disable-auto`, wait for the new `hold` run, and clear the
  old failure with `make pr-rerun PR=<n>`. `make pr-arm WAIT=<min>` never arms
  such a PR: it waits until every check has finished, optional ones included,
  and then merges it directly.
- Release a hold only when the owner names that PR in the current request.
  A goal such as "merge all open PRs", a handoff, a tracker item, or an earlier
  message is not a release. Remove the label and draft status with the same
  commands in reverse, then arm with `make pr-arm`.
- Releasing needs no new head. The `unlabeled` event starts a new `hold` run
  that passes. If `make pr-arm` still refuses a failed `hold` suite left from
  the labelled event, run `make pr-rerun PR=<n>`: that run re-checks the live
  labels, finds none, and passes, so the stale failure clears. While the label
  is present, a re-run fails again, which keeps the hold in force.
- Never merge with raw `gh pr merge`; use `make pr-arm`. When GitHub reports the
  PR is already mergeable ("clean status"), auto-merge cannot be enabled;
  `make pr-arm` then merges it itself after the same gates, with
  `gh pr merge --squash --match-head-commit <head>`, and reports `merged`.

## Stand-in approvals

A stand-in is the `Stand-in review: APPROVE <head SHA>` comment that the
required `review-gate` check accepts from an attester account. Post one only
when the owner names the PR and its head in the current request. Otherwise wait
for the review verdict, re-run it when a reviewer errors, and report a stalled
verdict to the owner in text, not as a blocking question, while you carry on
with other work.

When the `verdict / review` job fails before any reviewer ran (for example in
its "Prepare the review" step on a GitHub 5xx), no verdict is posted and none
will follow. Dispatch the review again for the same head with
`gh workflow run review-verdict.yml --ref develop -f pr=<number> -f head=<head SHA>`.
A failure before any reviewer ran does not count against the daily rerun
budget.

When the verdict says "review policy changed while queued", the review policy
changed on `develop` before the review started, so nothing was reviewed and
`review-gate` stays pending. The status says what to do:

- "Not reviewed yet … one automatic retry, then /review": wait. The next sweep
  (on a push to `develop` or the hourly schedule) starts one replacement review
  of the same head. The held run is red.
- "Not reviewed … /review retries": no retry is coming, so comment `/review` on
  the pull request. The held run can be green. This happens when the
  replacement was held too, when the review was started by a `/review` comment
  or by a dispatch without `head`, or when the head already had a result.

The comment body must be exactly `Stand-in review: APPROVE <40-character
head SHA>` and nothing else: no fences, quotes, prefixes, or extra findings
text. The checker matches the whole comment, so any extra text voids the
stand-in.

Quote the owner's instruction in a separate comment posted before the stand-in,
naming the PR, the head, and the review findings the stand-in covers. The merge
digest links each stand-in to the nearest preceding `Owner instruction` comment.

A stand-in covers absence, an oversize brief, a refusal, or a head held because
a review was edited. It does not cover open findings: `review-gate`
rejects a stand-in on a head whose latest decisive `review-verdict` status is
SHIP WITH FIXES. Fix the findings, or dispute them with a `Dispute:` thread
reply carrying file:line counter-evidence. Two dispute rounds per patch are
re-judged without using the rerun budget. A finding the reviewer maintains in
both rounds is escalated, and the gate's waiting message names the owner action.

A stand-in comment makes `review-gate` re-evaluate the head at once. To
withdraw a stand-in, edit or delete it: the checker accepts only a comment
that was never edited, and both actions re-run `review-gate`, which then fails
the head again. Other comment edits and deletions do not run the gate.
Resolving a review thread starts no workflow run and needs no
`review-gate` refresh: `review-gate` does not read threads, and the ruleset's
required thread resolution blocks the merge while one is open. `make pr-arm`
and `make pr-arm-remote` dispatch nothing and refuse to arm a head whose fresh
gate evaluation does not pass. For a PR that is already armed whose gate is
stale, run `gh workflow run review-gate.yml --ref develop -f pr=<number>` (or
wait for the hourly sweep) and merge only after `review-gate` passes on the
current head.

If `review-first` failed on a blocked review and the same head now passes
`review-gate`, check the PR head and base again. For an unchanged `develop`
PR use `make pr-rerun PR=<n>` and verify the skipped jobs run and `core`
passes. A new head or a retargeted PR needs fresh CI, not a replay of the
old run. The helper does not cover release bases; verify the current head,
base and run independently before rerunning failed jobs there.

To refresh the gate, dispatch it; `make pr-rerun` re-runs CI and does not
refresh `review-gate`. Withhold readiness before withdrawing accepted review
evidence, such as deleting a stand-in comment: leave the PR unarmed, withdraw
the evidence, dispatch the gate, and observe the new result on the current head
before treating the PR as ready.

Provider loss does not call for a stand-in or any relaxation. While at least
one provider is served, reviews continue on the substitutes in the trusted
config and say `degraded: <provider>`; the gate is unchanged. A stand-in
applies only when no reviewer can run at all (every provider lost), in which
case the review stays pending and the owner names the PR and head. See
[`review-gateway-host.md`](../internal/review-gateway-host.md#losing-or-removing-a-provider).
When reviewers come back absent, diagnose with that runbook's
[Troubleshooting](../internal/review-gateway-host.md#troubleshooting) section.
Never edit the OMP credential store (`~/.omp/agent/agent.db`) or re-enable a
provider the owner disabled; the owner's `disabled-providers` file decides.

## Owner adjudication

The owner resolves an escalated finding, or a finding carried as a claimed prior
from the local findings record, with a top-level PR comment that is
exactly `Review adjudication: WITHDRAW D<n> - <reason>` or `Review adjudication:
MAINTAIN D<n> - <reason>`, posted from an attester account after the latest
review of the current head and never edited. The comment re-runs the
verdict workflow without a reviewer: `WITHDRAW` stops the finding blocking,
`MAINTAIN` closes the dispute and keeps the finding open until a fix lands. A
comment that cannot apply is named, with its reason, in the gate's blocked message.

Post an adjudication only when the owner names the PR, the head, the finding and
the decision in the current request. Quote that instruction first in a separate
`Owner instruction` comment. Agents share the owner's account, so the check is
audit-only, as for a stand-in: the merge digest lists every adjudication,
including one whose comment was edited or deleted (read from the review's own
record), and flags one with no preceding `Owner instruction` comment.

## Retry backoff reset

A reviewer outage plus the doubling retry backoff can hold a verdict for hours,
and a manual `/review` is refused inside it. The owner can clear it for
one pull request head with `make review-backoff-reset PR=<number>
HEAD=<40-character head SHA> REASON='<why>'`. Run it only when the owner names
the PR and its head in the current request. Post a separate `Owner instruction`
comment that names the head first, as for a stand-in; the target refuses
without it, refuses when the head is not the PR's current head, and refuses any
account that is not an attester. It posts `Review backoff reset: <head SHA>`
and the reason on the PR. The next retry on that head, whether from the plan or
the sweep, ignores the backoff and the daily retry budget once, and only when
the head's recorded result is a pending reviewer-outage result; a decisive
verdict is never re-rolled by a reset, and the recorded retries stay counted so
no extra budget is granted. The first later run that started and was not
skipped or cancelled spends the reset whether or not it records a result; a
run still waiting in the queue does not. To withdraw the reset, edit or delete
the comment.

## Fix-forward authorization

While `develop` is red and its culprit is not reverted, `make pr-arm` refuses every
PR except the revert of the streak's first red commit. When the right repair is a
fix-forward instead, the owner's account posts one PR comment that the arm gate
accepts. Post it only when the owner names the PR and its head in the current
request. A goal such as "fix develop", a handoff, a tracker item, or an earlier
message is not an authorization.

The comment body must be exactly `Fix-forward authorized: <40-character head SHA>
for trunk run <run databaseId>` and nothing else: no fences, quotes, prefixes, or
extra text. The SHA is the PR's current head. The run is the first red `trunk.yml`
run of the current streak, the one `make trunk-status` names, and it must have
completed before the comment is posted. Quote the owner's instruction in a separate
`Owner instruction` comment posted first, as for a stand-in.

The gate accepts the comment only from an allowlisted owner login, with user type
`User`, never edited, naming the current head and that run. A new push voids it, so
post it after the last push. To withdraw it, edit or delete it.

The gate also requires the PR to share at least one path with the red streak (the
first-parent `develop` commits from the first red run's commit to the tip), read from the `develop` of the judged repository, and refuses when either list cannot be
read. The comment can still be self-posted, the same trust model as a stand-in. The
path rule narrows which PRs qualify but does not bound what a PR changes: a shared
file such as the `Makefile` satisfies it. The owner's instruction in the current
request is the control.

When the failure comes from outside the streak's changes (for example, a date-driven
expiry that turns tests red with no code change), the owner's comment ends with
`; cause outside the red streak`, and the path rule is skipped:
`Fix-forward authorized: <40-character head SHA> for trunk run <run databaseId>; cause outside the red streak`.
Post it only when the owner names the PR, its head and the outside cause in the
current request; every other rule above still applies.

The authorization lifts only the red-trunk refusal. Required checks, `review-gate`,
review-thread resolution and owner holds still apply. While `develop` has been red
for more than 30 minutes, `make pr-open` opens the PR as a draft and prints that
arming needs this authorization; mark it ready (`gh pr ready <n>`) after the
authorization lands, then arm with `make pr-arm`.

## Arm outcomes and waiting

`make pr-arm` ends with one line, `pr-arm: outcome: <kind>: <detail>`:

| Kind | Meaning | Exit |
|---|---|---|
| `armed` | Auto-merge is enabled for the exact head | 0 |
| `merged` | The PR was already mergeable, so GitHub refused auto-merge; every gate had passed and `make pr-arm` merged the exact head directly | 0 |
| `waiting` | Every reason is a check that has not finished: the full CI run or the `core` job that records the fast-duration verdict. A newer CI run on the same head is also `waiting`. With `WAIT`, a review verdict that is still pending for this head also counts. For a PR that changes the results policy, every other check counts too | 2 |
| `refused` | Anything else: a hold, an unresolved review thread (outdated ones count, and each is named, because the ruleset requires every conversation to be resolved), a failed required check, a failing review verdict or one that waits for the owner, a red trunk, a head mismatch. Without `WAIT`, a pending review verdict is also `refused` | 2; 1 when live state could not be read; the `gh` exit code when the merge command itself fails |
| `conflict` | The PR conflicts with its base (`mergeable` is `CONFLICTING` or `mergeStateStatus` is `DIRTY`). GitHub does not start the `pull_request` CI run for a conflicting PR, so nothing would ever finish; the outcome names the recovery: merge or rebase `origin/<base>` into the branch, push, run `make pr-arm` again | 3 |
| `transient` | A read failed in a way that is expected to pass: a GitHub rate limit (403 or 429 with rate-limit text or `Retry-After`), an HTTP 5xx, a network timeout such as `TLS handshake timeout`, or a tracker read with `unparseable output`. The outcome names the cause; for a rate limit, with `WAIT`, it also names the reset time | 4 |

`waiting` and `refused` usually both exit 2; read the outcome line, not the exit
code, to tell them apart. `conflict` and `transient` have their own exit codes (3
and 4). A PR whose `mergeable` is still `UNKNOWN` is `waiting` until GitHub has
computed it; an unreadable `mergeable` value is `refused`.

`make pr-arm WAIT=<minutes>` (1 to 120) is the supported way to wait, and it can
be started right after a push. While the outcome is `waiting` it checks again
every 3 minutes, and it runs the red-trunk check
(`scripts/trunk_revert.py arm-gate`) before each new check. It stops at once on
`armed`, `refused` or `conflict`: a verdict that comes back with findings ends the
wait, and a conflicting PR is reported on the first check without waiting. A
`transient` outcome does not end the wait: it pauses with a bounded backoff (30 s,
doubling, capped at 3 minutes; for a rate limit, until the reset reported by
`gh api rate_limit`, never past the end of `WAIT`) and reads everything again.
Nothing is armed from a read that failed: an unreadable trunk, review verdict,
mergeable state or tracker state never arms, and other 4xx errors are not retried
but end as `refused`. When the time runs out it prints the last `waiting` or
`transient` outcome with `(WAIT=<minutes> expired)`, and a `transient` one exits 4.
It never re-runs a job, rebases, or changes a hold.
Reads that fail transiently are first retried inside the read itself by
`scripts/gh_transient.py` (three retries with 5, 15 and 45 s backoff for server
errors and network timeouts, a sleep to the reset that `gh api rate_limit`
reports for rate limits), bounded by the `WAIT` budget (90 s without `WAIT`) and
never extending it. This covers the artifact download of the fast-duration
verdict and the ruleset read. Only idempotent reads are retried; 401, 404 and
other 403 fail at once, and a read that still fails is never a pass: it ends as a
`transient` outcome, as described above. `make pr-open` refuses without pushing
when the local review could not look up the pull request because of a transient
GitHub failure, and prints the cause with the reset or retry guidance instead of
opening a draft as if the review were unavailable.
Do not write a polling loop around `make pr-arm`.

### After arming: no polling, one wait command for the rest

An armed PR needs no polling: GitHub merges it when the required checks pass,
and re-arming is never needed unless a check fails or the head changes. When a
step needs the result (the merge commit of a merged PR, or the conclusion of the
`trunk.yml` run on that commit), use the wait modes of `make pr-status` and `make trunk-status`, never a hand-written
`gh pr view` or `gh run list` loop; every such loop spends the account's shared
5,000 requests an hour.

| Command | Waits until |
| --- | --- |
| `make pr-status PR=<n> FOR=merged` | the PR is merged (a PR closed without merging ends it as an error) |
| `make pr-status PR=<n> FOR=closed` | the PR is merged or closed |
| `make trunk-status SHA=<40-hex sha> FOR=completed` | the `trunk.yml` run on that commit has completed, whatever its conclusion |

Without `FOR`, both targets behave as before. `WAIT=<minutes>` (1 to 120, default 30) bounds the wait; it checks every 3
minutes. A 403 or 429 rate limit and an HTTP 5xx are backed off inside `WAIT`
with the same helper `make pr-arm` uses. The last stdout line is machine-readable:
`gh-wait: state=<state> target=<pr:N|trunk:SHA> sha=<sha> conclusion=<value>`,
with `state` one of `merged`, `closed`, `completed`, `timeout`, `transient` or
`error`; for a merged PR `sha` is the merge commit, for a trunk run `conclusion`
is the run's conclusion. Exit 0 means the state was reached; 1 an error or a PR
closed without merging; 2 the wait expired; 4 GitHub stayed unreadable.

The GitHub reads in the wait modes, in the trunk checks and in the cycles of
`make pr-arm WAIT=` that only keep waiting send the ETag back as
`If-None-Match` (`scripts/gh_conditional.py`); an answer of 304 Not Modified
reuses the body read earlier in the same process and does not count against the
rate limit. A cached read only ever keeps a wait going: the read that decides
whether to arm, and the trunk check before it, are always fresh.

## Stale base guard

The `develop` ruleset does not require branches to be up to date, so a PR can
be green on a base that no longer matches `develop`. Two PRs that each pass
on their own base can then break `develop` together when they merge minutes
apart. Before arming, `make pr-arm`, `make pr-arm-remote`,
`make pr-landing-remote ACTION=ready` and the evidence-backed `make pr-ready`
read the commit the newest `CI` run for the head really tested, and refuse when
it lacks a `develop` commit that changed a file the PR also changes. The refusal
names each missing commit and its files. The way out is `make pr-refresh`,
`make pr-preflight` and `make pr-open`, in that order, then arm the new head:
`make pr-refresh` merges `develop` but stops before the push, because the merged
tree has no preflight receipt yet. Resolve any merge conflict by hand first.
The four commands share this guard but differ in what surrounds it:

| Command | Guard says `waiting` | Failed result from an older `CI` run | Required checks still pending on the first `CI` run |
|---|---|---|---|
| `make pr-arm` | reports `waiting` | ignored | can arm once `core` has uploaded its duration verdict |
| `make pr-arm-remote`, `make pr-landing-remote ACTION=ready` | refuses | can still refuse | can arm once `core` has uploaded its duration verdict |
| `make pr-ready` with evidence | refuses | can still refuse | refuses until every check the evidence requires succeeds |

- The tested commit is the one the run lists in `referenced_workflows` for
  `refs/pull/<n>/merge`. The start time of a run proves nothing: GitHub can build
  a new run, also after a close and reopen, on an older `develop`.
- Local Git compares that merge with the current `develop`, commit by commit, so
  a change that a later commit reverts still counts, and a renamed file counts
  under both names. Missing commits are fetched from `origin`.
- It refuses when the run names no single tested commit, when that commit is not
  a merge of `develop` with the PR head, or when local Git cannot get a commit or
  trace the history between them. In a shallow clone, run
  `git fetch --unshallow origin`.
- When a head has more than one `CI` run, the guard passes only when every
  required check has the conclusion `success` in the newest one. Anything else
  there, `skipped` and `neutral` included, is `waiting` while that run is
  unfinished and `refused` once it has ended. A success from an older `CI` run
  never counts. Advisory jobs may still be running. After a reopen, the guard
  says `waiting` until the new run is listed.
- The required checks come from the branch ruleset. One that only another
  workflow or a commit status reports on this head (`hold`, `review-gate`,
  `verify`, `release-v2 probe`) is judged as before; `verify` is normally
  `skipped`, because it runs only for seed corpus branches.
- The first `CI` run on a head has no older successes that GitHub could count, so
  the guard does not wait for pending required checks.

A head with no recorded `CI` run is refused, because its tested base cannot be
established. The guard compares file names only. It does not see two PRs that
clash through an import or a merge that lands after arming. Trunk tests catch
those after the merge, and `make trunk-revert` reverts them; the revert is not
automatic.

## Stale failed check suites

`gh pr checks --required` shows one result per check name, so a superseded
failed run hides behind a newer success. GitHub's merge rollup still counts the
failed suite, and the PR stays `BLOCKED` with every listed check green. This
happened to #3264 and #3319 (`review` runs from `synchronize` and
`pull_request_review` events), and to eight PRs on 2026-10-12.

- Read per-suite state, never the deduplicated list: for each required check
  name, `gh api "repos/<owner>/<repo>/commits/<sha>/check-runs?filter=latest&per_page=100" --paginate`
  returns the latest run of every check suite, each with its `check_suite.id`
  and the Actions run in `details_url`. The required names come from
  `gh api repos/<owner>/<repo>/rules/branches/develop`.
- A cancelled suite superseded by a newer success does not block the merge:
  the superseded run is one that a newer run of the same workflow replaced
  (for example `pr-hold` on a `synchronize` followed by an `edited` event). The
  PR shows `mergeStateStatus` `UNSTABLE`, not `BLOCKED`, with the required check
  satisfied, even though `statusCheckRollup.state` reads FAILURE. The tooling
  lists only superseded suites that ended in a failure.
- `make pr-arm` refuses a PR whose required check has a failed suite behind a
  newer success and prints the suite and run URL. It does not read suites of
  `CI` runs that a newer `CI` run replaced. `scripts/pr_landing.py`
  live verification and `make pr-landing-remote` report the failed suite
  instead of the newest result for that name. The green-but-unmerged sweep
  lists these PRs in its digest and never counts them as green.
- `make pr-arm` and `make pr-arm-remote` refuse until the `core` job has uploaded
  the fast-duration verdict for the exact head. A missing verdict names the
  pending job; if `core` already ended without one, the refusal names
  `make pr-rerun PR=<n>`. A failed lookup or download, an unreadable verdict and
  a verdict not bound to the head also refuse. Only a `pass`, `neutral` or
  `not-applicable` verdict arms; a `rejected`, unknown or field-less verdict
  refuses, and a `would-block` verdict refuses unless the PR updates the
  baseline. PRs where no fast-tier tests ran upload a `not-applicable` verdict.
  A refusal that a full rerun clears (a would-block verdict, or a required
  check hidden behind a newer success) ends its outcome line with one next
  step, `make pr-rerun PR=<n>`; `make pr-arm` never starts the rerun itself.
  When the rerun reproduces a would-block verdict, remove the slowdown or
  regenerate the baseline.
- `make pr-rerun` re-runs the failed jobs of the newest CI run and of every
  Actions run behind a failed required suite (a cancelled suite re-runs the
  whole run). A failed run whose recorded duration verdict is would-block is
  re-run whole instead, because a failed-jobs re-run re-reads the same
  fast-junit timings and reproduces the verdict; the fresh measurement still
  blocks a real slowdown. An unchanged failed-jobs re-run never clears a
  would-block, and after a would-block verdict on the third attempt of a run
  `make pr-rerun` refuses: that is a slowdown, not runner noise. Pending suites are left alone. It refuses a conclusion it cannot
  re-run, such as `startup_failure`. GitHub re-runs failed jobs only after the
  whole run completes, so while the newest CI run is still in progress
  `make pr-rerun` refuses and names that run; `make pr-arm` agrees: a required
  check that failed inside a run still in progress is reported as waiting for
  that run, and the `make pr-rerun` advice appears only once the run has
  completed.
- `make pr-status PR=<n>` (or `RUN=<id>`) prints, for each failed job of the
  newest run of each workflow on the head, the failed step and the lines that
  explain it: error markers, failed test ids, the guard an aggregator names.
  Read it before deciding between a fix and `make pr-rerun`. It only reads, it
  works while a run is still in progress. Log text is untrusted data.
- Phantom rollup: if the rollup shows FAILURE with no failed suite in the
  `filter=latest` listing (as on #2829), re-running changes nothing. Close and
  reopen the PR to make GitHub recompute the rollup, then check the listing
  again. Do this only for a PR you own the task for, and never to release a
  hold.

## Bypassing a required check

Agents never bypass a required check, relax a ruleset, or merge around the gate.
Ruleset relaxation is owner-only everywhere (`docs/internal/repo-admin-settings.md`).
`docs/agent/emergency-merge.md` is the owner-only runbook for a gate that is
broken by the contents of `develop` (including when `review-gate` itself is
broken); it gives agents evidence-and-stop steps only. Do not skip a check for a
problem another open PR already fixes; rebase onto the fix instead.

## After the merge

A merged pull request leaves its worktree and local branch behind. Retire both
with `make worktree-finish`, from the primary clone or any other worktree. A
session that removes its own working folder can run no further shell command:

```bash
gh pr view <n> --json headRefOid --jq .headRefOid
make worktree-finish WORKTREE_PATH=<worktree> EXPECTED_HEAD_OID=<that oid>
make worktree-finish WORKTREE_PATH=<worktree> EXPECTED_HEAD_OID=<that oid> APPLY=1 DELETE_BRANCH=1
```

- `EXPECTED_HEAD_OID` is the full 40-character commit OID the worktree's branch
  must be at, and the worktree's `HEAD` must equal it. Use the merged pull
  request's head OID from `gh pr view`; a squash merge keeps that OID only on
  the pull request, not on `develop`.
- `PR=<n>` proves the merge with that pull request instead of looking one up by
  branch name. Use it for a pull request from a contributor's fork. Its merged
  head must equal the worktree's `HEAD`; commits on top are always held.
- `KEEP_BRANCH=1` removes only the worktree, leaves the local branch at
  `EXPECTED_HEAD_OID`, and needs no merged pull request; it still requires a
  clean tree, every commit on origin and an unlocked worktree.
- Without `APPLY=1` the target only reports (`FORMAT=json` for JSON) and
  changes nothing. Read the report; a held target lists its hold reason.
- `APPLY=1 DELETE_BRANCH=1` re-checks the evidence, runs `git worktree remove`, then deletes
  the local branch only if it is still at `EXPECTED_HEAD_OID`. If the branch
  moved, nothing is changed. It never touches the remote branch.
- It deletes only a clean, attached, unlocked, registered worktree that
  `make worktree-create` set up and that is not bound to an external
  controller. The branch needs a merged pull request into `develop`,
  `release`, a release line, or the retired `published-results` archive
  (pull requests merged before its retirement) whose merge-time head is the
  expected OID
  (or whose later commits are all integrated) and whose merge commit is in the
  base branch. Anything else is refused with a hold reason, and `APPLY=1` then
  exits without changing anything.
- A live sibling session holds the worktree even in the same process.
  Hand off ownership through preflight, not a retirement command
  (`docs/agent/handoffs.md`). Releasing a claim does not establish idleness.
- Before deleting a local branch, preserve history not already protected by
  a stable branch, tag or recovery ref under `refs/benchbox/recovery/<oid>`.
  To recover, inspect `git for-each-ref refs/benchbox/recovery` and create a
  new branch at the desired commit. These refs are local, not an off-disk backup.
  WIP tips and `rescue/` branches stay in place.
- Finish, reap, explicit removal and batch cleanup hold a checkout with an
  active Git operation, unreadable ownership, commits that no branch or tag
  keeps, or unknown ignored data. A cache directory name alone is not enough:
  an ignored file must match a known generated file or its recorded hash.
  Preserve unexpected files outside the checkout before retrying. A failed
  Git removal can leave files behind after unregistering the worktree; check
  registration, directory and branch separately.
- `make worktree-remove` removes the worktree but keeps the local branch.
- A batch leader uses `make batch-finish` instead. It applies this finish to
  the integration worktree only; member worktrees and branches follow its own
  rules, which can also delete a member's remote branch
  (`batch-feature-delivery.md`).
- Never delete a branch with `git branch -D`, and never run `git worktree
  prune` or `git gc`, to get around a hold. Fix the cause or stop and report.
- First report your own worktree as finished, retained for a stated use, or
  held with the reason. Move the shell and any other processes outside it
  before finishing. Use a separate checkout supporting `make worktree-reap-idle`.
  Older Makefiles can ignore `IDLE=1` and delete branches instead. Stop if
  the target is absent, including in a session started before the change.
- Preview with `make worktree-reap-idle`. `make worktree-reap-idle APPLY=1`
  removes idle worktrees, merged or not, and
  keeps every branch. The owner approved this as routine on 2027-01-01 (decision
  6 in `items/worktree-retention-triage-20261231.json` on the public
  `todo-state` branch): run it at close-out without asking. It removes a worktree only when its owning session has ended, no
  process is working in it, it is unlocked, on a branch and clean, and its
  ignored files are all ones the tooling regenerates. Batch worktrees are left
  to their leader. Never work around a hold. To continue from a kept branch, run
  `make worktree-create BRANCH=<new branch> BASE=<kept branch>`, which gives a
  managed worktree.
- `make worktree-reap APPLY=1 DELETE_BRANCH=1` and `make branch-prune-merged` delete
  branches as well. Run them with effect only when the owner approved bulk
  cleanup in the task that does it.
