# Decision: TPC-DS approved query variants are not used

Date: 2026-12-09
Status: Decided. No variant mechanism is built.
Related: `_sources/tpc-ds/query_variants/`, `benchbox/core/tpcds/streams.py`,
`benchbox/core/tpcds/query_templates.py`, `benchbox/core/tpcds/native_dsqgen.py`,
`benchbox/core/tpcds/c_tools.py`, `benchbox/core/tpcds/power_test.py`,
`benchbox/core/expected_results/stream_checks.py`, `benchbox/utils/dialect_utils.py`,
`tests/uat/compatibility.py`.

## Question

The TPC-DS kit ships approved query variants. They can work around engine gaps, most often a missing or
wrong `ROLLUP`. Should BenchBox run an approved variant on some platforms instead of skipping a query,
skipping a check or rewriting the SQL?

## Answer

No. BenchBox runs the functional query definitions only. Engine gaps are fixed through translation
(`translate_sql_query`) and named fork rewrites (`apply_rewrite`). Revisit this only if a measured case
appears where a variant fixes something that no rewrite can, and the case is worth the cost described under
"What a variant mechanism would cost".

## What the specification allows

Checked against `_sources/tpc-ds/specification/specification_4.0.0.pdf`:

- Clause 4.1.3.2: the executable text for each query "must be taken from either the functional query
  definition or an approved query variant". The choice is made per query.
- Clause 4.2.2(d) lists approved variants as a permissible deviation. Appendix C lists 14:
  5, 10, 14, 18, 22, 27, 35, 36, 51, 67, 70, 77, 80 and 86. They match the kit's `query_variants/`
  directory, whose README calls them "all of the query variants approved for TPC-DS".
- Clause 4.2.6.2 requires approval only for new variants. The "not for performance gain" property in
  clause 4.2.7.2(a) is a test for approving a new variant, not a limit on using an approved one.
- Clauses 4.1.3.4 and 10.3.4.4 require all templates and the executable query text to be disclosed.
  Unlike minor modifications (clause 4.2.3.3), using an approved variant needs no justification.
- Clause 7.3.2: qualification must use the same templates as the Power and Throughput tests.

So the specification would allow a variant. The reasons for not using one are BenchBox's own.

## Findings

1. **No earlier decision ruled variants out.** The generators can already load them: `c_tools.py` and
   `native_dsqgen.py` resolve `query_variants/query{N}a.tpl`, and the query corpus captures the variants.
   No run path selects one: streams read the base `templates.lst`, and `_get_query_variants` in
   `streams.py` returns `a`/`b` only for the multi-part queries 14, 23, 24 and 39. The rule that
   actually applies is the repository's: query text reaches a platform only through `translate_sql_query`,
   with gaps fixed as named fork rewrites. A per-platform template switch would be a second way of
   shaping query text.

2. **The ROLLUP problem that prompted the question exists only at SF 0.01.** ClickHouse, Spark and
   StarRocks omit the grand-total row of `ROLLUP` over empty input. Query 18 meets empty input only at
   SF 0.01. Its reference row count in `tpcds_row_counts_sf0.01.json` is 1 in 5 of 13 streams. At SF 0.1,
   1 and 10 it is 100 in every stream. No other ROLLUP query has a reference count of 1 at any scale.
   Official scales start at SF 1, so official runs never meet the problem.

3. **A blanket switch to variants would be wrong.**
   - 22a is not the same query. Its `results` CTE groups by four columns but selects the bare
     `inv_quantity_on_hand`, adds a `warehouse` join and averages per-group values instead of rows.
   - 36a uses `list` where 36 uses `ulist`, and `UNION` instead of `UNION ALL`. Because the
     random-number state carries from one template to the next, swapping 36a into a stream changes the
     parameters of many later queries, which invalidates the row-count references for the whole run.
   - 18a is equivalent to 18: same `define` lines, so the same parameters for single queries and
     streams, and the same `ORDER BY`. Any adoption would have to be a vetted list per query.

4. **Variant names collide with multi-part part names.** `_parse_query_id` in `query_templates.py`
   reads `"14a"` as part `a` of multi-part query 14. The approved `query14a.tpl` therefore cannot be
   reached by id, and `validate_query_id` reports true for `14a` only because that variant file exists.

5. **Recording a variant run breaks validation or hides it.** A query recorded as `18a` fails the row-count
   lookup in `stream_checks.py`, because the references and `tpcds_known_query_ids()` have no such key.
   A query recorded as `18` passes validation, but TPC-DS bundles have no field saying which template ran,
   so rankings would silently compare a variant with other engines' base query.

## What a variant mechanism would cost

At least these changes, for a single query:

- template choice in `runner.get_query`, `NativeDSQGen` and `c_tools`, passed explicitly and never
  through the overloaded `variant` string;
- the `dsqgen -STREAMS` path, including the cache key of `official_query_streams`;
- stream labelling that maps the variant template back to its base query id;
- qualification rendering with the same templates (clause 7.3.2);
- a per-query template field in the result bundle, and a comparability marker in Explorer and rankings;
- tests for parameter parity in single-query and stream modes.

## Cases checked on 2026-12-09

| Case | Would a variant help? |
|---|---|
| Query 18 row-count check on StarRocks (empty `ROLLUP` at SF 0.01) | It would give the right answer, but the fork rewrite `rollup_empty_input_row` does too, within the repository rule. ClickHouse uses its `grouping_sets` strategy and Spark its `join` strategy. StarRocks keeps a narrow validation skip until a measurement at SF 1 shows the `join` strategy within 20%, or StarRocks/starrocks#86448 is fixed. |
| Per-platform TPC-DS query skips | None exist. TPC-DS has no `get_platform_skip_queries`. The skip lists in `sql_compat/rules/execution_filter/` cover other benchmarks, which have no approved variants. |
| SQLite TPC-DS cells, pruned at every scale (`tests/uat/compatibility.py`) | Only partly. SQLite has no `ROLLUP`, which affects 11 queries, and the variants would fix those. Queries 13 and 48 also exceed 300 s at SF 0.01 and have no variants, so the cells would stay pruned. The fork's `expand_grouping_sets` rewrite covers the ROLLUP part without variants. |
| Presto TPC-DS SF 0.01, pruned (query 14 part a needs 102 plan stages; Presto allows 100) | Unmeasured. Variant 14a replaces `ROLLUP` with a `UNION ALL` of four aggregations, which probably adds stages. An `EXPLAIN` of 14a on the pinned Presto stack would settle it. |
| QuestDB (no `ROLLUP`) | Not needed. `benchbox/platforms/questdb_rewrites/grouping_sets.py` already expands grouping sets. |

Variants 10a, 35a and 51a match no current skip or prune.

## Related defect

`power_test.py` builds its pre-generation sequence with `validate_query_id`, which looks only in
`query_variants/`. It returns false for real multi-part parts such as `23a`, so the preflight generates
`(23, None)` instead of the parts that execution later runs. Tracked as
`tpcds-power-preflight-multipart-parts-not-generated-20261209`.
