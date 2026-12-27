set -uo pipefail
engine="$1"
export SCALE="$2"
export PYTHONPATH=scripts/tpcdi

cells="$(uv run --no-sync python scripts/tpcdi/compare_cross_engine.py --cells "$engine")"
status_all=0

run() {
  local platform="$1" compose="$2" platform_options="$3" mode="$4" out="$5"
  local option=()
  if [ "$platform_options" != - ]; then
    IFS=, read -r -a pairs <<< "$platform_options"
    for pair in "${pairs[@]}"; do option+=(--platform-option "$pair"); done
  fi
  if [ "$mode" != - ]; then option+=(--mode "$mode"); fi
  mkdir -p "$out"
  BENCHBOX_RESULTS_DIR="$out/results" BENCHBOX_TPCDI_WAREHOUSE_EXPORT="$out/export" \
    uv run --no-sync python exp/run.py run --platform "$platform" --benchmark tpcdi --scale "$SCALE" \
    --phases generate,load,power "${option[@]}" --verbose --non-interactive --timeout 9000 < /dev/null > "$out/run.log" 2>&1
  local status=$?
  grep STEPLINE "$out/run.log" | tr ',' '\n' | grep -i market | sed "s/^/STEPS $(basename "$(dirname "$out")") $platform /"
  grep -E 'TDI_(HISTORICAL|INCREMENTAL)' "$out/run.log" | tail -6
  if [ "$status" != 0 ]; then tail -60 "$out/run.log"; fi
  return "$status"
}

while read -r platform compose platform_options mode _; do
  [ "$platform" = duckdb ] || continue
  run "$platform" "$compose" "$platform_options" "$mode" "$EVIDENCE/reference/duckdb" || exit 1
done <<< "$cells"

for label in B1 A1 B2 A2; do
  variant="${label:0:1}"
  git checkout -q -- benchbox/core/tpcdi/etl benchbox/sql_compat benchbox/core/results
  if [ "$variant" = B ]; then
    uv run --no-sync python exp/use_rule.py "$engine" || exit 1
  fi
  uv run --no-sync python scripts/generate_corpus_rule_data.py --accept > /dev/null || exit 1
  while read -r platform compose platform_options mode _; do
    [ "$platform" = "$engine" ] || continue
    if [ "$compose" != - ]; then
      COMPOSE_FILE="$compose" docker compose down -v < /dev/null > /dev/null 2>&1
      COMPOSE_FILE="$compose" docker compose up -d --wait --wait-timeout 600 < /dev/null || exit 1
    fi
    out="$EVIDENCE/$label/$platform"
    if run "$platform" "$compose" "$platform_options" "$mode" "$out"; then
      uv run --no-sync python exp/check.py "$out" || status_all=1
      uv run --no-sync python scripts/tpcdi/compare_cross_engine.py "$EVIDENCE/reference/duckdb/export" "$out/export" | tail -5 || status_all=1
    else
      echo "RUN FAILED $label"
      status_all=1
    fi
    rm -rf "$out/export"
  done <<< "$cells"
done
exit "$status_all"
