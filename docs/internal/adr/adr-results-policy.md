# ADR: Results policy for published benchmark results

## Status

Accepted by the project owner on 2027-01-01. The owner approved the rules below
as written. A change to a rule needs the owner's approval, and a pull request
that changes one is merged by hand, never by auto-merge
([publication authorities](adr-independent-publication-authorities.md)).
`make pr-arm` merges a change to this file directly once every check has
finished, and the other landing commands refuse it. As a backstop, the required
`hold` check fails once auto-merge is on for it. Turning auto-merge on by hand
in the seconds before the last required check passes can still merge it.

This record wins over older text about the same choice in an ADR, a runbook, a
decision record or a tracker item. Correct that text when you find it.

## Context

BenchBox kept asking the owner whether published results should be split into a
new group, labelled, published, unranked, removed or rerun. There were 75 such
decisions between 2026-10-24 and 2027-01-01. Similar questions got different
mechanisms: a new ranking group, a defect id, a deletion, a rule in code that
named a platform, or a changelog note. Several texts also told agents to ask,
even where an ADR already gave the answer.

The [corpus rule ADR](adr-corpus-derived-outcome-rule.md) decides whether one
result is accepted and which score it gets. It does not say what happens to
older results when BenchBox changes. This record does.

## Decision

Apply the rules in order. A rule below is the answer: cite it in the pull
request and do not ask. The policy covers published results in the public
rankings. Local reports and `benchbox compare` keep their own checks. Changes
made before this policy are not reopened: groups that exist today stay, and
results that are unranked today stay unranked.

1. **Who decides.** Ask the owner only about spending, legal or vendor terms,
   deleting a result, adding a benchmark or standard scale, or changing this
   policy. If no rule fits, or someone objects without showing wrong data, keep
   the results ranked together, publish, and say so in the pull request.
2. **Never ranked.** Check this first. Keep and show the result with a
   one-sentence reason, but do not rank it, if any of these is true:
   - it gave wrong answers, or its input data broke the benchmark's own data
     rules;
   - it skipped work, or broke an isolation guarantee, that the benchmark
     requires;
   - validation failed, was incomplete or did not run (a missing row-count
     reference is only a label);
   - its completed queries differ from the set that more than half of the
     otherwise eligible results in its group completed; if there is no such set,
     none rank;
   - it used a non-standard scale or a gateway, or it carries the name of an
     engine or extension that did none of the work.
3. **Ranked together.** Results rank together when these match: benchmark,
   scale, test type (power, throughput or combined) and stream count, standard
   or official sequence, native or external tables, and benchmark definition.
   Nothing else splits a ranking.
4. **Benchmark definition.** The definition changes only when BenchBox changes
   what the benchmark asks, loads or accepts as correct: the set of queries,
   their meaning or parameter values, the input values, the order of timed
   phases or when a throughput test starts or ends, or money from float to
   exact, including calculated prices. Results that meet an earlier definition
   rank in their own group, named by the difference, such as "float money".
   Nothing else changes the definition: not files, layout, hashes, checksums,
   loaders, drivers, settings, per-query timers, or SQL rewritten to give the
   same answer.
5. **Replaced runs.** When a BenchBox change leaves the definition alone but
   moves a row's score by more than 10%, that row's earlier runs stop ranking
   once its new run is published in the same ranking. This needs proof: at least
   two runs each way, at that scale, on one quiet machine, with no overlap
   between old and new scores. Without proof, old and new runs stay together.
   Generated data and file layout never replace runs. Never buy cloud runs for
   proof. A pull request that changes an engine's speed gives the proof or says
   "not measured".
6. **Which group opens.** A group is ranked when it has at least two platforms,
   meaning two platform IDs in the registry. The page opens on the newest
   definition that has at least two platforms and at least half as many as the
   largest group; otherwise it opens on the largest. Other groups stay one click
   away.
7. **Rows and scores.** One row per platform, engine setting, deployment, tuning
   mode, and container or not. The score is the per-query median of all ranked
   runs on the newest released engine version. Run date, machine, file format,
   BenchBox version and timing method are shown on the row. They never create a
   row or split a ranking.
8. **Publishing.** Runs on our own machines start only when memory pressure is
   normal and load is below the CPU count; a run that started above that load,
   or did not record it, is not published. Publish every other completed run that
   passes validation, CI and the engine's qualification checks and holds, however
   slow it is or how few platforms there are. Never edit result files. Correct a
   wrong or missing fact when reading it and mark it "inferred", or show "not
   recorded". Remove companion files, such as query plans, that prove wrong, and
   keep the result. Local reruns need no approval, and no change waits for one.

### Applying the rules

- **Standard scale** means a scale the registry lists for the benchmark. TPC-H
  and TPC-DS results below scale factor 1 keep their own subscale ranking, and
  the public submission path still refuses them.
- **Quiet host.** Start the run with
  `BENCHBOX_HEAVY_MAX_LOAD_RATIO=1 make heavy-run CMD='...' HEAVY_ADMIT_WAIT=60`,
  which waits until memory pressure is normal and the load is low enough.
  Generate the data first, and let the load settle between runs. Staging and the
  `results-data` check refuse a new result of ours when its file records a
  1-minute or 5-minute load average above the CPU count at its start, or records
  no load at all. The limit catches an overloaded machine; passing it does not
  prove that nothing else was running. The file does not record memory pressure,
  so only the admission check covers that. Three kinds of result are not checked:
  runs on hosted runners, results from the community or a vendor, and runs on a
  managed cloud engine, where the file describes the client and not the engine.
- **Wrong companion files** are deleted under the standing release in the
  [results runbook](../results-phase-2-runbook.md).
- **Unranked results** carry their reason in the result's manifest. A rule in
  code never names a platform, an engine version or a run.

### Examples

| Change | Outcome |
|---|---|
| New Parquet row groups or another writer | Ranked together |
| A new generator that writes identical rows | Ranked together |
| A query gains a `LIMIT`, or its parameter values change | Earlier definition, own group |
| A generator wrote the wrong number of rows | Never ranked |
| The timed work skipped columns or sorts that the query asks for | Never ranked |
| A loader rewrite is proven 40% faster at scale factor 3 | That row's earlier runs at scale factor 3 are replaced |
| A loader rewrite looks faster in one run each way | Ranked together |
| A valid run is much slower than the last one | Published, and counts in the median |
| A reviewer wants a split because the driver changed | Ranked together |

## Earlier decisions this record changes

| Date or record | Earlier decision | Now |
|---|---|---|
| 2026-11-22, [corpus rule ADR](adr-corpus-derived-outcome-rule.md) | The minimum counts engine settings and container runs, and publishing needs three | Ranking needs two platforms; publishing has no minimum |
| Client-link locality ADR item 6, methodology page, 0.5.1 changelog | Runs are ranked within one timing method | The timing method is shown and does not split a ranking |
| Methodology page, public contracts | SQL and DataFrame timings are not compared | Each has its own row and may share a ranking |
| 2026-11-21, [TPC-DI record](../../../_project/decisions/tpcdi-databricks-base-provenance-2026-11-21.md) | The owner approves each TPC-DI result | No separate approval |
| 2026-11-24, [datagen ADR](adr-benchbox-datagen.md) | A new published baseline is the owner's decision | File layout never splits or replaces results |
| 2026-11-20, 2026-11-22, 2026-12-09 | Superseded results are deleted | They are kept, unranked or in an earlier group |
| 2026-12-20 | A wrong plan file withdraws its result | Only the plan file is removed |
| 2026-12-28 | Count-based PySpark timings rank apart | They are never ranked, because they skipped required work |
| 2027-01-01 | Results with a wrong recorded memory limit are rerun | The fact is corrected when read; a rerun is optional |
| 2027-01-01 | Faster text reading needs no separation, because results name their version | Rule 5 applies if the change is proven |

These stay as decided: the StarRocks TPC-DI publication hold, float-money
results kept in their own group, hardware as a filter, a row for each tuning
mode, and the median of all ranked runs.

## Prior art

- **Extends** the [corpus rule ADR](adr-corpus-derived-outcome-rule.md) and the
  [methodology ADR](adr-benchmark-methodology-provisional-policy.md).
- [TPC Policies](https://www.tpc.org/TPC_Documents_Current_Versions/pdf/Policies_v6.20.0.pdf)
  section 5.4 treats results on different versions of a benchmark as comparable
  unless a revision is ruled not comparable. Rules 1 and 4 take the same default.
- [MLPerf](https://github.com/mlcommons/policies/blob/master/MLPerf_Results_Messaging_Guidelines.adoc)
  lets compatible versions be compared, and asks that differences be shown.
  Rule 7 shows them.
- [asv](https://asv.readthedocs.io/en/stable/writing_benchmarks.html) discards
  old results whenever benchmark code changes. BenchBox does not, because cloud
  results cannot be measured again cheaply.

## Consequences

- Agents settle result questions in the pull request. Reviewers check that the
  change follows the rules and do not reopen comparability.
- A misleading rank can stand until someone shows wrong data or proves a speed
  change. Rankings are recomputed from stored results, so the fix is a change to
  the rule or a manifest, not to a result.
- The policy does not fix thin evidence: most ranked rows rest on one run, and
  some rankings compare machines with different CPU counts.
