---
develop_sha: 2eb03f3e67ec8f7f1347738f29696fa39ed5f526
measured_at_sha: dd20aed2d53a87a4c34ae74c73a187cfa9bf3c5e
checked_sha: dd20aed2d53a87a4c34ae74c73a187cfa9bf3c5e
replay_sha: 8a8aef3ea84ffe6189c9a9b736c13661239a1efb
replay_scope: Staged TPC-H Polars plans at SF 0.01 and SF 0.1 through intake and reconstruction. Earlier replays covered workflow and publication at 50183db50c15b46a1dbd474d3bf7cd297f1c2975, scanner verification at 12acfd365b313374e057d97cb7191f4a98a5dc7d, and drift guards at 94b2da915a78d525d8adf8ea1efa554914b28984.
---

# Remediation contract evidence

This record re-derives the accepted remediation claims from their source
instances. The exact test nodes and control outcomes below are the evidence;
the counts are only a replay summary.

## Seed plan identity

Staged Polars runs `0c895319` and `cb0b2944` each bound 22 plans. Q2, Q3,
Q8, Q10, Q17, Q18 and Q21 each retained one body across three measured
iterations at both scales. Q8 and Q17 each retained two references to the
same cache, and Q10 retained its top-k predicate.

- `test_official_runs_explain_identical_power_sql_before_the_next_phase`
  records DuckDB's row count at EXPLAIN. The same SQL must see 10 rows in the
  first power phase and 11 in the second, not 11 on behalf of both.
- `test_second_run_power_plans_get_their_own_entries_and_reattach_by_run`
  covers labeled and unlabeled rows through export and load.
  `test_second_run_power_rows_need_their_own_run_qualified_entries` refuses
  missing, aliased, swapped and iteration-mismatched evidence.
- `test_plan_variant_runtime` selects the measured row rather than a generic
  Q1 runtime; it covers legacy run-2 throughput, multiple streams, a missing
  first run, malformed suffixes and `power:2:i3`.
- `test_official_power_capture_cell_cannot_publish_its_primary_without_a_plan`
  removes the companion from a cell that requires it; `test_power_scope_refuses_non_power_entries`
  rejects throughput and maintenance keys even with run and iteration suffixes.
- `test_polars_plan_text_is_stable_across_dynamic_predicate_ids` and
  `test_polars_cache_aliases_remain_distinct_and_literals_survive` distinguish
  optimizer metadata from query literals. `test_plans_payload_preserves_each_distinct_text_plan`
  checks the fingerprint and body at each measured iteration.

## SCD2 validation

The source of truth is the SCD2 operation set in
`benchbox/core/write_primitives/catalog/operations.yaml`. Every operation has
an intended case and a rejected case in
`tests/integration/test_write_primitives_duckdb.py::TestWritePrimitivesSCD2DuckDB`:

- `merge_scd_type2_basic`: `test_scd2_basic_executes_validates_and_cleans_up`
  succeeds; `test_basic_wrong_insert_count_fails_cardinality_bound` rejects an
  under-inserted write.
- `merge_scd_type2_no_change`: `test_scd2_no_change_is_idempotent` succeeds;
  `test_no_change_noop_against_missing_keys_fails_validation` rejects a no-op
  with deleted unchanged keys. `test_no_change_companion_check_is_load_bearing`
  is the vacuity control.
- `merge_scd_type2_new_keys_only`:
  `test_scd2_new_keys_only_inserts_without_closing` succeeds;
  `test_failing_validation_reports_validation_failed_not_success` rejects a
  duplicate current version. `test_new_keys_only_no_rows_closed_scoped_to_new_keys`
  is the cross-operation scope control.

The isolated N2 control deletes unchanged keys 21-40 and applies the real
`merge_scd_type2_no_change` write SQL. The three old offending queries return
zero rows, while `every_unchanged_key_has_current_version_matching_hash`
returns 20 rows. The old query set therefore passes vacuously; the positive
companion rejects the missing persistence state. The SCD2 selection replay
passed 13 tests.

Producer-to-persistence-to-consumer trace: the staging tables and operation
write SQL produce the dimension rows; `scd2_ops_dim_customer` is the
persistence; validation queries and `OperationResult` consume the rows. The
successful, rejected, repeatability, and companion-control nodes exercise that
write-to-validation seam for all three operations.

## Cohort ranking and read-model persistence

The source of truth is `_build_benchmark_summaries` in
`_project/scripts/explorer_pipeline/pipeline.py`, with persisted consumers in
`results`, `benchmark_rankings`, `cohort_metadata`, and
`result_detail_metrics`:

- `test_mismatched_query_sets_are_not_ranked` rejects a cohort whose three
  members have query sets of 197, 206, and 220 IDs; the exclusion is persisted
  as `mismatched_query_set` and every member is ineligible.
- `test_non_rankable_query_gap_does_not_exclude_rankable_peers` rejects the
  incomplete member with `missing_primary_metric` while two complete peers
  remain eligible.
- `test_partial_query_set_does_not_poison_complete_majority` rejects the
  partial member with `mismatched_query_set` while the complete majority stays
  eligible.
- `test_partial_query_set_exclusion_reaches_every_read_model_consumer` runs
  the producer through the real pipeline and verifies the partial member's
  exclusion and ineligibility in all four persisted consumers; the two
  complete peers remain eligible in `benchmark_rankings`.

Producer-to-persistence-to-consumer trace: result bundles produce
`ManifestEntry` and `DetailResult`; `DuckDBSnapshotBuilder` persists the
cohort and result rows; the explorer's result, ranking, cohort-metadata, and
detail views consume those rows. The end-to-end partial fixture is the seam
control for the prior failure mode where a partial input could leave the
downstream read model incomplete or poison peer rankings.

## Publication receipt and journal reconciliation

The authorized receipt producers are the legacy publication workflow and the
publication-transaction workflow. Their durable attestation is stored in the
publication journal; the deploy-time reconciliation consumer compares the
signed receipt identity with the candidate's recorded parent before a Pages
write. The cross-writer contract is exercised by
`tests/unit/workflows/test_publication_rollback.py::test_deploy_revalidates_signed_receipt_identity_across_both_live_receipt_writers`.

The allowed publication seam replay covers both successful and rejected
paths:

- `test_recovery_required_reconciles_forward_to_durable` accepts a successful
  provider observation and commits the durable transaction.
- `test_recovery_reconciliation_requires_succeed_status`,
  `test_recovery_reconciliation_rejects_mismatched_deployment_id`,
  `test_recovery_reconciliation_rejects_missing_deployment_id`,
  `test_recovery_reconciliation_requires_controller_workflow_sha`, and
  `test_recovery_reconciliation_rejects_pre_send_failure` reject mismatched,
  incomplete, stale, or pre-send evidence.
- `test_cas_conflict_detection` rejects a writer using an old journal parent;
  `test_ambiguous_push_failure_reconciles_remote_success` and
  `test_timeout_resolution` distinguish an unknown push outcome from a
  confirmed remote journal head; `test_corrupt_journal_fails_closed` rejects
  missing or invalid persistence state.

## Prescribed replay command

At `checked_sha` (`dd20aed2d53a87a4c34ae74c73a187cfa9bf3c5e`), the prescribed
replay was:

```bash
uv run -- python -m pytest \
  tests/unit/scripts/explorer_pipeline/test_pipeline.py \
  tests/unit/scripts/publication/test_transaction.py \
  tests/unit/scripts/publication/test_journal.py -q
```

The clean detached-worktree result was `112 passed`. The command and pinned
SHA define the replay; the aggregate count is summary evidence only.

The prescribed pipeline and publication seam replay passed 112 tests after
the end-to-end cohort consumer control was added. Re-run the cited nodes after
any source or consumer change; a passing aggregate count is not acceptance of
the collective claim.

## PR #2122 review follow-ups (Tier 3 CLI batch)

Three Codex inline findings on PR #2122 (all unresolved threads at
remediation time), each reproduced before fixing. Producer chain for the
P1 class: `LogicalOperator.to_dict` writes depth-truncation markers,
`.plans.json` persists them, `QueryPlanDAG.from_dict` rehydrates the
companion, and `compare_query_plans` consumes the rehydrated DAGs.

- P1 truncated plans indistinguishable after reload: the pre-fix probe
  (`/tmp/p1_probe.py`, depth-3 chains differing only at the leaf,
  serialized with `max_depth=1`) reloaded STALE/STALE and compared at
  1.0 with zero mismatches.
  `tests/unit/core/query_plans/test_query_plans_comparison.py::TestTruncationCaveat::test_truncated_pair_with_differing_full_fingerprints_is_flagged`
  succeeds (0.867 overall, one `structure_mismatch` carrying the
  truncation reason); the same node failed pre-fix via stash, alongside
  `test_non_truncated_difference_has_no_caveat` failing pre-fix only on
  the new attribute and passing on behavior both before and after.
  `test_truncated_identical_pair_compares_clean` rejects the
  false-positive direction (identically truncated identical plans stay
  at 1.0 with no caveat).
- Truncation preservation at the reload seam:
  `tests/unit/core/results/test_query_plan_models.py::TestTruncationPreservation::test_from_dict_preserves_shallowest_cut`
  succeeds (cut recorded as 2, integrity STALE);
  `test_from_dict_full_depth_has_no_truncation` succeeds (no cut,
  VERIFIED);
  `test_find_truncation_depth_ignores_non_markers` rejects
  non-marker/boolean payloads.
- P2 lazy benchmark import for completion: pre-fix fresh-process probe
  returned `[]` for nyctaxi/joinorder/vector_search while tpch_skew
  completed incidentally.
  `tests/unit/cli/test_benchmark_hooks.py::TestBenchmarkOptionShellCompletion::test_completion_imports_lazy_benchmark`
  succeeds (registry + module entry wiped, completion re-imports and
  still offers `skew_preset=`);
  `test_completion_unknown_benchmark_is_silent` rejects unknown ids
  with no completions; the fresh-process `BashComplete` probe for
  `--benchmark nyctaxi --benchmark-option tax...` now yields
  `taxi_types=`.
- P2 stale run reference: `docs/reference/cli/run.md` stated plain
  `run` has no `--streams` flag in two passages; both now document the
  canonical `--streams` spelling with `--concurrency` as alias, and a
  docs-wide grep finds no remaining `has no --streams` claim.

## Execution-engine provenance through result export

The review of `7eff3646dfa3e9dea10a6be0e3bee32982759a0d` identified two
accepted defects: current Polars engine requests did not affect newly derived
variant identity, and config-only requests disappeared during load/re-export.
The repairs use existing producer evidence without changing published bundles
or assigning new engine suffixes to legacy identities.

The behavioral instances in
`tests/unit/core/results/test_execution_variant_schema.py` are:

- `test_current_polars_producer_request_defines_variant[default]`,
  `[in-memory]`, and `[streaming]`: the actual adapter writes
  `configuration.engine_requested`; the result exporter consumes it to persist
  distinct requested-engine variants. The default control has no engine suffix,
  and no case invents an adapter receipt.
- `test_config_only_engine_request_survives_load_export[default]`,
  `[in-memory]`, and `[streaming]`: `config.execution_engine` is loaded into
  run configuration, persisted by JSON export, and consumed by a second load.
  All requests and unknown applied/observed values survive; no platform receipt
  is synthesized, and the source bundle remains unchanged.
- `test_legacy_engine_request_keeps_existing_identity[None]` and
  `[polars-df]`: legacy explicit streaming evidence remains readable, but both
  missing and already-recorded legacy identity stay `polars-df`, not
  `polars-df+streaming`; source bundles remain unchanged.

These instances and the existing complete-receipt round trip passed together
with CLI export and Explorer transformer tests: 230 passed. Replay with
`uv run -- python -m pytest tests/unit/core/results/test_execution_variant_schema.py tests/unit/cli/test_cli_output.py tests/unit/test_results_exporter.py tests/unit/scripts/explorer_pipeline/test_transformer.py -q`.

## PR #2888 review remediations

Code source commit: `45b2751364e00e8d71d1c9ed907bb841b944ce76`.
This is a replay of the contract tests and full fast suite; it does not replace
the original measurements bound by this file's `checked_sha`.

The accepted Oracle findings were on PR #2888 head
`cccec335475cc35bc2f2c1c828989e47d009af5e`: mutable tag mirrors could diverge
from upstream content, ClickHouse/Trino consumer overrides could drift from
Compose, and CedarDB mirror failure could suppress DuckDB throughput evidence.
The fixes below are in source commit `45b2751364e00e8d71d1c9ed907bb841b944ce76`.

### Digest-pinned ClickHouse and Trino mirrors

Enumerated instances: ClickHouse
`clickhouse/clickhouse-server:25.8@sha256:0152dd511befe6a2c2ef53e930726179669b08116da78500b37c51c96ff5ee77`
and Trino
`trinodb/trino:480@sha256:1565e8cac299a32dd9177a4da2d748da4ceb9f1560a9c409d1d18fd72ea5253e`.

The Compose defaults produce the source tag-plus-digest references.
`mirror-ci-images.yml` extracts and requires the digest, inspects GHCR by
repository digest, and persists copied content under a digest-derived tag using
`skopeo copy --all --preserve-digests`; it then re-inspects the digest and hashes
the raw manifest. `nightly-v2.yml` and `docker-integration.yml` consume GHCR
references carrying those same digests; parity is independently checked below.

The ClickHouse/Trino positive nodes in `tests/unit/workflows/test_nightly_t3_workflow.py` passed:

- `test_mirror_reuses_an_existing_digest_without_reading_docker_hub[clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_reuses_an_existing_digest_without_reading_docker_hub[trino-trinodb/trino:480]`
- `test_mirror_copies_only_a_missing_digest_and_checks_the_result[clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_copies_only_a_missing_digest_and_checks_the_result[trino-trinodb/trino:480]`

Rejected controls passed for each source instance:

- `test_mirror_refuses_an_unpinned_compose_source[clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_refuses_an_unpinned_compose_source[trino-trinodb/trino:480]`
- `test_mirror_fails_if_existing_digest_reference_returns_other_content[clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_fails_if_existing_digest_reference_returns_other_content[trino-trinodb/trino:480]`
- `test_mirror_checks_the_digest_after_copy[clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_checks_the_digest_after_copy[trino-trinodb/trino:480]`

The non-missing-error matrix rejected auth denial, timeout, and HTTP 503 without
a copy for each image:

- `test_mirror_fails_closed_on_non_missing_registry_errors[unauthorized: access denied-clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_fails_closed_on_non_missing_registry_errors[unauthorized: access denied-trino-trinodb/trino:480]`
- `test_mirror_fails_closed_on_non_missing_registry_errors[Get https://ghcr.io/v2/: dial tcp: i/o timeout-clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_fails_closed_on_non_missing_registry_errors[Get https://ghcr.io/v2/: dial tcp: i/o timeout-trino-trinodb/trino:480]`
- `test_mirror_fails_closed_on_non_missing_registry_errors[unexpected status code 503 Service Unavailable-clickhouse-clickhouse/clickhouse-server:25.8]`
- `test_mirror_fails_closed_on_non_missing_registry_errors[unexpected status code 503 Service Unavailable-trino-trinodb/trino:480]`

The existing CedarDB digest control passed:
`test_mirror_keeps_the_cedardb_digest_reference`.

These nodes execute the workflow shell step with isolated fake registry tools.
They prove digest handling and fail-closed branches, not live GHCR publication
or a live Docker pull; those remain post-merge checks.

### ClickHouse and Trino consumer parity

The two enumerated Compose-to-consumer nodes in `tests/unit/workflows/test_docker_integration_workflow.py` passed:

- `test_ci_mirror_refs_match_compose_default_digests[clickhouse-docker/clickhouse/docker-compose.yml-CLICKHOUSE_IMAGE]`
- `test_ci_mirror_refs_match_compose_default_digests[trino-docker/trino/docker-compose.yml-TRINO_IMAGE]`

The source is each Compose image default; the persisted consumer contract is
the GHCR image override in each of `nightly-v2.yml` and
`docker-integration.yml`; the downstream jobs use those overrides for their
service image. Four isolated negative controls mutated ClickHouse and Trino
independently in each consumer workflow; each mutation was rejected (4/4).

### Independent DuckDB and CedarDB throughput evidence

In `nightly.yml`, DuckDB `throughput-uat` produces its job result and artifacts
independently; CedarDB `throughput-uat-cedardb` alone needs `mirror-cedardb` and
exports `cedardb_sweep_outcome`. Both jobs upload logs on failure.
`throughput-uat-signal` waits for both job results and publishes the
`nightly/throughput-uat` commit status; only `success:success` maps to success,
cancellation maps to error, and all other result pairs map to failure. The
DuckDB baseline artifact is uploaded only after a successful DuckDB sweep.

Passing positive nodes in `tests/unit/workflows/test_nightly_throughput_uat_contract.py`:
`test_failure_signal_waits_for_both_independent_jobs`,
`test_only_both_successful_jobs_publish_success[success-success-success]`,
`test_baseline_record_is_uploaded_only_after_a_successful_duckdb_sweep`, and
`test_status_description_reports_cedardb_sweep_outcome_without_a_quarantine_label`.

Both separate failure-artifact instances passed:

- `test_each_throughput_job_uploads_its_logs_on_failure[throughput-uat-Upload throughput UAT logs and results-~/Developer/benchmark_runs/logs/uat_throughput_duckdb_*]`
- `test_each_throughput_job_uploads_its_logs_on_failure[throughput-uat-cedardb-Upload CedarDB throughput UAT logs and results-~/Developer/benchmark_runs/logs/uat_throughput_cedardb_*]`

Rejected status controls passed:
`test_only_both_successful_jobs_publish_success[success-skipped-failure]`,
`test_only_both_successful_jobs_publish_success[success-failure-failure]`,
and `test_only_both_successful_jobs_publish_success[failure-success-failure]`;
cancellation is rejected as success by
`test_only_both_successful_jobs_publish_success[cancelled-success-error]`.
The signal test runs the actual workflow shell against a fake `gh` boundary
and checks the emitted commit-status fields.

A real nightly dispatch on merged `develop` is still required to verify actual
GitHub job outputs, artifacts, and status contexts.

### Verification at historical replay tree `8405f5e3c76ecb679e46079c737083d36494ba57`

Focused workflow tests passed 105:

```bash
uv run -- python -m pytest tests/unit/workflows/test_nightly_t3_workflow.py tests/unit/workflows/test_docker_integration_workflow.py tests/unit/workflows/test_nightly_throughput_uat_contract.py -q
```

The full configured verifier passed: 37,273 tests passed, 26 skipped, 857
warnings, and 4 subtests passed; `ty check` reported 669 diagnostics and exited 0.

```bash
uv run -- ruff check . && uv run ty check && uv run -- python -m pytest -m fast -q
```
Changed-test Ruff check and format check, codespell 2.4.3, and
`make comment-policy-check` passed. The 4/4 consumer drift controls also
passed their expected rejection outcome. Docker CLI is unavailable in this
environment; no real Compose CLI config or live registry inspection was
performed.

### Current replay at `50183db50c15b46a1dbd474d3bf7cd297f1c2975`

After the branch rebase, the PR #2888 workflow contract selection passed 105
tests:

```bash
uv run -- python -m pytest tests/unit/workflows/test_nightly_t3_workflow.py tests/unit/workflows/test_docker_integration_workflow.py tests/unit/workflows/test_nightly_throughput_uat_contract.py -q
```

The pipeline/publication seam replay passed 112 tests:

```bash
uv run -- python -m pytest tests/unit/scripts/explorer_pipeline/test_pipeline.py tests/unit/scripts/publication/test_transaction.py tests/unit/scripts/publication/test_journal.py -q
```

The full fast suite passed 37,273 tests, 26 skipped, 861 warnings, and four
subtests in 297.20 seconds:

```bash
uv run -- python -m pytest -m fast -q
```

Full-project `uv run ruff check .` passed; `uv run ty check` exited 0 with 674
diagnostics.

## PR #2821 scanner review findings

The nine Oracle findings were reproduced on the pre-fix branch. Each fix keeps
the original source as the durable input; the scanner adapter output is consumed
by the comment-policy parser and its finding rows.

- Shell pipeline masking: the shell source producer writes
  `echo 'pass' | python3 # explanation`; `mask_embedded_sources` now masks
  embedded heredocs only, leaving the shell line for the tokenizer. The
  consumer test is
  `tests/unit/scripts/test_comment_policy.py::test_piped_interpreter_masking_preserves_trailing_shell_comment`;
  it requires the trailing comment and rejects embedded payload leakage.
- Static `echo` and `printf` output: bashlex supplies producer arguments,
  `piped_producer_text` reconstructs supported bytes and formats, and the
  interpreter scanner consumes the reconstructed source. Positive cases,
  including octal escapes, `echo -e`, `%s`, and empty `printf` formats, run in
  `test_piped_producer_payloads_reach_stdin_interpreters` and
  `test_piped_printf_format_is_evaluated`; `test_piped_node_source_reports_javascript_comment`
  exercises the Node consumer. The rejected `%d` conversion and dynamic or
  unsupported producers are controls in
  `test_piped_dynamic_or_unmodeled_stdin_fails_closed`.
- MDX ESM shape recognition: the original MDX source is retained after
  block-comment-tolerant shape validation; `javascript_requests` sends the
  complete statement to the TypeScript scanner. Both inter-token forms are
  exercised end-to-end by `test_mdx_esm_intertoken_comments_are_reported`;
  `test_mdx_prose_import_lookalikes_are_not_code` rejects prose lookalikes.
- Static runner paths with spaces: the shell command AST feeds
  `PythonBindings.runner_payload`, which now tests executable basenames rather
  than rejecting whitespace anywhere in an absolute path. The positive
  `/opt/My Tools/python3` case is in
  `test_python_runner_command_strings_are_scanned`; non-source application
  arguments remain covered by `test_shell_application_arguments_are_not_executable_source`.
- Absolute interpreter paths in pipelines: `SHELL_INLINE_INTERPRETER` now
  admits recognized executable basenames behind a path prefix, so
  `echo '# hidden' | /usr/bin/python3` reaches the consumer scanner. The
  regression is in `test_piped_producer_payloads_reach_stdin_interpreters`.
- Pipeline redirects: descriptor analysis preserves consumer stdout and
  stderr plus producer stderr, while requiring coverage for a consumer stdin
  override. The positive and fail-closed controls are
  `test_piped_unrelated_redirections_preserve_stdin` and
  `test_piped_consumer_stdin_redirection_fails_closed`.
- Bash `echo -e` octal escapes: the decoder treats `\0` followed by up to three
  octal digits as one escape, separately from the `printf` format path.
  `test_piped_producer_payloads_reach_stdin_interpreters` exercises
  `\0043 hidden` as `# hidden`.
- Runner command string ordering: Python runner payloads now scan a complete
  static shell command string before matching an interpreter basename at its
  suffix. `test_python_runner_command_strings_are_scanned` covers a comment
  followed by `/usr/bin/python3`.
- Multiline MDX block comments: statement extraction tracks block-comment
  boundaries before shape validation and passes the complete statement to the
  TypeScript scanner. The multiline case in
  `test_mdx_esm_intertoken_comments_are_reported` requires the comment.


The original focused scanner regressions passed 36 tests; the five additional
fix groups passed 25 tests. The full policy unit file passed 716 tests with
`-n 0`. `make comment-policy-check` scanned 5,749 files with zero violations
and passed all 19 native syntax tests.

### Findings D10-D12

- Split runners: the review's plain `sudo`, `env` and `nohup` forms already
  yielded comment findings on this head. The option-bearing
  `sudo -u nobody python3 -c '# explanation'` form instead returned a coverage
  error. `sudo` and `nohup` now use `runner_command_start` and the registered
  option parser; `env` retains its existing strict `command_words` normalization.
  `test_split_runner_interpreter_arguments_are_scanned` checks eight split forms.
  Unsupported `sudo` and `nohup` flags fail closed in
  `test_unknown_split_runner_options_fail_closed`.
- `printf %%`: before the fix,
  `printf '%%\n# explanation\n' | python3` reconstructed two percent bytes and
  returned a syntax coverage error with the doubled-percent payload. The
  formatter now reconstructs one percent byte. The valid Python fixture in
  `test_piped_printf_escaped_percent_matches_shell_output` asserts the exact
  source bytes reaching the Python scanner.
- Pipeline sides: before the fix,
  `echo '# hidden' | python3 | $dynamic` and
  `echo 'pass' | $interpreter` both returned no findings. The adapter now scans
  the first producer/consumer pair and reports a coverage error for a dynamic
  immediate consumer. The gate ignores the quoted `$$|$${key}` sed delimiter
  and still recognizes unspaced shell pipes. Regressions:
  `test_dynamic_later_pipeline_command_does_not_hide_interpreter_input`,
  `test_dynamic_pipeline_consumer_fails_closed`,
  `test_dynamic_pipeline_consumer_without_spaces_fails_closed`, and
  `test_quoted_pipe_delimiter_does_not_trigger_pipeline_gate`.

The focused D10-D12 regression selection passed 17 tests with
`BENCHBOX_SKIP_TEST_LOCK=1 uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py -k 'split_runner_interpreter_arguments or unknown_split_runner_options or dynamic_pipeline_consumer or dynamic_later_pipeline_command or piped_printf_escaped_percent or quoted_pipe_delimiter' -q -n0`.
The full policy unit file passed 739 tests with
`BENCHBOX_SKIP_TEST_LOCK=1 uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py -q -n0`.
`make comment-policy-check` passed: 5,776 source files, zero violations,
zero enforced failures, and all 19 native syntax tests passed.

The medium-test job now installs the locked TypeScript package in an isolated
temporary directory and exports its module path. A local npm 11.19.1 install
with the same manifest and lockfile passed, and the MDX scanner test passed
four cases using that isolated TypeScript path.

### Findings D13-D16

- D13, runner-wrapped consumers: positive cases in
  `test_piped_producer_payloads_reach_stdin_interpreters` cover
  `sudo python3`, `sudo -u nobody python3`, `nohup python3`,
  `nohup -- python3`, and `env` with `-u`, `--unset`, and `-C` options.
  Negative controls in `test_unknown_split_runner_options_fail_closed` cover
  unsupported `sudo`, `nohup`, and `env` options, including `env -S`.
- D14, multi-hop pipelines: the same positive test covers
  `echo '# hidden' | cat | python3` and a two-`cat` chain. The dynamic
  consumer case `test_dynamic_pipeline_consumer_fails_closed[cat | $interpreter]`
  fails closed. `test_piped_unsupported_intermediate_before_interpreter_fails_closed`
  covers both `sed ... | python3` and `sed ... | $dynamic`.
- D15, MDX inline code: `test_mdx_jsx_comments_ignore_inline_code` checks
  single-backtick, double-backtick, multiline and escaped-opener forms. It
  rejects JSX-shaped text inside code spans and preserves a real adjacent
  JSX comment.
- D16, TypeScript flow coverage: `test_reviewed_javascript_flows_still_occur`
  now fails if Node.js or TypeScript is unavailable. The `medium-test` job
  installs the locked parser before running that test. The separate
  `comment-policy` job's trusted `run_comment_policy.py` parser environment
  also installs the locked package and exports `COMMENT_POLICY_TYPESCRIPT`;
  each job retains the setup its consumer requires.

The focused regression selection passed 61 tests with
`uv run -- pytest -q tests/unit/scripts/test_comment_policy.py -k 'piped_ or dynamic_pipeline_consumer or mdx_jsx_comments or reviewed_javascript_flows_still_occur'`.

The full policy unit file passed 759 tests with
`uv run -- pytest -q tests/unit/scripts/test_comment_policy.py -n0`.
The missing-parser control
`env COMMENT_POLICY_TYPESCRIPT=/tmp/comment-policy-typescript-missing uv run -- pytest -q tests/unit/scripts/test_comment_policy.py -k reviewed_javascript_flows_still_occur -n0`
failed as expected with one assertion, proving the CI test cannot silently
skip the TypeScript flow check.

After the env-option fix, `make comment-policy-check` passed: 5,779 files, zero
violations, zero enforced failures, and all 19 native syntax tests passed.
Two timed runs measured 483.21 seconds wall / 319.96 user / 63.34 sys and
321.52 / 263.31 / 38.95. The latest run was below the historical 358-second
wall / 276-second user baseline; the first exceeded it. An earlier post-rebase
run before the env-option fix measured 273.46 / 230.01 / 33.32. Earlier paired
candidate runs ranged from 252.23 to 295.88 seconds wall. Run-to-run variance
is large; the measurements do not isolate scanner performance, and no explicit
gate-time budget is set.

### Findings D17-D19 and CI parity

- D17, `env`-wrapped pipeline consumers: `piped_consumer_words` unwraps the
  registered `env` value and flag options before identifying the interpreter.
  `test_piped_producer_payloads_reach_stdin_interpreters` covers `-u`,
  `--unset`, and `-C`; `test_unknown_split_runner_options_fail_closed` rejects
  unknown options and `-S`/`--split-string`.
- D18, unparseable piped consumers: the fallback now treats a non-heredoc pipe
  to a modeled interpreter, or a dynamic pipe command, as comment-capable and
  raises a coverage error when parsing cannot continue. The positive
  `echo x | python3 )` and negative `echo x | cat )` plus quoted-pipe controls
  are in `test_unparseable_shell_chunks_fail_closed_only_when_they_can_hold_a_comment`.
  `test_piped_heredoc_is_executable` confirms heredoc payloads remain with the
  dedicated shell payload adapter.
- D19, whitespace-padded MDX JSX comments: `MDX_JSX_COMMENT` accepts
  whitespace between `{` and `/*`. `test_mdx_jsx_comments_are_found` requires
  the spaced comment; `test_mdx_jsx_comments_ignore_inline_code` rejects the
  same shape inside a code span.
- The CI parity regression lacked a local equivalent for the medium-test
  locked TypeScript parser installation. `MERGE_GATE_LOCAL_EQUIVALENTS` maps
  that step to `test-medium`, and `docs/operations/ci-local-parity.md` records
  the local command.

The focused D17-D19 regression selection passed 47 tests:

```bash
uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py \
  -k 'piped_producer_payloads_reach_stdin_interpreters or unknown_split_runner_options_fail_closed or unparseable_shell_chunks_fail_closed_only_when_they_can_hold_a_comment or mdx_jsx_comments_are_found or mdx_jsx_comments_ignore_inline_code' \
  -q -n0
```

The full policy unit file passed 763 tests with
`uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py -q -n0`.
The two affected CI parity tests passed with
`uv run -- python -m pytest tests/system/test_ci_lint_parity.py::test_non_lint_merge_gate_guards_have_local_equivalent_or_documented_exemption tests/system/test_ci_lint_parity.py::test_merge_gate_local_equivalents_and_exemptions_are_documented -q -n0`.
Ruff check and format checks passed for all three changed Python files.

### Findings D20-D22

- D20, piped runner consumers: static SSH options are parsed before the remote
  command, and a one-string remote command is decomposed before stdin routing.
  `ssh -n` does not scan the producer as remote input. `watch` and `xargs`
  pipelines to stdin interpreters fail closed when routing is ambiguous.
  Regressions cover SSH option values, single-string remote stdin, disabled SSH
  stdin, and direct or single-string watch/xargs consumers in
  `test_ssh_pipeline_skips_option_values_before_remote_command`,
  `test_ssh_single_string_stdin_interpreter_is_scanned`,
  `test_ssh_pipeline_without_stdin_does_not_scan_remote_input`, and
  `test_runner_pipeline_to_stdin_interpreter_fails_closed`. The
  `test_dynamic_pipeline_consumer_fails_closed` rejects dynamic SSH hosts or
  commands, dynamic xargs options, and dynamic watch commands. The
  `test_piped_xargs_stdin_interpreter_fails_closed` case rejects an xargs
  stdin route with ambiguous input.
- D21, wrapped literal producers: `piped_producer_words` unwraps supported
  `sudo` and `env` producer forms before reconstructing `echo`/`printf` output.
  `test_piped_producer_payloads_reach_stdin_interpreters` covers both wrappers;
  `test_dynamic_wrapped_piped_producer_fails_closed` rejects dynamic forms.
- D22, unparseable piped interpreters: `chunk_can_hold_comment` checks for
  comment markers before the pipe when the consumer is unmodeled. The
  `echo '# hidden' | perl )` positive and `echo x | perl )` control are in
  `test_unparseable_shell_chunks_fail_closed_only_when_they_can_hold_a_comment`.

The focused D20-D22 regression selection passed 55 tests, with 727 deselected:

```bash
uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py -k 'piped_producer_payloads_reach_stdin_interpreters or dynamic_pipeline_consumer_fails_closed or ssh_pipeline_skips_option_values_before_remote_command or ssh_single_string_stdin_interpreter_is_scanned or ssh_pipeline_with_key_path_but_no_remote_command_fails_closed or ssh_pipeline_without_stdin_does_not_scan_remote_input or runner_pipeline_to_stdin_interpreter_fails_closed or piped_xargs_stdin_interpreter_fails_closed or dynamic_wrapped_piped_producer_fails_closed or unparseable_shell_chunks_fail_closed_only_when_they_can_hold_a_comment' -q -n0
```


The scanner unit file and full CI parity file passed 792 tests total (782 and
10).
Ruff check and format checks passed for the changed Python files.

`uv run ty check` exited 0 with 674 diagnostics.

`make comment-policy-check` passed: 5,779 source files, zero violations, zero
enforced failures, and all 19 native syntax tests passed.

The D20-D22 gate run completed in 287.27 seconds wall; user and system times
were not captured. It passed 5,779 files and 19 native syntax tests. An earlier
timed run measured 690.49 seconds wall, 375.00 user, and 61.54 sys, above the
historical 358-second wall / 276-second user baseline. Earlier runs after
env-option support ranged from 321.52 to 483.21 seconds wall and 263.31 to
319.96 user. These whole-gate timings use the immutable base checker in
`scripts/run_comment_policy.py`; they do not isolate candidate scanner cost or
supersede the paired scanner measurements recorded above.

### Findings D23-D24

- D23, nested piped runner wrappers: `piped_consumer_words` recursively
  resolves static wrapper chains until it reaches the effective consumer.
  `test_piped_producer_payloads_reach_stdin_interpreters` covers both
  `sudo env python3` and `env FOO=1 sudo python3` forms. The latter missed the
  stdin comment before the fix; the former already found it.
- D24, Bash option operands: `piped_bash_operands` skips the argument to
  `-O` and `+O` before deciding whether Bash has a script-file operand.
  `test_piped_bash_shopt_option_is_not_treated_as_script_operand` verifies
  both forms.

The focused D23-D24 regression run passed 32 tests, with 754 deselected.
Before the fix, it reproduced three failures: the nested `env`/`sudo` chain and
both Bash option forms.

```bash
uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py -k 'piped_producer_payloads_reach_stdin_interpreters or piped_bash_shopt_option_is_not_treated_as_script_operand' -q -n0
```

The combined scanner unit and CI parity run passed 796 tests (786 and 10):

```bash
uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py tests/system/test_ci_lint_parity.py -q -n0
```

Ruff check and format checks passed for the changed Python files; `uv run -- python -m py_compile scripts/comment_payloads.py` passed. Full-project type checking with `uv run ty check` exited 0 with 674 diagnostics.

The full `make comment-policy-check` run passed: 5,779 source files, zero
violations, zero enforced failures, and all 19 native syntax tests passed.
Its runtime overlapped with the commit hook's policy run, so no timing
comparison is recorded for this replay.

### Findings D25-D26

D25, piped SQL-client stdin: `piped_consumer_language` routes `psql`,
`sqlite3` and `duckdb` to the SQL scanner when their selected input mode reads
stdin. `test_piped_sql_client_stdin_reports_comments` covers five stdin forms:
psql's default input and `--file=-`, SQLite's database and `-cmd` forms, and
DuckDB's database form. Each reports the SQL comment. The companion
`test_piped_sql_clients_with_other_input_do_not_scan_pipe` rejects six
controls: psql file input, SQLite `-no-stdin`, DuckDB positional SQL, and a
help/version mode for each client.

Producer-to-consumer trace: the shell producer writes the SQL bytes;
`piped_stdin_entries` checks the effective SQL-client input mode and routes
stdin through `scan_source_payload` as SQL; the SQL adapter returns the comment
finding with its source location.

D26, MDX type-like exports: `MDX_EXPORT_SHAPE` retains `type`, `interface`,
`enum`, `namespace`, `declare` and `abstract` export forms.
`test_mdx_type_like_exports_reach_typescript_scanner` exercises all six forms
and requires each inline comment finding. Nine prose lookalikes, including
keyword-prefix forms, remain clean in
`test_mdx_prose_import_lookalikes_are_not_code`.

Producer-to-consumer trace: `mdx_js_sources` preserves each complete ESM
declaration and routes it through the TypeScript scanner; the returned finding
maps back to the MDX source line. The regex word boundary rejects keyword-prefix
prose instead of treating it as code.

The focused regression selection passed 26 tests (5 SQL stdin cases, 6 SQL
input-mode controls, 6 MDX declaration forms and 9 prose controls):

```bash
uv run -- python -m pytest tests/unit/scripts/test_comment_policy.py -k 'piped_sql_client_stdin_reports_comments or piped_sql_clients_with_other_input_do_not_scan_pipe or mdx_type_like_exports_reach_typescript_scanner or mdx_prose_import_lookalikes_are_not_code' -q -n0
```

The combined scanner unit and CI parity run passed 819 tests. Ruff check and
format passed for both changed Python files. Full-project `uv run ty check`
reported 674 diagnostics with exit status 0. `make comment-policy-check`
passed 5,779 source files with zero violations, zero enforced failures and all
19 native syntax tests passing.

## PR #2829 pinned notice drift

`quality/comment-cleanup-scope.json` records 19 whole-file notice pins.
`LICENSE` and `COPYRIGHT.md` are the two non-external pins in scope; the other
17 EULA, NOTICE and PATCHES files are already checked by the base-trusted
comment-policy gate. `PINNED_NOTICE_DRIFT_PATHS` limits SCOPE008 to those two
paths and avoids duplicating external-notice enforcement.

`pinned_notice_drift_findings` compares each applicable pin with the file bytes
at the immutable base. It rejects a changed or deleted notice without a
matching pin update and rejects removal of the corresponding policy entry.
Required CI checks whether `LICENSE`, `COPYRIGHT.md` or
`quality/comment-cleanup-scope.json` changed. It skips the drift step when none
changed; otherwise it runs only `scripts/check_comment_cleanup_scope.py`
extracted from `BASE_REF`. A missing trusted checker or unsupported
`--check-drift` option fails closed. The step never executes the PR's candidate
checker, so this PR can land without executing its new code in the gate.

- Both non-external paths reject changes without a pin update in
  `test_pinned_notice_drift_rejects_a_modification_without_a_pin_update`.
- Both paths accept a matching pin update in
  `test_pinned_notice_drift_accepts_a_modification_with_a_pin_update`.
- Deletion and policy-entry removal are rejected; external notice changes are
  left to the existing base-trusted comment-policy gate.
- `test_check_drift_main_reports_zero_for_a_clean_tree_and_one_for_drift`
  verifies CLI success and failure.
- `test_pinned_notice_gate_fails_closed_without_running_candidate_checker`
  executes the workflow step with a missing or unsupported base checker; both
  cases fail without executing the candidate checker.

An isolated smoke also confirmed the no-notice-change path skips successfully
with an older base checker without executing the candidate helper.

The focused drift selection passed 9 tests. The combined scope, CI parity,
Make timing and hook-ledger selection passed 137 tests:

```bash
uv run -- python -m pytest tests/unit/scripts/test_comment_cleanup_scope.py \
  tests/system/test_ci_lint_parity.py \
  tests/unit/scripts/test_make_timing.py::test_timed_targets_are_prerequisite_free_single_command_recipes \
  tests/unit/test_ledger_coverage.py::test_ledger_lists_every_pre_commit_hook -q -n0
```

The direct drift check reported zero findings:

```bash
uv run -- python scripts/check_comment_cleanup_scope.py --check-drift --base "$(git merge-base origin/develop HEAD)"
```

Ruff check, Ruff format check and `py_compile` passed for the changed Python
files. `uv run -- ty check` completed with 674 diagnostics.
`make comment-policy-check` failed before its drift command: the trusted
transition scan reported 10 enforced errors with this diagnostic:
`CP coverage-error: shell command source requires an executable-payload adapter`.
They occur across seven workflow and script files that this PR does not change.
The drift check passed independently; the full policy gate remains blocked by
those coverage errors.
The final CI parity test file passed a scoped report-only policy scan with
zero violations.

The checker, tests and workflow are registered soundness paths and require
independent review.
