# Strategy and Model Registry Contract

**Task:** REG-001 foundation, updated by REG-004  
**Owner:** Codex  
**Reviewer:** Claude  
**Status:** DRAFT — canonical registry semantics now split artifact governance from deployment stage

---

## 1. Purpose

The registry is the governed source of truth for every artifact that may eventually influence execution.

It exists so that:

- strategy evolution is versioned
- lineage is traceable
- artifact governance maturity is explicit
- rollback defaults are explicit
- LEAN execution never loads an artifact that is not governance-approved

`REG-004` changes one important rule from the earlier registry draft:

- `artifact_state` is the registry lifecycle
- `deployment_stage` is a separate deployment/runtime concern

The registry may reference deployment facts, but it must not collapse deployment stage into the
artifact lifecycle again.

Machine-readable entry schema:

- `services/registry/registry_entry_schema.json`

---

## 2. Artifact Types

The registry must support more than one artifact class.

| Artifact type | Example |
|---|---|
| `strategy_spec` | normalized StrategySpec from research ingestion |
| `model_artifact` | trained model weights or bundle |
| `behavior_policy` | behavior-cloned trader policy candidate from governed imitation datasets |
| `feature_set` | versioned feature definitions |
| `prompt_bundle` | persona optimization output such as DSPy program |
| `signal_snapshot` | versioned signal or allocation snapshot |
| `execution_bundle` | deployable package that execution consumes |
| `evaluation_result` | evaluator-produced advisory assessment payload |
| `critique_result` | critic-produced rationale and risk assessment payload |
| `optimizer_result` | optimizer-run provenance artifact (EV-002) |

Not every artifact is executable, but every artifact uses the same governance vocabulary.
Not every artifact traverses every deployment stage.

- executable artifacts may be deployed to `paper`, `canary`, or `live` only after they are `approved`
- `behavior_policy` artifacts are governed learned policies; they must remain non-live until normal evaluation, approval, deployment planning, and runtime binding gates complete
- reference artifacts such as `evaluation_result`, `critique_result`, and `optimizer_result` are governed but non-executable, and in v1 normally remain `candidate` or `approved` until superseded or explicitly `retired`

---

## 3. Canonical Artifact State

The registry lifecycle is now:

| `artifact_state` | Meaning |
|---|---|
| `draft` | created but not yet replication-ready |
| `candidate` | passed normalization or replication gate and is ready for governance review |
| `approved` | governance approved the artifact for possible deployment |
| `retired` | no longer valid for approval, deployment planning, or new loading |

### Allowed artifact-state transitions

```text
draft -> candidate
candidate -> approved
approved -> retired
candidate -> retired
draft -> retired
```

Rules:

- `approved` replaces the older registry meaning that was previously encoded as `paper` or `live`
- rollback is not an `artifact_state` transition
- rollback means re-binding runtime to a different already `approved` artifact through deployment/runtime objects

---

## 4. Deployment Stage Is Separate

Pantheon tracks actual deployment separately from registry state.

Canonical `deployment_stage` values are:

- `none`
- `paper`
- `canary`
- `live`
- `frozen`

Ownership rules:

- registry owns `artifact_state`
- governance/deployment own `DeploymentPlan`
- execution owns `RuntimeBinding`
- any deployment-stage summary attached to a registry view is derived and non-authoritative

Consequences:

- `paper`, `canary`, and `live` no longer appear in the registry lifecycle enum
- an artifact may be `approved` while still at deployment stage `none`
- `frozen` is a deployment/runtime condition, not a registry state

---

## 5. Registry Entry Model

Each registry entry must contain these fields:

| Field | Required | Description |
|---|---|---|
| `registry_id` | yes | stable unique id for the entry |
| `artifact_type` | yes | one of the artifact types in §2 |
| `strategy_id` | yes | stable strategy family identifier |
| `version` | yes | semantic version for the artifact entry |
| `artifact_state` | yes | `draft`, `candidate`, `approved`, `retired` |
| `lineage` | yes | source runs, parent entries, or upstream artifacts |
| `storage_ref` | yes | where the artifact bytes or payload live |
| `checksum` | yes | integrity check for the artifact payload |
| `producer_run_id` | no | training, optimization, or ingest run id |
| `evaluation_summary` | no | evaluator outputs and scores |
| `approval_decision_id` | no | canonical approval object ref once `GOV-001` lands |
| `approved_at` | no | when the artifact entered `approved` state |
| `approver` | no | verified Governance decision actor (read-only provenance) |
| `rollback_target` | no | prior approved version safe to rebind during deployment rollback |
| `deployment_summary` | no | derived read-model view of current stage / binding refs; not authoritative |
| `metadata` | no | non-governing supplemental fields |

Notes:

- `approval_decision_id` cites the exact Governance owner decision; caller actor hints cannot authorize `approved`
- `deployment_summary` may cache the latest deployment read model, but registry writers must not treat it as source truth

### Suggested `deployment_summary` shape

If a read model is embedded with a registry entry, the summary should be treated as read-only and may contain:

| Field | Required | Description |
|---|---|---|
| `current_stage` | no | `none`, `paper`, `canary`, `live`, or `frozen` |
| `deployment_plan_id` | no | current or last applied `DeploymentPlan` |
| `runtime_binding_id` | no | active `RuntimeBinding` when present |
| `last_transition_at` | no | last deployment-stage transition time |

---

## 6. Lineage Requirements

`lineage` is required because the registry is not just storage. It is audit and causality.

Minimum lineage subfields:

| Field | Required | Description |
|---|---|---|
| `parent_registry_ids` | no | direct parents if this entry derives from earlier versions; mandatory for noninitial StrategySpec revisions |
| `source_run_ids` | no | training / optimization / replication runs |
| `source_dataset_refs` | no | dataset or feature store references |
| `source_strategy_spec_id` | no | originating StrategySpec when applicable |

If an artifact reaches `approved`, lineage must not be empty. Every noninitial StrategySpec revision must declare explicit caller parent identity (`parent_registry_ids` in lineage) naming an existing StrategySpec entry for that strategy family, and must advance from the current latest revision (stale parent fails with 409 Conflict). Content checksum alone is not revision CAS.

---

## 7. Execution Projection and Deployment View

`EX-001` still needs a LEAN-facing metadata document in Object Store, but the canonical target
projection is now deployment-aware.

That `metadata.json` remains a projection of registry + deployment truth, not a separate source of truth.

### Canonical target fields for loader-facing metadata

| Source of truth | Projected field |
|---|---|
| registry `strategy_id` | `strategy_id` |
| registry `version` | `version` |
| registry `artifact_state` | `artifact_state` |
| deployment/runtime read model | `deployment_stage` |
| registry `checksum` | `checksum` |
| registry `approved_at` | `approved_at` |
| registry `lineage` | `lineage` |

### Canonical loader-facing rules

The projection must make these checks possible without extra registry calls:

- runtime loading requires `artifact_state=approved`
- `paper` mode may only load artifacts with `deployment_stage=paper`
- `canary` mode may only load artifacts with `deployment_stage=canary`
- `live` mode may only load artifacts with `deployment_stage=live`
- `candidate`, `retired`, `none`, and `frozen` must be rejected for new execution loads

### Current projection boundary

`REGISTRY-LEGACY-METADATA-RETIRE-20261111` retired the artifact projection alias:

- promotion and experiment projection producers emit `artifact_state` and
  `deployment_stage`, without `promotion_state`
- the execution loader reads canonical fields only; there is no required dual-write window
- the retained promotion gate/CLI still takes `lifecycle_state` entry input;
  experiment adapter normalization and its `compat` metadata are separate
- telemetry `target.promotion_state` remains an event/query field, not an artifact alias
- optional archived schema fields and existing stored metadata remain intact;
  this source retirement requires no data/schema migration or archive deletion

### v1 Object Store key continuity

To avoid breaking the current path shape, the canonical Object Store keys remain:

- `openclaw/registry/{strategy_id}/{version}/metadata.json`
- `openclaw/registry/{strategy_id}/{version}/artifact.bin`

---

## 8. Minimal Operations

The storage backend is still open, but the logical operations are not.

| Operation | Description |
|---|---|
| `register(entry)` | create a new `draft` or `candidate` entry |
| `get(registry_id)` | read one entry |
| `list_by_strategy(strategy_id)` | enumerate versions within a strategy family |
| `advance_artifact_state(registry_id, target_state, approval_decision_id?, command_key?, expected_artifact_state?, expected_version?, expected_updated_at?)` | transition an entry through governed artifact-state checks and retain the canonical decision link when approving; `command_key` makes an identical retry an idempotent replay of the original committed transition instead of re-running it (see below) |
| `update_metadata(registry_id, expected_metadata, new_metadata, command_key?)` | allowed operator metadata update with CAS: fails with a conflict when `expected_metadata` no longer matches the durable entry; `command_key` makes an identical retry an idempotent no-op replay |
| `resolve_latest_approved(strategy_id)` | return the newest caller-visible approved entry for a strategy |
| `resolve_deployment_view(strategy_id)` | compose `latest_approved_*` from caller-visible approved Registry entries and `current_stage` / `deployment_plan_id` / `runtime_binding_id` / `last_transition_at` from canonical tenant-bound `RuntimeBinding` (`GET /api/runtime-bindings`) plus its linked `DeploymentPlan` (`GET /api/deployment/plans/{plan_id}`) |

`resolve_deployment_view()` (`GET /api/registry/strategies/{strategy_id}/deployment-view`) is an owner-composed read path, not a registry-only write authority or `entry.deployment_summary` cache reader: it joins caller-visible `approved` Registry artifacts in the strategy family with the tenant's non-terminal `RuntimeBinding` and linked `DeploymentPlan`, and fails closed (`503`) if configured `runtime-manager` or `deployment` owner reads are unreachable, unauthenticated, or missing/inconsistent rather than falling back to `entry.deployment_summary` or synthesizing `current_stage="none"`.

`update_metadata()` mutates only the operator-facing `metadata` record kind — it can never fabricate
or upgrade a validated StrategySpec or `artifact_state`. It is the `PATCH /api/registry/entries/{registry_id}/metadata`
HTTP endpoint (REGISTRY-STRATEGY-UNIFIED-CONTRACT-001), backed by a real Postgres CAS commit in the
same transaction as its idempotent command receipt when `command_key` is supplied. See
`services/registry/first_release_contract.json` for the frozen capability matrix and
`services/registry/command_contract.py` for the canonical Strategy-action-to-owner mapping (Registry
owns this metadata update; review/paper-promotion/activation/pause/archive belong to other owners and
must not be relabeled as Registry operations).

#### Command-receipt durability mechanism (not a separate outbox)

Every owned mutation that accepts an idempotency key (`update_metadata`'s `command_key`,
`advance_artifact_state`'s `command_key`, and the generic-create `Idempotency-Key` header on
`POST /api/registry/entries`) commits its receipt in the **same Postgres transaction** as the state
write it records — one row in `registry.command_receipts`, written via the same shared connection
(`PostgresJsonOwnerStore.transaction()`) as the `registry.entries` row it mutates
(`PostgresRegistryStore.commit_metadata_cas` / `commit_artifact_state_cas` / `create_with_receipt`).
This is deliberately **not** a separate outbox/prepare-activate-reconcile protocol: there is no
second event table, no background relay, and no "pending" intermediate state to reconcile. The crash
safety property this buys is narrower but concrete: a crash between "entry committed" and "response
sent to the caller" is safe, because a replay of the same `command_key` re-reads the already-committed
receipt row (bound to that exact request) instead of re-running the mutation or silently no-op'ing —
and a crash *during* the transaction (before either row commits) rolls back atomically, leaving neither
the entry mutation nor the receipt reservation behind. `advance_artifact_state`'s replay path
additionally never re-runs the transition-legality/lineage business-rule check on a replay (that check
only runs on the genuinely-fresh path, after the store has already ruled out a replay) — re-checking it
against the entry's *current* (already-post-transition) state would otherwise spuriously reject a
legitimate replay as a "forbidden transition".

Receipt keys (`PostgresRegistryStore.receipt_key`) are scoped by tenant + actor + `registry_id` +
**command type** (`"metadata"` / `"advance"` / `"create"`) + `command_key` — the command type is
folded into the framed identity so the same client-chosen `command_key` value reused for both a
metadata-CAS call and an `advance` on the same `registry_id`/tenant/actor can never land on the same
receipt row, regardless of whether their request digests happen to differ.

Every method that writes to both `registry.entries` and `registry.command_receipts` in one transaction
locks the **entries table first**, before ever touching receipts (`PostgresJsonOwnerStore.lock_table`,
called explicitly ahead of any receipts access in `create_with_receipt`/`commit_metadata_cas`/
`commit_artifact_state_cas`; `create_if_absent`/`register_strategy_spec_revision` already insert into
entries before receipts naturally). This global ordering is required because
`PostgresJsonOwnerStore.insert_if_absent` always takes a table-level `SHARE ROW EXCLUSIVE` lock: two
unrelated, lawful concurrent requests that happened to touch the two tables in opposite orders could
deadlock in Postgres (one holding entries and waiting on receipts, the other holding receipts and
waiting on entries) rather than merely serialize.

`advance_artifact_state` requires the caller's own claimed base (`expected_artifact_state`; every
public `.../advance` route rejects an omitted value with 422) and accepts optional further narrowing
(`expected_version`/`expected_updated_at`). Each supplied field is merged onto the CAS base snapshot
before the compare-and-set, binding the write to what the caller actually believes the entry's current
state is — never only a value the store re-read fresh at request time. A stale claim fails the same 409
conflict a stale `expected_metadata` already does on `update_metadata`. `expected_artifact_state` was
made mandatory (previously optional, silently falling back to a fresh server re-read as the CAS base
when omitted) after an independent review reproduced a real-Postgres HTTP request that advanced a bound
transition, then advanced again with no expected_* field at all and still succeeded — not a caller-bound
CAS at all.

A same-`registry_id` create-if-absent replay (the StrategySpec/StrategyArtifact/AllocationPolicyArtifact
facades' "already registered, return the existing entry" path) is compared against, and now **returns**,
the entry's **original creation content** — a snapshot recorded once, in the same transaction as the
entry's first successful insert, and exposed via
`PostgresRegistryStore.get_creation_receipt`/`RegistryStore.get_creation_receipt` — not whatever the row
has mutated into since (a later `advance` or `update_metadata` call). This keeps an exact replay of the
original request succeeding even after legitimate downstream progress, and reports back exactly what
that original command committed rather than an unrelated later command's edit; the durable row itself is
never reverted, and the ordinary `GET` route always returns the live current entry.

A same-`registry_id` collision on any create-if-absent path (including
`AllocationPolicyArtifactRegisterRequest`'s caller-suppliable `registry_id`) is independently authorized
(tenant/builtin scoped, matching a `GET` of the same entry) and kind/content-matched against the caller's
own request before ever being returned — a caller cannot read another tenant's private entry, or a
different artifact kind entirely, simply by re-POSTing a guessed or known `registry_id`.

### Storage backend

Production selects `PostgresRegistryStore` (`services/registry/pg_store.py`, `REGISTRY_STORE_BACKEND=postgres`)
as the single durable write authority for StrategySpec content, immutable versions, RegistryEntry
identities and artifact-state, using `services/foundation/postgres_json_store.py`'s CAS/transaction
primitives. The in-memory `RegistryStore` (`services/registry/storage.py`) is an explicit test double
constructed directly by unit tests, never a missing-config production fallback: `REGISTRY_STORE_BACKEND`
must always be set to `memory` or `postgres` explicitly (`storage.build_registry_store` raises otherwise,
in every posture, not only an enforced staging/prod one) — `services/registry/conftest.py` sets it to
`memory` explicitly for this whole package's unit-test run.

### StrategySpec registry facade

`STRAT-002` adds a narrow StrategySpec-specific HTTP facade over the generic registry operations.
It does not create a second lifecycle or bypass the generic registry state machine.

| HTTP operation | Description |
|---|---|
| `POST /api/registry/strategy-specs` | register a `strategy_spec` artifact with required lineage plus `storage_ref`/`checksum`, or an inline StrategySpec payload from which checksum and inline storage are derived |
| `GET /api/registry/strategy-specs` | list caller-visible `strategy_spec` entries; supports `view=persona_binding`, `view=persona_binding_counts`, and `view=strategy_summary_page` (`state`, `exclude_state`, `persona_id`, `page_token`, `page_size`) which uses a bounded two-step projection in the owner store (Phase 1 projects only lightweight candidate-index fields — identity, semver, lifecycle, persona-binding sources, and timestamps — to resolve the current semver per strategy family, compute per-state DTO counts `state_counts` including `retired` across the caller tenant's current strategy families, apply `state`/`exclude_state`/`persona_id` filters, sort by `last_modified_at`, and slice the page; Phase 2 extracts full summary leaves only for the `registry_id`s in the returned page slice), supports `state=retired` (while default and `exclude_state=draft` exclude retired families), `state=review`/`candidate`, and `exclude_state=draft` (which excludes only true drafts while keeping strategies whose stored lifecycle value is not a known state), rejects combining `state` and `exclude_state` with 400, and returns `{items, total, page_size, next_page_token, page_info, state_counts}` without decoding full StrategySpec payloads across the wire; REGISTRY-STRATEGY-LIST-OWNER-HIDE-20261125 adds the owner-side hide input `hide_stubs=true` with optional `hide_persona_ids=<comma-separated test persona ids>`: the same candidate pass then excludes every stub row (the one `strategy_stub_reason` rule: `data_scope` in `test`/`acceptance`/`fixture`/`synthetic`; all personas in `hide_persona_ids`; unbound `strat-tw-official` id / `TW official ` title / `SIMULATION ` title; the `Pantheon Dev Paper Release … Attempt …` title only as a fallback for rows without `data_scope`) from `items`, `total` and `page_info.total`, and additionally returns `visible_state_counts` (current versions not hidden, per DTO state, before the state/persona filters) and `hidden {total, by_reason {test_persona_probe, raw_market_seed_without_rules, simulation_fixture}}` (hidden rows of the filtered candidate set, so `total + hidden.total` is the unhidden total). `state_counts` keeps its meaning (all current versions). Without `hide_stubs` the answer is byte-identical to before and carries none of the new keys. The hide input reads two extra leaves (`metadata.data_scope`/`dataScope` and `metadata.strategy_spec.metadata.data_scope`/`dataScope`) plus the title into the Phase 1 candidate-index row only when present. REGISTRY-SUMMARY-PAGE-NO-RESCAN-20261127: Phase 1 of `strategy_summary_page` never evaluates `payload` JSON expressions across `strategy_spec` rows on read; instead, `PostgresRegistryStore` reads the pre-projected candidate-index JSON from stored columns (`summary_index JSONB`, `summary_rev BIGINT`, `NULL` for non-`strategy_spec` rows) on `registry.entries` kept current on every write path via the `BEFORE INSERT OR UPDATE OF payload` trigger `entries_strategy_summary_index_tg` (`pantheon_registry_summary_index_build` + `pantheon_registry_summary_rev_seq`) and idempotently backfilled at store bootstrap in bounded batches (`SUMMARY_INDEX_BACKFILL_BATCH_SIZE = 1000`, `FOR UPDATE SKIP LOCKED`, max single-batch lock 0.966 s across 9,416 rows / 10 batches = 7.94 s total, second run 0 rows / 19.8 ms), paired with a single-flight in-process Phase 1 candidate-index cache validated on every read by one cheap query (`SELECT count(*), coalesce(max(summary_rev), 0)::bigint, coalesce(sum(summary_rev), 0)::bigint FROM registry.entries WHERE summary_index IS NOT NULL`, ~3.0 ms at 9,416 rows) and updated incrementally after writes via the partial index `entries_strategy_summary_idx` (`WHERE summary_index IS NOT NULL AND summary_rev > %s`, ~0.17 ms / 6 buffers for a 1-row write), bounded to `SUMMARY_INDEX_MAX_TENANT_VIEWS = 16` (`summary_index` column: 8.92 MB / 947.6 B avg per row at 9,416 rows, `summary_rev`: 75.3 KB, `entries_strategy_summary_idx`: 229.4 KB, growth ~294 KB/day at ~300 new `strategy_spec` rows/day) |
| `GET /api/registry/strategy-specs?view=card_admission_drafts&tenant_id=<tenant>` | CARD-ADMISSION-DRAFT-READ-BOUNDED-20261125: bounded owner read for the card admission path. `PostgresRegistryStore.list_card_admission_drafts` filters in SQL (`strategy_spec`, `artifact_state = draft`, `metadata.strategy_spec.metadata.card_wiring.status = gate_ready`, `metadata.tenant_id`, caller-visible owner tenants) and cuts at `page_size` (max 50) with a `registry_id` keyset cursor (`page_token`); returns `{items: [{entry}], next_page_token}`. Non-matching drafts are never fetched or decoded; `tenant_id` is required (400 otherwise) |
| `GET /api/registry/strategy-specs?view=discovery_candidates&tenant_id=<tenant>` | REGISTRY-DISCOVERY-SPEC-PAGE-20261125: bounded discovery read for the persona pool cycle. Returns caller-visible `strategy_spec` entries whose `artifact_state` is not `retired`/`rejected`, ordered by `registry_id` (byte order) and cut at `page_size` (clamped to 50); `{items: [{entry: {registry_id, strategy_id, artifact_state, lineage, metadata}}], next_page_token}` and no other entry field (`lineage` has the same four keys as the unpaged list). `tenant_id` is required (400) and is the read scope under the `X-Tenant-Id` rules (401/403 exactly as the unpaged list; a differing `X-Tenant-Id` is 403); visible owners are that tenant and builtins, so reading every page equals the unpaged list with `X-Tenant-Id: <tenant>` minus retired/rejected rows. `page_token` is opaque (view + SHA-256 digest of the tenant + last `registry_id`, no tenant identifier); a token of another tenant or view, a card admission cursor or a malformed token is 400 `Invalid page_token`. Keyset paging: rows appended or changing state never duplicate or shift other rows. `PostgresRegistryStore.list_discovery_candidates` shares `_strategy_spec_keyset_rows` with `list_card_admission_drafts`: type, state and tenant filter, `ORDER BY ... LIMIT page_size + 1` run in SQL (legacy JSON-string payloads unwrapped, each row detoasted once) and the five fields are built only for the kept rows. Runtime budget: at most 51 rows and about 250 kB response per page for 5.6 kB rows (bytes scale with `metadata` size); about 0.3 s Postgres time per page at 9940 rows with no index or schema change |
| `GET /api/registry/strategy-specs/{registry_id}` | read one `strategy_spec` registry entry and reject non-StrategySpec artifacts on this facade |
| `GET /api/registry/strategies/{strategy_id}/strategy-specs` | list only StrategySpec entries for a strategy family (`PostgresRegistryStore.list_by_strategy` filters `payload ->> 'strategy_id' = %s` in SQL rather than scanning all entries), optionally filtered by `artifact_state` |
| `POST /api/registry/strategy-specs/{registry_id}/advance` | advance a StrategySpec entry through the same `draft -> candidate -> approved -> retired` artifact-state machine |

The facade exists so source-seed and distillation workers can register StrategySpec artifacts without
supplying or trusting `artifact_type` themselves. It must still preserve:

- lineage from source seed, source run, parent registry entry, dataset, or source StrategySpec
- `storage_ref` and `checksum` on every registered StrategySpec artifact
- mandatory caller parent identity (`parent_registry_ids`) on all noninitial revisions; checksum alone cannot identify parent revisions
- identical atomic revision sequencing invariants across both the dedicated `/api/registry/strategy-specs` facade and the generic `/api/registry/entries` endpoint for all StrategySpec representations (inline or storage reference); draft classification is strictly derived server-side from request structure, and reserved `draft_kind` metadata markers on typed or StrategySpec submissions are rejected (400)
- the same `artifact_state` / `deployment_stage` split as the generic registry entry API

Generic typed StrategySpec creation uses the same canonical payload admission
as this facade, for both keyed and unkeyed requests. Lineage is mandatory;
inline content must pass schema, identity and checksum validation, while an
external reference requires a nonempty storage path and checksum. A name-only
draft remains a separate metadata record, not a validated full specification.

`allocation_policy` creation is exclusive to
`POST /api/registry/allocation-policy-artifacts`. Generic `POST /api/registry/entries`
rejects that kind with 400, including keyed requests and otherwise valid payloads.
The typed validator supplies artifact content, provenance and derived fields;
generic reads and lawful transitions remain available for those validated entries.

`alpha_template` (`alpha_template.v1`, `docs/contracts/alpha_template.v1.schema.json`)
creation is exclusive to `POST /api/registry/alpha-templates`; reads are
`GET /api/registry/alpha-templates[/{registry_id}]` (filters: family, scope, status,
library). The checked-in seed library (`services/registry/alpha_templates/`: Qlib
Alpha158 x158 under MIT, Alpha101 time-series x13 and cross-sectional x11 from the
published formulas) is registered idempotently as built-in entries at startup.
Cross-sectional templates are stored with `scope=cross_sectional` and refused by the
per-symbol evaluator.

### Lineage read

`GET /api/registry/lineage?root_id=&depth=3&limit=200` is the single registry-owned lineage read
(REGISTRY-LINEAGE-OWNER-READ-20261104). It is read-only and tenant-scoped with the same visible-tenant
rule as `view=persona_binding` (admin: all; others: own tenant plus builtins; `X-Tenant-Id` narrows).
The Postgres owner projects flat lineage rows inside the store (no `RegistryEntry` rebuild).

- Edges are derived only from `lineage.parent_registry_ids` (`parent`), `lineage.source_strategy_spec_id`
  (`source_strategy_spec`), `lineage.source_dataset_refs` (`source_dataset`), `lineage.source_run_ids`
  (`source_run`), `metadata.persona_id` (`persona`) and `metadata.capital_pool_id` (`capital_pool`).
  An absent or JSON-null lineage field produces no edge. Edges are `{from, to, label}`.
- Nodes are `{id, label, type, state?, strategy_id?, version?, risk?}`: `strategy_spec`→`Strategy`, `execution_bundle`→`Artifact`,
  persona→`Persona`, capital pool→`CapitalPool`, source run→`Experiment`, dataset ref→`Dataset`.
  `state` is the entry `artifact_state`; `strategy_id` and `version` are the entry `strategy_id` and `version`; `risk` is `metadata.risk_level` only when the owner holds it.
- `root_id` may be a registry id, a strategy id, a persona id or a capital pool id; traversal honors `depth` (1..20).
  Without `root_id` the graph starts from the most recent `execution_bundle` entries and is capped by
  `limit` (1..1000); `has_more` reports truncation.
- `REGISTRY-LINEAGE-READ-NO-FULL-SCAN-20261127`: `GET /api/registry/lineage` no longer projects the 14 lineage leaves from `payload` across every visible entry or rebuilds the full adjacency on each request. It reuses the `summary_index` / `summary_rev` mechanism merged in `REGISTRY-SUMMARY-PAGE-NO-RESCAN-20261127` instead of introducing a second cache design:
  - Stored column `lineage_index JSONB` on `registry.entries` (holding the pre-projected flat lineage fields for every object entry row: `registry_id`, `artifact_type`, `artifact_state`, `strategy_id`, `version`, `owner_tenant`, `created_at`, `parent_registry_ids`, `source_run_ids`, `source_dataset_refs`, `source_strategy_spec_id`, `persona_id`, `capital_pool_id`, `risk_level` with `jsonb_strip_nulls`) shares the existing `summary_rev BIGINT` column, sequence `pantheon_registry_summary_rev_seq`, and `BEFORE INSERT OR UPDATE OF payload` trigger `entries_strategy_summary_index_tg` (`pantheon_registry_summary_index_tg_fn` calling `pantheon_registry_summary_index_build` and `pantheon_registry_lineage_index_build`), plus partial index `entries_lineage_index_idx` (`ON registry.entries (summary_rev ASC) WHERE lineage_index IS NOT NULL`) and idempotent bounded batched backfill at store bootstrap (`LINEAGE_INDEX_BACKFILL_BATCH_SIZE = 1000`, `FOR UPDATE SKIP LOCKED`, leaving `updated_at` unchanged; selects rows where `lineage_index IS NULL OR summary_rev IS NULL OR lineage_index IS DISTINCT FROM pantheon_registry_lineage_index_build(payload)` and bumps `summary_rev` via `nextval` whenever `summary_rev IS NULL` or an existing `lineage_index` was stale, so rows inserted or updated during a rollback window to the summary-only trigger are automatically repaired on roll-forward).
  - In-process stamp-validated compiled adjacency cache (`_CompiledLineageRowList` / `_CompiledLineageGraphIndex`, bounded to `LINEAGE_INDEX_MAX_TENANT_VIEWS = 16` tenant views): each read validates the cache via one cheap stamp query (`SELECT count(*), coalesce(max(summary_rev), 0)::bigint, coalesce(sum(summary_rev), 0)::bigint FROM registry.entries WHERE lineage_index IS NOT NULL`, ~4.8 ms at 9,944 rows); on a stamp match no entry rows are fetched and no adjacency is rebuilt; after any entry write (`create`, `put`, `_cas_entry`, `create_with_receipt`, `register_strategy_spec_revision`, `update_metadata`, `advance_artifact_state`), only the delta rows (`WHERE lineage_index IS NOT NULL AND summary_rev > %s`) are fetched via `entries_lineage_index_idx` (~0.10 ms / 6 buffers for a 1-row write) and applied incrementally to a new copy-on-write `_CompiledLineageRowList` / `_CompiledLineageGraphIndex` snapshot (`with_delta_records` / `with_delta_rows`) swapped under the cache lock, while direct in-place delta mutations (`apply_delta_records` / `apply_delta_rows`) and `query()` synchronize under an RLock so concurrent FastAPI threadpool readers never observe a half-applied delta or dictionary mutation during iteration. Traversal from `root_id` (or pre-sorted `execution_bundle` seeds when `root_id` is omitted) visits only the bounded subgraph up to `depth` hops and `limit` edges; an unknown `root_id` resolves in $O(1)$ dictionary lookups and returns zero nodes and zero edges (`lineage_index` column: 4.08 MB / 410.4 B avg per row at 9,944 rows, `summary_rev`: 79.6 KB, `entries_lineage_index_idx`: 417.8 KB, growth ~130 KB/day at ~300 new rows/day; initial backfill across 9,944 rows / 10 batches = 7.56 s total, max single-batch lock 0.854 s, second run 0 rows / 22.7 ms).

### Evolvable StrategyArtifact facade

`EVOLOOP-003` defines an executable StrategyArtifact as an additive payload
overlay on the existing `execution_bundle` artifact type. The portable payload
schema is `services/registry/strategy_artifact.schema.json`; the generic
registry envelope stores it inline at `metadata.strategy_artifact` with a
deterministic checksum. This does not add a second lifecycle or a new artifact
type.

| HTTP operation | Description |
|---|---|
| `POST /api/registry/strategy-artifacts` | validate and atomically register a `draft` or `candidate` StrategyArtifact; only the same normalized registration envelope (initial state, artifact, producer, evaluation, rollback, and supplemental metadata) is an idempotent retry, while any same-id difference fails closed |
| `GET /api/registry/strategy-artifacts` | list tenant-scoped execution-bundle catalog rows (`registry_id`, `strategy_id`, `version`, `artifact_state`, `checksum`, `created_at`, `approver`, `risk_level` from `evaluation_summary`; no full `metadata`) with `page_size`, `page_token`, `total`, and `next_page_token` using the same visible-tenant rule as `view=persona_binding` |
| `GET /api/registry/strategy-artifacts/{registry_id}` | read only an `execution_bundle` carrying the StrategyArtifact overlay |
| `GET /api/registry/strategies/{strategy_id}/strategy-artifacts` | list StrategyArtifact revisions for a family, optionally filtered by `artifact_state` |
| `POST /api/registry/strategy-artifacts/{registry_id}/mutate` | create a new `candidate` id/version by changing only declared controls and recording direct-parent plus producing-run lineage |
| `POST /api/registry/strategy-artifacts/{registry_id}/advance` | use the same governed `draft -> candidate -> approved -> retired` lifecycle |

Checked-in built-in registration requests are registered idempotently through
`RegistryService` during the FastAPI lifespan startup and guarded again at
request-time after a test/store reset. Atomic `create_if_absent` prevents
concurrent same-id mutations from overwriting one another. This is startup
seeding, not direct store mutation. A StrategyArtifact's optional
`binding_intent` records a non-authoritative target only; approval,
`DeploymentPlan`, and `RuntimeBinding` replacement remain outside the registry
facade.

---

## 9. Open Items Held for Later Lock

This contract is now aligned to the canonical architecture, but several follow-on objects still need to land:

- `ApprovalDecision` schema and write authority from `GOV-001`
- `DeploymentPlan` contract and stage planner from `DEP-001`
- experiment-backend mirroring updates in `LP-003`
- any additional canary/frozen runtime requirements once runtime-manager semantics are locked

That is why this task is still contract-first rather than a full implementation migration.

---

## 10. Review Focus

Claude should review this contract for:

- whether `artifact_state` and `deployment_stage` are now unambiguously separated
- whether derived deployment summaries are clearly marked non-authoritative
- whether the retained lifecycle input, canonical projection, and telemetry fields are clearly distinguished

## First-release APPROVED admission

Every APPROVED transition requires an exact `approval_decision_id`, scoped
`command_key`, and caller `expected_artifact_state`, `expected_version`, and
`expected_updated_at`. Caller `approver` is retired and rejected. Registry uses
`REGISTRY_GOVERNANCE_BASE_URL`, `REGISTRY_GOVERNANCE_SERVICE_TOKEN`, and
`REGISTRY_GOVERNANCE_TIMEOUT_SECONDS` to read verified tenant/target/version/
checksum-bound evidence through the single Governance ApprovalReader. The
verified actor and typed `approval_evidence` are retained in the same atomic
transition/receipt. Original command replay returns original evidence; consumers
must re-read current Governance validity before any new execution.

## Regime evaluator (SD-REGIME-STATE-ENGINE-20261114, wave 1)

The registry hosts the regime evaluator module (`services/registry/regime/`). It owns two tables in the
`registry` schema, `market_state` and `regime_states`; only `regime/evaluator.py` writes them (through the
store's `evaluator_commit` / `evaluator_invalidate`). Paper scope only; no placeholder or synthetic value is stored.

| Route | Auth | Behavior |
|---|---|---|
| `POST /api/registry/regime/evaluate` `{session, market="TW", verify_inputs=false, latest_complete_session=false}` | existing registry write roles; `X-Tenant-Id` as for strategy specs | Idempotent per market, session and model set version. The first call after the session's governed index close is visible reads the governed rows, stores the shared measurement and one RegimeState per visible strategy spec; later calls return the stored result without reading data. `verify_inputs=true` re-reads the inputs; changed inputs mark the stored rows `invalidated` and store revision N+1. 409 `session_data_incomplete` / `no_regime_model` / `governed_store_unavailable`: nothing is stored. |
| `GET /api/registry/regime/market-state/{market}/{session}` | registry read roles | Stored measurement from approved models; never computes. |
| `GET /api/registry/regime/states?strategy_id&session&market` | registry read roles, tenant-scoped | Stored records from approved models; never computes. |
| `GET /api/registry/regime/strategies/{strategy_id}/active` | registry read roles, tenant-scoped | The strategy's active record, 404 if none. |

- `latest_complete_session=true` makes `session` the requested session. The route keeps only rows whose available
  time is not after the request time and evaluates the latest session on or before the requested one whose TAIEX
  close is visible (at the request time and for that session). The response adds `requested_session` and
  `evaluated_session`; `session` and every stored row carry the evaluated session. When the evaluated session is
  more than one trading session (governed calendar: weekends and holidays excluded) older than the requested one,
  or no close is visible, the answer is 409 `session_data_incomplete` with both dates in the detail. Index close is
  the only completeness test: inputs that arrive later the same day are recorded as unavailable in that state.
  Without the field the route behaves as described above.
- Models: the latest `model_artifact` per (axis, horizon) with `metadata.regime_classifier`, separately for `approved`
  (paper scope) and `candidate`. Records from candidate models are stored `proposed` and never served.
- Record lifecycle: approved-model records are stored `validated`, then `active`; the previous active record of the
  strategy becomes `superseded` with `superseded_by` (a late backfill never displaces a later active record); revised
  inputs make the stored record `invalidated`. Each transition is appended to `metadata.lifecycle`.
- Profile (design R8): primary axis and horizon from the spec's regime section (`metadata.regime` or the spec's own
  `metadata.regime`), else the alpha template's applicable regimes, else a family default. Macro is never primary.
- Governed data: read from the market data store source-ingest writes (hosted `/data/source-ingest/market_data_store`,
  datasets under `<root>/normalized/<dataset>`) mounted read-only at `REGISTRY_REGIME_STORE_ROOT`
  (default `/data/source-ingest/market_data_store`; docker-compose.yml sets the same). Each declared catalogue input
  is resolved to its physical dataset directory via the single feature-catalogue mapping
  `services.source_ingestion.feature_catalogue.normalized_dataset_for` before
  `services.source_ingestion.market_data_storage.normalized_dataset_base`, so `PANTHEON_KEYED_DATASET_READER` selects
  the keyed or run-file tree exactly as in source-ingest. `POST /regime/evaluate` loads and checks these inputs first:
  an invalid request, an unmounted root, a declared input dataset with no physical directory (each listed by catalogue
  name in a `409 session_data_incomplete` detail `missing_datasets:...`) or a missing session index close refuses before
  any registry entry is read. Only then are strategy specs and model artifacts read through bounded owner-store projections
  (`list_regime_strategy_spec_rows` / `list_regime_model_artifact_rows` via `list_regime_evaluation_strategies` /
  `list_regime_evaluation_models`), filtering `artifact_type`, `artifact_state <> 'retired'`, and caller-visible
  `owner_tenant` in SQL on Postgres (with legacy JSON-string payload unwrap) and projecting only identity, semver,
  tenant, and regime-profile/model metadata fields without materializing full `RegistryEntry` or `RegistryEntryView`
  objects. Observations come from
  `services.research.regime.features.load_governed_observations`, which reads
  every input through the feature catalogue (point in time): `tw_index_daily` keeps `TAIEX`
  (`發行量加權股價指數`) `close` observations while skipping other index rows and fields; `tw_macro_ndc` reads only
  the three `ndc_` series from `tw_macro_series`; non-TAIFEX datasets keep all folded versions at load so
  `verify_inputs=true` / `input_digest` sees late revisions published after the evaluated session day while builders
  filter by `decision_time=session` (and `latest_complete_session=true` applies `visible_at(now)`); `decision_time`
  applies only to TAIFEX copy selection, where TAIFEX positions and put/call deduplicate run copies per
  `(session, entity)` by newest `ingest_time` available at `decision_time` (`min(now, evaluated_session end-of-day)`
  under `latest_complete_session=true`, or `session` end-of-day otherwise; keeping earlier versions when a newer copy
  is not yet available, and leaving same-`ingest_time` conflicting values withheld), and when `digest_time` (`now`)
  differs also expose a newer changed (or earlier digest-visible) complete version to `input_digest`;
  `tw_market_institutional_flows`
  and `tw_market_margin_balances` are never opened and are recorded withheld with `full_market_session_rule_not_defined`,
  leaving `risk_appetite` unavailable while `volatility`, `trend`, and `macro` evaluate as allowed.
- Statistical dependencies (numpy, pandas, scipy, scikit-learn, statsmodels) run in the registry image (design K5).
