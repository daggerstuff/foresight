#!/usr/bin/env python3
"""Config-writing helpers for plugins/ohmypi/install.sh (credentials only)."""

import os
import pathlib
import re
import sys


def write_credentials() -> None:
    p = pathlib.Path(os.environ["CREDS_FILE"])
    updates = {}
    if os.environ.get("API_KEY"):
        updates["FORESIGHT_API_KEY"] = os.environ["API_KEY"]
    if os.environ.get("IDENTITY"):
        updates["FORESIGHT_IDENTITY"] = os.environ["IDENTITY"]
    if os.environ.get("MCP_URL"):
        updates["FORESIGHT_MCP_URL"] = os.environ["MCP_URL"]

    lines = []
    seen = set()
    if p.exists():
        for line in p.read_text().splitlines():
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if m and m.group(1) in updates:
                lines.append(f"{m.group(1)}={updates[m.group(1)]}")
                seen.add(m.group(1))
            else:
                lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            lines.append(f"{k}={v}")
    p.write_text("\n".join(lines).rstrip() + "\n")
    os.chmod(p, 0o600)


COMMANDS = {
    "credentials": write_credentials,
}


if __name__ == "__main__":
    COMMANDS[sys.argv[1]]()
