<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Self-hosted review

`.github/workflows/review-verdict.yml` reviews every pull request (PR) with
agent CLIs, except changes confined to inert paths (see Inert-path manifest),
and posts a non-required `review-verdict` status and a review through the
owner's GitHub App. The required `review-gate` check reads that App's PR reviews
from `develop` code (see Required gate from trusted code). Policy:
`.github/review.yml`. Decision records:
`_project/decisions/oracle-review-v2-shadow-2026-10-05.md` and, for verdicts,
evidence and review rounds,
`_project/decisions/oracle-review-protocol-2026-10-08.md`.

The soundness manifest lists `.github/workflows/review-verdict.yml` explicitly,
besides covering all workflows by directory prefix, so a PR changing only this
workflow faces the same required `review-gate` as other soundness changes; an
absent, pending or failed review decision does not pass on its own.

## Theseus ownership

The reviewer engine, the gate, the local driver, the OMP maintenance commands
and the reusable review and gate workflows live in the Theseus package
(`theseus-reviewer`, repository `joeharris76/theseus`). BenchBox no longer
carries that code: module names in the sections below (`cli.py`, `local.py`,
`omp_pin.py`, `oracle_review_check.py`, `oracle_gate.py` and the rest of the old
`_project/scripts/oracle_reviewers/` package) now name modules under
`src/theseus_reviewer/` in that repository, and their unit and scenario tests
live there.

The full `_project/scripts/oracle_*` paths in Calibration, Cut-over and Required gate
from trusted code are the same modules by their former location; none of those
paths exists in this repository. Cut-over is a record of how the gate was introduced,
not a current procedure.

`gate_paths` in `.github/review.yml` and `.github/soundness-paths.txt` still list
`.github/oracle-reviewers.yml`, `.github/oracle-omp-config.yml`,
`scripts/oracle_local_review.py` and `_project/scripts/oracle_gateway_host.sh`, none of
which exists. While listed, re-creating one of them is treated as a soundness change.
They are left in place until the owner decides whether that is wanted.

To read the pinned engine's source, run
`uv run -- python scripts/theseus_cli.py --trusted-ref HEAD path`. It prints
`<install>/bin/theseus`; the source is `<install>/site/theseus_reviewer`. Do not
pick a directory under `~/.cache/theseus/installs` by hand: it holds every
past version.

BenchBox keeps the consumer side:

- `.github/workflows/review-verdict.yml` and `review-gate.yml`: thin callers of
  the SHA-pinned Theseus reusable workflows. Each caller job passes every
  `review` environment secret the callee uses by name (`NAME: ${{ secrets.NAME }}`):
  seven for the review workflow, `REVIEW_CLIENT_ID` and `REVIEW_APP_PRIVATE_KEY` for
  the gate. The callee declares them under `on.workflow_call.secrets` as
  required, so a missing mapping fails at startup instead of resolving empty.
  `REVIEW_CLIENT_ID` is the exception: a job that receives no App identifier
  fails at its first step.
  `secrets: inherit` is not used: it does not cross owners (this repository is
  owned by an organization, Theseus by a user), and against these callees,
  which declare the secrets as required, it fails at startup with "Secret … is
  required, but not provided" (https://github.com/actions/runner/issues/4453).
- `.github/theseus-lock.json`: the reviewed lock (package, version, source
  commit, artifact sha256 and two distinct https URLs, dependency hashes and
  the `matcher` entry; only the first promotion's lock carried a `bootstrap`
  record, later locks have none). Only a promotion pull request changes it,
  and the gate refuses any change that lacks the
  authenticated promotion evidence.
- `_project/scripts/theseus_bootstrap.py`: the verbatim first-stage installer.
  `scripts/theseus_cli.py` runs the first stage read from a trusted commit
  (`origin/develop` by default) with `python -I -S`, installs the locked wheel into
  an isolated hash-verified tree and runs the printed `theseus` executable. A
  refused install stops the caller; there is no fallback to an older install, an
  export directory or an ambient `theseus`.
- `_project/scripts/soundness_paths.py`: the single byte-identical vendored copy
  of the Theseus soundness matcher, pinned by the lock's `matcher` entry
  (`theseus matcher verify --copy _project/scripts/soundness_paths.py --sha256
  <entry>`). It has no default manifest: callers pass `.github/soundness-paths.txt`
  through `_project/scripts/soundness_manifest.py` or `--manifest`.
- `scripts/theseus_release_check.py`: runs on every medium-tier CI job right after
  the install warm-up. It reads the lock and asks the GitHub REST API (with
  `GITHUB_TOKEN` when present) whether `source_commit` is reachable from the
  lock repository's `main` (compare status `identical` or `behind`) and whether
  `test (py3.11)`, `test (py3.13)` and `build and installed-wheel smoke` concluded
  `success` on that commit or, when it has none, on the head of its merged pull
  request, and only when that pull request head's git tree sha equals the locked commit's
  tree sha (`GET /git/commits/{sha}` -> `tree.sha` for both); a head whose tree differs is
  refused. It requests each required check by name (`check_name`), because review
  workflows add many check runs to every Theseus commit and an unfiltered first page
  of 100 can miss the required ones. This keeps Theseus's own deterministic suite
  gating every promotion, since BenchBox no longer runs it. A byte-identity test
  compares the installed `theseus_reviewer/soundness_paths.py` with the vendored
  matcher and the lock hash.
- Policy and manifests (`.github/review.yml` with its `consumer:` and
  `promotion:` sections, `.github/review-omp-config.yml`, `.github/soundness-paths.txt`,
  `.github/inert-paths.txt`), the thin caller workflows `review-verdict.yml`,
  `review-gate.yml` and `review-request.yml` pinned to one Theseus commit, the
  gateway host script, the PR lifecycle (`pr_arm.py`, `pr_landing.py`, remote
  closeout and review), the soundness merge digest and drain report, and the
  inert-path read-index scanner and symlink guard.

Hosted review installs the lock at the gated base tip; the gate runs from a
second, separately verified install of the current base tip in its own process.
The caller workflows pass the Theseus commit twice (the `uses:` ref and
`theseus_ref`); both must equal the lock's `workflow_sha`, and
`tests/unit/workflows/test_theseus_pin_consistency.py` enforces it for every
workflow that references Theseus. The "Theseus pin bump and rollback" section of
`docs/internal/review-v2.md` covers bumping and rolling back the pin.
Before using the renamed local-review wrapper after this merge, stop local
reviews and move `~/.cache/benchbox/local-oracle` to
`~/.cache/benchbox/local-review` if it exists. Do not overwrite an existing
destination: reconcile both directories before running another review.
This preserves findings, disputes and cached decisions. `THESEUS_LOCAL_STATE`
can explicitly select an existing state directory; OMP builds remain under
`~/.cache/benchbox/omp`. Old `export/` directories under the local
state are inert and never read.

## Theseus pin bump and rollback

Theseus (`joeharris76/theseus`) is a pinned dependency. One commit SHA, the
lock's `workflow_sha` in `.github/theseus-lock.json` (equal to its
`source_commit`), names every Theseus reference in this repository:

| File | Where the SHA appears |
|---|---|
| `.github/theseus-lock.json` | `workflow_sha` and `source_commit` |
| `.github/workflows/review-verdict.yml` | the `uses:` ref and `with.theseus_ref` |
| `.github/workflows/review-gate.yml` | the `uses:` ref and `with.theseus_ref` |

A `uses:` ref cannot be templated, so the copies are kept equal by a test, not by
construction. `tests/unit/workflows/test_theseus_pin_consistency.py` reads every
workflow under `.github/workflows/`, finds each `uses: joeharris76/theseus/...@<ref>` and each
`theseus_ref:`, and fails when any ref is not a full commit, when a `uses:` ref and a
`theseus_ref` disagree, when two workflows name different commits, when any ref differs from the
lock, or when a workflow mentions the repository in a form the test does not read. A new
workflow that references Theseus is covered without editing the test.

### What a bump changes

One commit changes the lock, both callers, and, when the promoted source changes them,
the vendored matcher (`_project/scripts/soundness_paths.py`) and the policy's
`promotion.dependencies`. Nothing else moves. Policy, reviewer roles and required
checks are not part of a bump.

### Bump procedure

1. Choose a Theseus commit that is on its `main` and whose `test (py3.11)`,
   `test (py3.13)` and `build and installed-wheel smoke` checks passed.
   `scripts/theseus_release_check.py` makes the same check in CI and fails the medium-tier
   jobs when the locked commit does not meet it.
2. In a linked worktree (`make worktree-create BRANCH=chore/theseus-<version> ...`),
   change the lock (version, `source_commit`, `source_sha256`, `delta_sha256`, artifact
   sha256 and URLs, `workflow_sha`, matcher) and set both refs in both callers to the new
   `workflow_sha`. The promotion trust rules in this document ("Theseus promotion
   trust") decide what the lock must carry.
3. Run the consistency test and the caller tests:

   ```bash
   uv run -- pytest tests/unit/workflows/test_theseus_pin_consistency.py \
     tests/unit/workflows/test_review_verdict_workflow.py \
     tests/unit/workflows/test_review_gate_workflow.py \
     tests/unit/scripts/test_theseus_lock.py
   ```

4. `make pr-open` and let the gate hold the promotion until the reviewer SHIP receipt for the
   exact head and lock digest is present. A stand-in approval cannot authorize a promotion.

### What cannot be exercised before the merge

A bump branch cannot run the new pin. The `review` environment deploys only from
`develop` and `release/*` (`repo-admin-settings.md`; `scripts/ruleset_drift_check.py` fails
if the policy widens or narrows), the callee guard refuses a `workflow_dispatch` that is not
on a gated base (`develop` or `release/*`), so `gh workflow run review-verdict.yml` accepts
`--ref develop` or a `release/X.Y.x` ref only, and
a pull request run uses the callers on its base branch. Until the callers on `develop` carry the
new pin, the reviewer and gate that judge the bump are the old ones. The first run of the new
pin is therefore a run on `develop`. A release line keeps the callers it was created with.

### Checks after the merge

Run these on the merge commit, before arming another pull request. They need one pull
request whose current head has no verdict (open a throwaway draft with a trivial change)
and one with a known defect. A dispatch on a head that already has a result reposts that
result and does not exercise the new pin.

```bash
gh workflow run review-verdict.yml --ref develop -f pr=<number> -f head=<head sha>
gh workflow run review-gate.yml --ref develop -f pr=<number> -f head_sha=<head sha>
gh run list --workflow review-verdict.yml --limit 5
gh run list --workflow review-gate.yml --limit 5
gh api repos/BenchBox-dev/BenchBox/commits/<head sha>/statuses \
  --jq '.[] | select(.context | test("(review|oracle)-(verdict|gate)")) | [.context, .state, .created_at] | @tsv'
```

The pin is healthy when, on each pull request:

- the run logs `HAS_APP: true` (an empty secret still ends the job green, so a green run
  alone proves nothing);
- `review-verdict` and `review-gate` are posted for the head by
  `benchbox-review[bot]`; no `oracle-*` mirror is posted;
- the trivial pull request reaches `success` on every required gate context;
- the defect pull request gets a verdict that lists the defect, and its gate does not report
  `success`.

Each caller also ends with a `posting-check` job (`review-verdict.yml`, `review-gate.yml`)
that reads `needs.<caller job>.result` explicitly and fails when the head the run handled has
no status from `benchbox-review[bot]` in `review-verdict` (verdict) or
`review-gate` (gate), so an empty secret mapping can no longer end green while
posting nothing on a head that has no status yet. It asserts only for `pull_request_target`
and `workflow_dispatch` runs, and skips the runs the callee skips by design: sweeps (a
`sweep=true` dispatch names no pull request, so it exits at once) and
comment events, closed or draft pull requests, a base other than `develop` or `release/*`, a head that has
since moved, and a title edit for the verdict. It cannot tell a run that posted nothing from
a run the callee skipped because the head already had a decision, so a status left by an
earlier run satisfies it: a green `posting-check` proves the pin only for a head that had no
status before the run. Dispatch the checks above on such heads and record the run links in
the tracker item that carried the bump.

A `pull_request_target` run takes its policy from the branch the workflow runs on, and Theseus
posts the gate and the verdict only from the policy of the pull request's own base. For a pull
request into a `release/X.Y.x` line the run reads `develop`'s policy and posts nothing, so the
`posting-check` job dispatches the same caller (`workflow_dispatch`, `--ref release/X.Y.x`)
for the handled head, and the dispatched run decides it from the line's own policy and lock. The
job holds `actions: write` for that one call and no other grant beyond reading statuses. The pull
request run ends green once the dispatch is accepted; the required `review-gate` and
`review-verdict` statuses stay unposted, and merging stays blocked, until the dispatched run posts
them, and that run's own `posting-check` asserts the statuses exist. A callee that ended `failure` or
`cancelled` keeps the run red, and a failed dispatch fails the job.

`review-gate.yml` never cancels a run in flight: runs for one pull request queue in one
concurrency group and a newer pending run replaces an older pending one before it starts,
so it leaves no check. A run cancelled while it executed would leave its `gate / *` checks
and `gate posting check` red on the head it handled, and a dispatch or comment run that
cancelled it reports on the default-branch commit, so nothing ever replaced them. A
`posting-check` that sees a cancelled gate job still fails by design.

### Rollback

Rollback is a forward fix, not a revert of the pin commit. A lock whose `source_commit`
does not descend from the base lock's holds at plan and gate with "is not a descendant of
the locked …", and there is no override, so a revert of the pin commit holds. Trigger it
when a post-merge check fails or when reviews and gates stop posting on `develop`.

1. Revert the bad change in Theseus and release a new version.
2. In a linked worktree:

   ```bash
   make worktree-create BRANCH=fix/theseus-pin-<version>
   cd <the WORKTREE_PATH it prints>
   make agent-write-preflight
   ```

3. Update the lock, both callers, the matcher and the policy together to the new release,
   as in the bump procedure, so all three pin locations carry the new `workflow_sha`.
4. Run the test command from the bump procedure. Commit with a subject that names the
   new Theseus version, then `make pr-open`.
5. The update is a lock change: it is verified mechanically and reviewed with the rest of
   the change. After the merge, repeat the checks above.

If the bad pin stops the gate from posting on every pull request, the forward fix cannot pass
the gate either, because the gate runs from `develop`'s callers. That is a base-pinned gate
failure: follow `docs/agent/emergency-merge.md`. Relaxing the ruleset or the `review`
environment is an owner action, and an agent never takes it.

## Setup

1. Create a GitHub App owned by the repository owner with **Commit statuses:
   write** and **Pull requests: write**, installed on this repository only.
2. Before the workflow first runs, create the `review` environment with
   deployment branches limited to `develop` and `release/*`; GitHub creates a missing
   environment with no protection rules. The branch rule does not keep PR
   runs from the secrets: for `pull_request_target` it is evaluated against
   the default branch, so those runs reach them.
3. Add these `review` environment secrets:
   - `REVIEW_CLIENT_ID` (the App's client ID), `REVIEW_APP_PRIVATE_KEY`: only
     the `review` job's `Mint the App token` step, after the attempt loop and
     the redaction check.
   - `TYPESAFE_API_KEY`: only the classify step (TypeSafe's Jev model classifies
     the change), the recovery steps between loop steps (Jev classifies an
     invalid attempt), the three disk scans and the redaction step.
   - `OPENAI_API_KEY`: optional; the classify step (the OpenAI Decisions
     fallback, `classifier.fallback`, when TypeSafe is unavailable), the three
     disk scans and the redaction step. It must be a newly minted key scoped to
     Decisions classification only, and the provider key the gateway decision
     retired must be deleted and rotated before the caller mapping is enabled
     ([amendment](../../_project/decisions/oracle-reviewer-gateway-2026-10-22.md#amendment-a-classification-only-openai-key)).
     Without it the fallback ends at `classifier.unavailable_bucket` and the
     step summary warns.
   - `REVIEW_GATEWAY_TOKEN`, `REVIEW_GATEWAY_URL`: the reviewer's client token
     for the credential gateway and the gateway's HTTPS URL, held by the attempt
     loop and the redaction step. No provider key, broker URL, broker token or
     owner OMP config is stored for the reviewer; its model roles and fallback
     chains are committed in `.github/review-omp-config.yml`.
   - `TS_OAUTH_CI_CLIENT_ID`, `TS_OAUTH_CI_SECRET`: the tailnet join (a
     Tailscale OAuth client with Auth Keys write, tag `tag:review-ci`).
4. Keep provider credentials, `CLAUDE_CODE_OAUTH_TOKEN` included, out of
   repository secrets: same-repository PR workflows can read those.

The `review` job installs the pinned OMP build for its platform once and checks
its SHA-256 before running it.

### Adopted review settings

Behavior lives in the pinned Theseus release (`docs/consumer-policy.md` there);
these are the settings BenchBox sets and what each one does at its limit.

- `protocol.max_finding_rounds: 4` fails closed. After four consecutive rounds
  with findings, the next push gets one full-scope re-review that keeps every
  finding id, carry and dispute, so no open defect is dropped; it asks the
  reviewer for every remaining location of each class. Nothing ships without a
  clearing verdict, and later rounds are ordinary again.
- `brief.include_intent: true` puts the pull request title, the first 2000
  characters of the description and up to three linked same-repository issues
  at the top of the fenced change data, for gate reviews too. The text is
  untrusted data: links, mentions and credentials are removed, markers and
  HTML comments are stripped, and it is never part of a template slot. The
  template only asks whether the change does what the statement says. A local
  review uses the branch's commit messages.
- `classifier.fallback: decisions` runs only when TypeSafe is in outage (not
  when its key is missing or it answers a 4xx). Its answers follow the same
  rules as TypeSafe's: a size answer under 0.60 probability steps down one
  bucket, and gate paths force the `gate` template and at least `large`.
  `fallback_min_bucket: large` lifts a Decisions size to at least `large`, so
  the fallback can never select a reviewer below `large`; the `max` bucket
  still applies when no classifier answers at all. `classifier.size_floor`
  (1500 changed lines outside data and excluded files) likewise raises a large
  change to `large` on any backend.
- `OPENAI_API_KEY` is optional and reaches the same steps as
  `TYPESAFE_API_KEY` except the invalid-attempt recovery steps: prepare, the
  three disk scans and the verdict redaction. It never reaches the attempt
  loop, where the unconfined reviewer runs, so the rule that the reviewer
  holds no provider credential still holds for the reviewer itself. The key
  must be a newly minted, Decisions-scoped credential, never the retired
  provider key: that key has to be deleted and rotated before the mapping is
  enabled. The owner confirmed on 2026-11-11 that the environment's key is
  such a replacement
  ([amendment](../../_project/decisions/oracle-reviewer-gateway-2026-10-22.md#amendment-a-classification-only-openai-key)).
  It is scanned for and redacted like the other secrets. This accepts that the
  prepare and scan steps hold one more third-party key. Removing the caller
  mapping and the environment secret withdraws it.
- `.github/review-guidance.md` holds BenchBox conventions for reviewers. From
  Theseus v0.2.11, `consumer.review_guidance` in `.github/review.yml` names it,
  and the copy on the gated base goes into every reviewer brief as trusted
  consumer guidance. A missing, empty, symlinked, non-UTF-8 or over-16384-byte
  file makes the plan and the gate fail closed for every pull request. It is a
  gate path and a soundness path, so any edit to it needs the exact-head review
  and the owner's merge, and that review runs under the base's copy of the file.
  A test pins that its do-not-flag list never names a gate, soundness or data
  input; edits to the do-not-flag entries deserve owner scrutiny.
- From Theseus v0.2.12 four more settings are on:
  - `brief.structured_findings` asks reviewers to write each defect as
    `Problem:`, `Impact:` and `Fix:` paragraphs with short titles, and a gate
    review opens with a one-sentence decision.
  - `brief.suggestions` lets a reviewer attach a one-click suggestion block to a
    mechanical fix. It is never offered on gate or soundness paths, on files under
    `.github/`, or on files the policy names, and the committed change is reviewed
    like any other.
  - `dashboard_comment` keeps one App comment per pull request, edited in place,
    listing the verdict and open findings.
  - `check_run_mirror` publishes findings that have no thread as annotations on a
    neutral `review-findings` check run. It only warns until the App is granted
    `checks: write`.

  The dashboard comment and the annotations are non-authoritative mirrors: the
  review, its protocol record and the `review-verdict` status stay the record, and
  no reader, the gate or the digest parses either mirror. Each flag can be turned
  off on its own.

### Credential gateway

The reviewer holds no provider credential. The attempt loop runs the pinned OMP
with one environment variable, `OMP_GATEWAY_TOKEN`: a client token for an `omp
auth-gateway` on the owner's Mac. The gateway fronts the credential broker: it
checks the token, limits the client to the listed models and accounts, and
forwards with the owner's real credential, so neither the broker token nor a
provider key reaches the runner. Per attempt, the loop writes the reviewer's OMP
home into a fresh scratch `HOME` (`write_reviewer_home`, behind `cli.py
reviewer-home --home <home> --gateway-url <url>`):
`.github/review-omp-config.yml` as `config.yml`, and a `models.yml` pointing
every provider that config names at the gateway with `transport: pi-native`
and `apiKey: OMP_GATEWAY_TOKEN` (the variable name, not a value); no provider
list lives in code. An empty or non-`https://` URL is refused. Losing one
provider does not stop reviews: see
[Losing or removing a provider](review-gateway-host.md#losing-or-removing-a-provider).

The gateway answers only while the Mac is awake and online; otherwise attempts
are absent and the sweep retries (see Commands).

**Accepted risk.** The reviewer is not confined to files: it can read any file
the runner user can, including its own client token (for example from
`/proc/self/environ`). This is accepted because the token is scoped to the
listed models, reachable only over the tailnet and quick to rotate. The overlay
and prompt neutralization limit what a PR can steer it to read but are not a
boundary. Do not enable OMP's `secrets.enabled`: it restores real values into
URLs and output.

The `review` job joins the tailnet once, before the attempt loop, through
`tailscale/github-action` with the OAuth client secret pair, tagged
`tag:review-ci`; the secret is referenced only by that step and the scans and
redaction. The job holds no `id-token: write`. The step runs only when
`TS_OAUTH_CI_CLIENT_ID` and `TS_OAUTH_CI_SECRET` are set. A failed join does not end the
review; the attempt is absent.

[`review-gateway-host.md`](review-gateway-host.md) covers building, checking,
rotating and moving the gateway host, and the Tailscale OAuth client and
tailnet policy the job needs.

Without `REVIEW_CLIENT_ID`, the job fails at its first step. `REVIEW_APP_ID` stays
in the `infra` section of `.github/review.yml`, where `theseus infra` uses the
numeric id to check the private key.

## How a run works

`review-verdict.yml` has two jobs: `sweep` dispatches due retries; `review` does
everything else for one PR in one runner-pool admission
(`_project/decisions/oracle-single-review-job-2026-10-25.md`). Its `if:` admits
a manual dispatch that names a pull request and is not a sweep, a
`pull_request_target` event other than a plain edit, and a `/review` comment
from an owner, member or collaborator. A `sweep=true` dispatch runs only the
sweep and health jobs. Steps:

1. Refuse a dispatch from a ref other than `develop`, and check out trusted
   `develop` into `trusted`.
2. **Prepare** (`drive prepare`; job token and the classification keys only,
   `TYPESAFE_API_KEY` and the optional `OPENAI_API_KEY`)
   resolves the PR and head through the API, refuses closed, draft and
   non-`develop` PRs, applies the rerun rules and writes a 0600 brief. A fork's
   change outside the inert paths gets a pending status, "Not reviewed · fork PR · a
   maintainer comments /review <head sha>", and no automatic event reaches a reviewer. An
   inert-only change gets `success`. A fork PR is reviewed when an OWNER, MEMBER or
   COLLABORATOR comments `/review <40-hex head sha>` or dispatches with `inputs.head`
   set to the head; a model SHIP on that review clears `review-gate` like any other
   review, so a fork PR no longer needs an owner stand-in. The sweep retries a fork only
   when a maintainer-requested review covers its current head. The owner accepted this
   behaviour. `evidence.validated_additions` (Theseus 0.3.6) declares one entry,
   `results-seed-bundles`: a pull request that only adds result bundles
   (`*_<8 hex>.json`) and their `.plans.json` and `.manifest.json` files under
   `results-data/bundles/<benchmark>/<platform>/sf*/` (the scale segment must start with `sf`, so a scale directory named `vendor` never matches), for every benchmark id the registry
   names (each listed explicitly, so `vendor/` and the version-matrix subtrees never match), and
   changes the corpus inventory (a `derived` file, attested by `results-data` and not read),
   the compliance classes and `publication/ledger-seed.json` (both reviewed) is reviewed on
   those two files, with the added bundle diffs and the inventory left out of the brief and the status
   reading "metadata reviewed · data attested by results-data, not read", only when the
   `results-data` Actions job succeeded for the exact head; with that job missing, pending or
   failed the pull request gets an ordinary full review. The required
   `results-data` job attests them. Besides the structure and consistency checks
   (inventory, `validate_corpus.py`, mirror parity, results tests), it lists the added files
   the entry covers (`scripts/seed_addition_guard.py`; a byte-identical move of an existing bundle is not counted as added)
   and fails unless every added bundle has a sibling manifest recording the producer `ci` or
   `manual`. A manifest claiming `ci` also needs the `verify` job of
   `.github/workflows/verify-seed-intake.yml` (a `pull_request_target` run for that head on a
   `chore/seed-corpus-*` branch) to have succeeded, having matched every added file, plans
   included, byte for byte with the artifacts of a `seed-corpus.yml` run on `develop`, from
   the schedule or a dispatch and on any attempt; the guard waits up to 15 minutes for it.
   Changing a manifest that claimed `ci`, deleting it while its bundle stays, or deleting a
   `.plans.json` it still lists, needs the same proof. There are two exceptions, and both leave the
   primary bundle and every other manifest field unchanged. A pull request may delete a `.plans.json`
   companion and remove only that file's `companion_hashes` entry. It may also add `known_defects`,
   with an optional `known_defect_reason`, to a manifest that has neither, which takes the result out
   of the rankings. Changing or removing a recorded defect still needs proof. A published bundle with
   no manifest may gain one that holds only the file's identity, `known_defects`, an optional
   `known_defect_reason` and `result_source` `internal`, which keeps the origin the result already
   shows. The reviewer does not read added manifests, so the same pull request must also change
   `results-data/compliance-classes.json`, which it does read. That file records the outcome and the
   public reason of every result with a known defect.
   A manifest may also declare `plan_tier: paid`, `self_run: true` and
   `repeatable_with_benchbox_version`. The reviewer does not read them; the
   `results-data` job checks them with `scripts/vendor_condition_corpus_report.py`,
   which fails when a vendor condition is missing or a release does not match the
   one listed for that file. Inside a result file, `provenance` may hold only `source`
   and the first two of those declarations.
   The guard also fails when an added manifest carries any other field or value the stager does not stamp (for example
   `cpu_attestation`, a `funding` other than `unspecified`, or `known_defects` without producer `ci`) or records a `result_source` other than `internal` or `community` (vendor results keep the full review, and any unread addition with a `vendor` path segment is refused), because those values change a published result and the reviewer does not read them.
   A `manual` bundle needs no proof, and its data is attested by the structural validators
   alone (the data review policy in `adr-develop-corpus-archive.md`). The check proves where
   a `ci` claim came from, not that the measurements are right; they are not reproduced. Any other change,
   including a modified or renamed bundle, an `.override.json`,
   `.tuning.json` or `.applied.json` companion, a bundle in any other
   subtree (such as `vendor/` or `duckdb-version-matrix/`), or a bundle matching a
   soundness or data path, gets the ordinary full review. Every later
   step is skipped unless the plan decides `review` or a post. For a plan that
   will be reviewed it then classifies the change: it asks Jev, through
   TypeSafe's `/v1/systemone` API, for the size bucket, review capability,
   review template and per-file priority, and selects the attempt-1 reviewer. A
   classification failure (an unreachable or failing classifier, not a missing
   key) does not fail the step: when `classifier.unavailable_bucket` is set in
   the policy, as it is here (`max`), the change is reviewed from that
   bucket instead (the higher of it and the `large` gate floor), with the
   `deep` capability, the `gate` template when gate paths are touched and
   `deep` otherwise, and the summary says classification was unavailable;
   without the policy key the attempts stay pending. Before that bucket
   applies, `classifier.fallback: decisions` asks the OpenAI Decisions API the
   same questions and raises its size to at least `classifier.fallback_min_bucket`
   (`large`). `classifier.size_floor` raises any backend's size to `large` when
   at least `min_lines` (1500) changed lines remain after `data_paths` and the
   `exclude` globs, which cover lockfiles, generated pages and baseline data.
   With the fallback enabled, an outage that Decisions answers selects `large`
   or above (`huge` and `max` stay possible); only when Decisions fails too is
   the `max` bucket used.
   The bucket names the first reviewer in `.github/review.yml`;
   later slots reuse the classification and can move up the chain (see
   Rounds). Review-machinery changes always get the `gate` template and at
   least the `large` bucket. Selection skips disabled reviewers,
   quota-exhausted pools and, when the diff exceeds the brief cap, any reviewer
   that is not hard read-only with `reads_files: true`. The plan's head SHA
   feeds the next step.
3. Check out the PR head into `workspace`, as data never executed.
4. Disk scan (C4).
5. Install and verify OMP (`drive harness`), then join the tailnet; either
   failing leaves the attempt absent instead of ending the run.
6. **Attempt loop** (`drive attempts`): per slot up to `max_attempts` (five),
   select the reviewer, reset the checkout, create a fresh scratch `HOME` with
   its OMP home, run the reviewer, confirm nothing was left behind, delete the
   `HOME`, and write the slot's result file: an artifact with run ID, head SHA,
   reviewer, and a validated verdict or an absence, plus the `recovery` record
   once an invalid attempt is classified. The loop stops after an invalid attempt
   until a keyed `drive recover` step records it, then resumes (a recover and a
   resume step follow the first loop step for each slot that can still be
   followed). A
   crash or timeout still
   leaves an absence. OMP runs on a detached, credential-free head checkout: an
   empty working directory, the checkout as a read-only workspace, tools
   `read,grep,glob`, `--no-skills`, `--no-rules`, and a trusted overlay. The
   overlay turns off project MCP config, the advisor, context promotion,
   prewalk, URL fetching (`fetch.enabled: false`) and every discovery provider
   except OMP's built-in defaults, so the checkout's `AGENTS.md`,
   `.omp/AGENTS.md`, `CLAUDE.md`, editor rule files and plugins do not load. OMP
   reads any file named by an `@` mention in the prompt before a tool call
   (relative paths from the working directory), so in the change data, file
   priority and reviewer guidance the brief puts a zero-width space before an `@`
   that could name a file outside OMP's empty working directory; an `@` after
   that character starts no mention. A plain dotted name, such as `@cache` or
   `@pytest.mark.parametrize(`, is left as it is. The reviewer can report the
   inserted character as a defect in the file. `consumer.verify_invisible_claims`
   is on, so Theseus withholds one form of that claim, at any severity, and names
   it in the summary: a finding that says only that the character before a
   decorator makes a Python file invalid, when the file has that decorator and is
   printable ASCII of at most 256 KiB that Python parses. The same
   claim in other words still blocks and needs a dispute, because such a finding
   can also report a real defect. A dispute may contain `@`: Theseus drops the
   inserted character before it compares the reviewer's restatement. None of this
   confines the file tools (see Accepted risk).
   PR code never runs.
7. Disk scan (C4); `drive finalize`, which counts the attempts, re-validates
   this run's artifacts, replays selection and runs the redaction check (C5).
8. **Post.** Mint the App token, then `drive publish` runs the guard, posts
   the findings first and the `review-verdict` status last, because the status
   is the receipt: a failed findings post leaves no decisive status, so the
   sweep retries the head. It then evaluates and posts `review-gate` for the
   exact head. The retry state is uploaded only if every post
   succeeded (a separate attempt record of the same state is kept either way, so
   a failed post still counts against the retry budget), then the attempt artifacts and the captured event streams, and
   last `drive dispatch` dispatches `review-gate`. `findings_delivery` in
   `.github/review.yml`
   chooses the findings form:
   - `comment`: one PR comment, so findings never block a merge.
   - `review` (the policy value, required by the reviewer signal): one PR review
     per result on the head commit. Under SHIP WITH FIXES, a defect on a diff
     line opens a thread: multi-line when every line of its span is in the diff,
     else single-line at its first line. Other defects go in the review body
     with the summary. DO NOT SHIP opens no thread. A run with no verdict still
     posts a review explaining the pending result, so the latest review reflects
     the latest run, but only once per head and cause: the notice ends with a
     `<!-- review-unavailable: v1 <head> <cause-key> -->` marker, and a later run
     that would post the same cause for the same head posts nothing new (the
     status is still posted). A different cause posts a new notice. The ruleset requires every thread resolved, so threads
     block merges.

## Job structure and controls

The reviewer is an untrusted model in a trusted read-only harness: it can read
what the runner user can and leak it only through its published review text.
Step environment scoping alone does not hide secrets from the runner: the
initial job message can keep the App key and job token in Runner.Worker memory
all job. So, immediately before the loop, a permanent Linux prerequisite
requires Yama `ptrace_scope` 1, 2 or 3, one non-root UID, and no effective,
permitted, inheritable or ambient `CAP_SYS_PTRACE`. Yama stops a child reading
ancestor or unrelated process memory without an explicit tracing grant. This
assumes the runner grants no `PR_SET_PTRACER` access and the harness neither
runs privilege-escalation tools nor changes UID or capabilities; it is no
sandbox against arbitrary execution with the runner's sudo access. Parent step
environments stay readable, so the loop environment holds only its gateway
values. Every control is permanent, not a
one-time inspection:

| Control | Enforced by |
|---|---|
| C2 total exit | After each reviewer exit, `runner.execute` lists the harness process group and, on Linux, every orphan the loop adopts as child subreaper. Survivors are killed and the run fails closed: slot absent, loop stops, job fails, nothing posts. |
| C3 no secret in a script | The workflow test fails if any `run:` block names `secrets.*` or `github.token`; secrets reach steps only via `env:` or `with:`. |
| C4 disk scan | Before the reviewer, after the tailnet join and after the last exit, `drive scan` searches `$HOME`, `$RUNNER_TEMP`, both checkouts, `/tmp`, `/var/tmp`, `/dev/shm` and `${TMPDIR:-/tmp}` for the exact TypeSafe key, Tailscale OAuth secret and job token, deduplicating nested roots and following no file or directory symlinks. It covers the declared readable scratch roots, not every readable file. Values come from the step's own `env:`. A hit fails the job. |
| C5 redaction completeness | The `finalize` phase holds every secret the job held (gateway token, TypeSafe key, gateway URL, Tailscale OAuth client ID and secret, job token). It redacts the protocol record before it encodes the marker, then runs the redaction check, which rewrites every JSON file in the attempt and final directories (attempt, verdict, diagnostic, absence, status, comment, review, state and deferred-summary files) so no secret value survives, including one split by ASCII control characters, decodes the trailing protocol marker of each text, and fails the phase if a file is not valid JSON or a value remains in a text, a key or a decoded marker. Finalize and the attempt loop defer their per-slot and verdict summary lines to `summary.json` files (one newline-joined string, so redacting a secret cannot merge lines) that the check writes to the step summary only after it succeeds; the lines are also printed to the step log, and a few fixed status lines (selection failures, the recover step's choice) go straight to the step summary. The loop step cannot hold these: a same-user child can read its parent's environment. |
| C6 fresh `HOME` | Each attempt gets a new `mkdtemp` directory; the previous one is deleted first and the checkout reset. |
| C7 token scope | Job permissions are exactly `actions: write`, `contents: read`, `pull-requests: read`; no `id-token`, and the isolation step fails if `ACTIONS_ID_TOKEN_REQUEST_TOKEN` is present. `github.token` appears only in the `env:` of steps before or after the loop; both checkouts use `persist-credentials: false`. |
| C8 timeout budget | The job's `timeout-minutes` is `max_attempts` times the longest reviewer `timeout_minutes` plus setup, under 360; the harness timeout fires first and becomes an absence. Every phase step also carries its own `timeout-minutes`: attempt-loop steps the `max_attempts` times longest reviewer budget, every other phase at most 30. A workflow test recomputes both from the policy. |
| C9 cancellation | `cancel-in-progress` is true only for `pull_request_target`. Push and schedule runs and `workflow_dispatch` runs with `sweep=true` share one `sweep` group; owner `/review` and adjudication comments and pull request dispatches share the pull request's group with its `pull_request_target` runs; every other event gets a group of its own. A run that waits behind one in flight is held as the group's single pending run, and a newer pending run replaces the older one, which GitHub cancels. The publish and dispatch steps keep the default success condition, so a cancelled run posts nothing. |
| C10 App mint last | `REVIEW_APP_PRIVATE_KEY` is referenced by the review job's posting mint, after the loop, last disk scan and the finalize phase's redaction check, and by the sweep job's failure-status mint; the sweep job runs no reviewer, so its mint cannot leak to one. |

Redaction is accident hygiene, not a control: it matches literal and
control-split values, so an encoding defeats it. The loop environment holds the
gateway token and URL, which a same-user reviewer can read and encode-leak. The
owner accepted that with compensating controls: the `tag:review-ci` ACL
(gateway port only, tailnet-only reachability), model scope, per-client quota
and revocation. The OAuth client secret is never in the loop environment.

If any of C2 to C10 cannot pass on GitHub-hosted runners, the fallback is the
same `review` job without posting steps, plus a separate `post` job that holds
the App key and reads the uploaded artifacts.

### Review driver

`cli.py drive <phase>` is the one entrypoint that orchestrates a review. Each
phase is its own workflow step and holds only the secrets that phase uses, so
the attempt loop never sees the classifier key, the App token or the App
private key. The workflow keeps only the steps the environment forces
(checkouts, uv, the tailnet join, the App-token mint, artifact uploads) and one
step per phase invocation; every phase step has its own `timeout-minutes`.

| Phase | Does | Secrets it holds |
|---|---|---|
| `prepare` | Plans the review, then classifies the change for attempt 1 (a classification failure leaves the attempts pending, it does not fail the step). | job token, TypeSafe key |
| `harness` | Installs the pinned omp build from the policy and records its version; a failed install leaves the attempts absent. | none |
| `scan` | Searches the declared scratch roots for the exact TypeSafe key, Tailscale OAuth secret and job token. Runs before the reviewer, after the tailnet join and after the last exit. | TypeSafe key, OAuth secret, job token |
| `isolation` | Verifies the Linux process isolation prerequisite; fails closed. | none |
| `attempts` | Runs attempts until the chain stops or an invalid attempt needs a recovery judgment. | gateway token and URL |
| `recover` | Asks the judgment service how to recover the last invalid attempt. | TypeSafe key |
| `finalize` | Counts the attempts, validates and decides, writes the status, comment, review and retry state, then redacts every secret value from the results. | every secret the job holds |
| `publish` | Runs the guard, posts the comment and review, then the verdict status as the receipt of those posts, then evaluates and posts `review-gate` for the exact head from the trusted checkout with the same decision `review-gate.yml` uses, and reports `skip` and `state_recorded`: the attempt record is uploaded whenever the finalize phase wrote a state and the guard did not report a skip (so a failed mint or a crashed publish still counts the attempt), and the retry state only after the posts succeeded. A failed comment or review post leaves no decisive status for the head, so the sweep re-reviews it within the retry budget. A refused gate post is a warning, not a failure: the dispatch and the sweep post it again. With the App configured it fails before the guard when the App token or job token is empty; without the App it logs the result and still records the attempt. | App token, job token |
| `dispatch` | Dispatches `review-gate` for the reviewed head when the pull request's base is `develop`; runs after the uploads so a failed upload withholds it. | App token, job token |
| `sweep` | Dispatches due retries. | job token, App token |

Phases pass state through files under `$RUNNER_TEMP` (`review-plan`,
`review-classification`, `review-attempts`, `review-final`) and report through
step outputs (`prepare`: `decision`, `post`, `pr`, `head_sha`; `harness`:
`state`; `finalize`: `state`, `comment`, `review`, `has_state`, `attempts`;
`publish`: `skip`, `state_recorded`), so `recover` and
`attempts` alternate in fixed workflow steps because a judgment key cannot
share an environment with the reviewer. The `harness` and `prepare` phases run
under `uv` with `pyyaml` because they read the policy; the others use the
runner's `python3`.

The environment adapter supplies what differs by execution environment: the
pull request number and repository, the scan roots and secret names, the
isolation capability, the harness install, the credentials and the result sink
(`GitHubSink` posts). The CI adapter is `CiEnvironment`, which reads them from
the step environment; the commands underneath still read the run identity and
event payload from the GitHub Actions variables (`GITHUB_RUN_ID`,
`GITHUB_EVENT_NAME`, `GITHUB_EVENT_PATH`).

The characterisation tests in `tests/integration/review` run the same phases
against recorded outputs, and a Linux-only leak test reads `/proc/<pid>/environ`
of every ancestor of the reviewer up to the step process and asserts that none
holds the classifier key, the App token, the App private key or the job token.

## Inert-path manifest

`.github/inert-paths.txt` is the source of truth for code-driven review and
coverage scope: `glob` lines exempt broad prose and `except` lines keep
machine-read documents in scope (exemptions minus machine-read exceptions). The
`classifier.exempt_paths` policy key is gone and parses as empty. The Python
consumers (`oracle_review_check.py`, the reviewer classifier,
`coverage_test_selection.py`) read the manifest through
`_project/scripts/inert_paths.py`; soundness and gate paths take precedence.
`.github/path-filters.yml` does not read it: its `code-ci` list hand-maintains
the machine-read documents routed to code CI.

The gate machinery, including `review-gate.yml` and `oracle_gate.py`, is listed
in `classifier.gate_paths`, so changing it is always classed as a gate change.
When the changed-file listing is shorter than the pull's changed-file count
(GitHub caps it at 3000), the plan holds the head pending for owner review with
that reason: it neither declares the change exempt nor reviews a partial view,
because the unlisted files are unknown.

Add an `except` line to keep a document in review scope; remove it to return the
document to inert. Every `except` line must match a tracked path
(`test_every_exception_matches_a_tracked_path`), which is why the assignment
seed `scripts/*.md` was dropped. The guard also fails when live scanning finds
an inert-path reference without an exception
(`test_guard_reports_no_unexcepted_inert_references`).

`_project/inert-doc-readers.json` maps each machine-read document to the tests
that read it, so a docs-only change selects its readers and escalates only when
nothing reads the document. A test reads a document when its source names the
path, when it holds a path string constant naming the file or a glob whose
first segment has no wildcard (`docs/agent/*.md`,
`.claude/commands/*.md`), or when a module the test imports or names by path
does so through an exact path, constant or glob. Bare file names inside such a
module, bare directory constants (routing prefixes), recursive globs such as
`docs/**` or `**/*.md` (routing filters), and modules further down its imports
are not followed. These indirect reads
extend only the reader index, not the inert-path
guard. It is
checked in so the mapping is reviewed like code and CI verifies freshness
(`test_checked_in_readers_match_the_rebuilt_index`). Regenerate with `python3
_project/scripts/inert_paths.py --regenerate-readers` and commit.

## Rounds

The reviewer keeps its history in its reviews. Each decisive review ends with a
hidden marker, `<!-- review-protocol: v1 ... -->`, written by code after the
sanitised model text (which cannot contain an HTML comment; defect file paths
are escaped likewise). It records cycle and round, round kind, decision, head,
base branch, reviewer, size bucket (`tier` field), strike count, open defects
with ids, and each changed file's identity hash (8-hex path hash, 16-hex
identity hash). A marker over 4 KB keeps only the aggregate digest, computed
from the full-length identity hashes; the per-file map fits about 200 changed
files with 10 open defects, about 210 with none. Without the map every file
counts as changed, so a larger PR gets a follow-up on every file after each
push. `plan` reads every review from the App's Bot account, all pages, ignoring
dismissed and markerless reviews. More than one marker in a review, an
undecodable marker, or an unreadable review list holds the result pending.
Pending results write no marker.

A file's identity is its old and new path, old and new mode, and full merge-base
and head blob ids. In CI the files API supplies paths and head blob id and the
recursive git trees of merge base and head supply modes and blob ids; locally
`git diff --raw --full-index --no-abbrev` against the merge base supplies the
same six fields, so a PR has one digest in both places. An added or removed file
has mode `000000` and blob id forty zeros on the missing side. The patch digest
covers every changed file, prose included, and alone keys carries, strikes and
forced re-review budgets. If any field is unreadable (truncated file list or
tree, a head blob id disagreeing with the tree, an unresolvable merge base) the
digest is `unread-<head>` and nothing carries.

The marker is not signed, so an account with write access could rewrite it by
editing the review. The planner, the post guard, the merge digest, finding
deduplication and dispute binding therefore fail closed on edited App objects.
`plan` and the guard read every App review's `lastEditedAt` and
`includesCreatedEdit` in one batched GraphQL call (the `review` job's
`pull-requests: read` token is enough). An edited App review, marked or not (so
a stripped marker cannot hide a record), holds the result pending, and no marker
from it ever drives a carry, a follow-up scope or a strike count. If the edit
state cannot be read (a GraphQL error, a review without a node id, a missing
field) the `prepare` step fails and posts nothing, so a decided head keeps its
latest status. The guard lets a planned hold post its pending status, but fails
the run when the history it re-reads has an error the plan did not see (an edit
that landed after the plan), and when it cannot re-read the history after its
three tries, instead of posting unconfirmed.

Before a carry is planned, the recorded decision is checked against the App's
own `review-verdict` status for the reviewed head: only statuses created by the
App's Bot account count, the one whose description carries the record's
`[run <run id>]` is chosen, and when several qualify the one created nearest the
review's submission wins (the run id is the workflow run's `GITHUB_RUN_ID`, which a re-run attempt keeps; a record with no run id considers every App success
or failure, and a non-`SHIP` record falls back to the App statuses without a run
uuid, because only success statuses carry one). The status must be `success`
exactly when the decision is `SHIP`; `SHIP WITH FIXES`, `DO NOT SHIP` and
`REFUSED` require `failure`. A mismatch or a missing status holds the result
pending, and a status list that cannot be read fails the `prepare` step.

| Situation | Action |
|---|---|
| No marker yet | first round: a full review |
| Three DO NOT SHIP decisions | refused: one review per head, no reviewer runs |
| The latest decision is on this head | nothing runs |
| Base branch changed | new cycle with a full review; strikes are kept |
| Patch digest unchanged (the merge-base diff is byte-identical) | the decision is carried to the new head |
| Latest SHIP or SHIP WITH FIXES, patch changed | follow-up on the changed files |
| Latest DO NOT SHIP, patch changed | new cycle with a full review that quotes the previous summary |
| Author rebuttal (`/review` comment, or a push after a `Dispute:` thread reply), head unchanged | forced follow-up that rejudges the disputed defects, at most twice per patch |

A base-commit move alone does not restart a cycle. A decision carries only on a
full-length digest match, so a rebase changing any touched file, a moved hunk,
or a mode, rename or binary change gets a fresh review. A truncated file list,
unreadable blob ids or a file leaving the PR never carries; each, like a changed
digest whose per-file hashes do not show which file changed, gives a follow-up
on every file. Since the digest also keys strikes and forced re-review budgets,
a rebase onto a `develop` that changed one of the PR's files is a new digest: it
can add a strike if refused and starts a new forced re-review allowance. A
rebase leaving the merge-base diff byte-identical keeps digest, strikes and
allowance.

A follow-up brief lists earlier defects by id (D1, D2, ..., numbered by code
within a cycle) and asks for each to be marked fixed, not fixed or withdrawn,
with evidence; no status means not fixed. Unfixed earlier defects stay open. A
new defect counts only in a file changed since the last review; new defects
elsewhere are listed as not counted, collapsed and capped at five. More than 10
open defects give DO NOT SHIP. The previous reviewer goes first unless the
follow-up's own bucket names a larger one, as for a push touching review
machinery. Follow-ups run for every size bucket.

Follow-up scope preserves every exact changed-path match and additionally
compares Unicode NFC forms and symlink aliases resolved inside the head checkout.
A case-only citation matching one changed path uses that path, unless the cited
path exists in the head checkout as its own file, which is never folded; an ambiguous
case-only match still counts against the decision rather than disappearing.
Canonical matching can only bring findings into scope. Findings on genuinely
unchanged files remain not counted, and aliases resolving outside the checkout
do not establish a match.

A forced follow-up rejudges rather than skips. Its brief lists each disputed
thread under "Disputed findings", keyed by the finding id from the thread's
hidden marker, with replies quoted as data. Only disputes bound to a
current-cycle prior finding are enforced, shown and published; stale or unknown
disputes stay data. Each keyed disputed finding needs an explicit disposition:

- **Withdraw**, citing an examined head-commit file and line that refutes it.
  Withdrawing grants the rebuttal, so concedes must be set; withdrawing without
  conceding is invalid.
- **Maintain** as not fixed: set concedes to the JSON boolean true or false
  according to whether the rebuttal holds, and cite an examined head-commit file
  and line that answers it, or an examined reproduction script as `repro: path`.
  Conceding while keeping the defect not fixed is invalid.

Both also name the rebuttal they answer in `claim`. When several replies are
shown, `claim` must restate one of them exactly. When only one is shown and the
disposition gives evidence, `claim` may be empty or cut short, but any text in it
must match the start of that reply, so a rebuttal planted in the change is still
rejected.

The response template shows concedes as null, correct for an undisputed defect;
a disputed defect left null is malformed, as is a missing disposition or a claim
that breaks the rule above. A malformed disposition invalidates only a verdict that
would ship, and that attempt is classified by Jev (see Rounds). On any other verdict the defect is kept
open, the problem is published as the defect's evidence, and the decision stands. A maintain or fixed
disposition whose citation does not verify is not invalid: the defect stays open
and the disposition is published with the evidence gap. A demoted withdrawal or
fix is judged exactly as a maintain, so its concedes and claim cannot invalidate
it. A keep-open verdict is never discarded or rerolled; only the safe direction
is taken. A citation may name any path the verdict schema accepts, including
spaces, `+`, non-ASCII characters and a leading hyphen, but never `..` or an
absolute path, and its exact path must be in the credited read set. A reply or
reviewer claim is sanitized to a stable canonical form, so replaying a recorded
verdict never changes a claim that already matched. A withdrawal without a verified file-and-line citation counts as not
fixed (the head-commit existence check still runs when citations are marked), as
does a defect marked fixed on an unchanged patch, so only evidenced dispositions
leave the open list; withdrawals are reported separately as never defects. Every
disposition and its evidence is published under its finding in the review body;
if the body would exceed the cap, finding details shrink first and no
disposition line is dropped. A citation is a repository-relative path then
`:line`, and the path may be hidden (`.github/...`) or extensionless
(`Makefile`); it verifies only when that exact path was read at the head commit.
An override note the reviewer appends to a disposition's evidence survives the
artifact replay: replayed evidence may exceed the reviewer's 1000-character cap
by up to 1000 characters, and the published body still shrinks to its cap.

A thread reply is a keyed dispute only if it is from an owner, member or
collaborator other than the reviewer bot, has a line starting `Dispute:` stating
the case against the defect, and sits on a thread carrying the hidden finding
marker. Other accounts' replies never reach the brief or force a re-review. A
`Dispute:` reply on a markerless thread is shown as data and forces nothing. A
plain acknowledgement such as `done` is not a dispute.

Forced re-reviews run only after SHIP or SHIP WITH FIXES, never after DO NOT
SHIP. A `/review` comment on the same head with an open, keyed `Dispute:`
reply takes this path through the verdict workflow, and the hourly sweep
re-dispatches a head whose open `Dispute:` reply is newer than every verdict run
on that head. No workflow runs on review-comment events themselves. Up to two
dispute rounds per patch digest are exempt from the daily retry budget and the
doubling backoff and are not counted against them; a third is refused with a
message naming the escalated findings and the owner adjudication grammar. Empty
commits and byte-identical rebases keep the digest and so share its allowance.
Ordinary follow-ups never consume it, and a push disputing nothing is carried,
not rejudged.

A finding that stays open in both dispute rounds of one patch digest is
escalated: the verdict record lists it under `escalated` and the status
description ends `; escalated D<n>`. The gate's waiting message then names the
owner action. The owner (an attester account, as for stand-ins) resolves it with
a top-level PR comment that is exactly `Review adjudication: WITHDRAW D<n> -
<reason>` or `Review adjudication: MAINTAIN D<n> - <reason>`, unedited, posted
after the review that escalated it and while that review's head is still
the PR head. The verdict workflow admits the comment, runs `plan` with no
reviewer attempt, and posts a carry-kind review and status with an
`adjudicated` entry. `WITHDRAW` removes the finding from the open set (SHIP when
none remain); `MAINTAIN` keeps it open, closes its dispute, and leaves the head
blocked until a fix. Like stand-ins the control is audit-only because agents
share the owner account, so an agent posts an adjudication only when the owner
names the PR, head, finding and decision in the current request, after an
`Owner instruction` comment. The merge digest lists adjudications and flags one
with no preceding `Owner instruction` comment. `review-gate` never parses
findings.

The same owner comment also settles an open finding carried as a claimed prior from
the local findings record (its title begins `(claimed `), with no escalation needed:
`WITHDRAW` removes it from the open set and `MAINTAIN` keeps it open. The ruling needs
the head's latest review to be SHIP WITH FIXES, the finding to be open on it, and the
finding to be either escalated or claimed; reviewer-written titles that begin
`(claimed ` are rewritten so a reviewer cannot make a finding look claimed. The local
record's claims still never close a finding or count as a strike. A comment starting
`Review adjudication:` that cannot apply (not from an attester, edited, malformed,
unknown or already closed id, or a finding that is neither escalated nor claimed) changes
nothing, and the gate's blocked message names the reason and the comment (for example
`Blocked · owner adjudication ignored · D9 is not an open finding on this head
(joeharris76: 'WITHDRAW D9 - ...')`) instead of dropping it silently; a ruling aimed at
another head is reported only in the verdict plan summary.

The reviewer never resolves a thread: a follow-up lists defects it verified fixed,
and the author resolves those. Each new thread carries a hidden `review-defect:
c<cycle>-D<n>` marker before its `review-finding` fingerprint, which stays last.

After three DO NOT SHIP decisions on distinct patches of one PR, the reviewer
posts a refusal (`failure`, `Decision: **REFUSED**.`) once per head and reviews
no more. Carried and refused records do not count, and the strike count never
drops below the retry state artifact's. Reopening does not reset it; a new PR
does, so the limit is friction against review loops, not a security control. A
stand-in attestation still works on a refused PR.

Before posting, the `review` job re-reads the review list and posts nothing if
the head already has a marker, so two runs cannot both post for one head. It
tries three times about two seconds apart; if every try fails, or an App review
was edited, the guard step fails and nothing is posted: the head keeps its latest
status and a later run decides it. A run that skips posting, or whose status post
failed, uploads no retry state and adds no strike. A manual run still uploads
an attempt state before posting, even when the App token or the guard step
failed, as long as the redaction check passed: it carries the current head, the
consumed retry and the run's time as `attempted_at` (with the `unpublished`
pending cause when the head had no state of its own), so a failed post can
neither skip the daily budget nor the backoff. `attempted_at` anchors the
backoff; `updated_at` stays at the first attempt and anchors the window in which
the sweep counts failed runs, so repeated failed posts still reach the
failed-twice pending status. The sweep retries an `unpublished` state within the
usual backoff and budget, or surfaces it once two runs since the first attempt
failed without a result.

`post` drops any finding matching an open review thread from this App by file
and normalized title, unless the new one is more severe. Each new thread carries
a hidden `review-finding` marker with that fingerprint. A dropped finding still
counts toward the result and is listed in the review body. An open thread whose
first comment was edited is ignored for this: its fingerprint never suppresses a
finding. A dispute under an edited App first comment is never bound. If a
thread's edit state cannot be read, nothing is deduplicated and no dispute is
bound.

A defect on a line outside the diff still fails the review. It cannot be a line
comment, so the body lists it with a note that it counts like the others;
otherwise a real defect citing an unchanged line would pass.

Reviewers run one at a time; a decision stops the run. The chain starts at the
bucket's reviewer (for a follow-up, the previous reviewer if it belongs to a
larger bucket), then takes larger buckets' reviewers in size order, skipping any
whose harness, model and effort match one already in the chain: `trivial` and
`small` share `@smol`, so a run never spends slots on both. A reviewer absent as
`incomplete`, `empty` or `error` runs once more before the chain advances, so at
most two counted attempts per reviewer and `max_attempts` per run. An attempt
that failed on the provider the reviewer was sent to is not counted (see below).
An `invalid` attempt
(a reply that fails validation or the dispute contract) is not retried by a fixed
rule: after it, Jev (TypeSafe `jev-1.14.0`, the session that classifies the
change) answers one choice question as `retry`, `stop` or `escalate`. Its state
holds only the redacted validation message, the reply's keys-and-types
fingerprint, the reviewer tier and model role, the attempt number for that
reviewer and the earlier invalid messages of the run; never raw reply text, diffs
or secrets. `retry` runs the same reviewer again, at most twice per reviewer (a
retry beyond that becomes `escalate`); `escalate` moves to the next reviewer;
`stop` ends the run pending with "stopped: the process is blocked (<message>)"
and posts nothing that passes. A stopped run is recorded with the `stopped` pending
cause: the sweep never re-dispatches it on the same head, and only a manual
`/review` (within the usual backoff and budget) or a new head runs it again.
When Jev is unavailable, no key is set (a local
review without one), the connection drops mid-reply, the answer is not one of the three labels, or its
confidence is below 0.60, the run retries the same reviewer once and then stops;
it never escalates without a Jev answer. The answer, its probability and
confidence, or the fallback reason, are stored on the attempt artifact
(`recovery`), so replay reproduces the choice and rejects an attempt that
contradicts it. The Jev call counts against no reviewer slot. In CI the loop
holds no judgment key, so it stops after an invalid attempt, a keyed step
(`recover`) records the recovery, and the loop resumes; locally one process does
both. A recovery never makes a decision pass. A `quota`, `auth` or `error` absence
from the provider the reviewer was sent to reruns that reviewer on its next
provider and does not count as one of its two attempts. Never retried: a
decision; any other `quota` or `auth` absence; a `timeout`; a reviewer job that
did not finish (`ensure-attempt` records it with the fixed `JOB_FAILURE_DETAIL`
detail); a reviewer selection would skip (disabled, out of quota, or unable to
take the brief). Selection and artifact replay share this rule, so a third
counted attempt of one reviewer, or any attempt after a decision, is rejected. If every
reviewer is absent or skipped, the run stays pending. A SHIP from the first
reviewer that answers ends the run like any decision.

An OMP event stream ending with no final assistant text (for example after a
tool call) is absent as `empty`, detail "the reviewer ended without a final
answer", and is retried. Prose or malformed-JSON final text, and OMP output that
is not an event stream, is `invalid` and goes to Jev.

The review body lists every absent attempt under "Reviewers not available" as `-
<reviewer> (attempt <slot>): <cause>`, where the cause is a fixed plain-English
sentence for the kind of absence (quota, authentication, timeout, invalid or
empty answer, incomplete read, provider error, run failure, too large), followed
for an invalid attempt by `; recovery: <choice> (Jev, probability, confidence)` or
`; recovery: <choice> (fallback, <reason>)`. A provider is named only when the
run routed through it. The attempt artifact's free-text detail and the
reviewer's raw response are never published there, so the line cannot carry
reviewer text; the detail stays on the artifact.

## Decisions

The canonical schema-2 response has seven reviewer-supplied properties: `status`
(`complete` or `incomplete`), `incomplete_reason`, `decision` (`SHIP`,
`SHIP_WITH_FIXES`, `DO_NOT_SHIP`, or `NONE` when incomplete), `summary`,
`files_examined`, `defects` and `prior_defects`. The reviewer adds the computed
`defect_count` to stored verdicts; reviewers cannot set it. Stored artifacts
must match the canonical fields strictly.

Only reviewer ingress normalizes known harmless drift:

- Missing `incomplete_reason` becomes empty; missing `summary` becomes empty
  except for DO_NOT_SHIP, whose summary is the published rationale.
- Finding metadata `line_note`, `end_line_note` and `detail_extra` is removed.
- Prior metadata (`severity`, `file`, `line`, `end_line`, `title`, `detail`) is
  not removed: a prior entry must hold exactly `id`, `status` and `evidence`, so
  a current finding filed under the priors cannot pass as a judgment.
- An object keyed by prior ID becomes a list. An omitted embedded ID comes from
  the key; an embedded ID must agree once the supported `#` prefix is removed.
  Duplicate normalized IDs stay invalid.

Duplicate JSON keys at any depth, unfilled template placeholders, unknown
top-level keys, reviewer-supplied defect counts and missing decision-bearing
fields stay invalid. No finding is discarded or given an invented location.
Applied rewrites are recorded in the diagnostic. Invalid JSON keeps a redacted
final-message tail; parseable invalid output also gets a bounded keys-and-types
fingerprint, never field values.

`tests/fixtures/review_candidates/pr3237_missing_text_fields.json` preserves
already-redacted decoded payloads (not raw transcripts) from the attempt
diagnostics of runs `39662535698` and `39669405558`. Both keep the unfixed prior
finding rather than becoming approvals after normalization.

The brief asks for must-fix defects only, at most `protocol.max_defects` (10),
and for DO_NOT_SHIP when the change needs rework or more defects would be
needed.

The prompt ends, after the fenced change data, with a response template: JSON to
populate, not an example or schema. It holds the seven verdict keys with
placeholders from `verdict.RESPONSE_PLACEHOLDERS` (line `0`, `end_line` null)
and, in a follow-up, the actual prior defect ids, revalidated against the id
grammar, with unfilled `status` and `evidence`. Ingress rejects any remaining
placeholder. The three prompt templates (`standard`, `gate`, `deep`) are at
version 2.

The code, not the model, decides, and the stricter outcome wins:

| Reviewer reports | Result |
|---|---|
| SHIP, no counted or open prior defects | SHIP |
| SHIP_WITH_FIXES, no listed or open prior defects | absent (`invalid`), never promoted to SHIP |
| SHIP that still gives an `incomplete_reason` | absent (`invalid`); a reviewer that could not finish never ships |
| SHIP that marks an earlier defect fixed or withdrawn with empty evidence | absent (`invalid`); clearing a blocker needs evidence |
| SHIP_WITH_FIXES, only out-of-scope follow-up findings | SHIP; findings are disclosed as not counted |
| SHIP or SHIP_WITH_FIXES, 1 to 10 defects | SHIP WITH FIXES |
| more than 10 defects | DO NOT SHIP; the defects are dropped and the summary notes the count |
| DO_NOT_SHIP | DO NOT SHIP; the summary is kept, at most 1500 characters |
| `incomplete` | the reviewer is absent (`incomplete`); it runs once more, then the next one runs |

Severity orders the list and never gates: any listed defect, even Low, makes
SHIP WITH FIXES. SHIP posts `success`; SHIP WITH FIXES and DO NOT SHIP post
`failure`. The body opens `### review-verdict: <state> for <sha>`, then a
`Decision:` line. Reviews before 2026-10-09 opened with `### oracle-review-shadow:`; the merge
digest reads both permanently since it reads merged history. More than 10
defects is not an invalid verdict, because every reviewer would then fail in
turn and leave the PR pending.

## Model selection

Each reviewer in `.github/review.yml` names an OMP role alias, not a
model: `trivial` and `small` use `@smol`, `medium` `@default`, `large`
`@review`, `huge` `@plan`, `max` `@slow`. The committed
`.github/review-omp-config.yml` maps each alias to a model (`modelRoles`) and
each primary model to its fallback chain (`retry.fallbackChains`). Chains are
keyed by primary model id, not role: on the pinned OMP build a role-keyed chain
makes every `--model @role` walk the `default` chain, while a key containing `/`
matches by model and restores each role's chain. `retry.fallbackOn` is
`usage-limit`, so within an attempt OMP walks the chain only on a usage limit; a
revoked token, out-of-scope model or outage fails the attempt. Theseus walks the
same chain between attempts: when the provider the reviewer was sent to fails
with a usage limit, an authentication error or an outage, the reviewer's next
attempt starts on the next provider in the chain, and the attempt artifact
records the model it was sent to. Roles and chains change by PR to that file, which must not use
role-name keys. A model has at most one chain for its bare id and one for each
effort. A key that names an effort, such as `anthropic/claude-opus-5-6:max` for
`@slow`, wins over the key for the bare model, both in OMP and in Theseus's
provider-loss selection. An empty `effort` takes the role's thinking level.

`@smol` maps to `openai-codex/gpt-6-luna:xhigh`, first usage-limit fallback
`anthropic/claude-sonnet-5-6:medium`. `trivial` and `small` are in the `codex`
pool, all other reviewers in `claude`, so a quota absence on one provider leaves
the other's reviewers available. Rationale, including dropping Claude Haiku:
`_project/decisions/oracle-small-reviewer-model-2026-10-23.md`.

Other repositories can read these settings instead of keeping copies. A
repository whose review policy sets `consumer.omp_source` to this repository's
`develop` branch and `.github/review.yml` uses the `omp` section of that file and
`.github/review-omp-config.yml` from its next review on. Theseus,
`benchbox-datagen` and `benchbox-sqlglot` do this. A model change is then
one pull request here, but a bad one affects every such repository at once. To
undo it, revert the pull request here, then rerun the gateway host's `gateway`
step if the set of models changed. An `omp` change still needs the owner's
candidate evidence on its pull request.

Reviews record the policy's reviewer name, not the answering model. They do not
exclude the author's model family: the owner chose role-based selection with OMP
fallback over family exclusion.

## Evidence that a review happened

A defect-free verdict can be hollow: a reviewer that could not read the files
may still answer. For a file-list brief the job checks a verdict that would ship
against the head checkout before recording it: the trace must show a successful
read of each required file and `files_examined` must name it; a failure records the reviewer absent (`incomplete`) and the
required files it left unread on the attempt artifact (`absence.unread`). The
same reviewer then runs once more. Its brief marks those files in the fenced
"Required reads" list, taken from the plan's required list intersected with the
recorded list, never from reviewer text, and carries a fixed "Earlier attempt
feedback" note that holds only their count, so author-chosen file names stay
inside the data fences. If the retry also fails the check, the chain advances
and the next reviewer's brief carries neither mark nor note. With no verdict the
run stays pending. The check is an exposure check, not a quality check: it
confirms the required files were read and named, not that the review of them was
sound, and it does not apply to an inline brief or to a verdict that does not ship.

- Every defect must cite a head-commit file and a line within it. One that does
  not is kept, noted as citation not found, so it still fails the change;
  discarding the verdict would hand the change to a reviewer that might pass it.
- In `file-list` mode (the brief lists files instead of the diff), the brief
  names the required reads explicitly: the plan's `evidence_files`, each with its
  line counts, under "Required reads". Every other changed file (inert, exempt or
  deleted) is listed under "Not required reads". The brief says each required
  file needs its own direct read, that reading the staged pull request diff does
  not count, and that one-line and low-priority files are included. A verdict
  that would be SHIP must name in `files_examined` every soundness-path file
  under review still present at the head (in a follow-up, those changed since
  the last review), and OMP's event stream must show a successful `read` of each
  or a `grep` whose requested path is that single file. This includes a
  follow-up whose only defects are in unchanged files, since those are not
  counted and it would ship. A failing verdict (DO NOT SHIP, a counted in-scope
  defect, or an earlier defect not fixed) needs neither. A multi-path or
  directory `grep` credits nothing, and `details.files` is ignored: it lists
  matches, not reads. The recorded transcript
  (`tests/fixtures/review_candidates/omp_candidate/omp_multi_turn_review.jsonl`) keeps grep
  match metadata (`files`, `fileMatches`, `matchCount`, `fileCount`) apart from
  the rendered `displayContent` with its own `truncated` flag, and its only grep
  is untruncated, so `files` is unproven under truncation.
- An inline brief carries the diff; no read is required.
- Read credit is exact-path equality after normalisation, never prefix or
  sibling. `read` and single-file `grep` accept the documented selectors:
  `:raw`, `:N`, `:LN`, `:N-`, `:N..`, `:A-B`, `:A..B`, `:LA-LB`, `:A+C`, `:-N`,
  comma lists such as `:1-12,-15`, and `:raw` with a range in either order. A
  computed `?q=` read, `:conflicts` and `:img` credit nothing: a query returns
  whatever it computes (one character was observed). A committed file named as a
  selector-shaped variant of another (`a.py:raw`, `a.py:conflicts`, `a.py?q=.x`
  or `x.whl:pkg/m.py` beside committed `a.py` or `x.whl`) is ambiguous, since
  OMP's resolution order is unverified, so neither is credited from that read.
- A successful read of an archive listing or member (registered archive
  extension, inside the checkout) credits only the archive; a member path never
  credits a repository file. An error, binary-entry notice, `?q=` or `..`
  member, no match, directory, `;`-joined read including an archive member,
  sibling or outside path credits nothing. Out-of-bounds line reads and
  notice-only reads stay with `review-verdict-labels-unreviewed-bytes` and
  `oracle-read-evidence-tightening-20261008`.
- The evidence check is an exposure check: it confirms that the required files (the plan's
  in-scope, non-deleted reviewed files) were exposed to the reviewer, not whole-file or semantic proof of review. Two classes
  of files are exempt from the per-file read requirement while staying in the
  diff the reviewer is given; in a follow-up round, prose files outside the scope
  leave the reviewed-files list, though a non-partial inline diff still carries them:
  1. Binary files: a diff `Binary files ... differ` or `GIT binary patch` notice, taken from the
     plan's diff, only nominates a file. The exemption applies only to font files (`.eot`, `.otf`,
     `.ttf`, `.woff`, `.woff2`), which the harness cannot read, when the head checkout holds a
     regular file inside the workspace for them and its first 8000 bytes contain a NUL byte.
     Archives, images, PDFs and every text or unknown type (sql, csv, json, yaml, md, py, txt,
     no extension), a `.gitattributes` `-diff` rule and a bare notice never exempt; an archive
     listing read credits the container. A deleted file has no head content and is never a
     required read.
  2. Prose files: matched by the exemption list in `develop`'s trusted `.github/review.yml`
     (`evidence.exempt_paths`: `README*.md` and `CHANGELOG*.md` at any depth, and `docs/*.md`).
  Protected files are never exempt, even when they match the prose list or hold NUL bytes: soundness
  paths (including every `.gitattributes`), gate, logic and data paths, and machine-read docs. A
  rename is protected when either its old or new path is. The plan records them in
  `evidence_protected_files` using the trusted `develop` soundness manifest, inert-path manifest and
  policy (the local runner reads all three from the base ref), so a branch edit of
  `.github/soundness-paths.txt` or `.github/inert-paths.txt` cannot widen the exemptions in CI or in
  the local runner. A plan without that list treats every required file as protected.
  Exemptions never waive the baseline: a verdict that ships still needs at least one successful read
  or grep in its trace.
  Two cases leave changed files unread, and their attestations differ. Generated baseline
  data (`evidence.derived_paths`, below) is rebuilt byte for byte from verified source
  runs. Added seed bundles and plans (`evidence.validated_additions`, `results-seed-bundles`)
  are attested by the required `results-data` job: each bundle must record its producer, and a
  bundle claiming `ci` is matched byte for byte with the artifacts of a `seed-corpus.yml` run on
  `develop`, while a `manual` bundle is attested by the structural validators alone; their
  numbers are not reproduced.
  `evidence.derived_paths` names the fast-tier baseline data (`tests/fixtures/fast_tier_baseline/`
  `manifest.json` and `tests-NN.json`), its `SUMMARY.md`, and the CI job
  `Reproduce the fast-tier duration baseline`, which rebuilds the data and the summary byte for byte
  from verified source runs inside the required `tooling` check. When every changed file of a pull
  request is that data plus a changed summary, the reviewer reads only the summary, and the status and
  verdict say `summary only · data attested by …, not read`; any other change is reviewed in full
  (Theseus `docs/consumer-policy.md`, Derived paths).
  A diff with a "Binary files" notice for any non-font path, a notice whose path cannot be parsed
  (for example a quoted header), or no diff at all is never briefed inline, so the read check applies.
- Partial reads keep credit: exposure, not whole-file or semantic proof. The
  overlay sets `read.summarize.enabled: false` so a large file's plain read is
  not replaced by a structural summary; the trace records each credited read's
  `details.summary` elision counts (not rejected). Without summarisation an
  open-ended read is still capped by `read.defaultLimit` (300 lines), undetected
  by the gate. The real path must stay inside the checkout, so a committed
  symlink to an outside file credits nothing.
- Every parsed outcome keeps a bounded, redacted `trace:` line in the attempt
  diagnostic: read, grep and failed-call counts, up to five credited, required
  and missing paths, and elision totals, so elided credited reads stay
  measurable. It never carries the raw event stream or excerpts OMP stdout.
- Credentials: `commands.omp_env()` forwards only the base environment and the
  gateway client token (`GATEWAY_ENV`, `OMP_GATEWAY_TOKEN`), plus the loopback
  gateway proxy variables only while a cloud local review has set one in-process.
  `credentials.py` `NAMES` lists that token, the broker and provider variables
  (which the loop does not receive), the runner-held values (gateway URL,
  Tailscale OAuth client ID and secret, the OIDC request token) and legacy extras, so a
  local run still holding
  them is redacted too. Values of eight or more characters are removed by exact
  match before and after every sanitising transform and before truncation,
  across control-character splits and overlaps, in verdict text, absence
  details, diagnostics and error snippets. A known value in a structural field
  (file, `files_examined`, prior id, object key) invalidates the verdict with a
  fixed message instead of moving a finding. This is known-value hygiene, not a
  sandbox: dynamically brokered values, values only inside `OMP_AGENT_CONFIG`,
  and values under eight characters cannot be matched. Local fake-sentinel
  probes showed `read` returns a committed symlink target, an absolute outside
  path and a `..` path (the checkout is not a read boundary) and reaches
  `/proc/self/environ` and the home configuration, which is why the reviewer
  holds only the scoped gateway token
  (`oracle-response-read-boundary-prerequisite-20261021`).

The verdict is the reviewer's final assistant message, from its `message_end`
event; remarks between tool calls are ignored. A final message that is not
exactly one JSON verdict is invalid.

The brief forbids running commands, tests or builds, and OMP's tools are only
`read`, `grep` and `glob`, so the reviewer cannot write or run anything. A
file-list brief also stages the whole PR diff in the checkout. The
workflow-level concurrency group serializes runs per PR; the `review` job has
none of its own, so a new push cancels a run in flight, which then posts
nothing.

## Commands

- `/review` at the start of a top-level PR comment from an owner, member
  or collaborator reruns the review on the current head. Thread replies and line
  comments do not trigger it (they are review comments, not issue comments). On
  a head that already has a decisive verdict and no open `Dispute:` reply, the
  rerun runs no reviewer: it posts the existing decision again (the
  `review-verdict` status, marked `(reposted)`, then `review-gate`) and replies
  with how to get a re-judgement. It uses no retry budget. A repost does not
  move the window a stand-in must follow, and a stand-in posted before it stays
  valid. A record with no run id is carried instead, which posts a review and a
  status bound to the new run. A pending or absent head reruns normally, within
  the daily retry budget and doubling backoff. With a keyed `Dispute:` thread
  reply (two such dispute rounds per patch are exempt from the budget and
  backoff) the rerun re-judges the disputed finding. The brief carries
  unresolved thread replies as disputed findings keyed by finding id (see
  Rounds), and the reviewer checks any claimed grammar or documented behaviour.
- A top-level PR comment from an owner, member or collaborator that starts with
  `Review adjudication:` runs the same `review` job. `plan` accepts it only in
  the exact grammar and only from an attester (see Rounds); any other comment
  with that prefix plans nothing. An accepted ruling runs no reviewer and does
  not touch the retry budget.
- `gh workflow run review-verdict.yml --ref develop -f pr=<number>` does the
  same; other refs are refused. The optional `-f head=<sha>` names the head the
  dispatch targets: the run title records it, and a run whose pull request has
  since moved to another head reviews nothing. The sweep always sets it.
- The sweep retries PRs whose last result on the current head is pending and
  due. It runs on every push to `develop` and hourly; because GitHub starts the
  schedule irregularly, the first push after a head becomes due is the usual
  trigger. The target is a dispatch within 25 minutes of that push, or at the
  next scheduled sweep without one. Push and schedule sweeps share one
  concurrency group that never cancels a running sweep. It lists 48 hours of
  `review-verdict` runs, all pages, and fails the listing, so the sweep
  degrades, when GitHub's result cap leaves fewer runs than its reported total.
  It skips a PR with a run queued, in progress, waiting, pending or requested,
  or started in the last two minutes, so it never cancels a retry in flight.
  Each run is tied to a head by the `head=<sha>` its title records, never by
  commit dates, which an author controls; a run with no recorded head (a
  comment run, a dispatch without `head`) belongs to no head, so it counts as
  neither a failure nor a success, and never settles an earlier timeout on the
  current head. A cancelled run is a failure only when its
  job hit `timeout-minutes`, which GitHub reports as a cancelled job whose
  check-run annotation reads "has exceeded the maximum execution time"; a
  concurrency cancel ("Canceling since a higher priority waiting request ...
  exists") or a manual cancel is neither a failure nor a success. A head
  whose latest runs failed or timed out without leaving retry state is
  re-dispatched, unless the head has a decisive App verdict status from one of this pull request's runs; the
  dispatch carries a marker, and a marked retry the plan refuses, or whose
  retry state it cannot read, fails its run so the next sweep counts it. A head
  with a due pending state is bounded the
  same way: failures after the state was recorded count. This happens once:
  when two runs on the head failed without a result (ignoring runs that never
  reviewed it, such as a skipped plain-comment run), the sweep stops
  dispatching and posts a pending `review-verdict` status naming the failed
  step, with an App token minted in the reviewer-free sweep job. An existing
  pending status is left alone, and a head whose newest App status is that
  surfaced failure is not dispatched again once its runs age out of the
  48-hour listing. Only a status posted by one of this pull request's own
  runs counts, as a decisive result or a surfaced hold: the sweep reads the
  status's run, and a pull request that shares the head SHA with another
  ignores the other's statuses and still recovers. A status whose run cannot
  be read counts as the pull request's own. A state or status from before the
  pull request's latest base retarget is ignored, as the gate ignores it, so a
  fresh review that fails before posting is recovered; a retarget history that
  cannot be read fails that pull request's lookup. Without the App the sweep reports the gap
  instead of failing. A failure in one PR's lookup, dispatch or surfacing is
  reported, the others continue, then the job fails. If the runs listing fails
  twice or is capped, the sweep degrades: it dispatches only due retries, using
  a paginated lookup of every non-completed run status for the in-flight check,
  and says so in the summary. If that lookup fails or returns fewer runs than
  the reported total, the in-flight state is unknown and it dispatches nothing.
  A degraded sweep lists the last 24 hours of runs to bound each due retry by
  the same two-failure stop, surfaced-failure check and daily dispatch budget as
  a full sweep, and holds the retry when even that listing fails or the
  due state is older than it. A degraded
  sweep exits 1 after dispatching what it safely can. Daily budget, backoff and
  attempt limits are unchanged.
- `make review-backoff-reset PR=<number> HEAD=<sha> REASON='<why>'` lets the
  owner clear one PR head's backoff and retry window once. It needs a prior
  `Owner instruction` comment from an attester naming the head, as for a
  stand-in. It posts `Review backoff reset: <sha>` and the reason, which `plan`
  and the sweep honour only from an attester, unedited, after that instruction,
  until the next verdict run reviewing the head spends it. It applies only when
  the head's recorded result is a pending reviewer outage; it never re-rolls a
  decisive verdict or restores budget.

A same-head rerun needs a previous run where every attempted reviewer was
absent. A run pending because its artifacts failed validation, or a selected
reviewer never reported, is not rerun on that head; push a new one. Comment,
dispatch and scheduled reruns share a daily budget (`retry.daily_budget`), with
backoff starting at one hour and doubling. A new head inherits the budget spent
on a decisive earlier head, so a push does not restore it; only an earlier head
that ended pending leaves it unspent, and the state the new head's run records
carries none of that pending head's retries, so its backoff starts at one hour.
The plan counts the retries recorded in the
state and the sweep counts the dispatches recorded in the run titles, and both
apply the owner reset the same way: it ignores the backoff and the budget once.
Retry state is the `review-verdict-state-<number>` artifact of this workflow's
latest run whose commit is on `develop`; other workflows' and branches'
artifacts are ignored.

A PR whose brief exceeds the size cap even without the diff (its file list alone
is too long) cannot be reviewed: every reviewer is skipped and the result is
pending with cause `oversize`. Its review says the change is too large and
suggests splitting the PR or asking the owner for a stand-in. The head is not
retried; a new push plans again.

## Local pre-PR review

`make pr-open` reviews the committed `HEAD` before pushing, catching Critical or
High defects before a PR exists. It runs the same driver as the hosted job
(`cli.py drive`, below), from a trusted export of `origin/develop`, through a
local adapter. `make trunk-revert` opens its PR through `gh pr create` without
it. The review is advisory, labelled as possibly differing from the CI review,
and posts nothing to GitHub.

- **Trusted copy.** `scripts/local_review.py` resolves the trusted ref
  (`--trusted-ref`, `origin/develop` after `git fetch origin develop` by default),
  installs the Theseus build locked at that commit through the first stage read
  from the same commit, and runs `theseus local-review` from that install. The
  branch's working tree is never part of what runs, so a branch cannot change the
  machinery that clears it. When the lock, the artifact hashes or the install
  cannot be verified the review refuses (exit 2) and nothing runs. The
  `--record-out FILE` option sets `REVIEW_LOCAL_RECORD_OUT`; only the thin
  caller (the Makefile target and that script) comes from the branch, and the
  policy, manifests and omp pin are read from the trusted commit as the hosted
  job reads them from the base branch, so a branch cannot widen its own exempt
  paths.
- **Same driver.** `local-review` is the orchestrator the workflow YAML is for CI:
  it runs `cli.py drive --environment local` phases as separate processes,
  `prepare`, `scan`, `harness`, `isolation`, `attempts` and `recover` (repeated as
  the CI job repeats them), `scan` and `finalize`, each given only the secrets its
  CI step names. Plan, soundness scope, reviewer chain, brief, templates, the
  attempt loop, evidence gate, protocol rounds, redaction and the judgement are
  CI's code; the local adapter supplies only the change source (the git merge-base
  diff of the pinned head, so uncommitted and untracked changes are never
  reviewed: the reviewer works in a clean clone at that head), the gateway
  credentials, the scan roots, the isolation capability and the sink (none). The
  template calls the change "unopened" until a PR exists. Once the branch has an
  open PR the plan also reads its history read-only: prior reviews,
  carried defects, open threads and disputes, and the base-change time. An edited
  review, or a history that cannot be read, holds the plan and the review
  refuses. Without a PR the history is empty.
- **Classifier key.** `TYPESAFE_API_KEY` comes from the environment or, on
  macOS, keychain service `TYPESAFE_API_KEY`, added once with `security
  add-generic-password -s TYPESAFE_API_KEY -a "$USER" -w` (it prompts for the
  value). Without a key the review cannot classify, so it refuses (exit 2) and
  names that step; a missing key is configuration, so the
  `classifier.unavailable_bucket` fallback does not apply to it. A change that needs no review
  (only exempt paths) needs no key. The classifier key stays out of the
  processes that `make pr-open` starts for the review: the launcher script takes
  `TYPESAFE_API_KEY`, `TS_AUTHKEY`, the gateway values and the GitHub tokens out
  of the environment it passes to `uv` and `local-review`, hands them to
  `local-review` over an inherited pipe, and `local-review` holds them in memory,
  then grants them to the phase processes that need them (`prepare` and `recover`
  the key; both scans the key, the Tailscale auth key and the gateway client
  tokens; `finalize` those and the gateway pair; `attempts` only the gateway
  pair). The recipe starts the launcher with `python3` directly, not under `uv`, so
  no `uv` process holds them above the review. Processes that started before
  the launcher, such as `make`, the recipe shell and the session that ran it, keep the environment the session gave them;
  the review cannot change that, so a same-user process can still read what the
  session itself holds.
- **Credentials.** Local sessions use the `review-local` gateway client at
  `http://127.0.0.1:4000` with the token in
  `~/.omp/review-gateway/local-client.token`. Cloud sessions
  (`REVIEW_CLOUD_GATEWAY_TOKEN` set or `BENCHBOX_EPHEMERAL_CLONE=1`) use the
  `review-cloud` client from `REVIEW_GATEWAY_URL` and
  `REVIEW_CLOUD_GATEWAY_TOKEN`, refusing if either is missing.
  The tailnet is reachable only through the local proxy that `make cloud-gateway`
  records as `gateway_proxy=` in `<git dir>/theseus-cloud-gateway.status`: the
  health check uses it (and never an ambient proxy variable), and the reviewer
  gets `HTTPS_PROXY`, `HTTP_PROXY`,
  `PI_PROXY` and a loopback-only `NO_PROXY` for the cloud
  client alone, never for local or CI. `write_reviewer_home` accepts `http://` on
  a loopback host only for local review; the CI loop still requires `https://`.
  Token, key and URL values are never printed: every line passes the redaction
  that covers the stored result, which also covers `TS_AUTHKEY` and the host's
  gateway token values. The hosted accepted risk applies: the reviewer can read
  the user's files, including that token.
- **Disk scan and isolation.** The scan CI runs before and after the reviewer
  runs here too, over this machine's roots: the review's work directory, the
  cache directory and `~/.omp/review-gateway` (the canonical token files there are
  skipped, so a stray copy of a token fails the run), plus the home directory in a
  cloud session. It looks for the classifier key, `TS_AUTHKEY` and the gateway
  token values; a hit refuses the review (exit 2). The Linux isolation check
  reports and continues: it is skipped on macOS and informational on Linux.
- **Harness pin.** The `omp:` section of `.github/review.yml` holds the
  one pin: the version and, per platform (`linux-x64`, `linux-arm64`,
  `darwin-arm64`), the download URL and SHA-256. One installer (`omp_pin.py`,
  `cli.py install-omp` and `drive harness`, run under isolated `uv` with `pyyaml==6.0.3`; YAML is
  imported only to parse the policy) downloads the platform build into
  `~/.cache/benchbox/omp/<version>/<platform>/omp` (`THESEUS_OMP_CACHE`
  overrides the root; `THESEUS_OMP_DOWNLOAD_MIRROR` swaps the pinned URL's origin for a loopback one so tests can serve a build locally, and is refused if it names any other host), checks the SHA-256 before the file is marked executable,
  then checks the binary reports the pinned version. The CI `Install omp` step (`drive harness`),
  `scripts/cloud_gateway.sh` and the local review all use it, and the reviewer
  runs the installed binary by its path (`REVIEW_OMP_BINARY`), never the `omp` on
  `PATH`. A platform with no pin refuses, naming the platform. Build keys must be
  platform names (`[a-z0-9]+-[a-z0-9_]+`); any other key is rejected, because the
  key becomes a cache path segment. The plan records the pinned SHA-256 for the
  running platform, and the runner re-hashes the binary named by
  `REVIEW_OMP_BINARY` against it before every attempt: a swapped or modified
  binary, or a plan with no hash, is an error absence and the reviewer never
  starts. The `Install omp` step is not `continue-on-error`. When the install or
  the version check fails, the step reports `state=failed`, the attempt loop does
  not run, and `drive finalize` (told the state through `OMP_INSTALL_STATE`) posts a `pending` status reading
  "the pinned omp build could not be installed; no reviewer ran" with the
  `omp-install` pending cause. The sweep never re-dispatches that state; a
  manual `/review` retries it within the usual backoff and budget. Like the policy,
  the pin is read from `origin/develop`, not from the branch or working tree. The
  build host publishes no checksum file, so each SHA-256 was computed from a TLS
  download of the published artifact, the method that established the original
  linux-x64 pin. To bump the build, change the version and every platform's URL
  and SHA-256 together. The gateway host runs the same `darwin-arm64` build from
  the same cache (`review-gateway-host.md`), so a bump reaches the serving half
  when the owner re-runs `broker` and `gateway`; `check` fails while either
  agent runs anything else.
- **Candidate check.** `make omp-candidate-check VERSION=<v>` checks a candidate
  build offline against every OMP contract the harness depends on, with no
  model call. `PIN=<file>` names a file whose `omp:` section pins the candidate
  (the committed policy by default); `BINARY=<path>` reuses an already
  downloaded build for this platform. It downloads each pinned platform build,
  hashes it against the pin, and runs the probes on the build for the platform
  it runs on, and only after the build hashes to the pin; a build that does not
  is never executed. Run the target on a linux-x64 machine for linux-x64
  evidence and on the owner's Mac for darwin-arm64 evidence. The probes are: the `--version` format (exactly one version
  token, equal to the pin); every flag in the reviewer command is listed by
  `--help`; enumerated flag values and the tool roster are rejected when invalid
  and still name the values the reviewer uses; every overlay and reviewer-home
  setting exists in the build's `config list --json` schema with an accepted
  type and value; the captured streams in
  `tests/fixtures/review_candidates/omp_candidate/` replay through
  `parse_output`, `evidence.trace` and `absence.classify`; and a loopback
  replay chain runs the candidate client against the candidate
  `auth-broker serve` and `auth-gateway serve` (scoped client token) with a
  stub upstream, all traffic confined to loopback by a dead egress proxy. The
  chain proves the tool roster the model is offered, that bash, write and edit calls
  outside it are refused and change nothing, that the overlay keeps URL
  reads, project MCP servers, context files and read summaries off (each
  against a canary that a second run under an empty overlay must trigger, so a
  probe that can no longer observe its canary fails), that a 429 walks the
  fallback chain and ends as a quota absence naming the provider, that a 401 is
  an auth absence and does not walk the chain, that a wrong client token is
  refused before any upstream request, that the stream opens with session event
  version 3, and that the run leaves no session state and no process behind.
  Each probe lists the contract rows it covers; a row that no probe running the
  candidate covers fails the run unless a reason is recorded, and a replay of a
  frozen capture never counts. Only the host build is executed; every other pinned
  platform, whether limited out with `--platform` or merely hash-checked, is
  listed as unverified and the run is `partial`, not green. The build lists no
  context providers, so a `disabledProviders` entry is only checked through a
  token file, MCP server or skill that a control run under no `disabledProviders`
  observes and a run under the overlay's `disabledProviders` must not. Each is
  planted at the path the provider reads (`candidate_canaries.CANARIES`), in the
  client's working directory and the review workspace; the overlay run must see
  neither copy. The control run must see the working-directory copy, and the
  workspace copy too for the context and extra context files, the only
  surfaces the build loads from `--add-dir`. Context files
  and system prompts shadow one another (one wins per directory, so each gets
  its own control run and its own overlay run, and an overlay run that sends no
  request proves nothing and is red), and `--no-skills`/`--no-rules` plus `mcp.enableProjectConfig`
  would hide a provider that is still on, so these runs drop those guards. A
  canary the control run cannot see leaves its provider unprobed and the run
  `partial` and withholds the `releasable` evidence line; one the overlay run sees is red and names the provider. The
  entries with no canary stay `partial`: `omp-plugins`, `agent-plugins` and
  `claude-plugins` read installed plugin packages, and `ssh-json` hosts reach no
  model-visible surface under the read roster. Row 8's provider reset wording
  cannot be
  observed offline and stays covered by the calibrated absence tests. The
  fixtures are redacted captures of the pinned build's own output; the upstream
  provider bodies the stub serves are hand-built, and `--capture-dir` rewrites
  a run's streams into new fixtures. A probe failure never relaxes a contract.
  Every fixture under `tests/fixtures/review_candidates/` is listed in
  `provenance.json` with its origin (`ci-run`, `local-review`, `live-jev`,
  `captured`, `derived` or `hand-built`), its source, the CI run id or local
  review time where one exists, and its redaction result.
  `captures/ci_attempt.json` and `captures/local_review.json` are
  `review-verdict-capture` artifacts from one CI run and one local review,
  passed through `redact-check` before they were kept.
  `tests/integration/review/test_curated_capture_fixtures.py` fails when a
  fixture is unlisted, a listing is stale, or a fixture carries a credential, a
  tailnet name, a foreign host or an operator home path.
- **Blocking.** `pr-open` refuses before pushing (exit 1) when the shared
  judgement of the verdict is DO NOT SHIP, including the forced DO NOT SHIP when
  more than `max_defects` defects stay open, or when any open defect, new or
  carried from the PR's earlier reviews, is Critical or High. A SHIP WITH FIXES
  whose open defects are all Medium or Low proceeds. On a PR that already has a
  decision for this head, or an unchanged patch, the recorded decision and its open
  defects are judged by the same rule, so a carried Critical blocks even when the
  new diff is clean. Nothing in the PR body overrides a block, and no commit message does.
  A review that cannot run also refuses (exit 2): timeout,
  quota exhaustion, no verdict, no classifier key, a held PR (an edited review
  review, an unreadable history, the strike limit), a secret value found on disk,
  a classification that failed, an `omp` build that fails its checksum or has no
  pin for this platform, the reviewer that raised a finding being absent from the
  policy or unable to answer a rebuttal, or an `origin/develop` that cannot be
  fetched. The exception is a review that cannot run because the gateway is
  unreachable, rejects the client token, or serves no provider that can review
  the change (the local review writes `availability: <reason>` to the file named
  by `REVIEW_LOCAL_UNAVAILABLE_OUT`): then `pr-open` pushes and opens the PR as
  a draft whose body ends with `Local review: unavailable (<reason>); the hosted
  review decides`, and does not arm it even with `READY=1`. An existing PR for
  the branch is not converted to a draft (that needs GraphQL, which the REST
  path avoids); it gets the marker and is not armed by that run. The hosted
  review-verdict and `review-gate` still decide: `make pr-arm` refuses the
  draft, and after you mark it ready it still refuses until a fresh gate
  evaluation of the head passes. A later `make pr-open` that clears the review
  removes the marker.
- **Findings record and local disputes.** The driver keeps one findings record per
  patch digest under `~/.cache/benchbox/local-review/records/`. It holds the
  CI-shaped protocol records of every local round (so the same planner, round
  limits and escalation rules apply) and, per finding, the CI-identical id
  (`c<cycle>-D<n>`, assigned by the same id function as CI), severity, location,
  title, fingerprint, the reviewer that raised it, its status (`open`,
  `withdrawn`, `fixed`, `adjudicated-withdrawn`, `adjudicated-maintained`), the
  dispute round count, every rebuttal and the reviewer's dispositions. A rebuttal
  comes from `REBUTTALS_FILE`, a JSON object of finding id to rebuttal text; the
  text needs a line that starts `Dispute:`, exactly as a CI thread reply does. Only
  a rebuttal not yet recorded for the finding starts a round. The round is the CI
  forced re-review of the unchanged patch: the dispute rules, evidence rules and
  the limit of 2 dispute re-reviews apply unchanged, and only the reviewer that raised
  the findings may answer (the chain is pinned to it, and a different answering
  reviewer is refused). A finding still open after the second re-review is
  escalated. A local owner adjudication is `ADJUDICATE='WITHDRAW|MAINTAIN D<n> -
  <instruction>'` on the same invocation; it needs an escalated finding, records
  the instruction text in the finding and in the CI-shaped record, and removes a
  withdrawn finding from the open set. Agents pass it only when the owner names
  the head, the finding and the decision in the current request.
- **Findings record in the PR body.** `pr-open` writes the record of the reviewed
  patch as one hidden `<!-- review-local-record: v1 ... -->` marker at the end of
  the PR body (`scripts/pr_open_rest.py --record-file`), replacing any earlier
  marker and keeping the rest of the body. CI's first plan of a PR with no
  recorded review reads that marker as claims only. A record is ignored
  when its patch digest differs from the PR's patch digest, when the marker is
  repeated or malformed, or when the PR already has a review. Otherwise
  every finding becomes a prior defect of that first round with the id it had
  locally, and every finding with a rebuttal, a local withdrawal or an adjudication
  becomes a disputed finding, so the CI verdict needs an explicit disposition for it
  that follows the `claim` rule for disputed findings. Rebuttal text and the adjudication instruction carry as claims. A finding
  the owner maintained, or that was maintained in the escalation limit of local
  rounds, stays a prior defect but is not replayed as a dispute, so it cannot be
  re-argued to a new CI reviewer. The record's status never closes a
  finding, never withdraws one and never counts as a strike: the claimed priors the reviewer
  confirms count toward the defect-count overflow up to one short of the limit, so they never force a
  DO NOT SHIP alone, the record carries no strike data, and the
  CI id counter starts above the claimed ids, so a forged or edited record can only
  create work. A local adjudication does not clear a finding in CI; only the owner's
  `Review adjudication:` comment on the PR does, and it applies to a claimed prior
  without escalation (see the escalation section).
- **Pinned head.** `pr-open` records `HEAD` before the review and passes it as
  `--head`. It pushes exactly that commit (`git push origin <reviewed>:refs/heads/<branch>`)
  and arms that commit, even when the branch ref moved while the review ran; the
  next `pr-open` reviews the moved ref.
- **Cache and lock.** Results are cached under `~/.cache/benchbox/local-review`
  (fixed per user; no environment variable moves it), keyed by the plan the shared
  planner produced (which carries the patch digest, base commit, prior-review
  context and chain), the head tree, and a hash of every trusted input: the
  policy (which holds the `omp` pin), the soundness and inert manifests, the
  `oracle_reviewers` package and templates, and the OMP config that fixes the
  gateway model mapping. An unchanged patch reuses the result, even after an
  override; any change to those inputs is reviewed again. Only decided results are
  cached. The lock is per patch: each cache key has its own lock file
  (`cache/<key>.lock`) that records the holder's branch and start time, so
  reviews of different patches run in parallel, and a second review of the same
  patch announces that holder, waits for the first (up to an hour per key, then
  it refuses), re-checks the cache under the lock and reuses the result without
  running the reviewers. A quota absence writes `pool-blocks.json` beside the
  cache, and the next plan reads it, so a blocked pool waits for its reset the
  way the CI retry state makes it wait. A review's state is private (its own
  work directory, reviewer homes and workspace clone, survivor checks scoped to
  its own process group, atomic cache writes), and CI already reviews different
  PRs concurrently on the same gateway.
- **Captures.** Every reviewer attempt that ran also keeps its captured event
  stream, as described under P4, in a `captures/<time>-<head>` directory of
  the same cache directory, with the local client token and gateway URL
  redacted.
- **Member mode.** `cli.py local-review --member --base-ref <full sha>
  --trusted-ref <full sha> --head <full sha> --result-json <path>` reviews one
  exact range and writes a `benchbox_member_review_v1` JSON object with
  `outcome` (`clear`, `findings`, `not-reviewed`, or `override`), `reason`,
  `base_sha`, `head_sha`, `head_tree`, `patch_digest`, and `trusted_sha` to the
  result path. It uses the same trusted copy, driver, and outcome cache as the
  review above but opens no PR, posts nothing, and writes no findings record to
  a PR body. It refuses when the base is not an ancestor of the head, and when
  `findings` (Critical or High) remain it exits 1. `make batch-member-check`
  does not run it; `batch-land` runs it as the leader, with `--reviewer-ref`
  and `--trusted-ref` pinned to the trusted commit the check recorded, and
  retains that invocation's result in the receipt. The run launches
  `scripts/local_review.py` as read from the trusted commit, never the
  copy in the checkout. There is no separate member-result store. Readiness
  recomputes `head_tree` and `patch_digest` from Git for each receipt's range
  and refuses a review that does not match. A change that touches only exempt
  paths is recorded `not-reviewed` with the skip reason: the same bar as a
  standalone PR. Landing accepts `clear`, `not-reviewed`, and `override`, and
  refuses `findings`.

## Calibration

The workflow has five attempt slots. Each reviewer authenticates in CI through
the credential gateway with the `REVIEW_GATEWAY_TOKEN` client token; one that
cannot is set `enabled: false` with a `disabled_reason`.

Capture each reviewer's quota, authentication and outage output from real runs.
The attempt artifact's `diagnostic` holds one redacted output line of at most
300 characters or, for an invalid verdict, the last 2,000 characters of the
final message, both stripped of credentials and long tokens. For OMP only
stderr is excerpted, never stdout. Every attempt whose reviewer ran also writes
`captures/capture-<slot>.json` beside its result: the OMP JSON event stream
(one entry per stdout line, without the streaming `*_update` delta events, whose
fragments could split a secret past redaction; the completed messages carry the
same content), the terminal error event, a stderr excerpt, the exit code and the
attempt's absence. Tool output and thinking are withheld (each replaced by its
length), since the reviewer reads author-controlled content and runs beside the
gateway token; every known credential value is redacted and every run of 32 or
more letters, digits, `_` or `-` in an event replaced, so encoded forms of a
secret are removed too. The redaction check covers it like the attempt
artifacts, and the `review-verdict-capture` artifact keeps it for 30 days so
real outputs can be curated into the scenario harness fixtures under
`tests/integration/review/`. A `trace:` line of at
most 700 characters follows every outcome that reached verdict parsing (valid,
invalid, incomplete or failed evidence); its paths are redacted by known value
and secret pattern, not the generic long-token filter. Add the messages to the
`CALIBRATED_*_PATTERNS` tables in
`_project/scripts/oracle_reviewers/absence.py`; until then they count as errors,
which never pass. A quota is the terminal event's structured `errorStatus` 429
and an authentication failure is `errorStatus` 401; the message text of that
event never classifies a failure, and the `CALIBRATED_*_PATTERNS` tables apply
to stderr only. A quota absence records the `provider` of the terminal event,
which may be a fallback provider. If it is the provider the reviewer was sent to,
only that provider's models in the reviewer's chain are skipped; otherwise the
whole chain is. A fallback provider's quota never replaces or extends the block
of the pool's primary provider. In later runs the block lasts at most one hour (`QUOTA_BACKOFF` in
`selection.py`), and a parsed reset time from the pool's own primary provider
(`POOL_PROVIDERS`) ends it sooner. Once the hour has passed the next review
tries the pool again: a quota error records a new block from that moment, and
any other outcome leaves no block, so a provider that serves again is used again
instead of staying hidden until a long reset time passes. A new head carries
only primary-provider blocks, and an owner backoff reset carries none. A pending
reason names the provider that returned the quota error and when the block was
recorded.

## Changing the reviewer harness

The harness boundary is OMP's command line, JSON event stream and configuration,
which unit tests cannot check alone. A change to `commands.py`, `verdict.py`,
`evidence.py`, `runner.py`, the reviewer policy or the attempt loop must also:

- keep `tests/fixtures/review_candidates/omp_candidate/omp_multi_turn_review.jsonl` a real
  recording of a review the harness already ran. When OMP output changes,
  replace it with the stream of a CI or local review run that already happened,
  with machine paths replaced and credentials checked for. Never run a model
  to record it, and never hand-edit it to fit the code.
- be smoke-tested before merge by running `runner.review` on a file-list brief
  with the reviewer and model CI will select and the committed
  `.github/review-omp-config.yml` (written into a scratch `HOME` with
  `reviewer-home`). The reviewer must take at least two turns and return a
  verdict that passes the evidence check. After merge, dispatch a run on a
  soundness PR to confirm it in CI. Repeat both after any routing or
  bucket-floor change.
- record, beside the CI-pinned proof, a separately labelled local proof: local
  OMP build and version, the reviewer overlay, a plain read of a 100+ line file
  with no `details.summary` and no `elided; re-read needed ranges` footer, and a
  single-file `grep`. A local macOS OMP 18.12.6 run does not prove the pinned
  Linux build or the secret `OMP_AGENT_CONFIG`; only an observed CI run does.
- be self-reviewed across every module at that boundary and its tests, not a
  subset.

### Bumping the omp pin

A pin bump changes only the `omp:` section of `.github/review.yml`
(and captured fixtures); it never widens the version to a range, and the gateway
host picks the new build up from the same pin. The compatibility suite, not the
review, carries its behavioural evidence: the review of the bump runs the
previous build and reads only the YAML. The pre-merge model smoke above does not
apply to a bump, and no model is run to re-record a fixture.

`omp-pin-bump.yml` runs daily and on demand from `develop`. It asks the build
host (`/api/products/omp/latest/<target>?channel=stable`) for the newest stable
build of each pinned platform, ignores it unless it is newer than the pin,
downloads every platform build twice over TLS, and requires both downloads and
the checksum the host publishes to agree. It then runs
`make omp-candidate-check` on the linux-x64 runner against that candidate.
Only a suite that passes on that runner, with every other platform's build
hashed against the pin though not executed (the report stays `partial`), opens
a `chore/omp-pin-<version>` pull request whose body
carries the suite output, the per-platform hashes, the `--version` transcript
and the `--help` difference from the previous build. A red candidate opens
no pull request: the old pin stands, the run fails with the suite output in its
summary, and a separate job opens one `omp pin bump candidate red` issue (label
`omp-pin-bump-red`) naming the candidate, the run and the failing check lines.
Later red runs refresh that issue; a `ready` or `current` run closes it. `ready`
means only that the suite passed, not that the candidate is qualified. The
workflow's preparation step is `theseus omp-bump prepare`, run
through the verified Theseus install that `scripts/theseus_cli.py` resolves;
running that step's command locally repeats the preparation.

Preparation records the `develop` commit it validated. The opener refuses to
publish if its checkout no longer matches that commit.

GitHub holds CI on the opened pull request until a maintainer presses
**Approve workflows to run** on its page, and again after every new head. Press it before
judging the candidate: CI that is waiting for approval has not run, so the
candidate is neither qualified nor ready to merge.

A new head discards the owner's evidence, so an open automation candidate is
left behind `develop` unless, since their merge base, `develop` changed the
`omp:` section, `consumer.omp_config`, `consumer.omp_source` or the overlay file,
or the two no longer merge cleanly. Either way the candidate must differ from the
merge base only in its `omp:` section, which must equal the validated pin. To
refresh it, the opener merges the validated base without rewriting history,
takes the validated policy, and requires all other tracked files to match that
base before pushing. Candidate edits, changed pins, concurrent head changes and
the `no-auto-merge` label stop the refresh, and a closed proposal stays closed.

Once the candidate is published or refreshed, the opener closes older stable
`chore/omp-pin-<version>` pull requests opened by GitHub Actions in this
repository against `develop`. It leaves held pull requests, forks, human
pull requests, newer candidates, and previously closed candidates alone.
Superseding a candidate does not approve or merge its replacement.

GitHub does not start `pull_request_target` workflows for a pull request the
job token opens, and the sweep never bootstraps a pull request with no state or
prior run, so the bump job starts the review itself. Right after it opens the
pull request (or finds the `chore/omp-pin-<version>` pull request still open) it
uses the locally published Git commit, not a potentially stale API head, and
checks whether the head already carries an `review-verdict` commit status or a
recent `review-verdict` run title names it and, when neither does, runs
`gh workflow run review-verdict.yml --ref develop -f
pr=<number> -f head=<sha>` with the same job token. A token-started
`workflow_dispatch` is the one event GitHub does not suppress, so the job needs
only `actions: write` beyond its existing grants and no App credential. A
rerun of the bump job therefore reviews a head that has none, such as one left
behind by a failed dispatch, and never starts a second run for a head that has
one; a closed bump pull request is left alone. The workflow is classified as
gate machinery, so a change to it is reviewed at the gate tier.

The owner runs `make omp-candidate-check VERSION=<version>` on the Mac
(darwin-arm64) from the bump's branch and posts the `Omp candidate check:` line
it prints as a comment. The repository's arming helpers (`make pr-arm`,
`make pr-arm-remote` and the enqueue step of `pr_landing`) refuse a pull request
that changes the pin until an unedited comment from the owner names the pull
request's version, its pinned `darwin-arm64` SHA-256, the digest of the whole
`omp:` section (every platform's URL and SHA-256) and the pull request's current
head commit. The check prints the line (ending `result=releasable`: the suite
passed on that host and every other platform's build hashed to the pin, though
the report itself stays `partial`) only from a clean worktree, naming `HEAD`,
so a later push invalidates the evidence and the owner reruns the check on the
new head. The line must say `contract=4`; one printed by a Theseus release
before 0.3.16 is refused. They also refuse one that
changes anything besides the pin section and the captured `*.jsonl` fixture
streams. The same decision is enforced server-side: the required `review-gate`
(run from `develop`'s copy, so the bump cannot weaken it) holds a pull request
that changes the `omp:` section, reading the base and head policy through the
contents API, until that evidence is present, so enabling auto-merge by hand
cannot bypass it. The merge base decides what the pull request changed, and the
current `develop` tip supplies the settings it is checked against. If `develop`
changed the pin, its source or the overlay after the branch left it, the branch
must be updated first. For the pin and its source, that applies to any pull
request that changes `.github/review.yml`. A pull request whose file list the API returns incomplete is
held whenever the pin changes, evidence or not. The helpers keep the early refusal for fast feedback; both
share `oracle_reviewers/omp_bump_gate.py`. A comment carrying the
`Omp candidate check: ` prefix retriggers the gate like a stand-in attestation.

Builds are not mirrored. If the build host stops serving a pinned build, the
previous pin cannot be reinstalled and a revert to it cannot install the old
build; the risk is accepted, so keep a bump's predecessor in the local cache
(`~/.cache/benchbox/omp`) until the bump has proved itself.

### Watching a bump and reverting it

The compatibility suite cannot prove everything, so the first production reviews
on a new pin are the last check. `omp-pin-watch.yml` runs every three hours and
on demand from `develop`. It finds the newest commit that changed the pinned
version and compares the attempts of the first 10 reviews (distinct
`review-verdict` runs) after that commit, or of the first 48 hours, whichever
ends first, with the attempts of the 7 days before it. Attempt artifacts expire
after 7 days, so each run first restores the `omp-watch-ledger` artifact
(retained 90 days), adds the attempts it has not seen and uploads the result;
the first run backfills from the artifacts still live. An attempt belongs to the
window or the baseline by when its run started, because a run reads the pin when
it checks out `develop`, not when it uploads. Only artifacts of runs of
`review-verdict.yml` in this repository count (on `develop`, or for a pull
request targeting `develop`), and the ledger is restored only from a scheduled
or dispatched run of `omp-pin-watch.yml` on `develop`; an artifact with the same
name from any other run is ignored. No review is run for this and no model is
called.

Counted attempts are those absent as `invalid`, `empty`, `error` or `timeout`.
`quota` and `auth` come from the providers, and `incomplete` is the model
declining or failing the evidence check: the report lists all three beside the
counted kinds, and a change in them never triggers a revert. The watch asks for
a revert on either of two conditions:

- the counted rate in the window exceeds twice the counted rate of the previous
  7 days, with at least two counted attempts in the window so one stray failure
  after a clean week does not revert a pin;
- any harness-contract error in the window: an `empty` attempt whose stream
  ended without a final answer or exited 0 with no output (the event envelope
  or its text blocks no longer parse), or an `error` attempt whose reviewer
  could not be started. One such attempt is enough.

The revert the watch itself opened is not watched, so the watch never reverts
its own revert and cannot swing the pin back to the build it rejected. It is
recognised by its author, the Actions bot that opened the pull request, and its
`revert(review): restore omp` subject together, never by the subject alone. A
revert made by hand is an ordinary pin change and is watched like a bump.

When a condition holds, the job opens `revert/omp-pin-<version>` with only the
`omp:` section restored to the previous pin, starts the review of its
head as the bump job does, and reports the numbers in the pull request body
and the run summary. It never opens a second pull request for a version whose
revert branch already has one, closed or not. The reviewer runs the bumped build
while it reviews the revert, so an anomaly that breaks the reviewer itself needs
the stand-in path, not another retry.

A revert is a pin change like any other, so the required `review-gate` holds
it until an unedited owner comment carries the evidence line for the pin the
revert carries: the previous version, its pinned `darwin-arm64` SHA-256, the
digest of the restored `omp:` section and the revert's head. To satisfy it,
from a clean worktree of the revert branch on the owner's Mac (an agent run on
that Mac counts) run:

```bash
make omp-candidate-check VERSION=<previous version>
```

and post the `Omp candidate check:` line it prints, ending `result=releasable`,
as a comment on the revert pull request. A later push needs a new line. The
check downloads every platform build named by the restored pin. When the
Mac copy is still in the local cache, `BINARY=~/.cache/benchbox/omp/<previous
version>/darwin-arm64/omp` runs the probes on it instead of downloading it, but
the other platforms' builds must still be served and hash to the pin. If the
build host no longer serves any of them there is no revert: pin the newest
release that passes the suite instead, through the ordinary bump.

To revert by hand, in a linked worktree run `git revert --no-commit <bump
commit>`; the bump commit changes only the `omp:` section, so this restores the
previous pin exactly. Commit, `make pr-open`, and satisfy the evidence line as
above. The bump job treats a version it already opened a pull request for as
done, so a reverted release is not bumped again until the build host publishes
a newer one.

## Mutation testing

`make review-mutation-test` mutates the reviewer decision modules (selection,
protocol, absence, retry, sweep, verdict, render, evidence, attempts, report,
`oracle_review_check.py` and `soundness_merge_digest.py`) and runs only the
review tests against each mutant, then prints a kill-rate table per module.
The module and test lists live in `[tool.review-mutation]` in
`pyproject.toml`; `make mutation-test` and its `[tool.mutmut]` scope are
separate. `_project/scripts/review_mutation.py` stages the run under
`build/review-mutation/`; `run` accepts mutmut mutant-name globs, `show`
prints one mutant's diff by name, and `report` reprints the table. A full run
takes about an hour on a laptop.

The bar is a kill rate of at least 90% for selection, protocol, absence,
retry, sweep, attempts and `oracle_review_check.py`, and at least 80% for
`soundness_merge_digest.py`, verdict, evidence, render and report.
`make review-mutation-test` is a manual integrity check; neither a pull
request nor a schedule runs it.

A surviving mutant that changes a decision, a status, a dispatch, a block,
posted text or a gate outcome needs a test that kills it, or a reason why it is
equivalent, written in the pull request body. Tests import the gate and digest scripts as
`_project.scripts.oracle_review_check` and
`_project.scripts.soundness_merge_digest`; a test that loads them under another
module name never runs their mutants.

## Cut-over

Historical: the paths below are the pre-Theseus locations; see Theseus ownership.

Done: `.github/review.yml` sets `mode: enforce`, and the checker
(`_project/scripts/oracle_review_check.py`), reported by the required
`review-gate` check, accepts only the reviewer signal:

- a latest `review-verdict` commit status on the head from the `benchbox-review`
  App's Bot account, state `success`, posted after any retarget;
- no unresolved review thread from the App.

The verdict state comes from the App's commit status: the account every agent
uses can edit or delete reviews, while a status cannot be edited or deleted and
records its creator. A success counts only when it is bound to an unedited App
review of the same head (below), whose body the gate reads for its marker and header. Statuses from other accounts or contexts,
including legacy `oracle-review-shadow`, are ignored. A status belongs to a
commit, not a PR, so the gate binds it by run: each verdict run writes its
workflow run id (`GITHUB_RUN_ID`, kept by a re-run attempt; local reviews use a
random uuid instead) into the review marker as `run_uuid` and appends
`[run <run id>]` to the success status description (within the 140-character limit). The gate passes on a
success status only when this PR has its own unedited review of that head
whose marker carries the same uuid and whose header agrees with the status.
Unedited is verified through the GraphQL `lastEditedAt` and `includesCreatedEdit`
fields; an unverifiable edit state errors the gate and never authorizes. A status from another PR at the same head, or an earlier policy,
never authorizes: any success status without a run id, including evidence
predating the requirement, fails closed and waits for a fresh verdict run.
Merged PRs predate this and never re-run the gate. The reviewer signal needs
`findings_delivery: review`, under which every run reaching a result, pending
included, posts a review then a status in the same state.

The `review-request` workflow is a notification, not a check: it triggers only on
`pull_request_review` edited and dismissed (never submitted), holds no token
permissions, and runs one `review-event` job with a single no-op step (no
checkout, secrets or API calls), producing no check run named `review` (the check that
stopped being required on 2026-10-24).
`edited` keeps edits to reviews visible in run history; the gate never
reads review bodies for its decision but rejects edited receipts when binding a
status.

`pull_request_review` runs the PR's own workflow file, so the PR controls the
notification and can delete or alter it. The verdict path does not depend on it:
after posting a head's comment, review and status, a final `review` step reads
the PR base through the API and, if `develop`, dispatches `review-gate.yml` from
`develop` with `pr` and the reviewed `head_sha`. This covers comment, dispatch
and scheduled verdict runs, whose completion carries `develop`'s head and cannot
be mapped to the PR by the gate's bridge. The step runs only with the App
configured and the head not skipped by the guard, so never before the post; it
uses the job's `actions: write` for this dispatch alone and posts no status; the
gate re-reads everything. Remaining trusted fallbacks: the `review-gate` sweep
(a `develop` push that changes gate code or policy, plus schedule) and the gate's own triggers
(`pull_request_target`, stand-in comments, dispatch).

The verdict run also posts `review-gate` itself: after the review is posted,
`drive publish` evaluates the exact head with the gate code and review policy of a
fresh `develop` checkout (the run's own checkout can be hours old) using the same
`decide()`, and posts the App-bound status, so the gate does not wait for a second workflow. Every head
change (opened, synchronize, reopened) first gets a pending `review-gate` from
`review-gate.yml` before it is evaluated, so pushing back to an earlier green
head cannot keep that head's stale green; between the push and the pending post
the earlier status is still visible.

GitHub dismisses only approvals and change requests, and the reviewer posts
comment reviews, so `dismissed` covers only human reviews, which are not
`review-gate` inputs.

Resolving a thread has no Actions event and the gate does not read threads: the
ruleset's `required_review_thread_resolution` on `develop` blocks the merge
while any thread is open, so resolving the reviewer's last thread needs no
refresh of `review-gate`. `make pr-arm` and `make pr-arm-remote` dispatch
nothing; they re-evaluate the gate decision read-only for the exact head with
the gate code and policy of `origin/develop` (never the PR checkout) and refuse
to arm unless it passes. An review edit or dismissal re-evaluates the
gate through the notification and bridge, and a `develop` push that changes the
gate code or policy re-runs the sweep. `make pr-rerun` re-runs failed CI jobs and does not refresh
`review-gate`.

A stand-in attestation must follow the reviewer's latest decisive verdict
(`success` or `failure`) on the head, so overriding a failure is deliberate; a
later non-decisive review such as `pending` does not void it.

A stand-in cannot cover open findings. `review-gate` rejects a stand-in on a
head whose latest decisive `review-verdict` status reports SHIP WITH FIXES
(including a carried or adjudicated decision), so the findings must be fixed,
withdrawn by the reviewer, or adjudicated by the owner. Stand-ins still cover
absence, an oversize brief, a refusal, and a head held because an App review
was edited, even if that head's earlier verdict had open findings.

The merge digest applies the same window to merged history and files a
`soundness-review-gap` issue for any commit it cannot account for. Fix it in a
pull request that says `Fixes #<this issue>`, or close the issue with a comment
linking the evidence that it is already fixed or was not a defect. A later digest
run also closes an issue opened only because a commit had no review signal, once
it finds one.

`review-gate` runs `develop`'s gate and checker, both accepting only the reviewer
signal. `tests/unit/scripts/oracle_reviewers/test_policy.py` fails if the live
policy leaves `mode: enforce` or delivery is not `review`.

## Required gate from trusted code

A check run from the PR's workflow file lets a PR editing `.github/workflows/`
change the check that judges it, and any PR sharing the head commit can set the
status it reads. So the required check is `review-gate`:
`_project/scripts/oracle_gate.py` imports the decision and helpers from
`_project/scripts/oracle_review_check.py` rather than reimplementing them, and
posts `review-gate` on the PR head with the reviewer App token. The pass rule is
the checker's: only exempt paths changed, the App's latest review of the head
reports success, or a valid stand-in covers the
exact head; otherwise failure. The script re-reads review state just before
posting, so a stale evaluation posts the fresh decision rather than overwriting
a newer one. It posts only for PRs based on `develop`, the one branch whose
ruleset requires the gate: the status is the commit's, so a same-head PR into
another branch, where the diff might be exempt-only, must not replace a
`develop` PR's failure with a success.

A same-repo PR could still add a workflow with `statuses: write` posting a
forged `review-gate` success to its own head, so the workflow alone does not
make the context unforgeable. The unit test fails on any step outside
`review-gate.yml` that could post the context, but a generated file or new
workflow could still land one. The ruleset closes this: the required
`review-gate` check is scoped to the `benchbox-review` App's integration ID
(5201041), so only that App's statuses satisfy it. Without that binding a forged
success would count and the gate property would not hold.

`.github/workflows/review-gate.yml` runs `develop` code only. Triggers:

- `pull_request_target` (opened, synchronize, reopened, ready_for_review,
  edited);
- created, edited and deleted issue comments whose body (or, for an edit,
  previous body) contains the stand-in marker anywhere, so leading whitespace,
  which the checker strips, still triggers; the checker decides on the exact
  text;
- completion of `review-request` (the bridge for review edits and
  dismissals, which have no trusted trigger; verdict runs post the gate
  themselves);
- `workflow_dispatch` with a `pr` input;
- a `schedule` sweep over open PRs targeting `develop`;
- a `push` to `develop` that changes the gate workflow, the gate or checker
  scripts, or the reviewer, soundness or inert path policy, so a gate or policy
  change re-evaluates open PRs without waiting for the schedule.

GitHub delays and drops scheduled runs, so those pushes bound latency for gate
and policy changes and the schedule covers everything else. Only the sweep job runs on
`push`; the gate and bridge jobs exclude it. Push sweeps share one concurrency
group, separate from every PR's, and queue rather than cancel, so a running
sweep finishes before the next starts.

A completion run evaluates nothing: its `bridge` job finds the open `develop` PR
whose head is the completed run's head commit (not the payload's first PR, which
can target another branch or be stacked on that head) and dispatches the gate
for it from `develop`. Gate and sweep jobs check out `develop`, never the PR,
sparsely (gate, predicate, reviewers policy), run the script with pinned
`pyyaml` as `review-verdict` does, and mint the App token as `review-verdict`
does, from the same `review` environment and secrets. If the reviewers policy
cannot load, the script errors rather than deciding with empty rules; the sweep
records every per-PR error and fails if any PR errored. Runs evaluating a PR
share one concurrency group keyed by its number that queues rather than cancels, so
runs are serialized instead of racing and a newer pending run replaces an older pending
one before it starts.

When evaluation fails after the head SHA is known, whatever the cause (API,
network, malformed payload, policy), the script posts `failure` for that head
with a short error description and exits with the error code, so an earlier
`success` cannot outlive a gate that can no longer evaluate. This is
deliberately fail-closed: an API outage turns every touched PR to `failure`
until its next successful evaluation. The PR read is retried three times,
waiting 2 then 4 seconds. If it still fails, the script makes one GraphQL read of
the PR's `headRefOid` and posts `failure` there if it is a 40-character
lowercase hex SHA. An optional `--head-sha` is only a claim: when it differs from
the head GraphQL reports for that PR, or the PR does not exist, nothing posts,
so a dispatch naming another PR cannot paint a foreign head red. A live REST
read always wins. Sweep runs and dispatches pass a head;
`pull_request_target` runs pass the event payload's head, validated by the
resolve step. The remaining gap: if REST and GraphQL both fail, nothing posts
and the prior status stands until the next sweep.
Every reader of `review-gate` (the merge landing checks, the remote closeout and
the comment-cleanup scope check) ignores a status whose creator is not the
`benchbox-review` App.
When the GraphQL read of a receipt's edit state fails, the evaluation errors and
the gate posts `failure` rather than treating the receipt as edited.
PRs not based on `develop` and `--no-post` runs never post, errors included. The
sweep lists open `develop` PRs with `gh api --paginate`, with a 45-minute
timeout.

`review-gate` became required on 2026-10-21, scoped to the `benchbox-review`
App's integration ID, alongside `review`, which stopped being required on
2026-10-24 after a side-by-side comparison
(`_project/decisions/oracle-review-check-retired-2026-10-24.md`). The notification workflow, `review-request`,
now only notifies; its completion after a review event is how `review-gate`
re-evaluates without a trusted trigger of its own.

## Theseus promotion trust

A change to `.github/theseus-lock.json` is reviewed as an ordinary change: the
reviewer reads only the lock diff, never Theseus source. The source, delta and
wheel-equals-source checks are mechanical and model-free, as are the workflow-pin
checks, and every downloaded artifact's SHA-256 is verified. The locked
`source_commit` must be the merge of a Theseus `main` pull request whose merged
tree equals its head's tree and whose head had a `review-gate` success from the
App named in `promotion.gate_login`. Commits between two locks are trusted to
Theseus's `main-review-gate` ruleset without verification; this is a deliberate owner
decision, adjudicated on #4674. The hosted gate requires an unedited review SHIP receipt bound to the
exact consumer head and canonical lock digest; a stand-in approval cannot
authorize a promotion.

Preparation and the hosted gate read only the canonical lock path at the exact
base and head commits. Renaming another file into that path does not establish a
prior trusted lock: if the base has no canonical lock, bootstrap authorization is
required. Renaming the canonical lock away is removal and is refused. Only an
explicit GitHub HTTP 404 or a successful local tree lookup showing no canonical
file counts as absence; other lookup failures hold the promotion.

Dependency wheel hashes in the proposed lock are not provenance. Each dependency
must also match an independently trusted pin in the **base commit's**
`.github/review.yml`:

```yaml
promotion:
  dependencies:
    normalized-package-name==1.2.3: <64-character lowercase SHA-256>
```

Names use lowercase with runs of `.`, `_`, and `-` normalized to `-`. The
mapping defaults to empty, denying every dependency until its version and hash
have been pinned through a separate trusted policy change. An author cannot
authorize a new dependency by changing the policy in the promotion PR.
`allowed_artifact_hosts` still limits download locations; an allowed host does
not authorize arbitrary wheel bytes.
An explicit empty `allowed_artifact_hosts` list is a configuration error, not
a request to restore its default.

The lock cannot contain two dependencies whose normalized distribution names
match, even at different versions. Base-pinned dependency wheels may contain
native libraries and wheel `.data` files. Their downloaded bytes, archive paths,
metadata files, and RECORD hashes and sizes are verified without executing the
contents. The promoted Theseus wheel retains its stricter source-match and
pure-package rules, including rejection of native libraries and `.data` files.

BenchBox's policy no longer carries `bootstrap_baseline_commit`,
`bootstrap_path_map` or `bootstrap_reviewers`. The cutover to the Theseus
package is complete, the base branch has a lock, and every promotion is a
promotion from that lock. The block holds only `package`, `repository`,
`gate_login` and `dependencies`. `gate_login` names the Theseus review App whose
`review-gate` success the lock provenance check requires; without it every lock
change holds. Theseus parses the `bootstrap_*` keys as optional and reads them
only to authorize a first promotion, when the base branch has no lock, which
this repository no longer is. Adding them back changes nothing for a promotion
from the existing lock.

No Theseus file is a required read, and nothing is staged under
`.review-promotion/`. Workflow pins and the workflows the callers reference are
checked mechanically (`executed_surface` in `verify_lock_change`). The Theseus
ADR 0001 amendment, "a lock change is not a review of Theseus", supersedes
earlier review-depth guidance for lock changes, including
`_project/decisions/review-depth-and-capacity-2026-11-05.md`.

The review size and capacity limits belong to Theseus. `brief_max_bytes` is not
a policy key, and a policy with an unknown top-level key is refused.

## Review vocabulary of Theseus 0.2.x

Theseus 0.2.0 renamed every `oracle` name to `review`; BenchBox then renamed
its in-repo names to match. In BenchBox:

- The caller workflows are `review-verdict.yml`, `review-gate.yml` and
  `review-request.yml` (workflow name `review-request`, which the gate's
  `workflow_run` trigger names). Their `if:` and concurrency expressions are the
  ones in Theseus's `examples/consumer`, and the Theseus CLI hard-codes the file
  names. The concurrency groups name only the current `/review` and
  `Review adjudication:` spellings.
- The policy is `.github/review.yml` and the omp config is
  `.github/review-omp-config.yml`; both callers pass
  `policy_path: .github/review.yml`. `status_context` is `review-verdict`.
- The in-repo scripts, Makefile targets and tests carry review names:
  `scripts/local_review.py`, `_project/scripts/review_gateway_host.sh`,
  `_project/scripts/review_mutation.py` (`make review-mutation-test`),
  `make review-backoff-reset`, `make omp-candidate-check` and `make review-infra ACTION=status|setup|rotate` in `make/review.mk`,
  and the fixtures under `tests/fixtures/review_candidates/`. The benchmark
  correctness-oracle coverage map (`make/oracle.mk`) is a different subject and
  keeps its name.
- Every BenchBox consumer reads `review-gate` and `review-verdict`
  (`scripts/pr_landing.py`, `scripts/pr_arm.py`, `scripts/check_comment_cleanup_scope.py`,
  `_project/scripts/soundness_merge_digest.py`, `scripts/ruleset_drift_check.py`).
  Nothing reads an `oracle-*` status (the digest still recognises the historical `oracle-verdict` review headings of merged PRs). The drift check reports `oracle-gate` as an unexpected required context.
- **Infrastructure names.** The callers use `environment: review` and pass
  `tailscale_tag: tag:review-ci`, the tag the tailnet policy and OAuth client use;
  cloud builder sessions join with the same tag. The secrets block passes each callee
  secret by name from the `review` environment:
  `REVIEW_CLIENT_ID: ${{ secrets.REVIEW_CLIENT_ID }}`, and the same for
  `REVIEW_APP_PRIVATE_KEY`, `REVIEW_GATEWAY_TOKEN` and `REVIEW_GATEWAY_URL`. The
  GitHub App is `benchbox-review`.
- Environment variables read by Theseus or by BenchBox's scripts use the
  `REVIEW_` prefix (`REVIEW_CLOUD_GATEWAY_TOKEN`, `REVIEW_GATEWAY_URL` in cloud
  sessions, `REVIEW_LOCAL_RECORD_OUT`). Gateway clients are `review-ci`,
  `review-local` and `review-cloud`, and the gateway directory is
  `~/.omp/review-gateway`. The local review state is
  `~/.cache/benchbox/local-review`.
- The comment forms are `/review`, `Stand-in review: APPROVE <sha>`,
  `Review adjudication:` and `Review backoff reset:`. The old `/oracle-review`,
  `Stand-in oracle review:` and `Oracle adjudication:` spellings are no longer
  documented; do not use them.
- `review-gate` is the only required review context; the owner removed the legacy
  `oracle-gate` from the live ruleset on 2026-11-10.

### Pin-watch continuity at the policy rename

The v0.2.4 watch reads Git history of its policy path without following renames.
The new path therefore starts a new history; it does not inherit the previous
pin's observation window. This cutover loses no active window: the last omp
bump was `18.13.3` → `18.16.0`, commit
`c3b677c0ae97ae7afcc08fe0e59cc549b1d013b9`, merged
2026-11-07 at 03:08:48 UTC. The
[2026-11-08 watch run](https://github.com/BenchBox-dev/benchbox/actions/runs/42507381303)
reported `state=clear`: all 10 of the configured 10 reviews were observed,
with zero absent or invalid attempts. The window settles after 10 reviews or
48 hours (the latter deadline was 2026-11-09 at 03:08:48 UTC); it had already
settled before this rename. No omp version changes in this PR.

The pinned engine already accepts `revert(review): restore omp `:
`omp_watch.py` at `8635dc71ec169886082c1afbc1a9080920237db2` defines it as
`REVERT_SUBJECT_PREFIX` and includes it in `REVERT_SUBJECT_PREFIXES`, which
`PinChange.is_revert` checks along with the automation author.
`test_the_pinned_engine_recognises_the_review_named_revert_subject` exercises
that actual verified engine, rather than merely checking workflow text.

## Review body formats BenchBox reads

BenchBox reads two generations of review output and keeps both readers
permanently, because the merge digest reads merged history.

- **Current format.** The body opens `### review-verdict: <state> for <sha>`
  (historically `oracle-verdict` and `oracle-review-shadow`), then a
  `Decision: **<label>**` line, then bold section titles with
  `- **<Severity>**` bullets. An inline finding thread's first line starts
  `**<Severity>**: `.
- **Redesigned format.** The body opens with a verdict-first headline
  `### <mark> <DECISION> · …` and carries the hidden marker
  `<!-- review-verdict: v2 <state> <40hex> -->`. Findings are listed as
  `<mark> **<Severity>** · D<n> · <title>` (collapsed ones in
  `<details><summary><mark> <b><Severity></b> · D<n> …`), and an inline thread's
  first line is `<mark> **<Severity>** · D<n> · <title>` plus a
  `<!-- review-defect: c<n>-D<n> -->` marker. Severity words are unchanged:
  Critical, High, Medium, Low.

The contract is the protocol record (`<!-- review-protocol: v1 … -->`), the
hidden markers and the frozen status tokens, not the prose. Where a record is
present it decides: the decision and the open defects' severities come from it,
and a thread's severity comes from its `review-defect` marker joined to the
record's open defects. The headline words are never parsed. Title-line and
section scraping remain only as the fallback for old-format history and for
bodies without a record (for example when the marker limit forced the record
out), which are read from their `<details>` blocks and `**Still open**` lists.

The soundness merge digest reports a bot thread whose severity is in neither
the record nor its title line as an "unclassifiable bot thread"; it counts as
an override when resolved. It is never read as Low and never as not-an-override.

`scripts/check_comment_cleanup_scope.py` accepts a reviewed head whose body
carries either the verdict heading or the v2 hidden marker, and fails closed
for a body with neither, with conflicting claims, or with a repeated marker.

`scripts/pr_landing.py` treats a `review-gate` `failure` as pending when its
description is either `review: waiting for the review's verdict on <head>,…` or
begins with the frozen token `Waiting for review-verdict` and contains
`Stand-in review: APPROVE <head>`. Any other failure description stays a failure.

From Theseus v0.2.11, `review-gate` posts `pending` (not `failure`) while a head has
no verdict and no stand-in, with a description that begins `Waiting for review-verdict`;
`pr_landing` reads `pending` as pending directly. The two `failure` forms above stay
accepted so that statuses posted by earlier releases on open pull requests keep
reading as waiting.
