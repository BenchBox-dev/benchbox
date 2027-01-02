# Cloud builder sessions

This contract applies to an agent that implements one BenchBox change in a
cloud session, such as Claude Code on the web or Codex Cloud. The cloud session
builds and verifies the change, pushes one branch, and opens its pull request.
A local closer owns the tracker claim, independent review, and arming through
`docs/agent/remote-closeout.md` for eligible PRs. Ineligible PRs use the linked
worktree close-out below.

Nothing here depends on one vendor's hooks, skills, or subagents. Cloud clones
do not contain the gitignored `.agents/skills` mirror, so this file and
`AGENTS.md` are the builder's complete instructions. Name this file in every
cloud builder task prompt.

## Environment setup (owner)

Configure each cloud environment once:

| Setting | Value |
|---|---|
| `BENCHBOX_EPHEMERAL_CLONE` | `1` |
| `BENCHBOX_GIT_NAME` | The human commit author's name |
| `BENCHBOX_GIT_EMAIL` | The human commit author's email |
| Setup script | Install `uv` 0.13.4 or later if the image lacks it, and put a `node` that satisfies `^22.22.2`, `^24.15.0`, or `>=26` first on `PATH`. Install `tailscale` and `tailscaled` only for the userspace gateway. Do not run `make cloud-bootstrap` here: the setup script runs before the environment variables below are set, so the session runs it |
| Network | GitHub and the Python package index; add Docker registries for container checks. For the [review gateway](#review-gateway-access), also the OMP download host named in the `omp:` section of `.github/review.yml` and `dl.stencil.so`, where it redirects (or `*.stencil.so`), the Tailscale hosts (`*.tailscale.com`, `log.tailscale.io`), and `api.typesafe.ai` for the review classifier. A setup script that downloads the `uv` or Tailscale installer also needs the root domains `astral.sh` and `tailscale.com`; list them separately, because a wildcard entry may not cover its root |
| `TS_AUTHKEY` | Userspace Tailscale only. A reusable, ephemeral, pre-approved key tagged `tag:review-ci`. Leave unset with managed VPN. |
| `REVIEW_GATEWAY_URL` | Optional. The gateway's tailnet URL |
| `REVIEW_CLOUD_GATEWAY_TOKEN` | Optional. The token of the `review-cloud` gateway client |
| Repository access | `BenchBox-dev/BenchBox` with push access |

Set the `BENCHBOX_*` rows as environment variables, not secrets, so they stay
visible to every command and Git hook in the session. `TS_AUTHKEY`,
`REVIEW_GATEWAY_URL` and `REVIEW_CLOUD_GATEWAY_TOKEN` are credentials: never
print, log, commit or paste their values anywhere.

In a private Codex Cloud environment, select **Advanced → VPN → Set up
Tailscale**. Put the tagged key there instead of in `TS_AUTHKEY`, set
`BENCHBOX_CODEX_VPN=1`, and republish. Keep the scoped gateway URL, client
token and classifier key. Restrict the VPN identity to the gateway on TCP
4000. This route needs neither Tailscale binary in the task image.

The `node` range comes from a dependency of the markdownlint pre-commit hook;
an older `node` makes that hook fail to install. `make cloud-bootstrap` refuses
one before it changes anything, then builds the hook environments so they use
the `node` it checked. Make the `node` change persist beyond the setup script,
for example by linking the newer `node`, `npm`, and `npx` into
`/usr/local/bin`, because some platforms do not keep the setup script's
environment.

Start each session from a clone of the GitHub repository, with the
repository attached and push access granted: in Claude Code on the web, select
the repository when creating the session; in Codex Cloud, use an environment
for the repository. A session uploaded from a local checkout may have no
`origin` remote, and a session without push access gets
`403 ... not in this session's authorized repository set` on push. Both cases
cost the whole session, so the builder checks them first.

Cloud platforms clone shallowly, but some tests read older commits. So
`make cloud-bootstrap` fetches the full history of `develop` when the clone is
shallow, which also completes the session branch's history. If that fetch fails,
bootstrap warns, records `history=shallow` in its marker, and continues; tests
that read older commits then fail.

Sessions run as root, which ignores file permission bits, so tests that need
`chmod` to deny access skip there. Such a skip is expected and is not a gap in
the builder's verification; hosted CI still runs those tests. Tests that read
the session's ambient state (its `HTTPS_PROXY`, the bootstrap's virtual
environments, the host's free disk) are test bugs to fix, not sandbox limits.

## Review gateway access

Codex Cloud supports the managed VPN route. A live builder verified gateway
health, authenticated model access and local review through `make pr-open`.
The userspace `TS_AUTHKEY` route is not verified on Codex Cloud.

With `BENCHBOX_CODEX_VPN=1`, the gateway script skips steps 2 and 3 below.
A loopback listener forwards the reviewer's HTTPS tunnels to the
[Codex VPN proxy](https://learn.chatgpt.com/docs/environments/cloud-environments#private-networking-vpn)
at `proxy:8088`. The listener may stop during preflight. `make pr-open`
starts it again immediately before local review and requires two HTTP 200
responses and a verified OMP installation. If either check fails, `make pr-open`
stops before classification or push, even for an existing PR or a diff that
needs no review. There is no draft fallback for this failure. Check the
published VPN configuration and scoped credentials, leave `TS_AUTHKEY` unset
and run `make cloud-gateway` before retrying.

Otherwise, when `TS_AUTHKEY`, `REVIEW_GATEWAY_URL` and `REVIEW_CLOUD_GATEWAY_TOKEN`
are all set, `make cloud-bootstrap` runs `scripts/cloud_gateway.sh`, which:

1. downloads the OMP build that CI reviewers use, checks its SHA-256 and
   installs it into the versioned cache `~/.cache/benchbox/omp/<version>/<platform>/omp`.
   The version, URL and checksum per platform are read from the `omp:` section
   of `.github/review.yml` on `origin/develop` (fetched first, and the
   install stops if that fetch fails), not from the branch. The installed path
   is recorded in `omp-binary` inside the gateway state directory
   (`<git dir>/benchbox-cloud-gateway/`) and survives daemon cleanup, including a
   failed bring-up; it is removed only by `ACTION=stop`, or when the install did
   not succeed. A checksum mismatch, or a platform with
   no pinned build, refuses the install. The download goes to the host in the pin, which
   redirects to `dl.stencil.so`, so the environment network allowlist needs both hosts;
2. starts `tailscaled` in userspace-networking mode with in-memory state, so
   nothing touches disk and no TUN device or root is needed. The tailnet DNS
   and routes are unavailable outside it, so the join goes through the
   platform's HTTPS proxy and the gateway is reached only through the local
   outbound HTTP proxy the daemon listens on, `127.0.0.1:1055` (override with
   `BENCHBOX_GATEWAY_PROXY_PORT`);
3. joins the tailnet with `TS_AUTHKEY` as an ephemeral `tag:review-ci`
   node, which the tailnet policy allows to reach only the gateway host on
   port 4000;
4. checks `/healthz` and an authenticated `/v1/models` call through that
   proxy, printing only the status codes.

The userspace route requires `tailscale` and `tailscaled` in the image
or setup script. The marker file records `gateway=reachable`
with `gateway_proxy=...`, or `gateway=unavailable` with the reason, and
`omp=installed` or `omp=not-installed`. When `tailscaled` fails to start, the
script prints the last 20 lines of its log with key material, tailnet host
names, addresses other than `127.0.0.1` and the gateway credentials replaced by
placeholders.

The cloud environment also needs `TYPESAFE_API_KEY`, which `make pr-open`'s
local review uses to classify the diff. The gateway client token,
`TYPESAFE_API_KEY` and, only in userspace mode, the Tailscale key stay in
the session environment and may be readable
by the review process; that residual is accepted because the `review-cloud`
client has its own quota and can be revoked alone, the Tailscale key is
ephemeral and tagged so it reaches only the gateway, and the TypeSafe key
classifies only. No other sensitive value, such as a GitHub token, may be
readable there.

The local review's process-isolation check (Yama `ptrace_scope` 1–3, one
non-root UID, no `CAP_SYS_PTRACE`) fails in cloud sessions: they run as root
and have no Yama. `make pr-open` then prints `review-local: isolation
prerequisite not met, the review runs without it` and reviews anyway, as it
does on a workstation. As root, the reviewer can read the memory and
environment of every process in the session, so `REVIEW_CLOUD_GATEWAY_TOKEN`,
`REVIEW_GATEWAY_URL` and `TYPESAFE_API_KEY` are within its reach. In userspace
mode that also includes `TS_AUTHKEY` and the node key held by `tailscaled`.
That is accepted on the same
grounds as above, and because the provider's sandbox isolates the session from
other sessions and holds the GitHub credential outside it.

Any of those values could leave through the review record, which
`make pr-open` publishes in the pull request body without a manual step. The
reviewer redacts the literal values of the session's credential variables from
that record, but redaction is accident hygiene, not a control
(`docs/internal/review-v2.md`): a reviewer that encodes a value it can read
defeats it, and the node key, which exists only in `tailscaled`'s memory, is
never matched at all. A workstation review has the same path for the values in
its own environment: the check is skipped on macOS and only warns elsewhere.
This residual is accepted because every value within reach is narrow and
revocable: the `review-cloud` client token has its own quota and can be revoked
alone, the Tailscale key and node are ephemeral and tagged to reach only the
gateway port, and the TypeSafe key only classifies. Revoke the affected value
if a published record ever shows one. Redact any findings text you copy into
your own report. The hosted review keeps its fail-closed isolation check.

The userspace daemon socket lives in a per-checkout directory under `/tmp` (or a short
`TMPDIR`). The script refuses to start the daemon when that path is a symbolic
link or is owned by another user, so another local user cannot pre-create it
to capture the join.

In userspace mode, if variables or Tailscale are missing or the join or
gateway check fails, bootstrap still succeeds. It stops any daemon it started
and records the gateway as unavailable. A diff that needs no review can
proceed without the gateway. For other diffs, `make pr-open` refuses before
push unless local review reports an availability cause, such as an unreachable
gateway, a rejected token or no usable provider. In that case it opens a draft
or marks the existing PR `Local review: unavailable (<reason>); the hosted review decides`.
`make pr-arm` then requires a passing hosted `review-gate` for that head.
For setup errors, fix the missing variable or Tailscale installation and run
`make cloud-gateway`, or report the blocker.

`make pr-open` does the proxy wiring itself. It reads `gateway_proxy=` from the
status file (accepting only a loopback `http://127.0.0.1:<port>` value), reaches
the gateway through it for the health check, and gives the reviewer
`HTTPS_PROXY`, `HTTP_PROXY`, `PI_PROXY` and `NO_PROXY` (loopback only) for that
one run. `omp` ignores the first two for its gateway call and honors `PI_PROXY`.
The `review-local` client and CI never receive proxy variables. It installs
or reuses the pinned `omp` in the shared cache (`~/.cache/benchbox/omp`, or
`THESEUS_OMP_CACHE`), the same build `make cloud-gateway` verified; the
`omp-binary` path file is only for manual runs.

Use the gateway per command, never as a session-wide proxy, because the proxy
reaches only the tailnet and would break GitHub and package access:

```bash
HTTPS_PROXY=http://127.0.0.1:1055 "$(cat "$(git rev-parse --git-dir)/benchbox-cloud-gateway/omp-binary")" ...
```

`make cloud-gateway` reuses a verified install and a live userspace daemon.
In managed VPN mode it restarts the listener. After a restart or resume, run
`make cloud-gateway ACTION=status`. It checks the daemon and recorded local
proxy before reporting `gateway=reachable`. If either is down, it records
`gateway=unreachable`; run `make cloud-gateway` to reconnect and verify the
remote service. `make cloud-gateway ACTION=stop` stops the daemon.

Configure Codex Cloud with scoped gateway and classifier credentials and
keep the GitHub token outside the session. Only with managed VPN disabled
can an existing PR update rely on accepted review evidence without the gateway.

## Batch work

A cloud builder is never a batch member. Batch members and the integration
branch live in local linked worktrees under one leader, who is the only tracker
writer (`docs/agent/batch-feature-delivery.md`); a cloud session cannot be
handed a member branch, a landing, or the final PR. A cloud session builds one
change on its own branch and PR as below. Items of a batch that are not yet
landed are not dispatched to a cloud session.

## Hand-off of a committed branch

A local session whose `make pr-preflight` cannot get the host lock should hand its
committed branch to a cloud session, which runs `make pr-preflight` and
`make pr-open` there. The receipt and the local review then live in the cloud
session, which is where `make pr-open` reads them.

Hand off an update to an existing pull request the same way; never open a
replacement. The session then passes no `TITLE` or `PR_BODY_FILE` to
`make pr-open`, so the pull request keeps its title and body; only the lines that
`make pr-open` and the cloud proxy manage can change. Edit the title or body
yourself when the new commits make them wrong. The session writes a body only
when the branch has no open pull request, and publishes it with `CREATE_ONLY=1`,
so `make pr-open` refuses, before pushing, if one was opened in the meantime. The
session also stops without running `make pr-open` when the branch has an open pull request
into a base other than `develop`. If the pull request already has a review from the review App and
the session lacks GitHub GraphQL access, the local reviewer cannot confirm
that no review was edited after posting. `make pr-open`
then reports the local review as unavailable, pushes the update to the same pull
request and marks it. `make pr-arm` waits until the hosted review-gate passes
for the new head, and that gate still checks the edit state.

A contributor's fork pull request cannot be handed off. The command stops before
any push when the branch contains the head of an open fork pull request or
tracks a branch outside this repository, and when the open pull requests cannot
be listed. Run `make pr-preflight` locally and follow the fork section of
`docs/internal/pr-triage.md`. An approved copy of a fork pull request has the
same limit while the original is open.

```bash
make cloud-handoff
make cloud-handoff ACTION=wait SHA=<the SHA it printed>
```

`make cloud-handoff` refuses a detached HEAD, a protected or batch member
branch, and uncommitted or untracked files, because only pushed commits reach
the cloud. It pushes the current branch, sets the local branch to track
`origin/<branch>` (so `make pr-arm` sees the work as published), checks the
pushed SHA, and starts the
session with `claude --cloud` from an ordinary clone under
`~/.cache/benchbox/cloud-handoff/` (`BENCHBOX_CLOUD_HANDOFF_DIR`), because the
CLI cannot attach the repository from a linked worktree. Each launch has
exclusive use of its checkout until the session starts. Overlapping launches
use temporary clones, so neither can switch the other's branch. Creating a session is
interactive only, so the target drives the CLI in a pseudo-terminal and
answers the one-time folder trust prompt for that clone. The session starts
from the pushed branch and runs in the account's default cloud environment
with the prompt in `scripts/cloud_handoff_prompt.txt`; `DRY_RUN=1` prints that
prompt without pushing. `MODEL=` and `EFFORT=` pass `--model` and `--effort`
to the CLI; otherwise the account defaults apply. The review inside
`make pr-open` uses its own pinned models, so these settings do not change
review quality. The final report names the model IDs in the session transcript
and the session's CLI version, but not its effort level.

`MODEL=` takes an alias such as `sonnet`, which moves to newer models over
time, or a full model ID such as `claude-sonnet-5-6`, which does not. The
aliases `sonnet` and `opus` mean the 5.6 models from Claude Code 2.1.354, and
the 5.5 models in the versions just before it. Keep the local CLI current, and
check the model in the final report.

Claude remains the default. To compare subscription capacity before dispatch,
use `make cloud-handoff PROVIDER=auto DRY_RUN=1`. Remove `DRY_RUN=1` to launch.
The command compares each provider's lowest remaining percentage across its
shared windows. At least 20% must remain. The higher percentage wins; Claude
wins ties. If neither qualifies, only a signed-in Claude account with unknown
usage and no known limit can run. Otherwise the command stops before pushing.
It never switches providers after launch, even if a session fails.

Use `PROVIDER=claude` or `PROVIDER=codex` to choose explicitly. Pins ignore
the reserve, not exhaustion or payment checks. They never switch. Pin the
provider before setting `MODEL` or `EFFORT`. Keep Claude extra usage and
Codex automatic credit reload off, and remove API credential overrides.
The probes check current usage, not future billing settings.

- Claude uses `claude auth status --json` and, when installed,
  `omp usage --provider anthropic --json --no-extensions`. Only a matching
  login and organization, a sample at most 15 minutes old and unexpired
  shared five-hour and weekly windows establish headroom. An explicitly
  inactive window counts as unused. Missing or stale data cannot establish
  capacity or cancel a known limit that has not reset. An extra-usage row
  prevents dispatch. While waiting, the command checks every five minutes
  for fresh evidence of exhaustion and prints the expected reset in UTC.
- Codex uses the signed-in CLI's `app-server` to read the ChatGPT account
  and current rate limits in one connection, including for recovery. A
  weekly-only plan is supported. Missing limits, a rate limit, credits,
  or unverified included usage rule out Codex. No reset credit is used.

If usage runs out while waiting, the command checks for a final report again
and otherwise returns the stalled status. This is a local account signal,
not proof the remote session stopped. Keep the pending report and resume
`ACTION=wait` after the reset. The command never spends a reset credit.

If a report already exists for this commit, a new handoff refuses to start.
Run the printed `ACTION=wait` command to follow the existing session or
read its final result. Retry only after the old report is gone. If the session
stopped without a final report, confirm it has ended before submitting a new
commit. A stale pending report is never automatically deleted.

`PROVIDER=codex` hands the branch to Codex Cloud instead, with the same report
branch, `wait` command and checks. Its pending reports start with `pending: Codex`
so a resumed wait can identify the provider. Claude usage limits do not stop
Codex dispatch or polling.

```bash
make cloud-handoff PROVIDER=codex
```

- The ChatGPT Codex Connector GitHub App must be installed on the organization
  with access to the repository. Without it a session can still read this
  public repository, but every push gets HTTP 403.
- Set `BENCHBOX_CODEX_ENV` to the ID of the saved BenchBox environment. The
  command refuses to start without it, because the account's default
  environment has none of the variables or tools set up above. The ID has the
  form `<uuid>~asenvcfg_<hex>`; a `ccarenv_` ID names a running environment and
  is rejected. After changing the environment, republish it: new sessions
  start from the published version.
- The session checks out the exact pushed branch and commit.
- The command stays attached until the session ends, so run it in the
  background and leave it running. Stopping it can stop the session. The
  command reserves the report branch before starting Codex. If it drops the
  connection, check `ACTION=wait` before starting another session. It stops
  waiting at the handoff deadline. A terminal client error stops the local
  client immediately. The cloud session may still finish and report.
- For a lost terminal report, first check `ACTION=wait` and the original
  thread. If the turn has stopped, run `make cloud-handoff ACTION=recover
  SHA=<full-commit>` in the same clean worktree with the same saved
  environment. Recovery checks the local session record, pending attempt,
  remote branch, `develop` and any open PR before resuming only that thread.
  It can reconcile a report, not repeat a preflight or publish a PR. If the
  thread is active, the workspace is gone, evidence has changed or the
  90-minute limit has passed, keep the reservation and inspect the original
  session. Never start a second session to replace an unknown outcome.
- `MODEL=` takes a Codex model ID. `EFFORT=` is refused, because
  `codex exec --cloud` accepts no effort setting.
- Codex machines have a 32 GB disk, so the prompt lowers the free-disk floor to
  5 GiB, the value hosted CI uses. The lock, admission and watchdog stay on.
- If its GitHub CLI lacks `gh api --slurp`, the hand-off verifies a pinned
  `cli/cli` release archive against a fixed SHA-256 digest. It uses the
  verified binary for preflight and publication without replacing the system
  CLI.

If no session ID appears, check the client status and the number of bytes
received. The diagnostic omits terminal contents because they can contain
private information. Even if the client exited, check https://claude.ai/code
for an existing session before trying again.

The target prints the session link and the wait command as soon as the session
exists. If it then exits 2 because the first report could not be pushed, the
session is still running: do not start another one. `ACTION=wait` still finds
the final report.

The session reports on the branch `cloud-handoff/<sha>`, each report a commit
with an empty tree whose message starts with `<state>: <description>`:
`pending` while it works (the first one, pushed by the target, links the
session), then `success` when the pull request is open, `failure` when
preflight fails, `make pr-open` refuses, or the review reports findings, and
`error` for an environment blocker; the rest of a final message is the
session's full report. It uses a branch because the session's GitHub proxy
refuses commit-status writes, while pushes work; no workflow runs on these
branches.

Both providers check subscription sign-in before pushing (30 seconds for
readiness), then reserve the report before launching. Allow two minutes for a
session ID, two minutes for checkout and push access, and ten minutes for
bootstrap. Both providers can return a session ID before the workspace is
ready. The five-minute silence limit applies while it starts. A single timed
shell command covers fetch, checkout and push access. The stage runner
reports completion and sends progress every minute during commands. Send
a pulse each minute while working between stages, as the prompt directs.
Give the preflight tool the full handoff timeout, keep its
session open and run it once. Never restart it after a disconnect.

A five-minute gap in these updates or a missed stage deadline stops the
caller. A `failure_detail` JSON object gives the reason, phase, last completed
step, elapsed seconds and `retry_safe`. When false, check the existing session
and report rather than starting another handoff. A resumed wait does not
reset stage deadlines or the 90-minute overall limit. Older pending reports
without stage data retain the ordinary wait timeout.

Run `make cloud-handoff ACTION=wait` from the branch that started the handoff.
It prints the commit before polling. If the branch is missing for five minutes,
check the SHA and whether another wait already consumed the result. A failed
read is not a missing branch. Each poll has up to 30 seconds, with up to
15 seconds reserved for the last read. If the first report push failed, open the
session link and repeat the wait rather than starting another session.

The wait prints the final report and removes it only if the branch still
points at that report. A failed removal warns without changing the result.
The command exits 0 for success, 1 for failure, or 3 when no final report arrives
within `TIMEOUT` minutes (default 90). On `success`, it reads the reported pull
request and exits 1 if its branch or commit does not match, or if its title
or body carries agent or service attribution. The cloud session must not edit
the title or body after `make pr-open`.

`make pr-arm`, `make pr-arm-remote` and `make pr-landing-ready ARM=1` refuse to
arm a pull request whose live title or body carries attribution. The
`pr-attribution` workflow checks out its own trusted revision (`github.workflow_sha`)
with read-only permissions, even for a results-only target branch.
It reports late edits but does not stop an already-armed or manual
merge. To inspect a timed-out handoff, open the linked cloud session. Do not use
`claude --teleport`: it moves the session to the local machine.

Use the network allowlist and gateway setup above. Supply `TS_AUTHKEY` only
for userspace Tailscale, never for the managed Codex VPN.

A hand-off costs a cloud bootstrap of about three to six minutes before
preflight starts, so it pays off only when the lock wait is longer. The
session fixes nothing: on a failure, fix the branch locally and hand it off
again.

## Builder procedure

1. **First-minute checks.** Before any other work, confirm that the session
   can publish and that the setup script ran:

   ```bash
   git remote get-url origin
   git fetch origin develop
   git push --dry-run --no-verify origin HEAD:refs/heads/<branch from the task prompt>
   cat "$(git rev-parse --absolute-git-dir)/benchbox-cloud-bootstrap"
   ```

   `--no-verify` skips the pre-push hooks here only, so the dry run tests
   access and not the change. Stop and report the exact error if `origin` is
   missing or is not the GitHub repository, if the fetch fails, or if the
   dry-run push is refused. If the
   marker file is missing, run `make cloud-bootstrap`; stop if it refuses.
   Never commit as an agent or vendor identity.

2. **Scope.** Work only on the item, acceptance criteria, and path scope in the
   task prompt. If the change needs paths outside that scope, stop and report
   the blocker. Do not write tracker state; the local session owns the claim.

3. **Branch.** Use the Conventional Commit type branch (`feat/`, `fix/`, `docs/`, `test/`, `chore/`, ...) named in
   the task prompt, created from `origin/develop`. If the platform refuses that
   name, use the branch it created and report the refusal. Push no other branch.

4. **Implement** the narrowest coherent change under `AGENTS.md`.

5. **Verify.** Run the checks in the background and read the log, because some
   platforms stop long foreground commands:

   ```bash
   make cloud-verify LEVEL=tests > /tmp/cloud-verify.log 2>&1
   ```

   Share the summary table and sanitized failure IDs, not entire logs.
   The verifier filters known secret values and credential patterns before
   writing each step log. Check excerpts for sensitive data before reporting.

   `LEVEL=static` runs the comment policy, duplicate-code delta, and type
   checks. `LEVEL=tests` adds `pr-preflight`, the fast lane, and the
   medium tests selected for the changed paths. Fix every failure, then rerun on
   the final tree. A rerun after any new commit replaces the earlier result.

6. **Observe behavior.** When the change has a runnable entry point, drive it
   once through that entry point: a CLI dry run, a local DuckDB run at a small
   scale factor, or `make uat-cell` for an adapter change when Docker is
   available. Report the command and what it printed. This is observed behavior,
   not UAT or production certification. Never run live cloud platforms or
   `live_integration`, `slow`, or `stress` tests without explicit approval.

7. **Bug fixes.** Show that a new regression test fails without the fix: revert
   the fix, run the test, confirm the failure, then restore the fix.

8. **Self-review.** Review the final diff adversarially. Use a fresh-context
   subagent when the platform has one; otherwise do a separate pass that
   starts from the diff and the acceptance criteria, not from the
   implementation notes. Try to refute "this diff meets the acceptance criteria
   and is safe to merge" through acceptance coverage, edge cases and
   regressions, repository rules (`AGENTS.md`, comment policy, BenchBox
   invariants), and test adequacy. Each finding gives its location, its
   reasoning, a reproduction when one applies, and its confidence. Fix Critical
   and Required findings and rerun step 5. Report the rest.

9. **Publish.** Stage explicit paths and write durable commit messages.
   Push the session branch, then run
   `make pr-open TITLE="<title>" PR_BODY_FILE=<path>` with a PR body
   describing the change and verification. `make pr-open` reads only `TITLE`
   and `PR_BODY_FILE`, and refuses a body given under another name such as
   `BODY_FILE`. `CREATE_ONLY=1` makes it refuse, before pushing, when the branch
   already has an open pull request into any base. Do not set `READY=1`. Report the PR URL and
   exact head SHA. Never arm or merge a pull request, resolve review threads,
   change labels or draft state, or post an approval: those belong to the
   closer and the owner. After reporting, push again only when the closer
   hands back a review finding or CI failure, after disabling auto-merge.

   A cloud session redirects `make pr-open` output to a log it never displays and,
   when pr-open refuses, reports `python3 scripts/cloud_handoff.py findings <log>`:
   one line per local-review finding of id, severity, file:line and title, never a
   finding body, with URLs, addresses and secret-shaped text redacted.

   After the [gateway checks](#review-gateway-access), `make pr-open` runs
   the same review driver as CI on the committed
   `HEAD`, from a trusted export of `origin/develop` (see
   `docs/internal/review-v2.md`, Local pre-PR review), and refuses before
   any push on a DO NOT SHIP or a Critical or High defect, including one carried
   from an earlier review of the PR, a missing `TYPESAFE_API_KEY` in the cloud
   environment, a missing `review-cloud` client
   (`REVIEW_GATEWAY_URL` and `REVIEW_CLOUD_GATEWAY_TOKEN`), a secret value found
   on disk, an `origin/develop` that cannot be fetched, or an `omp` that is not
   the CI-pinned version. A Medium-only SHIP WITH FIXES proceeds. Fix a finding
   and recommit. A finding that is a false positive is disputed with
   `REBUTTALS_FILE=<json>` (finding id to a rebuttal with a line that starts `Dispute:` and cites file:line
   counter-evidence), which the reviewer that raised it re-judges; never adjudicate it yourself, because only
   the owner may, and only when the owner names the head, the finding and the decision. A review that
   cannot run cannot be disputed, so report that blocker instead. It pushes
   exactly the commit it reviewed. Never print the token, the key or the gateway
   URL.

## Builder report

Return this report to the closer and record it in the item's tracker context
when tracker access is available:

- PR URL, branch and exact head SHA;
- the `cloud-verify` summary table for that head;
- behavior commands and observed output, or why none applied;
- the regression-test proof, for bug fixes;
- self-review findings, each with its disposition;
- anything out of scope, unverified, or blocked;
- setup and verification timings from the bootstrap marker and the summary.

The report is the builder's claim, not proof. Readiness comes from the
independent review and exact-head hosted CI.

## Close-out

For an eligible PR, the closer follows `docs/agent/remote-closeout.md` without
creating a worktree. Bind the builder's reported PR and head, obtain an
independent review record, then arm through `make pr-arm-remote`. The closer
withdraws auto-merge before asking the builder for any revision.

For an ineligible PR, use a linked worktree. `make worktree-create` creates only
new branches, so check out the pushed branch directly and pin the human identity:

```bash
git fetch origin <branch>
WT="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")/../worktrees/BenchBox.wt-<slug>"
git worktree add --track -b <branch> "$WT" origin/<branch>
sh scripts/set_worktree_identity.sh "$WT"
cd "$WT"
make agent-write-preflight
```

Keep the builder's branch even if the platform assigned a nonstandard name:
the existing PR already points to it.

The builder has already opened the PR. Run the independent review and
`make pr-arm` from the close-out worktree. If CI fails after arming, start the
revision transaction with `make pr-landing-start` and
`make pr-landing-withdraw` before handing a finding or CI failure back to the
builder. Fetch its revised branch into the close-out worktree before
`make pr-landing-ready`.

The ruleset requires every review conversation to be resolved, outdated ones
included, and the builder never resolves threads. So once the revised head's
review shows a finding fixed, the closer resolves that finding's thread before
arming. A thread that carries a `Dispute:` reply stays unresolved until the
reviewer re-judges it, because a resolved thread's dispute is ignored (see
`docs/agent/pr-review-evidence.md`).
