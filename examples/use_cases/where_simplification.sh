#!/usr/bin/env bash
set -euo pipefail

root=${BENCHBOX_RESULTS_DIR:-benchmark_runs/results}
mkdir -p "$root"
results=$(mktemp -d "$root/where-pairs.XXXXXXXX")
printf 'Results: %s\n' "$results"

compare() {
  local platform=$1 benchmark=$2 queries=$3
  shift 3
  export BENCHBOX_RESULTS_DIR="$results/$benchmark-$platform"
  mkdir -p "$BENCHBOX_RESULTS_DIR"
  benchbox run --platform "$platform" --benchmark "$benchmark" \
    --scale 0.01 --seed 42 --iterations 2 --non-interactive \
    --queries "$queries" --benchmark-option paired=true "$@"

  jq -es --arg benchmark "$benchmark" --arg platform "$platform" '
    [.[] | .execution.paired_diagnostics? | select(. != null)] as $reports |
    if ($reports | length) != 1 then error("Expected one paired report") else $reports[0] end |
    (if $benchmark == "tpchavoc" then
       ["havoc_q6_dashboard_bounds", "havoc_q19_repeated_join"]
     else
       ["optimizer_simplify_redundant_lower", "optimizer_simplify_impossible_range"]
     end) as $expected |
    (if $platform == "duckdb" and $benchmark == "read_primitives" then [2,4,8,16,32] else [] end) as $widths |
    if ([.cases[] | select(.width == null) | .query_id] | sort) != ($expected | sort)
       or ([.cases[] | select(.width != null) | [.width, .query_id]] | sort)
          != ($widths | map([., "optimizer_complexity_redundant_bounds_w\(.)"]))
       or any(.cases[]; .correctness != "match")
    then error("Unexpected or unmatched cases: \([.cases[] | {query_id, width, correctness}])")
    elif ($widths | length) > 0 and any(.cases[];
      .residual_comparison.status != "compared" or
      any(.reference.plan, .challenge.plan; .static_status != "complete" or .analyzed_status != "complete"))
    then error("Missing DuckDB plan evidence")
    elif $benchmark == "tpchavoc" and
      (.parameters["6"].quantity_limit == null or .parameters["19"].brand1 == null)
    then error("Missing TPC-Havoc inputs")
    else {engine, settings, parameters, cases: [.cases[] |
      {query_id, width, correctness, warm_values, submission, median_ratio, plan_comparison,
       residual_comparison, filters: .challenge.plan.residual_predicates,
       work: {reference: .reference.plan.work, challenge: .challenge.plan.work}}]}
    end' "$BENCHBOX_RESULTS_DIR"/*.json
}

filters=optimizer_simplify_redundant_lower,optimizer_simplify_impossible_range
compare duckdb read_primitives "$filters" --capture-plans --analyze-plans --benchmark-option pair_widths=2,4,8,16,32
compare sqlite read_primitives "$filters"
compare polars-df read_primitives "$filters"
compare duckdb tpchavoc 6_v1,19_v1
