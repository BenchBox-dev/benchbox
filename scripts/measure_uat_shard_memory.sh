set -euo pipefail

engine=$1
arm=$2
case "$engine" in
    lakesail) service=lakesail-connect ;;
    doris) service=doris ;;
    *) exit 2 ;;
esac
case "$arm" in fresh|shared) ;; *) exit 2 ;; esac
export BENCHBOX_OUTPUT_DIR="$HOME/Developer/benchmark_runs/$arm"
logs="$BENCHBOX_OUTPUT_DIR/logs"
mkdir -p "$logs"
read -r config platforms < <(uv run --no-sync -- python -m scripts.verify_uat_shard_memory --shard "$engine")
if [[ $arm == fresh ]]; then
    platforms=$engine
    uv run --no-sync -- python - "$config" > "$logs/fresh.yaml" <<'PY'
import sys
from pathlib import Path
import yaml

config = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))
config["execute"].pop("infrastructure_retry_job_budget_s", None)
config.update(name=f"fresh-{config['name']}", benchmarks={"include": ["joinorder"]}, scales={"rungs": [1.0]})
print(yaml.safe_dump(config))
PY
    config="$logs/fresh.yaml"
else
    read -r fresh_project < "$HOME/Developer/benchmark_runs/fresh/logs/project.txt"
    remaining=$(docker ps -aq --filter "label=com.docker.compose.project=$fresh_project")
    if [[ -z $fresh_project || -n $remaining ]]; then
        echo "Cannot verify fresh project teardown; refusing the shared measurement" >&2
        exit 1
    fi
fi

{
    checkout=$(git rev-parse HEAD)
    read -r boot_id < /proc/sys/kernel/random/boot_id
    printf '%s %s %s %s\n' "$checkout" "${GITHUB_RUN_ID:?}" "${GITHUB_RUN_ATTEMPT:?}" "$boot_id"
    echo "${ImageOS:?} ${ImageVersion:?} $(uname -r) $(nproc) CPUs"
    free -b
    df -h "$logs"
} | tee "$logs/runner.txt"

project=$(uv run --no-sync -- python - "$config" "$engine" <<'PY'
import sys
from tests.uat.config import load_config
from tests.uat.docker_assets import compose_project_name

config = load_config(sys.argv[1])
print(compose_project_name(config.name, sys.argv[2], config.cleanup.docker_project_prefix))
PY
)
printf '%s\n' "$project" > "$logs/project.txt"
filters=(--filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$service")
docker events --filter type=container "${filters[@]}" \
    --filter event=start --filter event=oom --filter event=kill --filter event=die --filter event=stop --filter event=destroy \
    --format '{{.TimeNano}} {{.Actor.ID}} {{.Action}} {{index .Actor.Attributes "exitCode"}}' > "$logs/events.txt" &
events_pid=$!
(
    echo 'epoch container image pid host_available_kib limit_bytes current_bytes peak_bytes oom_kill'
    while :; do
        id=$(docker ps -q "${filters[@]}")
        if [[ -n $id ]]; then
            read -r image pid < <(docker inspect --format '{{.Image}} {{.State.Pid}}' "$id") || continue
            path=$(awk -F: '$1==0 {print $3}' "/proc/$pid/cgroup" 2>/dev/null) || continue
            cg="/sys/fs/cgroup$path"
            if [[ -n $path ]] && read -r limit < "$cg/memory.max" && read -r current < "$cg/memory.current" \
                && read -r peak < "$cg/memory.peak" && kills=$(awk '$1=="oom_kill" {print $2}' "$cg/memory.events") \
                && available=$(awk '/MemAvailable:/ {print $2}' /proc/meminfo) && [[ -n $available && -n $kills ]]; then
                printf '%s %s %s %s %s %s %s %s %s\n' "$(date +%s.%N)" "$id" "$image" "$pid" \
                    "$available" "$limit" "$current" "$peak" "$kills"
            fi
        fi
        sleep 2
    done
) > "$logs/memory.txt" &
sample_pid=$!
trap 'kill "$sample_pid" "$events_pid" 2>/dev/null || true; wait || true' EXIT
sweep_status=0
make uat-sweep CONFIG="$config" PLATFORMS="$platforms" || sweep_status=$?
for _ in {1..5}; do
    grep -Eq ' destroy([[:space:]]|$)' "$logs/events.txt" && break
    sleep 1
done
results=("$BENCHBOX_OUTPUT_DIR"/results/joinorder_sf1_"$engine"_*.json)
[[ ${#results[@]} == 1 ]]
sha256sum "${results[0]}" | cut -d ' ' -f 1 > "$logs/joinorder.sha256"
verify_status=0
uv run --no-sync -- python -m scripts.verify_uat_shard_memory "$BENCHBOX_OUTPUT_DIR" "$engine" || verify_status=$?
if (( sweep_status != 0 )); then exit "$sweep_status"; fi
exit "$verify_status"
