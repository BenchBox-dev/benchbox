set -euo pipefail

engine=$1
arm=$2
case "$engine" in
    lakesail) stage=02-docker-nonoltp; platforms=lakesail; service=lakesail-connect ;;
    doris) stage=03-docker-oltp; platforms=doris,singlestore; service=doris ;;
    *) exit 2 ;;
esac
case "$arm" in fresh|shared) ;; *) exit 2 ;; esac
export BENCHBOX_OUTPUT_DIR="$HOME/Developer/benchmark_runs/$arm"
logs="$BENCHBOX_OUTPUT_DIR/logs"
mkdir -p "$logs"
config="$logs/$arm.yaml"
if [[ $arm == fresh ]]; then platforms=$engine; fi
uv run --no-sync -- python - "tests/uat/configs/release-gate-$stage.yaml" "$arm" > "$config" <<'PY'
import sys
from pathlib import Path
import yaml

config = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))
config["execute"].pop("infrastructure_retry_job_budget_s", None)
if sys.argv[2] == "fresh":
    config.update(benchmarks={"include": ["joinorder"]}, scales={"rungs": [1.0]})
print(yaml.safe_dump(config))
PY

{
    git rev-parse HEAD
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
filters=(--filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$service")
docker events --filter type=container "${filters[@]}" \
    --filter event=start --filter event=oom --filter event=die --filter event=stop --filter event=destroy \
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
make uat-sweep CONFIG="$config" PLATFORMS="$platforms"
for _ in {1..5}; do
    grep -Eq ' destroy([[:space:]]|$)' "$logs/events.txt" && break
    sleep 1
done
uv run --no-sync -- python -m scripts.verify_uat_shard_memory "$BENCHBOX_OUTPUT_DIR" "$engine"
