/**
 * Foresight Web Connector (FOR-85) — REST/OAuth fallback for web-based clients.
 *
 * A small, dependency-free helper for browser or Node clients that cannot run a
 * native Foresight plugin. It talks to the hosted Foresight REST surface over
 * `Authorization: Bearer <key>` (API key or OAuth access token) plus the
 * `X-User-Id` memory-lane header.
 *
 * Fail-safe: every call resolves to `null`/`false` on failure so a down
 * Foresight server never breaks the host page.
 */

export class ForesightConnector {
  /**
   * @param {object} opts
   * @param {string} opts.baseUrl Foresight server origin (default http://127.0.0.1:8764)
   * @param {string} [opts.apiKey] Bearer token (API key or OAuth access token)
   * @param {string} [opts.lane]  memory lane, e.g. "alice" (X-User-Id)
   */
  constructor({ baseUrl = 'http://127.0.0.1:8764', apiKey = '', lane = '' } = {}) {
    this.baseUrl = baseUrl.replace(/\/$/, '');
    this.apiKey = apiKey;
    this.lane = lane;
  }

  headers() {
    const h = { 'Content-Type': 'application/json' };
    if (this.apiKey) h['Authorization'] = `Bearer ${this.apiKey}`;
    if (this.lane) h['X-User-Id'] = this.lane;
    return h;
  }

  async post(path, body) {
    try {
      const res = await fetch(this.baseUrl + path, {
        method: 'POST',
        headers: this.headers(),
        body: JSON.stringify(body),
      });
      if (!res.ok) return null;
      const text = await res.text();
      return text ? JSON.parse(text) : true;
    } catch {
      return null;
    }
  }

  /** Inject continuity context for a prompt (server-side memory lookup). */
  async injectContext(text, { maxMemories = 6 } = {}) {
    return this.post('/ui/api/inject', { text, max_memories: maxMemories });
  }

  /** Capture a short in-flight text snippet. Returns boolean. */
  async captureText(text, { sessionId = '', messages = null } = {}) {
    const payload = { text, session_id: sessionId };
    if (messages) payload.messages = messages;
    const r = await this.post('/ui/api/capture', payload);
    return r === true;
  }

  /** Capture a full session transcript for distillation. Returns boolean. */
  async captureTranscript({ sessionId, messages }) {
    const r = await this.post('/session/transcript', { session_id: sessionId, messages });
    return r === true;
  }

  /**
   * Record a plugin benefit/health event. Returns boolean.
   * `fields` must hold small scalars (counts, scores, booleans) only — never
   * memory content, titles, or bodies. See plugins/telemetry/README.md.
   */
  async trackEvent(name, { plugin = 'web', surface = 'medium', latencyMs = null, fields = {} } = {}) {
    const payload = { event: name, plugin, surface };
    if (latencyMs != null) payload.latency_ms = latencyMs;
    if (Object.keys(fields).length) payload.fields = fields;
    const r = await this.post('/ui/api/telemetry/event', payload);
    return r === true;
  }
}
