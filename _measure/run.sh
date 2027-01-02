set -euo pipefail
label=$1
tree=$2
out="$EVIDENCE/$label"
mkdir -p "$out"
cd "$tree"
git rev-parse HEAD > "$out/commit.txt"
rm -rf "$BENCHBOX_OUTPUT_DIR"
cells="$(uv run --no-sync python scripts/tpcdi/compare_cross_engine.py --cells "$ENGINE")"
ran=0
while read -r platform compose platform_options mode _; do
  [ "$platform" = "$ENGINE" ] || continue
  option=()
  if [ "$platform_options" != - ]; then
    IFS=, read -r -a pairs <<< "$platform_options"
    for pair in "${pairs[@]}"; do option+=(--platform-option "$pair"); done
  fi
  if [ "$mode" != - ]; then option+=(--mode "$mode"); fi
  if [ "$compose" != - ]; then
    COMPOSE_FILE="$compose" docker compose down -v < /dev/null
    COMPOSE_FILE="$compose" docker compose up -d --wait --wait-timeout 600 < /dev/null
  fi
  BENCHBOX_RESULTS_DIR="$out/results" BENCHBOX_TPCDI_WAREHOUSE_EXPORT="$out/export" \
    uv run --no-sync benchbox run --platform "$platform" --benchmark tpcdi --scale "$SCALE" \
    --phases generate,load,power "${option[@]}" --non-interactive --timeout 9000 < /dev/null 2>&1 | tee "$out/run.log"
  ran=1
done <<< "$cells"
[ "$ran" = 1 ]
