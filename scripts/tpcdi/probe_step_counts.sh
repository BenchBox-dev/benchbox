#!/usr/bin/env bash
set -euo pipefail

cells="$(uv run --no-sync python scripts/tpcdi/compare_cross_engine.py --cells pyspark)"
echo "$cells"

clear_databases() {
  local private target
  private="$(realpath -m -- "${GITHUB_WORKSPACE:?}")/evidence/run/databases"
  target="$(realpath -m -- "${BENCHBOX_OUTPUT_DIR:?}/databases")"
  if [ "$target" != "$private" ]; then
    echo "refusing to remove $target: only $private is this job's own database directory" >&2
    return 1
  fi
  rm -rf -- "$target"
}

run() {
  local label="$1" wanted="$2"
  while read -r platform compose platform_options mode _; do
    case "$wanted" in *"$platform"*) ;; *) continue ;; esac
    option=()
    if [ "$platform_options" != - ]; then
      IFS=, read -r -a pairs <<< "$platform_options"
      for pair in "${pairs[@]}"; do option+=(--platform-option "$pair"); done
    fi
    if [ "$mode" != - ]; then option+=(--mode "$mode"); fi
    out="$EVIDENCE/$label/$platform"
    mkdir -p "$out"
    clear_databases
    echo "RUN $label $platform $(date -u +%T)"
    PROBE_OUT="$out/probe.json" BENCHBOX_RESULTS_DIR="$out/results" BENCHBOX_TPCDI_WAREHOUSE_EXPORT="$out/export" \
      /usr/bin/time -v -o "$out/time.txt" uv run --no-sync python scripts/tpcdi/probe_step_counts.py run --platform "$platform" --benchmark tpcdi \
      --scale "${SCALE:-3}" --phases generate,load,power "${option[@]}" --non-interactive --timeout 9000 < /dev/null \
      > "$out/run.log" 2>&1 || { tail -40 "$out/run.log"; return 1; }
    uv run --no-sync python scripts/tpcdi/probe_step_counts.py report "$out"
    echo "MEMORY $label $platform $(grep -E 'Maximum resident set size' "$out/time.txt" | tr -d '\t')"
  done <<< "$cells"
}

source_tree() {
  git checkout -q "$1" -- benchbox/core/tpcdi
  git diff --stat HEAD -- benchbox/core/tpcdi | tail -1
  uv run --no-sync python scripts/generate_corpus_rule_data.py --accept
}

head="$(git rev-parse HEAD)"
source_tree "$head"
run B1 "duckdb pyspark"
uv run --no-sync python scripts/tpcdi/check_sf3_evidence.py "$EVIDENCE/B1" "${SCALE:-3}" pyspark
uv run --no-sync python scripts/tpcdi/compare_cross_engine.py "$EVIDENCE/B1/duckdb/export" "$EVIDENCE/B1/pyspark/export"
echo "COMPARISON B1 passed"
source_tree "$BASE"
run A1 pyspark
run A2 pyspark
source_tree "$head"
run B2 pyspark
exit_status=0
uv run --no-sync python scripts/tpcdi/probe_step_counts.py compare \
  "$EVIDENCE/A1/pyspark" "$EVIDENCE/B1/pyspark" "$EVIDENCE/A2/pyspark" "$EVIDENCE/B2/pyspark" || exit_status=1
echo "PROBE exit $exit_status"
exit "$exit_status"
