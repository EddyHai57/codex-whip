#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="${REPO_DIR}/skills/codex-whip"

INSTALL_AGY=0
INSTALL_CLAUDE=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]
  --antigravity   Install as native Antigravity Plugin (~/.gemini/config/plugins/codex-whip)
                  Includes always-on default routing rule + skill (toggleable in Plugins settings)
  --claude        Install skill symlink for Claude Code (~/.claude/skills/codex-whip)
  --all           Install for both Antigravity and Claude Code (default)
  -h, --help      Show this help
EOF
}

if [[ $# -eq 0 ]]; then
  INSTALL_AGY=1
  INSTALL_CLAUDE=1
else
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --antigravity) INSTALL_AGY=1; shift ;;
      --claude) INSTALL_CLAUDE=1; shift ;;
      --all) INSTALL_AGY=1; INSTALL_CLAUDE=1; shift ;;
      -h|--help) usage; exit 0 ;;
      *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
  done
fi

chmod +x "${SKILL_SRC}/scripts/run_codex.sh" "${SKILL_SRC}/scripts/open_codex.sh" "${SKILL_SRC}/scripts/watch_codex.sh"

link_path() {
  local src="$1"
  local target_parent="$2"
  local name="$3"
  local label="$4"
  local dest="${target_parent}/${name}"
  mkdir -p "$target_parent"
  if [[ -e "$dest" && ! -L "$dest" ]]; then
    echo "Skipping ${label}: ${dest} already exists and is not a symlink. Remove or back it up first." >&2
    return 1
  fi
  ln -sfn "$src" "$dest"
  echo "Installed ${label}: ${dest} -> ${src}"
}

if [[ "$INSTALL_AGY" -eq 1 ]]; then
  link_path "$REPO_DIR" "$HOME/.gemini/config/plugins" "codex-whip" "Antigravity Plugin"
  # Clean up legacy standalone skill symlink to prevent duplicate skill discovery
  LEGACY_AGY_SKILL="$HOME/.gemini/config/skills/codex-whip"
  if [[ -L "$LEGACY_AGY_SKILL" ]]; then
    rm -f "$LEGACY_AGY_SKILL"
    echo "Cleaned legacy Antigravity skill symlink: ${LEGACY_AGY_SKILL}"
  fi
fi

if [[ "$INSTALL_CLAUDE" -eq 1 ]]; then
  link_path "$SKILL_SRC" "$HOME/.claude/skills" "codex-whip" "Claude Code Skill"
fi

if mkdir -p "$HOME/.local/bin" 2>/dev/null; then
  ln -sfn "${SKILL_SRC}/scripts/watch_codex.sh" "$HOME/.local/bin/codex-watch"
  echo "Installed live monitor command: $HOME/.local/bin/codex-watch -> ${SKILL_SRC}/scripts/watch_codex.sh"
fi

if command -v codex >/dev/null 2>&1; then
  echo "Detected Codex CLI: $(command -v codex)"
elif [[ -x "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex" ]]; then
  echo "Detected Codex CLI (ChatGPT Desktop): /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
else
  echo "Note: 'codex' CLI not detected yet. Install Codex CLI (or set CODEX_BIN) before running."
fi

echo ""
echo "Done!"
echo "  - Antigravity: plugin 'codex-whip' is enabled by default (toggle on/off in Settings -> Plugins)."
echo "  - Claude Code (optional): copy rules/AGENTS.md into ~/.claude/CLAUDE.md to enable always-on routing."
echo "  - Live Codex dashboard (side terminal): codex-watch"
echo "  - Raw Codex logs: tail -F /tmp/codex-whip-latest.log"
