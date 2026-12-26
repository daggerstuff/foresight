#!/usr/bin/env python3
"""Install/uninstall helper for the Goose Foresight plugin.

Edits the Goose YAML config (default `~/.config/goose/config.yaml`, override with
$GOOSE_CONFIG) to register the Foresight MCP server as a `streamable_http`
extension. Idempotent: never adds the extension twice, never touches other
extensions or root settings.
"""

import os
import shutil
import sys

EXT_NAME = "foresight"
MIN_ARGS = 2

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
AGENTS_PLUGINS_DIR = os.path.join(os.path.expanduser("~"), ".agents", "plugins")
HOOKS_DEST = os.path.join(AGENTS_PLUGINS_DIR, "foresight")
GUARDRAILS_PATH = os.path.join(os.path.expanduser("~"), ".config", "goose", "foresight-guardrails.txt")
ENVIRON_D_DIR = os.path.join(os.path.expanduser("~"), ".config", "environment.d")
ENVIRON_D_FILE = os.path.join(ENVIRON_D_DIR, "foresight.conf")
PROFILE = os.path.join(os.path.expanduser("~"), ".profile")

GUARDRAILS_CONTENT = """## Foresight Persistent Memory (Goose)
You have access to the Foresight persistent memory system (MCP server `foresight`).
1. Apply any [FORESIGHT CONTINUITY CONTEXT] memories and standing preferences injected above
   naturally.
2. At the start of new tasks, on topic shifts, or before non-trivial planning/coding, call
   `inject_context` with the current subject.
3. Continuous in-flight capture: store key decisions, bug fixes, operational findings, and user
   preferences immediately via `capture_in_flight_memory` or `manage_memories`.
4. When the user states a preference or makes a decision, persist it immediately via
   `manage_context_blocks` or `manage_memories`.
"""

# A hand-rolled minimal YAML emitter/parser for the small subset goose uses.
# We intentionally avoid a yaml dependency so this installs on any box.


def _quote(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if s.lower() in ("true", "false", "null", "yes", "no", "on", "off"):
        return f'"{s}"'
    if s == "" or any(c in s for c in ":#{}[]&*!|>'\"%@`"):
        return f'"{s}"'
    return s


def _emit_ext(mcp_url):
    return (
        "  foresight:\n"
        "    type: streamable_http\n"
        "    name: foresight\n"
        "    enabled: true\n"
        f'    uri: "{mcp_url}"\n'
        "    headers: {}\n"
        "    env_keys: []\n"
        "    envs: {}\n"
        "    timeout: 300\n"
    )


def config_path():
    return os.environ.get("GOOSE_CONFIG", os.path.expanduser("~/.config/goose/config.yaml"))


def _split_sections(content):
    """Split YAML into (preamble, rest) at the top-level `extensions:` key."""
    lines = content.splitlines(keepends=True)
    # Find a line whose first non-space char is the section, at indent 0.
    for i, line in enumerate(lines):
        stripped = line.strip()
        # Top-level `extensions:` only: not `extensions-*`, not indented.
        if stripped.startswith("extensions:") and not stripped.startswith("extensions-") and not line[:1].isspace():
            return lines[:i], lines[i:]
    return lines, None


def do_install(mcp_url):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("extensions:\n" + _emit_ext(mcp_url))
        sys.stdout.write(f"  ✓ Created {path} with foresight extension\n")
        do_install_hooks()
        return

    with open(path, encoding="utf-8") as fh:
        content = fh.read()

    if "name: foresight" in content and "type: streamable_http" in content:
        sys.stdout.write(f"  · foresight extension already in {path} (skipping)\n")
        do_install_hooks()
        return

    preamble, rest = _split_sections(content)
    if rest is None:
        # no extensions section yet
        new = "".join(preamble).rstrip() + "\n\nextensions:\n" + _emit_ext(mcp_url)
    else:
        # insert into existing extensions section: preserve the header, put our
        # block right after it, then keep the rest.
        new = "".join(preamble) + "extensions:\n" + _emit_ext(mcp_url) + _drop_first_line("".join(rest))

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    sys.stdout.write(f"  ✓ Registered foresight extension in {path}\n")
    do_install_hooks()


def _drop_first_line(text):
    lines = text.splitlines(keepends=True)
    # drop the "extensions:" header (first line)
    return "".join(lines[1:])


def do_uninstall():
    path = config_path()
    do_uninstall_hooks()
    if not os.path.exists(path):
        sys.stdout.write(f"  · no goose config at {path}\n")
        return
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    if "name: foresight" not in content:
        sys.stdout.write(f"  · foresight extension not present in {path}\n")
        return
    lines = content.splitlines(keepends=True)
    out = []
    i = 0
    # Remove the "  foresight:" block (must be indented under extensions:).
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("foresight:") and not stripped.startswith("foresight-") and line[:1].isspace():
            indent = len(line) - len(line.lstrip())
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if nxt.strip() == "":
                    j += 1
                    continue
                if nxt[:1].isspace() and (len(nxt) - len(nxt.lstrip())) > indent:
                    j += 1
                    continue
                break
            i = j
            continue
        out.append(line)
        i += 1
    new = "".join(out)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    sys.stdout.write(f"  ✓ Removed foresight extension from {path}\n")


def _copy_tree(src, dst):
    if not os.path.isdir(src):
        return False
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    return True


def _set_env_line(path, line):
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return True
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    if line in content:
        return False
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n" + line + "\n")
    return True


def _remove_env_line(path, line):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    kept = [ln for ln in lines if line not in ln]
    if len(kept) == len(lines):
        return
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(kept)


def do_install_hooks():
    src = os.path.join(PLUGIN_DIR, "hooks-agent")
    if not os.path.isdir(src):
        sys.stdout.write("  · hooks-agent dir missing; skipping hooks install\n")
        return
    _copy_tree(src, HOOKS_DEST)
    sdk_src = os.path.join(PLUGIN_DIR, "..", "sdk", "python", "foresight_plugin_sdk.py")
    if os.path.exists(sdk_src):
        scripts = os.path.join(HOOKS_DEST, "scripts")
        os.makedirs(scripts, exist_ok=True)
        shutil.copy2(sdk_src, os.path.join(scripts, "foresight_plugin_sdk.py"))
    os.makedirs(os.path.dirname(GUARDRAILS_PATH), exist_ok=True)
    if not os.path.exists(GUARDRAILS_PATH):
        with open(GUARDRAILS_PATH, "w", encoding="utf-8") as fh:
            fh.write(GUARDRAILS_CONTENT)
    _set_env_line(PROFILE, 'export GOOSE_MOIM_MESSAGE_FILE="$HOME/.config/goose/foresight-guardrails.txt"')
    os.makedirs(ENVIRON_D_DIR, exist_ok=True)
    _set_env_line(ENVIRON_D_FILE, "GOOSE_MOIM_MESSAGE_FILE=$HOME/.config/goose/foresight-guardrails.txt")
    sys.stdout.write("  ✓ Installed goose hooks plugin + MOIM guardrails\n")


def do_uninstall_hooks():
    if os.path.exists(HOOKS_DEST):
        shutil.rmtree(HOOKS_DEST)
    if os.path.exists(GUARDRAILS_PATH):
        os.remove(GUARDRAILS_PATH)
    _remove_env_line(PROFILE, "GOOSE_MOIM_MESSAGE_FILE")
    _remove_env_line(ENVIRON_D_FILE, "GOOSE_MOIM_MESSAGE_FILE")
    sys.stdout.write("  ✓ Removed goose hooks plugin + MOIM env\n")


def main():
    if len(sys.argv) < MIN_ARGS:
        sys.stderr.write("usage: install_support.py install|uninstall\n")
        return 2
    action = sys.argv[1]
    if action == "install":
        url = os.environ.get("MCP_URL", "http://127.0.0.1:8764/mcp")
        do_install(url)
    elif action == "uninstall":
        do_uninstall()
    else:
        sys.stderr.write(f"unknown action: {action}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
