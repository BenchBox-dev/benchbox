#!/bin/sh
set -eu

top=$(git rev-parse --show-toplevel)
cd "$top"
git_dir=$(git rev-parse --absolute-git-dir)
marker="$git_dir/benchbox-cloud-bootstrap"

refuse() {
  printf 'cloud-bootstrap: refusing: %s\n' "$1" >&2
  exit 1
}

[ "${BENCHBOX_EPHEMERAL_CLONE:-}" = "1" ] ||
  refuse "BENCHBOX_EPHEMERAL_CLONE=1 is not set in the cloud environment; set it there so every later command and Git hook sees it"

registered_worktrees=$(git worktree list | wc -l | tr -d ' ')
[ "$registered_worktrees" -eq 1 ] ||
  refuse "this clone has $registered_worktrees registered worktrees; cloud bootstrap runs only in a disposable single-checkout clone"

name=${BENCHBOX_GIT_NAME:-}
email=${BENCHBOX_GIT_EMAIL:-}
[ -n "$name" ] && [ -n "$email" ] ||
  refuse "BENCHBOX_GIT_NAME and BENCHBOX_GIT_EMAIL must name the human commit author in the cloud environment"

command -v uv >/dev/null 2>&1 || refuse "uv is not on PATH; install it in the environment setup script"
command -v node >/dev/null 2>&1 || refuse "node is not on PATH; the markdownlint hook needs it"
node_version=$(node --version | sed 's/^v//')
node_ok=$(printf '%s\n' "$node_version" | awk -F. '{
  print (($1 == 22 && ($2 > 22 || ($2 == 22 && $3 >= 2))) || ($1 == 24 && $2 >= 15) || $1 >= 26) ? "yes" : "no"
}')
[ "$node_ok" = yes ] ||
  refuse "node $node_version cannot install the markdownlint hook, which needs ^22.22.2, ^24.15.0, or >=26; put a newer node first on PATH in the environment setup script"

started=$(date +%s)

git config user.name "$name"
git config user.email "$email"

history_started=$(date +%s)
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  git fetch --quiet --no-tags --unshallow origin "+refs/heads/develop:refs/remotes/origin/develop" || true
fi
history=full
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  history=shallow
  printf 'cloud-bootstrap: warning: the full history could not be fetched; tests that read older commits will fail\n' >&2
fi
history_seconds=$(($(date +%s) - history_started))

sync_started=$(date +%s)
uv sync --locked --group dev
sync_seconds=$(($(date +%s) - sync_started))

uv run -- pre-commit install --install-hooks
make agent-write-preflight

gateway_rc=0
sh scripts/cloud_gateway.sh up || gateway_rc=$?
[ "$gateway_rc" -eq 0 ] ||
  printf 'cloud-bootstrap: warning: the review gateway setup reported a problem; bootstrap continues without it\n' >&2

{
  printf 'head=%s\n' "$(git rev-parse HEAD)"
  printf 'node=%s\n' "$node_version"
  printf 'author=%s\n' "$(git var GIT_AUTHOR_IDENT | sed 's/ [0-9]* [-+][0-9]*$//')"
  printf 'history=%s\n' "$history"
  printf 'history_seconds=%s\n' "$history_seconds"
  printf 'uv_sync_seconds=%s\n' "$sync_seconds"
  printf 'total_seconds=%s\n' "$(($(date +%s) - started))"
  cat "$git_dir/theseus-cloud-gateway.status" 2>/dev/null || printf 'gateway=unavailable\n'
} >"$marker"

printf 'cloud-bootstrap: OK\n'
cat "$marker"
