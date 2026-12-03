#!/usr/bin/env bash
# Foresight plugin installer — wires Foresight into OpenAI Codex CLI.
#
# Usage:
#   bash plugins/codex/install.sh                  # install for Codex (~/.codex)
#   bash plugins/codex/install.sh --url URL         # override MCP endpoint (default http://127.0.0.1:8764)
#   bash plugins/codex/install.sh --api-key KEY     # Bearer token for remote/authenticated servers
#   bash plugins/codex/install.sh --identity ID     # memory lane, e.g. "alice" or "alice@acme" (default: $USER)
#   bash plugins/codex/install.sh --dry-run         # show what would change
#   bash plugins/codex/install.sh --uninstall       # remove everything install.sh added
#   bash plugins/codex/install.sh --uninstall --dry-run   # preview the removal
#
# Env equivalents: FORESIGHT_MCP_URL, FORESIGHT_API_KEY, FORESIGHT_IDENTITY,
# CODEX_HOME (default ~/.codex), CODEX_SKILLS_HOME (default ~/.agents/skills).
# Credentials are stored in ~/.config/foresight/credentials.env (chmod 600)
# for the hooks.
#
# Codex requires non-managed hooks to be reviewed and trusted once: run
# `/hooks` inside Codex after install and trust the Foresight entries.
#
# Requirements: python3, curl (optional health check). Foresight server should be
# running unless you only need the MCP config written.

set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_foresight_base() {
  local url="${1%/}"
  case "$url" in */mcp) url="${url%/mcp}" ;; esac
  printf '%s' "$url"
}
FORESIGHT_URL="$(_foresight_base "${FORESIGHT_MCP_URL:-http://127.0.0.1:8764}")"
MCP_URL="${FORESIGHT_URL}/mcp"
HEALTH_URL="${FORESIGHT_URL}/health"

DRY_RUN=0
UNINSTALL=0
API_KEY="${FORESIGHT_API_KEY:-}"
IDENTITY="${FORESIGHT_IDENTITY:-${FORESIGHT_USER_ID:-${USER:-}}}"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)     DRY_RUN=1 ;;
    --uninstall)   UNINSTALL=1 ;;
    --api-key)     shift; API_KEY="${1:?--api-key requires a value}" ;;
    --api-key=*)   API_KEY="${1#--api-key=}" ;;
    --identity)    shift; IDENTITY="${1:?--identity requires a value}" ;;
    --identity=*)  IDENTITY="${1#--identity=}" ;;
    --url)
      shift
      [ $# -gt 0 ] || { echo "--url requires a value" >&2; exit 2; }
      FORESIGHT_URL="$(_foresight_base "$1")"; MCP_URL="${FORESIGHT_URL}/mcp"; HEALTH_URL="${FORESIGHT_URL}/health" ;;
    --url=*)       FORESIGHT_URL="$(_foresight_base "${1#--url=}")"; MCP_URL="${FORESIGHT_URL}/mcp"; HEALTH_URL="${FORESIGHT_URL}/health" ;;
    -h|--help)
      sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_BOLD=$'\033[1m'; C_RESET=$'\033[0m'
[ -t 1 ] || { C_GREEN=""; C_YELLOW=""; C_RED=""; C_BOLD=""; C_RESET=""; }

_ok()   { printf "  ${C_GREEN}✓${C_RESET}  %s\n" "$1"; }
_warn() { printf "  ${C_YELLOW}!${C_RESET}  %s\n" "$1"; }
_info() { printf "  ·  %s\n" "$1"; }

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] %s\n" "$*"
  else
    "$@"
  fi
}

command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 1; }

# ── Health check ─────────────────────────────────────────────────────────────

if [ "$UNINSTALL" -eq 0 ]; then
  if command -v curl >/dev/null 2>&1 && curl -sf -m 3 "$HEALTH_URL" >/dev/null 2>&1; then
    _ok "Foresight server reachable at ${MCP_URL}"
  else
    _warn "Foresight server not reachable at ${HEALTH_URL}"
    _info "Start it first:  foresight-server --port 8764"
    _info "Config will still be written; tools activate once the server is up."
  fi
fi

# ── Codex home ────────────────────────────────────────────────────────────────

CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
HOOK_DIR="$CODEX_HOME/foresight"
HOOK_DEST="$HOOK_DIR/foresight_hook.py"
SDK_SRC="$PLUGIN_DIR/../sdk/python/foresight_plugin_sdk.py"
SDK_DEST="$HOOK_DIR/foresight_plugin_sdk.py"
HOOK_CMD="python3 '$HOOK_DEST'"

if [ "$UNINSTALL" -eq 0 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] cp %s %s\n" "$PLUGIN_DIR/hooks/foresight_hook.py" "$HOOK_DEST"
    if [ -f "$SDK_SRC" ]; then
      printf "  [dry-run] cp %s %s\n" "$SDK_SRC" "$SDK_DEST"
    fi
  else
    mkdir -p "$HOOK_DIR"
    cp "$PLUGIN_DIR/hooks/foresight_hook.py" "$HOOK_DEST"
    chmod +x "$HOOK_DEST"
    if [ -f "$SDK_SRC" ]; then
      cp "$SDK_SRC" "$SDK_DEST"
    else
      _warn "Plugin SDK not found at $SDK_SRC — hook will use built-in fallbacks"
    fi
  fi
  _ok "Installed hook into $HOOK_DIR"
else
  for f in "$HOOK_DEST" "$SDK_DEST"; do
    if [ -e "$f" ] || [ -L "$f" ]; then
      run rm -f "$f"
    fi
  done
  if [ "$DRY_RUN" -eq 0 ]; then
    rm -rf "$HOOK_DIR/__pycache__" 2>/dev/null || true
    rmdir "$HOOK_DIR" 2>/dev/null || true
  fi
  _ok "Removed hook from $HOOK_DIR"
fi

# ── Credentials ──────────────────────────────────────────────────────────────
# ~/.config/foresight/credentials.env — read by foresight_hook.py (chmod 600).
# Uninstall leaves it in place: it may be shared with other Foresight plugins.
CREDS_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/foresight"
CREDS_FILE="$CREDS_DIR/credentials.env"
if [ "$UNINSTALL" -eq 0 ] && { [ -n "$API_KEY" ] || [ -n "$IDENTITY" ]; }; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] write %s (FORESIGHT_API_KEY, FORESIGHT_IDENTITY)\n" "$CREDS_FILE"
  else
    mkdir -p "$CREDS_DIR"
    touch "$CREDS_FILE"
    chmod 600 "$CREDS_FILE"
    env CREDS_FILE="$CREDS_FILE" API_KEY="$API_KEY" IDENTITY="$IDENTITY" \
      python3 "$PLUGIN_DIR/install_support.py" credentials
    _ok "Wrote credentials to $CREDS_FILE"
  fi
fi

run_support() {
  env PLUGIN_DIR="$PLUGIN_DIR" HOOK_CMD="$HOOK_CMD" MCP_URL="$MCP_URL" \
    API_KEY="$API_KEY" IDENTITY="$IDENTITY" python3 "$PLUGIN_DIR/install_support.py" "$@"
}

# ── Codex ────────────────────────────────────────────────────────────────────

echo "${C_BOLD}Codex${C_RESET}"
CONFIG_TOML="$CODEX_HOME/config.toml"
CODEX_HOOKS="$CODEX_HOME/hooks.json"
AGENTS_MD="$CODEX_HOME/AGENTS.md"
SKILLS_HOME="${CODEX_SKILLS_HOME:-$HOME/.agents/skills}"
SKILL_DEST="$SKILLS_HOME/foresight"

if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] remove [mcp_servers.foresight] from %s\n" "$CONFIG_TOML"
    printf "  [dry-run] remove foresight hook entries from %s\n" "$CODEX_HOOKS"
    printf "  [dry-run] remove foresight block from %s\n" "$AGENTS_MD"
    printf "  [dry-run] rm -rf %s (only if plugin-installed)\n" "$SKILL_DEST"
  else
    CONFIG_TOML="$CONFIG_TOML" run_support unmerge-codex-mcp
    _ok "Removed foresight MCP server from $CONFIG_TOML"
    CODEX_HOOKS="$CODEX_HOOKS" run_support unmerge-codex-hooks
    _ok "Removed foresight hook entries from $CODEX_HOOKS"
    AGENTS_MD="$AGENTS_MD" run_support unmerge-agents-md
    _ok "Removed foresight block from $AGENTS_MD"
    # Only remove the skill if it is the plugin's own copy (marker check).
    if [ -f "$SKILL_DEST/SKILL.md" ] && grep -q "version: '1.0.0'" "$SKILL_DEST/SKILL.md" 2>/dev/null; then
      rm -rf "$SKILL_DEST"
      _ok "Removed foresight skill from $SKILLS_HOME"
    else
      _info "Left $SKILL_DEST in place (not installed by this plugin or modified)."
    fi
  fi
else
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] upsert [mcp_servers.foresight] in %s\n" "$CONFIG_TOML"
    printf "  [dry-run] merge foresight hook entries into %s\n" "$CODEX_HOOKS"
    printf "  [dry-run] upsert foresight block in %s\n" "$AGENTS_MD"
    printf "  [dry-run] cp %s %s/SKILL.md (if absent)\n" "$PLUGIN_DIR/skills/foresight/SKILL.md" "$SKILL_DEST"
  else
    CONFIG_TOML="$CONFIG_TOML" run_support codex-mcp
    _ok "Registered foresight MCP server in $CONFIG_TOML"
    CODEX_HOOKS="$CODEX_HOOKS" run_support codex-hooks
    _ok "Registered foresight hooks in $CODEX_HOOKS"
    AGENTS_MD="$AGENTS_MD" run_support agents-md
    _ok "Updated $AGENTS_MD with the Foresight context block"
    if [ -f "$SKILL_DEST/SKILL.md" ]; then
      _info "Skill already present at $SKILL_DEST — left untouched."
    else
      mkdir -p "$SKILL_DEST"
      cp "$PLUGIN_DIR/skills/foresight/SKILL.md" "$SKILL_DEST/SKILL.md"
      _ok "Installed foresight skill to $SKILL_DEST"
    fi
  fi
fi

echo
if [ "$UNINSTALL" -eq 1 ]; then
  _ok "Done. Foresight was uninstalled from Codex."
  _info "Left ~/.config/foresight/credentials.env in place (may be shared with other plugins)."
else
  _ok "Done. Foresight memory is wired into Codex."
  _info "Codex requires hook trust: run /hooks inside Codex and trust the Foresight entries."
  _info "Check status any time:  python3 $HOOK_DEST status"
fi
