---
name: agent-execution
description: Select OMP workload roles, map reasoning effort, and dispatch delegated work through native or external agent harnesses. Use when a workflow must choose an agent role or effort level, or launch a manager, worker, or independent reviewer; do not use for direct, undelegated tool calls.
---

# Agent Execution

Use this component when another skill delegates work and needs a consistent
workload role, reasoning effort, or agent harness configuration. The calling skill
continues to own task decomposition, authorization, workspace isolation, and
acceptance criteria.

Role to model, effort, and fallbacks come only from live OMP config. Read
them with `omp config get modelRoles --json` and
`omp config get retry.fallbackChains --json`; OMP agents select a role with
`@role` (for example `@review`). This skill holds no model IDs or efforts. If
OMP config or `~/.agents/harnesses.md` is unavailable, use native subagents
only and never recall a model ID. Explicit user choice overrides config.

## Workload Roles

Roles describe workload fit, not a quality hierarchy. A role never
auto-classifies a prompt, grants permissions, enters plan mode, enables an
advisor, or guarantees independent review on its own.

| Role | Use for |
| :--- | :--- |
| `default` | Common implementation and management. |
| `smol` | Simple, mechanical, and scouting work. |
| `slow` | Maximum complexity and special cases. |
| `plan` | Planning and high-capability analysis. |
| `review` | Independent review. |
| `research` | High-capability research and synthesis. |
| `task` | Common delegated implementation. |
| `commit` | Commit-message and changelog generation. |
| `vision` | Image-question helpers; not image generation. |
| `advisor` | Advisory second opinions when enabled. |

Never copy an OMP effort suffix into a non-OMP external CLI. External
harness commands, model identifiers, and effort arguments live only in
`~/.agents/harnesses.md`; the dispatch procedure is in
[references/external-harnesses.md](references/external-harnesses.md). An
external `omp` dispatch runs under the same live local settings (retry,
fallback chains, quota handling) unless a per-run `--config` overlay
constrains it; independent reviewers MUST carry that overlay to disable
cross-model fallback.

Native `task` agent model precedence matters: agent settings can shadow
frontmatter. For a task-specific choice, use the eval bridge's invocation-local
model override or an explicit external command instead of frontmatter alone.
OMP's `task` and `sonic` are agent names, distinct from the `task` model role.
`sonic` is the mechanical worker; routing it to `@smol` changes only its model,
not its instructions or limits. `scout` also uses `@smol`; write-capable
workers use `@task`.

## Judgment Role

`judge` selects a judgment runner (System One API), not a chat model. It takes
no effort suffix and never goes in a chat role, fallback chain, or reviewer
panel: it classifies, it does not review. Its runner comes from the `judge`
entry in live OMP `modelRoles`. Image-carrying judgments are experimental; prefer
text-only state.

For a long list of homogeneous yes/no or bucket decisions (commits, review
threads, log lines, compare pairs), judge every item in one eval
`judge_batch` call with the question and rubric fixed before loading the
data, then read and verify each flagged item before acting on it.

## Effort

Use the effort configured for the selected role in live OMP config; do not
substitute a general rule or put every role on `auto`. A role `@alias` carries
its configured effort. Use maximum effort only for an explicitly requested
final adversarial review. External harnesses without `auto` use the concrete
effort; that is a fixed approximation, not adaptive reasoning.

## Dispatch Rules

Treat native subagents and external harnesses as peer dispatch choices. Select
between them using the factors relevant to the assignment: task and model fit,
provider usage or capacity, cost, isolation or read-only strength, and useful
parallelism. Assign an explicit role, bounded goal, path constraints,
permission scope, success criteria, and output contract.

Choose the dispatch mode from the delegated role:

- **Manager:** select a channel only when current runtime capabilities or
  behavioral evidence verify a stable live session identity, resume or
  follow-up, live status and interrupt, and a working path to dispatch or
  coordinate Workers and Reviewers. Do not infer Manager capability from a
  one-shot Worker or Reviewer command. Invocations such as `--print`, `exec`,
  `--single`, or equivalents are not Manager-capable unless a separate verified
  continuation channel supplies every required capability; they remain valid
  Worker or Reviewer choices. Headless `omp --print` is Worker/Reviewer only:
  it processes prompts and exits without exposing a Manager's coordination
  channel. `omp --mode rpc` and `acp` may serve a Manager only when the same
  checks pass for the live process; flags alone do not prove the capability.
- **Worker:** use a write-capable mode only within the authorized workspace or
  sandbox. Require the repository's narrowest proving check and explicit-path
  staging; never permit `git add -A`. For external `omp`, scope the Worker to
  an authorized dedicated worktree passed via `--cwd`; `--cwd` selects the
  working directory and is not a sandbox.
- **Reviewer:** use a separate dispatch that did not author the work. Prefer a
  hard read-only sandbox or tool allowlist. A plan mode is soft read-only and
  requires explicit findings-only instructions that forbid edits, commits,
  pushes, and other mutations.

Independence for review means a fresh-context session that did not author the
change. Use a different model family only when the user asks for a review
panel; then exclude the author family from every candidate and fail closed
when no eligible model remains. Never silently substitute another model for a
user-named reviewer; report the absence as a gate blocker.

When selecting an external or headless harness, read
[references/external-harnesses.md](references/external-harnesses.md) and
`~/.agents/harnesses.md`; launch only a harness listed there.

Run write workers in parallel only when each has its own separate worktree
(a member worktree started from the integration head for a batch) and exactly
one integrator, the leader, merges their results, owns the tracker and the final
publication, and decides on conflicts. Workers never share a worktree, never
push to the integration branch, and never write the tracker. The batch
procedure is `todo/references/batch.md`.

Headless Worker dispatch may automate confirmations only when write scope is
already bounded by a sandbox, workspace flag, or dedicated worktree. Never add
flags that remove workspace, sandbox, or tool boundaries.
