#!/bin/sh
set -eu

skill_sync=$1
make_cmd=${MAKE:-make}

git_dir_abs=$(git rev-parse --absolute-git-dir)
common_abs=$(cd "$(git rev-parse --show-toplevel)" && realpath "$(git rev-parse --git-common-dir)")
allow_main=${BENCHBOX_ALLOW_MAIN_CLONE_WRITE:-${ALLOW_MAIN_CLONE_WRITE:-}}

copy_agent_config() {
  cp .claude/skills/skill-sync.config.yaml .agents/skills/skill-sync.config.yaml
}

if ! [ "$git_dir_abs" -ef "$common_abs" ] || [ "$allow_main" = "1" ] || [ "${BENCHBOX_EPHEMERAL_CLONE:-}" = "1" ]; then
  "$make_cmd" -s agent-write-preflight
  "$skill_sync" apply
  copy_agent_config
  exit 0
fi

if ! "$make_cmd" -s skill-sync-check; then
  cat >&2 <<'EOF'
Refusing make skill-sync in the primary clone: the tracked .claude/skills
mirror differs from skill-sync.conf, and the primary clone refreshes only the
gitignored .agents/skills copy. Bring the checkout up to date with
origin/develop and retry, or regenerate the tracked mirror in a worktree.
EOF
  exit 1
fi

if ! sed 's/#.*//' skill-sync.conf | grep -Eq '^[[:space:]]*target[[:space:]]*=[[:space:]]*(\./)?\.agents/skills/?[[:space:]]*$'; then
  echo "Refusing make skill-sync in the primary clone: skill-sync.conf names no .agents/skills target." >&2
  exit 1
fi
agents_conf=$(mktemp)
trap 'rm -f "$agents_conf"' EXIT
{
  echo 'target = .agents/skills'
  grep -Ev '^[[:space:]]*target[[:space:]]*=' skill-sync.conf
} > "$agents_conf"
"$skill_sync" apply -f "$agents_conf"
copy_agent_config
printf 'Refreshed the gitignored .agents/skills copy in the primary clone.\n'
