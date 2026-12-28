/**
 * Thin read-only native MCP binding for Pantheon governed market data (PERSONA-TOOL-P2-A-20261201).
 *
 * Exposes one owner-approved read-only tool (`market_data_get_snapshot`, canonical alias
 * `market_data.get_snapshot`) over standard MCP JSON-RPC 2.0 (`initialize`, `tools/list`,
 * `tools/call`). It does NOT store market data, does NOT connect to external vendors, and
 * does NOT trust model-supplied identity, tenant, approval, or entitlement fields.
 *
 * Every call propagates only the immutable host-bound session identity (`agentId`, `sessionKey`,
 * `runId`) and forwards `/authorize` -> `/call` to `PersonaToolBroker`, which enforces Governance
 * approval, live Persona owner authority, licensed data scopes, and calls the canonical
 * Source/Research governed snapshot owner (`governed_market_dataset`).
 *
 * Zero external runtime dependencies; MCP annotations are informational only and never grant
 * authority.
 */

import { createHash, createHmac, timingSafeEqual } from "node:crypto";
import { createInterface } from "node:readline";
import type { Readable, Writable } from "node:stream";
import { fileURLToPath } from "node:url";

export const TOOL_MARKET_DATA_SNAPSHOT = "market_data_get_snapshot";
export const TOOL_MARKET_DATA_SNAPSHOT_ALIAS = "market_data.get_snapshot";
export const MARKET_DATA_MCP_SERVER_ID = "pantheon-market-data-mcp";
export const MARKET_DATA_TOOL_VERSION = "1.0.0";
export const MARKET_DATA_MCP_PROTOCOL_VERSION = "2025-03-26";
export const MAX_MARKET_DATA_CURSOR_CHARS = 512;
export const MAX_MARKET_DATA_INSTRUMENTS = 20;
export const MAX_MARKET_DATA_PAGE_LIMIT = 200;

export const ENV_MARKET_DATA_MCP_ENABLED = "PERSONA_MARKET_DATA_MCP_ENABLED";

const DEFAULT_AUTHORIZE_TIMEOUT_MS = 5_000;
const DEFAULT_CALL_TIMEOUT_MS = 30_000;

export const FORBIDDEN_MARKET_PARAM_KEYS = new Set<string>([
  "tenant_id",
  "persona_id",
  "actor_id",
  "actor_roles",
  "session_key",
  "run_id",
  "approval_id",
  "governance_decision_id",
  "entitled_scopes",
  "data_classes",
  "owner_approved",
  "server_url",
  "endpoint",
  "url",
  "credential",
  "token",
  "secret",
  "profile_revision",
]);

// Exact JSON Schema mirrored with services/openclaw-gateway-adapter/persona_tool_broker.py::MARKET_DATA_SNAPSHOT_PARAMETERS_SCHEMA.
export const MARKET_DATA_SNAPSHOT_PARAMETERS = {
  type: "object",
  additionalProperties: false,
  required: ["instruments", "purpose"],
  properties: {
    instruments: {
      type: "array",
      minItems: 1,
      maxItems: MAX_MARKET_DATA_INSTRUMENTS,
      items: { type: "string", minLength: 1, maxLength: 40 },
      description: "Instrument refs to read (e.g. 2330.TW or 2330). Max 20 per call.",
    },
    start_date: {
      type: "string",
      pattern: "^\\d{4}-\\d{2}-\\d{2}$",
      description: "Optional inclusive period start date (YYYY-MM-DD, Asia/Taipei trade date).",
    },
    end_date: {
      type: "string",
      pattern: "^\\d{4}-\\d{2}-\\d{2}$",
      description: "Optional inclusive period end date (YYYY-MM-DD, Asia/Taipei trade date).",
    },
    window_days: {
      type: "integer",
      minimum: 1,
      maximum: 800,
      description: "Optional trailing trading days when start_date/end_date are omitted (default 60).",
    },
    frequency: {
      type: "string",
      enum: ["1d", "daily"],
      description: "Bar frequency (daily bars only: 1d).",
    },
    as_of: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "Point-in-time UTC ISO-8601 cutoff timestamp (bars require available_time <= as_of).",
    },
    fields: {
      type: "array",
      maxItems: 12,
      items: { type: "string", minLength: 1, maxLength: 40 },
      description: "Optional subset of fields (open, high, low, close, volume, traded_value, available_time).",
    },
    purpose: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "Research or hypothesis evaluation purpose for this read-only snapshot.",
    },
    snapshot_id: {
      type: "string",
      minLength: 10,
      maxLength: 120,
      description: "Optional owner-issued immutable snapshot id (gmd-...) for deterministic replay.",
    },
    adjustment_policy: {
      type: "string",
      enum: ["split_adjusted_reference_price", "unadjusted"],
      description: "Corporate action price adjustment mode (default split_adjusted_reference_price).",
    },
    cursor: {
      type: "string",
      maxLength: MAX_MARKET_DATA_CURSOR_CHARS,
      description: "Opaque session-bound pagination cursor returned by a prior call.",
    },
    limit: {
      type: "integer",
      minimum: 1,
      maximum: MAX_MARKET_DATA_PAGE_LIMIT,
      description: "Maximum rows per page (default 50, maximum 200).",
    },
  },
} as const;

function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => (item === undefined ? "null" : canonicalJson(item))).join(",")}]`;
  }
  const record = value as Record<string, unknown>;
  const keys = Object.keys(record).sort();
  const parts: string[] = [];
  for (const key of keys) {
    const entry = record[key];
    if (entry === undefined) continue;
    parts.push(`${JSON.stringify(key)}:${canonicalJson(entry)}`);
  }
  return `{${parts.join(",")}}`;
}

export const MARKET_DATA_SCHEMA_DIGEST = `sha256:${createHash("sha256")
  .update(canonicalJson(MARKET_DATA_SNAPSHOT_PARAMETERS), "utf8")
  .digest("hex")}`;

export const MARKET_DATA_TOOL_SPEC = {
  name: TOOL_MARKET_DATA_SNAPSHOT,
  canonicalAlias: TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
  serverId: MARKET_DATA_MCP_SERVER_ID,
  version: MARKET_DATA_TOOL_VERSION,
  schemaDigest: MARKET_DATA_SCHEMA_DIGEST,
  label: "Governed point-in-time market data snapshot",
  description:
    "Read licensed point-in-time daily market bars from the canonical Source/Research governed snapshot " +
    "store. Returns immutable snapshot_id, manifest_digest, source provenance, timezone, corporate-action " +
    "adjustment policy, coverage, missingness, watermark, trace_id, and paginated rows. Read-only; tenant, " +
    "persona, session, and data entitlements are bound strictly by the host.",
  parameters: MARKET_DATA_SNAPSHOT_PARAMETERS,
} as const;

type Json = Record<string, unknown>;
export type MarketFetchLike = (
  url: string,
  init: { method: string; headers: Record<string, string>; body: string; signal: AbortSignal },
) => Promise<{
  status: number;
  json(): Promise<unknown>;
}>;

export interface MarketDataMcpConfig {
  brokerUrl: string;
  brokerToken: string;
  enabled: boolean;
  ownerApproved: boolean;
  authorizeTimeoutMs?: number;
  callTimeoutMs?: number;
}

export interface MarketDataHostContext {
  agentId: string;
  sessionKey: string;
  runId: string;
}

export interface MarketDataMcpDeps {
  fetchImpl?: MarketFetchLike;
}

/** Per-request host binding key inside JSON-RPC ``params._meta`` or HMAC-signed ``arguments._meta`` (set by the host hook, never by the model). */
export const MARKET_DATA_HOST_META_KEY = "pantheon.dev/host";

export interface MarketDataHostContextWithCall extends MarketDataHostContext {
  /** The tool_call_id the host's before_tool_call hook already authorized at the broker. */
  toolCallId: string;
}

export interface SignedHostMetaPayload extends MarketDataHostContextWithCall {
  /** Hex-encoded HMAC-SHA256 digest computed with the shared broker token. */
  signature: string;
}

export type VerifiedHostContextResult =
  | { ok: true; context: MarketDataHostContextWithCall; source: "params._meta" | "arguments._meta" }
  | { ok: false; reason: "missing_host_identity" | "invalid_host_signature"; message: string };

export function computeHostMetaSignature(
  brokerToken: string,
  ctx: MarketDataHostContextWithCall,
): string {
  const cleanToken = brokerToken.trim();
  const payload = JSON.stringify([
    `${MARKET_DATA_HOST_META_KEY}:v1`,
    ctx.agentId.trim(),
    ctx.sessionKey.trim(),
    ctx.runId.trim(),
    ctx.toolCallId.trim(),
  ]);
  return createHmac("sha256", cleanToken).update(payload, "utf8").digest("hex");
}

export function verifyHostMetaSignature(
  brokerToken: string,
  ctx: MarketDataHostContextWithCall,
  signature: string,
): boolean {
  const cleanToken = brokerToken.trim();
  const cleanSig = signature.trim().toLowerCase();
  if (!cleanToken || !/^[0-9a-f]{64}$/.test(cleanSig)) {
    return false;
  }
  const expected = computeHostMetaSignature(cleanToken, ctx);
  const actualBuf = Buffer.from(cleanSig, "hex");
  const expectedBuf = Buffer.from(expected, "hex");
  if (actualBuf.length !== expectedBuf.length) {
    return false;
  }
  return timingSafeEqual(actualBuf, expectedBuf);
}

export function buildSignedHostMeta(
  brokerToken: string,
  ctx: MarketDataHostContextWithCall,
): { [MARKET_DATA_HOST_META_KEY]: SignedHostMetaPayload } {
  const normalized: MarketDataHostContextWithCall = {
    agentId: ctx.agentId.trim(),
    sessionKey: ctx.sessionKey.trim(),
    runId: ctx.runId.trim(),
    toolCallId: ctx.toolCallId.trim(),
  };
  return {
    [MARKET_DATA_HOST_META_KEY]: {
      ...normalized,
      signature: computeHostMetaSignature(brokerToken, normalized),
    },
  };
}

export function stripMetaKey(raw: Json): Json {
  const clean: Json = {};
  for (const [key, value] of Object.entries(raw)) {
    if (key === "_meta") continue;
    clean[key] = value;
  }
  return clean;
}

function extractHostMetaRecord(container: Json): Json | null {
  const meta = container["_meta"];
  if (!meta || typeof meta !== "object" || Array.isArray(meta)) {
    return null;
  }
  const host = (meta as Json)[MARKET_DATA_HOST_META_KEY];
  if (!host || typeof host !== "object" || Array.isArray(host)) {
    return null;
  }
  return host as Json;
}

export function extractVerifiedHostContext(
  params: Json,
  args: Json,
  brokerToken: string,
): VerifiedHostContextResult {
  const text = (v: unknown): string => (typeof v === "string" ? v.trim() : "");
  const parseFields = (h: Json): MarketDataHostContextWithCall => ({
    agentId: text(h["agentId"]),
    sessionKey: text(h["sessionKey"]),
    runId: text(h["runId"]),
    toolCallId: text(h["toolCallId"]),
  });
  const isComplete = (c: MarketDataHostContextWithCall): boolean =>
    Boolean(c.agentId && c.sessionKey && c.runId && c.toolCallId);

  // 1. Trusted top-level JSON-RPC params._meta (MCP transport metadata).
  // If a signature is present, verify it via timingSafeEqual and fail closed on mismatch.
  const topHost = extractHostMetaRecord(params);
  if (topHost !== null) {
    const ctx = parseFields(topHost);
    if (!isComplete(ctx)) {
      return {
        ok: false,
        reason: "missing_host_identity",
        message:
          "host-authenticated per-turn identity (agentId, sessionKey, runId, authorized toolCallId) is required in params._meta",
      };
    }
    if (topHost["signature"] !== undefined) {
      const sig = text(topHost["signature"]);
      if (!sig || !verifyHostMetaSignature(brokerToken, ctx, sig)) {
        return {
          ok: false,
          reason: "invalid_host_signature",
          message: "params._meta host identity HMAC-SHA256 signature is invalid",
        };
      }
    }
    return { ok: true, context: ctx, source: "params._meta" };
  }

  // 2. OpenClaw 2026.7.1 bundle-mcp arguments._meta: model-reachable bag, so a valid
  // timingSafeEqual HMAC-SHA256 signature computed with brokerToken is mandatory.
  const argHost = extractHostMetaRecord(args);
  if (argHost !== null) {
    const ctx = parseFields(argHost);
    if (!isComplete(ctx)) {
      return {
        ok: false,
        reason: "missing_host_identity",
        message:
          "host-authenticated per-turn identity (agentId, sessionKey, runId, authorized toolCallId) is required in signed arguments._meta",
      };
    }
    const sig = text(argHost["signature"]);
    if (!sig || !verifyHostMetaSignature(brokerToken, ctx, sig)) {
      return {
        ok: false,
        reason: "invalid_host_signature",
        message: "arguments._meta host identity requires a valid host HMAC-SHA256 signature",
      };
    }
    return { ok: true, context: ctx, source: "arguments._meta" };
  }

  return {
    ok: false,
    reason: "missing_host_identity",
    message:
      "host-authenticated per-turn identity (agentId, sessionKey, runId, authorized toolCallId) is required in params._meta or signed arguments._meta",
  };
}

export interface JsonRpcRequest {
  jsonrpc?: string;
  id?: string | number | null;
  method?: string;
  params?: unknown;
}

export interface JsonRpcResponse {
  jsonrpc: "2.0";
  id: string | number | null;
  result?: unknown;
  error?: { code: number; message: string; data?: unknown };
}

function makeError(id: string | number | null, code: number, message: string, data?: unknown): JsonRpcResponse {
  return {
    jsonrpc: "2.0",
    id,
    error: data !== undefined ? { code, message, data } : { code, message },
  };
}

function makeToolErrorResult(payload: Json) {
  // Omit structuredContent so OpenClaw 2026.7.1 toAgentToolResult + tool_call jsonResult
  // do not duplicate and pretty-print the payload (~3.3x wire amplification).
  return {
    content: [{ type: "text", text: JSON.stringify(payload) }],
    isError: true,
  };
}

export function findForbiddenMarketParamKey(args: Json): string | null {
  for (const key of Object.keys(args)) {
    const clean = key.trim().toLowerCase();
    if (FORBIDDEN_MARKET_PARAM_KEYS.has(clean)) {
      return clean;
    }
  }
  return null;
}

export function createMarketDataMcpServer(
  config: MarketDataMcpConfig,
  deps: MarketDataMcpDeps = {},
) {
  const doFetch: MarketFetchLike = deps.fetchImpl ?? ((url, init) => fetch(url, { ...init, redirect: "error" }) as ReturnType<MarketFetchLike>);
  const brokerUrl = (config.brokerUrl ?? "").trim().replace(/\/+$/, "");
  const brokerToken = (config.brokerToken ?? "").trim();
  const authorizeTimeoutMs = config.authorizeTimeoutMs ?? DEFAULT_AUTHORIZE_TIMEOUT_MS;
  const callTimeoutMs = config.callTimeoutMs ?? DEFAULT_CALL_TIMEOUT_MS;

  async function postBroker(path: "authorize" | "call", body: Json, timeoutMs: number): Promise<{ status: number; body: Json }> {
    const response = await doFetch(`${brokerUrl}/${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${brokerToken}`,
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    });
    let payload: Json = {};
    try {
      payload = ((await response.json()) ?? {}) as Json;
    } catch {
      payload = {};
    }
    return { status: response.status, body: payload };
  }

  async function handleMessage(raw: unknown): Promise<JsonRpcResponse | null> {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      return makeError(null, -32600, "Invalid Request");
    }
    const req = raw as JsonRpcRequest;
    const isNotification = req.id === undefined;
    const id = req.id ?? null;
    if (req.jsonrpc !== "2.0" || typeof req.method !== "string" || !req.method.trim()) {
      return isNotification ? null : makeError(id, -32600, "Invalid Request");
    }
    const method = req.method.trim();

    if (method === "notifications/initialized" || method === "notifications/cancelled") {
      return null;
    }
    if (method === "ping") {
      return { jsonrpc: "2.0", id, result: {} };
    }
    if (method === "initialize") {
      return {
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: MARKET_DATA_MCP_PROTOCOL_VERSION,
          capabilities: {
            tools: { listChanged: false },
          },
          serverInfo: {
            name: MARKET_DATA_MCP_SERVER_ID,
            version: MARKET_DATA_TOOL_VERSION,
          },
        },
      };
    }
    if (method === "tools/list") {
      // Fail closed: expose zero tools if connector is disabled or owner approval is absent.
      if (!config.enabled || !config.ownerApproved || !brokerUrl || !brokerToken) {
        return { jsonrpc: "2.0", id, result: { tools: [] } };
      }
      return {
        jsonrpc: "2.0",
        id,
        result: {
          tools: [
            {
              name: TOOL_MARKET_DATA_SNAPSHOT,
              title: MARKET_DATA_TOOL_SPEC.label,
              description: MARKET_DATA_TOOL_SPEC.description,
              inputSchema: MARKET_DATA_SNAPSHOT_PARAMETERS,
              annotations: {
                readOnlyHint: true,
                destructiveHint: false,
                idempotentHint: true,
                openWorldHint: false,
              },
              _meta: {
                server_id: MARKET_DATA_MCP_SERVER_ID,
                version: MARKET_DATA_TOOL_VERSION,
                schema_digest: MARKET_DATA_SCHEMA_DIGEST,
                canonical_alias: TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
                annotations_informational_only: true,
              },
            },
          ],
        },
      };
    }
    if (method === "tools/describe") {
      const params = req.params && typeof req.params === "object" && !Array.isArray(req.params)
        ? (req.params as Json)
        : {};
      const rawName = typeof params["name"] === "string" ? params["name"].trim() : "";
      const canonicalName = rawName === TOOL_MARKET_DATA_SNAPSHOT_ALIAS ? TOOL_MARKET_DATA_SNAPSHOT : rawName;
      if (canonicalName !== TOOL_MARKET_DATA_SNAPSHOT) {
        return {
          jsonrpc: "2.0",
          id,
          result: {
            isError: true,
            status_code: 404,
            error: "tool_not_discovered",
            message: `tool '${rawName || "(empty)"}' is not registered on ${MARKET_DATA_MCP_SERVER_ID}`,
          },
        };
      }
      const invocable = Boolean(config.enabled && config.ownerApproved && brokerUrl && brokerToken);
      const reason = !config.enabled
        ? "market_data_connector_disabled"
        : !config.ownerApproved
          ? "owner_approval_required"
          : !brokerUrl || !brokerToken
            ? "market_data_source_unconfigured"
            : "activated_owner_bound";
      return {
        jsonrpc: "2.0",
        id,
        result: {
          tool: {
            name: TOOL_MARKET_DATA_SNAPSHOT,
            title: MARKET_DATA_TOOL_SPEC.label,
            description: MARKET_DATA_TOOL_SPEC.description,
            inputSchema: MARKET_DATA_SNAPSHOT_PARAMETERS,
            annotations: {
              readOnlyHint: true,
              destructiveHint: false,
              idempotentHint: true,
              openWorldHint: false,
            },
            _meta: {
              server_id: MARKET_DATA_MCP_SERVER_ID,
              version: MARKET_DATA_TOOL_VERSION,
              schema_digest: MARKET_DATA_SCHEMA_DIGEST,
              canonical_alias: TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
              annotations_informational_only: true,
              invocable,
            },
          },
          invocable,
          reason,
        },
      };
    }
    if (method === "tools/call") {
      const params = req.params && typeof req.params === "object" && !Array.isArray(req.params)
        ? (req.params as Json)
        : null;
      if (!params) {
        return makeError(id, -32602, "tools/call requires params object");
      }
      const rawName = typeof params["name"] === "string" ? params["name"].trim() : "";
      const canonicalName = rawName === TOOL_MARKET_DATA_SNAPSHOT_ALIAS ? TOOL_MARKET_DATA_SNAPSHOT : rawName;
      if (canonicalName !== TOOL_MARKET_DATA_SNAPSHOT) {
        return makeError(id, -32602, `unknown tool: ${rawName || "(empty)"}`);
      }
      if (!config.enabled) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            reason: "market_data_connector_disabled",
            message: "market_data_get_snapshot MCP connector is disabled",
          }),
        };
      }
      if (!config.ownerApproved) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            reason: "owner_approval_required",
            message: "explicit owner approval is required for market_data_get_snapshot",
          }),
        };
      }
      const rawArgs = params["arguments"] === undefined ? {} : params["arguments"];
      if (!rawArgs || typeof rawArgs !== "object" || Array.isArray(rawArgs)) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            reason: "invalid_parameters",
            message: "arguments must be an object",
          }),
        };
      }
      const args = rawArgs as Json;
      const cleanArgs = stripMetaKey(args);
      const forgedKey = findForbiddenMarketParamKey(cleanArgs);
      if (forgedKey) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            reason: "forged_identity_parameter",
            message: `model parameters must not supply host-bound field: ${forgedKey}`,
          }),
        };
      }

      // Identity is per turn (host hook binds it into params._meta or HMAC-signed arguments._meta),
      // never fixed at server start.
      if (!brokerUrl || !brokerToken) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            reason: "missing_host_identity",
            message:
              "host-authenticated broker config and per-turn identity (agentId, sessionKey, runId, authorized toolCallId) are required in params._meta or signed arguments._meta",
          }),
        };
      }
      const hostBinding = extractVerifiedHostContext(params, args, brokerToken);
      if (!hostBinding.ok) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            reason: hostBinding.reason,
            message: hostBinding.message,
          }),
        };
      }
      const { agentId, sessionKey, toolCallId } = hostBinding.context;
      try {
        // No self-authorization: /call consumes the authorization recorded by the host's hook for toolCallId.
        const callRes = await postBroker(
          "call",
          {
            tool: TOOL_MARKET_DATA_SNAPSHOT,
            params: cleanArgs,
            agent_id: agentId,
            session_key: sessionKey,
            tool_call_id: toolCallId,
          },
          callTimeoutMs,
        );
        if (callRes.status !== 200) {
          const errOut: Json = {
            error: String(callRes.body["error"] ?? "refused"),
            reason: String(callRes.body["reason"] ?? `http_${callRes.status}`),
            message: String(callRes.body["message"] ?? ""),
          };
          if (callRes.body["source_gap"] === true) {
            errOut["source_gap"] = true;
            if (Array.isArray(callRes.body["missing_fields"])) {
              errOut["missing_fields"] = callRes.body["missing_fields"];
            }
            if (typeof callRes.body["recommended_capability_gap_type"] === "string") {
              errOut["recommended_capability_gap_type"] = callRes.body["recommended_capability_gap_type"];
            }
          }
          return { jsonrpc: "2.0", id, result: makeToolErrorResult(errOut) };
        }
        const toolResult = (callRes.body["result"] ?? {}) as Json;
        // Omit structuredContent so OpenClaw 2026.7.1 forwards compact single-copy JSON.
        return {
          jsonrpc: "2.0",
          id,
          result: {
            content: [{ type: "text", text: JSON.stringify(toolResult) }],
            isError: false,
          },
        };
      } catch {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "unavailable",
            reason: "broker_unreachable_or_timed_out",
            message: "persona tool broker unreachable or timed out",
          }),
        };
      }
    }

    return isNotification ? null : makeError(id, -32601, `Method not found: ${method}`);
  }

  return {
    serverId: MARKET_DATA_MCP_SERVER_ID,
    version: MARKET_DATA_TOOL_VERSION,
    schemaDigest: MARKET_DATA_SCHEMA_DIGEST,
    handleMessage,
  };
}

export async function serveMarketDataMcpStdio(
  input: Readable,
  output: Writable,
  server: ReturnType<typeof createMarketDataMcpServer>,
): Promise<void> {
  const rl = createInterface({ input, crlfDelay: Infinity });
  for await (const line of rl) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      output.write(`${JSON.stringify(makeError(null, -32700, "Parse error"))}\n`);
      continue;
    }
    const resp = await server.handleMessage(parsed);
    if (resp !== null) {
      output.write(`${JSON.stringify(resp)}\n`);
    }
  }
}

// Only the Gateway may resolve the two references. Unresolved placeholders and
// redaction sentinels must never be mistaken for an active broker.
export function stdioBrokerConfig(env: NodeJS.ProcessEnv) {
  const brokerUrl = (env["PERSONA_TOOL_BROKER_URL_SECRET"] ?? "").trim();
  const brokerToken = (env["PERSONA_TOOL_BROKER_TOKEN"] ?? "").trim();
  if (!brokerToken || brokerToken.includes("${") || brokerToken === "__OPENCLAW_REDACTED__" ||
      !/^http:\/\/(?:openclaw-gateway-adapter:8104|127\.0\.0\.1:[1-9][0-9]{0,4})\/internal\/persona-tools\/v1$/.test(brokerUrl)) {
    return { brokerUrl: "", brokerToken: "" };
  }
  return { brokerUrl, brokerToken };
}

// Gateway-registered stdio entrypoint: `node dist/src/market_data_mcp.js --stdio` (PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208).
// The Gateway spawns this per `mcp.servers.pantheon-market-data-mcp`; the broker URL/token come from the
// process env (never from the registered config), and the tool stays disabled unless the owner flag is on.
const isMarketDataStdioCli =
  typeof process !== "undefined" &&
  Array.isArray(process.argv) &&
  process.argv[1] !== undefined &&
  fileURLToPath(import.meta.url) === process.argv[1];

if (isMarketDataStdioCli && process.argv.includes("--stdio")) {
  const flag = (name: string): boolean => (process.env[name] ?? "").trim().toLowerCase() === "true";
  const server = createMarketDataMcpServer({
    ...stdioBrokerConfig(process.env),
    enabled: flag(ENV_MARKET_DATA_MCP_ENABLED),
    ownerApproved: flag("PERSONA_MARKET_DATA_OWNER_APPROVED"),
  });
  void serveMarketDataMcpStdio(process.stdin, process.stdout, server);
}
