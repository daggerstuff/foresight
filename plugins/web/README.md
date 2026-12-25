# Foresight Web Connector (REST/OAuth fallback)

A hosted REST connector for web-based clients — browser widgets, mobile web
views, and Node scripts — that cannot run a native Foresight plugin. It lets
your app inject continuity context, capture sessions, and record telemetry
against Foresight over `Authorization: Bearer` auth (an API key or an OAuth
access token) plus the `X-User-Id` memory-lane header.

## When to use this

Use the web connector when your client is a web app (not a coding agent with a
local config). For coding agents, use the native plugin for your agent
(Claude Code, Cursor, Codex, Goose, Smelt, …) — those also wire hooks, skills,
and automatic transcript capture.

## Endpoint

| What | URL |
| --- | --- |
| Local server (default) | `http://127.0.0.1:8764` |
| Hosted public endpoint | `https://foresight.pixelated.love` |

REST routes: `/ui/api/inject`, `/ui/api/capture`, `/session/transcript`,
`/ui/api/telemetry/event`, `/health`.

## Using connector.js

```html
<script type="module">
  import { ForesightConnector } from './connector.js';

  const fs = new ForesightConnector({
    baseUrl: 'https://foresight.pixelated.love',
    apiKey: 'your-api-key-or-oauth-token',   // Bearer
    lane: 'alice',                           // X-User-Id memory lane
  });

  // Inject continuity context for the current prompt.
  const context = await fs.injectContext('where were we on the manifest?');

  // Capture a session transcript for distillation.
  await fs.captureTranscript({ sessionId: 'web-123', messages: [{ role: 'user', content: '...' }] });

  // Record a plugin benefit/health event.
  await fs.trackEvent('web.inject', { plugin: 'web', surface: 'widget', fields: { ok: true } });
</script>
```

The connector is fail-safe: every call resolves to `null`/`false` on failure,
so a down Foresight server never breaks the host page.

## OAuth (hosted endpoint)

The hosted endpoint supports OAuth 2.0 (authorization code + PKCE) with dynamic
client registration:

- Authorization-server metadata: `/.well-known/oauth-authorization-server`
- Protected-resource metadata: `/.well-known/oauth-protected-resource`
- Dynamic client registration: `/register`

Complete the OAuth flow in the browser to receive an access token, then pass it
as `apiKey` (Bearer) to the connector. Utility/backend scripts can instead use
a Foresight API key (`foresight user create`) as the Bearer token.

## Install / uninstall

Copy `connector.js` into your app and import it — there is nothing to install on
the Foresight side. Remove the file to uninstall; the hosted endpoint stays.
