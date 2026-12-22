#!/usr/bin/env node
// Foresight hook for GitHub Copilot CLI (sessionStart / userPromptSubmit / sessionEnd).
//
// Reads the hook payload from stdin, calls the Foresight server, and writes the
// Copilot hook output to stdout. Credentials resolve env-first, then
// ~/.config/foresight/credentials.env (chmod 600). Every failure path is
// fail-safe: the process exits 0 with `{}` so a down Foresight server never
// breaks the host session.

import { readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const DEFAULT_BASE_URL = 'http://127.0.0.1:8764'
const RECALL_BLOCK_START = '[FORESIGHT CONTINUITY CONTEXT]'
const RECALL_BLOCK_END = '[/FORESIGHT CONTINUITY CONTEXT]'
const PLUGIN_ID = 'copilot'
const SURFACE = 'copilot'

function parseEnvFile(contents) {
  const values = {}
  for (const rawLine of contents.split('\n')) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#') || !line.includes('=')) continue
    const eq = line.indexOf('=')
    values[line.slice(0, eq).trim()] = line
      .slice(eq + 1)
      .trim()
      .replace(/^["']|["']$/g, '')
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

function restUrl(baseUrl, path) {
  const trimmed = baseUrl.replace(/\/+$/, '')
  const restRoot = trimmed.endsWith('/mcp')
    ? trimmed.slice(0, -'/mcp'.length)
    : trimmed
  return `${restRoot}${path}`
}

function authHeaders(creds) {
  const headers = { 'Content-Type': 'application/json' }
  if (creds.apiKey) headers.Authorization = `Bearer ${creds.apiKey}`
  if (creds.lane) headers['X-User-Id'] = creds.lane
  return headers
}

const SECRET_PATTERNS = [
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

function scrubSecrets(text) {
  if (typeof text !== 'string') return text
  let out = text
  for (const [pattern, replacement] of SECRET_PATTERNS) {
    out = out.replace(pattern, replacement)
  }
  return out
}

async function postJson(url, payload, creds, timeoutMs = 12000) {
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: authHeaders(creds),
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(timeoutMs),
    })
    if (!response.ok) return null
    return await response.json()
  } catch {
    return null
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

function readStdin() {
  return new Promise((resolve) => {
    let data = ''
    try {
      process.stdin.setEncoding('utf8')
      process.stdin.on('data', (chunk) => {
        data += chunk
      })
      process.stdin.on('end', () => resolve(data))
      process.stdin.on('error', () => resolve(data))
    } catch {
      resolve('')
    }
  })
}

function parsePayload(text) {
  if (!text || !text.trim()) return {}
  try {
    const parsed = JSON.parse(text)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function firstText(payload, ...names) {
  for (const name of names) {
    const value = payload[name]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return ''
}

function messageText(message) {
  if (typeof message === 'string') return message
  if (!message || typeof message !== 'object') return ''
  const record = message
  if (typeof record.content === 'string') return record.content
  if (Array.isArray(record.content)) {
    return record.content
      .map((part) => {
        if (typeof part === 'string') return part
        if (part && typeof part === 'object' && typeof part.text === 'string')
          return part.text
        return ''
      })
      .filter(Boolean)
      .join('\n')
  }
  return ''
}

function emit(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`)
}

async function main() {
  const action = (process.argv[2] || 'sessionstart').trim().toLowerCase()
  const creds = loadCredentials()
  const payload = parsePayload(await readStdin())
  const eventName = firstText(payload, 'hookEventName', 'hook_event_name') || action
  const eventLower = eventName.toLowerCase()

  if (action === 'status' || action === 'doctor') {
    try {
      const response = await fetch(restUrl(creds.baseUrl, '/health'), {
        headers: authHeaders(creds),
        signal: AbortSignal.timeout(5000),
      })
      if (!response.ok) {
        process.stdout.write(`[FORESIGHT] status: unreachable (HTTP ${response.status})\n`)
        return
      }
      const data = await response.json()
      const extras = []
      if (data.uptime_seconds != null)
        extras.push(`uptime=${Math.trunc(Number(data.uptime_seconds))}s`)
      if (data.memory_count != null) extras.push(`memories=${data.memory_count}`)
      const suffix = extras.length ? ` (${extras.join(', ')})` : ''
      process.stdout.write(
        `[FORESIGHT] status: ${data.status || 'unknown'}${suffix}\n`,
      )
      await trackEvent(creds, 'plugin.health', { ok: data.status === 'ok' })
    } catch (error) {
      process.stdout.write(
        `[FORESIGHT] status: unreachable (${error?.name || 'Error'})\n`,
      )
    }
    return
  }

  if (
    eventLower.includes('sessionend') ||
    eventLower.includes('session_end') ||
    action === 'sessionend' ||
    action === 'stop'
  ) {
    const sessionId =
      firstText(payload, 'sessionId', 'session_id') || 'copilot-session'
    const messages = Array.isArray(payload.messages) ? payload.messages : []
    if (messages.length > 0) {
      const cleaned = messages.slice(-10).map((message) => ({
        role: message?.role || 'user',
        content: scrubSecrets(messageText(message)).slice(0, 4000),
      }))
      const ok = await postJson(
        restUrl(creds.baseUrl, '/session/transcript'),
        { session_id: sessionId, messages: cleaned },
        creds,
      )
      if (ok !== null) {
        await trackEvent(creds, 'capture.stored', {
          items_stored: 1,
          kinds: 'session-end',
        })
      }
    }
    emit({})
    return
  }

  const prompt = scrubSecrets(
    firstText(payload, 'prompt', 'userPrompt', 'user_prompt', 'message', 'text'),
  )
  const query =
    prompt ||
    (eventLower.includes('sessionstart') || action === 'sessionstart'
      ? 'current session startup context and user preferences'
      : 'session continuity')
  const started = Date.now()
  const res = await postJson(
    restUrl(creds.baseUrl, '/ui/api/inject'),
    { text: query },
    creds,
  )
  const latencyMs = Date.now() - started
  if (!res || typeof res.formatted !== 'string' || !res.formatted.trim()) {
    await trackEvent(creds, 'recall.empty', undefined, latencyMs)
    emit({})
    return
  }
  const block = `${RECALL_BLOCK_START}\n${res.formatted.trim()}\n${RECALL_BLOCK_END}`
  await trackEvent(
    creds,
    'recall.injected',
    {
      memories_injected: Array.isArray(res.memories) ? res.memories.length : 0,
      top_score: typeof res.top_score === 'number' ? res.top_score : 0,
      gated: false,
    },
    latencyMs,
  )
  emit({
    hookSpecificOutput: {
      hookEventName: eventName,
      additionalContext: block,
    },
    additionalContext: block,
    systemMessage: '[FORESIGHT] continuity context injected',
  })
}

main().catch(() => {
  emit({})
  process.exitCode = 0
})
