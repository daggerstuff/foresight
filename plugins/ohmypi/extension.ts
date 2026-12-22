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
  // Environment endpoint aliases win over saved file values.
  const envUrl =
    (process.env.FORESIGHT_MCP_URL ?? '').trim() ||
    (process.env.FORESIGHT_URL ?? '').trim()
  const fileUrl =
    (file.FORESIGHT_MCP_URL ?? '').trim() || (file.FORESIGHT_URL ?? '').trim()
  return {
    baseUrl: (envUrl || fileUrl || DEFAULT_BASE_URL).replace(/\/mcp\/?$/, ''),
    apiKey: pick('FORESIGHT_API_KEY'),
    lane: userId || (identity ? identity.split('@', 1)[0] : ''),
  }
}

function restUrl(baseUrl: string, path: string): string | null {
  try {
    const url = new URL(baseUrl)
    const root = url.pathname.replace(/\/+$/, '').replace(/\/mcp$/, '')
    url.pathname = `${root}${path}`
    url.hash = ''
    return url.toString()
  } catch {
    return null
  }
}

function mcpUrl(baseUrl: string): string | null {
  try {
    const url = new URL(baseUrl)
    const path = url.pathname.replace(/\/+$/, '')
    url.pathname = path.endsWith('/mcp') ? path : `${path}/mcp`
    url.hash = ''
    return url.toString()
  } catch {
    return null
  }
}

function isLoopbackHost(hostname: string): boolean {
  const host = hostname.replace(/^\[|\]$/g, '').toLowerCase()
  if (!host) return false
  if (host === 'localhost' || host.endsWith('.localhost')) return true
  return /^127(?:\.\d{1,3}){3}$/.test(host) || host === '::1'
}

function assertCredentialTransport(url: string, hasCredentials: boolean): void {
  if (!hasCredentials) return
  let parsed: URL
  try {
    parsed = new URL(url)
  } catch {
    throw new Error(`invalid Foresight URL: ${url}`)
  }
  if (parsed.protocol === 'https:') return
  if (parsed.protocol === 'http:' && isLoopbackHost(parsed.hostname)) return
  throw new Error(
    `refusing to send credentials over cleartext HTTP to ${parsed.hostname}`,
  )
}

function authHeaders(creds: OmpCredentials): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (creds.apiKey) headers.Authorization = `Bearer ${creds.apiKey}`
  if (creds.lane) headers['X-User-Id'] = creds.lane
  return headers
}

// --- Secret scrubbing (FOR-46) ----------------------------------------------

const SECRET_PATTERNS: Array<[RegExp, string]> = [
  [/-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)/g, '[REDACTED-SECRET]'],
  [/\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b/g, '[REDACTED-SECRET]'],
  [/\bsk-ant-[A-Za-z0-9_-]{20,}\b/g, '[REDACTED-SECRET]'],
  [/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b/g, '[REDACTED-SECRET]'],
  [/\bAKIA[0-9A-Z]{16}\b/g, '[REDACTED-SECRET]'],
  [/\bBearer\s+[A-Za-z0-9_.-]{20,}\b/g, '[REDACTED-SECRET]'],
  [
    /(?<![A-Za-z0-9])(?:api_key|apikey|client_secret|auth_token|password|passwd|pwd|token|secret)["']?\s*[:=]\s*(?:"[^"]{4,}"|'[^']{4,}'|[^\s"',;]{4,})/gi,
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
    event: 'before_agent_start',
    handler: (
      _event: unknown,
      ctx: OmpContext,
    ) => Promise<{ systemPrompt?: string[] } | void> | { systemPrompt?: string[] } | void,
  ): void
  on(
    event: 'agent_end',
    handler: (event: OmpAgentEndEvent, ctx: OmpContext) => Promise<void> | void,
  ): void
  on(event: string, handler: (...args: unknown[]) => Promise<void> | void): void
}

function parseSseOrJson<T>(body: string): T | null {
  if (!body) return null
  try {
    return JSON.parse(body) as T
  } catch {
    // Fall through to SSE framing
  }
  let data: string[] = []
  const frames: string[] = []
  const flush = () => {
    if (data.length) {
      frames.push(data.join(String.fromCharCode(10)))
      data = []
    }
  }
  for (const rawLine of body.split(String.fromCharCode(10))) {
    const line = rawLine.replace(/\r$/, '')
    if (!line) {
      flush()
      continue
    }
    if (line.startsWith(':')) continue
    if (line.startsWith('data:')) {
      const value = line.slice('data:'.length)
      data.push(value.startsWith(' ') ? value.slice(1) : value)
    }
  }
  flush()
  let fallback: T | null = null
  for (const frame of frames) {
    try {
      const parsed = JSON.parse(frame) as T
      if (parsed && typeof parsed === 'object') {
        const rec = parsed as Record<string, unknown>
        if ('result' in rec || 'error' in rec) return parsed
        if (fallback === null) fallback = parsed
      }
    } catch {
      // ignore malformed frame
    }
  }
  return fallback
}

async function postJson<T = unknown>(
  url: string | null,
  payload: unknown,
  creds: OmpCredentials,
  timeoutMs = REQUEST_TIMEOUT_MS,
  extraHeaders: Record<string, string> = {},
): Promise<T | null> {
  try {
    if (!url) return null
    assertCredentialTransport(url, Boolean(creds.apiKey))
    const response = await fetch(url, {
      method: 'POST',
      headers: { ...authHeaders(creds), ...extraHeaders },
      body: JSON.stringify(payload),
      redirect: 'error',
      signal: AbortSignal.timeout(timeoutMs),
    })
    if (!response.ok) {
      return null
    }
    return parseSseOrJson<T>(await response.text())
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

  // 1. Before the agent starts a turn, retrieve and inject relevant context.
  // `before_agent_start` can return a system prompt extension; `agent_start` is
  // notification-only and cannot alter the prompt. The returned `systemPrompt`
  // REPLACES the host's prompt, so preserve the incoming prompt and append.
  pi.on('before_agent_start', async (event: unknown, ctx: OmpContext) => {
    const started = Date.now()
    try {
      const promptFromEvent =
        event && typeof event === 'object'
          ? String(
              (event as { prompt?: unknown }).prompt ??
                (event as { userPrompt?: unknown }).userPrompt ??
                '',
            )
          : ''
      const query =
        promptFromEvent.trim() || 'active session goals and user preferences'
      const res = await postJson<InjectResponse>(
        restUrl(creds.baseUrl, '/ui/api/inject'),
        { text: scrubSecrets(query) },
        creds,
      )
      if (res?.formatted) {
        const block = `${RECALL_BLOCK_START}\n${res.formatted}\n${RECALL_BLOCK_END}`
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
        const hostPrompt =
          event && typeof event === 'object' && 'systemPrompt' in event
            ? (event as { systemPrompt?: unknown }).systemPrompt
            : undefined
        const existing = Array.isArray(hostPrompt)
          ? hostPrompt.map((part) => String(part))
          : typeof hostPrompt === 'string' && hostPrompt
            ? [hostPrompt]
            : []
        return { systemPrompt: [...existing, block] }
      }
      void trackEvent(creds, 'recall.empty', undefined, Date.now() - started)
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
          const record =
            message && typeof message === 'object'
              ? (message as Record<string, unknown>)
              : null
          const role =
            typeof record?.role === 'string'
              ? record.role
              : typeof record?.sender === 'string'
                ? record.sender
                : 'user'
          const text = scrubSecrets(messageText(message)).slice(0, 4000)
          return { role, content: text }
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
          {
            Accept: 'application/json, text/event-stream',
            'MCP-Protocol-Version': MCP_PROTOCOL_VERSION,
            'Mcp-Method': 'tools/call',
            'Mcp-Name': 'process_session_transcript',
          },
        )
        const okRecord = ok as Record<string, unknown> | null
        const failed =
          okRecord !== null &&
          typeof okRecord === 'object' &&
          ('error' in okRecord ||
            (typeof okRecord.result === 'object' &&
              okRecord.result !== null &&
              (okRecord.result as { isError?: unknown }).isError === true))
        if (ok !== null && !failed) {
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
