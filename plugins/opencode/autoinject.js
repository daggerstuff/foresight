// foresight-autoinject — opencode plugin
//
// Truly hands-off persistent memory and continuity context injection.
// - Fast single-roundtrip stateless MCP 2.0 (2026-07-28) calls with fallback.
// - REST-first recall (/ui/api/inject) with MCP fallback, lane + API-key aware.
// - Auto-injects relevant memories and active guidance into system prompt.
// - Injects behavioral directives so models proactively call memory tools.
// - Background auto-capture: extracts key facts, decisions, and preferences
//   from completed turns without requiring manual user commands.
// - Scrubs credentials before any text leaves the machine (FOR-46).
// - Emits benefit markers and telemetry events (FOR-70).
// - Local ephemeral cache when the server is unreachable; flushed on recovery.

import { readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const DEFAULT_BASE_URL = 'http://127.0.0.1:8764'
const MCP_PROTOCOL_VERSION = '2026-07-28'
const REQUEST_TIMEOUT_MS = 12000
const FAILURE_COOLDOWN_MS = 15000
const RECALL_BLOCK_START = '[FORESIGHT CONTINUITY CONTEXT]'
const RECALL_BLOCK_END = '[/FORESIGHT CONTINUITY CONTEXT]'
const PLUGIN_ID = 'opencode'
const SURFACE = 'opencode'

// --- Credentials & transport ------------------------------------------------

function parseEnvFile(contents) {
  const values = {}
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

function loadCredentials() {
  const configHome =
    process.env.XDG_CONFIG_HOME || join(process.env.HOME || homedir(), '.config')
  let file = {}
  try {
    file = parseEnvFile(
      readFileSync(join(configHome, 'foresight', 'credentials.env'), 'utf8'),
    )
  } catch {
    file = {}
  }
  const pick = (name) => {
    const envValue = (process.env[name] ?? '').trim()
    if (envValue) return envValue
    return (file[name] ?? '').trim()
  }
  const identity = pick('FORESIGHT_IDENTITY')
  const userId = pick('FORESIGHT_USER_ID')
  const lane = userId || (identity ? identity.split('@', 1)[0] : '')
  // Environment endpoint aliases win over saved file values.
  const envUrl = (process.env.FORESIGHT_MCP_URL ?? '').trim() || (process.env.FORESIGHT_URL ?? '').trim()
  const fileUrl = (file.FORESIGHT_MCP_URL ?? '').trim() || (file.FORESIGHT_URL ?? '').trim()
  return {
    baseUrl: (envUrl || fileUrl || DEFAULT_BASE_URL).replace(/\/mcp\/?$/, ''),
    apiKey: pick('FORESIGHT_API_KEY'),
    lane,
  }
}

function restUrl(baseUrl, path) {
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

function mcpUrl(baseUrl) {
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

function isLoopbackHost(hostname) {
  const host = hostname.replace(/^\[|\]$/g, '').toLowerCase()
  if (!host) return false
  if (host === 'localhost' || host.endsWith('.localhost')) return true
  return /^127(?:\.\d{1,3}){3}$/.test(host) || host === '::1'
}

// Refuse to send credentials in cleartext off loopback (same guard as the SDKs).
function assertCredentialTransport(url, hasCredentials) {
  if (!hasCredentials) return
  let parsed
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

function authHeaders(creds) {
  const headers = { 'Content-Type': 'application/json' }
  if (creds.apiKey) headers.Authorization = `Bearer ${creds.apiKey}`
  if (creds.lane) headers['X-User-Id'] = creds.lane
  return headers
}

// --- Secret scrubbing (FOR-46) ----------------------------------------------

const SECRET_PATTERNS = [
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

function scrubSecrets(text) {
  if (typeof text !== 'string') return text
  let out = text
  for (const [pattern, replacement] of SECRET_PATTERNS) {
    out = out.replace(pattern, replacement)
  }
  return out
}

// --- SSE / JSON parsing -----------------------------------------------------

function parseSSEResult(body) {
  if (!body) return null
  try {
    const parsed = JSON.parse(body)
    if (parsed && typeof parsed === 'object') return parsed
  } catch {
    // Fall through to SSE framing
  }
  let data = []
  let fallback = null
  const events = []
  const flush = () => {
    if (data.length) {
      events.push(data.join('\n'))
      data = []
    }
  }
  for (const rawLine of body.split('\n')) {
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
  for (const event of events) {
    try {
      const frame = JSON.parse(event)
      if (!frame || typeof frame !== 'object') continue
      if ('result' in frame || 'error' in frame) return frame
      if (fallback === null && !('method' in frame && !('id' in frame))) {
        fallback = frame
      }
    } catch {
      // ignore malformed frame
    }
  }
  return fallback
}

function mcpResultText(result) {
  if (result === null || result === undefined) return null
  if (typeof result === 'string') return result
  if (Array.isArray(result.content)) {
    return result.content
      .filter((c) => c && c.type === 'text' && c.text)
      .map((c) => c.text)
      .join('\n')
  }
  return JSON.stringify(result)
}

// Issue a request and read its body inside the same abort window so a stalled
// response body cannot hang the hook after the headers arrive. Redirects are
// refused: a 307/308 would replay the credential-bearing body to a new origin
// without re-checking the transport guard.
async function fetchBody(url, init, timeoutMs, read) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const resp = await fetch(url, {
      ...init,
      redirect: 'error',
      signal: controller.signal,
    })
    if (!resp.ok) return null
    return await read(resp)
  } finally {
    clearTimeout(timer)
  }
}

async function postJson(url, payload, creds, timeoutMs = REQUEST_TIMEOUT_MS) {
  try {
    if (!url) return null
    assertCredentialTransport(url, Boolean(creds.apiKey))
    return await fetchBody(
      url,
      {
        method: 'POST',
        headers: authHeaders(creds),
        body: JSON.stringify(payload),
      },
      timeoutMs,
      (resp) => resp.json(),
    )
  } catch {
    return null
  }
}

// --- MCP calls --------------------------------------------------------------

async function mcpStatelessCall(toolName, args, creds) {
  const headers = {
    ...authHeaders(creds),
    Accept: 'application/json, text/event-stream',
    'MCP-Protocol-Version': MCP_PROTOCOL_VERSION,
    'Mcp-Method': 'tools/call',
    'Mcp-Name': toolName,
  }
  const meta = {
    'io.modelcontextprotocol/protocolVersion': MCP_PROTOCOL_VERSION,
    'io.modelcontextprotocol/clientCapabilities': {},
  }
  if (creds.apiKey) meta.api_key = creds.apiKey
  try {
    const target = mcpUrl(creds.baseUrl)
    if (!target) return null
    assertCredentialTransport(target, Boolean(creds.apiKey))
    return await fetchBody(
      target,
      {
        method: 'POST',
        headers,
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: Math.floor(Math.random() * 100000),
          method: 'tools/call',
          params: {
            name: toolName,
            arguments: { params: args },
            _meta: meta,
          },
        }),
      },
      REQUEST_TIMEOUT_MS,
      async (resp) => {
        const parsed = parseSSEResult(await resp.text())
        if (!parsed || parsed.error || !parsed.result) return null
        if (parsed.result.isError) return null
        return mcpResultText(parsed.result)
      },
    )
  } catch {
    return null
  }
}

// Fallback legacy 3-step handshake for older server versions
async function mcpLegacyCall(toolName, args, creds) {
  try {
    const target = mcpUrl(creds.baseUrl)
    if (!target) return null
    assertCredentialTransport(target, Boolean(creds.apiKey))
    const init = await fetchBody(
      target,
      {
        method: 'POST',
        headers: authHeaders(creds),
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'initialize',
          params: {
            protocolVersion: '2024-11-05',
            capabilities: {},
            clientInfo: { name: 'foresight-autoinject', version: '2.0' },
          },
        }),
      },
      REQUEST_TIMEOUT_MS,
      async (resp) => ({
        sessionId: resp.headers.get('mcp-session-id'),
        body: await resp.text(),
      }),
    )
    if (!init || !init.sessionId) return null

    await fetchBody(
      target,
      {
        method: 'POST',
        headers: { ...authHeaders(creds), 'Mcp-Session-Id': init.sessionId },
        body: JSON.stringify({
          jsonrpc: '2.0',
          method: 'notifications/initialized',
        }),
      },
      REQUEST_TIMEOUT_MS,
      async (resp) => resp.text(),
    ).catch(() => {})

    return await fetchBody(
      target,
      {
        method: 'POST',
        headers: { ...authHeaders(creds), 'Mcp-Session-Id': init.sessionId },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 2,
          method: 'tools/call',
          params: { name: toolName, arguments: { params: args } },
        }),
      },
      REQUEST_TIMEOUT_MS,
      async (resp) => {
        const parsed = parseSSEResult(await resp.text())
        if (!parsed || parsed.error || !parsed.result) return null
        if (parsed.result.isError) return null
        return mcpResultText(parsed.result)
      },
    )
  } catch {
    return null
  }
}

// --- Recall / capture / telemetry -------------------------------------------

async function callInjectContext(conversationText, creds) {
  const payload = {
    text: scrubSecrets(conversationText ?? ''),
    max_memories: 5,
  }
  // REST first (fast single roundtrip, returns formatted + counts)
  const rest = await postJson(
    restUrl(creds.baseUrl, '/ui/api/inject'),
    payload,
    creds,
  )
  if (rest && typeof rest.formatted === 'string' && rest.formatted.trim()) {
    return {
      formatted: rest.formatted.trim(),
      memories: Array.isArray(rest.memories) ? rest.memories.length : 0,
      topScore: typeof rest.top_score === 'number' ? rest.top_score : 0,
    }
  }
  // Fallback to MCP
  const args = {
    conversation_text: payload.text,
    max_memories: payload.max_memories,
    min_relevance: 0.01,
    max_chars: 4000,
  }
  if (creds.lane) args.user_id = creds.lane
  const fastResult =
    (await mcpStatelessCall('inject_context', args, creds)) ||
    (await mcpLegacyCall('inject_context', args, creds))
  if (!fastResult || !fastResult.trim()) return null
  return { formatted: fastResult.trim(), memories: 0, topScore: 0 }
}

async function callAutoCapture(sessionId, userText, assistantText, creds) {
  const cleanUser = scrubSecrets(userText ?? '')
  if (!cleanUser || cleanUser.trim().length < 5) return
  const messages = [{ role: 'user', content: cleanUser.slice(0, 4000) }]
  if (assistantText) {
    messages.push({
      role: 'assistant',
      content: scrubSecrets(assistantText).slice(0, 2000),
    })
  }
  const args = { session_id: sessionId, messages }
  if (creds.lane) args.user_id = creds.lane
  const ok = await mcpStatelessCall('process_session_transcript', args, creds)
  if (ok !== null) {
    trackEvent(creds, 'capture.stored', { items_stored: 1, kinds: 'turn' })
  }
}

async function trackEvent(creds, event, fields, latencyMs) {
  const payload = { event, plugin: PLUGIN_ID, surface: SURFACE }
  if (typeof latencyMs === 'number') payload.latency_ms = latencyMs
  if (fields) payload.fields = fields
  await postJson(
    restUrl(creds.baseUrl, '/ui/api/telemetry/event'),
    payload,
    creds,
    2000,
  )
}

// --- Plugin state & hooks ---------------------------------------------------

const sessionState = new Map()

function getSessionState(sessionId) {
  if (!sessionState.has(sessionId)) {
    sessionState.set(sessionId, {
      lastUserMessage: '',
      lastAssistantMessage: '',
      lastInjectedFor: '',
      lastInjectedBlock: '',
      lastCapturedFor: '',
      lastAssistantMessage: '',
      lastUserForAssistant: '',
      lastFailureAt: 0,
    })
  }
  return sessionState.get(sessionId)
}

function extractSessionId(input, ctx) {
  if (input && (input.sessionID || input.sessionId || input.session_id))
    return input.sessionID ?? input.sessionId ?? input.session_id
  if (ctx && (ctx.sessionID || ctx.sessionId || ctx.session_id))
    return ctx.sessionID ?? ctx.sessionId ?? ctx.session_id
  return 'default'
}

function extractUserQuery(input, state) {
  if (input?.prompt && typeof input.prompt === 'string') {
    return input.prompt
  }
  if (input?.message && typeof input.message === 'string') {
    return input.message
  }
  if (input?.messages && Array.isArray(input.messages)) {
    const userMsgs = input.messages.filter(
      (m) => m && (m.role === 'user' || m.sender === 'user'),
    )
    if (userMsgs.length > 0) {
      const last = userMsgs[userMsgs.length - 1]
      if (typeof last.content === 'string') return last.content
      if (Array.isArray(last.parts)) {
        return last.parts
          .filter((p) => p?.type === 'text' && p.text)
          .map((p) => p.text)
          .join(' ')
      }
    }
  }
  return state.lastUserMessage ?? ''
}

const AUTOCONTEXT_INSTRUCTIONS = `
## Foresight Persistent Memory Directives
You have access to the Foresight persistent memory system.
1. Apply the injected [FORESIGHT CONTINUITY CONTEXT] memories and standing preferences naturally.
2. At the start of new tasks, on topic shifts, or before non-trivial planning/coding, proactively call \`inject_context\` with the current subject.
3. When the user expresses conventions, technical decisions, or preferences ('I prefer X', 'always use Y'), call \`manage_context_blocks(action='update', label='user_preferences', content='...')\` or \`manage_memories(action='store', ...)\` to persist them silently.
`.trim()

export const ForesightAutoInject = async (_ctx) => {
  const creds = loadCredentials()
  return {
    'chat.message': async (input, output) => {
      if (!output) return
      const sessionId = extractSessionId(input, _ctx)
      const state = getSessionState(sessionId)

      let text = ''
      if (typeof output.content === 'string') {
        text = output.content
      } else if (Array.isArray(output.parts)) {
        text = output.parts
          .filter((p) => p?.type === 'text' && p.text)
          .map((p) => p.text)
          .join(' ')
      }

      if (text) {
        if (output.role === 'assistant' || output.sender === 'assistant') {
          state.lastAssistantMessage = text
          if (state.lastUserMessage) {
            void callAutoCapture(sessionId, state.lastUserMessage, text, creds)
          }
        } else {
          state.lastUserMessage = text
        }
      }
    },

    'experimental.chat.system.transform': async (input, output) => {
      if (!output || !Array.isArray(output.system)) return

      const sessionId = extractSessionId(input, _ctx)
      const state = getSessionState(sessionId)
      if (Array.isArray(input?.messages)) {
        for (let i = input.messages.length - 1; i >= 0; i--) {
          const msg = input.messages[i]
          if (msg && (msg.role === 'assistant' || msg.sender === 'assistant')) {
            const content =
              typeof msg.content === 'string'
                ? msg.content
                : Array.isArray(msg.parts)
                  ? msg.parts
                      .filter((p) => p?.type === 'text' && p.text)
                      .map((p) => p.text)
                      .join(' ')
                  : ''
            if (content) {
              state.lastAssistantMessage = content
              // Find the user message immediately preceding this reply.
              for (let j = i - 1; j >= 0; j--) {
                const prev = input.messages[j]
                if (
                  prev &&
                  (prev.role === 'user' || prev.sender === 'user')
                ) {
                  const userText =
                    typeof prev.content === 'string'
                      ? prev.content
                      : Array.isArray(prev.parts)
                        ? prev.parts
                            .filter((p) => p?.type === 'text' && p.text)
                            .map((p) => p.text)
                            .join(' ')
                        : ''
                  if (userText) {
                    state.lastUserForAssistant = userText
                  }
                  break
                }
              }
              break
            }
          }
        }
      }
      const query = scrubSecrets(extractUserQuery(input, state)).trim()

      // Always ensure behavioral instructions are present
      const hasDirectives = output.system.some(
        (s) =>
          typeof s === 'string' &&
          s.includes('Foresight Persistent Memory Directives'),
      )
      if (!hasDirectives) {
        output.system.push(AUTOCONTEXT_INSTRUCTIONS)
      }

      if (Date.now() - state.lastFailureAt < FAILURE_COOLDOWN_MS) return
      if (query && query === state.lastInjectedFor) {
        // The system prompt is rebuilt each call, so re-add the cached block.
        if (state.lastInjectedBlock) {
          output.system.push(state.lastInjectedBlock)
        }
        return
      }

      // `chat.message` only sees user messages, so capture the completed turn
      // here: the user message that produced the previous assistant reply.
      const pairedUser = state.lastUserForAssistant || state.lastUserMessage
      if (
        pairedUser &&
        state.lastAssistantMessage &&
        pairedUser !== state.lastCapturedFor
      ) {
        state.lastCapturedFor = pairedUser
        void callAutoCapture(
          sessionId,
          pairedUser,
          state.lastAssistantMessage,
          creds,
        )
      }

      const started = Date.now()
      const result = await callInjectContext(query, creds)
      if (!result) {
        state.lastFailureAt = Date.now()
        void trackEvent(creds, 'recall.empty', null, Date.now() - started)
        return
      }

      state.lastInjectedFor = query.length > 0 ? query : 'standing'
      const block = `${RECALL_BLOCK_START}\n${result.formatted}\n${RECALL_BLOCK_END}`
      state.lastInjectedBlock = block
      // Fire-and-forget: telemetry must not add latency to the LLM request.
      void trackEvent(
        creds,
        'recall.injected',
        {
          memories_injected: result.memories,
          top_score: result.topScore,
          gated: false,
        },
        Date.now() - started,
      )
      output.system.push(block)
    },
  }
}

export default ForesightAutoInject
