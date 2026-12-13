# OpenClaw Integration — Governance Mapping

Last updated: 2026-07-21
Owner: BP5-OSS-001 (Codex)
Reviewer: Claude
Status: governed baseline locked — bumped to 2026.7.1
Related: `OPENCLAW_RUNTIME_CONTRACT.md`, `OC-001`, `OC-002`, `OC-003`

## 1. Purpose

This document defines how the pinned OpenClaw runtime baseline is governed by Pantheon's internal policy framework.

Pinned baseline:

- Git tag: `v2026.7.1`
- Commit: `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`
- Runtime image: `ghcr.io/openclaw/openclaw:2026.7.1`

OpenClaw remains an **external runtime substrate**. Pantheon never delegates governance authority to it.

## 2. Governance Principle

> **OpenClaw provides runtime capability. Pantheon provides governance authority.**

Every action that flows through OpenClaw must first pass through Pantheon's:

- permission model (`OC-001`)
- workflow orchestration (`OC-002`)
- `StrategySpec` normalization (`OC-003`)
- promotion gate (`REG-002`)

## 3. Permission Governance (OC-001 Alignment)

### 3.1 Deny-First Model

OpenClaw's native tool / skill resolution is wrapped by Pantheon's deny-first permission contract:

```text
Pantheon request
  -> Router (P4-001)
  -> Permission evaluator (OC-001)
  -> If denied: reject before the adapter calls OpenClaw
  -> If allowed: forward to openclaw-gateway-adapter
  -> OpenClaw runtime executes only within that filtered capability set
```

### 3.2 Mandatory Deny Rules

The following are always denied regardless of any upstream capability:

| Rule | Rationale |
|---|---|
| direct LEAN calls from OpenClaw tools | live execution must remain `registry -> signal -> LEAN`, never `OpenClaw -> LEAN` |
| paper/backtest-only tools in live context | promotion state must be checked before execution surfaces change |
| cross-persona tool invocation without consult routing | persona isolation boundary |
| unaudited tool calls | all invocations must emit telemetry events |
| secret / credential access outside persona auth profile | no implicit credential sharing |
| file system access outside the persona workspace | workspace isolation requirement |

### 3.3 Approval Hooks

Tools with `effect: "allow_with_approval"` require:

1. human or policy approval
2. an audit record in the feedback / approval store
3. a session-scoped approval token rather than a global runtime grant

## 4. Workflow Governance (OC-002 Alignment)

### 4.1 Baseline Rule

During `BP5-OSS-001`, workflow governance is locked conceptually but not yet implemented end-to-end against a live adapter.

That means:

- fixture-driven normalization is allowed for smoke validation
- real runtime-triggered workflow execution is deferred to `BP5-OSS-002`

### 4.2 Cron / Workflow Mapping

| Pantheon workflow | OpenClaw mechanism | Governance constraint |
|---|---|---|
| `ingest` | research task / agent turn | output must normalize into a governed handoff |
| `review` | review / audit session | output must become an `approval_request` candidate |
| `retrain` | trainer session | output must become a registry submission candidate |
| `deploy` | adapter-mediated workflow trigger | must pass through promotion gates before runtime effects |

### 4.3 Workflow Input / Output Contract

Every governed workflow path must:

1. receive a Pantheon-governed input payload
2. produce an output that validates against Pantheon schema
3. emit audit events for started / completed / failed lifecycle stages

## 5. StrategySpec Normalization (OC-003 Alignment)

### 5.1 Normalization Pipeline

```text
OpenClaw runtime output or smoke fixture
  -> openclaw-gateway-adapter captures raw payload
  -> normalize into StrategySpec + WorkflowHandoff
  -> validate against canonical schemas
  -> attach governance metadata
  -> submit downstream to registry / approval paths
```

### 5.2 Governance Metadata Attachment

Every normalization produces two canonical artifacts:

1. `StrategySpec`
2. `WorkflowHandoff`

`StrategySpec` carries only its own `governance` and `provenance`.

`WorkflowHandoff` carries:

- `registry_hints`
- `governance_context`
- handoff-level `provenance`

Those fields stay on the handoff envelope rather than leaking into the spec itself.

## 6. Error Governance

### 6.1 Error Escalation Ladder

| Error layer | Pantheon response |
|---|---|
| known typed errors | map to the internal error domain, retry only when safe |
| transport / system errors | backoff, alert, and trip circuit breakers if persistent |
| `unknown_upstream_error` | isolate, degrade, escalate |

### 6.2 Unknown Error Governance Chain

When OpenClaw produces an `unknown_upstream_error`:

1. record the full envelope in telemetry
2. mark the affected session as degraded
3. trip the circuit breaker when the threshold is reached
4. open an incident if the pattern persists
5. never let that failure path directly affect LEAN live execution

### 6.3 Kill-Switch Independence

> **The kill-switch fast path must never depend on OpenClaw availability.**

Kill-switch flows through `runtime-manager` directly and bypasses OpenClaw entirely.

## 7. Audit and Telemetry

All events listed in `OPENCLAW_RUNTIME_CONTRACT.md` section 11 must be:

- emitted by the adapter
- written to Pantheon's telemetry / audit store
- queryable by `persona_id`, `session_id`, and time range
- retained under Pantheon's retention policy

OpenClaw internal diagnostics remain upstream diagnostics. Pantheon only treats the adapter-emitted governance events as canonical telemetry.

## 8. Upgrade Governance

When the pinned OpenClaw version changes:

1. re-run `scripts/openclaw-smoke-test.sh`
2. confirm the deny rules still dominate any new upstream capability
3. confirm canonical normalization still validates against current schemas
4. obtain reviewer approval before changing the governed pin
5. record the change in `ai-activity-log.jsonl`

## 9. Pin Bump Record

### 2026-06-16: `v2026.4.7` → `v2026.6.6` (OPENCLAW-GOVERNED-BUMP-2026-6-6)

**Reason for bump:** `v2026.4.7` only supports a localhost-callback paste-back OAuth flow for OpenAI/Codex accounts, which is unusable on headless VMs. `v2026.6.6` adds `openclaw models auth login --provider openai --device-code` (ChatGPT device-code flow), enabling headless subscription-account binding with zero API keys.

**Auth mode change:** Subscription OAuth via device-code flow (`openai/oauth`); no `OPENAI_API_KEY` required or used. The `openclaw-gateway` service in `docker-compose.yml` carries no `OPENAI_API_KEY` env entry (the field is absent — not merely blank).

**Model ref change:** `v2026.6.6` uses `openai/gpt-5.5` with `plugins.entries.codex.enabled=true`; the legacy `openai-codex/*` namespace is deprecated upstream. `openclaw doctor --fix` migrates existing config automatically.

**`~/.codex` removal:** The `v2026.4.7` onboarding attempted to import `~/.codex` on container startup. `v2026.6.6` removes this import; the env vars `PANTHEON_ASSISTANT_CODEX_HOST_HOME` / `PANTHEON_ASSISTANT_CODEX_CONTAINER_HOME` in `docker-compose.yml` are preserved for backwards-compat volume mounts but are no longer read by OpenClaw itself.

**Smoke gates:** `bash scripts/openclaw-smoke-test.sh` and `bash scripts/openclaw-gateway-adapter-smoke.sh` rerun against `ghcr.io/openclaw/openclaw:2026.6.6`; results recorded in `integrations/openclaw/evidence_pack.md §7`.

**Deny rules:** All deny rules in §3.2 remain unchanged; the bump does not relax any capability boundary.

### 2026-06-16: Pantheon-derived gateway image + Claude CLI (multi-model persona routing)

**What:** The `openclaw-gateway` runtime artifact is no longer the bare upstream image; it is a **Pantheon-derived image** built from `integrations/openclaw/gateway/Dockerfile` = `FROM ghcr.io/openclaw/openclaw:2026.6.6` + the Claude Code CLI (`@anthropic-ai/claude-code`, version-aligned with the adapter Dockerfile) layered on top. The governed **upstream pin (tag `v2026.6.6` / commit `8c802aa683510c7f7503597b54c3021733245e59`) is unchanged** — this only layers a CLI on top.

**Reason:** OpenClaw's `claude-cli` agent runtime spawns `claude -p` **inside the gateway container**, so the `claude` binary must live there (the adapter image carrying claude does not help the gateway). Baking it in makes Claude CLI reuse stable across container recreate; ephemeral `npm i -g` in the running container is wiped on every full redeploy. This enables **multi-model persona routing** — e.g. debate personas split across `openai/gpt-5.5` (Codex OAuth) and `anthropic/claude-*` (Claude CLI), each on subscription auth with zero API keys.

**Auth:** Claude side uses Claude CLI subscription login (`claude auth login`, one-time interactive), persisted on the `openclaw-data` volume via `CLAUDE_CONFIG_DIR=/home/node/.openclaw/claude-cli`. No `ANTHROPIC_API_KEY`. **Billing caveat:** per Anthropic policy effective 2026-06-15, subscription `claude -p` usage draws from the account's monthly Agent SDK credit. Anthropic can change Claude Code billing/rate-limits without an OpenClaw release; for shared production automation an Anthropic API key is the predictable path.

**Capability boundary:** unchanged. Layering a CLI does not relax any deny rule; the claude-cli runtime is subject to the same OC-001 deny-first filtering and OC-002 job governance as any model route.

### 2026-06-17: OpenClaw CLI baked into the gateway-adapter image (assistant `openclaw` provider)

**What:** `services/openclaw-gateway-adapter/Dockerfile` now multi-stage-copies the OpenClaw CLI runtime (`/app` + its Node 24) from `FROM ghcr.io/openclaw/openclaw:2026.6.6 AS openclaw_cli` into the adapter image, exposing an `openclaw` wrapper on PATH. The governed **upstream pin (tag `v2026.6.6` / commit `8c802aa683510c7f7503597b54c3021733245e59`) is unchanged**; this reuses the same pin the gateway image already carries.

**Reason:** the assistant `openclaw` provider (`assistant_openclaw_provider.py`, OPENCLAW-AGENT-TURN-LIVE-FIX) shells out to `openclaw agent --url ws://openclaw-gateway:18789 --token … --agent main` as a remote WS-RPC client, but the adapter image had no `openclaw` binary — so every Management-AI turn degraded with `OPENCLAW_BINARY_NOT_FOUND` while unit tests (which mock the CLI) and the skip-when-absent pytest live smoke stayed green. OpenClaw is not on npm, so it cannot be `npm i -g`'d like codex/claude; it must be copied from the governed image.

**Lockstep requirement:** the adapter Dockerfile `FROM` tag MUST be bumped together with `integrations/openclaw/gateway/Dockerfile` and the pin in `OSS_INTEGRATION_CHECKLIST.md` / this file's §1. The Node 24 runtime is isolated under `/opt/openclaw` so it does not shadow the apt Node 20 used by the codex/claude CLIs.

**Gate added:** `scripts/openclaw-assistant-openclaw-live-smoke.sh` drives a real agent turn against a deployed adapter and FAILS (non-skip) on degradation — the live evidence layer the prior change lacked. `compose` also now passes `OPENCLAW_GATEWAY_TOKEN` / `OPENCLAW_AGENT_ID` to the adapter (previously absent, a second latent degrade-cause).

**Capability boundary:** unchanged. The adapter CLI is a remote client of the gateway; model auth stays on the gateway side, and all turns remain subject to OC-001 deny-first filtering.

### 2026-06-19: bump v2026.6.6 → v2026.6.8 + enable OpenAI-compatible /v1/responses (streaming Management AI)

**What:** governed upstream pin bumped to `openclaw/openclaw` tag `v2026.6.8` / commit `844f405ac1be805d5c598922a37254f12ab6d765`. The Pantheon-derived gateway image (`integrations/openclaw/gateway/Dockerfile`) and the adapter's `openclaw_cli` stage (`services/openclaw-gateway-adapter/Dockerfile`) both move their `FROM` to `ghcr.io/openclaw/openclaw:2026.6.8`; `docker-compose.yml` image tag → `pantheon-openclaw-gateway:2026.6.8`.

**Reason:** 2026.6.6 exposes the agent ONLY via the WS `openclaw agent` protocol; the adapter shells out a fresh CLI per turn (one-shot, no token streaming, ~17-73s with no first-token feedback). **2026.6.8 ships the OpenAI-compatible HTTP endpoints — `POST /v1/responses` (OpenResponses) and `/v1/chat/completions`** — which execute as a **normal Gateway agent run (same codepath as `openclaw agent`)**, so workspace/MEMORY.md/persona/tools are preserved, AND support **SSE streaming** (`stream:true` → `text/event-stream`, OpenAI Responses events). This unblocks moving Management AI to a persistent, token-streamed, warm-session HTTP path (ChatGPT-like first-token latency) without losing the agent. Verified on a throwaway 2026.6.8 container: `/v1/responses` streams `response.created`/`response.in_progress`/`response.output_item.added` events through `model:"openclaw/main"`.

**Enablement:** these endpoints are **disabled by default**; enabled via gateway config `gateway.http.endpoints.responses.enabled=true` (persisted on the `openclaw-data` volume, alongside `gateway.mode=local` + `gateway.auth.token`). Auth = the shared gateway bearer (`pantheon-local-token`) = full operator access (per upstream SECURITY.md; not a scoped surface). See the OpenResponses runbook and `pantheon-openclaw-responses-streaming`.

**Config migration:** `openclaw doctor --fix` migrates the volume config across the minor bump (same as the 6.4.7→6.6 bump). `~/.codex` import remains removed.

**Capability boundary:** unchanged. `/v1/responses` is an operator-auth agent-run surface; it does NOT relax OC-001 deny-first tool filtering, OC-002 job governance, or open broker/paper/canary/live/capital-binding — those stay fail-closed.

### 2026-07-21: bump v2026.6.8 → v2026.7.1 + official five-route model pool

**What:** the governed upstream pin moves to stable tag `v2026.7.1`, commit
`2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`, and multi-arch image digest
`sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c`.
The derived gateway installs Claude Code `2.1.216` and Gemini CLI `0.51.0`.
Root deploys atomically register two Codex, two Claude, and one Gemini model
route without storing provider credentials in the repository.

**Why:** 2026.7.1 makes multiple named OpenAI/Codex OAuth profiles first-class
(`--profile-id`, auth ordering, `/model ...@profileId`) and rotates profiles
when Codex reports a usage-limit reset. It also provides the canonical
`google/*` model plus `google-gemini-cli` runtime path and improves CLI session
identity, fallback, provider diagnostics, and Gateway recovery. These are the
upstream mechanisms required for Pantheon's shared multi-provider pool.

**Credential boundary:** model routes and credentials are different layers.
The repo owns only the five route declarations. OpenClaw's persistent agent
auth store owns OAuth profiles. Two Codex model routes may use one login or
named logins; both Claude model routes reuse the authenticated Claude CLI home;
Gemini uses its own CLI OAuth. No token or refresh credential is committed.

**Compatibility evidence:** the official amd64 image was pulled and executed;
`OpenClaw 2026.7.1`, Node 24, `/app/openclaw.mjs`, `models auth login
--profile-id`, and the existing Gateway CLI surface all passed before the repo
pin changed. The regular baseline smoke, derived-image build, config validation,
strict deployment, and live Management AI smoke remain required merge/deploy
gates.

## 10. Relationship to Other Governance Documents

| Document | Relationship |
|---|---|
| `OPENCLAW_RUNTIME_CONTRACT.md` | defines the runtime boundary; this file adds the governance overlay |
| `OC-001` | deny-first capability filtering |
| `OC-002` | workflow ownership and job governance |
| `OC-003` | canonical `StrategySpec` and `WorkflowHandoff` boundary |
| `REG-002` | promotion gate for any OpenClaw-originating artifact |
| `PAPER_CANARY_LIVE_POLICY.md` | OpenClaw has no authority to mutate deployment stage directly |

## Memory-index LLM bridge

The adapter's `POST /internal/memory-llm/v1/chat/completions` is not a new
privileged route: it is disabled by default, authenticated by its own internal
token (not the gateway token, which never reaches Hindsight), runs only the
deny-all `memory-index` agent, rejects tools and streaming, re-verifies the
agent's native-tool policy on every call, and logs usage without content.
Hindsight stays a rebuildable index reachable only by the memory service.

## Persona tool broker (design H9 / H10)

Persona agents read memory and submit proposals only through three brokered
tools registered by the `pantheon-persona-tools` gateway plugin
(`integrations/openclaw/plugins/pantheon-persona-tools`, built into the gateway
image): `persona_memory_recall`, `persona_mental_model_read` and
`persona_proposal_submit`. There is no reflect tool; the persona reasons itself.

- **Plugin** holds only the broker secret (`PERSONA_TOOL_BROKER_TOKEN`, stored as
  an unresolved env reference in plugin config). It holds no memory or
  persona-service credential and no Hindsight or write path. Its
  `before_tool_call` hook asks the broker to authorize every Pantheon tool call
  and blocks on refusal, handler error or timeout; `execute()` only runs for a
  call the hook authorized and forwards the host-provided agent id, run id and
  session key (never model-supplied identity).
- **Broker** (`services/openclaw-gateway-adapter/persona_tool_broker.py`, routes
  `/internal/persona-tools/v1/{authorize,call}`, off unless
  `PERSONA_TOOL_BROKER_ENABLED`) resolves the agent id through the persona agent
  registry (`agents.list`; the agent's tool profile must equal the governed
  persona profile), checks the profile deny-first, reaches memory-svc only for
  that persona's own bank or the tenant facts bank (separate calls), returns only
  that persona's standing-question answers, validates and records proposals
  without applying them, enforces per-run call limits and records every call
  (persona, run id, parameter digest, canonical ids, outcome) as telemetry and in
  a per-run record readable at `GET /api/openclaw-adapter/agents/persona-tools/runs/{run_ref}`.
- **Run registration**: a run must be registered with its purpose
  (`daily_cycle` or `panel_interpretation`) before dispatch through
  `POST /api/openclaw-adapter/agents/persona-tools/runs` (adapter service token),
  using the gateway session identity the dispatch will use. Calls from an
  unregistered run are refused. A `panel_interpretation` run is a pre-meeting
  read: recall is limited to that persona's `scope:committee` entries and the
  facts bank, and the standing-question and proposal tools are refused. Meeting
  participants still have no tools.
- **Profile**: persona agents allow by name exactly `read`,
  `persona_proposal_submit`, `persona_memory_recall`, `persona_mental_model_read`
  and keep every existing deny (`assert_persona_agent_tool_profile`).
- The registry lookup is cached for `PERSONA_TOOL_BROKER_REGISTRY_TTL_SECONDS`
  (default 10s); the per-call limits are coordinator proposals
  (`PERSONA_TOOL_BROKER_MAX_<TOOL>_PER_RUN`).

### 2026-11-18: OpenAI API key route added (OPENCLAW-OPENAI-API-KEY-ROUTE-TWO-KEYS-R2-20261118)

**Operator decision (2026-11-18):** add an OpenAI API key route for `gpt-6.2-sol` so the model chain survives one provider refusing. This amends the 2026-06-16 entry above ("subscription OAuth only; no `OPENAI_API_KEY`") for this route only.

- **Billing:** this route is billed **per token** against two OpenAI API keys (two different organizations/projects, independent quotas). The subscription route (`openai/*`, codex plugin, OAuth profile `openai:pantheon-dev`) is unchanged and stays subscription-billed.
- **Providers:** `openai-api` (key 1) and `openai-api-2` (key 2), refs `openai-api/gpt-6.2-sol` and `openai-api-2/gpt-6.2-sol`; the built-in `openai` provider is never overridden. Key 2 backs key 1 up through model-level fallback in the chain.
- **Chain position:** directly after the Anthropic API entry and before the subscription entries (`openai/gpt-5.6-sol`, `openai/gpt-5.5`, order kept).
- **Credentials:** GitHub dev environment secrets `DEV_OPENCLAW_OPENAI_API_KEY` and `DEV_OPENCLAW_OPENAI_API_KEY_2` reach the gateway container only as `OPENCLAW_API_ROUTE_KEY_1` / `OPENCLAW_API_ROUTE_KEY_2`, referenced from `models.providers.<id>.apiKey` as env SecretRefs. They are never `OPENAI_API_KEY` or `CODEX_API_KEY` (read ambiently by the gateway, its OpenAI plugin and bundled CLIs, which would move the subscription route to per-token billing). No key value is written to the volume, repo, log or artifact; no stored auth profile. A missing or empty secret drops that provider and its default-chain refs; the gateway still starts.
- **Replaces** the stored `api_key` profiles of the temporary live repair (2026-11-18 14:14Z–14:16Z).

### 2026-12-09: Two Anthropic API routes and Opus 5.5 default chain (OPENCLAW-ANTHROPIC-TWO-KEYS-OPUS55-CHAIN-20261209)

- **Providers:** `anthropic-api` (`OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1`) and `anthropic-api-2` (`OPENCLAW_ANTHROPIC_API_ROUTE_KEY_2`), Gateway-native `anthropic-messages` at `https://api.anthropic.com`; mirrors the OpenAI route design (PR #7594).
- **Chain:** `anthropic-api/claude-opus-5-5`, `anthropic-api-2/claude-opus-5-5`, `openai-api/gpt-6.2-sol`, `openai-api-2/gpt-6.2-sol`, `openai/gpt-5.6-sol`; `openai/gpt-5.5` dropped.
- **Secrets:** `DEV_OPENCLAW_ANTHROPIC_API_KEY_2` (secret) and `DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2` (var); env SecretRefs only, workspace id as per-route literal header, deploy logs `_configured=true|false` only. No new jobs, daemons, tables or writers; no credential written to disk.

### 2026-12-10: keyRef auth profile per API route (OPENCLAW-API-ROUTE-BILLING-COOLDOWN-PROFILES-20261210)

Gateway 2026.7.1 records billing cooldown per auth profile, and the four API
routes had none, so exhausted accounts were retried first on every call. The
configure step now registers one `api_key` profile per present route
(`<provider>:pantheon-env`) holding only an env `keyRef` (no key value in argv,
logs, store or repo), via the public plugin SDK `provider-auth`. Billing backoff
is `auth.cooldowns.billingBackoffHours` (default 5 h, max 24 h). The env keyRef
profile reads the same deployed secret as the provider `apiKey` SecretRef, so it
cannot shadow it. Runtime budget: 0 new jobs, daemons, tables or writers beyond
one profile row per route in the existing agent auth store. See
`model-pool-and-persona-routing.md`.
