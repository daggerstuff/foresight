#!/usr/bin/env bash
# Foresight plugin installer — wires Foresight into Oh My Pi (OMP).
#
# Usage:
#   bash plugins/ohmypi/install.sh                 # install
#   bash plugins/ohmypi/install.sh --url URL       # override MCP endpoint
#   bash plugins/ohmypi/install.sh --api-key KEY   # Bearer token for remote servers
#   bash plugins/ohmypi/install.sh --identity ID   # memory lane
#   bash plugins/ohmypi/install.sh --dry-run       # preview changes
#   bash plugins/ohmypi/install.sh --uninstall     # remove everything added
#
# Env equivalents: FORESIGHT_MCP_URL, FORESIGHT_API_KEY, FORESIGHT_IDENTITY,
# OMP_HOME (default ~/.omp).
# Credentials are stored in ~/.config/foresight/credentials.env (chmod 600).
#
# Requirements: python3.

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
if [ "$UNINSTALL" -eq 0 ] && { [ -n "$API_KEY" ] || [ -n "$IDENTITY" ] || [ -n "$PERSIST_URL" ]; }; then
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

# ── OMP ──────────────────────────────────────────────────────────────────────

OMP_HOME="${OMP_HOME:-$HOME/.omp}"
EXT_DIR="$OMP_HOME/agent/extensions"
EXT_TARGET="$EXT_DIR/foresight-omp-autoinject.ts"

if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] rm %s\n" "$EXT_TARGET"
  else
    rm -f "$EXT_TARGET"
    _ok "Removed OMP extension from $EXT_DIR"
  fi
else
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] cp %s %s\n" "$PLUGIN_DIR/extension.ts" "$EXT_TARGET"
  else
    mkdir -p "$EXT_DIR"
    cp "$PLUGIN_DIR/extension.ts" "$EXT_TARGET"
    _ok "Installed OMP extension into $EXT_DIR"
  fi
fi

echo
if [ "$UNINSTALL" -eq 1 ]; then
  _ok "Done. Foresight was uninstalled from OMP."
  _info "Left ~/.config/foresight/credentials.env in place (may be shared with other plugins)."
else
  _ok "Done. Foresight memory is wired into Oh My Pi."
  _info "Restart OMP to load the extension."
fi
