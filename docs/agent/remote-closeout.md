# Remote close-out

`[REMOTE-CLOSEOUT-001]` in `AGENTS.md` is the authority. This note defines the
narrow exception it makes to the read-only primary clone, the reviewer record
that gates it, and the PRs it never applies to. The checkout-free path also
needs the builder to open its own PR. Until `make pr-open` works in cloud
sessions, every PR closes out from a linked worktree as
`docs/agent/cloud-builder.md` describes; the `make pr-arm-remote` and
`make pr-landing-remote` targets below already exist.

## Why

When a cloud session builds a change, the local session only needs to judge it
and arm it. Creating a linked worktree for that leaves a worktree and a branch
behind for every PR, and they pile up faster than anyone removes them.
Close-out needs Git objects and GitHub calls, not a checkout, so the closer can
work from the primary clone as long as nothing it does changes local state
that another session depends on.

## Scope

The exception covers only a branch that a cloud builder session pushed under
`docs/agent/cloud-builder.md`, closed out by a local session (the closer). A
branch built in a local worktree closes out from that worktree, where
`make pr-arm` can check for uncommitted and unpushed work.

These PRs are ineligible and close out from a linked worktree:

- feature-mode and batch PRs, because their member and final-tree evidence is
  checked against a local checkout;
- stacked PRs, top or bottom, because the closer cannot see the parent's
  rebase state;
- PRs that touch soundness paths, which close out under the existing
  soundness rules in `AGENTS.md`.

## What the closer may do

In the primary clone, the closer may:

- fetch a PR head without tags, maintenance, or a new ref, then confirm it is
  the head GitHub reports and use only that full SHA afterwards:

  ```bash
  gh pr view <n> --json headRefOid --jq .headRefOid
  git -c gc.auto=0 -c maintenance.auto=false fetch --no-tags origin refs/pull/<n>/head
  git rev-parse FETCH_HEAD
  ```

  Stop if the two SHAs differ. Never rely on `FETCH_HEAD` after that, because
  another fetch overwrites it;
- fetch `develop` with the same `git -c` and `--no-tags` options;
- read the fetched objects with commands such as `git diff`, `git merge-base`,
  and `git show`;
- run these targets, which store their records under `~/.benchbox/reviews/`
  and change no repository file, local branch, or config:
  `make pr-arm-remote` and `make pr-landing-remote ACTION=<action>`, where
  `<action>` is `bind`, `manifest`, `review`, `record`, `withdraw`, or `ready`.

It never checks out a change, edits a working-tree file, creates or moves a
local branch, changes local Git config, commits, pushes, or arms with a raw
`gh pr merge`. Any other action follows the worktree rules in `AGENTS.md`.

## Reviewer record

A reviewer is a fresh, read-only context that the closer starts: a subagent,
a workflow, or a separate CLI run, from a different model family than the
builder where possible. It reads the change from the fetched objects at a
pinned base and head, reviews it against the item's acceptance criteria and the
repository rules, and returns a record to the closer. It writes nothing to
GitHub.

Codex is the default reviewer. Claude is the fallback when Codex reports a usage
limit, or the selected reviewer with `REVIEWER=claude`. A Claude review is less
independent when the builder is also Claude-family. The closer discloses the
reviewer's family when arming; this is not another owner-approval condition.

The record contains:

| Field | Meaning |
|---|---|
| PR number, head branch, PR node ID | The PR the record is for |
| Base SHA | Merge-base of the head with `origin/develop` |
| Head SHA | The commit reviewed |
| Manifest digest | SHA-256 of `git diff --raw --no-renames --no-abbrev <base> <head>` |
| Findings | Each with location, reasoning, and severity |
| Disposition | `approve` or `changes-requested` |
| Reviewer | Model and family-prefixed run ID |

The closer stores each record, with its observation of the PR's labels, draft
state, and threads, under `~/.benchbox/reviews/`, outside the repository. The
record is a gate artifact for one head, not session state, so
`[SESSION-STATE-001]` does not move it into the tracker. Findings that need
work beyond the PR go to a tracker item as usual.

The closer publishes the findings as PR review threads that say in plain text
that they come from the independent reviewer, with no footer and no model ID.
It accepts only a record from a reviewer it started. A PR comment is never a
record: every actor posts through the owner's account, so GitHub cannot show
who wrote it.

The record is the closer's own attestation. Any session with the owner's
filesystem could write one, so it is enforced by audit, like the rules in
`docs/agent/merge-authority.md`. Arming never replaces the required checks:
`hold`, `review-gate`, and CI still decide whether the PR merges.

## Binding and storing records

When the builder's report first names the PR, the closer binds it:

```bash
make pr-landing-remote ACTION=bind PR=<n> BRANCH=<head branch> ITEM=<tracker item>
```

`ITEM` is optional. The binding stores the PR number, the head branch, the node
ID GitHub reports, and the item, and it never changes afterwards.

`make pr-landing-remote ACTION=manifest PR=<n> HEAD=<sha>` fetches as above and prints
the base SHA and manifest digest. The reviewer takes both from this target
rather than computing them itself. The digest is the SHA-256 of the exact
output of `git diff --raw --no-renames --no-abbrev <base> <head>`, whose full
blob IDs do not depend on `core.abbrev`.

The reviewer returns its record as a JSON object with exactly these fields:
`pr_number`, `head_branch`, `pr_node_id`, `base_sha`, `head_sha`,
`manifest_digest`, `findings` (a list of objects with exactly `location`,
`reasoning`, and `severity`), `disposition`, and `reviewer` (an object with
exactly `model` and `run_id`).

The `reviewer` field keeps that exact two-field shape. Runs started by the
review target prefix `run_id` with `openai:` or `anthropic:` so the backend is
unambiguous even when the selected model is an alias. Older and manually
supplied records without either prefix have an unknown family.

The closer publishes the findings, then stores the record with the head the
builder's latest report names:

```bash
make pr-landing-remote ACTION=record PR=<n> RECORD=<record.json> BUILDER_HEAD=<sha>
```

The target refuses a record with a missing or unknown field, a SHA that is not
full and lowercase, another disposition, or a PR identity that differs from the
binding. It adds the closer's observation of the live labels, draft state, and
review threads, which is why the findings are published first.

Each PR has one file, `~/.benchbox/reviews/<owner>/<name>/pr-<n>.json`, where
`BENCHBOX_REVIEWS_DIR` replaces `~/.benchbox/reviews` when set. It holds the
binding, every record in the order stored, the open withdrawal if there is one,
and every arm. An arm that condition 7 allowed only because the owner explained
a change stores the owner's statement, passed as
`OWNER_EXPLAINED="<statement>"`.

## Review run

`make pr-landing-remote ACTION=review PR=<n> HEAD=<sha> BUILDER_HEAD=<sha>` starts
the reviewer, builds its record, stores it as `ACTION=record` does,
and publishes the findings. `REVIEWER=codex` is the default. `MODEL=<model>`
picks that backend's model: otherwise Codex uses its configuration and Claude
uses `sonnet`. `REVIEWER=claude` starts Claude directly. A failed Codex run falls
back once to Claude `sonnet` only when a Codex error event reports a usage
limit, ignoring case. Output text that merely mentions a usage limit, and every
other Codex failure, refuses without a fallback.
`DRY_RUN=1` prints the record and creates, publishes, and stores nothing, so it
needs no `BUILDER_HEAD`. Temporary review inputs are still prepared and removed.
`make pr-landing-remote ACTION=review PR=<n> RESUME=1` runs no reviewer: it only
finishes the publication steps an earlier run left pending.

The target needs a binding. It fetches and pins the base, head, and digest as
the manifest target does, and refuses if the live head is not `HEAD`. It makes a
private directory outside the repository, `/tmp`, and `/var/tmp`: in the system
temporary directory, or in `~/.benchbox/review-runs/` when that is under `/tmp`
or `/var/tmp`; `BENCHBOX_REVIEW_RUNS_DIR` replaces that choice when set. There
it writes the head tree from
`git ls-tree` and `git cat-file`, so `.gitattributes` export rules cannot hide
or rewrite a file, and checks every blob against its ID. Symlinks that point
outside the tree are left out and listed. Beside the tree it writes the diff,
the raw manifest, the PR title and body, the bound item's description and
acceptance criteria, `AGENTS.md` and `docs/agent/` as they stand at the base,
and the blocking findings from earlier reviews that are still open. The rules
come from the base so that a change cannot rewrite the standard it is judged
by. The prompt is `scripts/remote_review_prompt.txt`.

Codex runs through `codex exec`, without the user's Codex configuration,
MCP servers, hooks, memories, plugins, or rules, with a copy of the Codex login
in a temporary home and only `PATH`, `HOME`, `CODEX_HOME`, and `LANG` in its
environment. Its sandbox can read the head tree, the review inputs, and the
system files that commands need to run, and nothing else: not `/tmp`,
`/var/tmp`, or any home directory. It can write nowhere and has no network.

Claude runs through `claude -p` with `--safe-mode`, `--restricted`, and only
`Read`, `Glob`, and `Grep` available. Its working directory is the input
directory, and `--add-dir` adds only the head tree. Restricted mode confines
all file tools to those two directories, including reads through symlinks.
No shell, write, web, network, agent, or skill tool is available. Safe mode,
empty setting sources, disabled slash commands, and strict empty MCP
configuration prevent user and head-tree settings, hooks, memory, CLAUDE.md,
custom agents, skills, and plugins from loading. Session persistence and Chrome
integration are disabled. Built-in agent names may still appear in CLI
metadata, but there is no agent tool to invoke them.

Claude receives only `PATH`, `HOME`, and `LANG`, with an isolated home and
configuration directory outside the readable roots. The target stages the
OAuth login, without its refresh token, from the existing `.credentials.json`
or, on macOS, the `Claude Code-credentials` keychain entry into a private
credentials file; an expired login refuses before launch. The
refresh token is never staged, so a review cannot rotate or invalidate the
user's real login. The model cannot read this file. It does not receive API
keys, other environment credentials, MCP logins, or the user's configuration.
`--bare` is not used because it disables the existing subscription login. The
installed CLI must support all isolation flags or the target refuses to run it.

The review store is not locked while either reviewer runs, so
`make pr-landing-remote ACTION=withdraw` is never kept waiting; the target then waits
up to three minutes for the lock. A run that exceeds an hour is killed
with its process group. The target deletes the temporary directory afterwards.
For Codex it first copies back a login refreshed during the run if the original
is unchanged and not a symlink.

Each finding has a `path:line` location in the head version, its reasoning, and
a severity of Critical, Required, or Nit. The target computes the disposition:
`approve` only when there is no new Critical or Required finding and no earlier
one is still open. Under the store lock it checks again that the binding, the
open findings, and the live head are unchanged and that the PR was not armed
while the reviewer ran, which needs a withdrawal first. It then stores the record, and
only then publishes, so the latest record is always the newest review. It posts the
findings as one review, with Critical and Required findings inline where the
line is in the diff, and the rest and every Nit in the review body; if GitHub
refuses an inline comment, the comments move into the body. On a re-review the
reviewer marks each earlier finding fixed or open, and the target resolves only
the threads of findings marked fixed. The PR's file keeps each blocking finding
with its thread ID, and each run's reviewer version, prompt digest, and publication
steps. Until every step is done the record is unpublished and
`make pr-arm-remote` refuses it. The next run, or `RESUME=1`, finishes the
steps first, finding an already posted review by its hidden marker instead of
posting it again. A step that can never succeed, because the thread was deleted
or GitHub refuses the review even without inline comments, is marked abandoned,
and its record stays unpublished until a new review replaces it.
`make pr-landing-remote ACTION=record` refuses an `approve` record while a blocking
finding is open.

## Arm conditions

`make pr-arm-remote PR=<n> HEAD=<sha>` arms only when all of these hold at arm
time, and refuses otherwise:

1. The PR is eligible: its head is a branch of this repository, not a fork; it
   is not a feature-mode, batch, or stacked PR; and the fetched `base..head`
   diff touches no soundness path.
2. The PR number, head branch, and node ID match the values the closer
   recorded when the builder's report first named the PR. The builder opens
   the PR from its session with `make pr-open`.
3. The live PR head equals `HEAD`, which equals the head of the latest stored
   record for the PR, and that record's disposition is `approve`.
4. After a fresh fetch, the recomputed merge-base and manifest digest match the
   record. The REST compare API lists at most 300 files, so it is never used as
   proof.
5. The builder's latest report names the same head and no push followed it.
   This is an assertion, not evidence: no remote check can see unpushed
   builder work.
6. The PR has no `no-auto-merge` label, is not draft, targets `develop`, has no
   requested changes or unresolved threads (outdated ones included), and has no failing required check.
   The fast-duration verdict for the exact head must also be present and readable;
   until `core` uploads it the arm refuses.
7. Labels, draft state, and thread state match the observation stored with the
   record, or the owner has explained the change in the current request.
8. The newest `CI` run for the head passes the stale base guard that
   `make pr-arm` applies (`docs/agent/merge-authority.md`).

Before arming, the target prints the reviewer's family, model, and run ID. It
flags an `anthropic:` run as less independent for Claude-built code, without
adding a refusal or requiring `OWNER_EXPLAINED` for the reviewer's family.

It then arms pinned to `HEAD`, as `make pr-arm` does, and the closer monitors
the PR to merge under `[WRITE-CLOSEOUT-001]`.

## Revisions

GitHub keeps auto-merge enabled when an account with write access pushes to an
armed PR, and merges the new head once its required checks pass:
`--match-head-commit` is checked only when auto-merge is enabled. This was
observed on 2026-10-18 in a test repository. A push to an armed PR would
therefore merge unreviewed code. Before a builder revises an armed PR, the closer
runs `make pr-landing-remote ACTION=withdraw`, which disables auto-merge, and
only then hands the finding or CI failure to the builder. The builder pushes
only after that hand-back. `make pr-landing-remote ACTION=ready` re-applies every arm
condition to the new head and requires a new record. If a push reaches an armed
PR anyway, the closer withdraws at once.

An auto-merge refusal is never answered with a direct merge.
