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
  # Normalize to a REST base, keeping any query string: strip a terminal
  # /mcp from the path, never from the query (https://h/mcp?x=1 -> https://h?x=1).
  local url="${1%/}"
  local query="" path="$url"
  case "$url" in
    *\?*) path="${url%%\?*}"; query="?${url#*\?}" ;;
  esac
  path="${path%/}"
  case "$path" in */mcp) path="${path%/mcp}" ;; esac
  printf '%s%s' "$path" "$query"
}

_foresight_endpoint() {
  # Append a path to a base URL BEFORE any query string, so a query-bearing
  # base (https://h?route=team) becomes https://h/mcp?route=team.
  local base="$1" suffix="$2" path query=""
  case "$base" in
    *\?*) path="${base%%\?*}"; query="?${base#*\?}" ;;
    *) path="$base" ;;
  esac
  path="${path%/}"
  printf '%s%s%s' "$path" "$suffix" "$query"
}
FORESIGHT_URL="$(_foresight_base "${FORESIGHT_MCP_URL:-http://127.0.0.1:8764}")"
MCP_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/mcp")"
HEALTH_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/health")"

DRY_RUN=0
UNINSTALL=0
URL_EXPLICIT=0
API_KEY="${FORESIGHT_API_KEY:-}"
# Only persist an identity the user explicitly supplied; defaulting to $USER
# would overwrite a lane another plugin already wrote to credentials.env.
IDENTITY=""
if [ -n "${FORESIGHT_IDENTITY:-}" ]; then
  IDENTITY="${FORESIGHT_IDENTITY}"
fi
USER_ID="${FORESIGHT_USER_ID:-}"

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
      URL_EXPLICIT=1
      FORESIGHT_URL="$(_foresight_base "$1")"; MCP_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/mcp")"; HEALTH_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/health")" ;;
    --url=*)       URL_EXPLICIT=1; FORESIGHT_URL="$(_foresight_base "${1#--url=}")"; MCP_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/mcp")"; HEALTH_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/health")" ;;
    -h|--help)
      sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

# Resolve an existing shared credentials file so the MCP registration matches
# what the autoinject plugin will use. Explicit flags/env still win.
_creds_read() {
  local file="${XDG_CONFIG_HOME:-$HOME/.config}/foresight/credentials.env"
  [ -f "$file" ] || return 0
  [ -r "$file" ] || return 0
  python3 - "$file" "$1" <<'PY'
import sys
path, key = sys.argv[1], sys.argv[2]
try:
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line.startswith(key + "="):
            print(line.split("=", 1)[1].strip().strip("\"'"))
            break
except OSError:
    pass
PY
}
# Environment endpoint overrides (FORESIGHT_MCP_URL / FORESIGHT_URL) are
# explicit too, so only consult the shared file when neither a flag nor an env
# override selected the endpoint.
URL_FROM_ENV=0
if [ -n "${FORESIGHT_MCP_URL:-}" ] || [ -n "${FORESIGHT_URL:-}" ]; then
  URL_FROM_ENV=1
fi
SHARED_URL=""
if [ "$URL_EXPLICIT" -eq 0 ] && [ "$URL_FROM_ENV" -eq 0 ]; then
  SHARED_URL="$(_creds_read FORESIGHT_MCP_URL)"
  if [ -z "$SHARED_URL" ]; then SHARED_URL="$(_creds_read FORESIGHT_URL)"; fi
  if [ -n "$SHARED_URL" ]; then
    FORESIGHT_URL="$(_foresight_base "$SHARED_URL")"
    MCP_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/mcp")"
    HEALTH_URL="$(_foresight_endpoint "$FORESIGHT_URL" "/health")"
  fi
fi
# Reuse a saved API key only when we are retaining the saved endpoint; an
# explicit URL switch without --api-key must not send the old server's key.
if [ -z "$API_KEY" ] && [ "$URL_EXPLICIT" -eq 0 ] && [ "$URL_FROM_ENV" -eq 0 ]; then
  API_KEY="$(_creds_read FORESIGHT_API_KEY)"
fi
# Load identity and user id independently so both transports agree.
if [ -z "$IDENTITY" ]; then
  IDENTITY="$(_creds_read FORESIGHT_IDENTITY)"
fi
if [ -z "$USER_ID" ]; then
  USER_ID="$(_creds_read FORESIGHT_USER_ID)"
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
# Only persist FORESIGHT_MCP_URL when --url was passed explicitly, so a plain
# install never overwrites a shared endpoint another plugin already wrote.
PERSIST_URL=""
if [ "$URL_EXPLICIT" -eq 1 ]; then
  PERSIST_URL="$MCP_URL"
fi
if [ "$UNINSTALL" -eq 0 ] && { [ -n "$API_KEY" ] || [ -n "$IDENTITY" ] || [ -n "$USER_ID" ] || [ -n "$PERSIST_URL" ]; }; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] write %s (FORESIGHT_API_KEY, FORESIGHT_IDENTITY, FORESIGHT_MCP_URL)\n" "$CREDS_FILE"
  else
    mkdir -p "$CREDS_DIR"
    touch "$CREDS_FILE"
    chmod 600 "$CREDS_FILE"
    CLEAR_KEY=0
    if [ "$URL_EXPLICIT" -eq 1 ] && [ -z "$API_KEY" ]; then CLEAR_KEY=1; fi
    CREDS_FILE="$CREDS_FILE" API_KEY="$API_KEY" IDENTITY="$IDENTITY" USER_ID="$USER_ID" MCP_URL="$PERSIST_URL" CLEAR_API_KEY="$CLEAR_KEY" \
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
      IDENTITY="$IDENTITY" USER_ID="$USER_ID" \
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
