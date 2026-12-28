#!/bin/bash
set -u

usage() {
  echo "usage: $0 prep|main|tpcds RUN_ROOT" >&2
  echo "  prep needs a RUN_ROOT that does not exist; main and tpcds need the RUN_ROOT that prep created." >&2
  echo "  TPCDS_DEADLINE_S bounds measured TPC-DS cell time (default 2400); MIN_FREE_GIB is the free disk main and tpcds need (default 80)." >&2
  exit 2
}

[ $# -eq 2 ] || usage
stage=$1
root=$2
case "$root" in /*) ;; *) usage ;; esac
repo=$(cd "$(dirname "$0")/.." && pwd)
cd "$repo" || exit 1

export UV_PROJECT_ENVIRONMENT="$root/venv"
export UV_NO_SYNC=1
export BENCHBOX_HEAVY_MEMORY_BUDGET_GIB=12
export HEAVY_ADMIT_WAIT=60
py="$UV_PROJECT_ENVIRONMENT/bin/python"

stop() {
  echo "study stop: $*" | tee -a "$root/study.log"
  exit 1
}

[ -z "$(git status --porcelain)" ] || { echo "study stop: dirty checkout" >&2; exit 1; }
commit=$(git rev-parse HEAD)

case "$stage" in
  prep)
    [ -e "$root" ] && { echo "study stop: $root already exists; choose a new run root" >&2; exit 1; }
    mkdir -p "$root"
    echo "$commit" > "$root/commit"
    ;;
  main|tpcds)
    [ -s "$root/qualification.json" ] || { echo "study stop: $root has no qualification; run prep first" >&2; exit 1; }
    [ "$(cat "$root/commit")" = "$commit" ] || stop "checkout is at $commit but $root was prepared at $(cat "$root/commit")"
    free_gib=$(df -g "$root" | awk 'NR == 2 {print $4}')
    [ "$free_gib" -ge "${MIN_FREE_GIB:-80}" ] || stop "only $free_gib GiB free under $root; need ${MIN_FREE_GIB:-80} GiB (the 50 GiB gate floor plus generated data)"
    ;;
  *) usage ;;
esac
echo "study $stage at $commit" | tee -a "$root/study.log"

gate() {
  uv sync --all-extras >> "$root/study.log" 2>&1 || stop "uv sync"
  : > "$root/gate-statuses.tsv"
  for entry in "A default 1.44.2 2.1.0 2.2.0" "B in-memory 2.1.0 2.2.0" "C streaming 1.44.2 2.1.0 2.2.0"; do
    set -- $entry
    setup=$1
    engine=$2
    shift 2
    versions=$*
    for v in $versions; do
      uv pip uninstall --python "$py" polars polars-runtime-32 polars-runtime-64 polars-runtime-compat >> "$root/study.log" 2>&1
      uv pip install --python "$py" "polars==$v" >> "$root/study.log" 2>&1 || stop "install polars $v"
      for b in tpch tpcds ssb clickbench; do
        backend="--backend expression"
        [ "$b" = clickbench ] && backend=""
        rcfile="$root/gate-$b-$v-$setup.rc"
        make heavy-run CMD="$py -c 'import polars,sys; sys.exit(0 if polars.__version__ == \"$v\" else 97)' && $py -m benchbox.core.equivalence.cross_surface --benchmark $b --execution-engine $engine $backend; echo \$? > $rcfile" > "$root/gate-$b-$v-$setup.log" 2>&1
        [ -s "$rcfile" ] || stop "gate $b $v $setup did not run; see $root/gate-$b-$v-$setup.log"
        rc=$(cat "$rcfile")
        [ "$rc" = 97 ] && stop "installed polars is not $v"
        printf '%s\t%s\t%s\t%s\n' "$b" "$v" "$setup" "$rc" >> "$root/gate-statuses.tsv"
        echo "study gate $b $v $setup exit $rc"
      done
    done
  done
  uv sync --all-extras >> "$root/study.log" 2>&1 || stop "uv sync after gate"
}

reference() {
  for b in tpch tpcds clickbench ssb; do
    make heavy-run CMD="BENCHBOX_OUTPUT_DIR=$root/duckdb uv run --no-sync -- benchbox run --non-interactive --quiet --platform duckdb --benchmark $b --scale 10 --phases generate,load,power --iterations 1 --tuning notuning" > "$root/duckdb-$b.log" 2>&1
    rc=$?
    grep -aE '\.json$' "$root/duckdb-$b.log" | tail -n 1 > "$root/duckdb-$b.path"
    [ $rc -eq 0 ] && [ -s "$root/duckdb-$b.path" ] || stop "duckdb reference $b exit $rc"
    echo "study reference $b $(cat "$root/duckdb-$b.path")"
  done
  rm -rf "$root/duckdb/datagen" "$root/duckdb/databases"
}

assemble() {
  uv run --no-sync -- python scripts/assemble_polars_qualification.py --study polars-22 \
    --gate-statuses "$root/gate-statuses.tsv" \
    --duckdb-result "$(cat "$root/duckdb-tpch.path")" --duckdb-result "$(cat "$root/duckdb-tpcds.path")" \
    --duckdb-result "$(cat "$root/duckdb-clickbench.path")" --duckdb-result "$(cat "$root/duckdb-ssb.path")" \
    --output "$root/qualification.json" > "$root/assemble.log" 2>&1 || stop "assemble $(tail -1 "$root/assemble.log")"
  echo "study qualification sha $(shasum -a 256 "$root/qualification.json" | cut -c1-16)"
}

matrix() {
  group=$1
  deadline=$2
  shift 2
  [ -e "$root/$group" ] && stop "$root/$group already exists; this study never resumes, so start a new run root"
  args=""
  for b in "$@"; do args="$args --benchmark $b"; done
  [ -n "$deadline" ] && args="$args --deadline-s $deadline"
  make heavy-run CMD="uv run --no-sync -- python scripts/run_polars_version_matrix.py --study polars-22 $args --shuffle-seed 22 --qualification $root/qualification.json --output-dir $root/$group" > "$root/matrix-$group.log" 2>&1
  rc=$?
  echo "study matrix $group exit $rc: $(tail -1 "$root/matrix-$group.log")" | tee -a "$root/study.log"
  return $rc
}

case "$stage" in
  prep) gate; reference; assemble ;;
  main) matrix ssb-clickbench "" ssb clickbench || exit 1; matrix tpch "" tpch || exit 1 ;;
  tpcds)
    for group in ssb-clickbench tpch; do
      grep -q '"complete": true' "$root/$group/matrix-manifest.json" 2>/dev/null || stop "main is not complete in $root ($group)"
    done
    matrix tpcds "${TPCDS_DEADLINE_S:-2400}" tpcds || exit 1
    ;;
esac
echo "study stage $stage done" | tee -a "$root/study.log"
