# External Harnesses

Procedure for dispatching work to an external harness. Commands, model IDs,
and effort arguments are data, kept in `~/.agents/harnesses.md` (deployed from
`deployment/global/harnesses.md`).

**Only harnesses listed in `~/.agents/harnesses.md` may be launched.** A CLI on
`PATH` is not permission. If that file is missing, use native subagents only.

- Role to model, effort, and fallbacks come only from live OMP config
  (`omp config get modelRoles --json`,
  `omp config get retry.fallbackChains --json`). Never recall a model ID.
- Worker commands run only within the authorized write scope (see
  [Agent Execution](../SKILL.md)).
- Reviewer commands use the declared **Hard Read-Only** or **Soft Read-Only**
  classification from the harness file. Reinforce Soft Read-Only with
  findings-only instructions that forbid edits, commits, pushes, and other
  mutations.
- Do not add flags that remove workspace, sandbox, or tool boundaries.
- External `omp` reviewers need the neutral launch directory, the trusted
  `--config` overlay, and the tool-inventory preflight from the harness file
  before dispatch. Without them, use another listed reviewer harness.
- Non-OMP processes do not inherit OMP retry or quota settings. For ordinary
  dispatches, attempt the role's configured fallbacks explicitly.

## Reviewer panels

A panel is several Reviewer dispatches over one revision, used when the user
asks for independent cross-model critique or when one harness is rate-limited.
Each panel member follows the Reviewer rules above; the panel adds isolation,
diversity, and delivery requirements.

### Isolation

Classify each member before dispatch using the read-only classes in
`~/.agents/harnesses.md`:

| Classification | Workspace |
|---|---|
| Hard Read-Only | The reviewed worktree is acceptable. |
| Soft Read-Only | A dedicated detached worktree at the reviewed revision. |

A Soft Read-Only mode is an instruction, not an enforced sandbox. Never run
two Soft Read-Only members, or a Soft Read-Only member and any writer, in the
same worktree at the same time. Create the isolation worktree from the exact
revision under review and remove it after the panel reports. Set `HARNESS`
to the chosen harness and build `REVIEW_COMMAND` as a Bash argument array
from its documented command after creating `REVIEW_WT`. For OMP, that array
must use the clean `REVIEW_CWD` as `--cwd` and `REVIEW_WT` as `--add-dir`;
complete its tool-inventory preflight before dispatch.

```bash
# Create isolation worktree outside the repository to prevent nesting and collisions:
REVIEW_WT=$(mktemp -d "${TMPDIR:-/tmp}/review-wt.XXXXXX")
git -C "$WORKSPACE" worktree add --detach "$REVIEW_WT" "$REVISION"

# Dispatch Soft Read-Only member in background in its own process group:
set -m
LAUNCH_CWD="$REVIEW_WT"
if [ "$HARNESS" = omp ]; then
    LAUNCH_CWD="$REVIEW_CWD"
fi
[ "${#REVIEW_COMMAND[@]}" -gt 0 ] || exit 2
(cd "$LAUNCH_CWD" && "${REVIEW_COMMAND[@]}") &
REVIEW_PID=$!
set +m

# Wait with timeout or handle termination:
# wait "$REVIEW_PID" || true

# Terminate entire process tree before worktree removal to prevent file descriptor races:
if [ -n "$REVIEW_PID" ] && kill -0 "$REVIEW_PID" 2>/dev/null; then
    PGID=$(ps -o pgid= -p "$REVIEW_PID" 2>/dev/null | tr -d ' ')
    if [ -n "$PGID" ]; then
        kill -TERM "-$PGID" 2>/dev/null || true
        for _ in $(seq 1 5); do
            kill -0 "-$PGID" 2>/dev/null || break
            sleep 1
        done
        kill -KILL "-$PGID" 2>/dev/null || true
    fi
    wait "$REVIEW_PID" 2>/dev/null || true
fi

# Verify the reviewer respected read-only boundaries before cleanup:
if [ -n "$(git -C "$REVIEW_WT" status --porcelain 2>/dev/null)" ]; then
    echo "Warning: Soft Read-Only member modified files in $REVIEW_WT; dropping its findings."
fi

git -C "$WORKSPACE" worktree remove --force "$REVIEW_WT"
```

Members must confine their working directory and tool writes to the worktree
they were given; read-only inputs (brief path, diff patch) may reside outside
the worktree. A member that cannot be constrained to findings-only output or
that writes files to the worktree is dropped from the panel rather than
re-dispatched with weaker boundaries.

### Diversity

Exclude models from the authoring agent's own family from every candidate: the
role default, each fallback, and any user-suggested substitute. Self-review
does not add an independent viewpoint. This filter covers live retry hops, not
just the primary: an external `omp` reviewer inherits the global
`retry.fallbackChains`, whose entries can belong to the author's family even
when the primary is safe, so the reviewer overlay MUST set
`retry.modelFallback: false` and a failed reviewer is reported absent rather
than retried into an excluded family. Fail closed: if the filter leaves no
eligible model, report the panel as blocked instead of reviewing with an
excluded family member.

Use the `review` role's configured effort; use maximum only when the user
explicitly requires a final adversarial gate. A user-set effort overrides it. A
user-named reviewer from the author's own family stays ineligible: report it
as a gate blocker and offer a substitute rather than running it.

### Brief delivery

An external harness cannot read the dispatching agent's memory or an unsaved
chat plan. Serialize what the member must judge to an atomically created,
private file and pass the path:

```bash
BRIEF=$(mktemp "${TMPDIR:-/tmp}/review-brief.XXXXXX")
chmod 0600 "$BRIEF"
# write brief content to "$BRIEF"
# pass "$BRIEF" to reviewer commands
# clean up when panel concludes:
rm -f "$BRIEF"
```

The brief states the requested outcome, the exact revisions or paths under
review, the constraints that bind the work, and the output contract (severity
table with `file:line` evidence, per the adversarial-review reference in
`shared-review-protocol`). It does not contain the author's preferred
conclusions.

### Failure and quorum

Dispatch members in parallel and bound each with a timeout. A member that
fails, crashes, times out, or is excluded for safety is reported as absent.
A member that completes its review and reports no defects (verdict Ship, empty
severity table) is a clean pass, not an absent reviewer. State which members
reported and which did not. When the user asked for a specific named reviewer
who is absent, report this missing reviewer as a gate blocker. Do not silently
substitute another model; offer the substitution to the user, and report
findings from the remaining reviewers who responded.

Attribution, consensus, and dissent handling for the merged report are owned by
`shared-review-protocol/references/adversarial-review.md`.
