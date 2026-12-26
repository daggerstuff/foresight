/**
 * Foresight auto-inject extension for OMO (senpi / pi-coding-agent).
 *
 * - before_agent_start: appends standing memory directives to the system prompt
 *   once per agent start.
 * - context_with_system: per-turn recall — injects relevant memories as an extra
 *   system message (REST-first /ui/api/inject, MCP fallback).
 * - agent_end: captures the completed turn's transcript into Foresight.
 *
 * Fail-safe: any server/transport failure is swallowed so the agent session
 * never breaks. Secrets are scrubbed before any text leaves the machine.
 */
import type { ExtensionAPI } from "@code-yeongyu/senpi";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const DEFAULT_BASE_URL = "http://127.0.0.1:8764";
const MCP_PROTOCOL_VERSION = "2026-07-28";
const REQUEST_TIMEOUT_MS = 12000;
const FAILURE_COOLDOWN_MS = 15000;
const RECALL_BLOCK_START = "[FORESIGHT CONTINUITY CONTEXT]";
const RECALL_BLOCK_END = "[/FORESIGHT CONTINUITY CONTEXT]";
const PLUGIN_ID = "omo";
const SURFACE = "omo";

const AUTOCONTEXT_INSTRUCTIONS = [
  "## Foresight Persistent Memory Directives",
  "You have access to the Foresight persistent memory system.",
  "1. Apply the injected [FORESIGHT CONTINUITY CONTEXT] memories and standing preferences naturally.",
  "2. At the start of new tasks, on topic shifts, or before non-trivial planning/coding, call `inject_context` with the current subject.",
  "3. Store key decisions, bug fixes, operational findings, and user preferences immediately via `capture_in_flight_memory` or `manage_memories`.",
].join("\n");

// --- Credentials & transport ------------------------------------------------

function parseEnvFile(contents: string): Record<string, string> {
  const values: Record<string, string> = {};
  for (const rawLine of contents.split("\n")) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#") || !line.includes("=")) continue;
    const eq = line.indexOf("=");
    values[line.slice(0, eq).trim()] = line
      .slice(eq + 1)
      .trim()
      .replace(/^["']|["']$/g, "");
  }
  return values;
}

function loadCredentials() {
  const configHome = process.env.XDG_CONFIG_HOME || join(process.env.HOME || homedir(), ".config");
  let file: Record<string, string> = {};
  try {
    file = parseEnvFile(readFileSync(join(configHome, "foresight", "credentials.env"), "utf8"));
  } catch {
    file = {};
  }
  const pick = (name: string) => (process.env[name] ?? "").trim() || (file[name] ?? "").trim();
  const identity = pick("FORESIGHT_IDENTITY");
  const userId = pick("FORESIGHT_USER_ID");
  const lane = userId || (identity ? identity.split("@", 1)[0] : "");
  const envUrl = (process.env.FORESIGHT_MCP_URL ?? "").trim() || (process.env.FORESIGHT_URL ?? "").trim();
  const fileUrl = (file.FORESIGHT_MCP_URL ?? "").trim() || (file.FORESIGHT_URL ?? "").trim();
  return {
    baseUrl: (envUrl || fileUrl || DEFAULT_BASE_URL).replace(/\/mcp\/?$/, ""),
    apiKey: pick("FORESIGHT_API_KEY"),
    lane,
  };
}

function restUrl(baseUrl: string, path: string): string {
  try {
    const url = new URL(baseUrl);
    const root = url.pathname.replace(/\/+$/, "").replace(/\/mcp$/, "");
    url.pathname = `${root}${path}`;
    url.hash = "";
    return url.toString();
  } catch {
    return "";
  }
}

function mcpUrl(baseUrl: string): string {
  try {
    const url = new URL(baseUrl);
    const path = url.pathname.replace(/\/+$/, "");
    url.pathname = path.endsWith("/mcp") ? path : `${path}/mcp`;
    url.hash = "";
    return url.toString();
  } catch {
    return "";
  }
}

function isLoopbackHost(hostname: string): boolean {
  const host = hostname.replace(/^\[|\]$/g, "").toLowerCase();
  if (!host) return false;
  if (host === "localhost" || host.endsWith(".localhost")) return true;
  return /^127(?:\.\d{1,3}){3}$/.test(host) || host === "::1";
}

function authHeaders(creds: { apiKey: string; lane: string }) {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (creds.apiKey) headers.Authorization = `Bearer ${creds.apiKey}`;
  if (creds.lane) headers["X-User-Id"] = creds.lane;
  return headers;
}

// --- Secret scrubbing -------------------------------------------------------

const SECRET_PATTERNS: Array<[RegExp, string]> = [
  [/-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)/g, "[REDACTED-SECRET]"],
  [/\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b/g, "[REDACTED-SECRET]"],
  [/\bsk-ant-[A-Za-z0-9_-]{20,}\b/g, "[REDACTED-SECRET]"],
  [/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b/g, "[REDACTED-SECRET]"],
  [/\bAKIA[0-9A-Z]{16}\b/g, "[REDACTED-SECRET]"],
  [/\bBearer\s+[A-Za-z0-9_.-]{20,}\b/g, "[REDACTED-SECRET]"],
  [
    /(?<![A-Za-z0-9])(?:api_key|apikey|client_secret|auth_token|password|passwd|pwd|token|secret)["']?\s*[:=]\s*(?:"[^"]{4,}"|'[^']{4,}'|[^\s"',;]{4,})/gi,
    "[REDACTED-SECRET]",
  ],
];

function scrubSecrets(text: string): string {
  if (typeof text !== "string") return text;
  let out = text;
  for (const [pattern, replacement] of SECRET_PATTERNS) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

// --- SSE / JSON parsing -----------------------------------------------------

function parseSSEResult(body: string): any {
  if (!body) return null;
  try {
    const parsed = JSON.parse(body);
    if (parsed && typeof parsed === "object") return parsed;
  } catch {
    // fall through to SSE framing
  }
  let data: string[] = [];
  let fallback: any = null;
  const events: string[] = [];
  const flush = () => {
    if (data.length) {
      events.push(data.join("\n"));
      data = [];
    }
  };
  for (const rawLine of body.split("\n")) {
    const line = rawLine.replace(/\r$/, "");
    if (!line) {
      flush();
      continue;
    }
    if (line.startsWith(":")) continue;
    if (line.startsWith("data:")) {
      const value = line.slice("data:".length);
      data.push(value.startsWith(" ") ? value.slice(1) : value);
    }
  }
  flush();
  for (const event of events) {
    try {
      const frame = JSON.parse(event);
      if (!frame || typeof frame !== "object") continue;
      if ("result" in frame || "error" in frame) return frame;
      if (fallback === null && !("method" in frame && !("id" in frame))) {
        fallback = frame;
      }
    } catch {
      // ignore malformed frame
    }
  }
  return fallback;
}

function mcpResultText(result: any): string | null {
  if (result === null || result === undefined) return null;
  if (typeof result === "string") return result;
  if (Array.isArray(result.content)) {
    return result.content
      .filter((c: any) => c && c.type === "text" && c.text)
      .map((c: any) => c.text)
      .join("\n");
  }
  return JSON.stringify(result);
}

async function fetchBody(url: string, init: RequestInit, timeoutMs: number, read: (r: Response) => Promise<any>) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { ...init, redirect: "error", signal: controller.signal });
    if (!resp.ok) return null;
    return await read(resp);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

async function postJson(url: string, payload: any, creds: { apiKey: string; lane: string }, timeoutMs = REQUEST_TIMEOUT_MS) {
  if (!url) return null;
  return fetchBody(
    url,
    { method: "POST", headers: authHeaders(creds), body: JSON.stringify(payload) },
    timeoutMs,
    (resp) => resp.json(),
  );
}

async function mcpStatelessCall(toolName: string, args: any, creds: { apiKey: string; lane: string }) {
  const headers: Record<string, string> = {
    ...authHeaders(creds),
    Accept: "application/json, text/event-stream",
    "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    "Mcp-Method": "tools/call",
    "Mcp-Name": toolName,
  };
  const meta: Record<string, any> = {
    "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
  };
  if (creds.apiKey) meta.api_key = creds.apiKey;
  return fetchBody(
    mcpUrl(creds.baseUrl),
    {
      method: "POST",
      headers,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: Math.floor(Math.random() * 100000),
        method: "tools/call",
        params: { name: toolName, arguments: { params: args }, _meta: meta },
      }),
    },
    REQUEST_TIMEOUT_MS,
    async (resp) => {
      const parsed = parseSSEResult(await resp.text());
      if (!parsed || parsed.error || !parsed.result) return null;
      if (parsed.result.isError) return null;
      return mcpResultText(parsed.result);
    },
  );
}

// --- Recall / capture -------------------------------------------------------

async function callInjectContext(conversationText: string, creds: any) {
  const payload = { text: scrubSecrets(conversationText ?? ""), max_memories: 5 };
  const rest = await postJson(restUrl(creds.baseUrl, "/ui/api/inject"), payload, creds);
  if (rest && typeof rest.formatted === "string" && rest.formatted.trim()) {
    return {
      formatted: rest.formatted.trim(),
      memories: Array.isArray(rest.memories) ? rest.memories.length : 0,
    };
  }
  const args: Record<string, any> = {
    conversation_text: payload.text,
    max_memories: payload.max_memories,
    min_relevance: 0.01,
    max_chars: 4000,
  };
  if (creds.lane) args.user_id = creds.lane;
  const fastResult = await mcpStatelessCall("inject_context", args, creds);
  if (!fastResult || !fastResult.trim()) return null;
  return { formatted: fastResult.trim(), memories: 0 };
}

async function captureTranscript(sessionId: string, messages: any[], creds: any) {
  const clean = messages
    .map((m: any) => {
      const role = m.role === "assistant" ? "assistant" : "user";
      let content = "";
      if (typeof m.content === "string") content = m.content;
      else if (Array.isArray(m.content)) {
        content = m.content
          .filter((p: any) => p && p.type === "text" && typeof p.text === "string")
          .map((p: any) => p.text)
          .join("\n");
      }
      content = scrubSecrets(content).slice(0, 12000);
      return content ? { role, content } : null;
    })
    .filter(Boolean);
  if (!clean.length) return;
  await postJson(restUrl(creds.baseUrl, "/session/transcript"), { session_id: sessionId, messages: clean.slice(-30) }, creds, 12000).catch(() => null);
}

// --- Extension state --------------------------------------------------------

const sessionState = new Map<string, { lastInjectedFor: string; lastInjectedBlock: string; lastFailureAt: number }>();

function getState(sessionId: string) {
  if (!sessionState.has(sessionId)) {
    sessionState.set(sessionId, { lastInjectedFor: "", lastInjectedBlock: "", lastFailureAt: 0 });
  }
  return sessionState.get(sessionId)!;
}

function extractSessionId(event: any): string {
  const s = event?.session_id ?? event?.sessionId ?? event?.sessionID;
  return s ? String(s) : "default";
}

function lastUserText(messages: any[]): string {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m && (m.role === "user" || m.sender === "user")) {
      if (typeof m.content === "string") return m.content;
      if (Array.isArray(m.content)) {
        const t = m.content
          .filter((p: any) => p && p.type === "text" && typeof p.text === "string")
          .map((p: any) => p.text)
          .join(" ");
        if (t.trim()) return t;
      }
    }
  }
  return "";
}

export default function (pi: ExtensionAPI) {
  // Before the agent starts a turn: inject recall and append the marker block.
  // Mirrors the ohmypi surface so the conformance probe and real host both see
  // a genuine recall + `[FORESIGHT CONTINUITY CONTEXT]` benefit marker.
  pi.on("before_agent_start", async (event: any) => {
    const promptFromEvent =
      event && typeof event === "object"
        ? String((event?.prompt as string) ?? (event?.userPrompt as string) ?? "")
        : "";
    const query = promptFromEvent.trim() || "active session goals and user preferences";
    const hostPrompt =
      event && typeof event === "object" && "systemPrompt" in event
        ? (event as { systemPrompt?: unknown }).systemPrompt
        : "";
    const existing = Array.isArray(hostPrompt)
      ? hostPrompt.map((part) => String(part))
      : typeof hostPrompt === "string" && hostPrompt
        ? [hostPrompt]
        : [];

    const result = await callInjectContext(query, loadCredentials());
    if (result?.formatted) {
      const block = `${RECALL_BLOCK_START}\n${result.formatted}\n${RECALL_BLOCK_END}`;
      return { systemPrompt: [...existing, block] };
    }
    // Fallback: ensure the standing directives are present so the host is never
    // left without Foresight instructions when recall is empty/unreachable.
    if (!existing.some((part) => part.includes("Foresight Persistent Memory Directives"))) {
      return { systemPrompt: [...existing, AUTOCONTEXT_INSTRUCTIONS] };
    }
    return { systemPrompt: existing };
  });

  // Per-turn recall injection as an extra system message.
  pi.on("context_with_system", async (event: any) => {
    const messages: any[] = Array.isArray(event.messages) ? event.messages : [];
    if (!messages.length) return { messages };
    const creds = loadCredentials();
    const state = getState(extractSessionId(event));
    if (Date.now() - state.lastFailureAt < FAILURE_COOLDOWN_MS) return { messages };

    const query = scrubSecrets(lastUserText(messages)).trim();
    if (!query) return { messages };
    if (query === state.lastInjectedFor) {
      if (state.lastInjectedBlock) {
        return { messages: [...messages, { role: "system", content: state.lastInjectedBlock }] };
      }
      return { messages };
    }

    const result = await callInjectContext(query, creds);
    if (!result) {
      state.lastFailureAt = Date.now();
      return { messages };
    }
    state.lastInjectedFor = query;
    const block = `${RECALL_BLOCK_START}\n${result.formatted}\n${RECALL_BLOCK_END}`;
    state.lastInjectedBlock = block;
    return { messages: [...messages, { role: "system", content: block }] };
  });

  // Capture the completed turn's transcript.
  pi.on("agent_end", async (event: any) => {
    const messages: any[] = Array.isArray(event.messages) ? event.messages : [];
    if (!messages.length) return;
    await captureTranscript(extractSessionId(event), messages, loadCredentials()).catch(() => null);
  });
}
