# Foresight agent plugins

Native integrations that wire Foresight memory into coding agents. Every plugin
directory ships a `foresight.plugin.json` manifest describing what it installs,
which agent targets it supports, which Foresight capabilities it requires, and
how to install/uninstall it.

## The manifest contract

`foresight.plugin.json` (specVersion 1) is validated by
`foresight/plugin_manifest.py`. The canonical JSON Schema is
[`manifest.schema.json`](manifest.schema.json) — regenerate it with:

```bash
uv run python -m foresight.plugin_manifest --write-schema plugins/manifest.schema.json
```

Validate everything under `plugins/`:

```bash
uv run python -m foresight.plugin_manifest plugins/
```

### Required fields

| Field | Meaning |
| --- | --- |
| `specVersion` | Contract version; currently only `1`. |
| `id` | Stable slug (`^[a-z0-9][a-z0-9-]*$`), e.g. `claude`. |
| `name`, `version` | Human name + plugin semver (independent of server version). |
| `targets` | Agent surfaces this plugin loads in (see matrix below). |
| `surfaces` | Capability surfaces implemented: `mcp`, `rest`, `hooks`, `skills`, `rules`, `extension`, `provider`, `status-ui`. |
| `requires.foresight` | Server version constraint, e.g. `">=0.19.0"`. |
| `requires.transports` | `http`, `stdio`, `sse` — subset of what the plugin can speak. |
| `requires.capabilities` | Foresight capabilities used: `context.inject`, `context-blocks`, `capture.transcript`, `capture.in-flight`, `memory.search`, `memory.store`, `memory.update`, `memory.delete`, `memory.reflect`, `profile.read`, `profile.write`, `status.health`, `status.doctor`, `documents.ingest`, `temporal.query`, `curation.manage`, `telemetry.gating`. |

### Optional fields

- `artifacts[]` — every file the plugin installs: `type` (`config`, `hook`,
  `skill`, `rule`, `extension`, `provider`, `cli`, `docs`, `native-manifest`,
  `source`), `path`, optional `source`, optional `surface`, per-`targets`
  overrides, and `description`.
  - `path` is **plugin-directory-relative**: `hooks/foresight_hook.py` resolves
    to `plugins/<id>/hooks/foresight_hook.py`, not `plugins/<id>/plugins/<id>/…`.
  - `source` is **repository-root-relative** and only names where a file is
    installed *from* when it lives outside the plugin directory, e.g.
    `plugins/sdk/python/foresight_plugin_sdk.py`. Omit it for files that live
    inside the plugin directory.
  - Both reject absolute paths (`/etc/passwd`, `C:\\x`), a leading `~`, and any
    `..` segment; the loader and `manifest.schema.json` enforce the same rules.
- `credentials` — **references only**: `envFile` (e.g.
  `~/.config/foresight/credentials.env`, mode 600) and `keys` (env var names).
  Never embed secrets.
- `install` / `uninstall` — `command` (run from the plugin directory) or
  `notes` for hosts that install through a UI; `install` needs one of the two.
  Optional `dryRunFlag` previews the install.
- `author`, `license`, `homepage`, `repository`, `keywords`, `description`.

### Identity & lanes

- Local server default: `http://127.0.0.1:8764` (`/mcp` for MCP, `/ui/api/*`
  and REST routes for clients).
- Remote/hosted: `Authorization: Bearer <key>` plus `X-User-Id: <lane>`;
  OAuth-capable endpoints exist for web connectors (see
  `plugins/claude/CONNECTOR.md`).
- Tenant/user isolation is enforced server-side via contextvars; plugins must
  not pass tenant ids as loose arguments.

## Shared SDKs

Plugins should not hand-roll HTTP, credential loading, or hook payload
parsing — use the shared SDKs in `plugins/sdk/`:

- **`sdk/python/foresight_plugin_sdk.py`** — single-file stdlib SDK for
  Python hooks/providers. Installers copy it next to the hook (see
  `plugins/claude/install.sh`); hooks import it as a sibling with inline
  fallbacks. API + fail-safe contract: `sdk/python/README.md`.
- **`sdk/typescript/`** (`@foresight/plugin-sdk`) — TS SDK for JS/TS plugin
  targets; ships raw `.ts` like the MastraCode plugin. API + fail-safe
  contract: `sdk/typescript/README.md`.

Both resolve server discovery (`FORESIGHT_MCP_URL` → `FORESIGHT_URL` →
`FORESIGHT_MCP_URL`/`FORESIGHT_URL` in `~/.config/foresight/credentials.env` →
`http://127.0.0.1:8764`), credentials (`~/.config/foresight/credentials.env`,
mode 600, env-first precedence), and auth headers (Bearer + `X-User-Id`
lane). All high-level helpers are fail-safe: an unreachable server must
never break the host agent session.

Current consumers: `plugins/claude/hooks/foresight_hook.py` (Python) and
`plugins/mastracode/src/client.ts` (TypeScript re-export shim).

## Benefit markers & telemetry

How plugins show the user that Foresight helped — marker conventions,
telemetry event schema (`POST /ui/api/telemetry/event`), event catalog, and
privacy rules — is specified in [`telemetry/README.md`](telemetry/README.md)
with the JSON Schema at `telemetry/event.schema.json` and sample artifacts
in `telemetry/samples/`. SDK helpers: `track_event` / `trackEvent`.

## Capability matrix

Status: ✅ native plugin · 🔌 MCP/REST wiring only · 📋 planned (P-FOR-58) ·
— not applicable.

| Agent target | MCP | REST/hooks | Skills/rules | Extension/provider | Status UI | Transcript capture | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `claude-code` | ✅ `.mcp.json` | ✅ hooks + `flush` + `sessionstart` | ✅ `SKILL.md` | — | ✅ `status`/`doctor` | ✅ Stop/SessionEnd/PreCompact | `plugins/claude` |
| `claude-desktop` | ✅ stdio/http | — | — | — | — | — | same plugin, `--desktop` |
| `hermes` | — | ✅ REST | — | ✅ provider | ✅ `recall_status` + `doctor`/`flush` | ✅ sync_turn/pre_compress/session_end | `plugins/hermes` |
| `mastracode` | ✅ `/mcp` tools/call | ✅ REST | — | ✅ TS plugin | 📋 | ✅ processOutputResult | `plugins/mastracode` |
| `opencode` | ✅ | ✅ autoinject | — | ✅ JS plugin | — | ✅ turn capture | `plugins/opencode` |
| `copilot` | — | ✅ hooks | — | — | ✅ `status`/`doctor` | ✅ sessionEnd | `plugins/copilot` |
| `gemini-cli` / `antigravity` | ✅ | ✅ hooks + `flush` | ✅ `GEMINI.md` (gemini-cli) + rules/skills (antigravity) | — | ✅ `status`/`doctor` | ✅ gemini-cli SessionEnd/PreCompress; antigravity Stop | `plugins/gemini` |
| `codex` | ✅ `config.toml` | ✅ hooks + `flush` | ✅ `AGENTS.md` + skill | — | ✅ `status`/`doctor` | ✅ SessionEnd/PreCompact | `plugins/codex` |
| `omo` | ✅ `~/.omo/agent/mcp.json` | — | — | ✅ TS extension | — | ✅ agent_end | `plugins/omo` |
| `smelt` | ✅ `init.lua` (`smelt.mcp.register`) | — | — | — | — | — | `plugins/smelt` |
| `deepseek-harness` | 📋 | 📋 | 📋 | 📋 dsh-market | 📋 | 📋 | FOR-77 (pairs with FOR-29) |
| `pi` | 📋 | 📋 | 📋 | 📋 | — | 📋 | FOR-78 |
| `ohmypi` | ✅ | ✅ | — | ✅ TS extension | — | ✅ agent_end | `plugins/ohmypi` |
| `devin` | 📋 | 📋 | 📋 skills | 📋 | — | 📋 | FOR-81 |
| `cursor` | ✅ `~/.cursor/mcp.json` | — | ✅ rules (`~/.cursor/rules/foresight.md`) | — | — | — | `plugins/cursor` |
| `goose` | ✅ `~/.config/goose/config.yaml` (`streamable_http`) | ✅ hooks plugin (`~/.agents/plugins/foresight`) | ✅ `GOOSE_MOIM_MESSAGE_FILE` guardrails | — | — | ✅ UserPromptSubmit/SessionEnd/Stop | `plugins/goose` |
| `generic-mcp` | ✅ | — | — | — | — | — | any MCP client; config generator `plugins/generic-mcp` |
| `web` | — | ✅ hosted REST/OAuth | — | — | — | — | connector fallback `plugins/web` |

## Adding a plugin

1. Create `plugins/<agent>/` with the native artifacts the agent actually
   loads (manifest, hooks, skills, extension — not just config snippets).
2. Add `foresight.plugin.json` declaring `targets`, `surfaces`, `requires`,
   `artifacts`, `credentials`, `install`/`uninstall`.
3. `uv run python -m foresight.plugin_manifest plugins/<agent>` must pass.
4. Add/refresh the row in the capability matrix above.
5. Prove functional MCP/REST usage + a visible benefit marker in the
   conformance harness (FOR-71) before marking done.
