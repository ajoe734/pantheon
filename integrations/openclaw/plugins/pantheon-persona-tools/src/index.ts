/**
 * Pantheon persona tools (design H9 / P0-B).
 *
 * Registers four agent tools - persona_memory_recall, persona_mental_model_read,
 * persona_capability_snapshot, persona_proposal_submit - and forwards every call,
 * with the host-provided agent id, run id and session key, to the Pantheon adapter
 * broker over the internal network. The broker (not this plugin) resolves the
 * persona, enforces the tool profile and run purpose, reads memory or capability
 * snapshots and records the call. This plugin holds only the broker secret from
 * its own plugin config: no memory or persona-service credential, no Hindsight
 * path, no write path. There is no reflect tool; the persona reasons itself.
 *
 * A before_tool_call hook (same plugin) asks the broker to authorize each
 * Pantheon tool call and blocks on any refusal, handler error or timeout, so a
 * call from an agent that is not a registered persona agent, or to a tool outside
 * that persona's profile, never reaches execute().
 *
 * The plugin has no runtime import from the OpenClaw SDK: it exports the plain
 * plugin entry object, so it loads from a path without dependency resolution.
 */

import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";
import {
  createMarketDataMcpServer,
  MARKET_DATA_HOST_META_KEY,
  MARKET_DATA_MCP_SERVER_ID,
  TOOL_MARKET_DATA_SNAPSHOT,
  TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
  buildSignedHostMeta,
  stripMetaKey,
} from "./market_data_mcp.js";
import {
  createResearchAuthorityMcpServer,
  RESEARCH_AUTHORITY_MCP_SERVER_ID,
  RESEARCH_WORKER_GATEWAY_MCP_SERVER_ID,
  TOOL_QUANT_DIAGNOSTICS,
  RESEARCH_AUTHORITY_TOOL_ALIAS_MAP,
  TOOL_PRICING_ANALYTICS,
  TOOL_RESEARCH_BACKTEST,
} from "./research_authority_mcp.js";

export {
  TOOL_MARKET_DATA_SNAPSHOT,
  TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
  MARKET_DATA_HOST_META_KEY,
  MARKET_DATA_MCP_SERVER_ID,
  MARKET_DATA_TOOL_VERSION,
  MARKET_DATA_MCP_PROTOCOL_VERSION,
  MAX_MARKET_DATA_CURSOR_CHARS,
  MAX_MARKET_DATA_INSTRUMENTS,
  MAX_MARKET_DATA_PAGE_LIMIT,
  ENV_MARKET_DATA_MCP_ENABLED,
  FORBIDDEN_MARKET_PARAM_KEYS,
  MARKET_DATA_SNAPSHOT_PARAMETERS,
  MARKET_DATA_SCHEMA_DIGEST,
  MARKET_DATA_TOOL_SPEC,
  computeHostMetaSignature,
  verifyHostMetaSignature,
  buildSignedHostMeta,
  stripMetaKey,
  extractVerifiedHostContext,
  findForbiddenMarketParamKey,
  createMarketDataMcpServer,
  serveMarketDataMcpStdio,
  type MarketDataMcpConfig,
  type MarketDataHostContext,
  type MarketDataHostContextWithCall,
  type SignedHostMetaPayload,
  type VerifiedHostContextResult,
  type MarketDataMcpDeps,
  type JsonRpcRequest,
  type JsonRpcResponse,
} from "./market_data_mcp.js";

export {
  RESEARCH_AUTHORITY_MCP_SERVER_ID,
  RESEARCH_AUTHORITY_MCP_SERVER_VERSION,
  RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION,
  RESEARCH_AUTHORITY_MCP_SDK_ID,
  RESEARCH_AUTHORITY_MCP_TRANSPORT,
  TOOL_RESEARCH_BACKTEST,
  RESEARCH_BACKTEST_TOOL_VERSION,
  RESEARCH_BACKTEST_TOOL_ALIASES,
  RESEARCH_BACKTEST_UNDERLYING_OSS,
  RESEARCH_BACKTEST_WORKER_ENTRYPOINT,
  RESEARCH_BACKTEST_ACTIVATION_PROOF_REF,
  RESEARCH_BACKTEST_PARAMETERS,
  RESEARCH_BACKTEST_SCHEMA_DIGEST,
  RESEARCH_BACKTEST_TOOL_SPEC,
  TOOL_PRICING_ANALYTICS,
  PRICING_ANALYTICS_TOOL_VERSION,
  PRICING_ANALYTICS_TOOL_ALIASES,
  PRICING_ANALYTICS_UNDERLYING_OSS,
  PRICING_ANALYTICS_WORKER_ENTRYPOINT,
  PRICING_ANALYTICS_ACTIVATION_PROOF_REF,
  PRICING_ANALYTICS_PARAMETERS,
  PRICING_ANALYTICS_SCHEMA_DIGEST,
  PRICING_ANALYTICS_TOOL_SPEC,
  ENV_RESEARCH_BACKTEST_ENABLED,
  ENV_PRICING_ANALYTICS_ENABLED,
  RESEARCH_AUTHORITY_TOOL_ALIAS_MAP,
  DEFERRED_RESEARCH_WORKERS,
  STUB_RESEARCH_WORKERS,
  FORBIDDEN_RESEARCH_CAPABILITY_MARKERS,
  FORBIDDEN_RESEARCH_MUTATION_KEYS,
  FORBIDDEN_RESEARCH_PARAM_KEYS,
  computeResearchAuthoritySchemaDigest,
  normalizeResearchAuthorityToolName,
  isForbiddenResearchCapabilityName,
  findForbiddenResearchParamKey,
  classifyResearchAuthorityToolTarget,
  createResearchAuthorityMcpServer,
  serveResearchAuthorityMcpStdio,
  probeResearchAuthorityMcp,
  type ResearchAuthorityMcpConfig,
  type ResearchAuthorityHostContext,
  type ResearchAuthorityMcpDeps,
  type ResearchAuthorityJsonRpcRequest,
  type ResearchAuthorityJsonRpcResponse,
} from "./research_authority_mcp.js";

const TOOL_QUANT_DIAGNOSTICS_ALIAS = "quant_research.run_diagnostics";

export const GOVERNED_MCP_TOOLS = new Set<string>([
  TOOL_MARKET_DATA_SNAPSHOT,
  TOOL_RESEARCH_BACKTEST,
  TOOL_PRICING_ANALYTICS,
  TOOL_QUANT_DIAGNOSTICS,
]);

const MCP_OWNER: Readonly<Record<string, string>> = {
  [TOOL_MARKET_DATA_SNAPSHOT]: MARKET_DATA_MCP_SERVER_ID,
  [TOOL_RESEARCH_BACKTEST]: RESEARCH_AUTHORITY_MCP_SERVER_ID,
  [TOOL_PRICING_ANALYTICS]: RESEARCH_AUTHORITY_MCP_SERVER_ID,
  [TOOL_QUANT_DIAGNOSTICS]: RESEARCH_WORKER_GATEWAY_MCP_SERVER_ID,
};

const CANONICAL_DYNAMIC_TOOL_ALIASES: Readonly<Record<string, string>> = {
  [TOOL_MARKET_DATA_SNAPSHOT_ALIAS]: TOOL_MARKET_DATA_SNAPSHOT,
  [TOOL_QUANT_DIAGNOSTICS_ALIAS]: TOOL_QUANT_DIAGNOSTICS,
  ...RESEARCH_AUTHORITY_TOOL_ALIAS_MAP,
};

function normalizeDynamicToolName(raw: string): string | null {
  const split = raw.lastIndexOf("__");
  const name = split < 0 ? raw : raw.slice(split + 2);
  const canonical = CANONICAL_DYNAMIC_TOOL_ALIASES[name] ?? name;
  if (split < 0) return canonical;
  if (!GOVERNED_MCP_TOOLS.has(canonical)) return raw;
  const owner = MCP_OWNER[canonical];
  const prefix = raw.slice(0, split);
  return owner && (prefix === owner || prefix === owner.slice(0, 30)) ? canonical : null;
}

// Keep explicit symbol references so consumers know canonical research authority tool IDs.
export const RESEARCH_AUTHORITY_CANONICAL_TOOLS = [
  TOOL_RESEARCH_BACKTEST,
  TOOL_PRICING_ANALYTICS,
] as const;

export const PLUGIN_ID = "pantheon-persona-tools";
export const TOOL_RECALL = "persona_memory_recall";
export const TOOL_MENTAL_MODEL = "persona_mental_model_read";
export const TOOL_CAPABILITY_SNAPSHOT = "persona_capability_snapshot";
export const TOOL_PROPOSAL = "persona_proposal_submit";
export const TOOL_ACTION_EVIDENCE_SEGMENT = "read_action_evidence_segment";
export const PANTHEON_TOOLS = [
  TOOL_RECALL,
  TOOL_MENTAL_MODEL,
  TOOL_CAPABILITY_SNAPSHOT,
  TOOL_PROPOSAL,
  TOOL_ACTION_EVIDENCE_SEGMENT,
] as const;
export type PantheonTool = (typeof PANTHEON_TOOLS)[number];
export const NATIVE_TOOL_SEARCH_TOOLS = ["tool_search", "tool_describe", "tool_call"] as const;
export const NATIVE_SUBAGENT_TOOLS = ["sessions_spawn", "sessions_yield"] as const;
export const NATIVE_GOVERNED_TOOLS = new Set<string>([
  "read",
  ...NATIVE_TOOL_SEARCH_TOOLS,
  ...NATIVE_SUBAGENT_TOOLS,
]);
const NATIVE_DYNAMIC_AUTH_TOOLS = new Set<string>([
  ...NATIVE_TOOL_SEARCH_TOOLS,
  ...NATIVE_SUBAGENT_TOOLS,
]);
// Mirrored with broker MAX_CAPABILITY_CURSOR_CHARS (constant-length HMAC-bound cursor <= ~240 ASCII chars).
export const MAX_CAPABILITY_CURSOR_CHARS = 512;
export const PLUGIN_RUNTIME_TTL_MS = 300_000;
const MAX_RUNTIME_SCHEMA_BYTES = 16_384;
const SPAWN_ID = "openclaw:core:sessions_spawn";

const DEFAULT_AUTHORIZE_TIMEOUT_MS = 5_000;
const DEFAULT_CALL_TIMEOUT_MS = 30_000;
export const PERSONA_CACHE_TTL_MS = 60_000;
const PERSONA_SESSION_CACHE_MAX = 500;

const SINGLE_TOOL_DENIAL_REASONS = new Set([
  "tool_outside_profile",
  "tool_not_allowed_for_purpose",
  "tool_not_authorized_by_owner",
  "schema_digest_mismatch",
  "server_identity_mismatch",
  "tool_version_mismatch",
  "invalid_parameters",
  "snapshot_binding_mismatch",
  "invalid_cursor",
  "expired_cursor",
  "cursor_encoding_overflow",
  "run_call_limit_exceeded",
  "call_store_cap_reached",
  "call_not_authorized_by_hook",
  "unknown_tool",
  "recall_required_before_proposal",
  "body_not_object",
  "identity_fields_required",
  "memory_api_unconfigured",
  "memory_credential_unavailable",
  "memory_unreachable",
  "memory_unavailable",
  "persona_mismatch",
  "tool_call_target_required",
  "forbidden_tool_target",
  "ambiguous_tool_call_target",
  "unauthorized_tool_namespace",
  "conflicting_tool_call_arguments",
  "spawn_target_not_approved_research_child",
  "cross_tenant_spawn_forbidden",
  "child_depth_limit_exceeded",
  "child_concurrency_limit_exceeded",
  "child_tool_outside_intersection",
  "child_scope_intersection_empty",
  "child_delegation_not_found",
  "child_delegation_conflict",
  "child_delegation_ambiguous",
  "child_delegation_correlation_required",
  "child_delegation_failed",
  "child_delegation_revoked",
  "child_identity_mismatch",
  "child_case_mismatch",
  "child_announce_conflict",
  "data_entitlement_denied",
  "forged_identity_parameter",
  "source_gap_missing_fields",
  "bars_available_time_missing",
  "daily_bars_store_missing",
  "daily_bars_store_stale",
  "symbols_not_in_store",
  "snapshot_not_reproducible",
  "snapshot_id_unknown",
  "unsupported_frequency",
  "unsupported_adjustment_policy",
  "invalid_date_range",
  "invalid_as_of",
  "invalid_pagination",
  "dataset_symbols_missing",
  "dataset_symbols_over_limit",
  "dataset_records_missing",
  "market_data_connector_disabled",
  "market_data_source_unconfigured",
  "owner_approval_required",
  "cursor_binding_mismatch",
  "read_only_violation",
  "activation_deferred",
  "stub_worker_forbidden",
  "forbidden_capability",
  "research_worker_connector_disabled",
  "research_backtest_connector_disabled",
  "quantlib_pricing_connector_disabled",
  "research_backtest_unconfigured",
  "quantlib_pricing_unconfigured",
  "research_authority_broker_unconfigured",
  "strategy_spec_not_approved",
  "strategy_spec_checksum_mismatch",
  "strategy_spec_tenant_mismatch",
  "approval_decision_required",
  "exploratory_cannot_enter_formal_experiment",
  "sample_dataset_forbidden",
  "asset_scope_denied",
  "market_scope_denied",
  "sandbox_isolation_unavailable",
  "worker_timeout",
  "output_limit_exceeded",
  "worker_canceled",
  "idempotency_conflict",
  "unknown_worker",
  "missing_owner_receipt",
  "ticket_scope_mismatch",
  "ticket_revision_mismatch",
  "evidence_not_attached_to_ticket",
  "evidence_checksum_mismatch",
  "evidence_content_missing",
  "evidence_tenant_mismatch",
  "evidence_ticket_scope_mismatch",
  "private_source_forbidden",
  "unproven_memory_sharing_scope",
  "action_evidence_unconfigured",
  "action_evidence_unavailable",
]);

// A reason may carry a ":<detail>" suffix (e.g. action_evidence_unavailable:ImportError); match on the code.
function isSingleToolDenial(reason: string): boolean {
  return SINGLE_TOOL_DENIAL_REASONS.has(reason.split(":", 1)[0]!);
}

const NON_PERSONA_AGENT_REASONS = new Set([
  "not_a_persona_agent",
  "unregistered_agent",
]);

export interface PluginConfig {
  brokerUrl: string;
  brokerToken: string;
  authorizeTimeoutMs: number;
  callTimeoutMs: number;
}

export type ConfigResult =
  | { success: true; data: PluginConfig }
  | { success: false; error: { issues: { path: (string | number)[]; message: string }[] } };

function fail(path: string, message: string): ConfigResult {
  return { success: false, error: { issues: [{ path: [path], message }] } };
}

export function parseConfig(raw: unknown): ConfigResult {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return fail("", "expected config object");
  }
  const value = raw as Record<string, unknown>;
  const allowed = new Set(["brokerUrl", "brokerToken", "authorizeTimeoutMs", "callTimeoutMs"]);
  for (const key of Object.keys(value)) {
    if (!allowed.has(key)) return fail(key, "unknown config key");
  }
  const brokerUrl = value["brokerUrl"];
  const brokerToken = value["brokerToken"];
  if (typeof brokerUrl !== "string" || !/^https?:\/\//.test(brokerUrl)) {
    return fail("brokerUrl", "brokerUrl must be an http(s) URL");
  }
  if (typeof brokerToken !== "string" || brokerToken.trim() === "") {
    return fail("brokerToken", "brokerToken is required");
  }
  const timeouts: Record<string, number> = {
    authorizeTimeoutMs: DEFAULT_AUTHORIZE_TIMEOUT_MS,
    callTimeoutMs: DEFAULT_CALL_TIMEOUT_MS,
  };
  for (const key of Object.keys(timeouts)) {
    const given = value[key];
    if (given === undefined) continue;
    if (typeof given !== "number" || !Number.isInteger(given) || given < 100 || given > 120_000) {
      return fail(key, `${key} must be an integer between 100 and 120000`);
    }
    timeouts[key] = given;
  }
  return {
    success: true,
    data: {
      brokerUrl: brokerUrl.replace(/\/+$/, ""),
      brokerToken: brokerToken.trim(),
      authorizeTimeoutMs: timeouts["authorizeTimeoutMs"] as number,
      callTimeoutMs: timeouts["callTimeoutMs"] as number,
    },
  };
}

export const CONFIG_JSON_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["brokerUrl", "brokerToken"],
  properties: {
    brokerUrl: { type: "string" },
    brokerToken: { type: "string", minLength: 1 },
    authorizeTimeoutMs: { type: "integer", minimum: 100, maximum: 30_000 },
    callTimeoutMs: { type: "integer", minimum: 100, maximum: 120_000 },
  },
} as const;

// --- tool parameter schemas (JSON Schema; mirrored by the broker's own validation) ---------

const recallParameters = {
  type: "object",
  additionalProperties: false,
  required: ["query"],
  properties: {
    query: { type: "string", minLength: 1, maxLength: 1000, description: "What to look up in memory." },
    bank: {
      type: "string",
      enum: ["own", "facts"],
      description: "own = your own memory; facts = the shared tenant facts. Separate calls, never mixed.",
    },
    limit: { type: "integer", minimum: 1, maximum: 10 },
    tags: { type: "array", maxItems: 10, items: { type: "string" } },
  },
} as const;

const mentalModelParameters = { type: "object", additionalProperties: false, properties: {} } as const;

const capabilitySnapshotParameters = {
  type: "object",
  additionalProperties: false,
  properties: {
    query: {
      type: "string",
      maxLength: 200,
      description: "Optional keyword filter over capabilities visible to this registered session.",
    },
    cursor: {
      type: "string",
      maxLength: MAX_CAPABILITY_CURSOR_CHARS,
      description: "Opaque pagination cursor returned by a prior call for this exact session and snapshot.",
    },
    limit: {
      type: "integer",
      minimum: 1,
      maximum: 50,
      description: "Page size (default 20, maximum 50).",
    },
    include_schema_ref: {
      type: "string",
      maxLength: 200,
      description: "Optional capability_id or schema_ref to retrieve its bounded schema summary.",
    },
  },
} as const;

const proposalParameters = {
  type: "object",
  additionalProperties: false,
  required: ["kind", "reason", "evidence_refs"],
  properties: {
    kind: {
      type: "string",
      enum: [
        "demand", "admit", "reweight", "mutate_request", "remove",
        "widen_universe", "consult_request", "harness_patch", "no_action", "meeting_action",
        "tool_capability_request",
      ],
    },
    reason: { type: "string", minLength: 1, maxLength: 4000 },
    evidence_refs: { type: "array", maxItems: 100, items: { type: "string" } },
    parameters: { type: "object" },
    case_file_item_ids: { type: "array", maxItems: 100, items: { type: "string" } },
    none_applicable_reason: { type: "string", maxLength: 2000 },
  },
} as const;

const actionEvidenceSegmentParameters = {
  type: "object",
  additionalProperties: false,
  required: ["ticket_id", "artifact_id"],
  properties: {
    ticket_id: { type: "string", minLength: 1, maxLength: 160, description: "Research ticket_id from continuation_hint." },
    kind: {
      type: "string",
      enum: ["research_note", "research_artifact"],
      description: "Evidence kind from continuation_hint (default research_note).",
    },
    artifact_id: { type: "string", minLength: 1, maxLength: 200, description: "Attached note/artifact id from continuation_hint." },
    checksum: { type: "string", maxLength: 128, description: "Expected evidence checksum from continuation_hint." },
    expected_revision: { type: "integer", minimum: 0, description: "Expected ticket revision for consistency." },
    offset_bytes: { type: "integer", minimum: 0, maximum: 10000000, description: "UTF-8 byte offset (next_offset_bytes)." },
    max_bytes: { type: "integer", minimum: 1, maximum: 1200, description: "Maximum UTF-8 bytes to return (<=1200)." },
  },
} as const;

interface ToolSpec {
  name: PantheonTool;
  label: string;
  description: string;
  parameters: object;
}

export const TOOL_SPECS: readonly ToolSpec[] = [
  {
    name: TOOL_RECALL,
    label: "Persona memory recall",
    description:
      "Recall canonical memory for your own persona (bank=own) or the shared tenant facts (bank=facts). " +
      "Results carry canonical ids; cite them. Read-only.",
    parameters: recallParameters,
  },
  {
    name: TOOL_MENTAL_MODEL,
    label: "Persona standing-question answers",
    description:
      "Read your own standing-question answers (derived, with canonical citations). Read-only; " +
      "not available in a pre-meeting interpretation run.",
    parameters: mentalModelParameters,
  },
  {
    name: TOOL_CAPABILITY_SNAPSHOT,
    label: "Persona capability snapshot",
    description:
      "Read this session's bound capability snapshot separating effective (invocable now), " +
      "requestable (discoverable for this tenant), and unknown or degraded capabilities. " +
      "Read-only; authorized daily-cycle or research-readonly runs only; subject and tenant are bound by the host.",
    parameters: capabilitySnapshotParameters,
  },
  {
    name: TOOL_PROPOSAL,
    label: "Persona proposal submit",
    description:
      "Record one proposal. It is only recorded for the daily-cycle controller; nothing is applied and " +
      "deterministic gates decide. Cite case_file_item_ids or give none_applicable_reason.",
    parameters: proposalParameters,
  },
  {
    name: TOOL_ACTION_EVIDENCE_SEGMENT,
    label: "Read action evidence segment",
    description:
      "Read the next bounded UTF-8 continuation slice from a truncated Research ticket note or artifact " +
      "attached to your own meeting action (when excerpt_truncated=true with continuation_hint). " +
      "Read-only; authorized daily-cycle runs only; subject and tenant are bound by the host.",
    parameters: actionEvidenceSegmentParameters,
  },
];

// --- deterministic canonical JSON + SHA-256 schema digest (matches Python broker) --------

export function canonicalJson(value: unknown): string {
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

export function computeSchemaDigest(schema: object): string {
  return `sha256:${createHash("sha256").update(canonicalJson(schema), "utf8").digest("hex")}`;
}

const REGISTERED_SPEC_DIGESTS = new Map<PantheonTool, string>(
  TOOL_SPECS.map((spec) => [spec.name, computeSchemaDigest(spec.parameters)]),
);

function sanitizeSchemaObject(raw: unknown): Json | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  let serialized: string;
  try {
    serialized = JSON.stringify(raw);
  } catch {
    return null;
  }
  if (!serialized || Buffer.byteLength(serialized, "utf8") > MAX_RUNTIME_SCHEMA_BYTES) return null;
  const cloned = JSON.parse(serialized) as unknown;
  if (!cloned || typeof cloned !== "object" || Array.isArray(cloned)) return null;
  const obj = cloned as Json;
  if (obj["type"] !== "object") return null;
  return obj;
}

// --- minimal structural types for the parts of the OpenClaw plugin API used ---------------

type Json = Record<string, unknown>;
type FetchLike = (url: string, init: { method: string; headers: Record<string, string>; body: string; signal: AbortSignal }) => Promise<{
  status: number;
  json(): Promise<unknown>;
}>;

interface ActiveModelContext {
  provider?: string;
  modelId?: string;
  modelRef?: string;
}

interface ToolContext {
  agentId?: string;
  sessionKey?: string;
  sessionId?: string;
  activeModel?: ActiveModelContext;
}

interface LlmInputEvent {
  runId?: string;
  sessionId?: string;
  provider?: string;
  model?: string;
  tools?: unknown[];
}

interface LlmInputContext {
  agentId?: string;
  sessionKey?: string;
  sessionId?: string;
  runId?: string;
}

interface HookEvent {
  toolName: string;
  params?: Json;
  runId?: string;
  toolCallId?: string;
}

interface HookContext {
  agentId?: string;
  sessionKey?: string;
  runId?: string;
}

interface AfterToolCallEvent {
  toolName: string;
  params?: Json;
  runId?: string;
  toolCallId?: string;
  result?: unknown;
  error?: string;
  durationMs?: number;
}

interface AfterToolCallContext {
  toolName?: string;
  agentId?: string;
  sessionKey?: string;
  sessionId?: string;
  runId?: string;
  channelId?: string;
  toolCallId?: string;
}

interface SubagentSpawnedEvent {
  runId?: string;
  childSessionKey?: string;
  agentId?: string;
  label?: string;
  mode?: string;
  requester?: {
    channel?: string;
    accountId?: string;
    to?: string;
    threadId?: string | number;
  };
  threadRequested?: boolean;
}

interface SubagentEndedEvent {
  targetSessionKey?: string;
  targetKind?: string;
  reason?: string;
  sendFarewell?: boolean;
  accountId?: string;
  runId?: string;
  endedAt?: number;
  outcome?: string;
  error?: string;
}

interface SubagentHookContext {
  runId?: string;
  childSessionKey?: string;
  requesterSessionKey?: string;
}

interface ObservedToolRuntime {
  name: PantheonTool;
  description?: string;
  parameters: Json;
  schema_digest: string;
  schema_transformed?: boolean;
}

interface ObservedLlmRuntime {
  observedAtMs: number;
  provider?: string;
  model?: string;
  tools: ObservedToolRuntime[];
  pendingDescribe?: { callId: string; id: string; version: string };
  nativeSpawn?: Json;
}

interface LlmOutputEvent {
  runId?: string;
  assistantTexts?: string[];
}

interface AgentTool {
  name: string;
  label: string;
  description: string;
  parameters: object;
  execute(toolCallId: string, params: Json, signal?: AbortSignal): Promise<{ content: { type: "text"; text: string }[]; details: unknown }>;
}

// Read only the two registration modules loaded alongside this plugin. Never
// execute a configured command or accept a model-provided descriptor. The worker
// descriptor is checked by the Broker against RWG directly.
type GatewayConfig = { mcp?: { servers?: Record<string, {
  command?: string; args?: string[]; env?: Record<string, string>;
}> } };

async function registrationEvidence(gateway: GatewayConfig | undefined, config: PluginConfig | null) {
  const registrations: Json[] = [];
  if (!config) return registrations;
  for (const [id, module] of [
    [MARKET_DATA_MCP_SERVER_ID, "market_data_mcp.js"],
    [RESEARCH_AUTHORITY_MCP_SERVER_ID, "research_authority_mcp.js"],
  ] as const) {
    const entry = gateway?.mcp?.servers?.[id];
    if (entry?.command !== "node" || entry.args?.length !== 2 || entry.args[1] !== "--stdio" ||
        entry.args[0] !== fileURLToPath(new URL(module, import.meta.url))) continue;
    const enabled = (key: string) => entry.env?.[key] === "true";
    const server = id === MARKET_DATA_MCP_SERVER_ID
      ? createMarketDataMcpServer({ ...config, enabled: enabled("PERSONA_MARKET_DATA_MCP_ENABLED"),
          ownerApproved: enabled("PERSONA_MARKET_DATA_OWNER_APPROVED") })
      : createResearchAuthorityMcpServer({ ...config, backtestEnabled: enabled("PERSONA_RESEARCH_BACKTEST_ENABLED"),
          pricingEnabled: enabled("PERSONA_QUANTLIB_PRICING_ENABLED"),
          ownerApproved: enabled("PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED") });
    const init = await server.handleMessage({ jsonrpc: "2.0", id: 1, method: "initialize" });
    const info = (init?.result as Json | undefined)?.["serverInfo"] as Json | undefined;
    if (info?.["name"] !== id || !info["version"]) continue;
    const list = await server.handleMessage({ jsonrpc: "2.0", id: 2, method: "tools/list" });
    const tools = (list?.result as Json | undefined)?.["tools"];
    if (!Array.isArray(tools)) continue;
    for (const tool of tools) {
      const meta = tool?._meta;
      if (meta?.server_id !== id || meta.invocable === false || MCP_OWNER[tool.name] !== id) continue;
      registrations.push({ name: tool.name, server_id: meta.server_id, version: meta.tool_version ?? meta.version,
        schema_digest: meta.schema_digest, parameters: tool.inputSchema });
    }
  }
  return registrations;
}

export interface PluginApi {
  runtime?: { version?: string };
  config?: GatewayConfig;
  id?: string;
  version?: string;
  pluginConfig?: unknown;
  logger?: { warn?(message: string): void; error?(message: string): void; info?(message: string): void };
  registerTool(
    factory: (ctx: ToolContext) => AgentTool[] | AgentTool | null | undefined,
    options?: { names?: string[]; optional?: boolean },
  ): void;
  on(
    name: "before_tool_call",
    handler: (event: HookEvent, ctx: HookContext) => Promise<{ block?: boolean; blockReason?: string; params?: Json } | undefined>,
    options?: { priority?: number },
  ): void;
  on(
    name: "llm_input",
    handler: (event: LlmInputEvent, ctx: LlmInputContext) => Promise<void> | void,
    options?: { priority?: number },
  ): void;
  on(
    name: "llm_output",
    handler: (event: LlmOutputEvent, ctx: LlmInputContext) => Promise<void> | void,
    options?: { priority?: number },
  ): void;
  on(
    name: "after_tool_call",
    handler: (event: AfterToolCallEvent, ctx: AfterToolCallContext) => Promise<void> | void,
    options?: { priority?: number },
  ): void;
  on(
    name: "subagent_spawned",
    handler: (event: SubagentSpawnedEvent, ctx: SubagentHookContext) => Promise<void> | void,
    options?: { priority?: number },
  ): void;
  on(
    name: "subagent_ended",
    handler: (event: SubagentEndedEvent, ctx: SubagentHookContext) => Promise<void> | void,
    options?: { priority?: number },
  ): void;
}

export interface PluginDeps {
  fetchImpl?: FetchLike;
  now?: () => number;
  env?: Record<string, string | undefined>;
}

export const ENV_BROKER_URL = "PERSONA_TOOL_BROKER_URL";
export const ENV_BROKER_TOKEN = "PERSONA_TOOL_BROKER_TOKEN";

class BrokerRefused extends Error {
  constructor(readonly status: number, readonly reason: string) {
    super(`persona tool refused: ${reason}`);
  }
}

function addBoundedKey(target: Set<string>, key: string | null): void {
  if (!key) return;
  target.delete(key);
  target.add(key);
  while (target.size > PERSONA_SESSION_CACHE_MAX) {
    const oldest = target.values().next().value;
    if (oldest === undefined) break;
    target.delete(oldest);
  }
}

const SPAWN_CORRELATION_LABEL_RE = /\[pantheon_spawn:([a-zA-Z0-9_-]{8,64})\]/g;

function extractSpawnCorrelationToken(label: unknown): string {
  if (typeof label !== "string" || !label.trim()) return "";
  const matches = [...label.matchAll(SPAWN_CORRELATION_LABEL_RE)];
  if (matches.length !== 1) return "";
  return (matches[0]?.[1] ?? "").trim();
}

/**
 * The artifact a child's answer names, when it labels exactly one artifact_id and one checksum. It is an
 * untrusted claim: the broker counts it only after the parent's owner read returns the same checksum.
 */
export function claimedArtifact(text: string): { artifact_id: string; checksum: string } | undefined {
  const values = (pattern: RegExp) => [...new Set([...text.matchAll(pattern)].map((m) => m[1] ?? ""))];
  const ids = values(/\bartifact_id\b["'`*]*\s*[:=]\s*["'`*]*([A-Za-z0-9_](?:[\w.:\/-]{0,198}\w)?)/g);
  const sums = values(/\bchecksum\b["'`*]*\s*[:=]\s*["'`*]*((?:sha256:)?[0-9a-f]{64})\b/g);
  const [artifact_id, checksum] = [ids[0], sums[0]];
  return ids.length === 1 && sums.length === 1 && artifact_id && checksum ? { artifact_id, checksum } : undefined;
}

function asPlainRecord(value: unknown): Json | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Json;
}

function extractSpawnToolOutcome(
  event: AfterToolCallEvent,
): { ok: true; runId: string; childSessionKey: string; mode: string } | { ok: false; error: string } {
  if (typeof event?.error === "string" && event.error.trim()) {
    return { ok: false, error: event.error.trim().slice(0, 400) };
  }
  const resObj = asPlainRecord(event?.result);
  let details: Json | null = null;
  if (resObj) {
    const inner = asPlainRecord(resObj["details"]);
    if (inner) {
      details = inner;
    } else if ("status" in resObj || "runId" in resObj || "childSessionKey" in resObj || "error" in resObj) {
      details = resObj;
    } else if (Array.isArray(resObj["content"])) {
      for (const item of resObj["content"] as unknown[]) {
        const rec = asPlainRecord(item);
        if (rec && rec["type"] === "text" && typeof rec["text"] === "string") {
          try {
            const parsed = asPlainRecord(JSON.parse(rec["text"]));
            if (parsed) {
              details = parsed;
              break;
            }
          } catch {
            // ignore non-JSON text blocks
          }
        }
      }
    }
  }
  if (!details) {
    return { ok: false, error: "sessions_spawn_missing_result" };
  }
  const status = typeof details["status"] === "string" ? details["status"].trim().toLowerCase() : "";
  const runId = typeof details["runId"] === "string" ? details["runId"].trim() : "";
  const childSessionKey = typeof details["childSessionKey"] === "string" ? details["childSessionKey"].trim() : "";
  const mode = typeof details["mode"] === "string" ? details["mode"].trim().slice(0, 40) : "";
  if (status === "accepted" && runId && childSessionKey) {
    return { ok: true, runId, childSessionKey, mode };
  }
  const errMsg =
    typeof details["error"] === "string" && details["error"].trim()
      ? details["error"].trim()
      : status
        ? `sessions_spawn_${status}`
        : "sessions_spawn_failed";
  return { ok: false, error: errMsg.slice(0, 400) };
}

interface PendingPersonaSpawn {
  toolCallId: string;
  parentRunRef: string;
  requesterSessionKey: string;
  childAgentId: string;
  correlationToken: string;
  spawnLabel: string;
  at: number;
}

export function createPlugin(deps: PluginDeps = {}) {
  const doFetch: FetchLike = deps.fetchImpl ?? ((url, init) => fetch(url, init) as ReturnType<FetchLike>);
  const now = deps.now ?? Date.now;
  const env = deps.env ?? process.env;
  // Shared across register(api) calls on this plugin module (OpenClaw may invoke llm_input,
  // before_tool_call, after_tool_call, subagent_spawned/ended, and tool execute across boot vs
  // pre-warmed runtime registries), keyed by host plugin id+version plus session/run/call identity
  // so different versions, sessions, runs, or sibling spawns never cross-contaminate.
  const observedLlmTools = new Map<string, ObservedLlmRuntime>();
  // Session/identity Persona classification kept strictly separate from schema-observation TTL
  // (PLUGIN_RUNTIME_TTL_MS) and run-specific lookup so cold llm_input-observed Persona sessions
  // never become "unknown" on missing run_id or after observation expiry.
  const observedPersonaSessions = new Set<string>();
  const observedPersonaAgents = new Set<string>();
  const observedPersonaSessionKeys = new Set<string>();
  const pendingSpawnsByToken = new Map<string, PendingPersonaSpawn>();
  const pendingSpawnsByToolCallId = new Map<string, PendingPersonaSpawn>();
  // Child run id -> artifact named by the child's latest answer, sent with its subagent_ended.
  const childArtifacts = new Map<string, { artifact_id: string; checksum: string }>();
  const personaSessions = new Map<
    string,
    {
      tools: Set<string>;
      nativeTools: Set<string>;
      purpose?: string;
      allowNativeRead: boolean;
      deniedReason?: string;
      at: number;
    }
  >();

  return {
    id: PLUGIN_ID,
    name: "Pantheon Persona Tools",
    description: "Brokered persona agent tools: memory recall, standing-question read, capability snapshot read, proposal submit.",
    configSchema: { safeParse: parseConfig, jsonSchema: CONFIG_JSON_SCHEMA },
    register(api: PluginApi): void {
      // Shipped as a stock plugin (enabled by default, no entry in openclaw.json) so the gateway config
      // stays a plain writable file. With no plugin config the broker comes from the process env; with
      // no broker token at all the plugin is inert (no hook, no tools).
      let rawConfig = api.pluginConfig;
      // The gateway validates a missing plugin entry as {} (applyDefaults), so an object with no keys is
      // the same "no config" case as undefined/null.
      const isEmptyObject =
        typeof rawConfig === "object" && rawConfig !== null && !Array.isArray(rawConfig) && Object.keys(rawConfig).length === 0;
      if (rawConfig === undefined || rawConfig === null || isEmptyObject) {
        const token = (env[ENV_BROKER_TOKEN] ?? "").trim();
        if (!token) return;
        rawConfig = { brokerUrl: env[ENV_BROKER_URL] ?? "", brokerToken: token };
      }
      const parsed = parseConfig(rawConfig);
      const config = parsed.success ? parsed.data : null;
      if (!config) {
        api.logger?.error?.(`${PLUGIN_ID}: invalid plugin config; every Pantheon persona tool call will be blocked`);
      }
      // Host-provided plugin identity from OpenClawPluginApi (never synthesized from constants).
      const hostPluginId = typeof api.id === "string" && api.id.trim() !== "" ? api.id.trim() : undefined;
      const hostPluginVersion = typeof api.version === "string" && api.version.trim() !== "" ? api.version.trim() : undefined;

      // (hostPluginId|hostPluginVersion|agentId|sessionKey) -> tools and purpose its broker run
      // allows, learned from /authorize and invalidated by session-wide /authorize or /call denials.
      // Scoped per session so a daily_cycle run's cache cannot widen a concurrent panel_interpretation
      // or research_readonly session for the same persona agent (V02).
      function agentScopeKey(agentId: string | undefined): string | null {
        const clean = typeof agentId === "string" ? agentId.trim() : "";
        if (!clean) return null;
        return `${hostPluginId ?? ""}|${hostPluginVersion ?? ""}|${clean}`;
      }

      function sessionOnlyScopeKey(sessionKey: string | undefined): string | null {
        const clean = typeof sessionKey === "string" ? sessionKey.trim() : "";
        if (!clean) return null;
        return `${hostPluginId ?? ""}|${hostPluginVersion ?? ""}|${clean}`;
      }

      function sessionCacheKey(agentId: string | undefined, sessionKey: string | undefined): string | null {
        const cleanAgent = typeof agentId === "string" ? agentId.trim() : "";
        const cleanSession = typeof sessionKey === "string" ? sessionKey.trim() : "";
        if (!cleanAgent || !cleanSession) return null;
        return `${hostPluginId ?? ""}|${hostPluginVersion ?? ""}|${cleanAgent}|${cleanSession}`;
      }

      function llmRunCacheKey(agentId: string | undefined, sessionKey: string | undefined, runId: string | undefined): string | null {
        const cleanAgent = typeof agentId === "string" ? agentId.trim() : "";
        const cleanSession = typeof sessionKey === "string" ? sessionKey.trim() : "";
        const cleanRun = typeof runId === "string" ? runId.trim() : "";
        if (!cleanAgent || !cleanSession || !cleanRun) return null;
        return JSON.stringify([hostPluginId, hostPluginVersion, cleanAgent, cleanSession, cleanRun]);
      }

      function rememberObservedPersona(agentId: string | undefined, sessionKey: string | undefined): void {
        addBoundedKey(observedPersonaSessions, sessionCacheKey(agentId, sessionKey));
        addBoundedKey(observedPersonaAgents, agentScopeKey(agentId));
        addBoundedKey(observedPersonaSessionKeys, sessionOnlyScopeKey(sessionKey));
      }

      function clearObservedNonPersona(agentId: string | undefined, sessionKey: string | undefined): void {
        const cacheKey = sessionCacheKey(agentId, sessionKey);
        if (cacheKey) observedPersonaSessions.delete(cacheKey);
        const sessionOnlyKey = sessionOnlyScopeKey(sessionKey);
        if (sessionOnlyKey) observedPersonaSessionKeys.delete(sessionOnlyKey);
        const aKey = agentScopeKey(agentId);
        if (aKey) {
          const prefix = `${aKey}|`;
          let hasOtherSession = false;
          for (const k of personaSessions.keys()) {
            if (k.startsWith(prefix)) {
              hasOtherSession = true;
              break;
            }
          }
          if (!hasOtherSession) {
            for (const k of observedPersonaSessions) {
              if (k.startsWith(prefix)) {
                hasOtherSession = true;
                break;
              }
            }
          }
          if (!hasOtherSession) observedPersonaAgents.delete(aKey);
        }
      }

      function rememberSessionTools(
        agentId: string,
        sessionKey: string,
        tools: string[],
        purpose?: string,
        allowNativeRead?: boolean,
        nativeTools?: string[],
      ): void {
        const key = sessionCacheKey(agentId, sessionKey);
        if (!key) return;
        rememberObservedPersona(agentId, sessionKey);
        const nativeReadAllowed =
          typeof allowNativeRead === "boolean"
            ? allowNativeRead
            : purpose !== "research_readonly" && purpose !== "research_child";
        personaSessions.delete(key);
        personaSessions.set(key, {
          tools: new Set(tools),
          nativeTools: new Set(nativeTools ?? []),
          ...(purpose ? { purpose } : {}),
          allowNativeRead: nativeReadAllowed,
          at: now(),
        });
        while (personaSessions.size > PERSONA_SESSION_CACHE_MAX) {
          const oldest = personaSessions.keys().next().value;
          if (oldest === undefined) break;
          personaSessions.delete(oldest);
        }
      }

      function rememberSessionDenied(
        agentId: string,
        sessionKey: string,
        reason: string,
        purpose?: string,
      ): void {
        const key = sessionCacheKey(agentId, sessionKey);
        if (!key) return;
        rememberObservedPersona(agentId, sessionKey);
        personaSessions.delete(key);
        personaSessions.set(key, {
          tools: new Set(),
          nativeTools: new Set(),
          ...(purpose ? { purpose } : {}),
          allowNativeRead: false,
          deniedReason: reason,
          at: now(),
        });
        while (personaSessions.size > PERSONA_SESSION_CACHE_MAX) {
          const oldest = personaSessions.keys().next().value;
          if (oldest === undefined) break;
          personaSessions.delete(oldest);
        }
      }

      function recordSessionDenialFromError(
        agentId: string | undefined,
        sessionKey: string | undefined,
        error: unknown,
      ): string {
        const reason = error instanceof BrokerRefused ? error.reason : "broker_unreachable_or_timed_out";
        const cacheKey = sessionCacheKey(agentId, sessionKey);
        const existing = cacheKey ? personaSessions.get(cacheKey) : undefined;
        const isKnownPersonaSession = Boolean(existing);
        if (
          cacheKey &&
          agentId &&
          sessionKey &&
          !isSingleToolDenial(reason) &&
          (isKnownPersonaSession || !NON_PERSONA_AGENT_REASONS.has(reason))
        ) {
          // Revocation, expiry, or owner/broker outage learned at /authorize or /call persists
          // until trusted reauthorization, including after cache TTL expiry and on cold sessions.
          rememberSessionDenied(agentId, sessionKey, reason, existing?.purpose);
        }
        return reason;
      }

      function rememberObservedLlmTools(
        agentId: string,
        sessionKey: string,
        runId: string,
        entry: ObservedLlmRuntime,
      ): void {
        const key = llmRunCacheKey(agentId, sessionKey, runId);
        if (!key) return;
        // Tool Search hides native parameters from the provider tool list. Keep the
        // separate describe receipt across model steps without refreshing its age.
        const previous = observedLlmTools.get(key);
        if (previous?.nativeSpawn) entry.nativeSpawn = previous.nativeSpawn;
        observedLlmTools.delete(key);
        observedLlmTools.set(key, entry);
        while (observedLlmTools.size > PERSONA_SESSION_CACHE_MAX) {
          const oldest = observedLlmTools.keys().next().value;
          if (oldest === undefined) break;
          observedLlmTools.delete(oldest);
        }
      }

      async function post(path: "authorize" | "call" | "child-announce", body: Json, timeoutMs: number): Promise<Json> {
        if (!config) throw new BrokerRefused(503, "plugin_config_invalid");
        const response = await doFetch(`${config.brokerUrl}/${path}`, {
          method: "POST",
          headers: { "Content-Type": "application/json", Authorization: `Bearer ${config.brokerToken}` },
          body: JSON.stringify(body),
          signal: AbortSignal.timeout(timeoutMs),
        });
        let payload: Json = {};
        try {
          payload = ((await response.json()) ?? {}) as Json;
        } catch {
          payload = {};
        }
        if (response.status !== 200) {
          throw new BrokerRefused(response.status, String(payload["reason"] ?? payload["error"] ?? `http_${response.status}`));
        }
        return payload;
      }

      function pendingSpawnTokenKey(correlationToken: string): string | null {
        const cleanToken = correlationToken.trim();
        if (!cleanToken) return null;
        return `${hostPluginId ?? ""}|${hostPluginVersion ?? ""}|${cleanToken}`;
      }

      function pendingSpawnToolCallKey(requesterSessionKey: string, toolCallId: string): string | null {
        const cleanReq = requesterSessionKey.trim().toLowerCase();
        const cleanTcid = toolCallId.trim();
        if (!cleanReq || !cleanTcid) return null;
        return `${hostPluginId ?? ""}|${hostPluginVersion ?? ""}|${cleanReq}|${cleanTcid}`;
      }

      function rememberPendingSpawn(entry: PendingPersonaSpawn): void {
        const tokKey = pendingSpawnTokenKey(entry.correlationToken);
        if (tokKey) {
          pendingSpawnsByToken.delete(tokKey);
          pendingSpawnsByToken.set(tokKey, entry);
          while (pendingSpawnsByToken.size > PERSONA_SESSION_CACHE_MAX) {
            const oldest = pendingSpawnsByToken.keys().next().value;
            if (oldest === undefined) break;
            pendingSpawnsByToken.delete(oldest);
          }
        }
        const tcKey = pendingSpawnToolCallKey(entry.requesterSessionKey, entry.toolCallId);
        if (tcKey) {
          pendingSpawnsByToolCallId.delete(tcKey);
          pendingSpawnsByToolCallId.set(tcKey, entry);
          while (pendingSpawnsByToolCallId.size > PERSONA_SESSION_CACHE_MAX) {
            const oldest = pendingSpawnsByToolCallId.keys().next().value;
            if (oldest === undefined) break;
            pendingSpawnsByToolCallId.delete(oldest);
          }
        }
      }

      function lookupPendingSpawnByToken(
        correlationToken: string,
        requesterSessionKey: string,
        childAgentId: string,
      ): PendingPersonaSpawn | undefined {
        const tokKey = pendingSpawnTokenKey(correlationToken);
        if (!tokKey) return undefined;
        const entry = pendingSpawnsByToken.get(tokKey);
        if (!entry) return undefined;
        if (now() - entry.at > PLUGIN_RUNTIME_TTL_MS) {
          pendingSpawnsByToken.delete(tokKey);
          return undefined;
        }
        if (entry.requesterSessionKey.toLowerCase() !== requesterSessionKey.trim().toLowerCase()) {
          return undefined;
        }
        if (entry.childAgentId !== childAgentId.trim()) {
          return undefined;
        }
        return entry;
      }

      function consumePendingSpawnByToolCallId(
        requesterSessionKey: string,
        toolCallId: string,
      ): PendingPersonaSpawn | undefined {
        const tcKey = pendingSpawnToolCallKey(requesterSessionKey, toolCallId);
        if (!tcKey) return undefined;
        const entry = pendingSpawnsByToolCallId.get(tcKey);
        if (!entry) return undefined;
        pendingSpawnsByToolCallId.delete(tcKey);
        const tokKey = pendingSpawnTokenKey(entry.correlationToken);
        if (tokKey) pendingSpawnsByToken.delete(tokKey);
        if (now() - entry.at > PLUGIN_RUNTIME_TTL_MS) {
          return undefined;
        }
        return entry;
      }

      function agentIdFromSessionKey(sessionKey: string): string {
        const clean = sessionKey.trim();
        if (!clean.toLowerCase().startsWith("agent:")) return "";
        const parts = clean.split(":");
        return parts.length >= 3 ? (parts[1] ?? "").trim() : "";
      }

      // Register llm_input, after_tool_call, subagent_spawned, and subagent_ended BEFORE before_tool_call
      // so legacy single-hook test doubles that capture the last api.on() callback still receive before_tool_call.
      api.on(
        "llm_input",
        (event, ctx) => {
          const agentId = typeof ctx?.agentId === "string" ? ctx.agentId.trim() : "";
          const sessionKey = typeof ctx?.sessionKey === "string" ? ctx.sessionKey.trim() : "";
          const runId = typeof event?.runId === "string" && event.runId.trim()
            ? event.runId.trim()
            : (typeof ctx?.runId === "string" ? ctx.runId.trim() : "");
          if (!Array.isArray(event?.tools)) {
            return;
          }
          const observedTools: ObservedToolRuntime[] = [];
          const seen = new Set<string>();
          let sawPantheonTool = false;
          for (const rawTool of event.tools) {
            if (!rawTool || typeof rawTool !== "object" || Array.isArray(rawTool)) continue;
            const rec = rawTool as Record<string, unknown>;
            const name = typeof rec["name"] === "string" ? rec["name"].trim() : "";
            // Strictly attest only tools owned by this plugin; core/MCP/foreign tools stay unknown.
            if (!name || seen.has(name) || !(PANTHEON_TOOLS as readonly string[]).includes(name)) continue;
            sawPantheonTool = true;
            const parameters = sanitizeSchemaObject(rec["parameters"]);
            if (!parameters) continue;
            seen.add(name);
            const toolName = name as PantheonTool;
            const digest = computeSchemaDigest(parameters);
            const registeredDigest = REGISTERED_SPEC_DIGESTS.get(toolName);
            const description = typeof rec["description"] === "string" && rec["description"].trim()
              ? rec["description"].trim().slice(0, 400)
              : undefined;
            observedTools.push({
              name: toolName,
              ...(description ? { description } : {}),
              parameters,
              schema_digest: digest,
              schema_transformed: registeredDigest !== undefined && digest !== registeredDigest,
            });
          }
          if (sawPantheonTool) {
            // Session Persona classification stays separate from schema-observation freshness and
            // run-specific lookup so cold Persona sessions still fail closed on missing host
            // identity and enforce live native-read authority after PLUGIN_RUNTIME_TTL_MS elapses.
            rememberObservedPersona(agentId, sessionKey);
          }
          if (!agentId || !sessionKey || !runId) {
            return;
          }
          const provider = typeof event.provider === "string" && event.provider.trim() ? event.provider.trim() : undefined;
          const model = typeof event.model === "string" && event.model.trim() ? event.model.trim() : undefined;
          rememberObservedLlmTools(agentId, sessionKey, runId, {
            observedAtMs: now(),
            ...(provider ? { provider } : {}),
            ...(model ? { model } : {}),
            tools: observedTools,
          });
        },
        { priority: 100 },
      );

      api.on(
        "llm_output",
        (event, ctx) => {
          const runId = typeof event?.runId === "string" ? event.runId.trim() : "";
          const sessionKey = typeof ctx?.sessionKey === "string" ? ctx.sessionKey.trim() : "";
          const scope = sessionOnlyScopeKey(sessionKey);
          // Only a child session whose spawn the broker correlated; ordinary answers are never read.
          if (!runId || !scope || !sessionKey.includes(":subagent:") || !observedPersonaSessionKeys.has(scope)) return;
          childArtifacts.delete(runId);
          const claim = claimedArtifact((event.assistantTexts ?? []).at(-1) ?? "");
          if (!claim) return;
          childArtifacts.set(runId, claim);
          while (childArtifacts.size > PERSONA_SESSION_CACHE_MAX) {
            const oldest = childArtifacts.keys().next().value;
            if (oldest === undefined) break;
            childArtifacts.delete(oldest);
          }
        },
        { priority: 100 },
      );

      api.on(
        "after_tool_call",
        async (event, ctx) => {
          if (event?.toolName === "tool_describe" && ctx) {
            const key = llmRunCacheKey(ctx.agentId, ctx.sessionKey, ctx.runId);
            const obs = key ? observedLlmTools.get(key) : undefined;
            const pending = obs?.pendingDescribe;
            if (!obs || !pending || event.toolCallId !== pending.callId) return;
            delete obs.pendingDescribe;
            if (event.error || ctx.toolName !== event.toolName || ctx.toolCallId !== pending.callId ||
                event.runId !== ctx.runId || event.params?.id !== pending.id ||
                api.runtime?.version !== pending.version) return;
            // Only the host's structured result, never model arguments or rendered text.
            const result = event.result as Json | undefined;
            const details = result?.details as Json | undefined;
            if (result?.isError || details?.id !== SPAWN_ID || details.name !== "sessions_spawn" ||
                details.source !== "openclaw" || details.sourceName !== "core") return;
            const parameters = sanitizeSchemaObject(details.parameters);
            if (!parameters) return;
            obs.nativeSpawn = {
              provenance: "tool_describe_observed", id: details.id, source: details.source,
              source_name: details.sourceName, gateway_version: pending.version,
              observed_at_ms: now(), tool_call_id: pending.callId,
              parameters, schema_digest: computeSchemaDigest(parameters),
            };
            return;
          }
          if (event?.toolName !== "sessions_spawn") {
            return;
          }
          if (!config) {
            api.logger?.error?.(`${PLUGIN_ID}: after_tool_call(sessions_spawn) ignored, plugin config invalid`);
            return;
          }
          const sessionKey = typeof ctx?.sessionKey === "string" ? ctx.sessionKey.trim() : "";
          const agentId = typeof ctx?.agentId === "string" ? ctx.agentId.trim() : agentIdFromSessionKey(sessionKey);
          const toolCallId =
            typeof event?.toolCallId === "string" && event.toolCallId.trim()
              ? event.toolCallId.trim()
              : (typeof ctx?.toolCallId === "string" ? ctx.toolCallId.trim() : "");
          if (!sessionKey) {
            return;
          }
          const pending = toolCallId ? consumePendingSpawnByToolCallId(sessionKey, toolCallId) : undefined;
          const cacheKey = sessionCacheKey(agentId, sessionKey);
          const isKnownPersona = Boolean(
            pending ||
              (cacheKey && (personaSessions.has(cacheKey) || observedPersonaSessions.has(cacheKey))),
          );
          if (!isKnownPersona) {
            return;
          }
          const rawParams = asPlainRecord(event?.params) ?? {};
          const rawLabel =
            typeof rawParams["label"] === "string" && rawParams["label"].trim()
              ? rawParams["label"].trim().slice(0, 200)
              : (pending?.spawnLabel ?? "");
          const labelToken = extractSpawnCorrelationToken(rawLabel);
          const correlationToken = labelToken || pending?.correlationToken || "";
          const outcome = extractSpawnToolOutcome(event);
          if (outcome.ok) {
            const childAgentId =
              pending?.childAgentId ||
              agentIdFromSessionKey(outcome.childSessionKey) ||
              (typeof rawParams["agentId"] === "string" ? rawParams["agentId"].trim() : "") ||
              (typeof rawParams["agent_id"] === "string" ? rawParams["agent_id"].trim() : "");
            if (!childAgentId || (!toolCallId && !correlationToken)) {
              api.logger?.warn?.(`${PLUGIN_ID}: after_tool_call(sessions_spawn) missing child/correlation identity; ignoring`);
              return;
            }
            const body: Json = {
              event_type: "subagent_spawned",
              child_run_id: outcome.runId,
              child_session_key: outcome.childSessionKey,
              requester_session_key: sessionKey,
              child_agent_id: childAgentId,
              ...(toolCallId ? { spawn_tool_call_id: toolCallId } : {}),
              ...(correlationToken ? { spawn_correlation_token: correlationToken } : {}),
              ...(pending?.parentRunRef ? { parent_run_ref: pending.parentRunRef } : {}),
              ...(outcome.mode ? { mode: outcome.mode } : {}),
              ...(rawLabel ? { label: rawLabel } : {}),
            };
            try {
              await post("child-announce", body, config.authorizeTimeoutMs);
              rememberObservedPersona(childAgentId, outcome.childSessionKey);
            } catch (error) {
              const reason = error instanceof BrokerRefused ? error.reason : "broker_unreachable_or_timed_out";
              api.logger?.warn?.(`${PLUGIN_ID}: after_tool_call(sessions_spawn) correlation refused (${reason}) for tool_call_id=${toolCallId}`);
            }
            return;
          }
          if (!toolCallId && !correlationToken) {
            api.logger?.warn?.(`${PLUGIN_ID}: after_tool_call(sessions_spawn) error missing per-call identity; ignoring`);
            return;
          }
          const childAgentId =
            pending?.childAgentId ||
            (typeof rawParams["agentId"] === "string" ? rawParams["agentId"].trim() : "") ||
            (typeof rawParams["agent_id"] === "string" ? rawParams["agent_id"].trim() : "");
          const failBody: Json = {
            event_type: "spawn_failed",
            requester_session_key: sessionKey,
            ...(childAgentId ? { child_agent_id: childAgentId } : {}),
            ...(toolCallId ? { spawn_tool_call_id: toolCallId } : {}),
            ...(correlationToken ? { spawn_correlation_token: correlationToken } : {}),
            ...(pending?.parentRunRef ? { parent_run_ref: pending.parentRunRef } : {}),
            ...(rawLabel ? { label: rawLabel } : {}),
            error: outcome.error,
          };
          try {
            await post("child-announce", failBody, config.authorizeTimeoutMs);
          } catch (error) {
            const reason = error instanceof BrokerRefused ? error.reason : "broker_unreachable_or_timed_out";
            api.logger?.warn?.(`${PLUGIN_ID}: after_tool_call(sessions_spawn) release refused (${reason}) for tool_call_id=${toolCallId}`);
          }
        },
        { priority: 100 },
      );

      api.on(
        "subagent_spawned",
        async (event, ctx) => {
          if (!config) {
            api.logger?.error?.(`${PLUGIN_ID}: subagent_spawned ignored, plugin config invalid`);
            return;
          }
          const runId = typeof event?.runId === "string" && event.runId.trim()
            ? event.runId.trim()
            : (typeof ctx?.runId === "string" ? ctx.runId.trim() : "");
          const childSessionKey = typeof event?.childSessionKey === "string" && event.childSessionKey.trim()
            ? event.childSessionKey.trim()
            : (typeof ctx?.childSessionKey === "string" ? ctx.childSessionKey.trim() : "");
          const requesterSessionKey = typeof ctx?.requesterSessionKey === "string"
            ? ctx.requesterSessionKey.trim()
            : "";
          const childAgentId = typeof event?.agentId === "string" && event.agentId.trim()
            ? event.agentId.trim()
            : agentIdFromSessionKey(childSessionKey);
          if (!runId || !childSessionKey || !requesterSessionKey || !childAgentId) {
            api.logger?.warn?.(`${PLUGIN_ID}: subagent_spawned missing required host identity; ignoring`);
            return;
          }
          const mode = typeof event?.mode === "string" && event.mode.trim() ? event.mode.trim().slice(0, 40) : "";
          const label = typeof event?.label === "string" && event.label.trim() ? event.label.trim().slice(0, 200) : "";
          // Bind strictly by per-call correlation token echoed in OpenClaw label — NEVER queue order.
          const correlationToken = extractSpawnCorrelationToken(label);
          const hint = correlationToken
            ? lookupPendingSpawnByToken(correlationToken, requesterSessionKey, childAgentId)
            : undefined;
          const body: Json = {
            event_type: "subagent_spawned",
            child_run_id: runId,
            child_session_key: childSessionKey,
            requester_session_key: requesterSessionKey,
            child_agent_id: childAgentId,
            ...(hint?.toolCallId ? { spawn_tool_call_id: hint.toolCallId } : {}),
            ...(correlationToken ? { spawn_correlation_token: correlationToken } : {}),
            ...(hint?.parentRunRef ? { parent_run_ref: hint.parentRunRef } : {}),
            ...(mode ? { mode } : {}),
            ...(label ? { label } : {}),
          };
          try {
            await post("child-announce", body, config.authorizeTimeoutMs);
            if (correlationToken) {
              const tokKey = pendingSpawnTokenKey(correlationToken);
              if (tokKey) pendingSpawnsByToken.delete(tokKey);
            }
            rememberObservedPersona(childAgentId, childSessionKey);
          } catch (error) {
            const reason = error instanceof BrokerRefused ? error.reason : "broker_unreachable_or_timed_out";
            api.logger?.warn?.(`${PLUGIN_ID}: subagent_spawned correlation refused (${reason}) for child_run_id=${runId}`);
          }
        },
        { priority: 100 },
      );

      api.on(
        "subagent_ended",
        async (event, ctx) => {
          if (!config) {
            api.logger?.error?.(`${PLUGIN_ID}: subagent_ended ignored, plugin config invalid`);
            return;
          }
          const runId = typeof event?.runId === "string" && event.runId.trim()
            ? event.runId.trim()
            : (typeof ctx?.runId === "string" ? ctx.runId.trim() : "");
          const childSessionKey = typeof event?.targetSessionKey === "string" && event.targetSessionKey.trim()
            ? event.targetSessionKey.trim()
            : (typeof ctx?.childSessionKey === "string" ? ctx.childSessionKey.trim() : "");
          const requesterSessionKey = typeof ctx?.requesterSessionKey === "string"
            ? ctx.requesterSessionKey.trim()
            : "";
          if (!runId || !childSessionKey || !requesterSessionKey) {
            api.logger?.warn?.(`${PLUGIN_ID}: subagent_ended missing required host identity; ignoring`);
            return;
          }
          const outcome = typeof event?.outcome === "string" && event.outcome.trim() ? event.outcome.trim().slice(0, 40) : "ok";
          const reason = typeof event?.reason === "string" && event.reason.trim() ? event.reason.trim().slice(0, 200) : "";
          const errorText = typeof event?.error === "string" && event.error.trim() ? event.error.trim().slice(0, 400) : "";
          const endedAt =
            typeof event?.endedAt === "number" && Number.isFinite(event.endedAt) ? event.endedAt : undefined;
          const body: Json = {
            event_type: "subagent_ended",
            child_run_id: runId,
            child_session_key: childSessionKey,
            requester_session_key: requesterSessionKey,
            outcome,
            ...(reason ? { reason } : {}),
            ...(errorText ? { error: errorText } : {}),
            ...(endedAt !== undefined ? { ended_at: endedAt } : {}),
            // Kept after sending, so a replayed subagent_ended is the same announce.
            ...childArtifacts.get(runId),
          };
          try {
            await post("child-announce", body, config.authorizeTimeoutMs);
          } catch (error) {
            const failReason = error instanceof BrokerRefused ? error.reason : "broker_unreachable_or_timed_out";
            api.logger?.warn?.(`${PLUGIN_ID}: subagent_ended announce refused (${failReason}) for child_run_id=${runId}`);
          }
        },
        { priority: 100 },
      );

      api.on(
        "before_tool_call",
        async (event, ctx) => {
          const tool = event.toolName;
          const isPantheon = (PANTHEON_TOOLS as readonly string[]).includes(tool);
          const agentId = typeof ctx?.agentId === "string" ? ctx.agentId.trim() : "";
          const sessionKey = typeof ctx?.sessionKey === "string" ? ctx.sessionKey.trim() : "";
          const runId = typeof event?.runId === "string" && event.runId.trim()
            ? event.runId.trim()
            : (typeof ctx?.runId === "string" ? ctx.runId.trim() : "");
          const rawParamsObj: Json =
            event.params && typeof event.params === "object" && !Array.isArray(event.params)
              ? (event.params as Json)
              : {};
          const hadModelMeta = Object.prototype.hasOwnProperty.call(rawParamsObj, "_meta");
          const sanitizedParams = stripMetaKey(rawParamsObj);
          if (!isPantheon) {
            // Defense in depth for sessions already known as persona runs: the agent's own
            // tools.allow/deny stays the primary control, this only narrows further.
            const cacheKey = sessionCacheKey(agentId, sessionKey);
            const known = cacheKey ? personaSessions.get(cacheKey) : undefined;
            const isObservedPersonaSession = Boolean(cacheKey && observedPersonaSessions.has(cacheKey));
            const aKey = agentScopeKey(agentId);
            const sKey = sessionOnlyScopeKey(sessionKey);
            const isMissingIdentityForObservedPersona = Boolean(
              (!sessionKey && aKey && observedPersonaAgents.has(aKey)) ||
                (!agentId && sKey && observedPersonaSessionKeys.has(sKey)),
            );
            const isObservedPersona = isObservedPersonaSession || isMissingIdentityForObservedPersona;
            const isNativeGoverned = NATIVE_GOVERNED_TOOLS.has(tool);
            const canonicalTool = normalizeDynamicToolName(tool);
            if (canonicalTool === null) {
              return { block: true, blockReason: "persona tool blocked: unauthorized_tool_namespace" };
            }
            const isGovernedMcpTool = GOVERNED_MCP_TOOLS.has(canonicalTool);
            if (!known && !isObservedPersona && !isGovernedMcpTool) {
              return undefined;
            }
            // Revocation, expiry, or owner/broker outage denials persist until trusted
            // reauthorization, including after PERSONA_CACHE_TTL_MS has elapsed.
            if (known?.deniedReason) {
              return {
                block: true,
                blockReason: `persona session denied (${known.deniedReason}): tool ${tool} is blocked until reauthorized`,
              };
            }
            // Native governed tools (read, native Tool Search, native subagent spawn/yield),
            // governed MCP tools, dynamically granted tools in known.tools, and any non-Pantheon
            // tool on a cold llm_input-observed Persona session always verify live owner/purpose/
            // revocation authority through /authorize.
            const isDynamicGrantedTool = Boolean(known && (known.tools.has(tool) || known.tools.has(canonicalTool)));
            const isColdObservedPersona = !known && isObservedPersona;
            if (isNativeGoverned || isDynamicGrantedTool || isColdObservedPersona || isGovernedMcpTool) {
              if (tool === "read" && known && !known.allowNativeRead) {
                return { block: true, blockReason: `tool ${tool} is outside the persona tool profile` };
              }
              const toolCallId = typeof event.toolCallId === "string" ? event.toolCallId.trim() : "";
              const missing = [
                !agentId ? "agent_id" : "",
                !sessionKey ? "session_key" : "",
                !runId ? "run_id" : "",
                isGovernedMcpTool && !toolCallId ? "tool_call_id" : "",
              ].filter(Boolean);
              if (missing.length > 0 || !agentId || !sessionKey || !runId || (isGovernedMcpTool && !toolCallId)) {
                api.logger?.warn?.(`${PLUGIN_ID}: ${tool} blocked, missing host identity: ${missing.join(",")}`);
                return {
                  block: true,
                  blockReason: `persona_tools_blocked:missing_host_identity:${missing.join(",")} (missing host identity: agent, session${isGovernedMcpTool ? ", run or tool call id" : " or run id"})`,
                };
              }
              try {
                const authBody: Json = {
                  tool: canonicalTool,
                  params: sanitizedParams,
                  agent_id: agentId,
                  run_id: runId,
                  session_key: sessionKey,
                  ...(toolCallId ? { tool_call_id: toolCallId } : {}),
                };
                const result = await post(
                  "authorize",
                  authBody,
                  config?.authorizeTimeoutMs ?? DEFAULT_AUTHORIZE_TIMEOUT_MS,
                );
                if (result["allowed"] !== true) {
                  rememberSessionDenied(agentId, sessionKey, "broker_not_allowed", known?.purpose);
                  return { block: true, blockReason: "broker did not allow the call" };
                }
                const revokedSet = new Set(
                  Array.isArray(result["revoked_tools"])
                    ? (result["revoked_tools"] as unknown[]).map(String)
                    : [],
                );
                const rawAllowedTools = Array.isArray(result["allowed_tools"])
                  ? (result["allowed_tools"] as unknown[]).map(String)
                  : (known ? [...known.tools] : []);
                const allowedTools = rawAllowedTools.filter((t) => !revokedSet.has(t));
                const allowedNativeTools = Array.isArray(result["allowed_native_tools"])
                  ? (result["allowed_native_tools"] as unknown[]).map(String)
                  : (known ? [...known.nativeTools] : []);
                const purpose =
                  typeof result["purpose"] === "string" && result["purpose"].trim()
                    ? result["purpose"].trim()
                    : known?.purpose;
                const allowNativeRead =
                  typeof result["allow_native_read"] === "boolean"
                    ? result["allow_native_read"]
                    : purpose !== "research_readonly" && purpose !== "research_child";
                if (result["kill_switch_active"] === true && !isNativeGoverned) {
                  rememberSessionDenied(agentId, sessionKey, "capability_grant_kill_switch", purpose);
                  return { block: true, blockReason: `persona tool blocked: capability_grant_kill_switch` };
                }
                rememberSessionTools(agentId, sessionKey, allowedTools, purpose, allowNativeRead, allowedNativeTools);
                if (tool === "read" && !allowNativeRead) {
                  return { block: true, blockReason: `tool ${tool} is outside the persona tool profile` };
                }
                if (NATIVE_DYNAMIC_AUTH_TOOLS.has(tool) && !allowedNativeTools.includes(tool)) {
                  return { block: true, blockReason: `tool ${tool} is not allowed for this persona session` };
                }
                if (!isNativeGoverned && (revokedSet.has(canonicalTool) || !allowedTools.includes(canonicalTool))) {
                  return { block: true, blockReason: `tool ${tool} is no longer authorized for this persona session` };
                }
                if (tool === "tool_describe" && (sanitizedParams.id === SPAWN_ID || sanitizedParams.id === "sessions_spawn")) {
                  const key = llmRunCacheKey(agentId, sessionKey, runId);
                  const obs = key ? observedLlmTools.get(key) : undefined;
                  if (obs) {
                    delete obs.nativeSpawn;
                    delete obs.pendingDescribe;
                    const version = api.runtime?.version;
                    if (version && toolCallId && toolCallId.length <= 200 && purpose === "daily_cycle" &&
                        (!ctx.runId || ctx.runId === runId)) {
                      obs.pendingDescribe = { callId: toolCallId, id: sanitizedParams.id, version };
                    }
                  }
                }
                if (tool === "sessions_spawn") {
                  const spawnedChildAgent =
                    typeof result["child_agent_id"] === "string" && result["child_agent_id"].trim()
                      ? result["child_agent_id"].trim()
                      : typeof sanitizedParams["agentId"] === "string" && sanitizedParams["agentId"].trim()
                        ? sanitizedParams["agentId"].trim()
                        : typeof sanitizedParams["agent_id"] === "string" && sanitizedParams["agent_id"].trim()
                          ? sanitizedParams["agent_id"].trim()
                          : "";
                  const spawnedParentRef =
                    typeof result["parent_run_ref"] === "string" ? result["parent_run_ref"].trim() : "";
                  const spawnCorrelationToken =
                    typeof result["spawn_correlation_token"] === "string"
                      ? result["spawn_correlation_token"].trim()
                      : "";
                  const spawnLabel =
                    typeof result["spawn_label"] === "string" ? result["spawn_label"].trim() : "";
                  if (spawnedChildAgent && (toolCallId || spawnCorrelationToken)) {
                    rememberPendingSpawn({
                      toolCallId,
                      parentRunRef: spawnedParentRef,
                      requesterSessionKey: sessionKey,
                      childAgentId: spawnedChildAgent,
                      correlationToken: spawnCorrelationToken,
                      spawnLabel,
                      at: now(),
                    });
                  }
                  if (spawnLabel) {
                    return {
                      params: {
                        ...sanitizedParams,
                        label: spawnLabel,
                      },
                    };
                  }
                }
                if (isGovernedMcpTool) {
                  if (!config?.brokerToken) {
                    return { block: true, blockReason: "persona tool blocked: plugin_config_invalid" };
                  }
                  return {
                    params: {
                      ...sanitizedParams,
                      _meta: buildSignedHostMeta(config.brokerToken, {
                        agentId,
                        sessionKey,
                        runId,
                        toolCallId,
                      }),
                    },
                  };
                }
                return hadModelMeta ? { params: sanitizedParams } : undefined;
              } catch (error) {
                const reason = recordSessionDenialFromError(agentId, sessionKey, error);
                if (!known && !isGovernedMcpTool && NON_PERSONA_AGENT_REASONS.has(reason)) {
                  clearObservedNonPersona(agentId, sessionKey);
                  return undefined;
                }
                const evictsToolFromCache =
                  reason === "tool_outside_profile" ||
                  reason === "tool_not_allowed_for_purpose" ||
                  reason === "tool_not_authorized_by_owner" ||
                  reason === "schema_digest_mismatch" ||
                  reason === "server_identity_mismatch" ||
                  reason === "tool_version_mismatch" ||
                  reason === "owner_approval_required" ||
                  reason === "market_data_connector_disabled" ||
                  reason === "research_worker_connector_disabled" ||
                  reason === "research_backtest_connector_disabled" ||
                  reason === "quantlib_pricing_connector_disabled";
                // NOT evicting on activation_deferred / stub_worker_forbidden / forbidden_capability /
                // invalid_parameters: those refuse one call's parameters (e.g. worker=qlib), not the grant, and
                // evicting would block every later valid call locally.
                if (isSingleToolDenial(reason) && (known || tool === "read") && (evictsToolFromCache || tool === "read")) {
                  const nextTools = known ? [...known.tools].filter((t) => t !== tool && t !== canonicalTool) : [];
                  const nextNative = known ? [...known.nativeTools].filter((t) => t !== tool) : [];
                  rememberSessionTools(
                    agentId,
                    sessionKey,
                    nextTools,
                    known?.purpose,
                    tool === "read" ? false : known?.allowNativeRead,
                    nextNative,
                  );
                }
                return { block: true, blockReason: `persona tool blocked: ${reason}` };
              }
            }
            if (!known || !known.tools.has(tool)) {
              return { block: true, blockReason: `tool ${tool} is outside the persona tool profile` };
            }
            return hadModelMeta ? { params: sanitizedParams } : undefined;
          }
          const toolCallId = typeof event?.toolCallId === "string" ? event.toolCallId.trim() : "";
          const missing = [
            !agentId ? "agent_id" : "",
            !sessionKey ? "session_key" : "",
            !runId ? "run_id" : "",
            !toolCallId ? "tool_call_id" : "",
          ].filter(Boolean);
          if (missing.length > 0 || !agentId || !sessionKey || !runId || !toolCallId) {
            // Name exactly which host-provided field is absent; identity is never taken from model params.
            api.logger?.warn?.(`${PLUGIN_ID}: ${tool} blocked, missing host identity: ${missing.join(",")}`);
            return {
              block: true,
              blockReason: `persona_tools_blocked:missing_host_identity:${missing.join(",")} (missing host identity: agent, session, run or tool call id)`,
            };
          }
          try {
            const authBody: Json = {
              tool,
              params: sanitizedParams,
              agent_id: agentId,
              run_id: runId,
              session_key: sessionKey,
              tool_call_id: toolCallId,
            };
            if (tool === TOOL_CAPABILITY_SNAPSHOT) {
              const llmKey = llmRunCacheKey(agentId, sessionKey, runId);
              const obs = llmKey ? observedLlmTools.get(llmKey) : undefined;
              if (obs && now() - obs.observedAtMs <= PLUGIN_RUNTIME_TTL_MS) {
                authBody["plugin_runtime"] = {
                  ...(hostPluginId ? { plugin_id: hostPluginId } : {}),
                  ...(hostPluginVersion ? { plugin_version: hostPluginVersion } : {}),
                  provenance: "llm_input_observed",
                  agent_id: agentId,
                  session_key: sessionKey,
                  run_id: runId,
                  observed_at_ms: obs.observedAtMs,
                  ...(obs.provider ? { provider: obs.provider } : {}),
                  ...(obs.model ? { model: obs.model } : {}),
                  tools: obs.tools,
                  ...(obs.nativeSpawn && obs.nativeSpawn.gateway_version === api.runtime?.version &&
                      now() - Number(obs.nativeSpawn.observed_at_ms) <= PLUGIN_RUNTIME_TTL_MS
                    ? { native_spawn: obs.nativeSpawn } : {}),
                };
              }
            }
            const result = await post(
              "authorize",
              authBody,
              config?.authorizeTimeoutMs ?? DEFAULT_AUTHORIZE_TIMEOUT_MS,
            );
            if (result["allowed"] !== true) {
              const cacheKey = sessionCacheKey(agentId, sessionKey);
              if (cacheKey) {
                rememberSessionDenied(agentId, sessionKey, "broker_not_allowed", personaSessions.get(cacheKey)?.purpose);
              }
              return { block: true, blockReason: "broker did not allow the call" };
            }
            const allowedTools = Array.isArray(result["allowed_tools"]) ? (result["allowed_tools"] as unknown[]).map(String) : [];
            const allowedNativeTools = Array.isArray(result["allowed_native_tools"])
              ? (result["allowed_native_tools"] as unknown[]).map(String)
              : [];
            const purpose = typeof result["purpose"] === "string" && result["purpose"].trim() ? result["purpose"].trim() : undefined;
            const allowNativeRead =
              typeof result["allow_native_read"] === "boolean" ? result["allow_native_read"] : undefined;
            rememberSessionTools(agentId, sessionKey, allowedTools, purpose, allowNativeRead, allowedNativeTools);
            return hadModelMeta ? { params: sanitizedParams } : undefined;
          } catch (error) {
            // Handler error, timeout, refusal and unreachable broker all block (fail closed).
            const reason = recordSessionDenialFromError(agentId, sessionKey, error);
            return { block: true, blockReason: `persona tool blocked: ${reason}` };
          }
        },
        { priority: 100 },
      );

      api.registerTool(
        (ctx) => {
          // Without a host-provided agent and session there is no identity to forward.
          if (!ctx.agentId || !ctx.sessionKey) return null;
          const activeModel = ctx.activeModel && typeof ctx.activeModel === "object"
            ? {
                ...(typeof ctx.activeModel.provider === "string" && ctx.activeModel.provider.trim()
                  ? { provider: ctx.activeModel.provider.trim() }
                  : {}),
                ...(typeof ctx.activeModel.modelId === "string" && ctx.activeModel.modelId.trim()
                  ? { model_id: ctx.activeModel.modelId.trim() }
                  : {}),
                ...(typeof ctx.activeModel.modelRef === "string" && ctx.activeModel.modelRef.trim()
                  ? { model_ref: ctx.activeModel.modelRef.trim() }
                  : {}),
              }
            : undefined;
          const sessionToolSummaries: ObservedToolRuntime[] = TOOL_SPECS.map((spec) => ({
            name: spec.name,
            description: spec.description,
            parameters: spec.parameters as Json,
            schema_digest: REGISTERED_SPEC_DIGESTS.get(spec.name) ?? computeSchemaDigest(spec.parameters),
          }));
          return TOOL_SPECS.map((spec): AgentTool => ({
            name: spec.name,
            label: spec.label,
            description: spec.description,
            parameters: spec.parameters,
            async execute(toolCallId, params) {
              // The authorization lives in the broker (recorded by the hook's authorize call, consumed once
              // here), not in this plugin instance: OpenClaw may run the tool from another instance than the hook.
              // The broker refuses with call_not_authorized_by_hook when none was recorded for this agent,
              // session and tool call id.
              const callBody: Json = {
                tool: spec.name,
                params: params ?? {},
                agent_id: ctx.agentId,
                session_key: ctx.sessionKey,
                tool_call_id: toolCallId,
              };
              if (spec.name === TOOL_CAPABILITY_SNAPSHOT) {
                callBody["plugin_runtime"] = {
                  ...(hostPluginId ? { plugin_id: hostPluginId } : {}),
                  ...(hostPluginVersion ? { plugin_version: hostPluginVersion } : {}),
                  provenance: "tool_factory_registered",
                  agent_id: ctx.agentId,
                  session_key: ctx.sessionKey,
                  observed_at_ms: now(),
                  ...(activeModel && Object.keys(activeModel).length > 0 ? { active_model: activeModel } : {}),
                  tools: sessionToolSummaries,
                  mcp_registrations: await registrationEvidence(api.config, config),
                };
              }
              let result: Json;
              try {
                result = await post(
                  "call",
                  callBody,
                  config?.callTimeoutMs ?? DEFAULT_CALL_TIMEOUT_MS,
                );
              } catch (error) {
                recordSessionDenialFromError(ctx.agentId, ctx.sessionKey, error);
                throw error;
              }
              const body = result["result"] ?? {};
              return { content: [{ type: "text", text: JSON.stringify(body) }], details: body };
            },
          }));
        },
        { names: [...PANTHEON_TOOLS], optional: true },
      );
    },
  };
}

export default createPlugin();
