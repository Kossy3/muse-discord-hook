#!/usr/bin/env bash
# Muse hook script. Runs without a model call; wakes a worker only when an
# allowed person has written to the bot. Set the hook's prompt to references/hook-prompt.md.
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"

# Muse may run a copy of this file, so the location is not taken from $0.
APP="${MUSE_DISCORD_HOME:-$HOME/workspace/skills/muse-discord-hook}/bin/muse_discord.py"

args=(poll)
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then args+=(--dry-run); fi

result="$(python3 "$APP" "${args[@]}")" || result=""
IFS=$'\t' read -r kind reason payload <<<"$result" || true

case "$kind" in
  wake)   wake "$reason" "$payload" ;;
  silent) silent "$reason" "$payload" ;;
  *)      silent "error: muse_discord.py failed" '{}' ;;
esac
