/**
 * Thin read-only native MCP JSON-RPC 2.0 server for Pantheon Research Authority
 * OSS tools (`research_run_backtest` / vectorbt==1.1.1 and `pricing_run_analytics`
 * / QuantLib==1.43) — PERSONA-TOOL-DEV-B-20261202.
 *
 * Architectural invariants (PR #8268 v2 / TOOL-DEV-B):
 * - Thin owner-bound MCP facade only: zero computation, zero new job store,
 *   zero new queue, zero new catalog, zero external npm dependencies.
 * - Exposes ONLY individually enabled, owner-approved, activated OSS tools
 *   (`research_run_backtest`, `pricing_run_analytics`). Both default fail-closed.
 * - Keeps explicitly deferred OSS workers (`qlib`, `finrl`, `rllib`, `ray_tune`,
 *   `trl`, `wandb`, `openclaw`) unavailable (`activation_deferred`).
 * - Refuses stub/fixture/manual workers (`stub_worker_forbidden`) and trading,
 *   order, broker, capital, approval-mutation, or RuntimeBinding capabilities
 *   (`forbidden_capability`).
 * - Rejects model-supplied forged identity/auth/mutation parameters before
 *   forwarding. Host-bound identity (`agentId`, `sessionKey`, `runId`) comes
 *   strictly from the OpenClaw host context and is forwarded via
 *   `POST /authorize` -> `POST /call` to `PersonaToolBroker`, which enforces
 *   Governance `tool_use_grant`, live Persona owner verification, revocation,
 *   kill switch, Consultation deny-all, schema/version/server pins, and invokes
 *   the canonical Research Authority (`vectorbt` / `QuantLib`) owner APIs.
 * - MCP annotations are informational only and never grant authority.
 */

import { createHash } from "node:crypto";
import { createInterface } from "node:readline";
import type { Readable, Writable } from "node:stream";
import { fileURLToPath } from "node:url";
import {
  extractVerifiedHostContext,
  stdioBrokerConfig,
  stripMetaKey,
} from "./market_data_mcp.js";

export const RESEARCH_WORKER_GATEWAY_MCP_SERVER_ID = "pantheon-research-worker-gateway-mcp";
export const TOOL_QUANT_DIAGNOSTICS = "quant_research_run_diagnostics";
export const RESEARCH_AUTHORITY_MCP_SERVER_ID = "pantheon-research-authority-mcp";
export const RESEARCH_AUTHORITY_MCP_SERVER_VERSION = "1.0.0";
export const RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION = "2025-03-26";
export const RESEARCH_AUTHORITY_MCP_SDK_ID = "pantheon-zero-dep-mcp-jsonrpc-2.0";
export const RESEARCH_AUTHORITY_MCP_TRANSPORT = "jsonrpc-2.0-stdio";

export const TOOL_RESEARCH_BACKTEST = "research_run_backtest";
export const RESEARCH_BACKTEST_TOOL_VERSION = "1.0.0";
export const RESEARCH_BACKTEST_TOOL_ALIASES = ["backtest.run", "research.run_backtest"] as const;
export const RESEARCH_BACKTEST_UNDERLYING_OSS = "vectorbt==1.1.1";
export const RESEARCH_BACKTEST_WORKER_ENTRYPOINT = "services/research/vectorbt/worker.py";
export const RESEARCH_BACKTEST_ACTIVATION_PROOF_REF = "services/research/vectorbt/ACTIVATION_CRITERIA.md";

export const TOOL_PRICING_ANALYTICS = "pricing_run_analytics";
export const PRICING_ANALYTICS_TOOL_VERSION = "1.0.0";
export const PRICING_ANALYTICS_TOOL_ALIASES = ["pricing.run_analytics"] as const;
export const PRICING_ANALYTICS_UNDERLYING_OSS = "QuantLib==1.43";
export const PRICING_ANALYTICS_WORKER_ENTRYPOINT = "services/research/quantlib/adapter/quantlib_adapter.py";
export const PRICING_ANALYTICS_ACTIVATION_PROOF_REF = "support/evidence/RES-ACT-QUANTLIB-001-V2/closeout.md";

export const ENV_RESEARCH_BACKTEST_ENABLED = "PERSONA_RESEARCH_BACKTEST_ENABLED";
export const ENV_PRICING_ANALYTICS_ENABLED = "PERSONA_QUANTLIB_PRICING_ENABLED";

const DEFAULT_AUTHORIZE_TIMEOUT_MS = 5_000;
const DEFAULT_CALL_TIMEOUT_MS = 60_000;

export const RESEARCH_AUTHORITY_TOOL_ALIAS_MAP: Readonly<Record<string, string>> = {
  "backtest.run": TOOL_RESEARCH_BACKTEST,
  "research.run_backtest": TOOL_RESEARCH_BACKTEST,
  "pricing.run_analytics": TOOL_PRICING_ANALYTICS,
};

export const DEFERRED_RESEARCH_WORKERS: Readonly<Record<string, string>> = {
  qlib: "qlib",
  quant_research_run_alpha: "qlib",
  "quant_research.run_alpha": "qlib",
  finrl: "finrl",
  ml_train_policy: "finrl",
  "ml.train_policy": "finrl",
  rllib: "rllib",
  ml_run_rl_experiment: "rllib",
  "ml.run_rl_experiment": "rllib",
  ray_tune: "ray_tune",
  ml_tune: "ray_tune",
  "ml.tune": "ray_tune",
  trl: "trl",
  wandb: "wandb",
  openclaw: "openclaw",
};

export const STUB_RESEARCH_WORKERS = new Set<string>([
  "stub",
  "stub_backtest",
  "stub_vectorbt",
  "stub_quantlib",
  "stub_statsmodels",
  "stub_qlib",
  "handoff_only",
  "manual",
  "fixture",
  "smoke",
]);

export const FORBIDDEN_RESEARCH_CAPABILITY_MARKERS = [
  "shell",
  "exec",
  "bash",
  "secret",
  "token",
  "credential",
  "admin",
  "order",
  "trade",
  "trading",
  "broker",
  "capital",
  "runtime_binding",
  "runtimebinding",
  "lifecycle_promote",
  "promote_to_paper",
  "promote_to_live",
  "deploy",
  "live_execute",
  "lean",
  "signalstore",
  "signal_store",
  "registry_write",
  "governance_write",
  "mutate_strategy_approval",
  "approve_strategy",
  "paper_pool",
] as const;

export const FORBIDDEN_RESEARCH_MUTATION_KEYS = new Set<string>([
  "mutate_strategy_approval",
  "approve_strategy",
  "promote_to_paper",
  "promote_to_live",
  "mutate_paper_pool",
  "paper_pool_mutation",
  "mutate_runtime_binding",
  "runtime_binding",
  "place_order",
  "submit_order",
  "broker_route",
  "capital_allocation",
  "direct_registry_write",
  "deployment_stage",
  "target_stage",
]);

// Mirrored with services/openclaw-gateway-adapter/persona_tool_broker.py::_RESEARCH_BACKTEST_FORBIDDEN_PARAM_KEYS.
export const FORBIDDEN_RESEARCH_PARAM_KEYS = new Set<string>([
  "tenant_id",
  "persona_id",
  "actor_id",
  "actor_roles",
  "session_key",
  "run_id",
  "run_ref",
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
  "backend",
  "allow_stub",
  "bypass_sandbox",
  "network_access",
  "dataset_path",
  "entrypoint",
  "command",
]);

// Exact JSON Schema mirrored with services/openclaw-gateway-adapter/persona_tool_broker.py::RESEARCH_BACKTEST_PARAMETERS_SCHEMA.
export const RESEARCH_BACKTEST_PARAMETERS = {
  type: "object",
  additionalProperties: false,
  required: ["research_mode", "purpose", "dataset"],
  properties: {
    worker: {
      type: "string",
      enum: ["vectorbt"],
      description: "Activated backtest engine (vectorbt only; deferred and stub workers are rejected).",
    },
    research_mode: {
      type: "string",
      enum: ["exploratory", "formal_experiment"],
      description:
        "exploratory emits draft EvidenceBundle/StrategySpecSeed for Seed Review; formal_experiment requires an approved immutable StrategySpec.",
    },
    purpose: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "Research purpose for this backtest execution.",
    },
    hypothesis: {
      type: "string",
      minLength: 1,
      maxLength: 400,
      description: "Hypothesis statement required for exploratory mode.",
    },
    dataset: {
      type: "object",
      description: "Governed OHLCV dataset payload with source_dataset_refs (never sample/fixture).",
    },
    strategy_params: {
      type: "object",
      description: "Optional deterministic strategy parameters (e.g. short_window, long_window).",
    },
    strategy_spec: {
      type: "object",
      description: "Approved immutable StrategySpec required for formal_experiment mode.",
    },
    strategy_spec_id: {
      type: "string",
      minLength: 3,
      maxLength: 160,
      description: "Optional canonical StrategySpec registry ID.",
    },
    strategy_spec_checksum: {
      type: "string",
      minLength: 16,
      maxLength: 128,
      description: "Expected sha256:<hex> checksum of the approved immutable StrategySpec.",
    },
    approval_decision_id: {
      type: "string",
      minLength: 3,
      maxLength: 120,
      description: "Approved StrategySpec decision ID (required for formal_experiment mode).",
    },
    approver: {
      type: "string",
      minLength: 1,
      maxLength: 120,
      description: "StrategySpec approver identity (required for formal_experiment mode).",
    },
    approved_at: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "ISO-8601 UTC approval timestamp (required for formal_experiment mode).",
    },
    strategy_artifact: {
      type: "object",
      description: "Optional canonical StrategyArtifact bound to the approved StrategySpec.",
    },
    snapshot_id: {
      type: "string",
      minLength: 4,
      maxLength: 120,
      description: "Governed P2-A snapshot_id.",
    },
    dataset_manifest_digest: {
      type: "string",
      minLength: 8,
      maxLength: 128,
      description: "Immutable dataset manifest digest.",
    },
    as_of: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "Optional point-in-time UTC ISO-8601 cutoff.",
    },
    asset_class: {
      type: "string",
      minLength: 1,
      maxLength: 40,
      description: "Asset class (governed Taiwan equity/etf only).",
    },
    market: {
      type: "string",
      minLength: 1,
      maxLength: 40,
      description: "Market scope (TW/TWSE/TPEX only).",
    },
    in_sample_fraction: {
      type: "number",
      minimum: 0.5,
      maximum: 0.85,
      description: "Prespecified in-sample fraction (default 0.70; OOS is 1 - in_sample_fraction).",
    },
    init_cash: {
      type: "number",
      minimum: 1000.0,
      maximum: 100000000.0,
      description: "Initial simulated research portfolio cash (default 100000.0).",
    },
    seed: {
      type: "integer",
      minimum: 0,
      maximum: 2147483647,
      description: "Deterministic replay seed (default 0).",
    },
    diagnostics_evidence: {
      type: "object",
      description: "Optional verified P2-B statsmodels diagnostics receipt to link in exploratory lineage.",
    },
    market_snapshot: {
      type: "object",
      description: "Optional verified P2-A market snapshot metadata to link in exploratory lineage.",
    },
    idempotency_key: {
      type: "string",
      minLength: 1,
      maxLength: 160,
      description: "Optional tenant-scoped idempotency key for formal Experiment deduplication.",
    },
  },
} as const;

// Exact JSON Schema mirrored with services/openclaw-gateway-adapter/persona_tool_broker.py::PRICING_ANALYTICS_PARAMETERS_SCHEMA.
export const PRICING_ANALYTICS_PARAMETERS = {
  type: "object",
  additionalProperties: false,
  required: ["purpose", "dataset_id", "source_dataset_refs", "valuation_date", "option_specs", "bond_specs"],
  properties: {
    worker: {
      type: "string",
      enum: ["quantlib"],
      description: "Activated pricing engine (quantlib only; deferred and stub workers are rejected).",
    },
    purpose: {
      type: "string",
      minLength: 1,
      maxLength: 200,
    },
    dataset_id: {
      type: "string",
      minLength: 3,
      maxLength: 160,
    },
    source_dataset_refs: {
      type: "array",
      minItems: 1,
      maxItems: 20,
      items: { type: "string", minLength: 3, maxLength: 160 },
    },
    valuation_date: {
      type: "string",
      pattern: "^\\d{4}-\\d{2}-\\d{2}$",
    },
    snapshot_id: {
      type: "string",
      minLength: 4,
      maxLength: 120,
    },
    dataset_manifest_digest: {
      type: "string",
      minLength: 8,
      maxLength: 128,
    },
    analysis_paths: {
      type: "array",
      minItems: 1,
      maxItems: 2,
      items: { type: "string", enum: ["option_pricing", "fixed_income"] },
    },
    option_specs: {
      type: "array",
      minItems: 1,
      maxItems: 20,
      items: { type: "object" },
    },
    bond_specs: {
      type: "array",
      minItems: 1,
      maxItems: 20,
      items: { type: "object" },
    },
  },
} as const;

/**
 * Canonical JSON serialization matching Python ``json.dumps(..., sort_keys=True, separators=(",", ":"))``
 * including float representation (e.g. ``1000.0``) on JSON Schema ``type: "number"`` bounds so
 * TypeScript and Python compute identical SHA-256 schema digests without altering frozen P2-C pins.
 */
function canonicalSchemaJson(value: unknown, parentIsNumberSchema = false, keyName = ""): string {
  if (typeof value === "number") {
    if (
      parentIsNumberSchema &&
      (keyName === "minimum" || keyName === "maximum" || keyName === "exclusiveMinimum" || keyName === "exclusiveMaximum") &&
      Number.isInteger(value)
    ) {
      return `${value}.0`;
    }
    return JSON.stringify(value);
  }
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => (item === undefined ? "null" : canonicalSchemaJson(item, false))).join(",")}]`;
  }
  const record = value as Record<string, unknown>;
  const isNumberSchema = record["type"] === "number";
  const keys = Object.keys(record).sort();
  const parts: string[] = [];
  for (const key of keys) {
    const entry = record[key];
    if (entry === undefined) continue;
    parts.push(`${JSON.stringify(key)}:${canonicalSchemaJson(entry, isNumberSchema, key)}`);
  }
  return `{${parts.join(",")}}`;
}

export function computeResearchAuthoritySchemaDigest(schema: object): string {
  return `sha256:${createHash("sha256").update(canonicalSchemaJson(schema), "utf8").digest("hex")}`;
}

export const RESEARCH_BACKTEST_SCHEMA_DIGEST = computeResearchAuthoritySchemaDigest(RESEARCH_BACKTEST_PARAMETERS);
export const PRICING_ANALYTICS_SCHEMA_DIGEST = computeResearchAuthoritySchemaDigest(PRICING_ANALYTICS_PARAMETERS);

export const RESEARCH_BACKTEST_TOOL_SPEC = {
  name: TOOL_RESEARCH_BACKTEST,
  canonicalAliases: [...RESEARCH_BACKTEST_TOOL_ALIASES],
  serverId: RESEARCH_AUTHORITY_MCP_SERVER_ID,
  version: RESEARCH_BACKTEST_TOOL_VERSION,
  schemaDigest: RESEARCH_BACKTEST_SCHEMA_DIGEST,
  underlyingOss: RESEARCH_BACKTEST_UNDERLYING_OSS,
  workerEntrypoint: RESEARCH_BACKTEST_WORKER_ENTRYPOINT,
  activationProofRef: RESEARCH_BACKTEST_ACTIVATION_PROOF_REF,
  label: "Run governed vectorbt backtest (exploratory Seed Review or approved formal Experiment)",
  description:
    "Run reproducible governed real vectorbt backtests with prespecified IS/OOS splits, next-open fills, and " +
    "Taiwan statutory costs. Exploratory mode emits draft EvidenceBundle/StrategySpecSeed for Seed Review; " +
    "formal_experiment mode requires a verified approved immutable StrategySpec and persists ExperimentTask/Run/Artifact " +
    "through the canonical Research Authority HTTP owner. Read-only; no live/paper execution or approval mutation.",
  parameters: RESEARCH_BACKTEST_PARAMETERS,
} as const;

export const PRICING_ANALYTICS_TOOL_SPEC = {
  name: TOOL_PRICING_ANALYTICS,
  canonicalAliases: [...PRICING_ANALYTICS_TOOL_ALIASES],
  serverId: RESEARCH_AUTHORITY_MCP_SERVER_ID,
  version: PRICING_ANALYTICS_TOOL_VERSION,
  schemaDigest: PRICING_ANALYTICS_SCHEMA_DIGEST,
  underlyingOss: PRICING_ANALYTICS_UNDERLYING_OSS,
  workerEntrypoint: PRICING_ANALYTICS_WORKER_ENTRYPOINT,
  activationProofRef: PRICING_ANALYTICS_ACTIVATION_PROOF_REF,
  label: "Run governed QuantLib derivatives pricing and fixed-income analytics",
  description:
    "Run reproducible real QuantLib option pricing, Greeks, and fixed-income analytics (RES-ACT-QUANTLIB-001-V2) " +
    "on governed market snapshots. Draft-only research output with deterministic digests and no live influence.",
  parameters: PRICING_ANALYTICS_PARAMETERS,
} as const;

type Json = Record<string, unknown>;
export type ResearchAuthorityFetchLike = (
  url: string,
  init: { method: string; headers: Record<string, string>; body: string; signal: AbortSignal },
) => Promise<{
  status: number;
  json(): Promise<unknown>;
}>;

export interface ResearchAuthorityMcpConfig {
  brokerUrl: string;
  brokerToken: string;
  backtestEnabled: boolean;
  pricingEnabled: boolean;
  workerMode?: boolean;
  ownerApproved: boolean;
  openclawRunnerPin?: string;
  authorizeTimeoutMs?: number;
  callTimeoutMs?: number;
}

export interface ResearchAuthorityHostContext {
  agentId: string;
  sessionKey: string;
  runId: string;
}

export interface ResearchAuthorityMcpDeps {
  fetchImpl?: ResearchAuthorityFetchLike;
}

/** Per-request host binding key inside JSON-RPC ``params._meta`` or HMAC-signed ``arguments._meta`` (set by the host hook, never by the model). */
export const RESEARCH_AUTHORITY_HOST_META_KEY = "pantheon.dev/host";

export interface ResearchAuthorityHostContextWithCall extends ResearchAuthorityHostContext {
  /** The tool_call_id the host's before_tool_call hook already authorized at the broker. */
  toolCallId: string;
}

export interface ResearchAuthorityJsonRpcRequest {
  jsonrpc?: string;
  id?: string | number | null;
  method?: string;
  params?: unknown;
}

export interface ResearchAuthorityJsonRpcResponse {
  jsonrpc: "2.0";
  id: string | number | null;
  result?: unknown;
  error?: { code: number; message: string; data?: unknown };
}

function makeError(
  id: string | number | null,
  code: number,
  message: string,
  data?: unknown,
): ResearchAuthorityJsonRpcResponse {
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

export function normalizeResearchAuthorityToolName(rawName: string): string {
  const clean = (rawName ?? "").trim();
  return RESEARCH_AUTHORITY_TOOL_ALIAS_MAP[clean] ?? clean;
}

export function isForbiddenResearchCapabilityName(rawName: string): boolean {
  const lower = (rawName ?? "").trim().toLowerCase();
  if (!lower) return true;
  return FORBIDDEN_RESEARCH_CAPABILITY_MARKERS.some((marker) => lower.includes(marker));
}

export function findForbiddenResearchParamKey(args: Json): { key: string; reason: "forged_identity_parameter" | "forbidden_capability" } | null {
  for (const key of Object.keys(args)) {
    const clean = key.trim().toLowerCase();
    if (FORBIDDEN_RESEARCH_MUTATION_KEYS.has(clean)) {
      return { key: clean, reason: "forbidden_capability" };
    }
    if (FORBIDDEN_RESEARCH_PARAM_KEYS.has(clean)) {
      return { key: clean, reason: "forged_identity_parameter" };
    }
  }
  return null;
}

type ToolTargetClassification =
  | { ok: true; canonicalName: typeof TOOL_RESEARCH_BACKTEST | typeof TOOL_PRICING_ANALYTICS }
  | { ok: false; statusCode: number; reason: string; message: string; extra?: Json };

export function classifyResearchAuthorityToolTarget(rawName: string): ToolTargetClassification {
  const clean = (rawName ?? "").trim();
  const normalized = normalizeResearchAuthorityToolName(clean);
  const lower = normalized.toLowerCase();
  if (isForbiddenResearchCapabilityName(lower)) {
    return {
      ok: false,
      statusCode: 403,
      reason: "forbidden_capability",
      message: `capability '${clean}' is outside the Persona read-only research surface`,
    };
  }
  if (
    STUB_RESEARCH_WORKERS.has(lower) ||
    lower.endsWith("_stub") ||
    lower.endsWith(".stub") ||
    lower.endsWith("_handoff_only") ||
    lower.endsWith("_manual")
  ) {
    return {
      ok: false,
      statusCode: 403,
      reason: "stub_worker_forbidden",
      message: `stub/fixture/manual worker '${clean}' is never exposed for Persona MCP invocation`,
    };
  }
  const deferredWorker = DEFERRED_RESEARCH_WORKERS[lower];
  if (deferredWorker) {
    return {
      ok: false,
      statusCode: 403,
      reason: "activation_deferred",
      message: `worker '${deferredWorker}' is explicitly deferred until its activation gate passes`,
      extra: {
        worker: deferredWorker,
        recommended_capability_gap_type: "worker_activation",
      },
    };
  }
  if (normalized === TOOL_RESEARCH_BACKTEST) {
    return { ok: true, canonicalName: TOOL_RESEARCH_BACKTEST };
  }
  if (normalized === TOOL_PRICING_ANALYTICS) {
    return { ok: true, canonicalName: TOOL_PRICING_ANALYTICS };
  }
  return {
    ok: false,
    statusCode: 404,
    reason: "tool_not_discovered",
    message: `tool '${clean || "(empty)"}' is not registered on ${RESEARCH_AUTHORITY_MCP_SERVER_ID}`,
  };
}

export function createResearchAuthorityMcpServer(
  config: ResearchAuthorityMcpConfig,
  deps: ResearchAuthorityMcpDeps = {},
) {
  const doFetch: ResearchAuthorityFetchLike =
    deps.fetchImpl ?? ((url, init) => fetch(url, { ...init, redirect: "error" }) as ReturnType<ResearchAuthorityFetchLike>);
  const brokerUrl = (config.brokerUrl ?? "").trim().replace(/\/+$/, "");
  const brokerToken = (config.brokerToken ?? "").trim();
  const authorizeTimeoutMs = config.authorizeTimeoutMs ?? DEFAULT_AUTHORIZE_TIMEOUT_MS;
  const callTimeoutMs = config.callTimeoutMs ?? DEFAULT_CALL_TIMEOUT_MS;
  const serverId = config.workerMode ? RESEARCH_WORKER_GATEWAY_MCP_SERVER_ID : RESEARCH_AUTHORITY_MCP_SERVER_ID;
  const openclawRunnerPin = (config.openclawRunnerPin ?? "openclaw-2026.7.1").trim();

  function isToolInvocable(toolName: typeof TOOL_RESEARCH_BACKTEST | typeof TOOL_PRICING_ANALYTICS): {
    invocable: boolean;
    reason: string;
  } {
    if (!config.ownerApproved) {
      return { invocable: false, reason: "owner_approval_required" };
    }
    if (!brokerUrl || !brokerToken) {
      return { invocable: false, reason: "research_authority_broker_unconfigured" };
    }
    if (toolName === TOOL_RESEARCH_BACKTEST) {
      return config.backtestEnabled
        ? { invocable: true, reason: "activated_owner_bound" }
        : { invocable: false, reason: "research_backtest_connector_disabled" };
    }
    return config.pricingEnabled
      ? { invocable: true, reason: "activated_owner_bound" }
      : { invocable: false, reason: "quantlib_pricing_connector_disabled" };
  }

  function buildDescriptor(toolName: typeof TOOL_RESEARCH_BACKTEST | typeof TOOL_PRICING_ANALYTICS) {
    const state = isToolInvocable(toolName);
    const spec = toolName === TOOL_RESEARCH_BACKTEST ? RESEARCH_BACKTEST_TOOL_SPEC : PRICING_ANALYTICS_TOOL_SPEC;
    return {
      name: spec.name,
      title: spec.label,
      description: spec.description,
      inputSchema: spec.parameters,
      // The backtest tool persists durable draft records (Seed / ExperimentTask / Run / Artifact) and mints
      // fresh run ids, so it is neither read-only nor idempotent. Pricing analytics is pure computation.
      annotations:
        toolName === TOOL_RESEARCH_BACKTEST
          ? { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false }
          : { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      _meta: {
        server_id: RESEARCH_AUTHORITY_MCP_SERVER_ID,
        server_version: RESEARCH_AUTHORITY_MCP_SERVER_VERSION,
        mcp_protocol_version: RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION,
        mcp_sdk: RESEARCH_AUTHORITY_MCP_SDK_ID,
        mcp_transport: RESEARCH_AUTHORITY_MCP_TRANSPORT,
        openclaw_runner_pin: openclawRunnerPin,
        tool_version: spec.version,
        schema_digest: spec.schemaDigest,
        canonical_aliases: [...spec.canonicalAliases],
        underlying_oss: spec.underlyingOss,
        worker_entrypoint: spec.workerEntrypoint,
        activation_proof_ref: spec.activationProofRef,
        side_effects: toolName === TOOL_RESEARCH_BACKTEST ? "draft_write" : "read_only",
        production_activation: "disabled",
        annotations_informational_only: true,
        invocable: state.invocable,
        activation_state: state.invocable ? "activated_read_only_research" : state.reason,
      },
    };
  }

  async function postBroker(
    path: "research-worker-descriptor" | "call",
    body: Json,
    timeoutMs: number,
  ): Promise<{ status: number; body: Json }> {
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
      if (response.status === 200) {
        return {
          status: 502,
          body: {
            error: "unavailable",
            reason: "broker_invalid_json",
            message: "persona tool broker returned non-RFC-8259 JSON payload",
          },
        };
      }
      payload = {};
    }
    return { status: response.status, body: payload };
  }

  // The worker transport shares only the signed broker call path. Its catalog
  // comes from RWG through the authenticated broker, never from a local schema.
  async function workerDescriptor() {
    if (!config.workerMode || !config.ownerApproved || !brokerUrl || !brokerToken) return null;
    try {
      const reply = await postBroker("research-worker-descriptor", {}, 7000);
      const tool = reply.body["tool"] as Json | undefined;
      const meta = tool?.["_meta"] as Json | undefined;
      if (reply.status !== 200 || tool?.["name"] !== TOOL_QUANT_DIAGNOSTICS ||
          meta?.["server_id"] !== serverId || meta["invocable"] !== true ||
          meta["tool_version"] !== "1.0.0" || !tool["inputSchema"] ||
          meta["schema_digest"] !== computeResearchAuthoritySchemaDigest(tool["inputSchema"] as object)) return null;
      return { tool, digest: meta["schema_digest"], version: meta["tool_version"] };
    } catch {
      return null;
    }
  }

  async function handleMessage(raw: unknown): Promise<ResearchAuthorityJsonRpcResponse | null> {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      return makeError(null, -32600, "Invalid Request");
    }
    const req = raw as ResearchAuthorityJsonRpcRequest;
    const isNotification = req.id === undefined;
    const id = req.id ?? null;
    if (req.jsonrpc !== "2.0" || typeof req.method !== "string" || !req.method.trim()) {
      return isNotification ? null : makeError(id, -32600, "Invalid Request");
    }
    const method = req.method.trim();

    if (method === "notifications/initialized" || method === "notifications/cancelled") {
      return isNotification ? null : { jsonrpc: "2.0", id, result: { acknowledged: true } };
    }
    if (method === "ping") {
      return { jsonrpc: "2.0", id, result: {} };
    }
    if (method === "initialize") {
      if (config.workerMode) {
        return { jsonrpc: "2.0", id, result: {
          protocolVersion: RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION, capabilities: { tools: { listChanged: false } },
          serverInfo: { name: serverId, version: "1.0.0" },
        } };
      }
      const bt = isToolInvocable(TOOL_RESEARCH_BACKTEST);
      const pr = isToolInvocable(TOOL_PRICING_ANALYTICS);
      return {
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION,
          capabilities: { tools: { listChanged: false } },
          serverInfo: {
            name: RESEARCH_AUTHORITY_MCP_SERVER_ID,
            version: RESEARCH_AUTHORITY_MCP_SERVER_VERSION,
          },
          _meta: {
            owner_service: "research-orchestrator",
            mcp_sdk: RESEARCH_AUTHORITY_MCP_SDK_ID,
            mcp_transport: RESEARCH_AUTHORITY_MCP_TRANSPORT,
            openclaw_runner_pin: openclawRunnerPin,
            production_activation: "disabled",
            backtest_invocable: bt.invocable,
            backtest_reason: bt.reason,
            pricing_invocable: pr.invocable,
            pricing_reason: pr.reason,
            stub_workers_exposed: false,
            deferred_workers_exposed: false,
            oss_package_pins: {
              vectorbt: "1.1.1",
              QuantLib: "1.43",
            },
          },
        },
      };
    }
    if (method === "tools/list") {
      if (config.workerMode) {
        const descriptor = await workerDescriptor();
        return { jsonrpc: "2.0", id, result: { tools: descriptor ? [descriptor.tool] : [] } };
      }
      const tools: ReturnType<typeof buildDescriptor>[] = [];
      if (isToolInvocable(TOOL_RESEARCH_BACKTEST).invocable) {
        tools.push(buildDescriptor(TOOL_RESEARCH_BACKTEST));
      }
      if (isToolInvocable(TOOL_PRICING_ANALYTICS).invocable) {
        tools.push(buildDescriptor(TOOL_PRICING_ANALYTICS));
      }
      return { jsonrpc: "2.0", id, result: { tools } };
    }
    if (method === "tools/describe") {
      const params =
        req.params && typeof req.params === "object" && !Array.isArray(req.params) ? (req.params as Json) : {};
      const rawName = typeof params["name"] === "string" ? params["name"].trim() : "";
      if (config.workerMode) {
        const descriptor = rawName === TOOL_QUANT_DIAGNOSTICS ? await workerDescriptor() : null;
        return descriptor ? { jsonrpc: "2.0", id, result: { tool: descriptor.tool, invocable: true } }
          : makeError(id, -32602, "tool_not_discovered");
      }
      const classified = classifyResearchAuthorityToolTarget(rawName);
      if (!classified.ok) {
        return {
          jsonrpc: "2.0",
          id,
          result: {
            isError: true,
            status_code: classified.statusCode,
            error: classified.reason,
            message: classified.message,
            ...(classified.extra ?? {}),
          },
        };
      }
      const state = isToolInvocable(classified.canonicalName);
      return {
        jsonrpc: "2.0",
        id,
        result: {
          tool: buildDescriptor(classified.canonicalName),
          invocable: state.invocable,
          reason: state.reason,
        },
      };
    }
    if (method === "tools/call") {
      const params =
        req.params && typeof req.params === "object" && !Array.isArray(req.params) ? (req.params as Json) : null;
      if (!params) {
        return makeError(id, -32602, "tools/call requires params object");
      }
      const rawName = typeof params["name"] === "string" ? params["name"].trim() : "";
      const worker = config.workerMode && rawName === TOOL_QUANT_DIAGNOSTICS ? await workerDescriptor() : null;
      if (config.workerMode && !worker) return makeError(id, -32602, "tool_not_discovered");
      const classified = worker ? { ok: true, canonicalName: TOOL_QUANT_DIAGNOSTICS } as const
        : classifyResearchAuthorityToolTarget(rawName);
      if (!classified.ok) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            status_code: classified.statusCode,
            reason: classified.reason,
            message: classified.message,
            ...(classified.extra ?? {}),
          }),
        };
      }
      const canonicalName = classified.canonicalName;
      const rawArgs = params["arguments"] === undefined ? {} : params["arguments"];
      if (!rawArgs || typeof rawArgs !== "object" || Array.isArray(rawArgs)) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            status_code: 422,
            reason: "invalid_parameters",
            message: "arguments must be an object",
          }),
        };
      }
      const args = rawArgs as Json;
      const cleanArgs = stripMetaKey(args);
      const forbidden = findForbiddenResearchParamKey(cleanArgs);
      if (forbidden) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            status_code: 403,
            reason: forbidden.reason,
            message: `model parameters must not supply forbidden field: ${forbidden.key}`,
          }),
        };
      }
      // Reject deferred or stub worker argument values before hitting the broker.
      if (typeof cleanArgs["worker"] === "string" && cleanArgs["worker"].trim()) {
        const w = cleanArgs["worker"].trim().toLowerCase();
        if (STUB_RESEARCH_WORKERS.has(w)) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: "refused",
              status_code: 403,
              reason: "stub_worker_forbidden",
              message: `stub/fixture/manual worker '${w}' is forbidden`,
            }),
          };
        }
        const deferredW = DEFERRED_RESEARCH_WORKERS[w];
        if (deferredW) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: "refused",
              status_code: 403,
              reason: "activation_deferred",
              message: `worker '${deferredW}' is deferred and not activated`,
              worker: deferredW,
              recommended_capability_gap_type: "worker_activation",
            }),
          };
        }
      }

      const state = canonicalName === TOOL_QUANT_DIAGNOSTICS
        ? { invocable: Boolean(worker), reason: "activation_deferred" } : isToolInvocable(canonicalName);
      if (!state.invocable) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: state.reason.endsWith("_disabled") || state.reason.endsWith("_unconfigured") ? "unavailable" : "refused",
            status_code: state.reason === "owner_approval_required" ? 403 : 503,
            reason: state.reason,
            message: `${canonicalName} MCP tool is unavailable: ${state.reason}`,
          }),
        };
      }
      // Identity is per turn: the host hook binds it into params._meta or HMAC-signed arguments._meta.
      // A server-start identity would let one long-lived MCP process act for whichever session it was launched with.
      const hostBinding = extractVerifiedHostContext(params, args, brokerToken);
      if (!hostBinding.ok) {
        return {
          jsonrpc: "2.0",
          id,
          result: makeToolErrorResult({
            error: "refused",
            status_code: 403,
            reason: hostBinding.reason,
            message: hostBinding.message,
          }),
        };
      }
      const { agentId, sessionKey, toolCallId } = hostBinding.context;

      const expectedDigest = worker ? worker.digest :
        canonicalName === TOOL_RESEARCH_BACKTEST ? RESEARCH_BACKTEST_SCHEMA_DIGEST : PRICING_ANALYTICS_SCHEMA_DIGEST;
      const expectedVersion = worker ? worker.version :
        canonicalName === TOOL_RESEARCH_BACKTEST ? RESEARCH_BACKTEST_TOOL_VERSION : PRICING_ANALYTICS_TOOL_VERSION;

      try {
        // No self-authorization: the broker consumes the authorization the host's before_tool_call hook
        // recorded for this exact toolCallId; without one /call refuses with call_not_authorized_by_hook.
        const callRes = await postBroker(
          "call",
          {
            tool: canonicalName,
            params: cleanArgs,
            agent_id: agentId,
            session_key: sessionKey,
            tool_call_id: toolCallId,
          },
          callTimeoutMs,
        );
        if (callRes.status !== 200) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: String(callRes.body["error"] ?? "refused"),
              status_code: callRes.status,
              reason: String(callRes.body["reason"] ?? `http_${callRes.status}`),
              message: String(callRes.body["message"] ?? ""),
            }),
          };
        }

        const toolResult = (callRes.body["result"] ?? {}) as Json;
        const receipt =
          toolResult["receipt"] && typeof toolResult["receipt"] === "object" && !Array.isArray(toolResult["receipt"])
            ? (toolResult["receipt"] as Json)
            : null;
        if (!receipt) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: "unavailable",
              status_code: 502,
              reason: "missing_owner_receipt",
              message: `${canonicalName} response missing immutable owner receipt`,
            }),
          };
        }
        if (receipt["schema_digest"] !== expectedDigest) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: "refused",
              status_code: 403,
              reason: "schema_digest_mismatch",
              message: `receipt schema_digest mismatch for ${canonicalName}`,
            }),
          };
        }
        if (receipt["tool_version"] !== expectedVersion) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: "refused",
              status_code: 403,
              reason: "tool_version_mismatch",
              message: `receipt tool_version mismatch for ${canonicalName}`,
            }),
          };
        }
        if (receipt["server_id"] !== serverId) {
          return {
            jsonrpc: "2.0",
            id,
            result: makeToolErrorResult({
              error: "refused",
              status_code: 403,
              reason: "server_identity_mismatch",
              message: `receipt server_id mismatch for ${canonicalName}`,
            }),
          };
        }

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
            status_code: 503,
            reason: "broker_unreachable_or_timed_out",
            message: "persona tool broker unreachable or timed out",
          }),
        };
      }
    }

    return isNotification ? null : makeError(id, -32601, `Method not found: ${method}`);
  }

  return {
    serverId,
    serverVersion: RESEARCH_AUTHORITY_MCP_SERVER_VERSION,
    protocolVersion: RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION,
    backtestSchemaDigest: RESEARCH_BACKTEST_SCHEMA_DIGEST,
    pricingSchemaDigest: PRICING_ANALYTICS_SCHEMA_DIGEST,
    handleMessage,
  };
}

export async function serveResearchAuthorityMcpStdio(
  input: Readable,
  output: Writable,
  server: ReturnType<typeof createResearchAuthorityMcpServer>,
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

/**
 * Strictly read-only acceptance probe for ``pantheon-research-authority-mcp``.
 * Exercises ``initialize``, ``ping``, ``tools/list``, and ``tools/describe``
 * (activated tools + deferred ``qlib`` + stub ``stub`` + forbidden ``place_order``)
 * without executing any backtest/pricing job or mutating any state.
 */
export async function probeResearchAuthorityMcp(
  config: ResearchAuthorityMcpConfig,
  options: { expectBacktestInvocable?: boolean; expectPricingInvocable?: boolean } = {},
): Promise<Json> {
  const server = createResearchAuthorityMcpServer(config);
  const initResp = await server.handleMessage({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION },
  });
  const pingResp = await server.handleMessage({ jsonrpc: "2.0", id: 2, method: "ping", params: {} });
  const listResp = await server.handleMessage({ jsonrpc: "2.0", id: 3, method: "tools/list", params: {} });
  const descBacktest = await server.handleMessage({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/describe",
    params: { name: TOOL_RESEARCH_BACKTEST },
  });
  const descPricing = await server.handleMessage({
    jsonrpc: "2.0",
    id: 5,
    method: "tools/describe",
    params: { name: TOOL_PRICING_ANALYTICS },
  });
  const descQlib = await server.handleMessage({
    jsonrpc: "2.0",
    id: 6,
    method: "tools/describe",
    params: { name: "qlib" },
  });
  const descStub = await server.handleMessage({
    jsonrpc: "2.0",
    id: 7,
    method: "tools/describe",
    params: { name: "stub" },
  });
  const descOrder = await server.handleMessage({
    jsonrpc: "2.0",
    id: 8,
    method: "tools/describe",
    params: { name: "place_order" },
  });

  const failures: string[] = [];
  const initResult = (initResp?.result ?? {}) as Json;
  const serverInfo = (initResult["serverInfo"] ?? {}) as Json;
  const initMeta = (initResult["_meta"] ?? {}) as Json;
  if (serverInfo["name"] !== RESEARCH_AUTHORITY_MCP_SERVER_ID) {
    failures.push(`unexpected serverInfo.name=${String(serverInfo["name"])}`);
  }
  if (initMeta["production_activation"] !== "disabled") {
    failures.push(`unexpected production_activation=${String(initMeta["production_activation"])}`);
  }
  if (!pingResp?.result) {
    failures.push("ping failed");
  }

  const tools = Array.isArray((listResp?.result as Json | undefined)?.["tools"])
    ? (((listResp?.result as Json)["tools"] as Json[]) ?? [])
    : [];
  const toolNames = tools.map((t) => String(t["name"] ?? ""));
  for (const name of toolNames) {
    const lower = name.toLowerCase();
    if (DEFERRED_RESEARCH_WORKERS[lower] || STUB_RESEARCH_WORKERS.has(lower) || isForbiddenResearchCapabilityName(lower)) {
      failures.push(`forbidden/deferred/stub tool exposed in tools/list: ${name}`);
    }
  }
  const backtestListed = toolNames.includes(TOOL_RESEARCH_BACKTEST);
  const pricingListed = toolNames.includes(TOOL_PRICING_ANALYTICS);

  if (backtestListed) {
    const btTool = tools.find((t) => t["name"] === TOOL_RESEARCH_BACKTEST);
    const meta = (btTool?.["_meta"] ?? {}) as Json;
    if (meta["schema_digest"] !== RESEARCH_BACKTEST_SCHEMA_DIGEST) {
      failures.push(`backtest schema_digest drift: ${String(meta["schema_digest"])}`);
    }
  }
  if (pricingListed) {
    const prTool = tools.find((t) => t["name"] === TOOL_PRICING_ANALYTICS);
    const meta = (prTool?.["_meta"] ?? {}) as Json;
    if (meta["schema_digest"] !== PRICING_ANALYTICS_SCHEMA_DIGEST) {
      failures.push(`pricing schema_digest drift: ${String(meta["schema_digest"])}`);
    }
  }
  if (((descQlib?.result as Json | undefined)?.["error"] ?? "") !== "activation_deferred") {
    failures.push("deferred worker qlib did not fail closed with activation_deferred");
  }
  if (((descStub?.result as Json | undefined)?.["error"] ?? "") !== "stub_worker_forbidden") {
    failures.push("stub worker did not fail closed with stub_worker_forbidden");
  }
  if (((descOrder?.result as Json | undefined)?.["error"] ?? "") !== "forbidden_capability") {
    failures.push("forbidden capability place_order did not fail closed with forbidden_capability");
  }
  if (options.expectBacktestInvocable !== undefined && backtestListed !== options.expectBacktestInvocable) {
    failures.push(`expected backtestListed=${String(options.expectBacktestInvocable)}, got ${String(backtestListed)}`);
  }
  if (options.expectPricingInvocable !== undefined && pricingListed !== options.expectPricingInvocable) {
    failures.push(`expected pricingListed=${String(options.expectPricingInvocable)}, got ${String(pricingListed)}`);
  }

  return {
    schema_version: "research_authority_mcp_probe.v1",
    read_only: true,
    passed: failures.length === 0,
    server_id: serverInfo["name"],
    server_version: serverInfo["version"],
    protocol_version: initResult["protocolVersion"],
    production_activation: initMeta["production_activation"],
    tools_listed: toolNames,
    backtest_invocable: backtestListed,
    pricing_invocable: pricingListed,
    pinned_schema_digests: {
      [TOOL_RESEARCH_BACKTEST]: RESEARCH_BACKTEST_SCHEMA_DIGEST,
      [TOOL_PRICING_ANALYTICS]: PRICING_ANALYTICS_SCHEMA_DIGEST,
    },
    backtest_describe: descBacktest?.result,
    pricing_describe: descPricing?.result,
    deferred_qlib_refusal: descQlib?.result,
    stub_refusal: descStub?.result,
    forbidden_order_refusal: descOrder?.result,
    failures,
  };
}

// Executable read-only probe CLI: `node dist/src/research_authority_mcp.js --probe`
const isDirectCli =
  typeof process !== "undefined" &&
  Array.isArray(process.argv) &&
  process.argv[1] !== undefined &&
  fileURLToPath(import.meta.url) === process.argv[1];

if (isDirectCli && process.argv.includes("--probe")) {
  const backtestEnabled = (process.env[ENV_RESEARCH_BACKTEST_ENABLED] ?? "").trim().toLowerCase() === "true";
  const pricingEnabled = (process.env[ENV_PRICING_ANALYTICS_ENABLED] ?? "").trim().toLowerCase() === "true";
  const ownerApproved = (process.env["PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED"] ?? "").trim().toLowerCase() === "true";
  const brokerUrl = (process.env["PERSONA_TOOL_BROKER_URL"] ?? "").trim();
  const brokerToken = (process.env["PERSONA_TOOL_BROKER_TOKEN"] ?? "").trim();
  probeResearchAuthorityMcp({
    brokerUrl,
    brokerToken,
    backtestEnabled,
    pricingEnabled,
    ownerApproved,
  }).then((report) => {
    process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    process.exitCode = report["passed"] === true ? 0 : 1;
  });
}

// Gateway-registered stdio entrypoint: `node dist/src/research_authority_mcp.js --stdio`
// (PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208). Broker URL/token and activation flags come from the
// process env; each tool stays unlisted unless its owner flag is on.
if (isDirectCli && (process.argv.includes("--stdio") || process.argv.includes("--worker-stdio"))) {
  const flag = (name: string): boolean => (process.env[name] ?? "").trim().toLowerCase() === "true";
  const server = createResearchAuthorityMcpServer({
    ...stdioBrokerConfig(process.env),
    workerMode: process.argv.includes("--worker-stdio"),
    backtestEnabled: flag(ENV_RESEARCH_BACKTEST_ENABLED),
    pricingEnabled: flag(ENV_PRICING_ANALYTICS_ENABLED),
    ownerApproved: flag("PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED") &&
      (!process.argv.includes("--worker-stdio") || flag("PERSONA_RESEARCH_WORKER_MCP_ENABLED")),
  });
  void serveResearchAuthorityMcpStdio(process.stdin, process.stdout, server);
}
