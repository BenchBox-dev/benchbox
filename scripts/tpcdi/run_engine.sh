#!/usr/bin/env bash
set +e -uo pipefail
scale="$1" platform="$2" name="$2"
if [ "$platform" = databend ]; then
  options="host=localhost port=8000 username=benchbox password=benchbox ssl=false database=tpcdi_scale_${scale//./_}"
else
  options="allow_third_party_extensions=true"
fi
option=()
for pair in $options; do option+=(--platform-option "$pair"); done
directory="$EVIDENCE/sf$scale/$name"
mkdir -p "$directory"
BENCHBOX_RESULTS_DIR="$directory/results" BENCHBOX_TPCDI_WAREHOUSE_EXPORT="$directory/export" \
  BENCHBOX_TPCDI_AUDIT_ROWS="$directory/audit-rows.json" BENCHBOX_TPCDI_STATEMENT_LOG="$directory/statements.log" \
  /usr/bin/time -v -o "$directory/time.txt" \
  uv run --no-sync python scripts/tpcdi/measure.py "$directory/client-memory.txt" \
  uv run --no-sync python scripts/tpcdi/run_with_evidence.py run -vv --platform "$platform" --benchmark tpcdi \
  --scale "$scale" --phases generate,load,power "${option[@]}" --non-interactive --timeout 10800 < /dev/null \
  > "$directory/run.log" 2>&1
code=$?
echo "exit $code" | tee "$directory/exit.txt"
tail -30 "$directory/run.log"
exit "$code"
