set -uo pipefail
engine=postgresql
label="$1"
variant="${label:0:1}"
out="$EVIDENCE/$label"
compose=docker/postgresql/docker-compose.yml
mkdir -p "$out"

git checkout -q -- benchbox/core/tpcdi/etl benchbox/sql_compat benchbox/core/results
uv run --no-sync python exp/use_rule.py "$engine" "$variant" || exit 1
uv run --no-sync python scripts/generate_corpus_rule_data.py --accept > /dev/null || exit 1
COMPOSE_FILE="$compose" docker compose down -v < /dev/null > /dev/null 2>&1
COMPOSE_FILE="$compose" docker compose up -d --wait --wait-timeout 600 < /dev/null || exit 1

BENCHBOX_RESULTS_DIR="$out/results" uv run --no-sync python exp/run.py run --platform "$engine" --benchmark tpcdi \
  --scale 3 --phases generate,load,power --platform-option username=benchbox --platform-option password=benchbox \
  --verbose --non-interactive --timeout 9000 < /dev/null > "$out/run.log" 2>&1
status=$?

{
  grep '^STEPLINE' "$out/run.log" | sed -E "s/.*TPC-DI ([a-z_0-9]+) slowest.*fact_market_history \([A-Za-z]+\) ([0-9.]+s).*/STEPS $label \1 market_history \2/"
  uv run --no-sync python exp/phases.py "$label" "$out/results"
  if [ "$status" != 0 ]; then
    echo "RUN FAILED $label exit $status"
    tail -40 "$out/run.log"
  fi
} 2>&1 | tee "$out/summary.log"
exit "$status"
