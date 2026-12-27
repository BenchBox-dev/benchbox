set -uo pipefail
engine="$1"
export SCALE="$2"
label="$3"
export PYTHONPATH=scripts/tpcdi

root="$EVIDENCE/sf$SCALE"
platform="$engine"
variant="${label:0:1}"
if [ "$label" = reference ]; then platform=duckdb; variant=A; fi
read -r _ compose platform_options mode _ <<< "$(uv run --no-sync python scripts/tpcdi/compare_cross_engine.py --cells "$engine" | grep "^$platform ")"
out="$root/$label/$platform"
mkdir -p "$out"

git checkout -q -- benchbox/core/tpcdi/etl benchbox/sql_compat benchbox/core/results
uv run --no-sync python exp/use_rule.py "$engine" "$variant" || exit 1
uv run --no-sync python scripts/generate_corpus_rule_data.py --accept > /dev/null || exit 1

option=()
if [ "$platform_options" != - ]; then
  IFS=, read -r -a pairs <<< "$platform_options"
  for pair in "${pairs[@]}"; do option+=(--platform-option "$pair"); done
fi
if [ "$mode" != - ]; then option+=(--mode "$mode"); fi
if [ "$compose" != - ]; then
  COMPOSE_FILE="$compose" docker compose down -v < /dev/null > /dev/null 2>&1
  COMPOSE_FILE="$compose" docker compose up -d --wait --wait-timeout 600 < /dev/null || exit 1
fi

BENCHBOX_RESULTS_DIR="$out/results" BENCHBOX_TPCDI_WAREHOUSE_EXPORT="$out/export" \
  uv run --no-sync python exp/run.py run --platform "$platform" --benchmark tpcdi --scale "$SCALE" \
  --phases generate,load,power "${option[@]}" --verbose --non-interactive --timeout 9000 < /dev/null > "$out/run.log" 2>&1
status=$?

{
  grep '^STEPLINE' "$out/run.log" | sed -E "s/.*TPC-DI ([a-z_0-9]+) slowest.*fact_market_history \([A-Za-z]+\) ([0-9.]+s).*/STEPS sf$SCALE $label \1 market_history \2/"
  grep -E '^TDI_(HISTORICAL|INCREMENTAL)' "$out/run.log" | sed "s/^/$label /"
  if [ "$status" != 0 ]; then
    echo "RUN FAILED sf$SCALE $label"
    tail -40 "$out/run.log"
  else
    uv run --no-sync python exp/check.py "$out" || status=1
    if [ "$label" != reference ]; then
      uv run --no-sync python scripts/tpcdi/compare_cross_engine.py "$root/reference/duckdb/export" "$out/export" > "$out/compare.log" 2>&1
      compared=$?
      tail -3 "$out/compare.log"
      echo "COMPARE sf$SCALE $label exit $compared"
      if [ "$compared" != 0 ]; then status=1; fi
    fi
  fi
} 2>&1 | tee "$out/summary.log"
grep -qE '^(RUN FAILED|COMPARE .* exit [1-9])' "$out/summary.log" && status=1
grep -qE '^AUDIT .* 258 / 258' "$out/summary.log" || status=1
if [ "$label" != reference ]; then rm -rf "$out/export"; fi
exit "$status"
