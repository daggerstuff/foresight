#!/usr/bin/env bash
# Foresight plugin installer — wires Foresight into Gemini CLI and Antigravity.
#
# Usage:
#   bash plugins/gemini/install.sh                  # install for both targets
#   bash plugins/gemini/install.sh --gemini-cli      # Gemini CLI only (~/.gemini/settings.json + GEMINI.md)
#   bash plugins/gemini/install.sh --antigravity     # Antigravity only (App/IDE/CLI: mcp_config.json + hooks.json + rules + skills)
#   bash plugins/gemini/install.sh --url URL         # override MCP endpoint (default http://127.0.0.1:8764)
#   bash plugins/gemini/install.sh --api-key KEY     # Bearer token for remote/authenticated servers
#   bash plugins/gemini/install.sh --identity ID     # memory lane, e.g. "alice" or "alice@acme" (default: $USER)
#   bash plugins/gemini/install.sh --dry-run         # show what would change
#   bash plugins/gemini/install.sh --uninstall       # remove everything install.sh added
#   bash plugins/gemini/install.sh --uninstall --dry-run   # preview the removal
#
# Env equivalents: FORESIGHT_MCP_URL, FORESIGHT_API_KEY, FORESIGHT_IDENTITY.
# Credentials are stored in ~/.config/foresight/credentials.env (chmod 600)
# for the hooks.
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

DO_GEMINI_CLI=0
DO_ANTIGRAVITY=0
DRY_RUN=0
UNINSTALL=0
API_KEY="${FORESIGHT_API_KEY:-}"
IDENTITY="${FORESIGHT_IDENTITY:-${FORESIGHT_USER_ID:-${USER:-}}}"

while [ $# -gt 0 ]; do
  case "$1" in
    --gemini-cli)  DO_GEMINI_CLI=1 ;;
    --antigravity) DO_ANTIGRAVITY=1 ;;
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
      sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$DO_GEMINI_CLI" -eq 0 ] && [ "$DO_ANTIGRAVITY" -eq 0 ]; then
  DO_GEMINI_CLI=1
  DO_ANTIGRAVITY=1
fi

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

# ── Shared hook install (~/.gemini/foresight/) ────────────────────────────────

GEMINI_HOME="${GEMINI_CLI_HOME:+$GEMINI_CLI_HOME/.gemini}"
GEMINI_HOME="${GEMINI_HOME:-$HOME/.gemini}"
HOOK_DIR="$GEMINI_HOME/foresight"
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
  if [ "$DO_GEMINI_CLI" -eq 1 ] && [ "$DO_ANTIGRAVITY" -eq 1 ]; then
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
  else
    _info "Left $HOOK_DIR in place (still used by the other target)"
  fi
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
  # "$@" is the install_support.py subcommand; env is supplied by the caller.
  env PLUGIN_DIR="$PLUGIN_DIR" HOOK_CMD="$HOOK_CMD" MCP_URL="$MCP_URL" \
    API_KEY="$API_KEY" IDENTITY="$IDENTITY" python3 "$PLUGIN_DIR/install_support.py" "$@"
}

# ── Gemini CLI ───────────────────────────────────────────────────────────────

if [ "$DO_GEMINI_CLI" -eq 1 ]; then
  echo "${C_BOLD}Gemini CLI${C_RESET}"
  SETTINGS="$GEMINI_HOME/settings.json"
  GEMINI_MD="$GEMINI_HOME/GEMINI.md"

  if [ "$UNINSTALL" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      printf "  [dry-run] remove mcpServers.foresight + foresight hooks from %s\n" "$SETTINGS"
      printf "  [dry-run] remove foresight block from %s\n" "$GEMINI_MD"
    else
      SETTINGS="$SETTINGS" run_support unmerge-gemini-settings
      _ok "Removed foresight MCP server + hooks from $SETTINGS"
      GEMINI_MD="$GEMINI_MD" run_support unmerge-gemini-md
      _ok "Removed foresight block from $GEMINI_MD"
    fi
  else
    if [ "$DRY_RUN" -eq 1 ]; then
      printf "  [dry-run] merge mcpServers.foresight + foresight hooks into %s\n" "$SETTINGS"
      printf "  [dry-run] upsert foresight block in %s\n" "$GEMINI_MD"
    else
      SETTINGS="$SETTINGS" run_support gemini-settings
      _ok "Registered foresight MCP server + hooks in $SETTINGS"
      GEMINI_MD="$GEMINI_MD" run_support gemini-md
      _ok "Updated $GEMINI_MD with the Foresight context block"
    fi
  fi
fi

# ── Antigravity (App / IDE / CLI share ~/.gemini/config/) ─────────────────────

if [ "$DO_ANTIGRAVITY" -eq 1 ]; then
  echo "${C_BOLD}Antigravity${C_RESET}"
  MCP_CONFIG="$GEMINI_HOME/config/mcp_config.json"
  AG_HOOKS="$GEMINI_HOME/config/hooks.json"
  RULES_DIR="$GEMINI_HOME/config/rules"
  SKILLS_DIR="$GEMINI_HOME/config/skills/foresight"

  if [ "$UNINSTALL" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      printf "  [dry-run] remove mcpServers.foresight from %s\n" "$MCP_CONFIG"
      printf "  [dry-run] remove foresight-* groups from %s\n" "$AG_HOOKS"
      printf "  [dry-run] rm %s %s\n" "$RULES_DIR/foresight.md" "$SKILLS_DIR/SKILL.md"
    else
      MCP_CONFIG="$MCP_CONFIG" run_support unmerge-antigravity-mcp
      _ok "Removed foresight MCP server from $MCP_CONFIG"
      AG_HOOKS="$AG_HOOKS" run_support unmerge-antigravity-hooks
      _ok "Removed foresight hook groups from $AG_HOOKS"
      run rm -f "$RULES_DIR/foresight.md" "$SKILLS_DIR/SKILL.md"
      if [ "$DRY_RUN" -eq 0 ]; then
        rmdir "$SKILLS_DIR" "$RULES_DIR" 2>/dev/null || true
      fi
      _ok "Removed foresight rule + skill"
    fi
  else
    if [ "$DRY_RUN" -eq 1 ]; then
      printf "  [dry-run] merge mcpServers.foresight into %s\n" "$MCP_CONFIG"
      printf "  [dry-run] merge foresight-* groups into %s\n" "$AG_HOOKS"
      printf "  [dry-run] cp %s %s\n" "$PLUGIN_DIR/rules/foresight.md" "$RULES_DIR/foresight.md"
      printf "  [dry-run] cp %s %s\n" "$PLUGIN_DIR/skills/foresight/SKILL.md" "$SKILLS_DIR/SKILL.md"
    else
      MCP_CONFIG="$MCP_CONFIG" run_support antigravity-mcp
      _ok "Registered foresight MCP server in $MCP_CONFIG"
      AG_HOOKS="$AG_HOOKS" run_support antigravity-hooks
      _ok "Registered foresight hooks in $AG_HOOKS"
      mkdir -p "$RULES_DIR" "$SKILLS_DIR"
      cp "$PLUGIN_DIR/rules/foresight.md" "$RULES_DIR/foresight.md"
      cp "$PLUGIN_DIR/skills/foresight/SKILL.md" "$SKILLS_DIR/SKILL.md"
      _ok "Installed foresight rule + skill under ~/.gemini/config/"
    fi
  fi
fi

echo
if [ "$UNINSTALL" -eq 1 ]; then
  _ok "Done. Foresight was uninstalled from Gemini/Antigravity."
  _info "Left ~/.config/foresight/credentials.env in place (may be shared with other plugins)."
else
  _ok "Done. Foresight memory is wired into Gemini CLI and Antigravity."
  _info "Check status any time:  python3 $HOOK_DEST status"
fi
