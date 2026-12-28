# Primary clone stays clean

The primary clone is read-only for agent work. Every change is made in a linked
worktree created by `make worktree-create`. Agents have still written edits into
the primary clone, usually by resolving a relative path against the wrong
working directory, and nothing noticed until the next commit.

## Why it happens

Harness read, edit, write and grep tools resolve a relative path against the
directory the session started in, which is the primary clone. `cd` in a shell
tool changes only that shell's directory, so `git rev-parse --show-toplevel`
there reports the worktree while a relative-path edit still lands in the primary
clone. Reads have the mirror problem: a relative read returns the primary
clone's files, which can lag `origin/develop` by many commits. This reproduces
with a scratch repository and a linked worktree: the process holds the primary
as its working directory, writes `app.txt`, and `git status` shows the primary
modified and the worktree clean.

## Pre-write hook

`scripts/primary_clone_write_guard.py` reads a tool call as JSON on stdin and
exits 2 with a message on stderr when a write tool would modify a path inside
the primary clone's working tree while at least one linked worktree exists. The
primary clone is found with `git rev-parse --git-common-dir`, not a fixed path,
from the target's nearest existing parent directory, and only for the
repository the session or the script belongs to. Relative paths are resolved
against the payload's `cwd`; `..`, symlinks and a differently cased path on a
case-insensitive filesystem are compared by file identity.

Targets it reads: `path`, `file_path`, `notebook_path`, `paths`, patch-mode
`edits[].rename`, and `file://` URLs, plus the section headers of an edit
`input` or `command`, so every file of a multi-file edit and every move
destination is checked. The input's first non-blank line picks the format:
`@@:open PATH` headers for omp's default sloppy mode, `# PATH` headers outside
backtick code fences for magic mode, and otherwise `*** Update File:`-style
headers, `[PATH#TAG]` headers with a four-uppercase-hex tag, and `MV DEST` lines for apply-patch
and hashline. Body text is never read as a target, so a bracketed prose line
such as `[PLACEHOLDER: ...]` is not a path. Targets with any other URI scheme (`xd://`,
`local://`, `ssh://`, `proc://`, `agent://`, `out://`, `artifact://`) are
ignored; `./xd://x` is a real relative path and is checked. omp's
`conflict://` targets are ignored too, although writing one edits the
conflicted file.

The refusal gives the absolute path inside the linked worktree that matches the
session (by session id), or the cwd's own worktree, or the most recently
modified linked worktrees. Allowed: paths inside any linked worktree (including
one nested under the primary), paths under the primary's `.git`, paths outside
the repository, and read-only tools. Set `BENCHBOX_ALLOW_MAIN_CLONE_WRITE=1` to
authorize primary-clone writes.

A write tool call in which the guard finds no target at all is refused when the
payload's `cwd` is inside the primary clone, because a format the guard cannot
read would otherwise pass unchecked. That happened after omp switched its
default edit format to `@@:open` on 2026-12-11: on 2026-12-17 one relative
multi-file edit changed 13 tracked files in the primary clone. The refusal says
to use absolute worktree paths or teach the guard the new format. The same
call from a linked worktree, or with only internal URI targets such as
`local://`, is allowed. `tests/unit/test_primary_clone_write_guard.py` holds a
sample payload for each omp edit mode (apply_patch, hashline, patch, replace,
sloppy, magic).

On an internal error (unparseable payload, git missing or slow) the hook allows
the call and prints `failed open on internal error` to stderr. The omp module
passes on the guard's stderr only for a refusal, so omp does not show that
message. A Git command that exits with an error allows the call silently.
Failing closed would block
every edit in every worktree whenever the hook itself breaks; the failing
preflight below still catches a leaked write. The configured commands also allow
the call when the script is absent from the checkout the session started in.

| Harness | Tracked configuration | Status |
| --- | --- | --- |
| omp | `.omp/hooks/pre/primary-clone-write-guard.ts` (`tool_call` handler returning `block`), loaded from `<cwd>/.omp` | **Proven live** (2026-11-12): a relative write in the primary was blocked, a worktree write allowed, the override honoured, and the hook applied inside omp subagents. The module is also executed under Node or Bun by `tests/unit/test_primary_clone_write_guard.py`. |
| Claude Code | `.claude/settings.json` `hooks.PreToolUse`, matcher `Write\|Edit\|MultiEdit\|NotebookEdit` | **Proven live** (2026-11-15, Claude Code 2.1.323): `claude -p` started in the primary clone and asked to create a file with its Write tool was refused with the guard's message, and no file was created. On 2026-11-17 the same version refused a relative-path Write and Edit made by a Task subagent. |
| Codex | `.codex/hooks.json` `PreToolUse`, matcher `apply_patch\|Edit\|Write` | **Not enforced for `apply_patch`** (2026-11-15): codex-cli 0.162.1 started in the primary clone created a file there with `apply_patch`. In a scratch repository with a catch-all `PreToolUse` hook that exits 2, codex-cli 0.162.1 and 0.169.0 both ran the session, prompt and stop hooks but never called `PreToolUse` for `apply_patch`, and the file was created (openai/codex#27833, open). The guard script itself refuses the `apply_patch` payload. Codex writes in the primary clone, including new files, are caught only afterwards by the preflight backstop, so start Codex with `codex -C <worktree>`. |

The instruction audit (`_project/scripts/agent_instruction_audit.py`) pins all
three surfaces. `.claude/settings.json` and `.codex/hooks.json` must equal the one approved hook structurally, so any
other hook, event, key or changed command fails. The omp module must match a
pinned sha256, so editing it means updating the digest in the audit in the same
reviewed change. Any other file under `.codex/`, `.omp/hooks/` or
`.omp/extensions/` fails. All three paths run code CI through
`.github/path-filters.yml`.

Gaps: shell commands (`bash`, `sed -i`, `cat >`), `eval` cells and `lsp`
renames are not inspected; a hook only
runs from a checkout that already contains it, so a primary clone behind
`origin/develop` has none until it is updated; omp looks for hooks only in the
`.omp` folder of the directory it starts in, so a session started in a
subfolder has none; the Codex trust
prompt can be declined. The preflight below is the backstop for all of these,
within the limits listed under "The check".
`BENCHBOX_AGENT_PRIMARY_CLONE`, a test override, points both the hook and the
preflight at another worktree of the same repository. They honour it only when
it names a worktree that `git worktree list` reports; any other value, such as
a scratch repository left exported after a test, is ignored and the primary
clone is the common Git directory's parent.
The preflight also warns when the primary clone is behind `origin/develop`; see
[primary-clone-update.md](primary-clone-update.md) for the update procedure.

If a probe file ever appears in the primary clone, delete exactly that file and record the hook as not enforcing for that agent.

Delegated agents are covered by the same hook. A subagent's relative path
resolves against the session directory, the primary clone, and the hook
refuses it in omp and Claude Code (both proven with subagents). The hook was
chosen over the alternatives: read-only tracked files in the primary clone
would also block the owner's own edits there, and a check before and after each
delegated task reports a write only after it has landed.

## The check

`make agent-write-preflight` run in a worktree records a snapshot of the primary
clone's changed tracked paths and its untracked, non-ignored files (each with a
content hash) in
`$(git rev-parse --git-dir)/primary-clone-snapshot.<hash of the session id>`,
which Git never tracks. The session id is the one the worktree-ownership check
uses (`PI_SESSION_ID`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_SESSION_ID`,
`CODEX_SESSION_ID`, `AGENT_SESSION_ID`). A session's first preflight in a
worktree takes the snapshot and later runs keep it, so edits that predate the
session are never reported and a worktree reused by a new session starts clean.
Set `BENCHBOX_PRIMARY_SNAPSHOT_REFRESH=1` to re-record it.

The explicit `make agent-write-preflight` then runs
`scripts/check_primary_clone_clean.sh enforce` and fails when tracked paths or
untracked, non-ignored files in the primary clone are new or further modified
since the session's snapshot, naming the paths and the recovery. Gitignored
files are never reported, and a Git repository nested inside the primary clone
is recorded by name only, so changes inside it are not reported. With no session
identity the check only reports. The commit hook (`agent_pre_commit_guard.sh`
sets `BENCHBOX_PREFLIGHT_FROM_COMMIT_HOOK=1`) also only reports, so an owner's
deliberate edit in the primary never blocks commits. After an owner's
legitimate concurrent edit, or once a stray edit is dealt with, run
`BENCHBOX_PRIMARY_SNAPSHOT_REFRESH=1 make agent-write-preflight` to accept the
primary's current state. Other targets that call the preflight (`pr-open`,
`trunk-revert`) enforce too. `make pr-preflight` runs `report`, which prints the
same list as a warning. The check only reads the primary clone (one
`git diff --name-only` plus a hash per changed file) and never discards,
stashes, or restores anything.

It is skipped when the primary clone is the working tree itself (the existing
primary-clone refusal applies), for a declared ephemeral clone
(`BENCHBOX_EPHEMERAL_CLONE=1`), and when `BENCHBOX_ALLOW_MAIN_CLONE_WRITE=1`
authorizes primary-clone writes.

## When it fires

Never revert the primary clone with `git checkout`, `git restore`, or any other
command, even if the change looks like yours. Inspect it, move any edit you want
into your worktree as a patch
(`git -C /abs/BenchBox diff -- <path> | git apply`), and report the paths to the
owner:

```bash
git -C /abs/path/to/BenchBox status --short
git -C /abs/path/to/BenchBox diff
```

## Worker instructions

Give workers absolute worktree paths and no relative ones. Every file edit and
every command targets `/abs/path/to/BenchBox.wt-<slug>/...`, not `./...` or
`../`, because a worker whose working directory is the primary clone silently
writes there. For another repository, use a linked worktree made from the
owner's clone (`git -C <owner clone> worktree add ...`), never a standalone
clone of it.

## Worktree edits lost to a reset

No live repository script resets or cleans a worktree: `scripts/` and
`make/worktrees.mk` contain no `reset --hard`, `git clean`, or `checkout -f`
(the only matches are recipes of the retired pool targets recorded in
`make/monolith-baseline.json`).

The probable cause is the pre-commit unstaged-changes stash. Before running
hooks, pre-commit moves unstaged edits into a patch file under
`~/.cache/pre-commit/patch*` and re-applies it afterwards. A hook run that is
killed or times out, which the roughly four-minute commit hook invites, leaves
the edits in that patch and the worktree reverted. On the author's machine
`~/.cache/pre-commit/` held 466 such patch files, including several from
2026-10-19 and 2026-10-20. This is an inference: no specific lost-edit incident
was tied to a specific patch file. After a suspected reset, look there first and
re-apply with `git apply <patch>`. Run commits with a timeout longer than the
hook.
