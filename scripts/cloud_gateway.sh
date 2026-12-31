#!/bin/sh
set -eu

top=$(git rev-parse --show-toplevel)
git_dir=$(git rev-parse --absolute-git-dir)
state_dir="$git_dir/benchbox-cloud-gateway"
status_file="$git_dir/theseus-cloud-gateway.status"
proxy_port=${BENCHBOX_GATEWAY_PROXY_PORT:-1055}
pid_file="$state_dir/tailscaled.pid"
managed=${BENCHBOX_CODEX_VPN:-0}
bridge="$top/scripts/cloud_codex_proxy.py"
ready="$state_dir/proxy.ready"

say() {
  printf 'cloud-gateway: %s\n' "$1"
}

short_socket_dir() {
  tag=$(printf '%s' "$git_dir" | { sha256sum 2>/dev/null || shasum -a 256; } | cut -c1-16)
  base=${TMPDIR:-/tmp}
  base=${base%/}
  if [ "${#base}" -gt 70 ]; then
    base=/tmp
  fi
  printf '%s/bbcg-%s' "$base" "$tag"
}

socket_dir=$(short_socket_dir)
socket="$socket_dir/ts.sock"

proc_args() {
  if [ -r "/proc/$1/cmdline" ]; then
    tr '\0' ' ' <"/proc/$1/cmdline"
  else
    ps -p "$1" -o args= 2>/dev/null
  fi
}

daemon_alive() {
  [ -f "$pid_file" ] || return 1
  pid=$(cat "$pid_file")
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  args=$(proc_args "$pid") || return 1
  case "$args" in
    *"--socket=$socket"*) return 0 ;;
    *"$bridge $ready "*) return 0 ;;
    *) return 1 ;;
  esac
}

proxy_alive() {
  port=$(sed -n 's|^gateway_proxy=http://127\.0\.0\.1:\([0-9][0-9]*\)$|\1|p' "$status_file")
  python3 - "$port" 2>/dev/null <<'PY'
import socket
import sys

socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1).close()
PY
}

stop_daemon() {
  if daemon_alive; then
    pid=$(cat "$pid_file")
    if [ -n "$pid" ]; then
      kill "$pid" 2>/dev/null || true
      waited=0
      while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt 50 ]; do
        sleep 0.1
        waited=$((waited + 1))
      done
      kill -9 "$pid" 2>/dev/null || true
    fi
  fi
  rm -rf "$socket_dir" 2>/dev/null || true
  if [ -d "$state_dir" ]; then
    find "$state_dir" -mindepth 1 -maxdepth 1 ! -name omp-binary ! -name omp-install.log -exec rm -rf {} +
  fi
}

record() {
  mkdir -p "$git_dir"
  {
    printf 'gateway=%s\n' "$1"
    printf 'gateway_detail=%s\n' "$2"
    if [ "$1" = reachable ]; then
      printf 'gateway_proxy=http://127.0.0.1:%s\n' "$proxy_port"
    fi
    printf 'omp=%s\n' "${omp_state:-not-installed}"
  } >"$status_file"
}

http_status() {
  if [ "${2:-}" = auth ]; then
    printf 'header = "Authorization: Bearer %s"\n' "$REVIEW_CLOUD_GATEWAY_TOKEN" |
      curl -sS -K - --proxy "http://127.0.0.1:$proxy_port" --max-time 20 -o /dev/null -w '%{http_code}' \
        "${REVIEW_GATEWAY_URL%/}$1" 2>/dev/null || printf '000'
  else
    curl -sS --proxy "http://127.0.0.1:$proxy_port" --max-time 20 -o /dev/null -w '%{http_code}' \
      "${REVIEW_GATEWAY_URL%/}$1" 2>/dev/null || printf '000'
  fi
}

install_omp() {
  omp_state=not-installed
  mkdir -p "$state_dir"
  rm -f "$state_dir/omp-binary"
  if ! git -C "$top" fetch --quiet origin develop >/dev/null 2>&1; then
    say "cannot fetch origin/develop; not installing OMP"
    return 1
  fi
  if ! policy=$(git -C "$top" show origin/develop:.github/review.yml 2>/dev/null); then
    say "the OMP pin in origin/develop:.github/review.yml is unreadable; not installing OMP"
    return 1
  fi
  log="$state_dir/omp-install.log"
  trusted="$state_dir/trusted-policy"
  rm -rf "$trusted"
  mkdir -p "$trusted"
  if git -C "$top" archive origin/develop .github | tar -x -C "$trusted" &&
    python3 "$top/scripts/theseus_cli.py" run -- install-omp --policy "$trusted/.github/review.yml" >"$state_dir/omp-binary" 2>"$log"; then
    rm -rf "$trusted"
    omp_state=installed
    say "OMP installed and verified"
    return 0
  fi
  rm -rf "$trusted"
  rm -f "$state_dir/omp-binary"
  sed 's/^/cloud-gateway: omp: /' "$log" | tail -n 5
  say "OMP not installed; the environment network allowlist needs the OMP download host named in the pin"
  return 1
}

secure_socket_dir() {
  if [ -L "$socket_dir" ]; then
    say "refusing socket directory $socket_dir: it is a symbolic link"
    return 1
  fi
  mkdir -p "$socket_dir" || return 1
  owner=$(stat -c %u "$socket_dir" 2>/dev/null || stat -f %u "$socket_dir" 2>/dev/null) || return 1
  if [ "$owner" != "$(id -u)" ]; then
    say "refusing socket directory $socket_dir: it is owned by another user"
    return 1
  fi
  chmod 700 "$socket_dir"
}

start_bridge() {
  stop_daemon
  mkdir -p "$state_dir"
  chmod 700 "$state_dir"
  nohup env -i PATH="$PATH" python3 -I -- "$bridge" "$ready" "$proxy_port" \
    </dev/null >"$state_dir/proxy.log" 2>&1 &
  echo "$!" >"$pid_file"
  waited=0
  while [ ! -f "$ready" ] && [ "$waited" -lt 100 ]; do
    kill -0 "$(cat "$pid_file")" 2>/dev/null || return 1
    sleep 0.1
    waited=$((waited + 1))
  done
  [ -f "$ready" ] && daemon_alive
}

bring_up() {
  mkdir -p "$state_dir"
  chmod 700 "$state_dir"
  secure_socket_dir || return 1
  if daemon_alive && [ -e "$socket" ]; then
    return 0
  fi
  stop_daemon
  mkdir -p "$state_dir"
  secure_socket_dir || return 1
  chmod 700 "$state_dir"
  nohup tailscaled --tun=userspace-networking --state=mem: --socket="$socket" \
    --outbound-http-proxy-listen="127.0.0.1:$proxy_port" >"$state_dir/tailscaled.log" 2>&1 &
  echo "$!" >"$pid_file"
  waited=0
  while [ ! -e "$socket" ] && [ "$waited" -lt 100 ]; do
    kill -0 "$(cat "$pid_file")" 2>/dev/null || return 1
    sleep 0.2
    waited=$((waited + 1))
  done
  [ -e "$socket" ] && daemon_alive
}

join_tailnet() {
  if tailscale --socket="$socket" status --json 2>/dev/null | grep -q '"BackendState": *"Running"'; then
    return 0
  fi
  key_file="$state_dir/authkey"
  (umask 077 && printf '%s' "$TS_AUTHKEY" >"$key_file")
  joined=0
  tailscale --socket="$socket" up --auth-key="file:$key_file" --hostname="benchbox-cloud-$$" \
    --accept-dns=false --timeout=90s >"$state_dir/up.log" 2>&1 && joined=1
  rm -f "$key_file"
  [ "$joined" -eq 1 ]
}

verify_gateway() {
  attempt=0
  health=000
  while [ "$attempt" -lt 10 ]; do
    health=$(http_status /healthz)
    [ "$health" = 200 ] && break
    attempt=$((attempt + 1))
    sleep 1
  done
  models=$(http_status /v1/models auth)
  say "gateway healthz=$health models=$models"
  [ "$health" = 200 ] && [ "$models" = 200 ]
}

finish_failed() {
  stop_daemon
  record unavailable "$1"
  say "gateway unavailable: $1"
}

redacted_daemon_log() {
  gateway_host=$(printf '%s' "${REVIEW_GATEWAY_URL:-}" | sed -E 's#^[A-Za-z][A-Za-z0-9+.-]*://##; s#[:/].*$##')
  GATEWAY_HOST=$gateway_host awk '
    BEGIN { count = split("REVIEW_GATEWAY_URL GATEWAY_HOST TS_AUTHKEY REVIEW_CLOUD_GATEWAY_TOKEN", names, " ") }
    {
      line = $0
      for (i = 1; i <= count; i++) {
        value = ENVIRON[names[i]]
        if (value == "") continue
        kept = ""
        while ((at = index(line, value)) > 0) {
          kept = kept substr(line, 1, at - 1) "<redacted>"
          line = substr(line, at + length(value))
        }
        line = kept line
      }
      print line
    }' | sed -E \
    -e 's/tskey-[A-Za-z0-9_-]+/<key>/g' \
    -e 's/(nodekey|mkey|discokey|privkey|nlpriv|nlpub|tlpub):[0-9A-Fa-f]+/\1:<key>/g' \
    -e 's/[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.ts\.net/<host>/g' \
    -e 's/(^|[^0-9.])127\.0\.0\.1([^0-9.]|$)/\1@loopback@\2/g' \
    -e 's/[0-9]{1,3}(\.[0-9]{1,3}){3}/<addr>/g' \
    -e 's/@loopback@/127.0.0.1/g' \
    -e 's/[0-9A-Fa-f:]*::[0-9A-Fa-f:]*/<addr>/g' \
    -e 's/([0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}/<addr>/g' \
    -e 's/^/cloud-gateway: daemon log: /'
}

up() {
  omp_state=not-installed
  if [ "$managed" = 1 ] && [ -n "${TS_AUTHKEY:-}" ]; then
    finish_failed "remove TS_AUTHKEY when using the Codex VPN"
    return 1
  fi
  if [ "$managed" = 1 ] && { [ -z "${REVIEW_GATEWAY_URL:-}" ] || [ -z "${REVIEW_CLOUD_GATEWAY_TOKEN:-}" ]; }; then
    finish_failed "Codex VPN needs REVIEW_GATEWAY_URL and REVIEW_CLOUD_GATEWAY_TOKEN"
    return 1
  fi
  if [ "$managed" != 1 ] && { [ -z "${TS_AUTHKEY:-}" ] || [ -z "${REVIEW_GATEWAY_URL:-}" ] ||
    [ -z "${REVIEW_CLOUD_GATEWAY_TOKEN:-}" ]; }; then
    stop_daemon
    rm -f "$state_dir/omp-binary" "$state_dir/omp-install.log"
    record unavailable "TS_AUTHKEY, REVIEW_GATEWAY_URL and REVIEW_CLOUD_GATEWAY_TOKEN are not all set"
    say "gateway unavailable: TS_AUTHKEY, REVIEW_GATEWAY_URL and REVIEW_CLOUD_GATEWAY_TOKEN are not all set"
    return 0
  fi

  omp_rc=0
  install_omp || omp_rc=$?

  if [ "$managed" = 1 ]; then
    unset NO_PROXY no_proxy
    if ! command -v curl >/dev/null 2>&1 || ! start_bridge; then
      finish_failed "Codex VPN proxy did not start"
      return 1
    fi
    if ! verify_gateway; then
      finish_failed "Codex VPN healthz or authenticated models did not answer 200"
      return 1
    fi
    record reachable "healthz and authenticated models answered 200"
    say "gateway reachable through http://127.0.0.1:$proxy_port"
    return "$omp_rc"
  fi
  if ! command -v tailscaled >/dev/null 2>&1 || ! command -v tailscale >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
    finish_failed "tailscale, tailscaled or curl is not installed"
    return "$omp_rc"
  fi

  completed=0
  trap 'if [ "$completed" -ne 1 ]; then stop_daemon; fi' EXIT
  trap 'exit 1' INT TERM HUP

  if ! bring_up; then
    completed=1
    if [ -f "$pid_file" ]; then
      say "daemon process: $(proc_args "$(cat "$pid_file")" | cut -c1-300)"
    fi
    if [ -f "$state_dir/tailscaled.log" ]; then
      tail -n 20 "$state_dir/tailscaled.log" | redacted_daemon_log
    fi
    finish_failed "tailscaled did not start"
    return 1
  fi
  if ! join_tailnet; then
    completed=1
    finish_failed "the userspace tailnet join failed"
    return 1
  fi
  if verify_gateway; then
    record reachable "healthz and authenticated models answered 200"
    completed=1
    say "gateway reachable through http://127.0.0.1:$proxy_port"
  else
    completed=1
    finish_failed "healthz or authenticated models did not answer 200"
  fi
  return "$omp_rc"
}

case "${1:-up}" in
  up) up ;;
  stop)
    stop_daemon
    rm -rf "$state_dir"
    rm -f "$status_file"
    say "stopped"
    ;;
  status)
    if [ ! -f "$status_file" ]; then
      say "no status recorded"
      exit 0
    fi
    if grep -qx 'gateway=reachable' "$status_file"; then
      if ! daemon_alive || ! proxy_alive; then
        omp_state=$(sed -n 's/^omp=//p' "$status_file")
        record unreachable "local daemon or proxy is not responding"
      fi
    fi
    cat "$status_file"
    ;;
  *)
    printf 'usage: cloud_gateway.sh [up|stop|status]\n' >&2
    exit 2
    ;;
esac
