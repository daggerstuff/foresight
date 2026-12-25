#!/usr/bin/env bash
# Foresight generic-mcp config generator (FOR-84) — emits a Foresight MCP
# server snippet for any MCP-capable client that does not ship a native plugin.
#
# Usage:
#   bash plugins/generic-mcp/install.sh                      # print json snippet to stdout
#   bash plugins/generic-mcp/install.sh --format toml        # Codex config.toml block
#   bash plugins/generic-mcp/install.sh --format yaml        # Goose config.yaml block
#   bash plugins/generic-mcp/install.sh --url URL            # override MCP endpoint
#   bash plugins/generic-mcp/install.sh --api-key KEY        # Bearer token for remote servers
#   bash plugins/generic-mcp/install.sh --out FILE           # write snippet to FILE
#   bash plugins/generic-mcp/install.sh --dry-run            # show what would be written
#   bash plugins/generic-mcp/install.sh --uninstall          # remove a FILE written via --out
#
# Env equivalents: FORESIGHT_MCP_URL, FORESIGHT_API_KEY.
#
# Requirements: python3.

set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DRY_RUN=0
UNINSTALL=0
FORMAT="json"
MCP_URL="${FORESIGHT_MCP_URL:-http://127.0.0.1:8764/mcp}"
API_KEY="${FORESIGHT_API_KEY:-}"
OUT_FILE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)    DRY_RUN=1 ;;
    --uninstall)  UNINSTALL=1 ;;
    --format)     shift; FORMAT="${1:?--format requires json|toml|yaml}" ;;
    --format=*)   FORMAT="${1#--format=}" ;;
    --url)        shift; MCP_URL="${1:?--url requires a value}" ;;
    --url=*)      MCP_URL="${1#--url=}" ;;
    --api-key)    shift; API_KEY="${1:?--api-key requires a value}" ;;
    --api-key=*)  API_KEY="${1#--api-key=}" ;;
    --out)        shift; OUT_FILE="${1:?--out requires a path}" ;;
    --out=*)      OUT_FILE="${1#--out=}" ;;
    -h|--help)    sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

case "$FORMAT" in
  json|toml|yaml) ;;
  *) echo "Unknown format: $FORMAT (expected json|toml|yaml)" >&2; exit 2 ;;
esac

if [ "$UNINSTALL" -eq 1 ]; then
  if [ -z "$OUT_FILE" ]; then
    echo "Uninstall needs --out FILE to know which generated snippet to remove." >&2
    exit 2
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    printf "  [dry-run] remove generated snippet %s\n" "$OUT_FILE"
  elif [ -f "$OUT_FILE" ]; then
    rm -f "$OUT_FILE"
    echo "Removed generated snippet $OUT_FILE"
  else
    echo "Nothing to remove: $OUT_FILE does not exist"
  fi
  exit 0
fi

command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 1; }

if [ "$DRY_RUN" -eq 1 ]; then
  printf "  [dry-run] would generate %s MCP snippet (url=%s, out=%s)\n" \
    "$FORMAT" "$MCP_URL" "${OUT_FILE:-stdout}"
  exit 0
fi

if [ -n "$OUT_FILE" ]; then
  MCP_URL="$MCP_URL" API_KEY="$API_KEY" \
    python3 "$PLUGIN_DIR/install_support.py" --format "$FORMAT" --url "$MCP_URL" \
    --api-key "$API_KEY" --out "$OUT_FILE"
else
  MCP_URL="$MCP_URL" API_KEY="$API_KEY" \
    python3 "$PLUGIN_DIR/install_support.py" --format "$FORMAT" --url "$MCP_URL" \
    --api-key "$API_KEY"
fi
