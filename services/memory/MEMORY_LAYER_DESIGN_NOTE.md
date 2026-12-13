# Pantheon Memory Layer Design Note

**Task:** BG-004
**Phase:** Blueprint Gap P2
**Owner:** Claude
**Reviewer:** Codex
**Status:** review_ready
**Date:** 2026-04-13

---

## 1. Purpose

This design note formalises the Memory & Knowledge Plane, one of the eight canonical planes defined in the Pantheon blueprint.

The goal is to close GAP-04 from `Pantheon_Blueprint_Gap_Review_v1.md`:

> "Memory & Knowledge Plane 目前偏 registry / lineage，persona memory 與 institutional memory 不夠完整"

This document defines:
- The two primary memory object types
- Read/write authority model
- Write-back triggers (which platform events cause memory to be written)
- Retrieval contract (how sessions query memory)
- A worked example: postmortem → institutional memory → later research reuse

---

## 2. Memory Object Types

The Pantheon blueprint requires four memory kinds: episodic, semantic, persona memory, and shared institutional memory. These are represented by two first-class objects in the Memory Plane.

### 2.1 PersonaMemory

**Schema:** `services/memory/persona_memory.schema.json`

A PersonaMemory entry is **private to one persona**. It accumulates knowledge that is specific to how that persona has behaved, what it has learned, and what preferences have been confirmed by operators.

Key fields:
| Field | Role |
|---|---|
| `persona_id` | Hard scope: all access checks start here |
| `memory_type` | `episodic / semantic / preference / strategy_lesson / risk_observation / consultation_outcome` |
| `content.summary` | Human-readable; used as retrieval surface |
| `content.structured_payload` | Machine-readable (type-specific) |
| `source_event_type` | Which platform event triggered the write |
| `source_event_id` | Traceable back to the originating event record |
| `write_authority` | Service that wrote the entry (whitelist enforced) |
| `relevance_scope` | `persona_private` or `persona_and_committee` |
| `reuse_count` | Incremented by retrieval facade; used for ranking |
| `superseded_by` | Lineage chain if a lesson was updated |

### 2.2 InstitutionalMemoryEntry

**Schema:** `services/memory/institutional_memory_entry.schema.json`

An InstitutionalMemoryEntry is **system-wide** (or scoped to a strategy family or instrument class). It captures lessons and patterns that should be available to all personas, research sessions, and committee sessions.

Key fields:
| Field | Role |
|---|---|
| `knowledge_type` | `incident_lesson / regime_pattern / policy_precedent / research_finding / evolution_rationale / cross_persona_observation` |
| `content.headline` | One-sentence retrieval surface |
| `content.body` | Full narrative |
| `scope` | `system_wide / strategy_family / instrument_class` |
| `scope_filter` | Specific value when scope is not system_wide |
| `contributing_persona_ids` | Traceable to the personas whose outcomes generated this knowledge |
| `write_authority` | Service whitelist |
| `reuse_count` | Incremented by retrieval facade; used for ranking |

---

## 3. Read/Write Authority Model

### 3.1 Write Authority

Only designated services may write to either memory store. No session (interactive or research) may write directly.

| Service | Can Write PersonaMemory | Can Write InstitutionalMemory |
|---|---|---|
| `persona-memory-svc` | Yes (all types) | No |
| `incident-svc` | Yes (`strategy_lesson`) | Yes (`incident_lesson`) |
| `evolution-svc` | Yes (`strategy_lesson`) | Yes (`evolution_rationale`) |
| `trainer-svc` | Yes (`episodic`, `semantic`) | No |
| `consultation-svc` | Yes (`consultation_outcome`) | Yes (`cross_persona_observation`) |
| `research-svc` | Yes (`strategy_lesson`) | Yes (`research_finding`) |
| `persona-svc` | Yes (`strategy_lesson`: pool outcomes, harness experiences) | Yes (`cross_persona_observation`) |
| `governance-svc` | No | Yes (`policy_precedent`, `regime_pattern`) |

**Why this restriction:** Memory entries constitute a knowledge truth source. Allowing direct session writes would create unaudited mutation paths. All writes must go through a service that owns the triggering lifecycle event.

### 3.2 Read Authority

| Reader | PersonaMemory (own persona) | PersonaMemory (other persona) | InstitutionalMemory |
|---|---|---|---|
| Persona session (own persona_id) | Yes | No | Yes (scope-filtered) |
| Research session (own persona_id) | Yes | No | Yes |
| Committee/consult session | Yes, if `relevance_scope=persona_and_committee` | No | Yes |
| Operator (via BFF) | Yes, read-only summary | No | Yes |
| Trainer session | Yes (own persona_id) | No | Yes |
| Audit/replay session | Yes (frozen snapshot) | No | Yes (frozen snapshot) |

---

## 4. Write-Back Pipeline

Write-back is the process by which platform lifecycle events cause new memory entries to be created. The pipeline is event-driven: each service that owns a lifecycle event publishes a memory write request to `persona-memory-svc` or the institutional index after the event reaches a terminal/published state.

### 4.1 Write-Back Triggers

| Platform Event | Event Field | Memory Write |
|---|---|---|
| `SessionPersona` reaches `terminated` (normal end) | `session_id`, `persona_id` | PersonaMemory `episodic` — session outcome summary |
| `Postmortem` reaches `published` status | `postmortem_id`, `incident_id`, `persona_id` (via binding) | PersonaMemory `strategy_lesson` + InstitutionalMemory `incident_lesson` |
| `EvolutionDecision` reaches `executed` with a terminal result and outcome summary | `evolution_decision_id`, affected `persona_id` | PersonaMemory `strategy_lesson` + InstitutionalMemory `evolution_rationale` |
| Consultation session closes | `session_id`, `persona_id` | PersonaMemory `consultation_outcome`; InstitutionalMemory `cross_persona_observation` (if committee scope) |
| Trainer epoch completes | epoch metadata | PersonaMemory `episodic` + `semantic` |
| Operator confirms preference | operator feedback event | PersonaMemory `preference` |
| Research task reaches `done` | `task_id`, `persona_id` | PersonaMemory `strategy_lesson` + InstitutionalMemory `research_finding` |
| Pool admit/remove/re-weight finishes | `pool_outcome`, source event id, owning persona, reason/evidence | PersonaMemory `strategy_lesson` + InstitutionalMemory `cross_persona_observation` |
| Harness observation window finishes | `harness_experience`, source event id, owning persona, cue/lesson/outcome/evidence | PersonaMemory `strategy_lesson` + InstitutionalMemory `cross_persona_observation` |

### 4.1.1 Deployed writeback wiring

`learning-feedback-bridge` polls the Evolution and Postmortem owner APIs every
30 seconds. Evolution reads carry the existing service bearer and tenant header.
Only terminal executed decisions with an outcome and published postmortems are
written. When a published postmortem (or decision) carries a
`persona_capital_binding_id`, the bridge resolves the real Persona owner through
the existing Capital binding owner route (`GET /api/bindings/{binding_id}`)
using the existing read-only Capital reader credential
(`PANTHEON_CAPITAL_AUTH_TOKEN` / `_FILE`, `DEPLOYMENT_CAPITAL_SERVICE_TOKEN` /
`_FILE`, or `AUTO_CONSUMER_CAPITAL_TOKEN` / `_FILE`) and tenant header; it never
derives a persona ID by stripping `pcb-` and fails closed on missing credentials,
lookup failures, or mismatched binding, tenant, capital pool, or claimed persona.
Source or attribution failures are reported, never replaced with invented
events. Local-file fallback is available only when explicitly supplied by a caller;
the deployed worker reads owner APIs and does not sync OpenClaw workspaces.

Executed `EvolutionDecision` (`DecisionResponse`) payloads serialize
`persona_capital_binding_id` inside `metadata` rather than at the top level.
Whenever `persona_capital_binding_id` is present in either top-level or
`metadata`, `learning-feedback-bridge` resolves and verifies it through
Capital `GET /api/bindings/{binding_id}` while enforcing non-empty same-tenant
`tenant_id`, consistent `capital_pool_id`, and any claimed `persona_id`
(top-level, `metadata.persona_id`, or `metadata.pool_member.persona_id`);
malformed, conflicting, cross-tenant, or metadata-only-owner payloads fail
closed with retryable errors and never strip or guess from `pcb-`. The direct
legacy top-level `persona_id` path (without a Capital GET) applies only when no
`persona_capital_binding_id` is present anywhere. In all attribution paths
(including Capital binding responses before comparison and caching), raw control
characters (`< 0x20` or `0x7f`) and leading/trailing whitespace on identifiers
are rejected rather than trimmed, supplied and returned binding IDs reject any
whitespace and explicit empty strings (`""`, distinct from absent/`None` legacy
bindings), and non-object `metadata.pool_member` values fail closed with
retryable errors and zero writes.

**Runtime budget (`learning-feedback-bridge` Capital binding resolution).**
The worker retains its existing 30 s poll cadence (`<= 2,880` ticks/day) with zero
new scheduled jobs, volumes, or persistent writers. Within a single tick, a
function-local `binding_cache` keyed by `(tenant_id, binding_id)` deduplicates
successful validated Capital lookups (`~698 B` JSON / `~2.9 KiB` Python heap per
entry) and is discarded on tick return (0 bytes retained across ticks). For `D`
distinct valid `(tenant_id, binding_id)` pairs referenced by active executed
decisions and published postmortems, Capital receives `D` read-only GETs per tick
(`<= D * 2,880` GETs/day: e.g., `D = 4` active hosted paper bindings -> `<= 11,520`
GETs/day, `~11.6 KiB` per-tick cache; `D = 20` historical-accumulation assumption
-> `<= 57,600` GETs/day, `~58.0 KiB` cache). Missing/unreadable credentials fail
locally (`0` HTTP GETs); failed Capital HTTP/validation lookups are not cached
and retry on every record and every 30 s tick (`K` GETs/tick for `K` failing
records, 5 s timeout). Incremental persistent storage is `0 bytes/day` (Capital
`GET /api/bindings/{binding_id}` is read-only; token volume is mounted `:ro` with
`<= 16,384 B` file validation; Memory writeback idempotency writes `0` rows on
replay). Container RAM is capped by `DEV_MEM_LIMIT_LEARNING_FEEDBACK_BRIDGE`
(`256m`; measured peak `25 MiB`) and `DEV_MEM_LIMIT_CAPITAL` (`256m`; peak
`66 MiB`), with no hard numeric entry cap in code on `binding_cache` or upstream
list length. Diagnostic output adds `0` bridge log lines when healthy, `1`
`WARNING` (~240 B) per failing record per tick on resolution errors (unthrottled),
and `1` Capital uvicorn access log line (~105 B) per GET. Neither container
declares Docker `logging:` rotation caps in Compose and upstream stores
(`evolution.decisions`, `incident.postmortems`, `capital.persona_capital_bindings`,
`memory.*`) have no verified row/age cap; those existing unbounded sinks remain
tracked under RC3 (`docs/operations/storage-manifest.json`,
`docs/operations/problem-register.md`). Runtime budget delta for executed-decision
`metadata.persona_capital_binding_id` resolution: zero new jobs, writers, or
incremental daily persisted bytes; the per-tick `binding_cache` is shared across
decisions and postmortems (`<= D * 2,880` GETs/day, already within WP4.1);
newly unblocked valid executed decisions write one persona entry and one
institutional entry once (`0` bytes/day on replay), and bridge warnings drop
from `2/tick` to `0/tick` for the two valid hosted executed freeze decisions.

**Historical attribution conflicts.** Receipts written before the Capital owner
resolution can name a different persona than the current authoritative owner.
Memory refuses to replay such a source event with `409
learn_feedback_attribution_conflict` and writes nothing. Either half of the pair
pins the stored sponsor and contributor identities. Other failures keep their existing codes and retry on every
tick. The bridge daemon holds a conflicted record in process memory, keyed by
`(tenant_id, source_event_type, source_event_id)`, with its payload digest. It
re-sends only when the payload changes (source evidence or Capital owner), after
3,600 s, or after a restart. A held record is never counted as processed or
written; it is listed in `pending_conflicts` and `errors`, and logged as pending
on each real attempt. The hold is dropped when a successful listing from its own
source no longer contains that tenant's record (the other source may be down),
or once it is 3,600 s old, when it no longer suppresses anything. The map is not
persisted.

Runtime budget for the hold: no new job, writer or persisted byte. For `K`
conflicted records, Memory POSTs fall from `K * 2,880` to `K * 24` per day (plus
one per payload change or restart), as do the bridge `WARNING` lines (~200 B)
and Memory access-log lines. The map holds one entry (~0.5 KiB) per conflicted
record refused within the last hour; it has no separate numeric cap. Capital GETs
are unchanged.

**Reconciliation is dry run only.** No API or worker repairs a conflict. To
describe one, run `plan_attribution_reconciliation` in the Memory container with
the JSON store backend (the constructors and the function only read). Take the
tenant and owner from the source record and `GET /api/bindings/{binding_id}`;
`summary` and `evidence_refs` are required by validation but not compared. The
call raises, returning no receipt details, without an explicit `tenant_id` or if
any receipt belongs to another tenant.

```python
from pathlib import Path
from services.memory.learn_feedback_writeback import plan_attribution_reconciliation
from services.memory.main import _persona_store_path, _store_path
from services.memory.persona_memory_store import PersonaMemoryStore
from services.memory.institutional_memory_store import InstitutionalMemoryStore

print(plan_attribution_reconciliation(
    {"source_event_type": "postmortem_published", "source_event_id": "<postmortem id>",
     "write_authority": "incident-svc", "tenant_id": "<tenant>",
     "sponsor_persona_id": "<Capital owner>", "contributing_persona_ids": ["<Capital owner>"],
     "summary": "dry run", "evidence_refs": ["dry-run"]},
    persona_store=PersonaMemoryStore(Path(_persona_store_path())),
    institutional_store=InstitutionalMemoryStore(Path(_store_path())),
))
```

A repair is a separate task with its own write authorization. Preconditions:
`repair_candidate` is true (same tenant, exactly one receipt per store, one
intended owner who is also the sponsor, one stored owner per receipt, persona
mismatch); the Capital owner is re-read and equals `intended_persona_ids`; the
receipt ids and `sha256` values still match the reviewed dry run; and both
stores are backed up with recorded hashes while Memory writes are stopped. Such
a repair must preserve the two historical rows outside the active stores, since
a superseded row still pins attribution and the institutional entry id is reused.
It must not edit persona ids in place. Rollback: stop Memory writes and restore
the exact archived rows (or the two backups if nothing else was written since),
removing only the pair created after the repair; verify the recorded hashes.

Rolling back this source change needs no data step: with mixed versions, either
side treats the other's refusal as an ordinary failed delivery.

Research enqueues findings after its existing eligibility/replication gates.
The sponsor comes from the demand/member attribution carried by the task or run;
missing or conflicting attribution records a failure rather than selecting a
default persona. Its service startup owns one periodic outbox consumer in the
same process as the producers, sharing their store and delivery lock. There is
no second process with a stale JSON snapshot. Interrupted `in_flight` deliveries
are replayed on restart. Failed deliveries retain their reason and retry count;
after five attempts they remain in `dead_letter` until explicitly retried through
the existing Research outbox retry route.

Both clients send the existing `PANTHEON_MEMORY_AUTH_TOKEN` bearer, or read
`PANTHEON_MEMORY_AUTH_TOKEN_FILE` at delivery time for rotation. These must be
already issued credentials accepted by Memory's strict JWT configuration; the
worker does not mint credentials or fall back to an operator-shaped string.
For file credentials, the configured path must be mounted in the caller container.
Missing credentials are delivery failures, not unauthenticated requests.
The writeback route binds the verified tenant and requires an authorized writer
role before applying the event/authority whitelist. Retrieval continues through
the existing Governance authorization endpoint; execution never reads memory.

All feedback writers use `/api/memory/writebacks/learn-feedback`, keyed by source
event type/id. Replays return the same stable persona/institutional identifiers;
a retry repairs either missing half of a partially persisted pair. New owner
emitters use `persona-svc` with `pool_outcome`/`harness_experience`, and
`consultation-svc` with `consultation_closed`. Event details such as cue, lesson,
outcome, reason, member, harness version and memo references survive in both
structured payloads. This registration does not implement the separate pool,
harness or consultation lifecycle controllers.

### 4.1.2 Harness experience owner and review

The Persona harness owner now emits `source_event_type=harness_experience`
after its paper observation window. This is an experience event carried by the
existing PersonaMemory `strategy_lesson` and InstitutionalMemory
`cross_persona_observation` types, not a separate memory database. The persona
service is the writer (`persona-svc`); an agent cannot write it directly.

Each event retains the owning tenant/persona, patch and harness version, cue,
lesson, measured outcome (`helped`, `hurt`, `no_effect`, `confounded`), evidence
and confidence. Its body preserves the paired owner facts, trading dates,
criterion and confounders. The event id is stable for tenant/persona/patch;
the existing writeback adapter repairs partial persona/institutional delivery
and preserves the same ids on replay. Source observation facts and pending
delivery intents remain in the Persona aggregate for audit and recovery.

The default observation window is ten distinct owner-reported trading days;
the default component cooldown is seven calendar days after review or rollback.
These are coordinator starting values, frozen in the owner policy rather than
agent-selected thresholds. Unresolved facts leave an explicit failed observation
check. A complete window with unavailable paired measurements or confounders
records `confounded`; it does not claim improvement. Harm creates a rollback
proposal, and the Persona proposal entry point reads and cites relevant prior
experience source events for the changed components, including negative and
confounded experiences. Memory remains the learning retrieval source for sessions;
execution does not read these entries.

Production uses the existing authenticated Learn-feedback endpoint and existing
service credentials. Delivery failure is visible in the harness outbox and
replayed by the owner on observation retry (`HarnessAdoption.deliver` is also
the bounded owner recovery entry point). No new background dispatcher, session
write authority, or credential is introduced. The observation consumer requires
frozen paired book facts in `Observe.harness_observation`; it does not synthesize
that feed when upstream data is unavailable. See
`EVOLUTION_REVIEW_AND_THRESHOLDS.md` §9.3.1 for the paper adoption boundary.

### 4.2 Write-Back Sequence (Postmortem Example)

```
incident-svc                persona-memory-svc          institutional-index
     |                            |                            |
     |-- postmortem.status=published ---|                      |
     |                            |                            |
     |-- WritePersonaMemory(      |                            |
     |     persona_id=...,        |                            |
     |     memory_type=strategy_lesson,                        |
     |     source_event_type=postmortem_published,             |
     |     source_event_id=postmortem_id,                      |
     |     content.summary="lesson text"                       |
     |   ) ---------------------->|                            |
     |                            |-- embed + index ---------->|
     |                            |<-- embedding_ref ----------|
     |                            |-- store PersonaMemory ---->|
     |                            |                            |
     |-- WriteInstitutionalEntry( |                            |
     |     knowledge_type=incident_lesson,                     |
     |     source_event_id=postmortem_id,                      |
     |     scope=system_wide or strategy_family,               |
     |     content.headline="concise lesson",                  |
     |     content.body="full text"                            |
     |   ) -------------------------------------------->      |
     |                            |            embed + store --|
```

---

## 5. Retrieval Contract

Sessions query memory through the **retrieval facade** — a single read-only API that abstracts over both stores. The facade enforces the read authority rules from §3.2 before returning results.

### 5.1 Query Interface

```
GET /memory/retrieve
  ?persona_id=<id>          # required; scopes PersonaMemory access
  &scope=persona|institutional|both   # default: both
  &query=<natural language or tag>
  &knowledge_type=<filter>  # optional; filters InstitutionalMemory knowledge_type
  &memory_type=<filter>     # optional; filters PersonaMemory memory_type
  &limit=<n>                # default: 10
  &session_id=<id>          # required for audit trail
```

Response: ranked list of `PersonaMemory` and/or `InstitutionalMemoryEntry` objects, with `relevance_score` and `source_event_id` for traceability.

Production hardening note (2026-04-30):
- `GET /api/memory/retrieve` is implemented as the shared retrieval-facade entry point for `scope=institutional`, `scope=persona`, and `scope=both`.
- The facade performs a governance AuthZ check before store access. If `PANTHEON_GOVERNANCE_AUTHZ_URL`, `PANTHEON_GOVERNANCE_API_URL`, or `PANTHEON_GOVERNANCE_SERVICE_URL` is not configured, retrieval fails closed with `governance_authz_unconfigured`.
- Authorized institutional and persona hits increment `reuse_count` through their owning stores, preserving the ranking feedback loop.

Persona implementation note (2026-06-09, MPOS-P1-MEM-001):
- `POST /api/memory/persona-entries` and `POST /api/memory/writebacks/persona` accept canonical `PersonaMemory` payloads.
- Persona retrieval requires `persona_id` and governance authorization. Persona-session style actors must also provide a matching `session_persona_id`; operator/admin/reviewer/auditor reads are authorized through governance for a specified `persona_id`.
- Consultation sessions are filtered to `relevance_scope=persona_and_committee`, so private persona memory does not leak into committee contexts.
- `scope=both` merges ranked persona and institutional hits and only writes `reuse_count` for returned hits.

### 5.2 Hindsight memory index (2026-11-14, MEMORY-HINDSIGHT-INDEX-20261113)

Canonical stores stay owner-written and are the only truth. Hindsight is an
internal, rebuildable index reachable only by memory-svc
(`PANTHEON_MEMORY_HINDSIGHT_URL` / `_API_KEY`); no agent holds a credential or a
write path, and execution never reads it. The earlier projection into the search
service is removed (store `_project` hooks, `sync_memory_projection`,
`backfill_memory_index`, `project_*_entry`, `retrieve_*_with_backend`).

**Mirror (H3, H11).** After canonical persistence of every create, supersede,
archive and expiry (both store implementations, including non-HTTP writers) the
store calls `hindsight_index.schedule_mirror` outside the canonical store lock
and commit acknowledgement. One bounded per-`(bank, canonical_id)` FIFO drains in
lifecycle order (`retain` before `invalidate`) across a bounded background worker
pool (`MAX_MIRROR_WORKERS`, queue capacity `MAX_PENDING_MIRRORS`; overflow records
`hindsight_mirror_queue_full` in `DIAGNOSTICS` without blocking canonical writes).
One Hindsight document per canonical id (`document_id` =
canonical id) is retained into the tenant facts bank (institutional) or the
persona interpretation bank (persona); `metadata`, event `timestamp` (=
`written_at`), `context` (= source event type), anchor entities
(`resolve_entities=false`) and tags (`anchor:*`, `scope:*`, `type:*`) are set.
Superseded, archived or expired entries have their memory units invalidated
(reversible soft retire). Failures are retried (3 attempts with backoff), logged
as `memory_mirror_failed` with a reason, kept in bounded diagnostics
(`hindsight_index.DIAGNOSTICS`) and never block or roll back the canonical write.
Usefulness marks and read counters do not change the index.

**Anchors (H4).** One deterministic mapping (`anchors_for`) turns canonical
structured fields and `kind:value` tags into `strategy`, `parent_strategy`,
`family`, `underlying`, `instrument`, `dataset`, `decision` and `regime` anchors.
Entries without an anchor carry `anchor:none` and are counted (`anchor_none`).

**Rebuild (H3).** `python -m services.memory.hindsight_index rebuild` drains
pending mirrors first (aborting with `hindsight_mirror_drain_timeout` and without
dropping banks if the drain fails), drops every bank known to canonical memory,
re-retains each active entry, and drains any mirrors scheduled during rebuild in
lifecycle order after bank repopulation; it is idempotent and reports banks,
retained, skipped inactive, `anchor_none` and failures (exit 1 on failure). It is
a CLI, not a route.

**Retrieve (H6).** `/api/memory/retrieve` recalls each readable bank (facts bank;
only the requested persona's own bank), adding `tag_groups` (`any_strict`) when
the request carries `subject_anchors` (`kind:value`), `scope:committee` for
consultation callers and a `type:` tag when a type filter is given. Observations
map to canonical ids through `source_fact_ids`. Memory then hydrates and
re-authorises every id from the canonical stores (tenant, persona, relevance
scope, active/expiry, filters, anchors), applies `usefulness_score` as the final
re-rank, and reports `retrieval_mode` (`hindsight` or `keyword_fallback`),
`fallback_reason`, per-store `retrieval_details` and `llm_layers`
(`disabled` until the OpenClaw memory-index bridge is configured). Keyword ranking runs only as the explicit
fallback (empty query, `hindsight_unconfigured`, or a transport/HTTP reason).
Wildcard tenants narrow to `default`.

**LLM layers and standing questions (H5, H13).** `POST /api/memory/reflect` was removed
(no caller used it) and nothing replaces it as a route. With the bridge configured, the
deploy sets `PANTHEON_MEMORY_HINDSIGHT_LLM_LAYERS_ENABLED` from `MEMORY_LLM_BRIDGE_ENABLED`
and starts Hindsight's worker. The memory service then switches each bank, before its first
retain, to `retain_extraction_mode=verbatim` and `enable_auto_consolidation=true` (per-bank
config; rebuild re-applies it after the bank drop), and responses report `llm_layers:
enabled`. Unset, nothing is sent: chunks mode, no consolidation, `llm_layers: disabled`.
A bridge refusal (429) only defers Hindsight's own background work; canonical writes and
recall never depend on it, and a failed layer switch is retried and recorded like any
mirror failure.

Persona standing questions are Hindsight mental models in the persona's own bank
(`pq-<key>`), reachable only through two memory-service routes:

* `PUT /api/memory/persona-standing-questions` (verified `persona-svc` JWT, one tenant):
  declares a persona's questions as an idempotent set by key (`key`, `text`, optional
  `anchors`, `memory_types`); keys no longer declared are retired. Each model uses
  `refresh_after_consolidation` with `min_refresh_interval_seconds` from
  `PANTHEON_MEMORY_MENTAL_MODEL_MIN_REFRESH_SECONDS` (default 86400, a coordinator proposal)
  and `exclude_mental_models`, so an answer rests on canonical-derived memories only.
  The persona controller declares them at the start of each daily cycle: one question per
  strategy family in the pool, one for risk lessons, no regime question, no new scheduler.
  Agents hold no route to create or edit them.
* `GET /api/memory/persona-standing-questions`: authorised exactly like persona retrieve;
  returns that persona's answers with `refreshed_at` and citations. Hindsight reports the
  sources of a refresh as unit ids by fact type, so each unit is read back and mapped through
  its `document_id` to a canonical id (one level through `source_memory_ids` for
  observations), then re-validated against the canonical persona store (same tenant and
  persona, active, unexpired). Anything unmapped or unverified is withheld with a reason
  (`citation_unmapped`, `canonical_source_*`, `no_sources_in_scope`, `not_refreshed`).
  Committee-scoped sessions get 403: answers are derived from private interpretations.

Answers exist only in Hindsight as derived data; nothing is written to the canonical stores.

### 5.3 Retrieval Trigger Contexts

| Context | Who calls retrieval | Typical query |
|---|---|---|
| Persona session start | `persona-memory-svc` (automatic) | "recent lessons and preferences for this persona" |
| Research task kickoff | research session | "prior findings relevant to this strategy/instrument" |
| Consultation/committee session | consultation-svc | "cross-persona observations relevant to this decision" |
| Operator review (BFF) | BFF → retrieval facade | "what does this persona remember about X" |
| Trainer epoch | trainer-svc | "semantic and episodic memories for this persona to inform curriculum" |
| Evolution review | evolution-svc | "regime patterns and incident lessons relevant to this persona's evolution" |

---

## 6. Worked Example: Postmortem → Institutional Memory → Research Reuse

### Step 1 — Incident occurs
Persona `LP-001` is involved in a flash-crash drawdown during canary deployment. `IncidentCase INC-2026-042` is raised. `SessionPersona` is quarantined.

### Step 2 — Postmortem published
`incident-svc` publishes `Postmortem PM-2026-042` (status = `published`).

Root cause: "LP-001 held a momentum position through a regime break because its regime-detection signal lagged by 2 bars."

### Step 3 — Write-back fires (dual path)

**PersonaMemory write (LP-001):**
```json
{
  "memory_id": "pm-002-lesson-001",
  "persona_id": "LP-001",
  "memory_type": "strategy_lesson",
  "content": {
    "summary": "Momentum signal lags 2 bars at regime breaks; reduce position sizing during regime-transition windows.",
    "structured_payload": {
      "affected_signal": "momentum_crossover",
      "lag_bars": 2,
      "regime_context": "trending_to_mean_reversion"
    },
    "tags": ["regime_break", "momentum", "position_sizing"]
  },
  "source_event_type": "postmortem_published",
  "source_event_id": "PM-2026-042",
  "written_at": "2026-04-13T09:00:00Z",
  "write_authority": "incident-svc",
  "relevance_scope": "persona_and_committee"
}
```

**InstitutionalMemoryEntry write (system_wide):**
```json
{
  "entry_id": "inst-regime-001",
  "knowledge_type": "incident_lesson",
  "content": {
    "headline": "Momentum strategies must widen position-sizing buffers during regime-transition windows.",
    "body": "Postmortem PM-2026-042 identified a 2-bar lag in regime-detection signals causing a drawdown for LP-001. This pattern is likely to affect any momentum persona operating with similar crossover signals.",
    "tags": ["momentum", "regime_break", "position_sizing"]
  },
  "source_event_type": "postmortem_published",
  "source_event_id": "PM-2026-042",
  "contributing_persona_ids": ["LP-001"],
  "written_at": "2026-04-13T09:00:00Z",
  "write_authority": "incident-svc",
  "scope": "strategy_family",
  "scope_filter": "momentum"
}
```

### Step 4 — Later research task reuses institutional memory

Three months later, a new research task `BG-NNN` evaluates whether to promote persona `LP-003` (also momentum family) to canary.

Research session queries:
```
GET /memory/retrieve
  ?persona_id=LP-003
  &scope=institutional
  &knowledge_type=incident_lesson
  &query=momentum regime break position sizing
  &limit=5
  &session_id=research-BG-NNN-001
```

Retrieval facade returns `inst-regime-001` ranked first (high relevance score, scope_filter matches `momentum`).

Research session incorporates the lesson: LP-003's canary promotion checklist now includes a gate — "regime-transition lag test must pass before canary approval."

This closes the loop: **incident lesson → institutional memory → future research gate**.

---

## 7. Service Architecture

Three lightweight services constitute the Memory Layer:

```
┌─────────────────────────────────────────────┐
│             persona-memory-svc              │
│  - Accepts WritePersonaMemory requests       │
│  - Enforces write_authority whitelist        │
│  - Embeds content and stores PersonaMemory   │
│  - Exposes read path for retrieval facade    │
└────────────────────┬────────────────────────┘
                     │
┌────────────────────▼────────────────────────┐
│           institutional-memory-index        │
│  - Accepts WriteInstitutionalEntry requests  │
│  - System-wide and scope-filtered entries   │
│  - Exposes read path for retrieval facade   │
└────────────────────┬────────────────────────┘
                     │
┌────────────────────▼────────────────────────┐
│             retrieval-facade                │
│  - Single read-only query API               │
│  - Enforces read authority per §3.2         │
│  - Merges ranked results from both stores   │
│  - Increments reuse_count on matches        │
└─────────────────────────────────────────────┘
```

Storage:
- Primary store: **PostgreSQL** (structured fields, lineage, audit)
- Vector index: **pgvector** (embedding_ref, semantic retrieval)
- No separate in-memory buffer for memory entries (unlike telemetry); all writes are durable by design.

Implementation storage slice (2026-06-09):
- Institutional entries use `PANTHEON_MEMORY_STORE` or `PANTHEON_MEMORY_DATA_DIR/institutional_memory_entries.json` in JSON mode, or `memory.institutional_memory_entries` in Postgres mode.
- Persona entries use `PANTHEON_PERSONA_MEMORY_STORE` or `PANTHEON_MEMORY_DATA_DIR/persona_memory_entries.json` in JSON mode, or `memory.persona_memory_entries` in Postgres mode.
- `PANTHEON_PERSONA_MEMORY_STORE_BACKEND` defaults to `PANTHEON_MEMORY_STORE_BACKEND`; persona Postgres DSN defaults through `PANTHEON_PERSONA_MEMORY_STORE_DSN`, `PANTHEON_MEMORY_STORE_DSN`, then `DATABASE_URL`.

Search configuration and rebuild:
- Configure `PANTHEON_SEARCH_API_URL` in memory (root Compose points to `http://search-svc:8098`). The retrieval database remains private to search.
- Provision the existing authenticated service credential as `PANTHEON_SEARCH_SERVICE_TOKEN` in memory (`PANTHEON_MEMORY_SEARCH_SERVICE_TOKEN` in root Compose), with subject `memory-svc`, `system` role, appropriate tenant and persona/workspace grants, valid expiry and the configured search issuer/audience. Search and the issuer must share the configured verification key. No token is minted by memory.
- A deployment may mount a rotating credential and set `PANTHEON_SEARCH_SERVICE_TOKEN_FILE`; the existing credential-file reader reloads it per request and fails closed for an unsafe or missing file.
- Run `python -m services.memory.search_retrieval` inside the memory service environment to backfill both canonical stores, including inactive entries. It prints `processed`, `projected`, `tombstones` and per-entry `failures`; any failure returns exit status 1. Repeating the command upserts the same index identities without duplicating entries. Run it after index loss/rebuild, after upgrading existing stores and after reported projection failures. It creates no new privileged HTTP route.
- The local route integration test uses a real pgvector database and the pinned jieba dictionary. Its disabled fixture embedding engine proves `lexical_only` wiring and Traditional Chinese recall over the old keyword path, not semantic quality or hosted deployment. Model evaluation remains a separate task.

Retention:
- Institutional memory entries receive `expires_at` from `PANTHEON_MEMORY_RETENTION_DAYS` on create when the writer did not provide an explicit expiration. The default is 365 days.
- `PANTHEON_MEMORY_RETENTION_DAYS=indefinite` disables automatic expiry for entries without `expires_at`.
- Expired entries are archived with `archived_at` and `archived_reason` and remain durable for lineage and replay, but active list/retrieval excludes them.

---

## 8. Acceptance Evidence Checklist

| Criterion | Evidence |
|---|---|
| At least 2 memory object schemas | `persona_memory.schema.json`, `institutional_memory_entry.schema.json` |
| One write-back pipeline | §4.2 — postmortem write-back sequence diagram |
| One retrieval query path | §5.1 — retrieval facade GET contract |
| postmortem → institutional memory → research reuse example | §6 — full end-to-end worked example |
| Persona memory first-class implementation | `persona_memory_store.py`, `POST /api/memory/persona-entries`, `POST /api/memory/writebacks/persona`, `GET /api/memory/retrieve?scope=persona|both` |

---

## 9. Open Items (Not Blocking P2 Acceptance)

1. **Embedding model choice** — pgvector works with any embedding model; model selection is deferred to the research-svc team.

Resolved by production-hardening slice:
- **Retention / TTL policy** — implemented as create-time `expires_at` assignment plus archive-on-read/archive command behavior in `InstitutionalMemoryStore`.
- **Cross-plane replay** — covered by focused replay tests that write memory, restart the store, retrieve through the facade, and verify active archival exclusion/reuse persistence.
- **Auth/RBAC integration** — retrieval facade now checks governance AuthZ and fails closed when governance authorization is unavailable.

Resolved by MPOS-P1-MEM-001:
- **Persona retrieval** — `PersonaMemoryStore` provides persona-scoped durable write, retrieval, supersession, and `reuse_count` writeback.
- **Persona writeback triggers** — service-authority/source-event/memory-type trigger pairs are validated before accepting persona writebacks.

---

*Closes GAP-04. Depends on PLAN-002 for canonical plane taxonomy.*
