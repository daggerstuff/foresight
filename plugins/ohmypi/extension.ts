declare const process: {
  env: Record<string, string | undefined>
}

import { readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const DEFAULT_BASE_URL = 'http://127.0.0.1:8764'
const MCP_PROTOCOL_VERSION = '2026-07-28'
const REQUEST_TIMEOUT_MS = 12000
const RECALL_BLOCK_START = '[FORESIGHT CONTINUITY CONTEXT]'
const RECALL_BLOCK_END = '[/FORESIGHT CONTINUITY CONTEXT]'
const PLUGIN_ID = 'ohmypi'
const SURFACE = 'ohmypi'

// --- Credentials & transport ------------------------------------------------

function parseEnvFile(contents: string): Record<string, string> {
  const values: Record<string, string> = {}
  for (const rawLine of contents.split('\n')) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#') || !line.includes('=')) continue
    const eq = line.indexOf('=')
    const key = line.slice(0, eq).trim()
    const value = line
      .slice(eq + 1)
      .trim()
      .replace(/^["']|["']$/g, '')
    values[key] = value
  }
  return values
}

interface OmpCredentials {
  baseUrl: string
  apiKey: string
  lane: string
}

function loadCredentials(): OmpCredentials {
  const configHome =
    process.env.XDG_CONFIG_HOME || join(process.env.HOME || homedir(), '.config')
  let file: Record<string, string> = {}
  try {
    file = parseEnvFile(
      readFileSync(join(configHome, 'foresight', 'credentials.env'), 'utf8'),
    )
  } catch {
    file = {}
  }
  const pick = (name: string): string => {
    const envValue = (process.env[name] ?? '').trim()
    if (envValue) return envValue
    return (file[name] ?? '').trim()
  }
  const identity = pick('FORESIGHT_IDENTITY')
  const userId = pick('FORESIGHT_USER_ID')
  return {
    baseUrl: (
      pick('FORESIGHT_MCP_URL') ||
      pick('FORESIGHT_URL') ||
      DEFAULT_BASE_URL
    ).replace(/\/mcp\/?$/, ''),
    apiKey: pick('FORESIGHT_API_KEY'),
    lane: userId || (identity ? identity.split('@', 1)[0] : ''),
  }
}

function restUrl(baseUrl: string, path: string): string {
  const trimmed = baseUrl.replace(/\/+$/, '')
  const restRoot = trimmed.endsWith('/mcp')
    ? trimmed.slice(0, -'/mcp'.length)
    : trimmed
  return `${restRoot}${path}`
}

function mcpUrl(baseUrl: string): string {
  const trimmed = baseUrl.replace(/\/+$/, '')
  return trimmed.endsWith('/mcp') ? trimmed : `${trimmed}/mcp`
}

function authHeaders(creds: OmpCredentials): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (creds.apiKey) headers.Authorization = `Bearer ${creds.apiKey}`
  if (creds.lane) headers['X-User-Id'] = creds.lane
  return headers
}

// --- Secret scrubbing (FOR-46) ----------------------------------------------

const SECRET_PATTERNS: Array<[RegExp, string]> = [
  [/-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----/g, '[REDACTED-SECRET]'],
  [/\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b/g, '[REDACTED-SECRET]'],
  [/\bsk-ant-[A-Za-z0-9_-]{20,}\b/g, '[REDACTED-SECRET]'],
  [/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b/g, '[REDACTED-SECRET]'],
  [/\bAKIA[0-9A-Z]{16}\b/g, '[REDACTED-SECRET]'],
  [/\bBearer\s+[A-Za-z0-9_.-]{20,}\b/g, '[REDACTED-SECRET]'],
  [
    /(?<![A-Za-z0-9])(?:api_key|apikey|client_secret|auth_token)["']?\s*[:=]\s*(?:"[^"]{8,}"|'[^']{8,}'|[A-Za-z0-9_\-./+=]{16,})/gi,
    '[REDACTED-SECRET]',
  ],
]

function scrubSecrets(text: string): string {
  if (typeof text !== 'string') return text
  let out = text
  for (const [pattern, replacement] of SECRET_PATTERNS) {
    out = out.replace(pattern, replacement)
  }
  return out
}

interface InjectResponse {
  formatted?: string
  memories?: unknown[]
  top_score?: number
}

interface OmpContext {
  sessionId?: string
  session?: { id?: string }
  messages?: unknown[]
  injectContext?: (text: string) => void
  appendSystemPrompt?: (text: string) => void
}

interface OmpAgentEndEvent {
  messages?: unknown[]
}

interface OmpPluginApi {
  on(
    event: 'agent_start',
    handler: (_event: unknown, ctx: OmpContext) => Promise<void> | void,
  ): void
  on(
    event: 'agent_end',
    handler: (event: OmpAgentEndEvent, ctx: OmpContext) => Promise<void> | void,
  ): void
  on(event: string, handler: (...args: unknown[]) => Promise<void> | void): void
}

async function postJson<T = unknown>(
  url: string,
  payload: unknown,
  creds: OmpCredentials,
  timeoutMs = REQUEST_TIMEOUT_MS,
  extraHeaders: Record<string, string> = {},
): Promise<T | null> {
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: { ...authHeaders(creds), ...extraHeaders },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(timeoutMs),
    })
    if (!response.ok) {
      return null
    }
    return (await response.json()) as T
  } catch {
    return null
  }
}

async function trackEvent(
  creds: OmpCredentials,
  event: string,
  fields?: Record<string, string | number | boolean>,
  latencyMs?: number,
): Promise<void> {
  const payload: Record<string, unknown> = {
    event,
    plugin: PLUGIN_ID,
    surface: SURFACE,
  }
  if (typeof latencyMs === 'number') payload.latency_ms = latencyMs
  if (fields) payload.fields = fields
  await postJson(
    restUrl(creds.baseUrl, '/ui/api/telemetry/event'),
    payload,
    creds,
    2000,
  )
}

function messageText(message: unknown): string {
  if (typeof message === 'string') return message
  if (!message || typeof message !== 'object') return ''
  const record = message as Record<string, unknown>
  if (typeof record.content === 'string') return record.content
  if (Array.isArray(record.content)) {
    return record.content
      .map((part) => {
        if (typeof part === 'string') return part
        if (part && typeof part === 'object') {
          const text = (part as Record<string, unknown>).text
          if (typeof text === 'string') return text
        }
        return ''
      })
      .filter(Boolean)
      .join('\n')
  }
  return ''
}

export default function foresightOmpPlugin(pi: OmpPluginApi) {
  const creds = loadCredentials()

  // 1. When agent starts, retrieve and inject relevant context
  pi.on('agent_start', async (_event: unknown, ctx: OmpContext) => {
    const started = Date.now()
    try {
      const res = await postJson<InjectResponse>(
        restUrl(creds.baseUrl, '/ui/api/inject'),
        { text: 'active session goals and user preferences' },
        creds,
      )
      if (res?.formatted) {
        const block = `${RECALL_BLOCK_START}\n${res.formatted}\n${RECALL_BLOCK_END}`
        if (ctx) {
          if (typeof ctx.injectContext === 'function') {
            ctx.injectContext(block)
          } else if (typeof ctx.appendSystemPrompt === 'function') {
            ctx.appendSystemPrompt(block)
          }
        }
        void trackEvent(
          creds,
          'recall.injected',
          {
            memories_injected: Array.isArray(res.memories)
              ? res.memories.length
              : 0,
            top_score: typeof res.top_score === 'number' ? res.top_score : 0,
            gated: false,
          },
          Date.now() - started,
        )
      } else {
        void trackEvent(creds, 'recall.empty', undefined, Date.now() - started)
      }
    } catch {
      // Non-blocking failure tolerance
    }
  })

  // 2. When agent finishes, asynchronously process transcript for memory capture
  pi.on('agent_end', async (event: OmpAgentEndEvent, ctx: OmpContext) => {
    try {
      const sessionId = ctx?.sessionId ?? ctx?.session?.id ?? 'omp-session'
      const messages = ctx?.messages ?? event?.messages ?? []
      if (messages.length > 0) {
        const cleaned = messages.slice(-10).map((message) => {
          const text = messageText(message)
          return text
            ? { role: 'user', content: scrubSecrets(text).slice(0, 4000) }
            : message
        })
        const ok = await postJson(
          mcpUrl(creds.baseUrl),
          {
            jsonrpc: '2.0',
            id: Date.now(),
            method: 'tools/call',
            params: {
              name: 'process_session_transcript',
              arguments: {
                params: {
                  session_id: sessionId,
                  messages: cleaned,
                  ...(creds.lane ? { user_id: creds.lane } : {}),
                },
              },
              _meta: {
                'io.modelcontextprotocol/protocolVersion':
                  MCP_PROTOCOL_VERSION,
                'io.modelcontextprotocol/clientCapabilities': {},
                ...(creds.apiKey ? { api_key: creds.apiKey } : {}),
              },
            },
          },
          creds,
          12000,
          { 'Mcp-Name': 'process_session_transcript' },
        )
        if (ok !== null) {
          void trackEvent(creds, 'capture.stored', {
            items_stored: 1,
            kinds: 'session-end',
          })
        }
      }
    } catch {
      // Non-blocking fire-and-forget
    }
  })
}
