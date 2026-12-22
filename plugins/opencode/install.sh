#!/usr/bin/env bash
# Foresight plugin installer — wires Foresight into OpenCode.
#
# Usage:
#   bash plugins/opencode/install.sh                 # install
#   bash plugins/opencode/install.sh --url URL       # override MCP endpoint
#   bash plugins/opencode/install.sh --api-key KEY   # Bearer token for remote servers
#   bash plugins/opencode/install.sh --identity ID   # memory lane
#   bash plugins/opencode/install.sh --dry-run       # preview changes
#   bash plugins/opencode/install.sh --uninstall     # remove everything added
#
# Env equivalents: FORESIGHT_MCP_URL, FORESIGHT_API_KEY, FORESIGHT_IDENTITY.
# Credentials are stored in ~/.config/foresight/credentials.env (chmod 600).
#
# Requirements: python3, node (>=22).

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
# Only persist an identity the user explicitly supplied; defaulting to $USER
# would overwrite a lane another plugin already wrote to credentials.env.
IDENTITY=""
if [ -n "${FORESIGHT_IDENTITY:-}" ] || [ -n "${FORESIGHT_USER_ID:-}" ]; then
  IDENTITY="${FORESIGHT_IDENTITY:-${FORESIGHT_USER_ID}}" 
fi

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
      sed -n '2,14p' "$0"; exit 0 ;;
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
command -v node >/dev/null 2>&1 || _warn "node not found — the OpenCode plugin needs Node.js >= 22 at runtime."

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

# ── Credentials ──────────────────────────────────────────────────────────────

CREDS_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/foresight"
CREDS_FILE="$CREDS_DIR/credentials.env"
# Persist the selected endpoint whenever it differs from the default, so the
# installed runtime honors --url even when FORESIGHT_MCP_URL is not exported.
# Always write FORESIGHT_MCP_URL: a non-default --url is persisted, and the
# default clears any stale endpoint left by an earlier --url install.
PERSIST_URL="$MCP_URL"
if [ "$UNINSTALL" -eq 0 ] && { [ -n "$API_KEY" ] || [ -n "$IDENTITY" ] || [ -n "$PERSIST_URL" ]; }; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] write %s (FORESIGHT_API_KEY, FORESIGHT_IDENTITY, FORESIGHT_MCP_URL)\n" "$CREDS_FILE"
  else
    mkdir -p "$CREDS_DIR"
    touch "$CREDS_FILE"
    chmod 600 "$CREDS_FILE"
    CREDS_FILE="$CREDS_FILE" API_KEY="$API_KEY" IDENTITY="$IDENTITY" MCP_URL="$PERSIST_URL" \
      python3 "$PLUGIN_DIR/install_support.py" credentials
    _ok "Wrote credentials to $CREDS_FILE"
  fi
fi

# ── OpenCode ─────────────────────────────────────────────────────────────────

OPENCODE_DIR="${OPENCODE_HOME:-$HOME/.config/opencode}"
OPENCODE_CONFIG="$OPENCODE_DIR/opencode.json"
[ -f "$OPENCODE_DIR/opencode.jsonc" ] && OPENCODE_CONFIG="$OPENCODE_DIR/opencode.jsonc"
PLUGIN_TARGET="$OPENCODE_DIR/plugins/foresight-autoinject.js"
PLUGIN_SRC="$PLUGIN_DIR/autoinject.js"

if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] rm %s\n" "$PLUGIN_TARGET"
    printf "  [dry-run] remove foresight from %s\n" "$OPENCODE_CONFIG"
  else
    rm -f "$PLUGIN_TARGET"
    OPENCODE_CONFIG="$OPENCODE_CONFIG" python3 "$PLUGIN_DIR/install_support.py" unmerge-opencode
    _ok "Removed OpenCode autoinject plugin + config entries"
  fi
else
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] cp %s %s\n" "$PLUGIN_SRC" "$PLUGIN_TARGET"
    printf "  [dry-run] merge foresight MCP + plugin into %s\n" "$OPENCODE_CONFIG"
  else
    mkdir -p "$OPENCODE_DIR/plugins"
    cp "$PLUGIN_SRC" "$PLUGIN_TARGET"
    OPENCODE_CONFIG="$OPENCODE_CONFIG" MCP_URL="$MCP_URL" API_KEY="$API_KEY" \
      python3 "$PLUGIN_DIR/install_support.py" opencode
    _ok "Installed OpenCode autoinject plugin"
    _ok "Registered foresight MCP server + plugin in $OPENCODE_CONFIG"
  fi
fi

echo
if [ "$UNINSTALL" -eq 1 ]; then
  _ok "Done. Foresight was uninstalled from OpenCode."
  _info "Left ~/.config/foresight/credentials.env in place (may be shared with other plugins)."
else
  _ok "Done. Foresight memory is wired into OpenCode."
  _info "Restart OpenCode to load the plugin."
fi
