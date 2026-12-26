import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import {
  autoCaptureTurn,
  authHeaders,
  captureText,
  captureTranscript,
  defaultCredentialsPath,
  fetchInjectContext,
  fetchRecall,
  formatCaptureMarker,
  formatGatedMarker,
  formatRecallBlock,
  formatRecallMarker,
  gatingEnabled,
  gatingThreshold,
  laneArgs,
  loadCredentials,
  mcpCall,
  messageText,
  parseEnvFile,
  parseSSEResult,
  postJson,
  postTelemetry,
  resolveBaseUrl,
  scrubSecrets,
  shouldGate,
  trackEvent,
} from '../src/index.js'

const ENV_KEYS = [
  'FORESIGHT_MCP_URL',
  'FORESIGHT_URL',
  'FORESIGHT_API_KEY',
  'FORESIGHT_IDENTITY',
  'FORESIGHT_USER_ID',
  'XDG_CONFIG_HOME',
] as const

/** Parse the JSON request body a stubbed fetch received. */
function jsonBody(init?: RequestInit): unknown {
  if (typeof init?.body !== 'string') throw new Error('expected a string request body')
  return JSON.parse(init.body)
}

function stubFetch(impl: (url: string, init?: RequestInit) => unknown) {
  const spy = vi.fn(async (url: unknown, init?: RequestInit) => {
    const result = impl(String(url), init)
    if (result instanceof Response) return result
    return new Response(JSON.stringify(result ?? {}), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', spy)
  return spy
}

const ENV_BASELINE: Partial<Record<(typeof ENV_KEYS)[number], string>> = {}
for (const key of ENV_KEYS) {
  const value = process.env[key]
  if (value !== undefined) ENV_BASELINE[key] = value
}

beforeEach(() => {
  for (const key of ENV_KEYS) delete process.env[key]
})

afterEach(() => {
  vi.unstubAllGlobals()
  for (const key of ENV_KEYS) {
    const value = ENV_BASELINE[key]
    if (value === undefined) delete process.env[key]
    else process.env[key] = value
  }
})

describe('env + credentials', () => {
  it('resolveBaseUrl prefers MCP_URL then URL then default', () => {
    expect(resolveBaseUrl({})).toBe('http://127.0.0.1:8764')
    expect(resolveBaseUrl({ FORESIGHT_URL: 'http://x' })).toBe('http://x')
    expect(
      resolveBaseUrl({ FORESIGHT_URL: 'http://x', FORESIGHT_MCP_URL: 'http://y' }),
    ).toBe('http://y')
  })

  it('defaultCredentialsPath honors XDG_CONFIG_HOME', () => {
    expect(defaultCredentialsPath({ HOME: '/home/u' })).toBe(
      '/home/u/.config/foresight/credentials.env',
    )
    expect(
      defaultCredentialsPath({ HOME: '/home/u', XDG_CONFIG_HOME: '/xdg' }),
    ).toBe('/xdg/foresight/credentials.env')
  })

  it('parseEnvFile handles comments, quotes, blanks', () => {
    const parsed = parseEnvFile(
      '# comment\nFOO=bar\nQUOTED="baz qux"\nEMPTY=\nSINGLE=\'v\'\n',
    )
    expect(parsed).toEqual({ FOO: 'bar', QUOTED: 'baz qux', EMPTY: '', SINGLE: 'v' })
  })

  it('loadCredentials resolves env and derives lane from identity', async () => {
    process.env.FORESIGHT_IDENTITY = 'alice@acme'
    process.env.FORESIGHT_API_KEY = 'secret'
    const creds = await loadCredentials({
      credentialsPath: '/nonexistent/credentials.env',
    })
    expect(creds.apiKey).toBe('secret')
    expect(creds.identity).toBe('alice@acme')
    expect(creds.lane).toBe('alice')
    expect(creds.baseUrl).toBe('http://127.0.0.1:8764')
  })

  it('loadCredentials prefers the configured identity over the environment', async () => {
    process.env.FORESIGHT_IDENTITY = 'alice@acme'
    const creds = await loadCredentials({
      credentialsPath: '/nonexistent/credentials.env',
      identity: 'bob@org',
    })
    expect(creds.identity).toBe('bob@org')
    expect(creds.lane).toBe('bob')
  })

  it('loadCredentials derives the lane from the credentials file', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'foresight-sdk-'))
    const path = join(dir, 'credentials.env')
    writeFileSync(
      path,
      'FORESIGHT_IDENTITY=dana@acme\nFORESIGHT_API_KEY=file-key\n',
    )
    const creds = await loadCredentials({ credentialsPath: path })
    expect(creds.apiKey).toBe('file-key')
    // The plugin's own resolver read config and process.env but never this
    // file, so tools and capture travelled in different lanes.
    expect(creds.lane).toBe('dana')
    expect(laneArgs(creds)).toEqual({ user_id: 'dana' })
  })

  it('loadCredentials lets an explicit user id outrank the identity lane', async () => {
    process.env.FORESIGHT_IDENTITY = 'alice@acme'
    const creds = await loadCredentials({
      credentialsPath: '/nonexistent/credentials.env',
      userId: 'bob',
    })
    expect(creds.identity).toBe('alice@acme')
    expect(creds.lane).toBe('bob')
    expect(laneArgs(creds)).toEqual({ user_id: 'bob' })
  })

  it('laneArgs omits the argument instead of inventing a lane', () => {
    expect(
      laneArgs({ baseUrl: '', apiKey: '', identity: '', userId: '', lane: '' }),
    ).toEqual({})
    expect(
      laneArgs({ baseUrl: '', apiKey: '', identity: '', userId: 'bob', lane: '' }),
    ).toEqual({ user_id: 'bob' })
  })

  it('authHeaders emits Bearer + X-User-Id only when set', () => {
    expect(
      authHeaders({
        baseUrl: 'http://x',
        apiKey: 'k',
        identity: 'bob@org',
        userId: '',
        lane: 'bob',
      }),
    ).toEqual({
      'Content-Type': 'application/json',
      Authorization: 'Bearer k',
      'X-User-Id': 'bob',
    })
    expect(
      authHeaders({ baseUrl: 'http://x', apiKey: '', identity: '', userId: '', lane: '' }),
    ).toEqual({ 'Content-Type': 'application/json' })
  })
})

describe('transport', () => {
  it('postJson returns status and body', async () => {
    stubFetch(() => ({ ok: true }))
    const result = await postJson('http://x/api', { a: 1 })
    expect(result.status).toBe(200)
  })

  it('postJson rejects on transport failure', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('ECONNREFUSED')
      }),
    )
    await expect(postJson('http://x', {})).rejects.toThrow()
  })

  it('parseSSEResult handles plain JSON and data: frames', () => {
    expect(parseSSEResult('{"result": {"content": []}}')).toEqual({
      result: { content: [] },
    })
    expect(parseSSEResult('data: {"a":1}\n\ndata: {"b":2}\n')).toEqual({ a: 1 })
    expect(parseSSEResult('not json')).toBeNull()
    expect(parseSSEResult('')).toBeNull()
  })
})

describe('client helpers (fail-safe)', () => {
  it('fetchInjectContext returns formatted from REST inject', async () => {
    const spy = stubFetch((url) => {
      expect(url).toBe('http://127.0.0.1:8764/ui/api/inject')
      return { formatted: '  memories here  ' }
    })
    const out = await fetchInjectContext('hello', {
      credentialsPath: '/nonexistent',
    })
    expect(out).toBe('memories here')
    expect(spy).toHaveBeenCalledTimes(1)
  })

  it('fetchInjectContext falls back to MCP when REST fails', async () => {
    stubFetch((url) => {
      if (url.endsWith('/ui/api/inject')) throw new Error('down')
      return {
        result: { content: [{ type: 'text', text: 'mcp memories' }] },
      }
    })
    const out = await fetchInjectContext('hello', {
      credentialsPath: '/nonexistent',
    })
    expect(out).toBe('mcp memories')
  })

  it('fetchInjectContext returns null when everything fails', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('down')
      }),
    )
    expect(
      await fetchInjectContext('hello', { credentialsPath: '/nonexistent' }),
    ).toBeNull()
  })

  it('mcpCall extracts text content', async () => {
    stubFetch(() => ({
      result: { content: [{ type: 'text', text: 'tool output' }] },
    }))
    const out = await mcpCall('search_memories', { query: 'x' }, {
      credentialsPath: '/nonexistent',
    })
    expect(out).toBe('tool output')
  })

  it('mcpCall returns null on JSON-RPC error', async () => {
    stubFetch(() => ({ error: { code: -1 } }))
    expect(
      await mcpCall('x', {}, { credentialsPath: '/nonexistent' }),
    ).toBeNull()
  })

  it('mcpCall treats a tool result marked isError as a failure', async () => {
    stubFetch(() => ({
      result: {
        content: [{ type: 'text', text: 'context block is read-only' }],
        isError: true,
      },
    }))
    expect(
      await mcpCall(
        'update_context_block',
        { name: 'coding_guidelines' },
        { credentialsPath: '/nonexistent' },
      ),
    ).toBeNull()
  })

  it('captureText posts to /ui/api/capture', async () => {
    const spy = stubFetch(() => ({}))
    const ok = await captureText('sess', 'hello', undefined, {
      credentialsPath: '/nonexistent',
    })
    expect(ok).toBe(true)
    const [url, init] = spy.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('http://127.0.0.1:8764/ui/api/capture')
    expect(jsonBody(init)).toMatchObject({
      text: 'hello',
      session_id: 'sess',
    })
  })

  it('captureTranscript posts to /session/transcript', async () => {
    const spy = stubFetch(() => ({}))
    const ok = await captureTranscript(
      'sess',
      [{ role: 'user', content: 'hi' }],
      { credentialsPath: '/nonexistent' },
    )
    expect(ok).toBe(true)
    expect(spy.mock.calls[0]?.[0]).toBe(
      'http://127.0.0.1:8764/session/transcript',
    )
  })

  it('postTelemetry posts to gating endpoint', async () => {
    const spy = stubFetch(() => ({}))
    const accepted = await postTelemetry(
      'test_surface',
      { decision: 'injected' },
      { credentialsPath: '/nonexistent' },
    )
    expect(accepted).toBe(true)
    expect(spy.mock.calls[0]?.[0]).toBe(
      'http://127.0.0.1:8764/ui/api/telemetry/gating',
    )
  })

  it('trackEvent posts schema-shaped payload and returns true', async () => {
    const spy = stubFetch(() => ({}))
    const ok = await trackEvent(
      'recall.injected',
      {
        plugin: 'mastracode',
        surface: 'extension',
        latencyMs: 12.5,
        fields: { memories_injected: 2 },
      },
      { credentialsPath: '/nonexistent' },
    )
    expect(ok).toBe(true)
    const [url, init] = spy.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('http://127.0.0.1:8764/ui/api/telemetry/event')
    expect(jsonBody(init)).toEqual({
      event: 'recall.injected',
      plugin: 'mastracode',
      surface: 'extension',
      latency_ms: 12.5,
      fields: { memories_injected: 2 },
    })
  })

  it('trackEvent returns false when server is down', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('down')
      }),
    )
    expect(
      await trackEvent('x.y', undefined, { credentialsPath: '/nonexistent' }),
    ).toBe(false)
  })

  it('autoCaptureTurn skips short user messages', async () => {
    const spy = stubFetch(() => ({}))
    await autoCaptureTurn('s', 'hi', 'there', {
      credentialsPath: '/nonexistent',
    })
    expect(spy).not.toHaveBeenCalled()
  })
})

describe('REST payload and fail-safe contract', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('captureTranscript posts session_id and messages', async () => {
    const sdk = await import('../src/index.js')
    const sent: Array<{ url: string; body: unknown }> = []
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      sent.push({ url, body: jsonBody(init) })
      return new Response('{}', { status: 200 })
    })
    await expect(
      sdk.captureTranscript('sess-1', [{ role: 'user', content: 'hi' }]),
    ).resolves.toBe(true)
    expect(sent[0]?.body).toEqual({
      session_id: 'sess-1',
      messages: [{ role: 'user', content: 'hi' }],
    })
  })

  it('captureText and captureTranscript return false on 5xx', async () => {
    const sdk = await import('../src/index.js')
    vi.stubGlobal('fetch', async () => new Response('boom', { status: 500 }))
    await expect(sdk.captureText('s', 'hello')).resolves.toBe(false)
    await expect(
      sdk.captureTranscript('s', [{ role: 'user', content: 'hi' }]),
    ).resolves.toBe(false)
  })

  it('postTelemetry reports a rejected post as false without throwing', async () => {
    const sdk = await import('../src/index.js')
    vi.stubGlobal('fetch', async () => new Response('nope', { status: 404 }))
    await expect(
      sdk.postTelemetry('claude_hook', { surface: 'claude_hook' }),
    ).resolves.toBe(false)
  })

  it('postJson refuses cleartext credentials off loopback', async () => {
    const spy = stubFetch(() => new Response('{}', { status: 200 }))
    await expect(
      postJson(
        'http://foresight.example.com/mcp',
        {},
        { headers: { Authorization: 'Bearer k' } },
      ),
    ).rejects.toThrow(/cleartext/)
    expect(spy).not.toHaveBeenCalled()
  })

  it('postJson still sends credentials to loopback over http', async () => {
    const spy = stubFetch(() => new Response('{}', { status: 200 }))
    await expect(
      postJson(
        'http://127.0.0.1:8764/mcp',
        {},
        { headers: { Authorization: 'Bearer k' } },
      ),
    ).resolves.toEqual({ status: 200, body: '{}' })
    expect(spy).toHaveBeenCalledTimes(1)
  })

  it('refuses redirects on both transports so a body credential cannot move', async () => {
    const inits: Array<RequestInit | undefined> = []
    vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
      inits.push(init)
      return new Response('{}', { status: 200 })
    })
    await postJson('http://127.0.0.1:8764/ui/api/capture', {})
    await mcpCall(
      'search_memories',
      { query: 'x' },
      { credentialsPath: '/nonexistent' },
    )
    expect(inits).toHaveLength(2)
    expect(inits[0]?.redirect).toBe('error')
    expect(inits[1]?.redirect).toBe('error')
  })

  it('mcpCall refuses to send the api key over cleartext http', async () => {
    const spy = stubFetch(() => new Response('{}', { status: 200 }))
    await expect(
      mcpCall(
        'search_memories',
        { query: 'x' },
        { baseUrl: 'http://foresight.example.com', apiKey: 'secret' },
      ),
    ).resolves.toBeNull()
    expect(spy).not.toHaveBeenCalled()
  })

  it('parseSSEResult skips notification frames before the response', () => {
    const body = [
      'data: {"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info"}}',
      '',
      'data: {"jsonrpc":"2.0","id":7,"result":{"content":[{"type":"text","text":"hi"}]}}',
      '',
    ].join('\n')
    expect(parseSSEResult(body)).toEqual({
      jsonrpc: '2.0',
      id: 7,
      result: { content: [{ type: 'text', text: 'hi' }] },
    })
  })

  it('fetchInjectContext falls back to MCP and returns null when both fail', async () => {
    const sdk = await import('../src/index.js')
    const urls: string[] = []
    vi.stubGlobal('fetch', async (url: string) => {
      urls.push(url)
      return new Response('down', { status: 503 })
    })
    await expect(sdk.fetchInjectContext('q')).resolves.toBeNull()
    expect(urls.some((url) => url.endsWith('/mcp'))).toBe(true)
  })

  it('resolvedLane resolves identity lane, then user id, then nothing', async () => {
    const sdk = await import('../src/index.js')
    const base = { baseUrl: '', apiKey: '', identity: '', userId: '', lane: '' }
    expect(
      sdk.resolvedLane({ ...base, identity: 'alice@acme', lane: 'alice' }),
    ).toBe('alice')
    expect(sdk.resolvedLane({ ...base, userId: 'bob' })).toBe('bob')
    // An explicit lane wins over a user id it may have been derived from.
    expect(sdk.resolvedLane({ ...base, lane: 'alice', userId: 'bob' })).toBe(
      'alice',
    )
    // No placeholder: an invented lane selects a store the API key cannot see,
    // so callers omit the argument and the server uses the key's own lane.
    expect(sdk.resolvedLane(base)).toBe('')
  })

  it('fetchInjectContext sends the resolved lane in the MCP fallback', async () => {
    const bodies: unknown[] = []
    vi.stubGlobal(
      'fetch',
      async (url: string, init?: RequestInit) => {
        if (url.endsWith('/ui/api/inject')) {
          return new Response('down', { status: 503 })
        }
        bodies.push(jsonBody(init))
        return new Response(
          JSON.stringify({
            result: { content: [{ type: 'text', text: 'mcp memories' }] },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      },
    )
    const out = await fetchInjectContext('hello', {
      credentialsPath: '/nonexistent',
      identity: 'alice@acme',
    })
    expect(out).toBe('mcp memories')
    expect(bodies).toHaveLength(1)
    expect(bodies[0]).toMatchObject({ params: { arguments: { params: { user_id: 'alice' } } } })
  })

  it(
    'captureText honors a configured timeoutMs over the 5000 ms default',
    async () => {
      const delays: unknown[] = []
      const realSetTimeout = globalThis.setTimeout
      const timerSpy = vi.spyOn(globalThis, 'setTimeout')
      timerSpy.mockImplementation((cb: () => void, ms?: number) => {
        delays.push(ms)
        return realSetTimeout(cb, ms)
      })
      const fetchMock = vi.fn(
        (_url: string, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => {
              reject(new Error('aborted'))
            })
          }),
      )
      vi.stubGlobal('fetch', fetchMock)
      try {
        await expect(
          captureText('session-1', 'hello', undefined, {
            timeoutMs: 40,
            credentialsPath: '/nonexistent',
          }),
        ).resolves.toBe(false)
      } finally {
        timerSpy.mockRestore()
      }
      expect(fetchMock).toHaveBeenCalledTimes(1)
      expect(delays).toContain(40)
      expect(delays).not.toContain(5000)
    },
    15000,
  )
})

describe('credential and transport edge cases', () => {
  it('skips a blank FORESIGHT_MCP_URL instead of using it as the base URL', () => {
    expect(
      resolveBaseUrl({ FORESIGHT_MCP_URL: '   ', FORESIGHT_URL: 'http://h:1' }),
    ).toBe('http://h:1')
    expect(resolveBaseUrl({ FORESIGHT_MCP_URL: '  ', FORESIGHT_URL: '' })).toBe(
      'http://127.0.0.1:8764',
    )
  })

  it('prefers an explicit user id over the identity-derived lane', async () => {
    process.env.FORESIGHT_IDENTITY = 'alice@acme'
    process.env.FORESIGHT_USER_ID = 'bob'
    const credentials = await loadCredentials({
      credentialsPath: '/nonexistent',
    })
    expect(credentials.lane).toBe('bob')
  })

  it('falls back to the credentials file when an env value is blank', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'foresight-creds-'))
    const credentialsPath = join(dir, 'credentials.env')
    writeFileSync(
      credentialsPath,
      'FORESIGHT_USER_ID=bob\nFORESIGHT_API_KEY=file-key\n',
    )
    process.env.FORESIGHT_USER_ID = '   '
    process.env.FORESIGHT_API_KEY = ''
    const credentials = await loadCredentials({ credentialsPath })
    expect(credentials.userId).toBe('bob')
    expect(credentials.apiKey).toBe('file-key')
  })

  it('mcpCall resolves null instead of throwing on an invalid base URL', async () => {
    await expect(
      mcpCall(
        'search_memories',
        { query: 'x' },
        { baseUrl: 'not a url', credentialsPath: '/nonexistent' },
      ),
    ).resolves.toBeNull()
  })

  it('mcpCall sends the API key in params._meta', async () => {
    const spy = stubFetch(() => ({
      result: { content: [{ type: 'text', text: 'ok' }] },
    }))
    await mcpCall(
      'search_memories',
      { query: 'x' },
      { apiKey: 'sk-test', credentialsPath: '/nonexistent' },
    )
    const [, init] = spy.mock.calls[0] as unknown as [string, RequestInit]
    const body = jsonBody(init) as {
      params?: { _meta?: Record<string, unknown> }
    }
    expect(body.params?._meta?.api_key).toBe('sk-test')
  })

  it('postTelemetry cannot have its surface rewritten by the payload', async () => {
    const spy = stubFetch(() => ({}))
    await postTelemetry(
      'cli',
      { surface: 'forged', score: 1 },
      { credentialsPath: '/nonexistent' },
    )
    const [, init] = spy.mock.calls[0] as unknown as [string, RequestInit]
    expect(jsonBody(init)).toMatchObject({
      surface: 'cli',
      score: 1,
    })
  })
})


describe('scrubbing, markers, gating, recall', () => {
  it('scrubSecrets redacts tokens and PEM blocks', () => {
    const github = 'gh' + 'p_' + 'a'.repeat(36)
    const out = scrubSecrets(`token ${github}`)
    expect(out).not.toContain(github)
    expect(out).toContain('[REDACTED-SECRET]')
    const header = '-----BEGIN ' + 'RSA PRIVATE KEY' + '-----'
    const footer = '-----END ' + 'RSA PRIVATE KEY' + '-----'
    const pem = `${header}\n${'A'.repeat(64)}\n${footer}`
    expect(scrubSecrets(`before ${pem} after`)).not.toContain('A'.repeat(64))
  })

  it('scrubSecrets redacts unterminated PEM blocks', () => {
    const header = '-----BEGIN ' + 'RSA PRIVATE KEY' + '-----'
    // No END marker: body must still be redacted through end of input.
    expect(scrubSecrets(`${header}\n${'A'.repeat(64)}`)).not.toContain('A'.repeat(64))
    // Short body (below the old parser thresholds) is still redacted.
    expect(scrubSecrets(`${header}\nABCD`)).not.toContain('ABCD')
  })

  it('scrubSecrets redacts password/token/secret assignments', () => {
    const secret = 's3cr3t-value-123456'
    const out = scrubSecrets(`password: ${secret}`)
    expect(out).not.toContain(secret)
    expect(out).toContain('[REDACTED-SECRET]')
    // Short values and non-word characters are also redacted. Fragments keep
    // literal secrets out of the file for secret scanners.
    const samples = [
      `password=${'hunter' + '2'}`,
      `PASSWORD=${'Summer'}2024!`,
      `token=${'abc'}123def`,
    ]
    for (const raw of samples) {
      const scrubbed = scrubSecrets(raw)
      expect(scrubbed).toContain('[REDACTED-SECRET]')
      expect(scrubbed).not.toContain('hunter' + '2')
      expect(scrubbed).not.toContain('Summer')
      expect(scrubbed).not.toContain('123def')
    }
  })

  it('formatRecallMarker and formatCaptureMarker follow the telemetry standard', () => {
    expect(formatRecallMarker(4, 2, 38.2)).toBe(
      '[FORESIGHT] recall · 4 memories · 2 blocks · 38ms',
    )
    expect(formatCaptureMarker(2, 'decision, preference')).toBe(
      '[FORESIGHT] captured · 2 items · decision, preference',
    )
    expect(formatGatedMarker(0.015)).toBe(
      '[FORESIGHT] recall gated · score <0.015 · directives only',
    )
  })

  it('gatingEnabled and gatingThreshold parse env', () => {
    expect(gatingEnabled({ FORESIGHT_GATED_RECALL: 'true' })).toBe(true)
    expect(gatingEnabled({ FORESIGHT_GATED_RECALL: 'false' })).toBe(false)
    expect(gatingThreshold({ FORESIGHT_GATED_RECALL_THRESHOLD: '0.03' })).toBe(0.03)
  })

  it('shouldGate respects threshold and enabled flag', () => {
    expect(shouldGate(0.01, { enabled: true, threshold: 0.015 })).toBe(true)
    expect(shouldGate(0.02, { enabled: true, threshold: 0.015 })).toBe(false)
    expect(shouldGate(0.01, { enabled: false, threshold: 0.015 })).toBe(false)
    expect(shouldGate(null, { enabled: true, threshold: 0.015 })).toBe(false)
  })

  it('formatRecallBlock wraps directives', () => {
    const block = formatRecallBlock('mem', ['## Directives'])
    expect(block).toContain('[FORESIGHT CONTINUITY CONTEXT]')
    expect(block).toContain('## Directives')
    expect(block.endsWith('[/FORESIGHT CONTINUITY CONTEXT]')).toBe(true)
  })

  it('messageText handles strings, dicts, and parts', () => {
    expect(messageText('plain')).toBe('plain')
    expect(messageText({ content: 'c' })).toBe('c')
    expect(
      messageText({
        content: [
          { type: 'text', text: 'a' },
          { type: 'text', text: 'b' },
        ],
      }),
    ).toBe('a\nb')
  })

  it('fetchRecall returns structured result', async () => {
    stubFetch(() => ({
      formatted: '## Relevant memories\n- a',
      top_score: 0.62,
      memories: [{ memory_id: 'm1' }],
      context_blocks: { pre_prompt: [{ label: 'user_preferences' }] },
    }))
    const result = await fetchRecall('hello', { credentialsPath: '/nonexistent' })
    expect(result).not.toBeNull()
    expect(result?.formatted).toContain('## Relevant')
    expect(result?.topScore).toBe(0.62)
    expect(result?.blocks).toBe(1)
    expect(result?.memories).toHaveLength(1)
    expect(result?.latencyMs).toBeGreaterThanOrEqual(0)
  })

  it('fetchRecall returns null on empty formatted', async () => {
    stubFetch(() => ({ formatted: '' }))
    expect(await fetchRecall('hello', { credentialsPath: '/nonexistent' })).toBeNull()
  })

  it('autoCaptureTurn scrubs secrets before sending', async () => {
    const spy = stubFetch(() => ({
      result: { content: [{ type: 'text', text: 'ok' }] },
    }))
    const secret = 'sk-' + 'c'.repeat(24)
    await autoCaptureTurn('s', `use key ${secret} here`, 'ok', {
      credentialsPath: '/nonexistent',
    })
    // autoCaptureTurn is fire-and-forget: wait for the background fetch.
    await vi.waitFor(() => expect(spy).toHaveBeenCalled())
    const body = JSON.stringify(spy.mock.calls[0]?.[1] ?? {})
    expect(body).not.toContain(secret)
    expect(body).toContain('[REDACTED-SECRET]')
  })
})
