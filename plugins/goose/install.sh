#!/usr/bin/env bash
# Foresight plugin installer — wires Foresight into Goose.
#
# Usage:
#   bash plugins/goose/install.sh                 # install
#   bash plugins/goose/install.sh --url URL       # override MCP endpoint
#   bash plugins/goose/install.sh --dry-run       # preview changes
#   bash plugins/goose/install.sh --uninstall     # remove the foresight extension
#
# Env equivalent: FORESIGHT_MCP_URL. Credentials live in
# ~/.config/foresight/credentials.env and are read by the Foresight side at
# runtime; goose reads the server URL from this config only.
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

GOOSE_CONFIG="${GOOSE_CONFIG:-$HOME/.config/goose/config.yaml}"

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

export GOOSE_CONFIG
if [ "$UNINSTALL" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] remove foresight extension from %s\n" "$GOOSE_CONFIG"
  else
    python3 "$PLUGIN_DIR/install_support.py" uninstall
  fi
else
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] insert foresight extension into %s\n" "$GOOSE_CONFIG"
  else
    MCP_URL="$MCP_URL" python3 "$PLUGIN_DIR/install_support.py" install
  fi
fi

echo
if [ "$UNINSTALL" -eq 1 ]; then
  _ok "Done. Foresight was uninstalled from Goose."
  _info "Left ~/.config/foresight/credentials.env in place (may be shared with other plugins)."
else
  _ok "Done. Foresight memory is wired into Goose."
  _info "Restart goose to load the extension."
fi
