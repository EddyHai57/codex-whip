#!/usr/bin/env bash
set -euo pipefail

SRC="${BASH_SOURCE[0]}"
while [[ -L "$SRC" ]]; do
  LINK_DIR="$(CDPATH= cd -P "$(dirname "$SRC")" && pwd)"
  SRC="$(readlink "$SRC")"
  if [[ "$SRC" != /* ]]; then
    SRC="$LINK_DIR/$SRC"
  fi
done

SCRIPT_DIR="$(CDPATH= cd -P "$(dirname "$SRC")" && pwd)"
BUILTIN_VIBES="${SCRIPT_DIR}/../resources/vibes.zh.json"
USER_VIBES="${CODEX_WHIP_HOME:-$HOME/.codex-whip}/vibes.json"

exec python3 "$SCRIPT_DIR/watch_codex.py" "$BUILTIN_VIBES" "$USER_VIBES" "$@"
