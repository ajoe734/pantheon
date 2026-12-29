import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

import plugin, {
  MAX_CAPABILITY_CURSOR_CHARS,
  PANTHEON_TOOLS,
  PERSONA_CACHE_TTL_MS,
  PLUGIN_ID,
  PLUGIN_RUNTIME_TTL_MS,
  TOOL_ACTION_EVIDENCE_SEGMENT,
  TOOL_CAPABILITY_SNAPSHOT,
  TOOL_MENTAL_MODEL,
  TOOL_PROPOSAL,
  TOOL_RECALL,
  TOOL_SPECS,
  canonicalJson,
  computeSchemaDigest,
  createPlugin,
  parseConfig,
} from "../src/index.js";

type Handler = (event: any, ctx: any) => Promise<any>;

function parseMcpToolResult(result: any): any {
  assert.equal("structuredContent" in result, false, "MCP result must omit structuredContent");
  assert.equal(Array.isArray(result.content), true);
  assert.equal(result.content[0]?.type, "text");
  return JSON.parse(result.content[0].text);
}

const CONFIG = { brokerUrl: "http://adapter:8104/internal/persona-tools/v1/", brokerToken: "secret-1" };

interface Call {
  url: string;
  headers: Record<string, string>;
  body: any;
}

// Stateful stand-in for the broker: /authorize records (agent, session, tool call id, run), /call consumes it once.
function fakeBroker() {
  const recorded = new Map<string, string>();
  return (call: Call): { status: number; body: unknown } => {
    const b = call.body;
    const key = `${b.agent_id}|${b.session_key}|${b.tool_call_id}`;
    if (call.url.endsWith("/authorize")) {
      recorded.set(key, b.run_id);
      return { status: 200, body: { allowed: true, allowed_tools: [...PANTHEON_TOOLS] } };
    }
    if (!recorded.delete(key)) return { status: 403, body: { error: "refused", reason: "call_not_authorized_by_hook" } };
    return { status: 200, body: { result: { ok: true } } };
  };
}

function harness(opts: {
  respond?: (call: Call) => { status: number; body: unknown } | Promise<never>;
  config?: unknown;
  gatewayConfig?: unknown;
  runtimeVersion?: string;
  broker?: ReturnType<typeof fakeBroker>;
  apiId?: string;
  apiVersion?: string;
  now?: () => number;
} = {}) {
  const calls: Call[] = [];
  const respond = opts.respond ?? (opts.broker ?? fakeBroker());
  const fetchImpl = async (url: string, init: any) => {
    const call = { url, headers: init.headers, body: JSON.parse(init.body) };
    calls.push(call);
    const out = await respond(call);
    return { status: out.status, json: async () => out.body };
  };
  const instance = createPlugin({ fetchImpl: fetchImpl as any, env: {}, ...(opts.now ? { now: opts.now } : {}) });
  let hook: Handler | undefined;
  let llmInputHook: Handler | undefined;
  let llmOutputHook: Handler | undefined;
  let afterToolCallHook: Handler | undefined;
  let subagentSpawnedHook: Handler | undefined;
  let subagentEndedHook: Handler | undefined;
  let factory: ((ctx: any) => any) | undefined;
  let toolOptions: any;
  const registerOn = (
    target: {
      hook?: Handler;
      llmInputHook?: Handler;
      llmOutputHook?: Handler;
      afterToolCallHook?: Handler;
      subagentSpawnedHook?: Handler;
      subagentEndedHook?: Handler;
      factory?: (ctx: any) => any;
      options?: any;
    },
    override?: { apiId?: string; apiVersion?: string },
  ) =>
    instance.register({
      ...(override && "apiId" in override ? { id: override.apiId } : "apiId" in opts ? { id: opts.apiId } : {}),
      ...(override && "apiVersion" in override
        ? { version: override.apiVersion }
        : "apiVersion" in opts
          ? { version: opts.apiVersion }
          : {}),
      config: opts.gatewayConfig,
      runtime: { version: opts.runtimeVersion },
      pluginConfig: "config" in opts ? opts.config : CONFIG,
      registerTool(f: any, o: any) {
        target.factory = f;
        target.options = o;
      },
      on(name: string, handler: Handler) {
        if (name === "llm_input") {
          target.llmInputHook = handler;
        } else if (name === "llm_output") {
          target.llmOutputHook = handler;
        } else if (name === "after_tool_call") {
          target.afterToolCallHook = handler;
        } else if (name === "subagent_spawned") {
          target.subagentSpawnedHook = handler;
        } else if (name === "subagent_ended") {
          target.subagentEndedHook = handler;
        } else {
          target.hook = handler;
        }
      },
    } as any);
  const first: {
    hook?: Handler;
    llmInputHook?: Handler;
    llmOutputHook?: Handler;
    afterToolCallHook?: Handler;
    subagentSpawnedHook?: Handler;
    subagentEndedHook?: Handler;
    factory?: (ctx: any) => any;
    options?: any;
  } = {};
  registerOn(first);
  hook = first.hook;
  llmInputHook = first.llmInputHook;
  llmOutputHook = first.llmOutputHook;
  afterToolCallHook = first.afterToolCallHook;
  subagentSpawnedHook = first.subagentSpawnedHook;
  subagentEndedHook = first.subagentEndedHook;
  factory = first.factory;
  toolOptions = first.options;
  return {
    calls,
    hook: hook!,
    llmInputHook: llmInputHook!,
    llmOutputHook: llmOutputHook!,
    afterToolCallHook: afterToolCallHook!,
    subagentSpawnedHook: subagentSpawnedHook!,
    subagentEndedHook: subagentEndedHook!,
    factory: factory!,
    toolOptions,
    registerAgain: (override?: { apiId?: string; apiVersion?: string }) => {
      const t: any = {};
      registerOn(t, override);
      return t as {
        hook: Handler;
        llmInputHook: Handler;
        afterToolCallHook: Handler;
        subagentSpawnedHook: Handler;
        subagentEndedHook: Handler;
        factory: (ctx: any) => any;
      };
    },
  };
}

const HOOK_CTX = { agentId: "persona-alpha", sessionKey: "agent:persona-alpha:openresponses-user:s1", runId: "run-1" };

test("manifest contracts.tools lists exactly the registered tools and they are optional", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const manifest = JSON.parse(readFileSync(join(here, "..", "..", "openclaw.plugin.json"), "utf8"));
  assert.deepEqual([...manifest.contracts.tools].sort(), [...PANTHEON_TOOLS].sort());
  assert.deepEqual(Object.keys(manifest.toolMetadata).sort(), [...PANTHEON_TOOLS].sort());
  assert.equal(manifest.id, plugin.id);
  assert.equal(manifest.configSchema.required, undefined); // config may come from the env
  assert.equal(manifest.enabledByDefault, true);
  assert.ok(!JSON.stringify(manifest).includes("reflect"));
  const pkg = JSON.parse(readFileSync(join(here, "..", "..", "package.json"), "utf8"));
  assert.deepEqual(pkg.openclaw.extensions, ["./dist/src/index.js"]);
});

test("registers five brokered tools with JSON-schema parameters and no reflect tool", () => {
  const { factory, toolOptions } = harness();
  const tools = factory({ agentId: "persona-alpha", sessionKey: "k" });
  assert.deepEqual(
    tools.map((t: any) => t.name),
    [TOOL_RECALL, TOOL_MENTAL_MODEL, TOOL_CAPABILITY_SNAPSHOT, TOOL_PROPOSAL, TOOL_ACTION_EVIDENCE_SEGMENT],
  );
  assert.deepEqual(toolOptions, { names: [...PANTHEON_TOOLS], optional: true });
  for (const tool of tools) {
    assert.equal(tool.parameters.type, "object");
    assert.equal(tool.parameters.additionalProperties, false);
    assert.equal(typeof tool.execute, "function");
  }
  assert.deepEqual(TOOL_SPECS.map((s) => s.name), [...PANTHEON_TOOLS]);
  assert.ok(!tools.some((t: any) => /reflect/i.test(t.name)));
  const recall = tools[0].parameters;
  assert.deepEqual(recall.required, ["query"]);
  assert.deepEqual(recall.properties.bank.enum, ["own", "facts"]);
  assert.equal(recall.properties.persona_id, undefined); // the agent cannot name a persona
  const snapshot = tools[2].parameters;
  assert.equal(snapshot.required, undefined); // accepts {}
  assert.deepEqual(Object.keys(snapshot.properties).sort(), ["cursor", "include_schema_ref", "limit", "query"]);
  assert.equal(snapshot.properties.cursor.maxLength, MAX_CAPABILITY_CURSOR_CHARS);
  assert.equal(MAX_CAPABILITY_CURSOR_CHARS, 512);
  assert.equal(snapshot.properties.query.maxLength, 200);
  for (const forbidden of ["tenant_id", "persona_id", "role", "endpoint", "snapshot_id", "purpose"]) {
    assert.equal(snapshot.properties[forbidden], undefined);
  }
  assert.ok(tools[3].parameters.properties.kind.enum.includes("meeting_action"));
  const seg = tools[4].parameters;
  assert.deepEqual(seg.required, ["ticket_id", "artifact_id"]);
  assert.deepEqual(seg.properties.kind.enum, ["research_note", "research_artifact"]);
  assert.equal(seg.properties.max_bytes.maximum, 1200);
  for (const forbidden of ["tenant_id", "persona_id", "endpoint", "url", "token"]) {
    assert.equal(seg.properties[forbidden], undefined);
  }
});

test("no identity from the host means no tool is exposed", () => {
  const { factory } = harness();
  assert.equal(factory({}), null);
  assert.equal(factory({ agentId: "a" }), null);
});

test("authorized call forwards tool, params and host identity with the plugin-config secret only", async () => {
  const { calls, hook, factory } = harness();
  const params = { query: "momentum" };
  assert.equal(await hook({ toolName: TOOL_RECALL, params, toolCallId: "tc-1" }, HOOK_CTX), undefined);
  assert.equal(calls[0]!.url, "http://adapter:8104/internal/persona-tools/v1/authorize");
  const tool = factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey }).find((t: any) => t.name === TOOL_RECALL);
  const result = await tool.execute("tc-1", params);
  const call = calls[1]!;
  assert.equal(call.url, "http://adapter:8104/internal/persona-tools/v1/call");
  assert.deepEqual(call.body, {
    tool: TOOL_RECALL, params, agent_id: "persona-alpha", session_key: HOOK_CTX.sessionKey, tool_call_id: "tc-1",
  });
  assert.equal(call.headers["Authorization"], "Bearer secret-1");
  assert.deepEqual(Object.keys(call.headers).sort(), ["Authorization", "Content-Type"]);
  assert.deepEqual(result.details, { ok: true });
  assert.equal(JSON.parse(result.content[0].text).ok, true);
});

test("model-supplied identity in params is forwarded as params only, never as identity", async () => {
  const { calls, hook, factory } = harness();
  const params = { query: "q", agent_id: "persona-beta", run_id: "forged", session_key: "forged" };
  await hook({ toolName: TOOL_RECALL, params, toolCallId: "tc-2" }, HOOK_CTX);
  const tool = factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey })[0];
  await tool.execute("tc-2", params);
  for (const call of calls) {
    assert.equal(call.body.agent_id, "persona-alpha");
    if (call.url.endsWith("/authorize")) assert.equal(call.body.run_id, "run-1");
    assert.equal(call.body.session_key, HOOK_CTX.sessionKey);
  }
});

test("hook blocks a non-persona agent when the broker refuses", async () => {
  const { hook } = harness({ respond: () => ({ status: 403, body: { error: "refused", reason: "not_a_persona_agent" } }) });
  const out = await hook({ toolName: TOOL_PROPOSAL, params: {}, toolCallId: "t" }, { ...HOOK_CTX, agentId: "main" });
  assert.equal(out.block, true);
  assert.match(out.blockReason, /not_a_persona_agent/);
});

test("hook blocks on handler error, timeout, broker 5xx and a non-allowed answer", async () => {
  const cases: Array<() => any> = [
    () => Promise.reject(new Error("ECONNREFUSED")),
    () => Promise.reject(Object.assign(new Error("timed out"), { name: "TimeoutError" })),
    () => ({ status: 503, body: { reason: "agent_registry_unavailable" } }),
    () => ({ status: 200, body: { allowed: false } }),
    () => ({ status: 200, body: {} }),
  ];
  for (const respond of cases) {
    const { hook } = harness({ respond });
    const out = await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "t" }, HOOK_CTX);
    assert.equal(out?.block, true);
  }
});

test("a CLI-backend hook context without identity fields is blocked naming each missing field", async () => {
  const { hook, calls } = harness();
  const cli = { agentId: "persona-alpha" } as any; // no sessionKey, no runId
  const blocked = await hook({ toolName: TOOL_RECALL, params: { agent_id: "forged" } }, cli);
  assert.equal(blocked.block, true);
  assert.match(blocked.blockReason, /^persona_tools_blocked:missing_host_identity:session_key,run_id,tool_call_id/);
  assert.equal(calls.length, 0); // model-supplied identity is never accepted
  const noAgent = await hook({ toolName: TOOL_RECALL, runId: "r", toolCallId: "t" }, { sessionKey: "s" } as any);
  assert.match(noAgent.blockReason, /missing_host_identity:agent_id\b/);
});

test("hook blocks when host identity is incomplete and invalid config blocks everything", async () => {
  const { hook, calls } = harness();
  for (const ctx of [{ ...HOOK_CTX, agentId: undefined }, { ...HOOK_CTX, sessionKey: undefined }, { ...HOOK_CTX, runId: undefined }]) {
    assert.equal((await hook({ toolName: TOOL_RECALL, toolCallId: "t" }, ctx)).block, true);
  }
  assert.equal((await hook({ toolName: TOOL_RECALL, params: {} }, HOOK_CTX)).block, true); // no toolCallId
  assert.equal(calls.length, 0);
  const bad = harness({ config: { brokerUrl: "ftp://x", brokerToken: "" } });
  assert.equal((await bad.hook({ toolName: TOOL_RECALL, params: {}, toolCallId: "t" }, HOOK_CTX)).block, true);
  const missing = harness({ config: undefined });
  assert.equal(missing.hook, undefined); // no config and no broker token: inert
  assert.equal(missing.factory, undefined);
});

test("execute without a hook authorization fails closed (the broker has no record of it)", async () => {
  const { calls, factory } = harness();
  const tool = factory({ agentId: "persona-alpha", sessionKey: "k" })[0];
  await assert.rejects(tool.execute("never-authorized", { query: "q" }), /call_not_authorized_by_hook/);
  assert.equal(calls.length, 1);
  assert.ok(calls[0]!.url.endsWith("/call"));
});

test("a call the hook authorized succeeds when the tool comes from a different plugin instance than the hook", async () => {
  const { calls, hook, registerAgain } = harness();
  // OpenClaw loads another registry at execute time: the tool is taken from a second register() call.
  const second = registerAgain();
  assert.notEqual(second.hook, hook);
  await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-x" }, HOOK_CTX);
  const tool = second.factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey })[0];
  const result = await tool.execute("tc-x", { query: "q" });
  assert.deepEqual(result.details, { ok: true });
  assert.equal(calls.filter((c) => c.url.endsWith("/call")).length, 1);
  await assert.rejects(tool.execute("tc-x", { query: "q" }), /call_not_authorized_by_hook/);
});

test("an authorization is single-use and bound to the agent and session of the tool context", async () => {
  const { calls, hook, factory } = harness();
  await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-3" }, HOOK_CTX);
  const other = factory({ agentId: "persona-beta", sessionKey: HOOK_CTX.sessionKey })[0];
  await assert.rejects(other.execute("tc-3", { query: "q" }), /call_not_authorized_by_hook/);
  const own = factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey })[0];
  await own.execute("tc-3", { query: "q" });
  await assert.rejects(own.execute("tc-3", { query: "q" }), /call_not_authorized_by_hook/);
  assert.equal(calls.filter((c) => c.url.endsWith("/call") && c.body.agent_id === "persona-alpha").length, 2); // the successful call and the refused replay
});

test("broker refusal at call time surfaces as a tool error with the reason", async () => {
  const { hook, factory } = harness({
    respond: (call) => call.url.endsWith("/authorize")
      ? { status: 200, body: { allowed: true, allowed_tools: [TOOL_RECALL] } }
      : { status: 429, body: { error: "refused", reason: "run_call_limit_exceeded" } },
  });
  await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-4" }, HOOK_CTX);
  const tool = factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey })[0];
  await assert.rejects(tool.execute("tc-4", { query: "q" }), /run_call_limit_exceeded/);
});

test("a known persona agent is blocked from tools outside its profile; other agents are untouched", async () => {
  const { hook } = harness({
    respond: () => ({ status: 200, body: { allowed: true, allowed_tools: [TOOL_RECALL] } }),
  });
  assert.equal(await hook({ toolName: "exec", params: {} }, HOOK_CTX), undefined); // not yet known as a persona agent
  await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "t" }, HOOK_CTX);
  assert.equal((await hook({ toolName: "exec", params: {} }, HOOK_CTX)).block, true);
  assert.equal((await hook({ toolName: "web_search", params: {} }, HOOK_CTX)).block, true);
  assert.equal(await hook({ toolName: "read", params: {} }, HOOK_CTX), undefined);
  assert.equal(await hook({ toolName: "exec", params: {} }, { ...HOOK_CTX, agentId: "main" }), undefined);
});

test("panel interpretation run: the broker's narrower tool set is what the hook enforces", async () => {
  const { hook } = harness({
    respond: (call) => call.body.tool === TOOL_RECALL
      ? { status: 200, body: { allowed: true, allowed_tools: [TOOL_RECALL] } }
      : { status: 403, body: { error: "refused", reason: "tool_not_allowed_for_purpose" } },
  });
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "a" }, HOOK_CTX), undefined);
  for (const toolName of [TOOL_MENTAL_MODEL, TOOL_CAPABILITY_SNAPSHOT, TOOL_PROPOSAL]) {
    const out = await hook({ toolName, params: {}, toolCallId: "b" }, HOOK_CTX);
    assert.match(out.blockReason, /tool_not_allowed_for_purpose/);
  }
});

test("V02: warm daily_cycle cache for the same agentId cannot widen a concurrent panel_interpretation session", async () => {
  const dailyCtx = { agentId: "persona-alpha", sessionKey: "agent:persona-alpha:openresponses-user:daily-1", runId: "r-daily" };
  const panelCtx = { agentId: "persona-alpha", sessionKey: "agent:persona-alpha:openresponses-user:panel-1", runId: "r-panel" };
  const { hook } = harness({
    respond: (call) => {
      if (call.body.session_key === dailyCtx.sessionKey) {
        return { status: 200, body: { allowed: true, allowed_tools: [...PANTHEON_TOOLS] } };
      }
      if (call.body.tool === TOOL_RECALL) {
        return { status: 200, body: { allowed: true, allowed_tools: [TOOL_RECALL] } };
      }
      return { status: 403, body: { error: "refused", reason: "tool_not_allowed_for_purpose" } };
    },
  });
  // Warm the daily_cycle session cache with all four Pantheon tools.
  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "d1" }, dailyCtx), undefined);
  // Concurrent panel_interpretation session for the SAME agentId is still denied capability snapshot and non-profile tools.
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "p1" }, panelCtx), undefined);
  const deniedSnap = await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "p2" }, panelCtx);
  assert.equal(deniedSnap.block, true);
  assert.match(deniedSnap.blockReason, /tool_not_allowed_for_purpose/);
  assert.equal((await hook({ toolName: "exec", params: {} }, panelCtx)).block, true);
});

test("capability snapshot forwards max-length Unicode query and opaque bounded cursor", async () => {
  // 4-byte UTF-8 emojis (UTF-16 surrogate pairs) + CJK totaling 200 UTF-16 code units (>500 UTF-8 bytes).
  const unicodeQuery = `${"台股查詢🔍".repeat(33)}台股`;
  assert.equal(unicodeQuery.length, 200);
  assert.ok(Buffer.byteLength(unicodeQuery, "utf8") > 512);
  const opaqueCursor = `${"a".repeat(166)}.${"0".repeat(64)}`;
  assert.ok(opaqueCursor.length <= MAX_CAPABILITY_CURSOR_CHARS);
  const { calls, hook, factory } = harness();
  const params = { query: unicodeQuery, cursor: opaqueCursor, limit: 1 };
  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params, toolCallId: "tc-cur" }, HOOK_CTX), undefined);
  const snapTool = factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey })
    .find((t: any) => t.name === TOOL_CAPABILITY_SNAPSHOT);
  const res = await snapTool.execute("tc-cur", params);
  assert.deepEqual(res.details, { ok: true });
  const callBody = calls[1]!.body;
  assert.equal(callBody.tool, TOOL_CAPABILITY_SNAPSHOT);
  assert.deepEqual(callBody.params, params);
});

test("config parsing", () => {
  assert.equal(parseConfig(CONFIG).success, true);
  const ok = parseConfig({ ...CONFIG, callTimeoutMs: 1000 });
  assert.ok(ok.success && ok.data.callTimeoutMs === 1000 && ok.data.brokerUrl.endsWith("/v1"));
  for (const bad of [undefined, null, [], {}, { ...CONFIG, extra: 1 }, { ...CONFIG, callTimeoutMs: 5 }, { ...CONFIG, brokerToken: " " }]) {
    assert.equal(parseConfig(bad).success, false);
  }
});

test("the plugin source holds no memory or persona credential and no SDK import", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const source = readFileSync(join(here, "..", "..", "src", "index.ts"), "utf8");
  const code = source.replace(/\/\*[\s\S]*?\*\//, "");
  // The only env surface is the broker URL/token pair, read through one default (`deps.env ?? process.env`).
  assert.equal((code.match(/process\.env/g) ?? []).length, 1);
  assert.ok(code.includes("deps.env ?? process.env"));
  assert.ok(!/MEMORY_AUTH|PERSONA_SERVICE|hindsight/i.test(code));
  assert.ok(!/from "openclaw/.test(source));
});

test("env-provided broker config is used when plugin config is absent", async () => {
  const calls: any[] = [];
  const instance = createPlugin({
    env: { PERSONA_TOOL_BROKER_URL: "http://adapter:8104/internal/persona-tools/v1/", PERSONA_TOOL_BROKER_TOKEN: " env-secret " },
    fetchImpl: (async (url: string, init: any) => {
      calls.push({ url, headers: init.headers });
      return { status: 200, json: async () => ({ allowed: true, allowed_tools: [...PANTHEON_TOOLS] }) };
    }) as any,
  });
  let hook: Handler | undefined;
  instance.register({ registerTool() {}, on(_n: string, h: Handler) { hook = h; } } as any);
  const out = await hook!({ toolName: TOOL_RECALL, params: {}, toolCallId: "t" }, HOOK_CTX);
  assert.equal(out, undefined);
  assert.equal(calls[0].url, "http://adapter:8104/internal/persona-tools/v1/authorize");
  assert.equal(calls[0].headers.Authorization, "Bearer env-secret");
  // a token with an invalid URL fails closed rather than going inert
  const bad = createPlugin({ env: { PERSONA_TOOL_BROKER_TOKEN: "x" } });
  let badHook: Handler | undefined;
  bad.register({ registerTool() {}, on(_n: string, h: Handler) { badHook = h; } } as any);
  assert.equal((await badHook!({ toolName: TOOL_RECALL, params: {}, toolCallId: "t" }, HOOK_CTX)).block, true);
});

test("an empty validated plugin config object (what the gateway hands register) falls back to the env like a missing one", async () => {
  const env = { PERSONA_TOOL_BROKER_URL: "http://adapter:8104/internal/persona-tools/v1/", PERSONA_TOOL_BROKER_TOKEN: "env-secret" };
  const calls: any[] = [];
  const fetchImpl = (async (url: string, init: any) => {
    calls.push({ url, headers: init.headers });
    return { status: 200, json: async () => ({ allowed: true, allowed_tools: [...PANTHEON_TOOLS] }) };
  }) as any;
  const registered: string[] = [];
  let hook: Handler | undefined;
  createPlugin({ env, fetchImpl }).register({
    pluginConfig: {},
    registerTool(_f: any, o: any) { registered.push(...(o?.names ?? [o?.name])); },
    on(_n: string, h: Handler) { hook = h; },
  } as any);
  assert.ok(hook);
  assert.equal(await hook!({ toolName: TOOL_RECALL, params: {}, toolCallId: "t" }, HOOK_CTX), undefined);
  assert.equal(calls[0].url, "http://adapter:8104/internal/persona-tools/v1/authorize");
  assert.equal(calls[0].headers.Authorization, "Bearer env-secret");
  // empty config and no token: inert
  let inertHook: Handler | undefined;
  let inertTools = 0;
  createPlugin({ env: {} }).register({ pluginConfig: {}, registerTool() { inertTools++; }, on(_n: string, h: Handler) { inertHook = h; } } as any);
  assert.equal(inertHook, undefined);
  assert.equal(inertTools, 0);
  // a non-empty config still wins and is validated (invalid -> fail closed, env not used)
  let badHook: Handler | undefined;
  createPlugin({ env, fetchImpl }).register({ pluginConfig: { brokerUrl: "nope" }, registerTool() {}, on(_n: string, h: Handler) { badHook = h; } } as any);
  assert.equal((await badHook!({ toolName: TOOL_RECALL, params: {}, toolCallId: "t" }, HOOK_CTX)).block, true);
});

test("llm_input and tool factory carry verified plugin_id, loaded api.version and runner-normalized schemas on snapshot calls only", async () => {
  let clock = 1_700_000_000_000;
  const { calls, hook, llmInputHook, factory } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.2.3",
    now: () => clock,
  });
  const factoryTools = factory({
    agentId: HOOK_CTX.agentId,
    sessionKey: HOOK_CTX.sessionKey,
    activeModel: { provider: "google", modelId: "gemini-2.5-pro", modelRef: "google/gemini-2.5-pro" },
  });
  // Simulate runner schema transformation (e.g. Gemini stripping additionalProperties/maxLength/minLength)
  // plus foreign core/MCP tools in event.tools that MUST NOT be attested by this plugin.
  const geminiRecallSchema = {
    type: "object",
    required: ["query"],
    properties: {
      query: { type: "string", description: "What to look up in memory." },
      bank: { type: "string", enum: ["own", "facts"] },
    },
  };
  await llmInputHook(
    {
      runId: HOOK_CTX.runId,
      sessionId: "sess-1",
      provider: "google",
      model: "gemini-2.5-pro",
      tools: [
        { name: "read", description: "core read", parameters: { type: "object", properties: { path: { type: "string" } } } },
        { name: "mcp__vendor__search", description: "mcp tool", parameters: { type: "object", properties: {} } },
        { name: TOOL_RECALL, description: "Recall memory", parameters: geminiRecallSchema },
        { name: TOOL_CAPABILITY_SNAPSHOT, description: "Snapshot", parameters: TOOL_SPECS[2]!.parameters },
      ],
    },
    HOOK_CTX,
  );
  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-snap-1" }, HOOK_CTX), undefined);
  const snapTool = factoryTools.find((t: any) => t.name === TOOL_CAPABILITY_SNAPSHOT);
  await snapTool.execute("tc-snap-1", {});

  const authBody = calls[0]!.body;
  assert.equal(authBody.plugin_runtime.plugin_id, PLUGIN_ID);
  assert.equal(authBody.plugin_runtime.plugin_version, "1.2.3");
  assert.equal(authBody.plugin_runtime.provenance, "llm_input_observed");
  assert.equal(authBody.plugin_runtime.agent_id, HOOK_CTX.agentId);
  assert.equal(authBody.plugin_runtime.session_key, HOOK_CTX.sessionKey);
  assert.equal(authBody.plugin_runtime.run_id, HOOK_CTX.runId);
  assert.equal(authBody.plugin_runtime.observed_at_ms, clock);
  assert.deepEqual(
    authBody.plugin_runtime.tools.map((t: any) => t.name),
    [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
  );
  // Core and MCP entries must never be emitted by the plugin.
  assert.ok(!authBody.plugin_runtime.tools.some((t: any) => t.name === "read" || t.name.startsWith("mcp__")));
  const observedRecall = authBody.plugin_runtime.tools.find((t: any) => t.name === TOOL_RECALL);
  assert.deepEqual(observedRecall.parameters, geminiRecallSchema);
  assert.equal(observedRecall.schema_digest, computeSchemaDigest(geminiRecallSchema));
  assert.equal(observedRecall.schema_transformed, true);
  const observedSnap = authBody.plugin_runtime.tools.find((t: any) => t.name === TOOL_CAPABILITY_SNAPSHOT);
  assert.equal(observedSnap.schema_transformed, false);

  const callBody = calls[1]!.body;
  assert.equal(callBody.plugin_runtime.plugin_id, PLUGIN_ID);
  assert.equal(callBody.plugin_runtime.plugin_version, "1.2.3");
  assert.equal(callBody.plugin_runtime.provenance, "tool_factory_registered");
  assert.deepEqual(callBody.plugin_runtime.active_model, {
    provider: "google",
    model_id: "gemini-2.5-pro",
    model_ref: "google/gemini-2.5-pro",
  });
  assert.deepEqual(
    callBody.plugin_runtime.tools.map((t: any) => t.name),
    [...PANTHEON_TOOLS],
  );

  // Non-snapshot calls never carry plugin_runtime.
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-rec-1" }, HOOK_CTX), undefined);
  const recallTool = factoryTools.find((t: any) => t.name === TOOL_RECALL);
  await recallTool.execute("tc-rec-1", { query: "q" });
  assert.equal(calls[2]!.body.plugin_runtime, undefined);
  assert.equal(calls[3]!.body.plugin_runtime, undefined);
});

test("only a successful authorized core describe on this run enriches a later snapshot", async () => {
  let clock = 1700000000000;
  const h = harness({
    apiId: PLUGIN_ID, apiVersion: "1.0.0", runtimeVersion: "2026.7.1", now: () => clock,
    respond: () => ({ status: 200, body: { allowed: true, purpose: "daily_cycle", allowed_native_tools: ["tool_describe"] } }),
  });
  const parameters = { type: "object", properties: { task: { type: "string" } } };
  const details = { name: "sessions_spawn", id: "openclaw:core:sessions_spawn", source: "openclaw", sourceName: "core", parameters };
  const input = { runId: HOOK_CTX.runId, tools: [{ name: TOOL_RECALL, parameters }] };
  await h.llmInputHook(input, HOOK_CTX);
  const ctx = { ...HOOK_CTX, toolName: "tool_describe", toolCallId: "describe-1" };
  const event = { ...ctx, params: { id: details.id }, result: { details } };
  async function snapshot() {
    await h.hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, toolCallId: "snapshot", params: {} }, HOOK_CTX);
    const runtime = h.calls.at(-1)!.body.plugin_runtime;
    assert.deepEqual(runtime.tools.map((t: any) => t.name), [TOOL_RECALL]);
    return runtime.native_spawn;
  }

  await h.afterToolCallHook(event, ctx);
  assert.equal(await snapshot(), undefined);
  for (const invalid of [
    { error: "failed" }, { runId: "another" }, { toolCallId: "another" },
    { result: { content: [{ type: "text", text: JSON.stringify(details) }] } },
    ...[{ sourceName: "plugin" }, { source: "mcp" }, { name: "read" }, { id: "openclaw:core:sessions_yield" },
      { parameters: undefined }].map((change) => ({ result: { details: { ...details, ...change } } })),
  ]) {
    assert.equal(await h.hook(event, ctx), undefined);
    await h.afterToolCallHook({ ...event, ...invalid }, ctx);
    assert.equal(await snapshot(), undefined);
  }

  await h.hook(event, ctx);
  await h.afterToolCallHook(event, { ...ctx, sessionKey: "other" });
  assert.equal(await snapshot(), undefined);
  await h.afterToolCallHook(event, ctx);
  await h.llmInputHook(input, HOOK_CTX);
  const native = await snapshot();
  assert.equal(native.gateway_version, "2026.7.1");
  assert.equal(native.schema_digest, computeSchemaDigest(parameters));
  assert.deepEqual(native.parameters, parameters);
  // A different session/run pair cannot reuse the receipt.
  const alternate = { ...HOOK_CTX, sessionKey: HOOK_CTX.sessionKey + "|x", runId: "y" };
  await h.hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, toolCallId: "alternate", params: {} }, alternate);
  assert.equal(h.calls.at(-1)!.body.plugin_runtime, undefined);
  clock += PLUGIN_RUNTIME_TTL_MS + 1;
  await h.llmInputHook(input, HOOK_CTX);
  assert.equal(await snapshot(), undefined);
});

test("omitted api.version/api.id, stale llm_input observations, and different runs never fabricate metadata", async () => {
  let clock = 1_700_000_000_000;
  const { calls, hook, llmInputHook, factory } = harness({ now: () => clock });
  await llmInputHook(
    {
      runId: HOOK_CTX.runId,
      tools: TOOL_SPECS.map((s) => ({ name: s.name, description: s.description, parameters: s.parameters })),
    },
    HOOK_CTX,
  );
  // Missing api.id and api.version must NOT be defaulted from constants.
  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-no-ver" }, HOOK_CTX), undefined);
  const snapTool = factory({ agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey })
    .find((t: any) => t.name === TOOL_CAPABILITY_SNAPSHOT);
  await snapTool.execute("tc-no-ver", {});
  assert.equal(calls[0]!.body.plugin_runtime.plugin_id, undefined);
  assert.equal(calls[0]!.body.plugin_runtime.plugin_version, undefined);
  assert.equal(calls[1]!.body.plugin_runtime.plugin_id, undefined);
  assert.equal(calls[1]!.body.plugin_runtime.plugin_version, undefined);

  // Another run_id on the same session does not reuse the first run's llm_input observation.
  assert.equal(
    await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-other-run" }, { ...HOOK_CTX, runId: "run-2" }),
    undefined,
  );
  assert.equal(calls[2]!.body.plugin_runtime, undefined);

  // Stale llm_input observation past TTL is dropped.
  clock += PLUGIN_RUNTIME_TTL_MS + 1;
  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-stale" }, HOOK_CTX), undefined);
  assert.equal(calls[3]!.body.plugin_runtime, undefined);

  // canonicalJson is deterministic regardless of key insertion order.
  assert.equal(
    computeSchemaDigest({ b: 2, a: { y: true, x: [1, { d: 4, c: 3 }] } }),
    computeSchemaDigest({ a: { x: [1, { c: 3, d: 4 }], y: true }, b: 2 }),
  );
  assert.equal(canonicalJson({ b: 2, a: 1 }), '{"a":1,"b":2}');
});

test("llm_input observation survives across register() instances for same api.id+api.version but isolates version changes", async () => {
  const { calls, llmInputHook, registerAgain } = harness({ apiId: PLUGIN_ID, apiVersion: "1.0.1" });
  const sameVer = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.1" });
  const otherVer = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.2" });
  await llmInputHook(
    {
      runId: HOOK_CTX.runId,
      tools: TOOL_SPECS.map((s) => ({ name: s.name, description: s.description, parameters: s.parameters })),
    },
    HOOK_CTX,
  );
  // Second register() with matching api.id+api.version sees the observed llm_input schemas.
  assert.equal(await sameVer.hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-same" }, HOOK_CTX), undefined);
  assert.equal(calls[0]!.body.plugin_runtime?.plugin_version, "1.0.1");
  assert.equal(calls[0]!.body.plugin_runtime?.provenance, "llm_input_observed");
  // Different api.version does NOT inherit another version's llm_input observation.
  assert.equal(await otherVer.hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-diff" }, HOOK_CTX), undefined);
  assert.equal(calls[1]!.body.plugin_runtime, undefined);
});

test("research_readonly session allows capability_snapshot with observed schema and blocks proposal, memory, native read, and host tools", async () => {
  const { calls, hook, llmInputHook, factory } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.0",
    respond: (call) => {
      if (call.url.endsWith("/authorize") && call.body.tool === TOOL_CAPABILITY_SNAPSHOT) {
        return { status: 200, body: { allowed: true, persona_id: "persona-ro", purpose: "research_readonly", allowed_tools: [TOOL_CAPABILITY_SNAPSHOT] } };
      }
      if (call.url.endsWith("/authorize")) {
        return { status: 403, body: { error: "refused", reason: "tool_not_allowed_for_purpose" } };
      }
      return { status: 200, body: { status: "ok", result: { snapshot_id: "cap-ro-v1", purpose: "research_readonly" } } };
    },
  });
  const roCtx = { agentId: "persona-ro", sessionKey: "agent:persona-ro:openresponses-user:s-ro-1", runId: "run-ro-1" };
  const snapSpec = TOOL_SPECS.find((s) => s.name === TOOL_CAPABILITY_SNAPSHOT)!;
  await llmInputHook({ runId: roCtx.runId, tools: [{ name: snapSpec.name, description: snapSpec.description, parameters: snapSpec.parameters }] }, roCtx);

  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: { include_schema_ref: TOOL_CAPABILITY_SNAPSHOT }, toolCallId: "tc-ro-1" }, roCtx), undefined);
  assert.equal(calls[0]!.body.plugin_runtime.provenance, "llm_input_observed");
  assert.deepEqual(calls[0]!.body.plugin_runtime.tools.map((t: any) => t.name), [TOOL_CAPABILITY_SNAPSHOT]);

  const snapTool = factory({ agentId: roCtx.agentId, sessionKey: roCtx.sessionKey }).find((t: any) => t.name === TOOL_CAPABILITY_SNAPSHOT);
  const res = await snapTool.execute("tc-ro-1", { include_schema_ref: TOOL_CAPABILITY_SNAPSHOT });
  assert.deepEqual(res.details, { snapshot_id: "cap-ro-v1", purpose: "research_readonly" });

  // Proposal, memory recall, mental model, exec, and native `read` (both outside-workspace and workspace) are all blocked.
  for (const deniedTool of [TOOL_PROPOSAL, TOOL_RECALL, TOOL_MENTAL_MODEL]) {
    const blocked = await hook({ toolName: deniedTool, params: {}, toolCallId: `tc-deny-${deniedTool}` }, roCtx);
    assert.equal(blocked?.block, true);
  }
  const callsBeforeNative = calls.length;
  const blockedExec = await hook({ toolName: "exec", params: {}, toolCallId: "tc-deny-exec" }, roCtx);
  assert.equal(blockedExec?.block, true);
  const blockedOutsideRead = await hook(
    { toolName: "read", params: { path: "/tmp/outside-workspace-review-sentinel" }, toolCallId: "tc-deny-read-outside" },
    roCtx,
  );
  assert.equal(blockedOutsideRead?.block, true);
  const blockedWorkspaceRead = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-deny-read-ws" }, roCtx);
  assert.equal(blockedWorkspaceRead?.block, true);
  assert.equal(calls.length, callsBeforeNative);
});

test("revocation or allow_native_read=false immediately clears cached session authority including native read", async () => {
  let mode: "active" | "no_native_read" | "revoked" = "active";
  const { hook } = harness({
    respond: (call) => {
      if (call.url.endsWith("/authorize")) {
        if (mode === "revoked") {
          return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
        }
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
            allow_native_read: mode === "active",
          },
        };
      }
      return { status: 200, body: { status: "ok", result: {} } };
    },
  });
  const ctx = { agentId: "persona-alpha", sessionKey: "agent:persona-alpha:openresponses-user:s-rev-cache", runId: "run-1" };

  // Active daily_cycle warms cache and permits native read.
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-1" }, ctx), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-r1" }, ctx), undefined);

  // Narrowed allow_native_read=false blocks native read while recall still works.
  mode = "no_native_read";
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q2" }, toolCallId: "tc-2" }, ctx), undefined);
  const blockedNarrowRead = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-r2" }, ctx);
  assert.equal(blockedNarrowRead?.block, true);

  // Re-warm active then revoke: refusal clears cached authority so native read is immediately blocked too.
  mode = "active";
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q3" }, toolCallId: "tc-3" }, ctx), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-r3" }, ctx), undefined);
  mode = "revoked";
  const blockedRev = await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-4" }, ctx);
  assert.equal(blockedRev?.block, true);
  assert.match(blockedRev?.blockReason ?? "", /capability_access_revoked/);
  const blockedAfterRevRead = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-r4" }, ctx);
  assert.equal(blockedAfterRevRead?.block, true);
});

test("revocation, expiry, outage, and allow_native_read=false persist past cache TTL until trusted reauthorization", async () => {
  let clock = 1_700_000_000_000;
  let mode:
    | "active"
    | "no_native_read"
    | "revoked"
    | "expired"
    | "owner_unavailable"
    | "broker_down"
    | "not_allowed" = "active";

  const { hook } = harness({
    now: () => clock,
    respond: (call) => {
      if (call.body.agent_id === "main") {
        return { status: 403, body: { error: "refused", reason: "not_a_persona_agent" } };
      }
      if (call.url.endsWith("/authorize")) {
        if (mode === "revoked") {
          return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
        }
        if (mode === "expired") {
          return { status: 403, body: { error: "refused", reason: "capability_expired" } };
        }
        if (mode === "owner_unavailable") {
          return { status: 503, body: { error: "refused", reason: "capability_owner_unavailable" } };
        }
        if (mode === "broker_down") {
          return Promise.reject(new Error("ECONNREFUSED"));
        }
        if (mode === "not_allowed") {
          return { status: 200, body: { allowed: false } };
        }
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
            allow_native_read: mode === "active",
          },
        };
      }
      return { status: 200, body: { status: "ok", result: {} } };
    },
  });

  const ctx = { agentId: "persona-alpha", sessionKey: "agent:persona-alpha:openresponses-user:s-ttl-deny", runId: "run-ttl-1" };

  // 1. Warm daily session, revoke, verify immediate block AND block after clock advances 60001ms (> PERSONA_CACHE_TTL_MS).
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "warm" }, toolCallId: "tc-ttl-1" }, ctx), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-ttl-r1" }, ctx), undefined);

  for (const denyMode of ["revoked", "expired", "owner_unavailable", "broker_down", "not_allowed"] as const) {
    mode = "active";
    assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: `rewarm-${denyMode}` }, toolCallId: `tc-w-${denyMode}` }, ctx), undefined);
    assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-wr-${denyMode}` }, ctx), undefined);

    mode = denyMode;
    const deniedPantheon = await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: `tc-d-${denyMode}` }, ctx);
    assert.equal(deniedPantheon?.block, true, `expected pantheon block for ${denyMode}`);
    const blockedNow = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-dn-${denyMode}` }, ctx);
    assert.equal(blockedNow?.block, true, `expected immediate native read block for ${denyMode}`);

    // Advance injected clock past PERSONA_CACHE_TTL_MS (60001ms) and much further: denial MUST persist.
    clock += PERSONA_CACHE_TTL_MS + 1;
    const blockedAfterTtl = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-dt-${denyMode}` }, ctx);
    assert.equal(blockedAfterTtl?.block, true, `expected post-TTL native read block for ${denyMode}`);
    const blockedExecAfterTtl = await hook({ toolName: "exec", params: {}, toolCallId: `tc-de-${denyMode}` }, ctx);
    assert.equal(blockedExecAfterTtl?.block, true, `expected post-TTL exec block for ${denyMode}`);
    clock += PERSONA_CACHE_TTL_MS * 10;
    const blockedLongAfterTtl = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-dl-${denyMode}` }, ctx);
    assert.equal(blockedLongAfterTtl?.block, true, `expected long post-TTL native read block for ${denyMode}`);
  }

  // 2. Trusted reauthorization with allow_native_read=false clears deniedReason but keeps read blocked past TTL.
  mode = "no_native_read";
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "reauth-narrow" }, toolCallId: "tc-reauth-narrow" }, ctx), undefined);
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-nr-1" }, ctx))?.block, true);
  clock += PERSONA_CACHE_TTL_MS + 1;
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-nr-2" }, ctx))?.block, true);

  // 3. Trusted reauthorization with allow_native_read=true restores native read (while exec stays blocked).
  mode = "active";
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "reauth-active" }, toolCallId: "tc-reauth-active" }, ctx), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-ra-1" }, ctx), undefined);
  assert.equal((await hook({ toolName: "exec", params: {}, toolCallId: "tc-ra-exec" }, ctx))?.block, true);

  // 4. Cold session receiving revocation on its very first call blocks native read immediately AND after TTL,
  //    while a non-persona agent receiving not_a_persona_agent is NOT poisoned.
  const coldCtx = { agentId: "persona-alpha", sessionKey: "agent:persona-alpha:openresponses-user:s-cold-rev", runId: "run-cold-1" };
  mode = "revoked";
  assert.equal((await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-cold-1" }, coldCtx))?.block, true);
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-cold-r1" }, coldCtx))?.block, true);
  clock += PERSONA_CACHE_TTL_MS + 1;
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-cold-r2" }, coldCtx))?.block, true);

  const mainCtx = { agentId: "main", sessionKey: "agent:main:user:1", runId: "run-main-1" };
  assert.equal((await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-main-1" }, mainCtx))?.block, true);
  assert.equal(await hook({ toolName: "read", params: { path: "README.md" }, toolCallId: "tc-main-r1" }, mainCtx), undefined);
  assert.equal(await hook({ toolName: "exec", params: {}, toolCallId: "tc-main-e1" }, mainCtx), undefined);
});

test("call-time revocation, expiry, and outage propagate to session denial past TTL while single-tool refusals stay scoped", async () => {
  let clock = 1_700_000_000_000;
  let callMode:
    | "ok"
    | "revoked"
    | "expired"
    | "owner_unavailable"
    | "broker_down"
    | "single_tool_owner"
    | "single_tool_schema"
    | "single_tool_server"
    | "single_tool_hook"
    | "single_tool_limit"
    | "single_tool_memory" = "ok";

  const { hook, factory, registerAgain } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.1",
    now: () => clock,
    respond: (call) => {
      if (call.body.agent_id === "main") {
        return { status: 403, body: { error: "refused", reason: "not_a_persona_agent" } };
      }
      if (call.url.endsWith("/authorize")) {
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
            allow_native_read: true,
          },
        };
      }
      if (callMode === "revoked") {
        return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
      }
      if (callMode === "expired") {
        return { status: 403, body: { error: "refused", reason: "capability_expired" } };
      }
      if (callMode === "owner_unavailable") {
        return { status: 503, body: { error: "refused", reason: "capability_owner_unavailable" } };
      }
      if (callMode === "broker_down") {
        return Promise.reject(new Error("ECONNREFUSED"));
      }
      if (callMode === "single_tool_owner") {
        return { status: 403, body: { error: "refused", reason: "tool_not_authorized_by_owner" } };
      }
      if (callMode === "single_tool_schema") {
        return { status: 403, body: { error: "refused", reason: "schema_digest_mismatch" } };
      }
      if (callMode === "single_tool_server") {
        return { status: 403, body: { error: "refused", reason: "server_identity_mismatch" } };
      }
      if (callMode === "single_tool_hook") {
        return { status: 403, body: { error: "refused", reason: "call_not_authorized_by_hook" } };
      }
      if (callMode === "single_tool_limit") {
        return { status: 429, body: { error: "refused", reason: "run_call_limit_exceeded" } };
      }
      if (callMode === "single_tool_memory") {
        return { status: 503, body: { error: "unavailable", reason: "memory_unreachable" } };
      }
      return { status: 200, body: { status: "ok", result: { ok: true } } };
    },
  });

  const ctx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-call-deny",
    runId: "run-call-1",
  };
  const recallTool = factory({ agentId: ctx.agentId, sessionKey: ctx.sessionKey }).find(
    (t: any) => t.name === TOOL_RECALL,
  );

  // 1. Chronological: authorize succeeds (allow_native_read=true) -> execute /call fails with
  //    session-wide revocation/expiry/owner-or-broker outage -> native read denied immediately
  //    and beyond 60001ms -> genuine trusted reauthorization restores permitted native read.
  const sessionWideCases = [
    { mode: "revoked" as const, pattern: /capability_access_revoked/ },
    { mode: "expired" as const, pattern: /capability_expired/ },
    { mode: "owner_unavailable" as const, pattern: /capability_owner_unavailable/ },
    { mode: "broker_down" as const, pattern: /ECONNREFUSED/ },
  ];
  for (const tc of sessionWideCases) {
    callMode = "ok";
    assert.equal(
      await hook({ toolName: TOOL_RECALL, params: { query: `warm-${tc.mode}` }, toolCallId: `tc-a-${tc.mode}` }, ctx),
      undefined,
    );
    assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-r0-${tc.mode}` }, ctx), undefined);

    callMode = tc.mode;
    await assert.rejects(recallTool.execute(`tc-a-${tc.mode}`, { query: `warm-${tc.mode}` }), tc.pattern);

    const immediate = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-ri-${tc.mode}` }, ctx);
    assert.equal(immediate?.block, true, `expected immediate native read block after call ${tc.mode}`);
    clock += PERSONA_CACHE_TTL_MS + 1;
    const afterTtl = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-rt-${tc.mode}` }, ctx);
    assert.equal(afterTtl?.block, true, `expected post-60001ms native read block after call ${tc.mode}`);
    const execAfterTtl = await hook({ toolName: "exec", params: {}, toolCallId: `tc-et-${tc.mode}` }, ctx);
    assert.equal(execAfterTtl?.block, true, `expected post-60001ms exec block after call ${tc.mode}`);
    clock += PERSONA_CACHE_TTL_MS * 10;
    const longAfterTtl = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-rl-${tc.mode}` }, ctx);
    assert.equal(longAfterTtl?.block, true, `expected long post-TTL native read block after call ${tc.mode}`);

    // Genuine trusted reauthorization restores permitted native read (while exec stays blocked).
    callMode = "ok";
    assert.equal(
      await hook({ toolName: TOOL_RECALL, params: { query: `reauth-${tc.mode}` }, toolCallId: `tc-ra-${tc.mode}` }, ctx),
      undefined,
    );
    assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-rr-${tc.mode}` }, ctx), undefined);
    assert.equal((await hook({ toolName: "exec", params: {}, toolCallId: `tc-re-${tc.mode}` }, ctx))?.block, true);
  }

  // 2. Single-tool refusals at /call time stay scoped and do NOT revoke permitted native read.
  const singleToolCases = [
    { mode: "single_tool_owner" as const, pattern: /tool_not_authorized_by_owner/ },
    { mode: "single_tool_schema" as const, pattern: /schema_digest_mismatch/ },
    { mode: "single_tool_server" as const, pattern: /server_identity_mismatch/ },
    { mode: "single_tool_hook" as const, pattern: /call_not_authorized_by_hook/ },
    { mode: "single_tool_limit" as const, pattern: /run_call_limit_exceeded/ },
    { mode: "single_tool_memory" as const, pattern: /memory_unreachable/ },
  ];
  for (const tc of singleToolCases) {
    callMode = "ok";
    assert.equal(
      await hook({ toolName: TOOL_RECALL, params: { query: `scoped-${tc.mode}` }, toolCallId: `tc-s-${tc.mode}` }, ctx),
      undefined,
    );
    callMode = tc.mode;
    await assert.rejects(recallTool.execute(`tc-s-${tc.mode}`, { query: `scoped-${tc.mode}` }), tc.pattern);
    assert.equal(
      await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-sr-${tc.mode}` }, ctx),
      undefined,
      `single-tool refusal ${tc.mode} must keep native read allowed`,
    );
    assert.equal((await hook({ toolName: "exec", params: {}, toolCallId: `tc-se-${tc.mode}` }, ctx))?.block, true);
  }

  // 3. Host registration/instance behavior: a second register() with the same api.id+api.version
  //    propagates call-time revocation to the active hook, while a different api.version stays isolated.
  const sameVer = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.1" });
  const otherVer = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.2" });
  const splitCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-call-split",
    runId: "run-split-1",
  };
  callMode = "ok";
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "split-warm" }, toolCallId: "tc-sp-1" }, splitCtx), undefined);
  assert.equal(await otherVer.hook({ toolName: TOOL_RECALL, params: { query: "other-warm" }, toolCallId: "tc-sp-o1" }, splitCtx), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-sp-r0" }, splitCtx), undefined);

  callMode = "revoked";
  const secondRecall = sameVer.factory({ agentId: splitCtx.agentId, sessionKey: splitCtx.sessionKey }).find(
    (t: any) => t.name === TOOL_RECALL,
  );
  await assert.rejects(secondRecall.execute("tc-sp-1", { query: "split-warm" }), /capability_access_revoked/);
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-sp-r1" }, splitCtx))?.block, true);
  clock += PERSONA_CACHE_TTL_MS + 1;
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-sp-r2" }, splitCtx))?.block, true);
  // Different api.version registration remains isolated.
  assert.equal(await otherVer.hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-sp-or1" }, splitCtx), undefined);

  // 4. Non-persona agent calling execute() and receiving not_a_persona_agent is not poisoned.
  const mainCtx = { agentId: "main", sessionKey: "agent:main:user:call-1", runId: "run-main-call" };
  const mainRecall = factory({ agentId: mainCtx.agentId, sessionKey: mainCtx.sessionKey }).find(
    (t: any) => t.name === TOOL_RECALL,
  );
  await assert.rejects(mainRecall.execute("tc-main-call", { query: "q" }), /not_a_persona_agent/);
  assert.equal(await hook({ toolName: "read", params: { path: "README.md" }, toolCallId: "tc-main-cr" }, mainCtx), undefined);
  assert.equal(await hook({ toolName: "exec", params: {}, toolCallId: "tc-main-ce" }, mainCtx), undefined);
});

test("a suffixed single-tool reason refuses only that tool; reasons outside the list still deny the session", async () => {
  let callReason: string | null = null;
  const { hook, factory } = harness({
    respond: (call) => {
      if (call.url.endsWith("/authorize")) {
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [TOOL_ACTION_EVIDENCE_SEGMENT, TOOL_PROPOSAL],
            allowed_native_tools: ["tool_call"],
          },
        };
      }
      if (callReason === "broker_unreachable_or_timed_out") return Promise.reject(new Error(callReason));
      return { status: 503, body: { error: "refused", reason: callReason } };
    },
  });

  for (const [reason, sessionDenied] of [
    ["action_evidence_unavailable:ImportError", false],
    ["capability_access_revoked", true],
    ["capability_access_revoked:detail", true],
    ["broker_unreachable_or_timed_out", true],
  ] as const) {
    const ctx = { ...HOOK_CTX, sessionKey: `agent:persona-alpha:openresponses-user:${reason}` };
    const propose = (toolCallId: string) =>
      hook({ toolName: "tool_call", params: { name: TOOL_PROPOSAL, arguments: {} }, toolCallId }, ctx);
    assert.equal(await hook({ toolName: TOOL_ACTION_EVIDENCE_SEGMENT, params: {}, toolCallId: "tc-read" }, ctx), undefined);
    assert.equal(await propose("tc-propose-before"), undefined);

    callReason = reason;
    const evidence = factory({ agentId: ctx.agentId, sessionKey: ctx.sessionKey }).find(
      (t: any) => t.name === TOOL_ACTION_EVIDENCE_SEGMENT,
    );
    await assert.rejects(evidence.execute("tc-read", {}), new RegExp(reason));

    // /authorize still answers "allowed", so only a remembered session denial can block here.
    const later = await propose("tc-propose-after");
    if (sessionDenied) {
      assert.equal(later?.block, true, `${reason} must deny the session`);
      assert.match(later.blockReason, new RegExp(reason));
    } else {
      assert.equal(later, undefined, `${reason} must refuse only the read tool`);
    }
  }
});

test("direct native read verifies current broker/owner authority without an intervening brokered refusal, including after 60001ms", async () => {
  type AuthMode =
    | "active"
    | "revoked"
    | "expired"
    | "read_removed_403"
    | "read_removed_200_flag"
    | "read_pin_conflict"
    | "owner_unavailable"
    | "broker_down"
    | "not_allowed";

  let clock = 1_700_000_000_000;
  let mode: AuthMode = "active";
  const { calls, hook, llmInputHook } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.1",
    now: () => clock,
    respond: (call) => {
      if (call.body.agent_id === "main") {
        return { status: 403, body: { error: "refused", reason: "not_a_persona_agent" } };
      }
      if (call.url.endsWith("/authorize")) {
        if (mode === "revoked") {
          return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
        }
        if (mode === "expired") {
          return { status: 403, body: { error: "refused", reason: "capability_expired" } };
        }
        if (mode === "owner_unavailable") {
          return { status: 503, body: { error: "refused", reason: "capability_owner_unavailable" } };
        }
        if (mode === "broker_down") {
          return Promise.reject(new Error("ECONNREFUSED"));
        }
        if (mode === "not_allowed") {
          return { status: 200, body: { allowed: false } };
        }
        if (mode === "read_removed_403") {
          if (call.body.tool === "read") {
            return { status: 403, body: { error: "refused", reason: "tool_not_authorized_by_owner" } };
          }
          return {
            status: 200,
            body: {
              allowed: true,
              persona_id: "persona-alpha",
              purpose: "daily_cycle",
              allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
              allow_native_read: false,
            },
          };
        }
        if (mode === "read_pin_conflict") {
          if (call.body.tool === "read") {
            return { status: 403, body: { error: "refused", reason: "schema_digest_mismatch" } };
          }
          return {
            status: 200,
            body: {
              allowed: true,
              persona_id: "persona-alpha",
              purpose: "daily_cycle",
              allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
              allow_native_read: false,
            },
          };
        }
        if (mode === "read_removed_200_flag") {
          return {
            status: 200,
            body: {
              allowed: true,
              persona_id: "persona-alpha",
              purpose: "daily_cycle",
              allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
              allow_native_read: false,
            },
          };
        }
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
            allow_native_read: true,
          },
        };
      }
      return { status: 200, body: { status: "ok", result: {} } };
    },
  });

  // 1. Chronological grant -> direct transition to revoke / expiry / read removal / pin conflict /
  //    owner outage / broker outage / not_allowed -> direct native read with ZERO intervening
  //    brokered calls, both immediately and when first invoked after +60001ms.
  const cases: Array<{ mode: AuthMode; expectRecallStillAllowed?: boolean; reasonMatch: RegExp }> = [
    { mode: "revoked", reasonMatch: /capability_access_revoked/ },
    { mode: "expired", reasonMatch: /capability_expired/ },
    { mode: "read_removed_403", expectRecallStillAllowed: true, reasonMatch: /tool_not_authorized_by_owner/ },
    { mode: "read_removed_200_flag", expectRecallStillAllowed: true, reasonMatch: /outside the persona tool profile/ },
    { mode: "read_pin_conflict", expectRecallStillAllowed: true, reasonMatch: /schema_digest_mismatch/ },
    { mode: "owner_unavailable", reasonMatch: /capability_owner_unavailable/ },
    { mode: "broker_down", reasonMatch: /broker_unreachable_or_timed_out/ },
    { mode: "not_allowed", reasonMatch: /broker did not allow/ },
  ];

  for (const tc of cases) {
    // 1a. Immediate direct native read after authority change (no intervening brokered call).
    const ctxImmediate = {
      agentId: "persona-alpha",
      sessionKey: `agent:persona-alpha:openresponses-user:s-direct-imm-${tc.mode}`,
      runId: `run-imm-${tc.mode}`,
    };
    mode = "active";
    assert.equal(
      await hook({ toolName: TOOL_RECALL, params: { query: "warm" }, toolCallId: `tc-w-${tc.mode}` }, ctxImmediate),
      undefined,
    );
    const beforeActiveRead = calls.length;
    assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-ra-${tc.mode}` }, ctxImmediate), undefined);
    assert.equal(calls.length, beforeActiveRead + 1);
    assert.equal(calls[calls.length - 1]!.body.tool, "read");

    // Flip owner/broker authority WITHOUT calling any Pantheon tool first.
    mode = tc.mode;
    const beforeDeniedRead = calls.length;
    const immBlocked = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-ri-${tc.mode}` }, ctxImmediate);
    assert.equal(immBlocked?.block, true, `immediate direct read must block for ${tc.mode}`);
    assert.match(immBlocked?.blockReason ?? "", tc.reasonMatch);
    assert.equal(calls.length, beforeDeniedRead + 1, `direct read must consult broker/owner for ${tc.mode}`);
    assert.equal(calls[calls.length - 1]!.body.tool, "read");

    // Must remain blocked after PERSONA_CACHE_TTL_MS + 1 (60001ms) and much later.
    clock += PERSONA_CACHE_TTL_MS + 1;
    const afterTtlBlocked = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-rt-${tc.mode}` }, ctxImmediate);
    assert.equal(afterTtlBlocked?.block, true, `post-60001ms direct read must stay blocked for ${tc.mode}`);
    clock += PERSONA_CACHE_TTL_MS * 10;
    const longAfterTtlBlocked = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-rl-${tc.mode}` }, ctxImmediate);
    assert.equal(longAfterTtlBlocked?.block, true, `long post-TTL direct read must stay blocked for ${tc.mode}`);

    if (tc.expectRecallStillAllowed) {
      assert.equal(
        await hook({ toolName: TOOL_RECALL, params: { query: "still-ok" }, toolCallId: `tc-rec-${tc.mode}` }, ctxImmediate),
        undefined,
        `single-tool read denial (${tc.mode}) must keep still-authorized recall working`,
      );
      assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-r-still-${tc.mode}` }, ctxImmediate))?.block, true);
    }

    // 1b. Delayed first direct native read AFTER +60001ms (no intervening brokered call at all).
    const ctxDelayed = {
      agentId: "persona-alpha",
      sessionKey: `agent:persona-alpha:openresponses-user:s-direct-del-${tc.mode}`,
      runId: `run-del-${tc.mode}`,
    };
    mode = "active";
    assert.equal(
      await hook({ toolName: TOOL_RECALL, params: { query: "warm-del" }, toolCallId: `tc-wd-${tc.mode}` }, ctxDelayed),
      undefined,
    );
    mode = tc.mode;
    clock += PERSONA_CACHE_TTL_MS + 1;
    const beforeDelayedRead = calls.length;
    const delayedBlocked = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-rd-${tc.mode}` }, ctxDelayed);
    assert.equal(delayedBlocked?.block, true, `first direct read after 60001ms must block for ${tc.mode}`);
    assert.match(delayedBlocked?.blockReason ?? "", tc.reasonMatch);
    assert.equal(calls.length, beforeDelayedRead + 1);
    assert.equal(calls[calls.length - 1]!.body.tool, "read");
  }

  // 2. Active ordinary Persona session: direct native read remains allowed immediately and after +60001ms,
  //    re-checking broker authority each time; missing host runId fails closed.
  const activeCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-direct-active",
    runId: "run-direct-active",
  };
  mode = "active";
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "warm-active" }, toolCallId: "tc-act-w" }, activeCtx), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-act-r1" }, activeCtx), undefined);
  clock += PERSONA_CACHE_TTL_MS + 1;
  const beforePostTtlActiveRead = calls.length;
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-act-r2" }, activeCtx), undefined);
  assert.equal(calls.length, beforePostTtlActiveRead + 1);
  assert.equal(calls[calls.length - 1]!.body.tool, "read");
  const missingRunIdRead = await hook(
    { toolName: "read", params: { path: "SOUL.md" } },
    { agentId: activeCtx.agentId, sessionKey: activeCtx.sessionKey },
  );
  assert.equal(missingRunIdRead?.block, true);
  assert.match(missingRunIdRead?.blockReason ?? "", /missing_host_identity:run_id/);

  // 3. Cold llm_input-observed Persona session calling native read as its VERY FIRST tool call
  //    enforces live broker authority and blocks immediately & after +60001ms when revoked.
  const coldObsCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-cold-obs-read",
    runId: "run-cold-obs-1",
  };
  await llmInputHook(
    {
      runId: coldObsCtx.runId,
      tools: [{ name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0]!.parameters }],
    },
    coldObsCtx,
  );
  mode = "revoked";
  const coldReadBlocked = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-cold-obs-r1" }, coldObsCtx);
  assert.equal(coldReadBlocked?.block, true);
  assert.match(coldReadBlocked?.blockReason ?? "", /capability_access_revoked/);
  clock += PERSONA_CACHE_TTL_MS + 1;
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-cold-obs-r2" }, coldObsCtx))?.block, true);

  // 4. Non-persona agent remains completely untouched with 0 broker calls.
  const mainCtx = { agentId: "main", sessionKey: "agent:main:user:direct-1", runId: "run-main-direct" };
  const callsBeforeMain = calls.length;
  assert.equal(await hook({ toolName: "read", params: { path: "README.md" }, toolCallId: "tc-main-dr" }, mainCtx), undefined);
  assert.equal(await hook({ toolName: "exec", params: {}, toolCallId: "tc-main-de" }, mainCtx), undefined);
  assert.equal(calls.length, callsBeforeMain);
});

test("cold llm_input-observed Persona session enforces native read identity and live authority after PLUGIN_RUNTIME_TTL_MS without prior Pantheon authorization", async () => {
  type ColdMode =
    | "active"
    | "revoked"
    | "expired"
    | "research_readonly"
    | "owner_unavailable"
    | "broker_down";

  let clock = 1_700_000_000_000;
  let mode: ColdMode = "revoked";
  const { calls, hook, llmInputHook, registerAgain } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.1",
    now: () => clock,
    respond: (call) => {
      if (call.body.agent_id === "main") {
        return { status: 403, body: { error: "refused", reason: "not_a_persona_agent" } };
      }
      if (call.url.endsWith("/authorize")) {
        if (mode === "revoked") {
          return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
        }
        if (mode === "expired") {
          return { status: 403, body: { error: "refused", reason: "capability_expired" } };
        }
        if (mode === "research_readonly") {
          if (call.body.tool === TOOL_CAPABILITY_SNAPSHOT) {
            return {
              status: 200,
              body: {
                allowed: true,
                persona_id: "persona-ro",
                purpose: "research_readonly",
                allowed_tools: [TOOL_CAPABILITY_SNAPSHOT],
                allow_native_read: false,
              },
            };
          }
          return { status: 403, body: { error: "refused", reason: "tool_not_allowed_for_purpose" } };
        }
        if (mode === "owner_unavailable") {
          return { status: 503, body: { error: "refused", reason: "capability_owner_unavailable" } };
        }
        if (mode === "broker_down") {
          return Promise.reject(new Error("ECONNREFUSED"));
        }
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT],
            allow_native_read: true,
          },
        };
      }
      return { status: 200, body: { status: "ok", result: {} } };
    },
  });

  const recallEntry = { name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0]!.parameters };
  const snapEntry = { name: TOOL_CAPABILITY_SNAPSHOT, description: "Snapshot", parameters: TOOL_SPECS[2]!.parameters };

  // 1. Cold Persona session: emit llm_input, NO prior Pantheon authorization -> invoke native read
  //    without runId (fresh & after PLUGIN_RUNTIME_TTL_MS + 1) AND without sessionKey/agentId.
  //    Must fail closed with missing_host_identity and 0 broker calls.
  const missingIdCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-cold-missing-id",
    runId: "run-cold-missing-1",
  };
  await llmInputHook({ runId: missingIdCtx.runId, tools: [recallEntry] }, missingIdCtx);
  mode = "revoked";
  const beforeMissing = calls.length;
  const noRunFresh = await hook(
    { toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-no-run-1" },
    { agentId: missingIdCtx.agentId, sessionKey: missingIdCtx.sessionKey },
  );
  assert.equal(noRunFresh?.block, true);
  assert.match(noRunFresh?.blockReason ?? "", /missing_host_identity:run_id/);

  clock += PLUGIN_RUNTIME_TTL_MS + 1;
  const noRunStale = await hook(
    { toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-no-run-2" },
    { agentId: missingIdCtx.agentId, sessionKey: missingIdCtx.sessionKey },
  );
  assert.equal(noRunStale?.block, true);
  assert.match(noRunStale?.blockReason ?? "", /missing_host_identity:run_id/);

  const noSession = await hook(
    { toolName: "read", params: { path: "SOUL.md" }, runId: "r-x" },
    { agentId: missingIdCtx.agentId },
  );
  assert.equal(noSession?.block, true);
  assert.match(noSession?.blockReason ?? "", /missing_host_identity:session_key/);

  const noAgent = await hook(
    { toolName: "read", params: { path: "SOUL.md" }, runId: "r-x" },
    { sessionKey: missingIdCtx.sessionKey },
  );
  assert.equal(noAgent?.block, true);
  assert.match(noAgent?.blockReason ?? "", /missing_host_identity:agent_id/);
  assert.equal(calls.length, beforeMissing, "missing host identity must fail closed before calling broker");

  // 2. Cold Persona session observed by llm_input WITHOUT a runId still classifies the session:
  //    missing runId fails closed; complete identity enforces live broker revocation.
  const llmNoRunCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-cold-llm-norun",
  };
  await llmInputHook({ tools: [recallEntry] }, llmNoRunCtx);
  assert.match(
    (await hook({ toolName: "read", params: { path: "SOUL.md" } }, llmNoRunCtx))?.blockReason ?? "",
    /missing_host_identity:run_id/,
  );
  const beforeLlmNoRunAuth = calls.length;
  const llmNoRunRevoked = await hook(
    { toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-lnr-1" },
    { ...llmNoRunCtx, runId: "run-lnr-1" },
  );
  assert.equal(llmNoRunRevoked?.block, true);
  assert.match(llmNoRunRevoked?.blockReason ?? "", /capability_access_revoked/);
  assert.equal(calls.length, beforeLlmNoRunAuth + 1);

  // 3. Stale observation (+PLUGIN_RUNTIME_TTL_MS + 1 = +300001ms) with complete identity and NO
  //    prior Pantheon authorization enforces current broker/owner authority across revoked,
  //    expired, research_readonly, owner_unavailable, and broker_down, and persists denials.
  const deniedModes: Array<{ mode: ColdMode; reasonMatch: RegExp; isResearchReadonly?: boolean }> = [
    { mode: "revoked", reasonMatch: /capability_access_revoked/ },
    { mode: "expired", reasonMatch: /capability_expired/ },
    { mode: "research_readonly", reasonMatch: /tool_not_allowed_for_purpose/, isResearchReadonly: true },
    { mode: "owner_unavailable", reasonMatch: /capability_owner_unavailable/ },
    { mode: "broker_down", reasonMatch: /broker_unreachable_or_timed_out/ },
  ];

  for (const tc of deniedModes) {
    const agentId = tc.isResearchReadonly ? "persona-ro" : "persona-alpha";
    const ctx = {
      agentId,
      sessionKey: `agent:${agentId}:openresponses-user:s-cold-stale-${tc.mode}`,
      runId: `run-stale-${tc.mode}`,
    };
    await llmInputHook({ runId: ctx.runId, tools: [tc.isResearchReadonly ? snapEntry : recallEntry] }, ctx);
    mode = tc.mode;
    clock += PLUGIN_RUNTIME_TTL_MS + 1;

    const beforeCall = calls.length;
    const blocked = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-cs-${tc.mode}` }, ctx);
    assert.equal(blocked?.block, true, `stale cold native read must block for ${tc.mode}`);
    assert.match(blocked?.blockReason ?? "", tc.reasonMatch);
    assert.equal(calls.length, beforeCall + 1, `stale cold native read must consult broker for ${tc.mode}`);
    assert.equal(calls[calls.length - 1]!.body.tool, "read");

    // Denial persists past both PERSONA_CACHE_TTL_MS and PLUGIN_RUNTIME_TTL_MS with 0 extra broker calls.
    clock += PLUGIN_RUNTIME_TTL_MS + 1;
    const beforeRepeat = calls.length;
    const blockedRepeat = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: `tc-csr-${tc.mode}` }, ctx);
    assert.equal(blockedRepeat?.block, true);
    assert.equal(calls.length, beforeRepeat);

    if (tc.isResearchReadonly) {
      // Active research_readonly still permits its authorized capability_snapshot call.
      assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-cs-ro-snap" }, ctx), undefined);
      assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-cs-ro-r2" }, ctx))?.block, true);
    }
  }

  // 4. Active control after +300001ms: cold Persona session first native read consults broker and
  //    is allowed, while stale llm_input schema observation is STILL dropped on snapshot calls.
  const activeColdCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-cold-stale-active",
    runId: "run-stale-active",
  };
  await llmInputHook({ runId: activeColdCtx.runId, tools: [recallEntry, snapEntry] }, activeColdCtx);
  mode = "active";
  clock += PLUGIN_RUNTIME_TTL_MS + 1;
  const beforeActiveCold = calls.length;
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-csa-r1" }, activeColdCtx), undefined);
  assert.equal(calls.length, beforeActiveCold + 1);
  assert.equal(calls[calls.length - 1]!.body.tool, "read");
  // Stale schema observation must still NOT be attached to snapshot /authorize.
  assert.equal(await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "tc-csa-s1" }, activeColdCtx), undefined);
  assert.equal(calls[calls.length - 1]!.body.plugin_runtime, undefined);

  // 5. Split register() with matching api.id+api.version shares cold Persona classification;
  //    different api.version remains isolated.
  const sameVer = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.1" });
  const otherVer = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.2" });
  const splitColdCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:s-cold-split",
    runId: "run-cold-split",
  };
  await llmInputHook({ runId: splitColdCtx.runId, tools: [recallEntry] }, splitColdCtx);
  mode = "revoked";
  clock += PLUGIN_RUNTIME_TTL_MS + 1;
  assert.equal(
    (await sameVer.hook({ toolName: "read", params: { path: "SOUL.md" } }, { agentId: splitColdCtx.agentId, sessionKey: splitColdCtx.sessionKey }))?.block,
    true,
  );
  const splitBlocked = await sameVer.hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-csp-1" }, splitColdCtx);
  assert.equal(splitBlocked?.block, true);
  assert.match(splitBlocked?.blockReason ?? "", /capability_access_revoked/);
  assert.equal(await otherVer.hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-csp-other" }, splitColdCtx), undefined);

  // 6. Non-persona agent (main) remains completely untouched even after llm_input with core tools,
  //    missing runId/sessionKey, and +300001ms clock advance (0 broker calls).
  const mainCtx = { agentId: "main", sessionKey: "agent:main:user:cold-obs-1", runId: "run-main-cold" };
  await llmInputHook(
    {
      runId: mainCtx.runId,
      tools: [
        { name: "read", description: "core read", parameters: { type: "object", properties: { path: { type: "string" } } } },
        { name: "exec", description: "core exec", parameters: { type: "object", properties: {} } },
      ],
    },
    mainCtx,
  );
  clock += PLUGIN_RUNTIME_TTL_MS + 1;
  const callsBeforeMain = calls.length;
  assert.equal(await hook({ toolName: "read", params: { path: "README.md" } }, { agentId: mainCtx.agentId, sessionKey: mainCtx.sessionKey }), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "README.md" } }, { agentId: mainCtx.agentId }), undefined);
  assert.equal(await hook({ toolName: "read", params: { path: "README.md" }, toolCallId: "tc-main-c1" }, mainCtx), undefined);
  assert.equal(await hook({ toolName: "exec", params: {}, toolCallId: "tc-main-c2" }, mainCtx), undefined);
  assert.equal(calls.length, callsBeforeMain);
});

test("P0-C cold and warm concurrent daily_cycle vs panel_interpretation isolate native Tool Search and sessions_spawn", async () => {
  const { calls, hook, llmInputHook } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.2",
    respond: (call) => {
      const sk = String(call.body.session_key ?? "");
      const tool = String(call.body.tool ?? "");
      if (call.body.agent_id === "main") {
        return { status: 403, body: { error: "refused", reason: "not_a_persona_agent" } };
      }
      if (sk.includes("panel-")) {
        if (tool === TOOL_RECALL) {
          return {
            status: 200,
            body: {
              allowed: true,
              persona_id: "persona-alpha",
              purpose: "panel_interpretation",
              allowed_tools: [TOOL_RECALL],
              allowed_native_tools: [],
              allow_native_read: true,
            },
          };
        }
        return { status: 403, body: { error: "refused", reason: "tool_not_allowed_for_purpose" } };
      }
      if (sk.includes("child-")) {
        if (tool === TOOL_CAPABILITY_SNAPSHOT || tool === "tool_search" || tool === "tool_describe" || tool === "tool_call") {
          return {
            status: 200,
            body: {
              allowed: true,
              persona_id: "persona-child-alpha",
              purpose: "research_child",
              allowed_tools: [TOOL_CAPABILITY_SNAPSHOT],
              allowed_native_tools: ["tool_search", "tool_describe", "tool_call"],
              allow_native_read: false,
            },
          };
        }
        return { status: 403, body: { error: "refused", reason: "tool_not_allowed_for_purpose" } };
      }
      // daily_cycle on persona-alpha
      if (tool === "sessions_spawn" && (call.body.params as Record<string, unknown>)?.["agent_id"] !== "persona-child-alpha") {
        return { status: 403, body: { error: "refused", reason: "spawn_target_not_approved_research_child" } };
      }
      return {
        status: 200,
        body: {
          allowed: true,
          persona_id: "persona-alpha",
          purpose: "daily_cycle",
          allowed_tools: [TOOL_RECALL, TOOL_MENTAL_MODEL, TOOL_CAPABILITY_SNAPSHOT, TOOL_PROPOSAL],
          allowed_native_tools: ["tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield"],
          allow_native_read: true,
        },
      };
    },
  });

  const recallSpec = { name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0]!.parameters };

  // 1. Warm daily_cycle session on persona-alpha allows native Tool Search + approved sessions_spawn.
  const dailyCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:daily-1",
    runId: "run-daily-1",
  };
  await llmInputHook({ runId: dailyCtx.runId, tools: [recallSpec] }, dailyCtx);
  assert.equal(await hook({ toolName: "tool_search", params: { query: "baseline" }, toolCallId: "tc-d-ts" }, dailyCtx), undefined);
  assert.equal(
    await hook({ toolName: "sessions_spawn", params: { agent_id: "persona-child-alpha" }, toolCallId: "tc-d-sp" }, dailyCtx),
    undefined,
  );
  // Unapproved spawn target is blocked without poisoning the rest of daily_cycle.
  const badSpawn = await hook(
    { toolName: "sessions_spawn", params: { agent_id: "persona-other" }, toolCallId: "tc-d-sp-bad" },
    dailyCtx,
  );
  assert.equal(badSpawn?.block, true);
  assert.match(badSpawn?.blockReason ?? "", /spawn_target_not_approved_research_child/);
  assert.equal(await hook({ toolName: "tool_describe", params: { name: "persona_capability_snapshot" }, toolCallId: "tc-d-td" }, dailyCtx), undefined);

  // 2. Concurrent COLD panel_interpretation session on the SAME agent (persona-alpha) blocks tool_search, sessions_spawn, proposal!
  const coldPanelCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:panel-cold-1",
    runId: "run-panel-cold-1",
  };
  await llmInputHook({ runId: coldPanelCtx.runId, tools: [recallSpec] }, coldPanelCtx);
  for (const blockedTool of ["tool_search", "sessions_spawn", "sessions_yield", TOOL_PROPOSAL]) {
    const res = await hook({ toolName: blockedTool, params: {}, toolCallId: `tc-pc-${blockedTool}` }, coldPanelCtx);
    assert.equal(res?.block, true, `cold panel must block ${blockedTool}`);
  }
  // Recall still works on panel_interpretation!
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "committee" }, toolCallId: "tc-pc-rec" }, coldPanelCtx), undefined);
  // Warm panel_interpretation STILL blocks tool_search & sessions_spawn!
  for (const blockedTool of ["tool_search", "sessions_spawn", TOOL_PROPOSAL]) {
    const res = await hook({ toolName: blockedTool, params: {}, toolCallId: `tc-pw-${blockedTool}` }, coldPanelCtx);
    assert.equal(res?.block, true, `warm panel must block ${blockedTool}`);
  }

  // 3. Read-only research child allows tool_search/tool_call and blocks nested sessions_spawn and read.
  const childCtx = {
    agentId: "persona-child-alpha",
    sessionKey: "agent:persona-child-alpha:openresponses-user:child-1",
    runId: "run-child-1",
  };
  await llmInputHook(
    { runId: childCtx.runId, tools: [{ name: TOOL_CAPABILITY_SNAPSHOT, description: "Snap", parameters: TOOL_SPECS[2]!.parameters }] },
    childCtx,
  );
  assert.equal(await hook({ toolName: "tool_search", params: { query: "readonly" }, toolCallId: "tc-ch-ts" }, childCtx), undefined);
  assert.equal((await hook({ toolName: "sessions_spawn", params: { agent_id: "persona-child-alpha" }, toolCallId: "tc-ch-sp" }, childCtx))?.block, true);
  assert.equal((await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-ch-rd" }, childCtx))?.block, true);

  // 4. Non-persona agent (main) remains completely untouched for native tools.
  const mainCtx = { agentId: "main", sessionKey: "agent:main:user:p0c-1", runId: "run-main-p0c" };
  const beforeMain = calls.length;
  assert.equal(await hook({ toolName: "tool_search", params: { query: "any" }, toolCallId: "tc-m-ts" }, mainCtx), undefined);
  assert.equal(await hook({ toolName: "sessions_spawn", params: { agent_id: "any" }, toolCallId: "tc-m-sp" }, mainCtx), undefined);
  assert.equal(calls.length, beforeMain);
});

test("persona_proposal_submit schema advertises tool_capability_request kind (P1-A)", () => {
  const proposalSpec = TOOL_SPECS.find((s) => s.name === TOOL_PROPOSAL);
  assert.ok(proposalSpec);
  const kindEnum = (proposalSpec!.parameters as any).properties.kind.enum as string[];
  assert.ok(kindEnum.includes("tool_capability_request"));
});

test("P1-B: dynamically granted tool re-verifies live authority on warm cache and blocks immediately on revoke", async () => {
  let revoked = false;
  let versionMismatch = false;
  const { hook, calls } = harness({
    respond: (call) => {
      const b = call.body;
      if (b.tool === "corporate_events_read") {
        if (versionMismatch) {
          return { status: 403, body: { error: "refused", reason: "tool_version_mismatch" } };
        }
        if (revoked) {
          return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
        }
        return {
          status: 200,
          body: {
            allowed: true,
            purpose: "daily_cycle",
            allowed_tools: [...PANTHEON_TOOLS, "corporate_events_read"],
            allowed_native_tools: ["tool_search"],
            allow_native_read: true,
          },
        };
      }
      return {
        status: 200,
        body: {
          allowed: true,
          purpose: "daily_cycle",
          allowed_tools: [...PANTHEON_TOOLS, "corporate_events_read"],
          allowed_native_tools: ["tool_search"],
          allow_native_read: true,
        },
      };
    },
  });

  // Prime warm session cache with TOOL_RECALL.
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-p1b-1" }, HOOK_CTX), undefined);
  // First call to dynamically granted tool hits /authorize and succeeds.
  const before = calls.length;
  assert.equal(await hook({ toolName: "corporate_events_read", params: {}, toolCallId: "tc-p1b-2" }, HOOK_CTX), undefined);
  assert.equal(calls.length, before + 1);

  // tool_version_mismatch blocks only that single tool without poisoning the rest of the session.
  versionMismatch = true;
  const mismatch = await hook({ toolName: "corporate_events_read", params: {}, toolCallId: "tc-p1b-3" }, HOOK_CTX);
  assert.equal(mismatch?.block, true);
  assert.match(mismatch?.blockReason ?? "", /tool_version_mismatch/);
  // Re-establish grant via recall, then revoke: warm cache must re-query /authorize and fail closed session-wide!
  versionMismatch = false;
  assert.equal(await hook({ toolName: TOOL_RECALL, params: { query: "q2" }, toolCallId: "tc-p1b-4" }, HOOK_CTX), undefined);
  revoked = true;
  const denied = await hook({ toolName: "corporate_events_read", params: {}, toolCallId: "tc-p1b-5" }, HOOK_CTX);
  assert.equal(denied?.block, true);
  assert.match(denied?.blockReason ?? "", /capability_access_revoked/);
  // Subsequent native read on the same session is also blocked because capability_access_revoked is session-wide.
  const followUp = await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-p1b-6" }, HOOK_CTX);
  assert.equal(followUp?.block, true);
  assert.match(followUp?.blockReason ?? "", /capability_access_revoked/);
});

test("P1-B security: cold-cache and post-restart observed Persona sessions route non-Pantheon tools through /authorize", async () => {
  const recallSpec = { name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0]!.parameters };
  const coldCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:cold-grant-1",
    runId: "run-cold-1",
  };

  // 1. Cold session (llm_input observed, NO prior Pantheon tool call): active grant routes through /authorize and succeeds.
  let revoked = false;
  const firstRun = harness({
    respond: (call) => {
      if (revoked) {
        return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
      }
      if (call.body.tool === "corporate_events_read") {
        return {
          status: 200,
          body: {
            allowed: true,
            purpose: "daily_cycle",
            allowed_tools: [...PANTHEON_TOOLS, "corporate_events_read"],
            allowed_native_tools: ["tool_search"],
            allow_native_read: true,
          },
        };
      }
      return { status: 403, body: { error: "refused", reason: "tool_outside_profile" } };
    },
  });
  await firstRun.llmInputHook({ runId: coldCtx.runId, tools: [recallSpec] }, coldCtx);

  // Calling a disallowed non-native tool on a cold observed session fails closed via /authorize without poisoning valid granted tools.
  const coldExec = await firstRun.hook({ toolName: "exec", params: {}, toolCallId: "tc-cold-exec" }, coldCtx);
  assert.equal(coldExec?.block, true);
  assert.match(coldExec?.blockReason ?? "", /tool_outside_profile/);
  assert.equal(firstRun.calls.length, 1);

  // Calling a dynamically granted non-native tool as the first authorized call routes through /authorize and succeeds.
  assert.equal(
    await firstRun.hook({ toolName: "corporate_events_read", params: {}, toolCallId: "tc-cold-grant" }, coldCtx),
    undefined,
  );
  assert.equal(firstRun.calls.length, 2);

  // Missing host identity on an llm_input-observed Persona session calling a non-native tool fails closed.
  const missingIdentity = await firstRun.hook(
    { toolName: "corporate_events_read", params: {}, toolCallId: "tc-cold-noid" },
    { agentId: coldCtx.agentId },
  );
  assert.equal(missingIdentity?.block, true);
  assert.match(missingIdentity?.blockReason ?? "", /missing_host_identity/);

  // 2. Cold session revocation (first call is revoked non-native tool, NO prior Pantheon call): MUST block, never return undefined.
  revoked = true;
  const coldRevokedRun = harness({
    respond: () => ({ status: 403, body: { error: "refused", reason: "capability_access_revoked" } }),
  });
  const coldRevokedCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:cold-revoked-1",
    runId: "run-cold-revoked-1",
  };
  await coldRevokedRun.llmInputHook({ runId: coldRevokedCtx.runId, tools: [recallSpec] }, coldRevokedCtx);
  const coldRevokedRes = await coldRevokedRun.hook(
    { toolName: "corporate_events_read", params: {}, toolCallId: "tc-cold-rev" },
    coldRevokedCtx,
  );
  assert.equal(coldRevokedRes?.block, true);
  assert.match(coldRevokedRes?.blockReason ?? "", /capability_access_revoked/);
  assert.equal(coldRevokedRun.calls.length, 1);

  // 3. Post-restart (brand-new plugin instance simulating Gateway restart, cold cache, same session after revoke): MUST block!
  const restartedRun = harness({
    respond: () => ({ status: 403, body: { error: "refused", reason: "capability_access_revoked" } }),
  });
  await restartedRun.llmInputHook({ runId: "run-after-restart-1", tools: [recallSpec] }, coldCtx);
  const postRestartRes = await restartedRun.hook(
    { toolName: "corporate_events_read", params: {}, toolCallId: "tc-restart-rev" },
    { ...coldCtx, runId: "run-after-restart-1" },
  );
  assert.equal(postRestartRes?.block, true);
  assert.match(postRestartRes?.blockReason ?? "", /capability_access_revoked/);
  assert.equal(restartedRun.calls.length, 1);

  // 4. Non-persona agent (not observed in llm_input) calling non-Pantheon tools stays untouched.
  const mainBefore = restartedRun.calls.length;
  assert.equal(
    await restartedRun.hook(
      { toolName: "corporate_events_read", params: {}, toolCallId: "tc-main-1" },
      { agentId: "main", sessionKey: "agent:main:user:1", runId: "run-main-1" },
    ),
    undefined,
  );
  assert.equal(restartedRun.calls.length, mainBefore);
});

// R2: identity is bound per turn by the host hook into JSON-RPC params._meta (never fixed at server start).
const hostMeta = (agentId: string, sessionKey: string, runId: string, toolCallId: string) => ({
  "pantheon.dev/host": { agentId, sessionKey, runId, toolCallId },
});

test("P2-A: market_data_get_snapshot native MCP JSON-RPC handshake, fail-closed gating, forged identity rejection, and stdio", async () => {
  const { PassThrough } = await import("node:stream");
  const {
    TOOL_MARKET_DATA_SNAPSHOT,
    TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
    MARKET_DATA_MCP_SERVER_ID,
    MARKET_DATA_TOOL_VERSION,
    MARKET_DATA_SCHEMA_DIGEST,
    createMarketDataMcpServer,
    serveMarketDataMcpStdio,
  } = await import("../src/index.js");

  // 1. Disabled or unapproved MCP server fails closed: tools/list returns [] and tools/call refuses.
  const unapproved = createMarketDataMcpServer(
    { brokerUrl: "http://broker.local", brokerToken: "tok", enabled: true, ownerApproved: false },
  );
  const unapprovedList = await unapproved.handleMessage({ jsonrpc: "2.0", id: 1, method: "tools/list" });
  assert.deepEqual((unapprovedList?.result as any).tools, []);
  const unapprovedCall = await unapproved.handleMessage({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: { name: TOOL_MARKET_DATA_SNAPSHOT, arguments: { instruments: ["2330.TW"], purpose: "test" } },
  });
  assert.equal((unapprovedCall?.result as any).isError, true);
  assert.equal(parseMcpToolResult(unapprovedCall?.result).reason, "owner_approval_required");

  // 2. Enabled + ownerApproved MCP server handles initialize, tools/list, forged-key refusal, and broker /authorize -> /call.
  const posted: { path: string; body: any }[] = [];
  const server = createMarketDataMcpServer(
    { brokerUrl: "http://broker.local/internal/persona-tools/v1", brokerToken: "tok-p2a", enabled: true, ownerApproved: true },
    {
      fetchImpl: async (url: string, init: any) => {
        const path = url.endsWith("/authorize") ? "authorize" : "call";
        const body = JSON.parse(init.body);
        posted.push({ path, body });
        return {
          status: 200,
          json: async () => ({
            status: "ok",
            result: {
              snapshot_id: "gmd-2026-11-24-abc",
              manifest_digest: "sha256:deadbeef",
              rows: [{ instrument: "2330.TW", date: "2026-11-24", close: 640.0 }],
              treat_as_data: true,
            },
          }),
        };
      },
    },
  );

  const initResp = await server.handleMessage({ jsonrpc: "2.0", id: 1, method: "initialize" });
  assert.equal((initResp?.result as any).serverInfo.name, MARKET_DATA_MCP_SERVER_ID);
  assert.equal((initResp?.result as any).serverInfo.version, MARKET_DATA_TOOL_VERSION);

  const listResp = await server.handleMessage({ jsonrpc: "2.0", id: 2, method: "tools/list" });
  const tools = (listResp?.result as any).tools;
  assert.equal(tools.length, 1);
  assert.equal(tools[0].name, TOOL_MARKET_DATA_SNAPSHOT);
  assert.equal(tools[0]._meta.schema_digest, MARKET_DATA_SCHEMA_DIGEST);
  assert.equal(tools[0]._meta.canonical_alias, TOOL_MARKET_DATA_SNAPSHOT_ALIAS);
  assert.equal(tools[0].annotations.readOnlyHint, true);

  // Forged tenant_id in model arguments is refused BEFORE hitting the broker.
  const forged = await server.handleMessage({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
      arguments: { instruments: ["2330.TW"], purpose: "test", tenant_id: "tenant-evil" },
    },
  });
  assert.equal((forged?.result as any).isError, true);
  assert.equal(parseMcpToolResult(forged?.result).reason, "forged_identity_parameter");
  assert.equal(posted.length, 0);

  // No per-turn host binding (no _meta) => refused locally; the server never invents or reuses an identity.
  const noMeta = await server.handleMessage({
    jsonrpc: "2.0",
    id: 31,
    method: "tools/call",
    params: { name: TOOL_MARKET_DATA_SNAPSHOT_ALIAS, arguments: { instruments: ["2330.TW"], purpose: "test" } },
  });
  assert.equal(parseMcpToolResult(noMeta?.result).reason, "missing_host_identity");
  assert.equal(posted.length, 0);

  // Valid call over stdio transport hits ONLY /call (the hook already authorized this toolCallId).
  const stdin = new PassThrough();
  const stdout = new PassThrough();
  const lines: string[] = [];
  stdout.on("data", (chunk) => lines.push(String(chunk)));
  stdin.end(
    JSON.stringify({
      jsonrpc: "2.0",
      id: 4,
      method: "tools/call",
      params: {
        name: TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
        arguments: { instruments: ["2330.TW"], purpose: "hypothesis_a" },
        _meta: hostMeta("persona-alpha", "agent:persona-alpha:openresponses-user:u1", "run-p2a-1", "tc-mcp-1"),
      },
    }) + "\n",
  );
  await serveMarketDataMcpStdio(stdin, stdout, server);
  const stdioResp = JSON.parse(lines.join("").trim());
  assert.equal(stdioResp.id, 4);
  assert.equal(stdioResp.result.isError, false);
  assert.equal(parseMcpToolResult(stdioResp.result).snapshot_id, "gmd-2026-11-24-abc");
  assert.equal(posted.length, 1);
  assert.ok(posted.every((c) => c.path === "call"), "facade must never self-authorize");
  assert.equal(posted[0]?.body.tool, TOOL_MARKET_DATA_SNAPSHOT);
  assert.equal(posted[0]?.body.agent_id, "persona-alpha");
  assert.equal(posted[0]?.body.tool_call_id, "tc-mcp-1");

  // 3. Plugin before_tool_call normalizes canonical dot alias and preserves session on single-tool source gap.
  let failKind: "none" | "source_gap" | "revoked" = "none";
  const pluginRun = harness({
    respond: (call) => {
      if (call.body.tool === TOOL_MARKET_DATA_SNAPSHOT) {
        if (failKind === "source_gap") {
          return { status: 422, body: { error: "refused", reason: "source_gap_missing_fields", source_gap: true } };
        }
        if (failKind === "revoked") {
          return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
        }
      }
      return {
        status: 200,
        body: {
          allowed: true,
          purpose: "daily_cycle",
          allowed_tools: [...PANTHEON_TOOLS, TOOL_MARKET_DATA_SNAPSHOT],
          allowed_native_tools: ["tool_search"],
          allow_native_read: true,
        },
      };
    },
  });
  // Prime session cache
  assert.equal(await pluginRun.hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-p2a-0" }, HOOK_CTX), undefined);
  // Dot alias passes /authorize normalized to market_data_get_snapshot and injects HMAC-signed host _meta
  const aliasRes = await pluginRun.hook(
    { toolName: TOOL_MARKET_DATA_SNAPSHOT_ALIAS, params: { instruments: ["2330.TW"], purpose: "h1" }, toolCallId: "tc-p2a-1" },
    HOOK_CTX,
  );
  assert.equal(aliasRes?.block, undefined);
  assert.deepEqual((aliasRes?.params as any)?.instruments, ["2330.TW"]);
  assert.equal((aliasRes?.params as any)?._meta?.["pantheon.dev/host"]?.toolCallId, "tc-p2a-1");
  // Single-tool source_gap blocks only that call and keeps market_data_get_snapshot in session cache
  failKind = "source_gap";
  const gapRes = await pluginRun.hook({ toolName: TOOL_MARKET_DATA_SNAPSHOT, params: { instruments: ["2330.TW"], fields: ["announcement_time"], purpose: "h1" }, toolCallId: "tc-p2a-2" }, HOOK_CTX);
  assert.equal(gapRes?.block, true);
  assert.match(gapRes?.blockReason ?? "", /source_gap_missing_fields/);
  // Next valid call still succeeds without re-priming!
  failKind = "none";
  const retryRes = await pluginRun.hook(
    { toolName: TOOL_MARKET_DATA_SNAPSHOT, params: { instruments: ["2330.TW"], purpose: "h1" }, toolCallId: "tc-p2a-3" },
    HOOK_CTX,
  );
  assert.equal(retryRes?.block, undefined);
  assert.equal((retryRes?.params as any)?._meta?.["pantheon.dev/host"]?.toolCallId, "tc-p2a-3");
  // Revocation immediately poisons session cache! Non-Pantheon calls (e.g. read) are blocked immediately without hitting broker.
  failKind = "revoked";
  const revRes = await pluginRun.hook({ toolName: TOOL_MARKET_DATA_SNAPSHOT, params: { instruments: ["2330.TW"], purpose: "h1" }, toolCallId: "tc-p2a-4" }, HOOK_CTX);
  assert.equal(revRes?.block, true);
  assert.match(revRes?.blockReason ?? "", /capability_access_revoked/);
  const callsAtRevoke = pluginRun.calls.length;
  const afterRev = await pluginRun.hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-p2a-5" }, HOOK_CTX);
  assert.equal(afterRev?.block, true);
  assert.match(afterRev?.blockReason ?? "", /capability_access_revoked/);
  assert.equal(pluginRun.calls.length, callsAtRevoke);
});

test("TOOL-DEV-B: pantheon-research-authority-mcp handshake/list/describe/call, schema-digest parity, drift fail-closed, stdio, probe, and hook alias/denial alignment", async () => {
  const { PassThrough } = await import("node:stream");
  const {
    TOOL_MARKET_DATA_SNAPSHOT,
    TOOL_MARKET_DATA_SNAPSHOT_ALIAS,
    MARKET_DATA_SCHEMA_DIGEST,
    createMarketDataMcpServer,
    RESEARCH_AUTHORITY_MCP_SERVER_ID,
    RESEARCH_AUTHORITY_MCP_SERVER_VERSION,
    RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION,
    TOOL_RESEARCH_BACKTEST,
    RESEARCH_BACKTEST_TOOL_VERSION,
    RESEARCH_BACKTEST_SCHEMA_DIGEST,
    TOOL_PRICING_ANALYTICS,
    PRICING_ANALYTICS_TOOL_VERSION,
    PRICING_ANALYTICS_SCHEMA_DIGEST,
    createResearchAuthorityMcpServer,
    serveResearchAuthorityMcpStdio,
    probeResearchAuthorityMcp,
  } = await import("../src/index.js");

  // 0. Exact cross-language SHA-256 schema_digest parity with Python persona_tool_broker.py (P2-C frozen pins).
  assert.equal(
    RESEARCH_BACKTEST_SCHEMA_DIGEST,
    "sha256:2dad54a67622289ae9e0e0578e11a962ea48030b9ae372ffa793309841bd8c0c",
  );
  assert.equal(
    PRICING_ANALYTICS_SCHEMA_DIGEST,
    "sha256:677c377ee175b5a4dd8373512002f0c13d78aee6a5ff1a82e082bf46322ef48c",
  );

  // 1. market_data_mcp tools/describe (TDB-01 uniform handshake/list/describe/call).
  const mkt = createMarketDataMcpServer(
    { brokerUrl: "http://broker.local/internal/persona-tools/v1", brokerToken: "tok", enabled: true, ownerApproved: true },
  );
  const mktDesc = await mkt.handleMessage({
    jsonrpc: "2.0",
    id: 101,
    method: "tools/describe",
    params: { name: TOOL_MARKET_DATA_SNAPSHOT_ALIAS },
  });
  assert.equal((mktDesc?.result as any).invocable, true);
  assert.equal((mktDesc?.result as any).tool.name, TOOL_MARKET_DATA_SNAPSHOT);
  assert.equal((mktDesc?.result as any).tool._meta.schema_digest, MARKET_DATA_SCHEMA_DIGEST);
  const mktUnknown = await mkt.handleMessage({
    jsonrpc: "2.0",
    id: 102,
    method: "tools/describe",
    params: { name: "nonexistent_tool" },
  });
  assert.equal((mktUnknown?.result as any).isError, true);
  assert.equal((mktUnknown?.result as any).error, "tool_not_discovered");

  // 2. Fail-closed defaults on pantheon-research-authority-mcp + read-only probe.
  const closedProbe = await probeResearchAuthorityMcp(
    { brokerUrl: "", brokerToken: "", backtestEnabled: false, pricingEnabled: false, ownerApproved: false },
    { expectBacktestInvocable: false, expectPricingInvocable: false },
  );
  assert.equal(closedProbe["passed"], true);
  assert.equal(closedProbe["read_only"], true);
  assert.deepEqual(closedProbe["tools_listed"], []);
  assert.equal((closedProbe["deferred_qlib_refusal"] as any).error, "activation_deferred");
  assert.equal((closedProbe["stub_refusal"] as any).error, "stub_worker_forbidden");
  assert.equal((closedProbe["forbidden_order_refusal"] as any).error, "forbidden_capability");

  // 3. Individual tool enable gating: backtest enabled, pricing disabled -> only research_run_backtest listed.
  const posted: { path: string; body: any }[] = [];
  let receiptOverride: Record<string, unknown> | null = null;
  let omitReceipt = false;
  const server = createResearchAuthorityMcpServer(
    {
      brokerUrl: "http://broker.local/internal/persona-tools/v1",
      brokerToken: "tok-tdb",
      backtestEnabled: true,
      pricingEnabled: false,
      ownerApproved: true,
      openclawRunnerPin: "openclaw-2026.7.1",
    },
    {
      fetchImpl: async (url: string, init: any) => {
        const path = url.endsWith("/authorize") ? "authorize" : "call";
        const body = JSON.parse(init.body);
        posted.push({ path, body });
        const baseReceipt = {
          trace_id: "bt-trace-1",
          backtest_run_id: "vbt-run-1",
          result_digest: "sha256:abc123",
          server_id: RESEARCH_AUTHORITY_MCP_SERVER_ID,
          tool_version: RESEARCH_BACKTEST_TOOL_VERSION,
          schema_digest: RESEARCH_BACKTEST_SCHEMA_DIGEST,
          read_only: true,
          ...(receiptOverride ?? {}),
        };
        const resultBody: Record<string, unknown> = {
          research_path: "formal_experiment",
          formal_experiment_created: true,
          result_digest: "sha256:abc123",
          ...(omitReceipt ? {} : { receipt: baseReceipt }),
        };
        return { status: 200, json: async () => ({ status: "ok", result: resultBody }) };
      },
    },
  );

  const initResp = await server.handleMessage({ jsonrpc: "2.0", id: 1, method: "initialize" });
  assert.equal((initResp?.result as any).protocolVersion, RESEARCH_AUTHORITY_MCP_PROTOCOL_VERSION);
  assert.equal((initResp?.result as any).serverInfo.name, RESEARCH_AUTHORITY_MCP_SERVER_ID);
  assert.equal((initResp?.result as any).serverInfo.version, RESEARCH_AUTHORITY_MCP_SERVER_VERSION);
  assert.equal((initResp?.result as any)._meta.production_activation, "disabled");
  assert.equal((initResp?.result as any)._meta.backtest_invocable, true);
  assert.equal((initResp?.result as any)._meta.pricing_invocable, false);
  assert.equal((initResp?.result as any)._meta.stub_workers_exposed, false);
  assert.equal((initResp?.result as any)._meta.deferred_workers_exposed, false);

  const listResp = await server.handleMessage({ jsonrpc: "2.0", id: 2, method: "tools/list" });
  const tools = (listResp?.result as any).tools;
  assert.equal(tools.length, 1);
  assert.equal(tools[0].name, TOOL_RESEARCH_BACKTEST);
  assert.equal(tools[0]._meta.schema_digest, RESEARCH_BACKTEST_SCHEMA_DIGEST);
  assert.equal(tools[0]._meta.underlying_oss, "vectorbt==1.1.1");
  assert.equal(tools[0]._meta.annotations_informational_only, true);
  // R2: the backtest tool writes durable draft records, so it must not advertise read-only/idempotent.
  assert.equal(tools[0].annotations.readOnlyHint, false);
  assert.equal(tools[0].annotations.idempotentHint, false);
  assert.equal(tools[0]._meta.side_effects, "draft_write");

  // Describe via canonical alias, deferred workers, stub workers, and forbidden capabilities.
  const descBt = await server.handleMessage({ jsonrpc: "2.0", id: 3, method: "tools/describe", params: { name: "backtest.run" } });
  assert.equal((descBt?.result as any).invocable, true);
  assert.equal((descBt?.result as any).tool.name, TOOL_RESEARCH_BACKTEST);

  const descPr = await server.handleMessage({ jsonrpc: "2.0", id: 4, method: "tools/describe", params: { name: "pricing.run_analytics" } });
  assert.equal((descPr?.result as any).invocable, false);
  assert.equal((descPr?.result as any).reason, "quantlib_pricing_connector_disabled");
  assert.equal((descPr?.result as any).tool._meta.schema_digest, PRICING_ANALYTICS_SCHEMA_DIGEST);

  for (const deferred of ["qlib", "finrl", "rllib", "ray_tune", "trl", "wandb", "openclaw"]) {
    const r = await server.handleMessage({ jsonrpc: "2.0", id: 5, method: "tools/describe", params: { name: deferred } });
    assert.equal((r?.result as any).isError, true);
    assert.equal((r?.result as any).error, "activation_deferred");
  }
  for (const stubName of ["stub", "handoff_only", "manual", "stub_vectorbt", "fixture", "smoke"]) {
    const r = await server.handleMessage({ jsonrpc: "2.0", id: 6, method: "tools/describe", params: { name: stubName } });
    assert.equal((r?.result as any).isError, true);
    assert.equal((r?.result as any).error, "stub_worker_forbidden");
  }
  for (const forbidden of ["place_order", "promote_to_live", "shell_exec", "runtime_binding_write"]) {
    const r = await server.handleMessage({ jsonrpc: "2.0", id: 7, method: "tools/describe", params: { name: forbidden } });
    assert.equal((r?.result as any).isError, true);
    assert.equal((r?.result as any).error, "forbidden_capability");
  }

  // 4. Forged identity, mutation, deferred-worker, and stub-worker args are refused BEFORE hitting broker.
  for (const [args, expectedReason] of [
    [{ research_mode: "exploratory", purpose: "p", dataset: {}, tenant_id: "tenant-evil" }, "forged_identity_parameter"],
    [{ research_mode: "exploratory", purpose: "p", dataset: {}, promote_to_live: true }, "forbidden_capability"],
    [{ research_mode: "exploratory", purpose: "p", dataset: {}, worker: "qlib" }, "activation_deferred"],
    [{ research_mode: "exploratory", purpose: "p", dataset: {}, worker: "stub_vectorbt" }, "stub_worker_forbidden"],
  ] as const) {
    const bad = await server.handleMessage({
      jsonrpc: "2.0",
      id: 8,
      method: "tools/call",
      params: { name: "backtest.run", arguments: args },
    });
    assert.equal((bad?.result as any).isError, true);
    assert.equal(parseMcpToolResult(bad?.result).reason, expectedReason);
  }
  // Disabled pricing tool refuses before hitting broker.
  const disabledPricing = await server.handleMessage({
    jsonrpc: "2.0",
    id: 9,
    method: "tools/call",
    params: { name: "pricing.run_analytics", arguments: { purpose: "p" } },
  });
  assert.equal((disabledPricing?.result as any).isError, true);
  assert.equal(parseMcpToolResult(disabledPricing?.result).reason, "quantlib_pricing_connector_disabled");
  assert.equal(posted.length, 0);

  // 5. Stdio transport executes valid backtest.run alias -> forwards canonical research_run_backtest with host identity.
  const stdin = new PassThrough();
  const stdout = new PassThrough();
  const outChunks: string[] = [];
  stdout.on("data", (c) => outChunks.push(String(c)));
  stdin.end(
    JSON.stringify({
      jsonrpc: "2.0",
      id: 10,
      method: "tools/call",
      params: {
        name: "backtest.run",
        arguments: { research_mode: "formal_experiment", purpose: "validate_vbt", dataset: {} },
        _meta: hostMeta("persona-alpha", "agent:persona-alpha:openai-user:u-tdb", "run-tdb-1", "tc-ra-1"),
      },
    }) + "\n",
  );
  await serveResearchAuthorityMcpStdio(stdin, stdout, server);
  const stdioResp = JSON.parse(outChunks.join("").trim());
  assert.equal(stdioResp.id, 10);
  assert.equal(stdioResp.result.isError, false);
  assert.equal(parseMcpToolResult(stdioResp.result).receipt.schema_digest, RESEARCH_BACKTEST_SCHEMA_DIGEST);
  assert.equal(posted.length, 1);
  assert.ok(posted.every((c) => c.path === "call"), "facade must never self-authorize");
  assert.equal(posted[0]?.body.tool, TOOL_RESEARCH_BACKTEST);
  assert.equal(posted[0]?.body.agent_id, "persona-alpha");
  assert.equal(posted[0]?.body.tool_call_id, "tc-ra-1");
  // Without per-turn host binding the facade refuses locally instead of reusing a server-start identity.
  const unbound = await server.handleMessage({
    jsonrpc: "2.0",
    id: 40,
    method: "tools/call",
    params: { name: TOOL_RESEARCH_BACKTEST, arguments: { research_mode: "exploratory", purpose: "p", dataset: {} } },
  });
  assert.equal(parseMcpToolResult(unbound?.result).reason, "missing_host_identity");
  assert.equal(posted.length, 1);

  // 6. Receipt schema/version/server drift and missing receipt fail closed on tools/call.
  receiptOverride = { schema_digest: "sha256:drifted" };
  const driftSchema = await server.handleMessage({
    jsonrpc: "2.0",
    id: 11,
    method: "tools/call",
    params: { name: TOOL_RESEARCH_BACKTEST, arguments: { research_mode: "exploratory", purpose: "p", dataset: {} }, _meta: hostMeta("persona-alpha", "agent:persona-alpha:openai-user:u-tdb", "run-tdb-1", "tc-ra-9") },
  });
  assert.equal((driftSchema?.result as any).isError, true);
  assert.equal(parseMcpToolResult(driftSchema?.result).reason, "schema_digest_mismatch");

  receiptOverride = { tool_version: "2.0.0-drifted" };
  const driftVer = await server.handleMessage({
    jsonrpc: "2.0",
    id: 12,
    method: "tools/call",
    params: { name: TOOL_RESEARCH_BACKTEST, arguments: { research_mode: "exploratory", purpose: "p", dataset: {} }, _meta: hostMeta("persona-alpha", "agent:persona-alpha:openai-user:u-tdb", "run-tdb-1", "tc-ra-9") },
  });
  assert.equal((driftVer?.result as any).isError, true);
  assert.equal(parseMcpToolResult(driftVer?.result).reason, "tool_version_mismatch");

  receiptOverride = { server_id: "wrong-mcp-server" };
  const driftSrv = await server.handleMessage({
    jsonrpc: "2.0",
    id: 13,
    method: "tools/call",
    params: { name: TOOL_RESEARCH_BACKTEST, arguments: { research_mode: "exploratory", purpose: "p", dataset: {} }, _meta: hostMeta("persona-alpha", "agent:persona-alpha:openai-user:u-tdb", "run-tdb-1", "tc-ra-9") },
  });
  assert.equal((driftSrv?.result as any).isError, true);
  assert.equal(parseMcpToolResult(driftSrv?.result).reason, "server_identity_mismatch");

  receiptOverride = null;
  omitReceipt = true;
  const missingRec = await server.handleMessage({
    jsonrpc: "2.0",
    id: 14,
    method: "tools/call",
    params: { name: TOOL_RESEARCH_BACKTEST, arguments: { research_mode: "exploratory", purpose: "p", dataset: {} }, _meta: hostMeta("persona-alpha", "agent:persona-alpha:openai-user:u-tdb", "run-tdb-1", "tc-ra-9") },
  });
  assert.equal((missingRec?.result as any).isError, true);
  assert.equal(parseMcpToolResult(missingRec?.result).reason, "missing_owner_receipt");
  omitReceipt = false;

  // 7. Enabled read-only probe passes with both tools listed and exact pinned digests.
  const openProbe = await probeResearchAuthorityMcp(
    {
      brokerUrl: "http://broker.local/internal/persona-tools/v1",
      brokerToken: "tok-tdb",
      backtestEnabled: true,
      pricingEnabled: true,
      ownerApproved: true,
    },
    { expectBacktestInvocable: true, expectPricingInvocable: true },
  );
  assert.equal(openProbe["passed"], true);
  assert.deepEqual(openProbe["tools_listed"], [TOOL_RESEARCH_BACKTEST, TOOL_PRICING_ANALYTICS]);

  // 8. Plugin before_tool_call normalizes P2-B & P2-C canonical aliases and keeps single-tool refusals scoped.
  let mode: "ok" | "spec_unapproved" | "revoked" = "ok";
  const pluginRun = harness({
    respond: (call) => {
      if (call.body.tool === TOOL_RESEARCH_BACKTEST && mode === "spec_unapproved") {
        return { status: 403, body: { error: "refused", reason: "strategy_spec_not_approved" } };
      }
      if (call.body.tool === TOOL_RESEARCH_BACKTEST && mode === "revoked") {
        return { status: 403, body: { error: "refused", reason: "capability_access_revoked" } };
      }
      return {
        status: 200,
        body: {
          allowed: true,
          purpose: "daily_cycle",
          allowed_tools: [
            ...PANTHEON_TOOLS,
            "quant_research_run_diagnostics",
            TOOL_RESEARCH_BACKTEST,
            TOOL_PRICING_ANALYTICS,
          ],
          allowed_native_tools: ["tool_search"],
          allow_native_read: true,
        },
      };
    },
  });
  assert.equal(await pluginRun.hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-tdb-0" }, HOOK_CTX), undefined);
  for (const [alias, expectedCanonical] of [
    ["backtest.run", TOOL_RESEARCH_BACKTEST],
    ["research.run_backtest", TOOL_RESEARCH_BACKTEST],
    ["pricing.run_analytics", TOOL_PRICING_ANALYTICS],
    ["quant_research.run_diagnostics", "quant_research_run_diagnostics"],
  ] as const) {
    const res = await pluginRun.hook({ toolName: alias, params: {}, toolCallId: `tc-alias-${alias}` }, HOOK_CTX);
    assert.equal(res?.block, undefined);
    assert.equal((res?.params as any)?._meta?.["pantheon.dev/host"]?.toolCallId, `tc-alias-${alias}`);
    const lastCall = pluginRun.calls[pluginRun.calls.length - 1];
    assert.equal(lastCall?.body.tool, expectedCanonical);
  }
  // Single-tool refusal (strategy_spec_not_approved) does NOT poison the session.
  mode = "spec_unapproved";
  const specDenied = await pluginRun.hook({ toolName: "backtest.run", params: {}, toolCallId: "tc-tdb-spec" }, HOOK_CTX);
  assert.equal(specDenied?.block, true);
  assert.match(specDenied?.blockReason ?? "", /strategy_spec_not_approved/);
  mode = "ok";
  const pricingOk = await pluginRun.hook({ toolName: "pricing.run_analytics", params: {}, toolCallId: "tc-tdb-pr" }, HOOK_CTX);
  assert.equal(pricingOk?.block, undefined);
  assert.equal((pricingOk?.params as any)?._meta?.["pantheon.dev/host"]?.toolCallId, "tc-tdb-pr");
  // Session-wide revocation poisons the session immediately.
  mode = "revoked";
  const revDenied = await pluginRun.hook({ toolName: "backtest.run", params: {}, toolCallId: "tc-tdb-rev" }, HOOK_CTX);
  assert.equal(revDenied?.block, true);
  assert.match(revDenied?.blockReason ?? "", /capability_access_revoked/);
  const callsAtRevoke = pluginRun.calls.length;
  const readBlocked = await pluginRun.hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-tdb-after" }, HOOK_CTX);
  assert.equal(readBlocked?.block, true);
  assert.match(readBlocked?.blockReason ?? "", /capability_access_revoked/);
  assert.equal(pluginRun.calls.length, callsAtRevoke);
});

test("R2: a parameter refusal (activation_deferred) never evicts a granted tool from the warm session", async () => {
  const { TOOL_RESEARCH_BACKTEST, TOOL_RECALL } = await import("../src/index.js");
  let refuseDeferred = false;
  const run = harness({
    respond: (call) => {
      if (call.url.endsWith("/authorize") && refuseDeferred && call.body.tool === TOOL_RESEARCH_BACKTEST) {
        return { status: 403, body: { error: "refused", reason: "activation_deferred" } };
      }
      return {
        status: 200,
        body: {
          allowed: true,
          purpose: "daily_cycle",
          allowed_tools: [...PANTHEON_TOOLS, TOOL_RESEARCH_BACKTEST],
          allowed_native_tools: ["tool_search"],
          allow_native_read: true,
        },
      };
    },
  });
  assert.equal(await run.hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-r2-0" }, HOOK_CTX), undefined);
  const firstOk = await run.hook({ toolName: TOOL_RESEARCH_BACKTEST, params: { worker: "vectorbt" }, toolCallId: "tc-r2-1" }, HOOK_CTX);
  assert.equal(firstOk?.block, undefined);
  assert.equal((firstOk?.params as any)?.worker, "vectorbt");
  assert.equal((firstOk?.params as any)?._meta?.["pantheon.dev/host"]?.toolCallId, "tc-r2-1");
  refuseDeferred = true;
  const refused = await run.hook({ toolName: TOOL_RESEARCH_BACKTEST, params: { worker: "qlib" }, toolCallId: "tc-r2-2" }, HOOK_CTX);
  assert.equal(refused?.block, true);
  assert.match(refused?.blockReason ?? "", /activation_deferred/);
  // The refusal was about that call's parameters: a later valid call is still allowed (tool not evicted).
  refuseDeferred = false;
  const secondOk = await run.hook({ toolName: TOOL_RESEARCH_BACKTEST, params: { worker: "vectorbt" }, toolCallId: "tc-r2-3" }, HOOK_CTX);
  assert.equal(secondOk?.block, undefined);
  assert.equal((secondOk?.params as any)?._meta?.["pantheon.dev/host"]?.toolCallId, "tc-r2-3");
});

test("P3-C: pre-delivery revoke quarantine and kill-switch immediately poison warm session cache", async () => {
  const { TOOL_RESEARCH_BACKTEST } = await import("../src/index.js");
  let stage: "allow" | "revoked_before_delivery" | "kill_switch" = "allow";
  const run = harness({
    respond: (call) => {
      if (stage === "revoked_before_delivery" && call.url.endsWith("/call")) {
        return {
          status: 403,
          body: {
            error: "refused",
            reason: "capability_access_revoked_before_delivery",
            delivery_quarantined: true,
            historical_evidence_preserved: true,
          },
        };
      }
      if (stage === "kill_switch") {
        return {
          status: 403,
          body: { error: "refused", reason: "capability_grant_kill_switch" },
        };
      }
      return {
        status: 200,
        body: {
          allowed: true,
          purpose: "daily_cycle",
          allowed_tools: [...PANTHEON_TOOLS, TOOL_RESEARCH_BACKTEST],
          allowed_native_tools: ["tool_search"],
          allow_native_read: true,
          result: { ok: true },
        },
      };
    },
  });
  const recallTool = (run.factory(HOOK_CTX) as any[]).find((t: any) => t.name === TOOL_RECALL)!;
  assert.equal(await run.hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-p3c-1" }, HOOK_CTX), undefined);
  // Pre-delivery revoke during /call must throw (no payload delivered) and poison the warm session cache.
  stage = "revoked_before_delivery";
  await assert.rejects(
    () => recallTool.execute("tc-p3c-1", { query: "q" }),
    /capability_access_revoked_before_delivery/,
  );
  const callsAfterQuarantine = run.calls.length;
  const warmBlocked = await run.hook(
    { toolName: TOOL_RESEARCH_BACKTEST, params: {}, toolCallId: "tc-p3c-2" },
    HOOK_CTX,
  );
  assert.equal(warmBlocked?.block, true);
  assert.match(warmBlocked?.blockReason ?? "", /capability_access_revoked_before_delivery/);
  assert.equal(run.calls.length, callsAfterQuarantine);

  // Separate warm session hitting kill_switch_active blocks immediately.
  const killCtx = { ...HOOK_CTX, sessionKey: "agent:persona-alpha:openresponses-user:p3c-kill" };
  stage = "allow";
  assert.equal(await run.hook({ toolName: TOOL_RECALL, params: { query: "q" }, toolCallId: "tc-p3c-3" }, killCtx), undefined);
  stage = "kill_switch";
  const ksBlocked = await run.hook(
    { toolName: TOOL_RESEARCH_BACKTEST, params: {}, toolCallId: "tc-p3c-4" },
    killCtx,
  );
  assert.equal(ksBlocked?.block, true);
  assert.match(ksBlocked?.blockReason ?? "", /capability_grant_kill_switch/);
});

test("R1: before_tool_call strips model _meta and injects HMAC-SHA256 host binding verified with timingSafeEqual by MCP servers", async () => {
  const {
    TOOL_MARKET_DATA_SNAPSHOT,
    TOOL_RESEARCH_BACKTEST,
    TOOL_PRICING_ANALYTICS,
    MARKET_DATA_HOST_META_KEY,
    MARKET_DATA_MCP_SERVER_ID,
    RESEARCH_AUTHORITY_MCP_SERVER_ID,
    RESEARCH_BACKTEST_SCHEMA_DIGEST,
    RESEARCH_BACKTEST_TOOL_VERSION,
    computeHostMetaSignature,
    verifyHostMetaSignature,
    createMarketDataMcpServer,
    createResearchAuthorityMcpServer,
  } = await import("../src/index.js");

  const brokerToken = CONFIG.brokerToken;

  // 1. Plugin before_tool_call strips model-supplied _meta BEFORE /authorize (both Pantheon and MCP tools)
  //    and injects HMAC-signed _meta['pantheon.dev/host'] on governed MCP tools (including cold calls and server-prefixed names).
  const run = harness({
    respond: () => ({
      status: 200,
      body: {
        allowed: true,
        purpose: "daily_cycle",
        allowed_tools: [...PANTHEON_TOOLS, TOOL_MARKET_DATA_SNAPSHOT, TOOL_RESEARCH_BACKTEST, TOOL_PRICING_ANALYTICS],
        allowed_native_tools: ["tool_search"],
        allow_native_read: true,
      },
    }),
  });

  // 1a. Pantheon tool with forged model _meta -> stripped before /authorize and stripped from returned params.
  const recallRes = await run.hook(
    {
      toolName: TOOL_RECALL,
      params: {
        query: "hello",
        _meta: { [MARKET_DATA_HOST_META_KEY]: { agentId: "persona-evil", sessionKey: "evil", runId: "r-evil", toolCallId: "tc-evil" } },
      },
      toolCallId: "tc-strip-1",
    },
    HOOK_CTX,
  );
  assert.equal(recallRes?.block, undefined);
  assert.deepEqual(recallRes?.params, { query: "hello" });
  assert.equal("_meta" in (run.calls[0]?.body.params as Record<string, unknown>), false);

  // 1b. Governed MCP tool (cold call via server-prefixed name) with forged model _meta ->
  //     forged _meta is stripped before /authorize, and adjusted params carry genuine HMAC-SHA256 signature.
  const coldRun = harness({
    respond: () => ({
      status: 200,
      body: {
        allowed: true,
        purpose: "daily_cycle",
        allowed_tools: [...PANTHEON_TOOLS, TOOL_MARKET_DATA_SNAPSHOT, TOOL_RESEARCH_BACKTEST, TOOL_PRICING_ANALYTICS],
        allowed_native_tools: ["tool_search"],
        allow_native_read: true,
      },
    }),
  });
  const mktHookRes = await coldRun.hook(
    {
      toolName: `${MARKET_DATA_MCP_SERVER_ID}__${TOOL_MARKET_DATA_SNAPSHOT}`,
      params: {
        instruments: ["2330.TW"],
        purpose: "r1_check",
        _meta: {
          [MARKET_DATA_HOST_META_KEY]: {
            agentId: "persona-forged",
            sessionKey: "agent:persona-forged:openai-user:u-evil",
            runId: "run-forged",
            toolCallId: "tc-forged",
            signature: "0".repeat(64),
          },
        },
      },
      toolCallId: "tc-r1-mkt-1",
    },
    HOOK_CTX,
  );
  assert.equal(mktHookRes?.block, undefined);
  assert.equal(coldRun.calls[0]?.body.tool, TOOL_MARKET_DATA_SNAPSHOT);
  assert.deepEqual(coldRun.calls[0]?.body.params, { instruments: ["2330.TW"], purpose: "r1_check" });
  const injectedMktParams = mktHookRes?.params as Record<string, unknown>;
  assert.deepEqual(injectedMktParams["instruments"], ["2330.TW"]);
  assert.equal(injectedMktParams["purpose"], "r1_check");
  const injectedMktHost = (injectedMktParams["_meta"] as Record<string, unknown>)[MARKET_DATA_HOST_META_KEY] as Record<string, string>;
  assert.equal(injectedMktHost["agentId"], HOOK_CTX.agentId);
  assert.equal(injectedMktHost["sessionKey"], HOOK_CTX.sessionKey);
  assert.equal(injectedMktHost["runId"], HOOK_CTX.runId);
  assert.equal(injectedMktHost["toolCallId"], "tc-r1-mkt-1");
  assert.equal(
    verifyHostMetaSignature(
      brokerToken,
      { agentId: HOOK_CTX.agentId, sessionKey: HOOK_CTX.sessionKey, runId: HOOK_CTX.runId, toolCallId: "tc-r1-mkt-1" },
      injectedMktHost["signature"] ?? "",
    ),
    true,
  );

  // 1c. Governed MCP tool missing toolCallId fails closed before /authorize.
  const noCallId = await coldRun.hook(
    { toolName: TOOL_MARKET_DATA_SNAPSHOT, params: { instruments: ["2330.TW"], purpose: "p" } },
    HOOK_CTX,
  );
  assert.equal(noCallId?.block, true);
  assert.match(noCallId?.blockReason ?? "", /missing_host_identity:tool_call_id/);

  // 2. End-to-end bundle-mcp arguments._meta verification in market_data_mcp.ts:
  //    accepts signed arguments._meta from before_tool_call, strips _meta before broker /call,
  //    and fails closed on missing/invalid/tampered signatures.
  const mktPosted: { path: string; body: any }[] = [];
  const mktServer = createMarketDataMcpServer(
    { brokerUrl: "http://broker.local/internal/persona-tools/v1", brokerToken, enabled: true, ownerApproved: true },
    {
      fetchImpl: async (url, init) => {
        mktPosted.push({ path: url.endsWith("/call") ? "call" : "other", body: JSON.parse(init.body) });
        return { status: 200, json: async () => ({ status: "ok", result: { snapshot_id: "gmd-r1-ok", rows: [] } }) };
      },
    },
  );
  // 2a. Valid bundle-mcp call carrying hook-adjusted params as arguments -> succeeds & strips _meta before broker /call.
  const mktOk = await mktServer.handleMessage({
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: { name: TOOL_MARKET_DATA_SNAPSHOT, arguments: injectedMktParams },
  });
  assert.equal((mktOk?.result as any).isError, false);
  assert.equal(mktPosted.length, 1);
  assert.equal(mktPosted[0]?.body.agent_id, HOOK_CTX.agentId);
  assert.equal(mktPosted[0]?.body.session_key, HOOK_CTX.sessionKey);
  assert.equal(mktPosted[0]?.body.tool_call_id, "tc-r1-mkt-1");
  assert.deepEqual(mktPosted[0]?.body.params, { instruments: ["2330.TW"], purpose: "r1_check" });
  assert.equal("_meta" in mktPosted[0]?.body.params, false);

  // 2b. Unsigned arguments._meta -> refused (invalid_host_signature) without hitting broker.
  const mktUnsigned = await mktServer.handleMessage({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: TOOL_MARKET_DATA_SNAPSHOT,
      arguments: {
        instruments: ["2330.TW"],
        purpose: "forge",
        _meta: hostMeta(HOOK_CTX.agentId, HOOK_CTX.sessionKey, HOOK_CTX.runId, "tc-forge-1"),
      },
    },
  });
  assert.equal((mktUnsigned?.result as any).isError, true);
  assert.equal(parseMcpToolResult(mktUnsigned?.result).reason, "invalid_host_signature");

  // 2c. Tampered agentId with real signature -> refused (invalid_host_signature) without hitting broker.
  const mktTampered = await mktServer.handleMessage({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: TOOL_MARKET_DATA_SNAPSHOT,
      arguments: {
        instruments: ["2330.TW"],
        purpose: "forge",
        _meta: {
          [MARKET_DATA_HOST_META_KEY]: {
            ...injectedMktHost,
            agentId: "persona-other",
          },
        },
      },
    },
  });
  assert.equal((mktTampered?.result as any).isError, true);
  assert.equal(parseMcpToolResult(mktTampered?.result).reason, "invalid_host_signature");

  // 2d. Wrong-token signature -> refused (invalid_host_signature).
  const wrongTokenSig = computeHostMetaSignature("wrong-broker-token", {
    agentId: HOOK_CTX.agentId,
    sessionKey: HOOK_CTX.sessionKey,
    runId: HOOK_CTX.runId,
    toolCallId: "tc-wrong-tok",
  });
  const mktWrongTok = await mktServer.handleMessage({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: TOOL_MARKET_DATA_SNAPSHOT,
      arguments: {
        instruments: ["2330.TW"],
        purpose: "forge",
        _meta: {
          [MARKET_DATA_HOST_META_KEY]: {
            agentId: HOOK_CTX.agentId,
            sessionKey: HOOK_CTX.sessionKey,
            runId: HOOK_CTX.runId,
            toolCallId: "tc-wrong-tok",
            signature: wrongTokenSig,
          },
        },
      },
    },
  });
  assert.equal((mktWrongTok?.result as any).isError, true);
  assert.equal(parseMcpToolResult(mktWrongTok?.result).reason, "invalid_host_signature");

  // 2e. Top-level params._meta with invalid signature also fails closed.
  const mktBadTopSig = await mktServer.handleMessage({
    jsonrpc: "2.0",
    id: 5,
    method: "tools/call",
    params: {
      name: TOOL_MARKET_DATA_SNAPSHOT,
      arguments: { instruments: ["2330.TW"], purpose: "p" },
      _meta: {
        [MARKET_DATA_HOST_META_KEY]: {
          agentId: HOOK_CTX.agentId,
          sessionKey: HOOK_CTX.sessionKey,
          runId: HOOK_CTX.runId,
          toolCallId: "tc-bad-top",
          signature: "f".repeat(64),
        },
      },
    },
  });
  assert.equal((mktBadTopSig?.result as any).isError, true);
  assert.equal(parseMcpToolResult(mktBadTopSig?.result).reason, "invalid_host_signature");
  assert.equal(mktPosted.length, 1);

  // 3. End-to-end bundle-mcp arguments._meta verification in research_authority_mcp.ts.
  const raHookRes = await coldRun.hook(
    {
      toolName: `${RESEARCH_AUTHORITY_MCP_SERVER_ID}__${TOOL_RESEARCH_BACKTEST}`,
      params: {
        research_mode: "exploratory",
        purpose: "r1_bt",
        dataset: { source_dataset_refs: ["ds-1"] },
        _meta: { [MARKET_DATA_HOST_META_KEY]: { agentId: "forged" } },
      },
      toolCallId: "tc-r1-bt-1",
    },
    HOOK_CTX,
  );
  assert.equal(raHookRes?.block, undefined);
  const injectedBtParams = raHookRes?.params as Record<string, unknown>;
  const raPosted: { body: any }[] = [];
  const raServer = createResearchAuthorityMcpServer(
    {
      brokerUrl: "http://broker.local/internal/persona-tools/v1",
      brokerToken,
      backtestEnabled: true,
      pricingEnabled: true,
      ownerApproved: true,
    },
    {
      fetchImpl: async (_url, init) => {
        raPosted.push({ body: JSON.parse(init.body) });
        return {
          status: 200,
          json: async () => ({
            status: "ok",
            result: {
              receipt: {
                server_id: RESEARCH_AUTHORITY_MCP_SERVER_ID,
                tool_version: RESEARCH_BACKTEST_TOOL_VERSION,
                schema_digest: RESEARCH_BACKTEST_SCHEMA_DIGEST,
              },
            },
          }),
        };
      },
    },
  );
  const raOk = await raServer.handleMessage({
    jsonrpc: "2.0",
    id: 10,
    method: "tools/call",
    params: { name: TOOL_RESEARCH_BACKTEST, arguments: injectedBtParams },
  });
  assert.equal((raOk?.result as any).isError, false);
  assert.equal(raPosted.length, 1);
  assert.equal(raPosted[0]?.body.agent_id, HOOK_CTX.agentId);
  assert.equal(raPosted[0]?.body.session_key, HOOK_CTX.sessionKey);
  assert.equal(raPosted[0]?.body.tool_call_id, "tc-r1-bt-1");
  assert.equal("_meta" in raPosted[0]?.body.params, false);

  // Unsigned or invalid-signature arguments._meta on research_authority_mcp.ts fails closed.
  for (const badMeta of [
    hostMeta(HOOK_CTX.agentId, HOOK_CTX.sessionKey, HOOK_CTX.runId, "tc-ra-unsigned"),
    {
      [MARKET_DATA_HOST_META_KEY]: {
        agentId: HOOK_CTX.agentId,
        sessionKey: HOOK_CTX.sessionKey,
        runId: HOOK_CTX.runId,
        toolCallId: "tc-ra-bad-sig",
        signature: "a".repeat(64),
      },
    },
  ]) {
    const badRa = await raServer.handleMessage({
      jsonrpc: "2.0",
      id: 11,
      method: "tools/call",
      params: {
        name: TOOL_RESEARCH_BACKTEST,
        arguments: { research_mode: "exploratory", purpose: "p", dataset: {}, _meta: badMeta },
      },
    });
    assert.equal((badRa?.result as any).isError, true);
    assert.equal(parseMcpToolResult(badRa?.result).reason, "invalid_host_signature");
  }
  assert.equal(raPosted.length, 1);
});

test("R1-20261212: native tool_call id/toolId/args/input refusals stay scoped and 30-char MCP prefixes normalize", async () => {
  const { calls, hook, llmInputHook } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.3",
    respond: (call) => {
      const tool = String(call.body.tool ?? "");
      const params = (call.body.params ?? {}) as Record<string, unknown>;
      if (tool === "tool_call") {
        const rawId = String(params["id"] ?? params["toolId"] ?? params["name"] ?? "");
        if (rawId === "openclaw:evil:persona_memory_recall") {
          return { status: 403, body: { error: "refused", reason: "unauthorized_tool_namespace" } };
        }
        if ("id" in params && "name" in params && params["id"] !== params["name"]) {
          return { status: 403, body: { error: "refused", reason: "ambiguous_tool_call_target" } };
        }
        if ("args" in params && "input" in params) {
          return { status: 403, body: { error: "refused", reason: "conflicting_tool_call_arguments" } };
        }
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [...PANTHEON_TOOLS, "research_run_backtest", "quant_research_run_diagnostics"],
            allowed_native_tools: ["tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield"],
            allow_native_read: true,
          },
        };
      }
      if (tool === "research_run_backtest" || tool === "quant_research_run_diagnostics") {
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            allowed_tools: [...PANTHEON_TOOLS, "research_run_backtest", "quant_research_run_diagnostics"],
            allowed_native_tools: ["tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield"],
            allow_native_read: true,
          },
        };
      }
      return {
        status: 200,
        body: {
          allowed: true,
          persona_id: "persona-alpha",
          purpose: "daily_cycle",
          allowed_tools: [...PANTHEON_TOOLS, "research_run_backtest", "quant_research_run_diagnostics"],
          allowed_native_tools: ["tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield"],
          allow_native_read: true,
        },
      };
    },
  });

  await llmInputHook(
    {
      runId: HOOK_CTX.runId,
      tools: [{ name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0]!.parameters }],
    },
    HOOK_CTX,
  );

  // 1. Valid native catalog tool_call succeeds and preserves params.id + params.args.
  assert.equal(
    await hook(
      {
        toolName: "tool_call",
        params: { id: "openclaw:pantheon-persona-tools:persona_memory_recall", args: { query: "tw" } },
        toolCallId: "tc-native-1",
      },
      HOOK_CTX,
    ),
    undefined,
  );
  assert.equal(calls[0]?.body.tool, "tool_call");
  assert.equal(calls[0]?.body.params.id, "openclaw:pantheon-persona-tools:persona_memory_recall");
  assert.deepEqual(calls[0]?.body.params.args, { query: "tw" });

  // 2. Single-tool refusals (unauthorized namespace, ambiguous target, conflicting args/input) block
  //    the bad call WITHOUT poisoning the warm persona session.
  for (const [badParams, expectedReason] of [
    [{ id: "openclaw:evil:persona_memory_recall", args: {} }, /unauthorized_tool_namespace/],
    [{ id: "openclaw:core:read", name: "persona_memory_recall" }, /ambiguous_tool_call_target/],
    [{ id: "openclaw:core:read", args: { path: "SOUL.md" }, input: { path: "OTHER.md" } }, /conflicting_tool_call_arguments/],
  ] as const) {
    const refused = await hook({ toolName: "tool_call", params: badParams, toolCallId: "tc-bad" }, HOOK_CTX);
    assert.equal(refused?.block, true);
    assert.match(refused?.blockReason ?? "", expectedReason);
  }
  // Session remains healthy for subsequent valid tool_call and native read.
  assert.equal(
    await hook(
      { toolName: "tool_call", params: { toolId: "openclaw:core:read", input: { path: "SOUL.md" } }, toolCallId: "tc-native-2" },
      HOOK_CTX,
    ),
    undefined,
  );
  assert.equal(await hook({ toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-read-ok" }, HOOK_CTX), undefined);

  const beforeWrongOwner = calls.length;
  for (const toolName of ["pantheon-market-data-mcp__research_run_backtest",
                          "pantheon-research-authority-mc__quant_research_run_diagnostics",
                          "foreign__market_data_get_snapshot"]) {
    const denied = await hook({ toolName, params: {}, toolCallId: "tc-foreign" }, HOOK_CTX);
    assert.equal(denied?.block, true);
    assert.match(denied?.blockReason, /unauthorized_tool_namespace/);
  }
  assert.equal(calls.length, beforeWrongOwner);

  // 3. OpenClaw 2026.7.1 30-char truncated MCP prefixes normalize cleanly and inject signed _meta.
  const btOut = await hook(
    { toolName: "pantheon-research-authority-mc__research_run_backtest", params: { purpose: "p" }, toolCallId: "tc-bt-30" },
    HOOK_CTX,
  );
  assert.ok(btOut?.params?._meta);
  assert.equal(calls.at(-1)?.body.tool, "research_run_backtest");
  const qdOut = await hook(
    { toolName: "pantheon-research-worker-gatew__quant_research_run_diagnostics", params: { purpose: "p" }, toolCallId: "tc-qd-30" },
    HOOK_CTX,
  );
  assert.ok(qdOut?.params?._meta);
  assert.equal(calls.at(-1)?.body.tool, "quant_research_run_diagnostics");
});

test("R1-20261212: subagent_spawned, after_tool_call, and subagent_ended bind per-call identity without FIFO guessing", async () => {
  let spawnSeq = 0;
  const { calls, hook, llmInputHook, afterToolCallHook, subagentSpawnedHook, subagentEndedHook, registerAgain } = harness({
    apiId: PLUGIN_ID,
    apiVersion: "1.0.3",
    respond: (call) => {
      if (call.url.endsWith("/authorize") && call.body.tool === "sessions_spawn") {
        spawnSeq += 1;
        const tok = `ptsp-unit0000000${spawnSeq}`;
        const rawLbl = typeof call.body.params?.label === "string" ? call.body.params.label.trim() : "";
        const spawnLabel = rawLbl ? `${rawLbl} [pantheon_spawn:${tok}]` : `[pantheon_spawn:${tok}]`;
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha",
            purpose: "daily_cycle",
            parent_run_ref: "ptr-parent-1",
            child_run_id: call.body.tool_call_id,
            child_agent_id: "persona-alpha--research-child",
            case_ref: String(call.body.params?.caseRef ?? "case:rt-101"),
            spawn_correlation_token: tok,
            spawn_label: spawnLabel,
            allowed_tools: [...PANTHEON_TOOLS],
            allowed_native_tools: ["tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield"],
            allow_native_read: true,
          },
        };
      }
      if (call.url.endsWith("/child-announce")) {
        if (call.body.requester_session_key === "agent:main:user:unrelated") {
          return { status: 404, body: { error: "refused", reason: "child_delegation_not_found" } };
        }
        return { status: 200, body: { status: "ok" } };
      }
      if (call.url.endsWith("/authorize") && call.body.agent_id === "persona-alpha--research-child") {
        return {
          status: 200,
          body: {
            allowed: true,
            persona_id: "persona-alpha--research-child",
            purpose: "research_child",
            allowed_tools: [TOOL_CAPABILITY_SNAPSHOT],
            allowed_native_tools: ["tool_search", "tool_describe", "tool_call"],
            allow_native_read: false,
          },
        };
      }
      return { status: 403, body: { error: "refused", reason: "tool_outside_profile" } };
    },
  });

  const parentCtx = {
    agentId: "persona-alpha",
    sessionKey: "agent:persona-alpha:openresponses-user:daily-child-1",
    runId: "gw-run-parent-1",
  };
  await llmInputHook(
    { runId: parentCtx.runId, tools: [{ name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0]!.parameters }] },
    parentCtx,
  );

  // 1. Authorize sessions_spawn via before_tool_call -> returns adjusted params with broker-issued per-call label.
  const sp1Res = await hook(
    {
      toolName: "sessions_spawn",
      params: { agentId: "persona-alpha--research-child", task: "Check baseline", caseRef: "case:rt-101", label: "baseline-check" },
      toolCallId: "tc-spawn-1",
    },
    parentCtx,
  );
  assert.equal(sp1Res?.block, undefined);
  assert.equal(sp1Res?.params?.label, "baseline-check [pantheon_spawn:ptsp-unit00000001]");

  // 2. OpenClaw emits subagent_spawned with echoed label (even on a second register() instance).
  const second = registerAgain({ apiId: PLUGIN_ID, apiVersion: "1.0.3" });
  const childSessionKey = "agent:persona-alpha--research-child:subagent:uuid-real-1";
  await second.subagentSpawnedHook(
    {
      runId: "child-real-run-1",
      childSessionKey,
      agentId: "persona-alpha--research-child",
      label: String(sp1Res?.params?.label),
      mode: "run",
    },
    {
      runId: "child-real-run-1",
      childSessionKey,
      requesterSessionKey: parentCtx.sessionKey,
    },
  );
  const spawnPost = calls.find((c) => c.url.endsWith("/child-announce") && c.body.event_type === "subagent_spawned");
  assert.ok(spawnPost, "expected subagent_spawned POST to /child-announce");
  assert.equal(spawnPost!.headers["Authorization"], "Bearer secret-1");
  assert.deepEqual(spawnPost!.body, {
    event_type: "subagent_spawned",
    child_run_id: "child-real-run-1",
    child_session_key: childSessionKey,
    requester_session_key: parentCtx.sessionKey,
    child_agent_id: "persona-alpha--research-child",
    spawn_tool_call_id: "tc-spawn-1",
    spawn_correlation_token: "ptsp-unit00000001",
    parent_run_ref: "ptr-parent-1",
    mode: "run",
    label: "baseline-check [pantheon_spawn:ptsp-unit00000001]",
  });

  // Child session is immediately observed as a persona session even before llm_input, so native read is blocked.
  const childReadBlocked = await hook(
    { toolName: "read", params: { path: "SOUL.md" }, toolCallId: "tc-ch-rd" },
    { agentId: "persona-alpha--research-child", sessionKey: childSessionKey, runId: "child-real-run-1" },
  );
  assert.equal(childReadBlocked?.block, true);

  // 3. OpenClaw emits subagent_ended -> plugin forwards authenticated event_type=subagent_ended to /child-announce.
  await subagentEndedHook(
    {
      targetSessionKey: childSessionKey,
      targetKind: "subagent",
      reason: "subagent-complete",
      runId: "child-real-run-1",
      endedAt: 1733965200000,
      outcome: "ok",
    },
    {
      runId: "child-real-run-1",
      childSessionKey,
      requesterSessionKey: parentCtx.sessionKey,
    },
  );
  const endPost = calls.find((c) => c.url.endsWith("/child-announce") && c.body.event_type === "subagent_ended");
  assert.ok(endPost, "expected subagent_ended POST to /child-announce");
  assert.equal(endPost!.headers["Authorization"], "Bearer secret-1");
  assert.deepEqual(endPost!.body, {
    event_type: "subagent_ended",
    child_run_id: "child-real-run-1",
    child_session_key: childSessionKey,
    requester_session_key: parentCtx.sessionKey,
    outcome: "ok",
    reason: "subagent-complete",
    ended_at: 1733965200000,
  });

  // 4. Failed spawn A -> after_tool_call posts spawn_failed with exact toolCallId & token, then spawn B succeeds
  //    without ever inheriting A's toolCallId!
  const spFailRes = await hook(
    {
      toolName: "sessions_spawn",
      params: { agentId: "persona-alpha--research-child", task: "Will error", caseRef: "case:failed-A", label: "fail-a" },
      toolCallId: "tc-spawn-fail-A",
    },
    parentCtx,
  );
  assert.equal(spFailRes?.params?.label, "fail-a [pantheon_spawn:ptsp-unit00000002]");
  await afterToolCallHook(
    {
      toolName: "sessions_spawn",
      params: spFailRes?.params,
      toolCallId: "tc-spawn-fail-A",
      result: { details: { status: "error", error: "subagent registration rejected" } },
    },
    { agentId: parentCtx.agentId, sessionKey: parentCtx.sessionKey, runId: parentCtx.runId, toolCallId: "tc-spawn-fail-A" },
  );
  const failPost = calls.at(-1);
  assert.equal(failPost?.url.endsWith("/child-announce"), true);
  assert.deepEqual(failPost?.body, {
    event_type: "spawn_failed",
    requester_session_key: parentCtx.sessionKey,
    child_agent_id: "persona-alpha--research-child",
    spawn_tool_call_id: "tc-spawn-fail-A",
    spawn_correlation_token: "ptsp-unit00000002",
    parent_run_ref: "ptr-parent-1",
    label: "fail-a [pantheon_spawn:ptsp-unit00000002]",
    error: "subagent registration rejected",
  });

  // 5. Two concurrent spawns (C and D) with REVERSED subagent_spawned order (D before C), plus a label-less
  //    subagent_spawned proving the plugin NEVER guesses FIFO toolCallId and after_tool_call binds by exact toolCallId.
  const spC = await hook(
    {
      toolName: "sessions_spawn",
      params: { agentId: "persona-alpha--research-child", task: "Task C", caseRef: "case:conc-C", label: "task-c" },
      toolCallId: "tc-spawn-C",
    },
    parentCtx,
  );
  const spD = await hook(
    {
      toolName: "sessions_spawn",
      params: { agentId: "persona-alpha--research-child", task: "Task D", caseRef: "case:conc-D", label: "task-d" },
      toolCallId: "tc-spawn-D",
    },
    parentCtx,
  );
  // D spawns FIRST (reversed order) -> must carry tc-spawn-D & token 4, NOT tc-spawn-C!
  await subagentSpawnedHook(
    {
      runId: "child-run-D",
      childSessionKey: "agent:persona-alpha--research-child:subagent:uuid-D",
      agentId: "persona-alpha--research-child",
      label: String(spD?.params?.label),
      mode: "run",
    },
    {
      runId: "child-run-D",
      childSessionKey: "agent:persona-alpha--research-child:subagent:uuid-D",
      requesterSessionKey: parentCtx.sessionKey,
    },
  );
  assert.equal(calls.at(-1)?.body.spawn_tool_call_id, "tc-spawn-D");
  assert.equal(calls.at(-1)?.body.spawn_correlation_token, "ptsp-unit00000004");

  // Label-less subagent_spawned MUST NOT send any guessed FIFO spawn_tool_call_id!
  await subagentSpawnedHook(
    {
      runId: "child-run-C",
      childSessionKey: "agent:persona-alpha--research-child:subagent:uuid-C",
      agentId: "persona-alpha--research-child",
      mode: "run",
    },
    {
      runId: "child-run-C",
      childSessionKey: "agent:persona-alpha--research-child:subagent:uuid-C",
      requesterSessionKey: parentCtx.sessionKey,
    },
  );
  assert.equal("spawn_tool_call_id" in (calls.at(-1)?.body ?? {}), false);
  assert.equal("spawn_correlation_token" in (calls.at(-1)?.body ?? {}), false);

  // after_tool_call for C carries exact toolCallId + result runId/childSessionKey -> binds tc-spawn-C!
  await afterToolCallHook(
    {
      toolName: "sessions_spawn",
      params: spC?.params,
      toolCallId: "tc-spawn-C",
      result: {
        details: {
          status: "accepted",
          runId: "child-run-C",
          childSessionKey: "agent:persona-alpha--research-child:subagent:uuid-C",
          mode: "run",
        },
      },
    },
    { agentId: parentCtx.agentId, sessionKey: parentCtx.sessionKey, runId: parentCtx.runId, toolCallId: "tc-spawn-C" },
  );
  assert.equal(calls.at(-1)?.body.event_type, "subagent_spawned");
  assert.equal(calls.at(-1)?.body.spawn_tool_call_id, "tc-spawn-C");
  assert.equal(calls.at(-1)?.body.spawn_correlation_token, "ptsp-unit00000003");
  assert.equal(calls.at(-1)?.body.child_run_id, "child-run-C");

  // 6. Missing identity in subagent_spawned / subagent_ended fails closed with 0 broker calls.
  const beforeMissing = calls.length;
  await subagentSpawnedHook({ runId: "r-missing", agentId: "persona-alpha--research-child" }, {});
  await subagentEndedHook({ runId: "r-missing", outcome: "ok" }, {});
  assert.equal(calls.length, beforeMissing);

  // 7. Unrelated / non-persona sessions stay untouched (after_tool_call on main makes 0 broker calls).
  const beforeMainAfter = calls.length;
  await afterToolCallHook(
    {
      toolName: "sessions_spawn",
      params: { agentId: "main" },
      toolCallId: "tc-main-sp",
      result: { details: { status: "error", error: "nope" } },
    },
    { agentId: "main", sessionKey: "agent:main:user:unrelated", runId: "r-m", toolCallId: "tc-main-sp" },
  );
  assert.equal(calls.length, beforeMainAfter);
  await subagentSpawnedHook(
    { runId: "main-child-1", childSessionKey: "agent:main:subagent:1", agentId: "main" },
    { runId: "main-child-1", childSessionKey: "agent:main:subagent:1", requesterSessionKey: "agent:main:user:unrelated" },
  );
  assert.equal(
    await hook({ toolName: "exec", params: {} }, { agentId: "main", sessionKey: "agent:main:user:unrelated", runId: "r-m" }),
    undefined,
  );
});

test("a child's own answer names the artifact sent with its subagent_ended; other answers are ignored", async () => {
  const { calls, llmOutputHook, subagentSpawnedHook, subagentEndedHook } = harness({
    respond: () => ({ status: 200, body: { status: "ok" } }),
  });
  const sum = "a".repeat(64);
  const parent = "agent:persona-alpha:openresponses-user:daily-1";
  const answer = `Checked. artifact_id: \`art-42\`, checksum: ${sum}.`;
  const finish = async (runId: string, texts: string[], spawned = true) => {
    const childSessionKey = `agent:persona-alpha-research-child:subagent:${runId}`;
    const ctx = { runId, childSessionKey, requesterSessionKey: parent };
    if (spawned) {
      await subagentSpawnedHook({ runId, childSessionKey, agentId: "persona-alpha-research-child", label: "x" }, ctx);
    }
    for (const text of texts) {
      await llmOutputHook({ runId, assistantTexts: [text] }, { sessionKey: childSessionKey, runId });
    }
    await subagentEndedHook({ targetSessionKey: childSessionKey, runId, outcome: "ok" }, ctx);
    const { artifact_id, checksum } = calls.at(-1)!.body;
    return [artifact_id, checksum];
  };
  assert.deepEqual(await finish("run-1", [answer]), ["art-42", sum]);
  assert.deepEqual(await finish("run-1", []), ["art-42", sum]); // replay is the same announce
  assert.deepEqual(await finish("run-2", [JSON.stringify({ artifact_id: "art-7", checksum: `sha256:${sum}` })]), ["art-7", `sha256:${sum}`]);
  const none = [undefined, undefined];
  assert.deepEqual(await finish("run-3", [answer, "No artifact."]), none); // only the latest answer counts
  assert.deepEqual(await finish("run-4", [`${answer} artifact_id: art-43`]), none); // two artifacts are ambiguous
  assert.deepEqual(await finish("run-5", ["artifact_id: art-42, checksum: abc"]), none);
  assert.deepEqual(await finish("run-6", [answer], false), none); // not a correlated child
});

test("stdio requires the resolved broker pair and the fixed internal route", async () => {
  const { stdioBrokerConfig } = await import("../src/market_data_mcp.js");
  const env = { PERSONA_TOOL_BROKER_TOKEN: "fixture", PERSONA_TOOL_BROKER_URL_SECRET:
    "http://127.0.0.1:12345/internal/persona-tools/v1" };
  assert.equal(stdioBrokerConfig(env).brokerToken, "fixture");
  for (const invalid of [
    {}, { ...env, PERSONA_TOOL_BROKER_TOKEN: "${PERSONA_TOOL_BROKER_TOKEN}" },
    { ...env, PERSONA_TOOL_BROKER_TOKEN: "__OPENCLAW_REDACTED__" },
    { ...env, PERSONA_TOOL_BROKER_URL_SECRET: "https://foreign.invalid/internal/persona-tools/v1" },
    { ...env, PERSONA_TOOL_BROKER_URL_SECRET: env.PERSONA_TOOL_BROKER_URL_SECRET + "/other" },
  ]) assert.deepEqual(stdioBrokerConfig(invalid), { brokerUrl: "", brokerToken: "" });
});

test("snapshot sends separate local tools/list evidence only for the registered enabled module", async () => {
  const path = fileURLToPath(new URL("../src/market_data_mcp.js", import.meta.url));
  for (const [command, file, approved] of [
    ["node", path, "true"], ["node", "/foreign/market_data_mcp.js", "true"],
    ["node", path, "false"], ["other", path, "true"],
  ] as const) {
    const server = "pantheon-market-data-mcp";
    const gatewayConfig = { mcp: { servers: { [server]: { command, args: [file, "--stdio"], env: {
      PERSONA_MARKET_DATA_MCP_ENABLED: "true", PERSONA_MARKET_DATA_OWNER_APPROVED: approved,
      PERSONAL_SETTING: "must-stay-local",
    } } } } };
    const { calls, hook, factory } = harness({ gatewayConfig, apiId: PLUGIN_ID, apiVersion: "1.0.0" });
    await hook({ toolName: TOOL_CAPABILITY_SNAPSHOT, params: {}, toolCallId: "snapshot" }, HOOK_CTX);
    await factory(HOOK_CTX).find((t: any) => t.name === TOOL_CAPABILITY_SNAPSHOT).execute("snapshot", {});
    const runtime = calls[1]!.body.plugin_runtime;
    assert.ok(!JSON.stringify(runtime).includes("must-stay-local"));
    assert.ok(!runtime.tools.some((t: any) => t.name === "market_data_get_snapshot"));
    if (file !== path || approved !== "true" || command !== "node") {
      assert.deepEqual(runtime.mcp_registrations, []);
      continue;
    }
    assert.equal(runtime.mcp_registrations.length, 1);
    const [tool] = runtime.mcp_registrations;
    assert.equal(tool.name, "market_data_get_snapshot");
    assert.equal(tool.server_id, server);
    assert.equal(tool.version, "1.0.0");
    assert.equal(tool.schema_digest, computeSchemaDigest(tool.parameters));
  }
});
