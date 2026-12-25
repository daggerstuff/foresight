#!/usr/bin/env bash
# Foresight plugin installer — wires Foresight into Smelt.
#
# Usage:
#   bash plugins/smelt/install.sh                 # install
#   bash plugins/smelt/install.sh --url URL       # override MCP endpoint
#   bash plugins/smelt/install.sh --dry-run       # preview changes
#   bash plugins/smelt/install.sh --uninstall     # remove the foresight block
#
# Env equivalents: FORESIGHT_MCP_URL. Credentials live in
# ~/.config/foresight/credentials.env (chmod 600) and are read by the Foresight
# SDK at runtime, not embedded here.
#
# Requirements: python3.

set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DRY_RUN=0
UNINSTALL=0
MCP_URL="${FORESIGHT_MCP_URL:-http://127.0.0.1:8764/mcp}"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)   DRY_RUN=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --url)       shift; MCP_URL="${1:?--url requires a value}" ;;
    --url=*)     MCP_URL="${1#--url=}" ;;
    -h|--help)   sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

SMELT_CONFIG="${SMELT_CONFIG:-$HOME/.config/smelt/init.lua}"

C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_RESET=$'\033[0m'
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

if [ "$UNINSTALL" -eq 0 ]; then
  if command -v curl >/dev/null 2>&1 && curl -sf -m 3 "${MCP_URL%/mcp}/health" >/dev/null 2>&1; then
    _ok "Foresight server reachable at ${MCP_URL}"
  else
    _warn "Foresight server not reachable at ${MCP_URL%/mcp}/health"
    _info "Config will still be written; tools activate once the server is up."
  fi
fi

export SMELT_CONFIG
if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] remove foresight block from %s\n" "$SMELT_CONFIG"
  else
    python3 "$PLUGIN_DIR/install_support.py" uninstall
  fi
else
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] insert foresight MCP block into %s\n" "$SMELT_CONFIG"
  else
    MCP_URL="$MCP_URL" python3 "$PLUGIN_DIR/install_support.py" install
  fi
fi

echo
if [ "$UNINSTALL" -eq 1 ]; then
  _ok "Done. Foresight was uninstalled from Smelt."
  _info "Left ~/.config/foresight/credentials.env in place (may be shared with other plugins)."
else
  _ok "Done. Foresight memory is wired into Smelt."
  _info "Restart Smelt to load the MCP server."
fi
