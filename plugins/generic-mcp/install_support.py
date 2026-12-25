#!/usr/bin/env python3
"""Config generator for the generic-mcp Foresight plugin (FOR-84).

Emits a Foresight MCP server snippet for any MCP-capable client that does not
ship a native plugin, so you can drop the server into `~/.cursor/mcp.json`,
`~/.codex/config.toml`, `~/.config/goose/config.yaml`, or a custom `.mcp.json`
without hand-writing the entry.

Formats (--format):
  json    streamable-HTTP `mcpServers` entry (Claude Code / Cursor / custom
          `.mcp.json` style)
  toml    Codex `config.toml` `[mcp_servers.foresight]` table
  yaml    Goose `config.yaml` `extensions` block (streamable_http)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

TEMPLATES = Path(__file__).parent / "templates"

FORMATS = ("json", "toml", "yaml")


def _render(format_name: str, mcp_url: str, api_key: str) -> str:
    headers = {}
    if api_key:
        headers = {"Authorization": f"Bearer {api_key}"}

    if format_name == "json":
        txt = (TEMPLATES / "foresight.mcp.json").read_text(encoding="utf-8")
        headers_src = (
            f'{{\n        "Authorization": "Bearer {api_key}"\n      }}' if headers else "{}"
        )
        return txt.replace("{MCP_URL}", mcp_url).replace("{HEADERS}", headers_src)

    if format_name == "toml":
        txt = (TEMPLATES / "codex.toml").read_text(encoding="utf-8")
        http_headers = ""
        if headers:
            http_headers = (
                "[mcp_servers.foresight.http_headers]\n"
                f'Authorization = "Bearer {api_key}"\n'
            )
        return txt.replace("{MCP_URL}", mcp_url).replace("{HTTP_HEADERS}", http_headers)

    # yaml
    txt = (TEMPLATES / "goose.yaml").read_text(encoding="utf-8")
    headers_src = f'{{"Authorization": "Bearer {api_key}"}}' if headers else "{}"
    return txt.replace("{MCP_URL}", mcp_url).replace("{HEADERS}", headers_src)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="generic-mcp", description=__doc__)
    parser.add_argument(
        "--format",
        choices=FORMATS,
        default="json",
        help="Output format (default: json)",
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8764/mcp",
        help="Foresight MCP endpoint (default: http://127.0.0.1:8764/mcp)",
    )
    parser.add_argument(
        "--api-key",
        default="",
        help="Bearer token for remote,authenticated servers (optional)",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Write to this file instead of stdout",
    )
    args = parser.parse_args(argv)

    text = _render(args.format, args.url, args.api_key)

    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        sys.stdout.write(f"Wrote {args.format} MCP snippet to {args.out}\n")
    else:
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
