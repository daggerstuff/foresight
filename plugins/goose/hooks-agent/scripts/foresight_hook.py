#!/usr/bin/env python3
"""Goose hook for automatic Foresight capture.

Wired as a Goose Hooks plugin (see hooks/hooks.json). It:
- captures the user prompt in-flight on UserPromptSubmit
- captures the final assistant message on SessionEnd/Stop

The hook is fail-safe: a down/absent server never breaks the goose session.
The standalone SDK is copied next to this file by the plugin installer.
"""

import importlib
import os
import sys
from contextlib import suppress

DEFAULT_SESSION_ID = "goose-session"


def load_plugin_sdk():
    """Import the shared Foresight plugin SDK (FOR-69).

    Installed layout: install.sh copies foresight_plugin_sdk.py next to this
    hook. Repo layout: plugins/sdk/python/. A missing SDK must never break the
    host session — callers fall back to the inline handling below.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (here, os.path.join(here, "..", "..", "..", "sdk", "python")):
        if os.path.isdir(candidate) and candidate not in sys.path:
            sys.path.insert(0, candidate)
    return importlib.import_module("foresight_plugin_sdk")


try:
    _sdk = load_plugin_sdk()
except Exception:
    _sdk = None


def _client():
    if _sdk is None:
        return None
    return _sdk.ForesightClient.from_env()


def _msg_text(message):
    """Extract text from a goose chat message dict (flexible content shape)."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content") or message.get("text") or ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return ""


def _session_id(data):
    for key in ("session_id", "sessionId", "sessionID"):
        value = data.get(key)
        if value:
            return str(value)
    return DEFAULT_SESSION_ID


RECALL_BLOCK_START = "[FORESIGHT CONTINUITY CONTEXT]"
RECALL_BLOCK_END = "[/FORESIGHT CONTINUITY CONTEXT]"


def _inject_and_emit(text, client):
    """Recall continuity context for the prompt and surface the benefit marker.

    Fail-safe like the rest of the hook: a down/absent server makes the SDK
    return None and nothing is written, so goose's session is never disturbed.
    """
    if client is None or not text.strip():
        return
    try:
        recall = client.inject_context(text[:8000])
    except Exception:
        return
    if recall and recall.strip():
        sys.stdout.write(
            "\n".join(
                (RECALL_BLOCK_START, recall.strip(), RECALL_BLOCK_END)
            )
            + "\n"
        )


def handle_user_prompt_submit(data, client):
    """Capture the user prompt in-flight and inject continuity context."""
    if client is None:
        return
    text = str(data.get("message") or data.get("text") or data.get("prompt") or "")
    if not text.strip():
        return
    with suppress(Exception):
        client.capture_text(text[:4000], _session_id(data))
    _inject_and_emit(text, client)


def handle_session_end(data, client):
    """Capture the final assistant message when a session ends / stops."""
    if client is None:
        return
    text = str(data.get("last_assistant_message") or data.get("message") or "")
    if not text.strip():
        # Fall back to a messages array if present.
        messages = data.get("messages") or []
        texts = [x for x in (_msg_text(m) for m in messages) if x]
        if texts:
            text = "\n".join(texts)
    if not text.strip():
        return
    with suppress(Exception):
        client.capture_transcript(
            _session_id(data),
            [{"role": "assistant", "content": text[:12000]}],
        )


def main(argv=None):
    args = sys.argv if argv is None else argv
    action = args[1] if len(args) > 1 else ""
    data = _sdk.read_hook_input() if _sdk is not None else {}
    event = str(data.get("event") or action or "").lower()
    client = _client()
    if "prompt" in event:
        handle_user_prompt_submit(data, client)
    elif event in ("session-end", "sessionend", "stop", "end", "session_shutdown"):
        handle_session_end(data, client)
    # Exit 0 with no stdout: goose treats empty output as "allow".
    return 0


if __name__ == "__main__":
    sys.exit(main())
