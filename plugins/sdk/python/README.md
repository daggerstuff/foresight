# Foresight plugin SDK — Python

Single-file, stdlib-only SDK for Python hook/provider targets (Claude
hooks, Hermes provider, DSH plugin, generic hooks). Version `0.1.0`
(`__version__`).

## Usage

The module is `foresight_plugin_sdk.py`. Two consumption patterns:

- **Installed plugins**: the installer copies this file next to the hook
  (see `plugins/claude/install.sh`); the hook imports it as a sibling.
- **Repo layout**: importable from `plugins/sdk/python/` — add that dir to
  `sys.path` or vendor the file.

```python
import foresight_plugin_sdk as sdk

client = sdk.ForesightClient.from_env()
import contextlib

prompt_text = "where did we leave the plugin manifest work?"
with contextlib.suppress(Exception):
    block = client.inject_context(prompt_text)
```

## What it provides

| Helper | Purpose |
| --- | --- |
| `resolve_credentials` / `Credentials` | env → `~/.config/foresight/credentials.env` resolution; `lane` derives `X-User-Id` from `FORESIGHT_IDENTITY` (`alice@acme` → `alice`) |
| `auth_headers` | `Content-Type` + `Authorization: Bearer` + `X-User-Id` |
| `post_json` | stdlib `http.client` POST (no redirect following); raises `ForesightHTTPError` (>=400) / `ForesightError` (transport, 3xx, invalid URL) |
| `read_hook_input` | stdin JSON hook payload → `dict` (`{}` on failure) |
| `parse_sse_result` / `mcp_result_text` | MCP `tools/call` response flattening |
| `ForesightClient` | `inject_context` (`/ui/api/inject`), `recall` (structured recall: formatted + counts/scores/latency), `health` (`/health`), `capture_text` (`/ui/api/capture`, returns `bool`), `capture_transcript` (`/session/transcript`, returns `bool`), `post_telemetry` (returns `bool`), `track_event` (`/ui/api/telemetry/event`, FOR-70), `flush_cache` (drain local cache → server), `call_tool` (MCP `/mcp`) |
| `scrub_secrets` / `scrub_messages` | credential/token/PEM scrubbing (FOR-46) shared by every Python hook/provider |
| `format_recall_marker` / `format_capture_marker` / `format_gated_marker` | one-line benefit markers (FOR-70) |
| `gating_enabled` / `gating_threshold` / `should_gate` | gated-recall decision helpers (FOR-1) |
| `first_text` / `prompt_text` / `session_id` / `message_text` / `transcript_tail` | host-payload dialect helpers |
| `cache_append` / `cache_recent` / `cache_pop` | local ephemeral hook cache (JSONL, TTL + size bounded) |

## Error contract

The low-level helpers raise and never return partial data:
`post_json` and `ForesightClient.post` raise `ForesightHTTPError` on a
`>= 400` status and `ForesightError` on transport failure, a `3xx` redirect
(the endpoint moved, and following it would repeat the body elsewhere), an
invalid URL, or a cleartext-HTTP request that would carry the API key off
loopback.

The high-level helpers are fail-safe: `inject_context` and `call_tool` return
`None` on transport or tool failure, and `capture_text`, `capture_transcript`
and `post_telemetry` suppress `ForesightError` and report their outcome as a
`bool` (`True` when the server accepted the POST, `False` otherwise). An
unreachable Foresight server therefore cannot break the host agent session,
and an exception handler is *not* a reliable way to detect a failed
high-level call — check the return value. Hook callers that
call the low-level helpers directly must wrap them in
`contextlib.suppress(Exception)`; see `plugins/claude/hooks/foresight_hook.py`
for the reference pattern (SDK import with inline fallbacks when the file
isn't installed).

## Server discovery

`FORESIGHT_MCP_URL` → `FORESIGHT_URL` → credentials file →
`http://127.0.0.1:8764`.

The first two are read from the process environment, then from
`~/.config/foresight/credentials.env`, which uses the same key names:

```ini
FORESIGHT_MCP_URL=https://foresight.example.com/mcp
FORESIGHT_URL=https://foresight.example.com
FORESIGHT_API_KEY=...
FORESIGHT_IDENTITY=alice@acme
```

The file holds the API key, so keep it private: the SDK ignores a file other
users can read. Run `chmod 600 ~/.config/foresight/credentials.env` after
creating it.

Remote/hosted deployments set `FORESIGHT_API_KEY` (Bearer) and
`FORESIGHT_IDENTITY`/`FORESIGHT_USER_ID` (lane).
