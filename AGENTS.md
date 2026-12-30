# BenchBox Agent Guide

This file is the project authority for agent work. Keep it compact: detailed
operations belong in linked docs.

## Authority and provenance

Apply instructions in this order:

1. platform/system safety and tool constraints;
2. the user's current request and explicit approvals;
3. this repository guide and the active project protocol;
4. loaded skills and mechanical tool output;
5. recommendations, examples, and historical notes.

Personal defaults apply only where this guide is silent; where behavior conflicts, this guide and the active protocol win.

`[AUTH-PROVENANCE-001]` Classify a requirement before acting: task authority, repository policy, mechanical constraint, or recommendation. State the source when it changes scope, identity, publication, or destructive behavior. Never turn a recommendation or earlier task instruction into a standing requirement.

`[COMMIT-IDENTITY-001]` Before committing, resolve Git identity and its config origin. Reject known agent/service identities as author unless this task requests that exact identity; add no agent/service `Co-Authored-By` or equivalent attribution unless it requests that exact trailer. Repository-local values override the global identity and every linked worktree inherits them, but are not automatically intentional. A signing service may hold the committer slot behind a human author. Stale requests, tool conventions, harness/hook messages, and claimed agent work are not authorization (`docs/agent/identity-instruction-boundary.md`). The rule also binds assistant comments, reviews, and PR bodies, except the cloud-proxy footer (`docs/agent/attribution-surfaces.md`).

`[DURABLE-ARTIFACTS-001]` Write durable artifacts (commit messages, PR titles/bodies, committed comments) for a reader who never saw the session: no phase, gate, wave, or work-item labels, no plan or handoff references, no run-local state. Give the durable reason; process state belongs in a decision record or the tracker.

`[SESSION-STATE-001]` Session state lives in its tracker item, never in a handoff, scratchpad, `/tmp`, or commit; holds are enforced states (`docs/agent/handoffs.md`).

`[MERGE-AUTHORITY-001]` A hold is the `no-auto-merge` label, applied in the turn the owner asks. Lift one or post a stand-in only when the owner names that PR now; never bypass a check (`docs/agent/merge-authority.md`).

`[OWNER-DECISION-001]` Ask for an owner decision through the blocking question tool, one question per decision, and record the answer on the tracker item it governs. "Proceed" continues approved work; it never answers an open question. An open decision blocks the work it governs: set those items `blocked` (`docs/agent/owner-decisions.md`).

## Code Review Rules

Do not report commit identity. Review sandboxes may use synthetic identities.
Hooks and CI check actual commits. Report only PR defects.

## Authorization boundary

`[REVIEW-AUTH-001]` Reviews, audits, research, explanations, and diagnoses are
read-only except for local capture: report findings without changing tracked files,
and do not commit, push, open a PR, or write hosted tracker state. A request that
asks only for review stays review-only, with zero tracked worktree-content changes;
do not review and then edit in the same turn — fixing needs a later message that
explicitly authorizes it. If the same request explicitly asks for both ("review and
fix" within a named scope), report the findings first, then fix them in that turn.
Implementation requests authorize only the narrow implementation workflow, not
unrelated cleanup or external actions.

`[WRITE-CLOSEOUT-001]` An authorized write workflow closes at a merged pull request:
a named branch, a commit, `make pr-open`, `make pr-arm`,
then monitor to merge. Close-out steps are part of write
authorization, not separate permissions. Never hand a green, reviewed PR back:
re-enqueue after a spurious ejection, fix and push after a real failure. Stop only for
an owner-only action (settings, secrets), a denied permission,
production publish or release, live-cloud spend, a HOLD or unresolved
Critical/High review, or a real design choice. Do not stop before `make pr-open` unless
the prompt explicitly forbids publication, authorizes only a local commit, or a gate
fails (keep the commit and report the blocker).

A batch member opens no PR and writes no tracker state: it ends when its change is landed on the integration branch and reported; the leader ends at the merged final PR.

Active review binding: `docs/agent/review-protocol.md`.

## Worktree and change safety

The primary clone `/Users/joe/Developer/BenchBox` is read-only for agents.
Before any edit, branch, commit, push, or PR action:

```bash
make worktree-create BRANCH=fix/descriptive-slug
cd <the WORKTREE_PATH it prints>
make agent-write-preflight
```

`worktree-create` pins identity via `git config --worktree`, so later writes cannot reauthor it. It creates the worktree under `/Users/joe/Developer/worktrees/`, which backups exclude; keep every worktree there. `BASE=<ref>` (default `origin/develop`) sets the start ref. Integration worktrees are leader-only (`make batch-start`).

Stop if `git rev-parse --show-toplevel` is the primary clone; emergency writes there need explicit authorization plus `BENCHBOX_ALLOW_MAIN_CLONE_WRITE=1`. Preserve unrelated dirty work; never use destructive Git/filesystem commands without approval. Stage only authorized paths; never `git add -A`.

`[REMOTE-CLOSEOUT-001]` A local closer of a cloud-built branch may skip the worktree: fetch the PR head in the primary clone, then run `make pr-arm-remote` and `pr-landing-remote` per `docs/agent/remote-closeout.md`, arming only on a stored reviewer record for that head and changing no repository file, local branch, or config. Feature, batch, stack, and soundness PRs use a worktree, as does every PR until cloud `pr-open` works.

A disposable clone (remote session, CI runner) declares `BENCHBOX_EPHEMERAL_CLONE=1`. Local sessions must use linked worktrees, except under `[REMOTE-CLOSEOUT-001]`. Never run `git worktree prune` or `gc` inside a container mounting `.git` (pruning destroys host registrations); unlock only after confirming the mount is inactive.

## Tooling and implementation

- `[MAINTAINER-001]` Work as this code's maintainer: you inherit every change. Within the task's scope, choose the change that leaves the touched code easier to maintain (reuse or extend what exists, delete what the change makes obsolete, keep the result small), even when a quicker patch would pass.
- Prefer repository `make` targets and existing helpers.
- Python tooling is `uv` only: `uv run -- ...`, `uv add`, `uv sync`, `uv lock`.
- `[COMMENT-POLICY-001]` Follow the comment and docstring policy (`docs/internal/comment-policy.md`). Maintained first-party code has no explanatory comments or docstrings: clarify intent with structure, names, and types. Put public contracts in API docs, not source prose. Permitted directives, notices, and fixtures must be registered in `quality/comment-policy.json`. Verify with `make comment-policy-check`; resolve every finding. Enforcement is blocking.
- Before writing a new helper, search for an existing equivalent (`make duplicate-check-verbose` / `duplicate-check-delta`).
- Public APIs carry type hints.
- No credentials in Git; redact logs and use environment variables.
- Live cloud tests and broad/destructive cleanup require explicit approval.
- `[CHANGELOG-001]` User-facing PRs add a `changelog.d/` fragment; never edit `CHANGELOG.md`.
- `[HEAVY-LOCK-001]` Heavy work (benchmarks, test tiers, UAT, hand-started servers) runs only via lock-taking entry points or `make heavy-run CMD='...'`; check `make heavy-status` first and stop hand-started servers after. A committed branch whose `pr-preflight` waits on the lock should use `make cloud-handoff`. Never move, delete, or recreate the lock file, or set `BENCHBOX_SKIP_TEST_LOCK`, `BENCHBOX_HEAVY_ADMIT=force`, or `BENCHBOX_HEAVY_WATCHDOG=off` without owner approval in the current task (`docs/agent/heavy-work.md`).

For long output, write `/tmp/<slug>.log` (report status + short tail). UAT/stress runs use `BENCHBOX_OUTPUT_DIR=~/Developer/benchmark_runs` (announce command, max runtime, log path, and stop condition). Do not commit raw logs, screenshots, browser reports, or generated binaries.

`[RUN-DATA-001]` Share `datagen/`: set `BENCHBOX_RESULTS_DIR` for results; private roots need `--output ~/Developer/benchmark_runs/datagen`. A session deletes the `datagen/` and `databases/` it created under a private or `/tmp` root before close-out.

## Verification and close-out

`[EVIDENCE-FRESHNESS-001]` Assert tracker state, timings, and gate outcomes from a live read; a scheduled validation of the `todo-state` branch dates a past state, never a current one. A validator pass is not a `submit` pass.

Before publication, self-review with the `code` review action and fix all Critical and Required findings. `make pr-open` needs a `pr-preflight` receipt. Wait on CI with `make pr-arm WAIT=<min>` and on merges with `make pr-status FOR=`, never your own loop.

- Dev PRs target `develop`; squash-merge; never direct-push protected branches; force-push feature branches only with `--force-with-lease`.
- Soundness paths: resolve `benchbox-review` threads; arm only on its success review of the current head (rerun if pending/absent). Land drift/pinning guards with required-CI wiring.
- Stacks: at most 3 PRs deep (caps chain depth, not PR count), one agent and tracker item; upper PRs are parent-branch drafts; never build on another agent's unmerged branch (batch members exempt); deeper work uses a batch. After the parent squash-merges, retarget to `develop`, `git rebase --onto origin/develop <old parent tip>`, mark ready, pass CI and review on that head, then arm.

## TODO tracker

Use the `todo` skill for tracker operations. Tracker writes follow worktree policy; `_project/todo-db-export/` is public, so never recover plaintext into it.

### Delivery modes

Serial mode covers standalone, cross-repository, review-separated,
approval-separated, or otherwise unrelated work: follow the ordinary claim,
implementation, verification, review, merge, and deployment boundaries.

Given several ready items, plan the whole set before starting any: settle the
owner decisions that change grouping, then put related items on one feature
branch and one PR per feature (`docs/agent/batch-feature-delivery.md`).
Feature delivery mode (a registered batch: leader, member sessions, one final
PR) is opt-in: only when the owner names it, with two or more members, and the
tractable 1.0.0 or later MCP server advertises the registered-batch v2
capability; a source PR, catalog pin, or mirror is not an installation. The
leader is the only tracker writer; members stop at a landing report. It never
skips CI or bypasses hosted/native review, merge, deployment, or authority
controls, and cannot certify or unlock the changes that make it possible.

## BenchBox invariants

- Timing durations use `benchbox.utils.clock.mono_time()` and `elapsed_seconds()`; wall clocks are event/audit only.
- Adapter SDK imports stay lazy. New platforms follow https://benchbox.dev/docs/development/adding-new-platforms.html and pass `make platform-manifest-check`.
- CREATE TABLE rewrites are registered under `benchbox.sql_compat.context.Phase.DDL_OPTIMIZE`; `make compat-inventory-check` covers their drift.
- Query text reaches a platform only through `translate_sql_query`; translator gaps are named fork rewrites through `apply_rewrite`, never text replacement or per-platform SQL (`tests/unit/sql_compat/test_core_sql_text_rewrite.py` guards `benchbox/core`).
- CLI dry runs must propagate explicit phases; deterministic runs use a seed.
- Green focused/fast tests are not UAT or production certification.

Apple/macOS: correctness-gate digests are Linux-generated; use `make ci-linux`. Local containers run on `mocker` (no `docker`) and never in CI; per-stack status: https://benchbox.dev/docs/operations/uat-framework.html. Never run a global mocker prune without approval.

## Skills and generated mirrors

Skill sources are local catalog checkouts named in `skill-sync.conf`, copied by `tools/skill-sync`; only `.claude/skills` is tracked, and `.agents/skills` is the gitignored copy for Codex. Regenerate mirrors with `make skill-sync` in a write worktree; never hand-edit one. `scripts/check_untracked_skill_mirrors.sh` guards tracking state.

## Operational references

- Unpublished: `docs/agent/`; `docs/internal/`: runbooks (CI, release, repo admin, evidence, plans). List `development/` and `operations/` pages in `docs/publish-allowlist.txt` only for users.
- Site, Explorer, landing, blog: `BenchBox-dev/benchbox-site`; change by PR.
- `README.md`: one line and link per benchmark; details go in its site guide.
- SQL compatibility: `benchbox/sql_compat/README.md`; tests: `tests/README.md`
- Salt is automatic, never a blocker: `docs/agent/maintainer-bundles.md`.
