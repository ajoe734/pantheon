# SD Freeze — Agora Library Operations, Atomic CAS Persistence, and Workspace Alias Inventory

- **Task ID:** `AGORA-VIZ-SD-LIBRARY-PERSISTENCE-20261207`
- **Original freeze provenance:** `agora.sd-freeze.library-persistence.v1`, revision `1.0` (2026-12-07); original task identity retained above.
- **Corrected Contract Freeze ID:** `agora.sd-freeze.library-persistence.v2`
- **Correction Revision:** `2.3` (2026-12-08) — replaces the conflicting repository, transaction, checksum, bundle and Alias A clauses in the original freeze.
- **Work Package:** WP-0 / WP-8; actual task dependencies and thin wiring PRs are owned by [document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md).
- **Contract State:** `SPECIFIED` *(design handoff label per SD §14.1 only — NOT a canonical TaskStore `done` state and NOT a `merged`, `deployed`, or `accepted` runtime claim; no application code, database migrations, dependency locks, or deployments are modified by this freeze document)*
- **Original Owner / Reviewer attribution:** `Antigravity` / `Claude` (historical v1 attribution, not approval of this correction). Changed interfaces require regenerated contract fixtures and the normal current review/CI evidence before implementation freeze is treated as accepted.
- **Parent Authorities:**
  - [SD v2.3 §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract)
  - [ADR 2.1 — Scope Decision & Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
  - [Existing Entry Points & Retirement Ledger (§§3, 4, 6, 7)](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md)
  - [Agent Work Packages & Dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md)

## Verified Source Baselines & Cross-Stream Boundaries

**Correction baseline:** Pantheon `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e`; execute-plans `03484ef46bdfeb953468ab39fce39f811b631ee6`. The table and original line references below preserve the v1 inspection provenance. Current implementation differences are explicitly recorded in §1.1 and [document 09](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md); historical absences are not repeated as current facts.

| Artifact / Repository | Exact Verified Identity | Role in This Freeze |
|---|---|---|
| Original `ajoe734/pantheon` inspection | `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` | Inspected `TradingRoomService`, `TradingRoomStore`, `PostgresTradingRoomStore`, `workspaces.py`, `router.py`, `widget_registry.py`, `identity/scope.py`, `models.py`, `trading_data/service.py`, `storage-manifest.json`, and route snapshots |
| Original `ajoe734/execute-plans` inspection | `d6c109ad29975d64d5227759f92c26c6888ddc14` | Inspected `tradingRoom.ts`, `TradingRoomWorkspace.tsx`, `GlobalDrawers.tsx`, `TradingDeskLayout.tsx`, `WorkspaceGridEditor.tsx`, unit tests, and E2E specs |
| Canonical Widget Registry baseline | `services/control-plane/specs/agora/widget_registry.v1.json` (`sha256:add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4`) | Exact Registry file-byte digest rechecked at the correction baseline; wire spelling and algorithm belong to Schema Freeze |
| Bundle predecessor and target | `services/control-plane/specs/agora/bundle_index.v1_14.json`; target `bundle_index.v1_15.json` is absent at the correction baseline | One successor bundle extends `v1_14` and combines Library `v16`, Registry/chart `v3_1`, and other required groups. The Canonical Contract Owner rechecks that `v1_15` is unused before claiming it and updates every producer/consumer together (§5) |

### Explicit Scope Guard & Deferred Commercial Boundary

- **In scope (frozen here):** Personal Widget & Workspace Template collection, private drafts, authorized discovery/search, explicit sharing grants, tenant publication with sanitization preview, recipient-bound installation/reuse/upgrade/rollback/uninstall coordinated by the existing `LibraryService` through the single Workspace revision operation, portable `agora.library.package.v1` export/import, exact dependency pinning, deprecation/unlisting/safety revocation, Doc 06 §10 writer/scale/retention budgets, Doc 07 §4 atomic CAS/`If-Match`/idempotency gap closure, and complete `get_strategy_workspace` GET alias inventory with bounded `TEMP_COMPAT` retirement.
- **Deferred (out of scope):** Commercial marketplace payments, commissions, seller settlement, and paid billing/subscriptions remain **DEFERRED**. Optional in-product `follow_updates` preference on `agora.library_collections` is non-commercial read-time update visibility and IS in scope.
- **No parallel authority:** No new microservice, no second Widget definition registry, no second recipe store, no second workspace mutation writer, and no new background scheduler are authorized.

### Cross-Stream Contract vs Runtime Dependencies

| Boundary | Corrected design contract | Required implementation dependency |
|---|---|---|
| Atomic CAS, `If-Match`, request-hash idempotency and Workspace mutation | One transaction through `WorkspaceRevisionPort` and a shared UoW, preserving the existing Workspace operation and API | Existing atomic helpers are reusable source groundwork. The port and shared-connection adapter, normalized receipt persistence and real PostgreSQL crash/concurrency evidence are still required |
| Library relational schema, access predicates, API, export/import, recipient binding and budgets | `PostgresLibraryRepository` owns normalized Library tables in the same database/schema; `LibraryService` owns the existing operations | Repository/migration task follows the seam contract in document 08. Existing `library-v1` JSONB storage is not accepted as this target |
| Schema/Registry/data contracts | Library dispatches on pinned schema and Registry versions; the package/API version remains `agora.library.package.v1` / `agora.library.v1` | Schema Freeze owns checksum and ChartSpec 2.1 `params` (historical 2.0 `args` reader); Data/Factor Freeze owns semantic-source resolution, series and PIT. Successor fixtures depend on their merged contract PR |
| Plugin activation and revocation | D1 is governance; Registry descriptor validators are reusable groundwork, not an executable D1 pipeline | WP-7 implements proposal/review traceability, reviewed artifact/allowlist CI, host lifecycle and revocation through existing delivery systems. Library consumes those authorities |
| Alias A removal | Canonical Alias B remains the one strategy-path read operation | Document 08's **Alias retirement wiring PR**, accountable to WP-8 Backend Workspace lifecycle, `depends_on` actual FE caller-migration tasks; prerequisite for overall acceptance |

---

## 1. Closure of Doc 07 §4 Persistence, Atomic CAS, `If-Match`, and Idempotency Gaps

### 1.1 Deployed vs Test Backend Truth and Single Selected Atomic Model (SD §14.4)

The original freeze inspected the following source configuration. Its line numbers belong to the historical baseline; the correction confirms the factory/compose distinction, not the live hosted environment:

| Surface | Verified Source Path & Line | Configured Backend |
|---|---|---|
| Local / dev compose | `docker-compose.yml:1661` | `AGORA_TRADING_ROOM_STORE_BACKEND: ${AGORA_TRADING_ROOM_STORE_BACKEND:-postgres}` |
| Control-plane compose | `docker-compose.control.yml:258` | `AGORA_TRADING_ROOM_STORE_BACKEND: ${AGORA_TRADING_ROOM_STORE_BACKEND:-postgres}` |
| Staging compose | `deploy/staging/docker-compose.staging.yml:244` | `AGORA_TRADING_ROOM_STORE_BACKEND: postgres` |
| Production compose | `deploy/production/docker-compose.prod-control.yml:233` | `AGORA_TRADING_ROOM_STORE_BACKEND: postgres` |
| Store factory default | `services/control-plane/bff/agora/trading_room/store.py:1038-1060` (`make_trading_room_store`) | Default `"off"` (`TradingRoomStore`, in-memory) for isolated unit tests; `"postgres"` constructs `PostgresTradingRoomStore(dsn=AGORA_TRADING_ROOM_STORE_DSN, schema=AGORA_TRADING_ROOM_STORE_SCHEMA or "agora")` |

> **Evidence boundary:** Compose declarations prove target configuration in source; hosted runtime durability proof remains a separate delivery gate.

#### Current implementation and selected corrected architecture

At `ead9b7c...`, `store.py:PostgresTradingRoomStore` has two state IDs in `trading_room_store_state`: `trading-room-v1` for Workspace state and a separate **global `library-v1` JSONB value**. `_call` avoids the Workspace lock for Library-only operations but reads/rewrites the Library value as a whole. `library_service.py:LibraryService.__init__` receives the whole `TradingRoomService` and assigns `self.store = trading_room_service.store`; `search_library` scans dictionary rows. `library_store.py` already has atomic Workspace/Library commits and request-hash replay. Those improvements must be preserved; normalization remains missing. The source also stores separate `libprev_*` preview records in `LibraryStoreMixin._lib_previews` (`LibraryService._preview_row` / `_put_preview`) rather than canonical Workspace proposals. `create_trading_room_router` accepts `library_entitlement_fn=None`, and `agora/router.py` does not inject it at this pin; `_allowed_sources` returning `None` currently makes missing-source checks pass. These are required correction inputs, not authorized alternate lifecycles or entitlement proof. The source's 512 MiB ceiling is checked **per tenant**, so several tenants can exceed the one global value's capacity. It is neither a global encoded-size guard nor acceptance of the 64 GiB design.

**Selected deployed design: normalized `PostgresLibraryRepository` + narrow `WorkspaceRevisionPort` + one PostgreSQL unit of work, inside the existing BFF process and `agora` schema.** Memory tests use equivalent transaction/rollback ports. A new deployed service, a second Library application implementation and a second Workspace writer are not part of this change.

- `LibraryService` remains the single operation owner. Inject the Library repository, Workspace revision port, shared unit-of-work factory and existing identity/Registry policy interfaces. Remove the whole-`TradingRoomService`/`.store` dependency. The repository neither subclasses nor mixes into `TradingRoomStore` and cannot access its full domain state.
- `PostgresLibraryRepository` reads and writes normalized `agora.library_*` tables and shared `agora.trading_room_idempotency` receipts. Search runs bounded indexed SQL with authorization predicates before pagination/counts/projection; it does not hydrate all tenant assets into Python.
- `WorkspaceRevisionPort` wraps the existing canonical Workspace preview/revision operation. Its legacy PostgreSQL adapter can still lock/update `trading-room-v1`; only that adapter understands this storage detail. Library-only reads/mutations never acquire the global Workspace lock. Moving directories alone does not satisfy these dependency boundaries.
- `LibraryService` opens one shared UoW. The repository and Workspace adapter receive **the same connection and transaction**; neither opens a nested independent connection nor commits early. Workspace CAS/version/proposal/decision, Library pins/quotas/search/local audit and the completed idempotency receipt commit or roll back together. API paths and response semantics in §3 stay unchanged.
- No durable pending/apply state machine is selected. A failure before commit produces no receipt or active installation; a lost response after commit is recovered by replay. If external audit delivery needs a durable effect, append a bounded effect to the **existing outbox on the same connection**, then use that outbox's established delivery owner and retention manifest. There is no new reconciliation or polling scheduler.

**Deterministic lock order, required for every participating writer:**

1. Acquire a transaction-scoped advisory lock for `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`, then look up the completed receipt. Derive the lock key from the first 8 bytes of SHA-256 of the UTF-8 canonical JSON array of those five strings, interpreted as a signed big-endian 64-bit integer. Hash collisions only serialize unrelated operations; receipt identity always uses the full composite primary key. This serializes absent keys without a durable placeholder receipt. Authenticate and reauthorize the receipt/resource scope before returning any replay. Matching committed hashes reconstruct the immutable response under §1.6 before quota reservation or Workspace CAS; different hashes fail. A replay may fail current read/export authorization, but must never rerun the committed mutation.
2. Lock/create `library_quota_usage` rows in `tenant:<tenant_id>` then `user:<tenant_id>:<user_id>` order for a Library mutation, followed by any additional affected principals in stable key order. Reserve quota before committing any change.
3. If the operation changes Workspace/revision/proposal state, the Workspace adapter locks its authoritative record and verifies CAS. With the current adapter this is `trading-room-v1 FOR UPDATE`. Library-only operations skip this step.
4. Lock `library_assets` by `asset_id ASC`, then `library_releases` by `release_id ASC`, then `library_installations` by `installation_id ASC`. Grants, revision and search mutations take their parent asset/release lock; row sets are sorted. Do not reacquire an earlier-class lock from a later callback.
5. Recheck authenticated scope, current grants/publication/revocation and all preconditions under those locks; apply normalized writes and the canonical Workspace mutation, local audit and any existing-outbox effect. Insert the **completed** receipt with exact status/ETag and the §1.6 inline body or immutable descriptor/ref protection, then commit once.

Lock-order checks and two-tenant/concurrent install/revoke tests must demonstrate bounded contention and deadlock handling; the document itself does not prove deadlock freedom. Transaction retry is bounded and uses the same operation identity. This ordering does not require normalizing unrelated Workspace storage in the Library change.

The test-only memory repository and Workspace adapter implement the same ports under one shared `RLock` and one rollback snapshot of the affected collections. CAS, hash/replay, scope, quota and rollback outcomes must match PostgreSQL. Passing memory tests cannot establish deployed persistence or scale.

### 1.2 Historical Gap Ledger and Corrected Target Obligations

The defect column is explicitly the original `d541fac0b7` inspection. At the correction baseline, atomic helpers, Library routes and models exist (§1.1); the rows below retain their required semantics and are not claims that all five original defects remain absent or that normalized persistence is implemented.

| Doc 07 §4 Gap | Verified Baseline Defect (`d541fac0b7`) | Frozen Target Contract (`SPECIFIED`) |
|---|---|---|
| **Gap 1: Pre-read ETag check & unguarded `upsert_workspace`** | `service.py:422` (`require_workspace_etag`) validates a previously loaded workspace snapshot; `store.py:480` (`upsert_workspace`) accepts no expected version/ETag argument. Concurrent writers can overwrite each other. | Move authoritative CAS **inside** the `FOR UPDATE` / `RLock` transaction via `store.commit_workspace_mutation(...)` accepting `expected_workspace_etag: Optional[str]`, `expected_dashboard_version: Optional[int]`, and `create_if_absent: bool`. Keep `require_workspace_etag` only as a fast pre-check for `428 missing_if_match` syntax; the store transaction is the sole concurrency gate and raises `WorkspaceConflictError` (`412 PRECONDITION_FAILED`) on mismatch. |
| **Gap 2: Non-atomic multi-call `persist_workspace_with_version`** | `service.py:480` calls `store.upsert_workspace(...)` then `store.record_workspace_version(...)` in two separate `PostgresTradingRoomStore._call` transactions; `accept_workspace_proposal` (`service.py:2116-2161`) and `accept_widget_revision_proposal` (`service.py:2776-2820`) execute 4 separate `_call` transactions (workspace, version, proposal status, revision decision log). | Replace multi-call sequences with single-transaction store operations: `commit_workspace_mutation(...)`, `commit_workspace_proposal_acceptance(...)`, `commit_widget_revision_acceptance(...)`, `commit_workspace_rollback(...)`, `commit_proposal_rejection(...)`, and `commit_library_install_apply(...)` / `commit_library_uninstall_apply(...)`. Every workspace write + `TradingRoomDashboardVersion` creation + proposal status transition + `workspace_revision_decisions` entry + Library installation/audit/search update + idempotency receipt commits in **one** transaction. `persist_workspace_with_version` delegates to `commit_workspace_mutation` and stops issuing separate `upsert_workspace` + `record_workspace_version` calls. |
| **Gap 3: Boolean early `check_idempotency` without hash/replay** | `service.py:313` calls `store.check_and_record_idempotency_key` *before* validation/CAS/write and stores only `Dict[str, bool]`, returning `409 IDEMPOTENCY_CONFLICT` even on legitimate network retries of identical requests and permanently poisoning keys after 4xx validation errors. | Replace with `"agora"."trading_room_idempotency"` (and mirrored dict on `TradingRoomStore`). Composite key: `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`. Canonical request hash: `request_sha256 = sha256(canonical_json({"method", "normalized_path", "if_match", "body"}))` using `sort_keys=True, separators=(",", ":"), ensure_ascii=False`. Pre-commit validation/auth/CAS/4xx/5xx failures roll back and write **no** receipt. Committed mutations persist `(request_sha256, response_status, response_etag, inline_body_or_immutable_descriptor)` atomically in the same transaction, using §1.6 for large responses. Retry with same key + same `request_sha256` replays exact persisted status/ETag/body with header `Idempotency-Replayed: true` and **0** new versions, **0** new audit rows, and **0** quota decrement. Same key + different `request_sha256` returns `409 IDEMPOTENCY_CONFLICT` (`detail_type: "idempotency_payload_mismatch"`). |
| **Gap 4: Missing `If-Match` on `accept_workspace_proposal`** | `routes/workspaces.py:135` (`accept_workspace_proposal`), `service.py:2048`, and `execute-plans/src/lib/bff-v1/agora/tradingRoom.ts:1277` (`acceptTradingRoomWorkspaceProposalWithMeta`) have no `If-Match` parameter, unlike `accept_widget_revision_proposal` and `rollback_workspace_version`. | Add `if_match: Optional[str] = Header(default=None, alias="If-Match")` to `routes/workspaces.py:accept_workspace_proposal` and `service.py:accept_workspace_proposal`; extend `execute-plans/src/lib/bff-v1/agora/tradingRoom.ts:acceptTradingRoomWorkspaceProposalWithMeta` to accept `TradingRoomWorkspaceMutationOptions` (`ifMatch`, `idempotencyKey`) via `mutationHeaders(options)`. See §1.3 for exact Create vs Replace rules. |
| **Gap 5: Missing Library persistence owner, schema, and migration** | No Library tables, models, access predicates, or routes exist at `d541fac0b7`. | Corrected by the normalized `PostgresLibraryRepository`, migration/backfill and shared UoW/Workspace revision port specified in §§1–5. Existing routes and `LibraryService` are retained; the `library-v1` JSONB branch is retired. This is the required target, not implementation closure. |

### 1.3 `If-Match` Contract on `accept_workspace_proposal` (Create vs Replace)

1. **Preview capture (`create_workspace_proposal`, `service.py:1906`):**
   - Inspects whether a workspace already exists for `(tenant_id, user_id, strategy_id)` (or explicit `body.workspaceId`).
   - Persists inside `generation_meta` AND returns inside HTTP response `meta`:
     - `acceptanceMode`: `"create"` (no existing workspace) or `"replace"` (targeting an existing workspace).
     - `baseWorkspaceId`: `null` (when `"create"`) or `"<workspace_id>"` (when `"replace"`).
     - `baseWorkspaceEtag`: `'"tr-workspace:none"'` (when `"create"`) or `_workspace_etag(existing_ws)` (when `"replace"`).
     - `baseDashboardVersion`: `0` (when `"create"`) or `int(existing_ws["dashboardVersion"])` (when `"replace"`).
2. **Apply preconditions (`POST /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/accept`):**
   - **Missing or blank `If-Match` header:** Reject with `428 PRECONDITION_FAILED` (`detail_type: "missing_if_match"`, `details_extra: {"expected_mode": acceptanceMode, "current_etag": current_etag_or_none_sentinel}`). Wildcard `If-Match: *` is **rejected** (`412 PRECONDITION_FAILED`, `detail_type: "wildcard_if_match_not_allowed"`).
   - **Initial creation (`acceptanceMode == "create"`):**
     - Client MUST send `If-Match: "tr-workspace:none"`.
     - Inside the `FOR UPDATE` transaction, store checks that NO workspace currently exists for `(tenant_id, user_id, strategy_id)` (or `strategy_version` when scoped).
     - If a workspace was concurrently created after preview: abort and return `412 PRECONDITION_FAILED` (`detail_type: "workspace_already_exists"`, `details_extra: {"current_workspace_id": ws["id"], "current_etag": _workspace_etag(ws), "current_version": ws["dashboardVersion"]}`).
     - If none exists: create workspace at `dashboardVersion = 1`, record `trdv_<ws_id>_v1`, mark proposal `"accepted"`, bind `gen_meta["workspaceId"] = ws["id"]`, record `workspace_revision_decisions` entry, and persist idempotency receipt atomically.
   - **Replacing an existing workspace (`acceptanceMode == "replace"`):**
     - Client MUST send `If-Match: "<exact current workspace ETag>"` (matching `_workspace_etag(current_ws)`).
     - Inside the `FOR UPDATE` transaction, store verifies:
       1. Proposal `status == "preview"` (else `409 RESOURCE_CONFLICT`, `workspace_proposal_not_preview`).
       2. Target workspace still exists and is owned by `(tenant_id, user_id)` (else `404` / `403`).
       3. `supplied_if_match == _workspace_etag(current_ws)` AND `int(current_ws["dashboardVersion"]) == baseDashboardVersion` AND `baseWorkspaceEtag == _workspace_etag(current_ws)` (if any fails → `412 PRECONDITION_FAILED`, `detail_type: "workspace_etag_mismatch"`, `details_extra: {"current_etag": current_etag, "current_version": current_ws["dashboardVersion"], "latest_href": f"/bff/agora/trading-room/workspaces/{ws_id}"}`).
     - Commits updated workspace (`dashboardVersion = baseDashboardVersion + 1`), new `TradingRoomDashboardVersion`, proposal `status = "accepted"`, `workspace_revision_decisions` entry, and idempotency receipt in one transaction.
3. **All other workspace mutations (`PATCH /layout`, `POST /views`, `PATCH /views/{view_id}`, `POST /widgets`, `PATCH /widgets/{widget_id}`, `POST /widget-revision-proposals/{id}/accept`, `POST /versions/{version_id}/rollback`):**
   - Continue requiring exact `If-Match: "<current workspace ETag>"` (`428` if missing, `412` on wildcard or mismatch), now verified atomically **inside** `commit_workspace_mutation` / `commit_widget_revision_acceptance` / `commit_workspace_rollback` along with request-hash idempotency replay.

### 1.4 Crash-Point, Retry, and Concurrency Proof Matrix

| Scenario | Exact Behavior (Shared PostgreSQL UoW and Equivalent Memory Ports) | Observable HTTP / State Outcome |
|---|---|---|
| **Crash before `COMMIT`** (validation, serialization, or DB error mid-transaction) | Transaction rolls back completely. Zero workspace, version, proposal, decision, Library, audit, or idempotency rows written. | `500 INTERNAL_ERROR` (or 4xx on validation); workspace remains at `vN`; client retries cleanly with same `Idempotency-Key`. |
| **Crash after `COMMIT` before HTTP response reaches client** | All mutations, immutable replay refs/payloads and the completed idempotency row are durably committed; current authorization and the persisted shape/hash determine replay. | Client retries with same `Idempotency-Key` and identical payload → `200`/`201` with exact original `ETag` & body + `Idempotency-Replayed: true`; **0** duplicate versions, installations, or audit rows. |
| **Concurrent retry with same `Idempotency-Key` & identical payload** | Request 2 blocks on the transaction-scoped idempotency advisory lock / shared `RLock` until Request 1 commits, then reads the committed receipt by its full primary key. | Request 1 executes once; Request 2 receives exact replay (`Idempotency-Replayed: true`). |
| **Reuse of `Idempotency-Key` with different payload or `If-Match`** | `request_sha256` differs from committed receipt for `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`. | `409 IDEMPOTENCY_CONFLICT` (`detail_type: "idempotency_payload_mismatch"`, `retryable: false`). |
| **Two concurrent workspace edits with same `If-Match` (different keys)** | Transaction 1 acquires `FOR UPDATE` on `trading_room_store_state`, verifies CAS, commits `v(N+1)`. Transaction 2 acquires lock, observes `v(N+1) != vN` / ETag mismatch, rolls back. | Request 1 → `200`; Request 2 → `412 PRECONDITION_FAILED` (`workspace_etag_mismatch`) with latest ETag and version. |
| **Two concurrent initial-create accepts (`If-Match: "tr-workspace:none"`)** | Transaction 1 creates `v1` for `(tenant_id, user_id, strategy_id)` and commits. Transaction 2 observes existing workspace inside `FOR UPDATE` and rolls back. | Request 1 → `200` (`v1`); Request 2 → `412 PRECONDITION_FAILED` (`workspace_already_exists`). |
| **Validation/auth/CAS failure on first attempt with `Idempotency-Key: K`** | Transaction aborts before writing idempotency receipt. | `400`/`403`/`412`/`422`; key `K` is NOT poisoned and no receipt row is consumed. |
| **Cross-tenant or cross-user workspace mutation attempt** | Authenticated scope from `resolve_canonical_agora_scope(identity)` checked inside transaction before any mutation. | Workspace routes → `403 FORBIDDEN` (`cross_user_workspace_access_forbidden`); Library private routes → `404 RESOURCE_NOT_FOUND` (masked); 0 writes. |

### 1.5 Atomic Operation Ports and Shared Unit of Work

These are target internal interfaces, published by the seam task before dependent repository/wiring PRs. Keep existing public Workspace service/API signatures and route behavior; internal adapters may change. The existing Workspace mutation implementation remains the only writer. Library orchestration calls it through a narrow port, never by taking the entire service/store object.

```python
class LibraryUnitOfWork(Protocol):
    connection: Connection  # one connection; repositories must not commit or replace it
    library: LibraryRepository
    workspace_revisions: WorkspaceRevisionPort
    def __enter__(self) -> "LibraryUnitOfWork": ...
    def __exit__(self, exc_type, exc, tb) -> None: ...  # commit once or rollback everything

class WorkspaceRevisionPort(Protocol):
    def preview(self, *, tx: LibraryUnitOfWork, scope: AuthenticatedScope, request: WorkspacePreviewRequest) -> WorkspacePreview: ...
    def commit_workspace_mutation(self, *, tx: LibraryUnitOfWork, request: WorkspaceMutationRequest) -> AtomicCommitResult: ...

class LibraryRepository(Protocol):
    # Implemented by independent PostgresLibraryRepository / MemoryLibraryRepository.
    def search(self, *, tx: LibraryUnitOfWork, scope: AuthenticatedScope, query: LibrarySearchQuery) -> LibrarySearchPage: ...
    def lock_release(self, *, tx: LibraryUnitOfWork, scope: AuthenticatedScope, release_id: str) -> LibraryRelease: ...
    def write_installation(self, *, tx: LibraryUnitOfWork, installation: LibraryInstallation) -> None: ...
```

`WorkspaceMutationRequest` carries the existing mutation arguments below. Other Library repository methods mirror the existing §3 operations and must use the same transaction/access contract; this sketch is not a new generic CRUD API. The seam PR must publish concrete types and runnable adapter fixtures before downstream writers consume it.

```python
@dataclass(frozen=True)
class IdempotencyContext:
    operation_id: str          # e.g. "accept_workspace_proposal", "library.install.apply"
    resource_scope_id: str     # e.g. workspace_id, proposal_id, asset_id, or strategy_id
    idempotency_key: str       # caller Idempotency-Key header (1..128 ASCII printable chars)
    request_sha256: str        # sha256(canonical_json({method, normalized_path, if_match, body}))

@dataclass(frozen=True)
class AtomicCommitResult:
    replayed: bool
    status_code: int
    etag: Optional[str]
    response_body: Dict[str, Any]
    workspace: Optional[Dict[str, Any]] = None
    version: Optional[Dict[str, Any]] = None
    installation: Optional[Dict[str, Any]] = None

class WorkspaceCasConflictError(Exception):
    def __init__(self, reason: str, *, current_etag: Optional[str], current_version: Optional[int], current_workspace_id: Optional[str] = None) -> None: ...

class IdempotencyPayloadMismatchError(Exception):
    def __init__(self, *, operation_id: str, idempotency_key: str) -> None: ...

# Internal request for the one WorkspaceRevisionPort.commit_workspace_mutation method.
# Public Workspace APIs retain their existing fields; the adapter maps them once.
@dataclass(frozen=True)
class WorkspaceMutationRequest:
    tenant_id: str
    user_id: str
    workspace_id: Optional[str]
    expected_etag: Optional[str]
    expected_dashboard_version: Optional[int]
    create_if_absent: bool
    strategy_id_for_create: Optional[str]
    idempotency: Optional[IdempotencyContext]
    mutate_fn: Callable[[Optional[Dict[str, Any]]], Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]], Optional[Dict[str, Any]], int, Dict[str, Any]]]
    # mutate_fn(current_workspace) -> (next_workspace, version_kwargs,
    # proposal_update, decision_entry, http_status, response_body)

# Existing Workspace rejection operation also joins the same transaction adapter:
def commit_proposal_rejection(
    self,
    *,
    tenant_id: str,
    user_id: str,
    tx: LibraryUnitOfWork,
    proposal_kind: Literal["workspace_proposal", "widget_revision_proposal"],
    proposal_id: str,
    reason: str,
    now: str,
    idempotency: Optional[IdempotencyContext],
) -> AtomicCommitResult: ...
```

- `mutate_fn` runs **inside** the `FOR UPDATE` / `RLock` transaction on the freshly loaded authoritative workspace record so derived fields (`dashboardVersion`, `_touch_workspace`, `beforeSpec` hash verification, and ETag) are computed against live locked state, never against a stale pre-read snapshot.
- Preserve the current `commit_library_workspace_operation` atomic semantics while moving Library orchestration behind the `LibraryService` UoW and the narrow ports. Library publication/revocation/quota checks and normalized pin/audit/search writes participate in the same transaction as the existing Workspace CAS/version/proposal/decision operation. Retire the old mixin/global-JSONB implementation after callers switch; do not retain two authoritative apply paths.

---

### 1.6 Exact replay with bounded receipts and immutable payload references

The **4 KiB receipt budget is not a 4 KiB limit on the public response**. A Library export can be 256 KiB and a Workspace response can reference a larger retained immutable version. The current `_record_receipt` truncates large bodies to `_ref`, while `LibraryService.render_result` may call `get_asset` / `_build_package` on current state. That source behavior is not exact replay and must be replaced; a retry after a later edit must not return a different payload, timestamp or ETag.

| Internal receipt mode | Persisted content | Replay rule |
|---|---|---|
| `inline` | Original small body plus status/ETag, shape/serializer identity, body SHA-256 and byte count within the 4 KiB logical receipt budget | Return the original serialized body after current authorization |
| `immutable_refs` | Closed `agora.idempotency-replay.v1` descriptor within that same 4 KiB budget | Resolve exact immutable refs, assemble the versioned response and verify its byte count/hash before returning original status/ETag/body |

The descriptor fixes `descriptor_version`, `response_shape_id`, `serializer_version`, `body_sha256` (raw lowercase 64-hex), `body_bytes`, the original operation's bounded frozen envelope fields and at most **8** typed immutable references. Each ref has an allowed kind (`library_revision`, `workspace_version`, or `receipt_payload`), exact identity/version and digest. `response_shape_id` selects only the closed generated response of an existing §3/Workspace operation; no generic template, arbitrary JSONPath, expression or serializer plugin is accepted. The canonical response serializer is versioned UTF-8 JSON (`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False`, finite numbers only). Persist original `exported_at`, response metadata and other nondeterministic fields. Never substitute a new clock value, latest revision, current installation status or mutable release listing. This is internal receipt storage, not another public response format.

When existing immutable owner versions and bounded frozen fields suffice, reference them without another payload copy. Otherwise persist **at most one** immutable `trading_room_idempotency_payloads` artifact of at most **256 KiB** for that receipt, in the same database/schema/UoW. It is a frozen response fragment/package of the shared receipt owner, not another Library definition/store or external object-storage service. Larger Workspace content is referenced through its existing immutable version; fail admission before commit if the closed response cannot be represented within the bounded descriptor/artifact and existing owner response limits.

Before commit, construct the emitted body through this same replayer, verify its shape/byte count/hash, reserve retention bytes, persist artifact/ref protection and receipt, then commit the business effect once. Replay first authenticates and reauthorizes receipt/resource/export scope; loss of access returns the normal masked/denied result with no mutation. Otherwise replay performs **zero** new quota/audit/artifact writes and skips fresh Workspace CAS. Missing/hash-mismatched immutable data is an integrity failure, never permission to re-execute the mutation or fetch mutable latest state.

Protect referenced artifacts, exact Workspace/Library versions and the serializer/shape implementation until the last referring receipt's **7-day expiry**. Existing bounded cleanup removes expired receipts first, then unreferenced replay payloads; normal draft/release/Workspace cleanup honors those references. New replay payloads share the existing **32 MiB/user retained payload** and **64 GiB/tenant aggregate** budgets, counting unique bytes once. The artifact bytes, descriptor bytes, any newly retained canonical-version bytes and measured database/index overhead are all reserved before commit; existing already-accounted bytes are not counted twice. A mutation needing a new replay payload consumes the existing **20 payload-writing operations/user/day** allowance as well as the 200 total mutation allowance. At most one new payload per receipt and 1,400 retained receipts means at most 1,400 retained payload artifacts/user, subject to the stricter shared byte cap. Historical legacy receipts without recoverable original bytes are migration defects, not fixtures to silently rewrite.

## 2. Frozen Library Data Model, Normalized PostgreSQL Schema, Keys, Indexes, and Access Predicates

### 2.1 Authority Mapping & Non-Duplication Invariants

| Logical Object | Canonical Authority (Reused — Never Duplicated) | Library Table / Responsibility |
|---|---|---|
| Widget definition & renderer/data/interaction allowlists | A3 Canonical Registry (`services/control-plane/specs/agora/widget_registry.v1.json`, successor `widget_registry.v2` via WP-2) | Read-only reference via `(widget_type, registry_version, registry_checksum)`; Library never defines or weakens allowlists |
| Widget configuration | Published WidgetSpec 2.0 / 2.1 readers and Workspace projection; new-write target **WidgetSpec 2.2 + ChartSpec 2.1** from Schema Freeze | `agora.library_asset_revisions.canonical_payload` stores immutable validated snapshot + `content_sha256` |
| Workspace template | `DashboardRecipeV2` (`https://pantheon/agora/dashboard_recipe/v2`) / `TradingRoomViewSpec[]` with declared `parameter_slots` | `agora.library_asset_revisions.canonical_payload` stores sanitized recipe/views + slots; active workspaces remain solely under the existing Workspace revision authority, accessed through its port |
| Asset identity & private draft pointer | Existing Library application owner / independent normalized repository | `agora.library_assets` (stable `asset_id`, kind, visibility, owner, status) |
| Immutable publication release | Existing Library application owner / independent normalized repository | `agora.library_releases` (monotonic `release_number`, SemVer `release_version`, sanitized `revision_id` FK, `dependency_lock`, `publication_state`) |
| Explicit sharing grants | Existing Library application owner / independent normalized repository | `agora.library_access_grants` (tenant-scoped user/role/group grants) |
| Personal collection & update-following preference | Existing Library application owner / independent normalized repository | `agora.library_collections` (bookmarks, personal folders/tags, `follow_updates` boolean — never copies payload or grants access) |
| Installed pin & workspace binding | Existing Library application owner / independent normalized repository | `agora.library_installations` (exact pinned `release_id`, `dependency_lock`, `recipient_bindings`, `workspace_id`, `workspace_version_id`) |
| Authorized search projection | Existing Library application owner / independent normalized repository | `agora.library_search_index` (bounded 2 KiB rows, zero per-recipient duplication of shared releases) |
| Shared idempotency & audit & quotas | Existing Library application owner / independent normalized repository | `agora.trading_room_idempotency`, `agora.library_audit_events`, `agora.library_quota_usage` |

### 2.2 Exact Relational Schema in `"agora"` Schema (DDL-Grade Contract)

All tables are in `"${AGORA_TRADING_ROOM_STORE_SCHEMA}"` (default `"agora"`) on `AGORA_TRADING_ROOM_STORE_DSN`, accessed by the independent `PostgresLibraryRepository`. The **target** versioned migration is `services/control-plane/bff/agora/trading_room/migrations/001_agora_library_and_idempotency.sql`; it does not exist at the correction baseline. It must be delivered with migration/backfill verification, not described as already applied or hidden inside `PostgresTradingRoomStore._bootstrap()`.

Reuse the existing release migration contract: versioned SQL, exact migration bytes/digest in `migration-spec.json`, and live catalog readback (`scripts/deploy/prod_preflight.py` and `deploy/staging/pantheon-staging-collect-gates`). Those tools explicitly do not establish a pre-existing `schema_migrations` ledger. Any added migration bookkeeping needs an explicit, compatible migration-owner change; do not invent evidence that a runner/ledger already exists.

**Required migration/cutover sequence:**

1. Create and verify normalized tables, constraints and indexes from the versioned SQL. Keep current Library API behavior during preparation.
2. Run a bounded, restartable backfill under the existing migration/deployment owner. Capture **both** `trading-room-v1` and `library-v1` with their source digests. `LibraryStoreMixin._rcpt` selects `_lib_receipts` in `library-v1` for Library-only operations and `_idempotency_receipts` in `trading-room-v1` for Workspace/cross-domain operations. Migrate both sets of non-expired receipts to one normalized authority, preserving full scoped key, request hash/algorithm, status/ETag/result, original timestamps/expiry and immutable replay refs. Identical duplicate keys deduplicate only after exact verification; conflicting hashes/results block cutover. A committed install receipt must not disappear merely because it is absent from `library-v1`.
3. Migrate assets/revisions/releases/grants/collections/installations/audit without changing public IDs or pins. Convert live source `libprev_*` objects from `_lib_previews` to canonical Workspace/Widget proposals via `WorkspaceRevisionPort` on the migration UoW, preserving base ETags, bindings, expiry, original operation IDs and bounded old-ID mapping in existing proposal metadata. No second preview table/lifecycle remains. Rebuild authorized search/quotas and retain revocation tombstones. Reconstruct legacy replay payloads only from recoverable original immutable records, never today's asset/export. Unrecoverable `_truncated` results block a claim of replay-equivalent cutover and require an explicit existing-owner migration/retirement disposition; never discard their keys and rerun a committed effect.
4. At final cutover, gate **all affected Workspace and Library mutation writers**, including proposals/previews and receipt cleanup, through the existing deployment operation; fence incompatible old BFF instances before resuming writes. Acquire legacy rows in their existing order: **`trading-room-v1 FOR UPDATE` first, then `library-v1 FOR UPDATE`**. Reconcile final digests and both receipt sets; validate tenant-scoped counts/keys/content/lock hashes, canonical proposal refs, ACL queries, quotas and exact replay of Library-only, Workspace-only and already-committed install operations. Atomically switch shared receipt authority and Library persistence so no new commit lands in an omitted old dictionary. This gated maintenance order applies to the legacy snapshot; ordinary normalized operations retain §1.1 order.
5. Before writes resume, failure leaves the old writer authoritative and rolls back cutover. After normalized writes resume, rollback requires a tested reverse migration or restore/replay plan covering **both** Workspace and Library receipts; stale JSONB copies cannot become a fallback writer. Record both source digests, SQL digest, parity artifact and release/commit identities. No permanent dual writer or new scheduler is introduced.
6. Delete the `library-v1` runtime reader/writer, `_LIBRARY_STATE_ID`, Library hydration/serialization branch and PostgreSQL mixin coupling. Remove `_lib_receipts` / `_idempotency_receipts` as durable receipt reader/writer authorities after parity verification. Keep the legacy Workspace state adapter and its Workspace/version/proposal semantics. Delete the retired Library row after required backup/retention checks; keep only a bounded migration backup. Update `storage-manifest.json` to normalized physical tables and measured costs, removing the conditional “normalize only if near 1 GiB” exemption.

**Remaining boolean pre-mark callers are separately verified work.** At the correction source `TradingRoomService.check_idempotency` is defined at line 417 and called by `record_trader_decision` (851), `submit_intent_handoff` (1604), `withdraw_intent` (2024), `create_workspace_proposal` (2121), `reject_workspace_proposal` (2440), `create_widget_revision_proposal` (2831), `reject_widget_revision_proposal` (3103) and `evaluate_workspace_revision_triggers` (3417). Inventory each operation's actual effect/transaction owner; replace early boolean marks with that operation's canonical atomic receipt/outbox contract before treating shared receipt cutover as complete. These are not all Library/Workspace mutations: preserve decision/intent rules and broker/approval boundaries instead of moving them into Library or blindly deleting methods. Historical boolean-only keys have no request/result proof and cannot become fabricated successful replay receipts. Any retained reject-only compatibility guard must name its owner, consumers, retirement condition and have no new boolean writes. Remove superseded live pre-mark branches after caller migration, with proof that a failed new first attempt does not poison its key.

The following DDL is the target contract. All JSONB columns contain **one bounded record/payload**, never an all-tenant Library document.

#### Table 1: `"agora"."trading_room_idempotency"` (Shared by Workspace + Library Mutations)
- **Columns:**
  - `tenant_id TEXT NOT NULL`
  - `user_id TEXT NOT NULL`
  - `operation_id TEXT NOT NULL`
  - `resource_scope_id TEXT NOT NULL`
  - `idempotency_key TEXT NOT NULL CHECK (char_length(idempotency_key) BETWEEN 1 AND 128)`
  - `request_sha256 CHAR(64) NOT NULL`
  - `state TEXT NOT NULL CHECK (state = 'completed')`
  - `response_status INTEGER NOT NULL`
  - `response_etag TEXT`
  - `response_mode TEXT NOT NULL CHECK (response_mode IN ('inline', 'immutable_refs'))`
  - `response_body JSONB` *(only for inline original response)*
  - `replay_descriptor JSONB` *(only for immutable refs; closed §1.6 descriptor)*
  - `response_sha256 CHAR(64) NOT NULL`, `response_bytes BIGINT NOT NULL CHECK (response_bytes > 0)`
  - `response_shape_id TEXT NOT NULL`, `serializer_version TEXT NOT NULL`
  - `replay_payload_sha256 CHAR(64)`, `replay_payload_shape_id TEXT`, `replay_payload_serializer_version TEXT` *(nullable FK to the one optional immutable replay payload; must equal its descriptor ref)*
  - `receipt_bytes INTEGER NOT NULL CHECK (receipt_bytes BETWEEN 1 AND 4096)` *(computed server-side and independently validated against canonical receipt encoding at insertion; not caller-supplied and not a 4 KiB public-response limit)*
  - `CHECK ((response_mode = 'inline' AND response_body IS NOT NULL AND replay_descriptor IS NULL) OR (response_mode = 'immutable_refs' AND response_body IS NULL AND replay_descriptor IS NOT NULL))`
  - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
  - `expires_at TIMESTAMPTZ NOT NULL` *(set to `created_at + INTERVAL '7 days'`; only completed receipts are persisted)*
- **Primary Key:** `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`
- **Foreign key:** `(tenant_id, user_id, replay_payload_sha256, replay_payload_shape_id, replay_payload_serializer_version)` references the corresponding immutable payload key with `ON DELETE RESTRICT`; all three optional reference columns are null together or present together.
- **Indexes:**
  - `idx_tr_idem_user_created ON (tenant_id, user_id, created_at DESC)` *(enforces 1,400 retained cap per user)*
  - `idx_tr_idem_expires ON (expires_at) WHERE state = 'completed'` *(daily bounded TTL cleanup)*
  - GIN index over the closed immutable-reference descriptor for owner cleanup/reference checks; those checks also filter tenant/user and unexpired receipts. Receipt insertion/reference protection and ordinary owner cleanup serialize under the existing owner row locks.

#### Shared receipt payload relation: `"agora"."trading_room_idempotency_payloads"`

This bounded immutable relation belongs to the **same shared idempotency repository/UoW**. It is used only when existing immutable owner versions cannot represent an exact response.

- **Columns:** `tenant_id TEXT NOT NULL`, `user_id TEXT NOT NULL`, `payload_sha256 CHAR(64) NOT NULL`, `response_shape_id TEXT NOT NULL`, `serializer_version TEXT NOT NULL`, `payload BYTEA NOT NULL`, `payload_bytes INTEGER NOT NULL CHECK (payload_bytes BETWEEN 1 AND 262144)`, `created_at TIMESTAMPTZ NOT NULL`.
- **Primary key:** `(tenant_id, user_id, payload_sha256, response_shape_id, serializer_version)`; deduplicate only within that authenticated scope after byte/digest verification.
- **Constraints:** `payload_bytes = octet_length(payload)`; immutable after insertion. At most one new payload and 8 total refs/receipt. Normalized receipt reference fields/foreign keys protect this payload; Workspace/Library version references are validated through their owning ports in the same UoW.
- **Retention/count:** at most 1,400 referenced replay payloads/user, sharing the 32 MiB/user payload and 64 GiB tenant ceilings. Artifact/ref/receipt insertion is atomic: no orphan committed payload. Existing bounded cleanup deletes only after no unexpired receipt refers to it. Serializer/shape support has the same retention obligation.
- **Scope:** never serialize an entire Library/Workspace state collection into this relation; original canonical records remain authoritative.

#### Table 2: `"agora"."library_assets"`
- **Columns:**
  - `asset_id TEXT PRIMARY KEY` *(format `liba_<12-hex>` or ULID)*
  - `tenant_id TEXT NOT NULL`
  - `owner_user_id TEXT NOT NULL`
  - `asset_kind TEXT NOT NULL CHECK (asset_kind IN ('widget', 'workspace_template'))`
  - `visibility TEXT NOT NULL CHECK (visibility IN ('private', 'shared', 'tenant_published'))`
  - `status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'deleted_tombstone'))`
  - `title TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 160)`
  - `description TEXT NOT NULL DEFAULT '' CHECK (char_length(description) <= 2000)`
  - `categories TEXT[] NOT NULL DEFAULT '{}'` *(max 8 entries, each <= 48 chars)*
  - `tags TEXT[] NOT NULL DEFAULT '{}'` *(max 16 entries, each <= 48 chars)*
  - `current_draft_revision_id TEXT` *(FK → `library_asset_revisions.revision_id`, NULL when `deleted_tombstone`)*
  - `latest_release_id TEXT` *(FK → `library_releases.release_id`)*
  - `latest_release_number INTEGER NOT NULL DEFAULT 0 CHECK (latest_release_number >= 0)`
  - `sensitivity TEXT NOT NULL CHECK (sensitivity IN ('public_market', 'user_private', 'broker_sensitive', 'restricted'))`
  - `can_export BOOLEAN NOT NULL DEFAULT FALSE`
  - `origin_type TEXT NOT NULL CHECK (origin_type IN ('authored', 'imported', 'copied'))`
  - `origin_ref TEXT` *(source workspace/widget/release ID if authored/copied/imported)*
  - `attribution_verified BOOLEAN NOT NULL DEFAULT FALSE`
  - `metadata_bytes INTEGER NOT NULL CHECK (metadata_bytes <= 4096)`
  - `etag TEXT NOT NULL` *(format `"lib-asset:<asset_id>:v<rev>:<hash8>"`)*
  - `created_at TIMESTAMPTZ NOT NULL`
  - `updated_at TIMESTAMPTZ NOT NULL`
  - `deleted_at TIMESTAMPTZ`
- **Indexes:**
  - `idx_lib_assets_owner ON (tenant_id, owner_user_id, status, updated_at DESC)` *(50 saved assets/user cap check + "My Widgets / My Templates")*
  - `idx_lib_assets_tenant_vis ON (tenant_id, visibility, status, asset_kind)`

#### Table 3: `"agora"."library_asset_revisions"`
- **Columns:**
  - `revision_id TEXT PRIMARY KEY` *(format `librev_<12-hex>`)*
  - `asset_id TEXT NOT NULL REFERENCES "agora"."library_assets"(asset_id) ON DELETE RESTRICT`
  - `tenant_id TEXT NOT NULL`
  - `owner_user_id TEXT NOT NULL`
  - `revision_number INTEGER NOT NULL CHECK (revision_number >= 1)`
  - `revision_kind TEXT NOT NULL CHECK (revision_kind IN ('private_draft', 'sanitized_publication'))`
  - `canonical_schema_id TEXT NOT NULL` *(e.g. `https://pantheon/agora/widget_spec/v2`, `https://pantheon/agora/dashboard_recipe/v2`, or WP-2 successor URI)*
  - `canonical_payload JSONB NOT NULL`
  - `content_sha256 CHAR(64) NOT NULL`
  - `dependency_lock JSONB NOT NULL`
  - `parameter_slots JSONB NOT NULL DEFAULT '[]'::jsonb`
  - `required_sources TEXT[] NOT NULL DEFAULT '{}'`
  - `sensitivity TEXT NOT NULL CHECK (sensitivity IN ('public_market', 'user_private', 'broker_sensitive', 'restricted'))`
  - `can_export BOOLEAN NOT NULL DEFAULT FALSE`
  - `payload_bytes INTEGER NOT NULL CHECK (payload_bytes BETWEEN 2 AND 262144)` *(256 KiB ceiling; each constituent widget config also validated <= 131072 bytes / 128 KiB per SD §8.5)*
  - `created_at TIMESTAMPTZ NOT NULL`
  - `prunable_after TIMESTAMPTZ` *(NULL for current draft or referenced by any release/installation/unexpired replay receipt; set to `now() + INTERVAL '30 days'` when superseded and unreferenced)*
- **Unique Constraints:** `UNIQUE (asset_id, revision_number)`
- **Indexes:**
  - `idx_lib_revs_asset_rev ON (asset_id, revision_number DESC)` *(enforces 20 retained revisions per asset)*
  - `idx_lib_revs_owner_bytes ON (tenant_id, owner_user_id, payload_bytes)` *(enforces 32 MiB/user retained payload cap)*
  - `idx_lib_revs_prunable ON (prunable_after) WHERE prunable_after IS NOT NULL`

#### Table 4: `"agora"."library_releases"`
- **Columns:**
  - `release_id TEXT PRIMARY KEY` *(format `librel_<12-hex>`)*
  - `asset_id TEXT NOT NULL REFERENCES "agora"."library_assets"(asset_id) ON DELETE RESTRICT`
  - `tenant_id TEXT NOT NULL`
  - `publisher_user_id TEXT NOT NULL`
  - `release_number INTEGER NOT NULL CHECK (release_number >= 1)`
  - `release_version TEXT NOT NULL CHECK (release_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$')` *(exact SemVer — no `latest`, ranges, or wildcards)*
  - `compatibility_class TEXT NOT NULL CHECK (compatibility_class IN ('patch', 'minor', 'major'))`
  - `revision_id TEXT NOT NULL REFERENCES "agora"."library_asset_revisions"(revision_id) ON DELETE RESTRICT` *(MUST reference a `revision_kind = 'sanitized_publication'` row — never a `private_draft`)*
  - `content_sha256 CHAR(64) NOT NULL`
  - `dependency_lock JSONB NOT NULL`
  - `publication_state TEXT NOT NULL CHECK (publication_state IN ('published', 'deprecated', 'unlisted', 'revoked', 'retired_tombstone'))`
  - `visibility TEXT NOT NULL CHECK (visibility IN ('shared', 'tenant_published'))`
  - `listing_title TEXT NOT NULL CHECK (char_length(listing_title) BETWEEN 1 AND 160)`
  - `listing_summary TEXT NOT NULL DEFAULT '' CHECK (char_length(listing_summary) <= 2000)`
  - `categories TEXT[] NOT NULL DEFAULT '{}'`
  - `tags TEXT[] NOT NULL DEFAULT '{}'`
  - `thumbnail_ref TEXT` *(synthetic/authorized public example asset ref only; never private query results)*
  - `replacement_release_id TEXT REFERENCES "agora"."library_releases"(release_id)`
  - `deprecation_reason TEXT`
  - `revocation_reason TEXT`
  - `revoked_at TIMESTAMPTZ`
  - `revoked_by TEXT`
  - `unlisted_at TIMESTAMPTZ`
  - `listing_bytes INTEGER NOT NULL CHECK (listing_bytes <= 8192)` *(8 KiB listing metadata cap)*
  - `published_at TIMESTAMPTZ NOT NULL`
  - `updated_at TIMESTAMPTZ NOT NULL`
  - `retired_prunable_after TIMESTAMPTZ` *(NULL for published/revoked/referenced; 30 days after unreference for retired non-revoked releases; revoked tombstones are NEVER pruned)*
- **Unique Constraints:**
  - `UNIQUE (asset_id, release_number)`
  - `UNIQUE (asset_id, release_version)`
- **Indexes:**
  - `idx_lib_rel_tenant_state ON (tenant_id, publication_state, visibility, published_at DESC)` *(enforces 10,000 tenant release cap)*
  - `idx_lib_rel_asset_num ON (asset_id, release_number DESC)` *(latest eligible version lookup)*
  - `idx_lib_rel_revoked ON (tenant_id, publication_state) WHERE publication_state = 'revoked'`

#### Table 5: `"agora"."library_access_grants"`
- **Columns:**
  - `grant_id TEXT PRIMARY KEY` *(format `libgr_<12-hex>`)*
  - `asset_id TEXT NOT NULL REFERENCES "agora"."library_assets"(asset_id) ON DELETE CASCADE`
  - `tenant_id TEXT NOT NULL`
  - `principal_type TEXT NOT NULL CHECK (principal_type IN ('user', 'role', 'group'))`
  - `principal_id TEXT NOT NULL CHECK (char_length(principal_id) BETWEEN 1 AND 128)`
  - `permission TEXT NOT NULL CHECK (permission IN ('view', 'install', 'export'))` *(cumulative hierarchy: `export` implies `install` implies `view`)*
  - `granted_by_user_id TEXT NOT NULL`
  - `created_at TIMESTAMPTZ NOT NULL`
  - `revoked_at TIMESTAMPTZ`
- **Unique Index:** `uq_lib_grant_active ON (asset_id, principal_type, principal_id) WHERE revoked_at IS NULL`
- **Index:** `idx_lib_grant_principal ON (tenant_id, principal_type, principal_id) WHERE revoked_at IS NULL`

#### Table 6: `"agora"."library_collections"`
- **Columns:**
  - `collection_entry_id TEXT PRIMARY KEY` *(format `libcol_<12-hex>`)*
  - `tenant_id TEXT NOT NULL`
  - `user_id TEXT NOT NULL`
  - `asset_id TEXT NOT NULL REFERENCES "agora"."library_assets"(asset_id) ON DELETE RESTRICT`
  - `pinned_release_id TEXT REFERENCES "agora"."library_releases"(release_id) ON DELETE RESTRICT`
  - `folder_name TEXT NOT NULL DEFAULT 'default' CHECK (char_length(folder_name) BETWEEN 1 AND 64)`
  - `personal_tags TEXT[] NOT NULL DEFAULT '{}'` *(max 16 entries, each <= 48 chars)*
  - `follow_updates BOOLEAN NOT NULL DEFAULT FALSE` *(non-commercial in-product update visibility toggle)*
  - `record_bytes INTEGER NOT NULL CHECK (record_bytes <= 4096)`
  - `created_at TIMESTAMPTZ NOT NULL`
  - `updated_at TIMESTAMPTZ NOT NULL`
- **Unique Constraint:** `UNIQUE (tenant_id, user_id, asset_id)`
- **Index:** `idx_lib_col_user ON (tenant_id, user_id, folder_name, updated_at DESC)` *(enforces 200 collection entries/user cap)*

#### Table 7: `"agora"."library_installations"`
- **Columns:**
  - `installation_id TEXT PRIMARY KEY` *(format `libins_<12-hex>`)*
  - `tenant_id TEXT NOT NULL`
  - `recipient_user_id TEXT NOT NULL`
  - `workspace_id TEXT NOT NULL`
  - `workspace_version_id TEXT NOT NULL` *(exact `TradingRoomDashboardVersion.id`, e.g. `trdv_<ws_id>_v<n>`)*
  - `asset_id TEXT NOT NULL REFERENCES "agora"."library_assets"(asset_id) ON DELETE RESTRICT`
  - `release_id TEXT NOT NULL REFERENCES "agora"."library_releases"(release_id) ON DELETE RESTRICT`
  - `installed_revision_id TEXT NOT NULL REFERENCES "agora"."library_asset_revisions"(revision_id) ON DELETE RESTRICT`
  - `asset_kind TEXT NOT NULL CHECK (asset_kind IN ('widget', 'workspace_template'))`
  - `pinned_release_number INTEGER NOT NULL CHECK (pinned_release_number >= 1)`
  - `pinned_release_version TEXT NOT NULL CHECK (pinned_release_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$')`
  - `dependency_lock JSONB NOT NULL`
  - `recipient_bindings JSONB NOT NULL` *(recipient-bound slot values & resolved allowed sources — zero author credentials/scope)*
  - `installed_view_ids TEXT[] NOT NULL DEFAULT '{}'`
  - `installed_widget_ids TEXT[] NOT NULL DEFAULT '{}'`
  - `status TEXT NOT NULL CHECK (status IN ('active', 'upgraded', 'rolled_back', 'uninstalled', 'revoked_blocked'))`
  - `previous_installation_id TEXT REFERENCES "agora"."library_installations"(installation_id)`
  - `source_proposal_id TEXT NOT NULL` *(exact `TradingRoomWorkspaceProposal.proposalId` or `WidgetRevisionProposal.id`)*
  - `record_bytes INTEGER NOT NULL CHECK (record_bytes <= 4096)`
  - `installed_at TIMESTAMPTZ NOT NULL`
  - `updated_at TIMESTAMPTZ NOT NULL`
  - `uninstalled_at TIMESTAMPTZ`
- **Indexes:**
  - `idx_lib_ins_user_status ON (tenant_id, recipient_user_id, status, updated_at DESC)` *(enforces 200 active installation references/user cap)*
  - `idx_lib_ins_workspace ON (tenant_id, recipient_user_id, workspace_id, status)`
  - `idx_lib_ins_release ON (release_id, status)` *(reference check protecting releases/revisions from deletion & fast revocation impact check)*

#### Table 8: `"agora"."library_search_index"`
- **Columns:**
  - `search_row_id TEXT PRIMARY KEY` *(deterministic key: `priv:<asset_id>`, `rel:<release_id>`, or `col:<tenant_id>:<user_id>:<asset_id>`)*
  - `tenant_id TEXT NOT NULL`
  - `entry_kind TEXT NOT NULL CHECK (entry_kind IN ('private_asset', 'shared_release', 'collection_entry'))`
  - `owner_scope_user_id TEXT` *(non-NULL for `private_asset` and `collection_entry`; **NULL** for `shared_release` — guarantees ZERO per-recipient row duplication)*
  - `asset_id TEXT NOT NULL`
  - `release_id TEXT`
  - `visibility TEXT NOT NULL CHECK (visibility IN ('private', 'shared', 'tenant_published'))`
  - `asset_kind TEXT NOT NULL CHECK (asset_kind IN ('widget', 'workspace_template'))`
  - `renderer_modes TEXT[] NOT NULL DEFAULT '{}'` *(values from `builtin`, `chart_spec`, `vega_lite`, `plugin`)*
  - `required_data_sources TEXT[] NOT NULL DEFAULT '{}'`
  - `publisher_user_id TEXT NOT NULL`
  - `categories TEXT[] NOT NULL DEFAULT '{}'`
  - `tags TEXT[] NOT NULL DEFAULT '{}'`
  - `compatibility_status TEXT NOT NULL CHECK (compatibility_status IN ('compatible', 'deprecated', 'requires_upgrade', 'incompatible'))`
  - `search_vector TSVECTOR NOT NULL`
  - `projection_json JSONB NOT NULL CHECK (octet_length(projection_json::text) <= 2048)` *(hard 2 KiB cap per row)*
  - `updated_at TIMESTAMPTZ NOT NULL`
- **Indexes:**
  - `idx_lib_search_tsv ON USING GIN (search_vector)`
  - `idx_lib_search_scope ON (tenant_id, entry_kind, visibility, asset_kind, updated_at DESC)`
  - `idx_lib_search_owner ON (tenant_id, owner_scope_user_id, entry_kind) WHERE owner_scope_user_id IS NOT NULL`

#### Table 9: `"agora"."library_audit_events"`
- **Columns:**
  - `audit_id TEXT PRIMARY KEY` *(format `libaud_<12-hex>`)*
  - `tenant_id TEXT NOT NULL`
  - `actor_user_id TEXT NOT NULL`
  - `correlation_id TEXT NOT NULL`
  - `operation_id TEXT NOT NULL`
  - `operation_type TEXT NOT NULL`
  - `asset_id TEXT`
  - `release_id TEXT`
  - `revision_id TEXT`
  - `installation_id TEXT`
  - `workspace_id TEXT`
  - `workspace_version_id TEXT`
  - `outcome TEXT NOT NULL CHECK (outcome IN ('succeeded', 'denied', 'conflict', 'failed'))`
  - `error_category TEXT`
  - `metadata_bytes_delta INTEGER NOT NULL DEFAULT 0`
  - `payload_bytes_delta INTEGER NOT NULL DEFAULT 0`
  - `summary_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (octet_length(summary_json::text) <= 1536)` *(total row <= 2 KiB; NEVER stores query rows, credentials, or full payloads)*
  - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
  - `expires_at TIMESTAMPTZ NOT NULL` *(default `created_at + INTERVAL '30 days'` operational retention; longer legal/central audit stays under existing audit owner)*
- **Indexes:**
  - `idx_lib_audit_actor_day ON (tenant_id, actor_user_id, created_at DESC)`
  - `idx_lib_audit_expires ON (expires_at)`

#### Table 10: `"agora"."library_quota_usage"`
- **Columns:**
  - `scope_key TEXT PRIMARY KEY` *(`tenant:<tenant_id>` or `user:<tenant_id>:<user_id>`)*
  - `tenant_id TEXT NOT NULL`
  - `user_id TEXT` *(NULL for tenant aggregate row)*
  - `utc_day DATE NOT NULL`
  - `daily_mutations_count INTEGER NOT NULL DEFAULT 0` *(resets when `utc_day < CURRENT_DATE AT TIME ZONE 'UTC'`)*
  - `daily_payload_writes_count INTEGER NOT NULL DEFAULT 0`
  - `retained_assets_count INTEGER NOT NULL DEFAULT 0`
  - `retained_collections_count INTEGER NOT NULL DEFAULT 0`
  - `retained_installations_count INTEGER NOT NULL DEFAULT 0`
  - `retained_releases_count INTEGER NOT NULL DEFAULT 0`
  - `retained_payload_bytes BIGINT NOT NULL DEFAULT 0`
  - `retained_total_bytes BIGINT NOT NULL DEFAULT 0` *(tracks payload + metadata + search + idempotency + audit + measured Postgres overhead factor)*
  - `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`

### 2.3 Authoritative Access Predicates (Enforced Before Projection)

**Required source-entitlement wiring:** `TradingDataService.list_allowlist()` enumerates capabilities; it is not a recipient entitlement decision. The existing data-owner authorization interface must receive authenticated tenant/user scope, selected source/query and dataset requirements, validate Registry/source membership and return an explicit allowed/denied/unavailable result. Inject it through the existing `agora/router.py` → Trading Room router → Library service boundary. An absent callback, `None`, provider exception or unknown source fails closed for activation; a user may still explicitly save a clearly unavailable private draft. Preview and apply both recheck the recipient's entitlement, and live data reads always reauthorize through the same data owner. No cached allowlist or preview result grants data rights.

**Explicit revoke permission:** target the centrally mapped `agora:security:revoke` permission or an already authorized tenant administrator, resolved through `services/control-plane/bff/agora/identity/scope.py` and injected policy. It is a required mapping/wiring change, not a claim that the permission already exists. Retire Library-local ad hoc broad role aliases after caller/policy migration; owning an asset or presenting an unverified `security`/group string does not grant revocation authority. Verified `groups` extraction remains fail closed until supplied by the existing identity owner.

Authenticated scope is resolved exclusively via `services/control-plane/bff/agora/identity/scope.py:resolve_canonical_agora_scope(identity)` returning `(tenant_id, user_id)`, plus authenticated roles exposed by the existing identity policy through an injected scope/policy interface (no call to a private `TradingRoomService` helper) and verified JWT `groups` claim (if present on verified token claims; **never** read from request headers/body).

| Resource / Visibility | Authorized Read / Discovery Predicate | Authorized Install Predicate | Unauthorized Response |
|---|---|---|---|
| `visibility = 'private'` | `row.tenant_id == caller.tenant_id AND row.owner_user_id == caller.user_id AND row.status != 'deleted_tombstone'` | Same as read (owner's own private asset/draft or self-published release) | `404 RESOURCE_NOT_FOUND` (`library_resource_not_found`) — existence masked |
| `visibility = 'shared'` | `row.tenant_id == caller.tenant_id AND (row.owner_user_id == caller.user_id OR EXISTS active grant in library_access_grants matching caller.user_id OR authenticated caller.roles/groups)` | Read predicate + grant permission IN `('install', 'export')` (or owner) + `release.publication_state IN ('published', 'deprecated')` | `404 RESOURCE_NOT_FOUND` if no read access; `403 FORBIDDEN` (`library_install_permission_required`) if only `view` grant exists |
| `visibility = 'tenant_published'` | `row.tenant_id == caller.tenant_id AND release.publication_state IN ('published', 'deprecated')` *(owner may still read their own `unlisted`/`revoked` release detail)* | Same + `release.publication_state IN ('published', 'deprecated')` *(for `deprecated`, requires `acknowledgeDeprecation: true`)* | `404 RESOURCE_NOT_FOUND` across tenants or for non-owner on `unlisted`; `409 RESOURCE_CONFLICT` (`library_release_unlisted` / `library_release_revoked`) on install attempt against known release ID |
| `library_collections` entry | `col.tenant_id == caller.tenant_id AND col.user_id == caller.user_id` **JOIN** active read predicate on underlying asset/release | Collection entry NEVER grants access on its own; if underlying grant was revoked or release unlisted, entry surfaces as `access_status: "unavailable"` without leaking updated private title/payload and blocks install | `404 RESOURCE_NOT_FOUND` for foreign `collection_entry_id` |
| Search / counts / autocomplete / thumbnails | Filter `library_search_index` by `tenant_id = caller.tenant_id` AND (`owner_scope_user_id = caller.user_id` OR `visibility = 'tenant_published'` OR `EXISTS active library_access_grants`) AND joined current asset/release/grant eligibility **before** `COUNT(*)`, pagination, faceting, or snippet extraction (stale index rows never override revoke/unlist/grant removal) | N/A | Zero rows / zero count contribution for unauthorized assets |

---

## 3. Frozen Library API Surface, Export/Import, Recipient Binding, and Revocation Contracts

### 3.1 Complete REST API Surface (Mounted by `create_trading_room_router` via `routes/library.py`)

All routes share `TradingRoomRouteContext` (`extract_identity`, `require_read_role`, `_check_write_auth`, `bff_error`, `utc_now`, `service`), return the standard Agora BFF envelope `{"data": ..., "meta": ctx._meta(...)}`, and set `ETag` on resource reads/writes.

| Operation ID | Method & Exact Path | Required Headers | Service Method (`library_service.py`) | Atomicity & Convergence |
|---|---|---|---|---|
| `library.search` | `GET /bff/agora/library/search` | Auth | `search_library` | Read-only SQL over `library_search_index` with pre-projection access predicate; query params: `q`, `kind`, `scope` (`mine\|collection\|shared\|tenant\|all`), `renderer`, `data_source`, `compatibility`, `publisher`, `category`, `tag`, `page_size` (1..50, default 20), `cursor` |
| `library.assets.create` | `POST /bff/agora/library/assets` | Auth, `Idempotency-Key` | `create_asset` | Creates private asset (`visibility='private'`) + revision 1 (`private_draft`) from workspace widget/workspace ref or canonical spec; single Postgres TX + search + audit + idempotency |
| `library.assets.get` | `GET /bff/agora/library/assets/{asset_id}` | Auth | `get_asset` | Returns asset metadata, authorized releases, update-available indicator, and `ETag`; 404-masked if unauthorized |
| `library.assets.update` | `PATCH /bff/agora/library/assets/{asset_id}` | Auth, `If-Match`, `Idempotency-Key` | `update_asset` | Owner-only; updates metadata and/or appends next `private_draft` revision (`<= 20` retained); CAS on asset `ETag` inside TX |
| `library.assets.delete` | `DELETE /bff/agora/library/assets/{asset_id}` | Auth, `If-Match`, `Idempotency-Key` | `delete_asset` | Owner-only; hard-deletes only if no shared release, installation or unexpired replay reference protects it; otherwise sets `status='deleted_tombstone'` preserving referenced releases/revisions & revocation tombstones |
| `library.assets.publish_preview` | `POST /bff/agora/library/assets/{asset_id}/publish-preview` | Auth | `preview_publish` | Read-only; runs sanitization & redaction scanner on draft payload + metadata; returns `sanitizedPayload`, `redactedFields[]`, `audienceSummary`, `sanitizationRequired: bool`, `previewDigest` (`sha256`), and signed/bounded short-lived `confirmationToken` (15 min TTL, bound to `(tenant_id, user_id, asset_id, draft_revision_id, previewDigest, targetVisibility)`) |
| `library.releases.publish` | `POST /bff/agora/library/assets/{asset_id}/releases` | Auth, `If-Match`, `Idempotency-Key` | `publish_release` | Verifies `confirmationToken` + `previewDigest`; if sanitization modified content, persists a NEW `revision_kind='sanitized_publication'` row so listing NEVER exposes author's private draft revision ID; creates monotonic immutable `library_releases` row + optional initial grants + search row + audit in 1 TX |
| `library.releases.get` | `GET /bff/agora/library/releases/{release_id}` | Auth | `get_release` | Returns immutable release, exact `dependency_lock`, compatibility status for caller, and newer eligible release summary if any |
| `library.releases.deprecate` | `POST /bff/agora/library/releases/{release_id}/deprecate` | Auth, `Idempotency-Key` | `deprecate_release` | Publisher/admin; transitions `published -> deprecated` with optional `replacementReleaseId` & `reason`; updates search `compatibility_status='deprecated'` |
| `library.releases.unlist` | `POST /bff/agora/library/releases/{release_id}/unlist` | Auth, `Idempotency-Key` | `unlist_release` | Publisher/admin; transitions `published|deprecated -> unlisted`; deletes `shared_release` row from `library_search_index` in same TX; denies all new installs (including direct ID & post-preview apply); preserves existing installations |
| `library.releases.revoke` | `POST /bff/agora/library/releases/{release_id}/revoke` | Auth (centrally mapped target `agora:security:revoke` or authorized tenant admin), `Idempotency-Key` | `revoke_release` | Transitions the authoritative release to `revoked` and retains its safety tombstone/version in one bounded TX; removes its shared search row. Install reads derive effective `revoked_blocked` from that authority instead of rewriting every installation. New installs/activation fail immediately against committed state; mounted instances obey the Plugin Runtime freshness/disposal contract. Explicit identity-role mapping and runtime status integration are required |
| `library.grants.put` | `PUT /bff/agora/library/assets/{asset_id}/grants` | Auth, `If-Match`, `Idempotency-Key` | `upsert_grant` | Owner-only; adds/updates explicit `(principalType, principalId, permission)` grant inside same tenant; rejects cross-tenant principals |
| `library.grants.delete` | `DELETE /bff/agora/library/assets/{asset_id}/grants/{grant_id}` | Auth, `Idempotency-Key` | `revoke_grant` | Owner-only; sets `revoked_at = now()`; immediately stops further reads/downloads/installs under that grant |
| `library.collections.list` | `GET /bff/agora/library/collections` | Auth | `list_collections` | Lists caller's personal bookmarks, folders, personal tags, `followUpdates`, and read-time `updateAvailable` badge (computed on Library read — ZERO background polling scheduler) |
| `library.collections.add` | `POST /bff/agora/library/collections` | Auth, `Idempotency-Key` | `add_collection_entry` | Verifies caller read access first; adds bookmark (max 200/user) without copying payload |
| `library.collections.update` | `PATCH /bff/agora/library/collections/{entry_id}` | Auth, `Idempotency-Key` | `update_collection_entry` | Updates `folderName`, `personalTags`, `followUpdates` |
| `library.collections.delete` | `DELETE /bff/agora/library/collections/{entry_id}` | Auth, `Idempotency-Key` | `remove_collection_entry` | Deletes personal bookmark + its `collection_entry` search row only; does NOT affect shared release or installed workspace |
| `library.export` | `POST /bff/agora/library/assets/{asset_id}/export` and `POST /bff/agora/library/releases/{release_id}/export` | Auth, `Idempotency-Key` | `export_package` | Checks separate export permission + A3 sensitivity rules + redaction; returns signed-digest `agora.library.package.v1` JSON (<= 256 KiB); writes bounded audit event |
| `library.import` | `POST /bff/agora/library/import` | Auth, `Idempotency-Key` | `import_package` | Runs 8-step untrusted validation pipeline (§3.3); creates private draft asset (`origin_type='imported'`, `attribution_verified=false` unless publisher release verified locally); NEVER mutates active workspace |
| `library.install.preview` | `POST /bff/agora/library/installations/preview` | Auth, `Idempotency-Key` | `preview_installation` | Resolves release, rechecks auth + `publication_state` + revocation + Registry checksum + recipient source/query/dataset entitlements through the injected scoped data-owner authorization interface, binds `parameterSlots` to recipient context, and delegates through `WorkspaceRevisionPort.preview(tx=...)` to create a canonical `TradingRoomWorkspaceProposal` (for `workspace_template` or full-workspace install) or `WidgetRevisionProposal` / widget-add proposal (for `widget`) with `sourceKind='library_install'` and captured `baseWorkspaceEtag` |
| `library.install.apply` | `POST /bff/agora/library/installations/apply` | Auth, `If-Match`, `Idempotency-Key` | `apply_installation` | Rechecks auth + `publication_state == 'published'` (or acknowledged `deprecated`) + non-revoked + Registry checksum + workspace `If-Match` CAS **inside the single atomic Postgres TX**, committing workspace + `TradingRoomDashboardVersion` + proposal `accepted` + `workspace_revision_decisions` + `library_installations` + audit + idempotency together |
| `library.install.list` / `get` | `GET /bff/agora/library/installations`, `GET /bff/agora/library/installations/{installation_id}` | Auth | `list_installations`, `get_installation` | Lists/gets recipient's installations + read-time `updateAvailable` diff summary (`newerReleaseId`, `newerReleaseVersion`, `compatibilityClass`, `dataDelta`, `rendererDelta`, `factorRuleDelta`) |
| `library.install.upgrade_preview` / `upgrade_apply` | `POST /bff/agora/library/installations/{installation_id}/upgrade-preview`, `.../upgrade-apply` | Auth, (`If-Match` on apply), `Idempotency-Key` | `preview_upgrade`, `apply_upgrade` | Compares installed pin vs target exact release; explicit apply creates new workspace version + new active installation row linking `previous_installation_id` (marking prior `upgraded`); NEVER mutates an existing pin in place |
| `library.install.rollback_preview` / `rollback_apply` | `POST /bff/agora/library/installations/{installation_id}/rollback-preview`, `.../rollback-apply` | Auth, (`If-Match` on apply), `Idempotency-Key` | `preview_rollback`, `apply_rollback` | Validates target prior installation/version lock is compatible, authorized, and NOT revoked; delegates through `WorkspaceRevisionPort` to the existing canonical rollback semantics in the shared UoW + installation pointer update |
| `library.install.uninstall_preview` / `uninstall_apply` | `POST /bff/agora/library/installations/{installation_id}/uninstall-preview`, `.../uninstall-apply` | Auth, (`If-Match` on apply), `Idempotency-Key` | `preview_uninstall`, `apply_uninstall` | Previews removal of selected installed widgets/views while preserving unrelated widgets; explicit apply commits new `TradingRoomDashboardVersion` + `installation.status='uninstalled'` atomically, keeping rollback history intact |

### 3.2 Exact Dependency Lock Envelope (`LibraryDependencyLockV1`)

`registry_checksum` uses **`sha256:` + 64 lowercase hex**, hashing the exact pinned Registry file bytes by the sole algorithm in [Schema Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md). It is not a parsed/re-serialized JSON digest. Existing Library runtime code already uses this prefix; the raw-hex examples in the original freeze were inconsistent. Separate `request_sha256`, `content_sha256`, `package_sha256` and parameter-schema digest contracts remain raw hex where declared.

Historical ChartSpec 2.0 `args` is a reader-only compatibility branch. Newly authored/migrated ChartSpec 2.1 interactions use `params`; rollout and canonical interaction types come from Schema Freeze. Library validates and retains an old immutable pin by its actual version, and creates a new release for migration rather than silently rewriting an old package.

Every persisted `library_asset_revisions.dependency_lock`, `library_releases.dependency_lock`, `library_installations.dependency_lock`, and `agora.library.package.v1` envelope MUST conform to `LibraryDependencyLockV1`:

```json
{
  "lock_schema_version": "1.0",
  "registry": {
    "registry_version": "widget_registry.v1",
    "registry_checksum": "sha256:add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4"
  },
  "widget_definitions": [
    {
      "widget_type": "branch_accumulation_heatmap",
      "renderer_mode": "chart_spec",
      "chart_spec_version": "1.0"
    }
  ],
  "content": {
    "canonical_schema_id": "https://pantheon/agora/widget_spec/v2",
    "revision_id": "librev_01jfk7w8m2a9",
    "content_sha256": "<64-hex-sha256>"
  },
  "plugins": [
    {
      "widget_type": "<string>",
      "plugin_id": "<string>",
      "plugin_version": "<exact SemVer X.Y.Z>",
      "artifact_digest": "sha256:<64-hex>",
      "host_api_version": "<exact SemVer X.Y.Z>"
    }
  ],
  "vega_runtime": {
    "chart_spec_version": "2.1",
    "adapter_contract_version": "<exact SemVer X.Y.Z>",
    "release_build_manifest_ref": "<immutable frontend build/manifest ID>"
  },
  "factor_rules": [
    {
      "rule_ref": "<canonical rule id>",
      "rule_version": "<exact rule version>",
      "rule_digest": "<64-lowercase-hex-from-canonical-factor_rule_digest>",
      "evaluator_semantics_version": "factor_rule_eval.v2",
      "parameter_schema_digest": "<64-hex>"
    }
  ],
  "data_requirements": [
    {
      "data_source_id": "winner_branch.branch_flow_daily",
      "required_fields": ["branch_id", "trade_date", "net_value"],
      "query_param_schema_digest": "<64-hex>",
      "dataset_version": null,
      "dataset_digest": null
    }
  ],
  "constituent_widgets": [
    {
      "widget_slot_id": "<widget id in template>",
      "source_release_id": "<optional exact release_id>",
      "content_sha256": "<64-hex>"
    }
  ]
}
```

Factor `rule_digest` follows `services/registry/factor_rule.py:factor_rule_digest`'s raw lowercase hexadecimal contract, not the Registry checksum prefix. For new chart calculations the dependency lock also pins `evaluator_semantics_version: "factor_rule_eval.v2"` and must agree with `FactorSeriesQueryV2` and its returned execution identity. Historical unversioned releases retain their original bytes/provenance; they are not retroactively labeled v2. Migrating a calculation lock creates an explicit new Library revision/release and uses the supported historical reader until then. Plugin artifact digests retain their separately specified prefixed format.

**Hard Pinning Invariants:**
1. Exact versions only: any `latest`, `*`, `^`, `~`, `>=`, or range token in `release_version`, `plugin_version`, `host_api_version`, `registry_version`, or `rule_version` fails validation with `422 VALIDATION_FAILED` (`detail_type: "library_unpinned_dependency_rejected"`).
2. `dataset_version` / `dataset_digest` remain `null` for live chart sources (pinning a template never freezes live market data); populated only when the bound Factor Rule / research contract requires a frozen dataset.
3. Presentation revisions (layout, colors, labels) increment `revision_number` and `content_sha256` without mutating `factor_rules[].rule_digest`; calculation edits produce a new Factor Rule revision/digest and a new release lock.

### 3.3 Portable Export/Import Contract (`agora.library.package.v1`)

- **Size bounds:** Total UTF-8 JSON package MUST be `<= 262,144` bytes (256 KiB). Every embedded Widget configuration MUST independently satisfy SD §8.5's `<= 131,072` bytes (128 KiB) ceiling. Exceeding either returns `413 REQUEST_TOO_LARGE` (`detail_type: "library_package_too_large"`).
- **Canonical digest rules:**
  - `content_sha256 = sha256(canonical_json(payload))` (`sort_keys=True, separators=(",", ":"), ensure_ascii=False`).
  - `package_sha256 = sha256(canonical_json(envelope_without_package_sha256))`.
- **Separate export permission & A3 sensitivity gate:**
  - Caller MUST hold explicit export permission: owner of asset OR active grant with `permission == 'export'` OR `tenant_published` release where `can_export == true`.
  - Sensitivity matrix:
    - `restricted` (e.g., `related_branch_network`, `branch_migration_sankey`, `insider_branch_probability_graph`): **export DENIED** (`403 FORBIDDEN`, `library_export_forbidden_by_sensitivity`).
    - `broker_sensitive` (e.g., `position_action_queue`, `greeks_risk_grid`, `execution_schedule`): **export DENIED by default** unless explicit tenant policy flag allows sanitized structural-only export with all account/broker fields stripped.
    - `user_private` / `public_market`: export allowed when `can_export == true` AND sanitization passes. Sensitivity rank (`_SENSITIVITY_RANK` in `widget_registry.py:24`) can **never** be lowered on export, publish, copy, or import (`SENSITIVITY_DOWNGRADED`).
- **Mandatory redaction & forbidden-content scanner (shared by Publish Preview, Export, and Import):**
  - Strips/rejects: query result arrays (`rows`, `data`, `records`, `series_data`), credentials/tokens (`Authorization`, `api_key`, `secret`, `token`, `cookie`, `password`, `dsn`), account/broker IDs (`account_id`, `broker_id`, `client_account`), internal endpoints/identities (`http://`, `https://`, `ws://`, `wss://`, `/bff/`, `openclaw`, `mcp://`, `pantheon-worker`, `services.`), HTML/JS injection (`<script`, `javascript:`, `data:text/html`, `onerror=`, `onload=`, `eval(`, `new Function`), executable plugin code/bundles, and `_FORBIDDEN_INTERACTIONS` (`place_order`, `enable_live`, `change_capital_binding`, `invoke_broker`, `write_runtime_binding`, `open_management_route`).
- **8-Step Untrusted Import Pipeline (`POST /bff/agora/library/import`):**
  1. Enforce byte size ceiling (`<= 256 KiB` total, `<= 128 KiB` per widget) before full JSON parsing.
  2. Validate closed JSON Schema (`agora.library.package.v1`, `additionalProperties: false`).
  3. Recompute `package_sha256` and `content_sha256`; mismatch → reject `422 VALIDATION_FAILED` (`library_import_digest_mismatch`).
  4. Run forbidden-content / URL / script / internal-identity / forbidden-interaction scanner; any hit → reject `422 VALIDATION_FAILED` (`library_import_forbidden_content`). Zero outbound network fetches ever occur during import.
  5. Validate canonical payload(s) against pinned Registry release & `_validate_widget_spec` (plus WP-2 successor validator when successor WidgetSpec / `ChartSpec 2.1`, with the explicit historical-version readers defined in Schema Freeze), verifying no sensitivity downgrade and no unpinned version tokens.
  6. Check plugin/release revocation table; revoked plugin/release → reject or flag `revoked_dependency` (cannot activate).
  7. Check caller's source/query/dataset entitlements through the injected authenticated data-owner authorization interface (Registry/source membership is a separate validation) and record explicit `missingDependencies[]` / `unavailableSources[]` without granting new rights.
  8. Persist as **private draft** (`visibility='private'`, `status='draft'`, `origin_type='imported'`). Set `attribution_verified = true` ONLY if `origin_release_id` resolves in caller's own tenant AND its stored `content_sha256` matches the imported `content_sha256`; otherwise `attribution_verified = false` (displayed as unverified). Never modifies any active workspace.

### 3.4 Recipient Binding, Partial Draft Handling, and Post-Preview Race Protection

1. **Preview (`POST /bff/agora/library/installations/preview`):**
   - `WorkspaceRevisionPort.preview` joins the caller's UoW; canonical proposal creation, any recipient draft, quota, audit and immutable replay receipt commit together. A preview does not modify the active Workspace. Source `libprev_*` objects converge to canonical `TradingRoomWorkspaceProposal` / `WidgetRevisionProposal` records with Library metadata; there is no new preview table/state machine. Existing public `previewId` remains the transport field. The migration maps old IDs to canonical proposal IDs in the existing proposal metadata/lookup and supports only still-valid historical previews; new previews use the canonical proposal identity. Preserve the current limits of 50 live previews/user, 1-hour expiry and 4 KiB preview metadata (canonical proposal payload is separately budgeted). A replay of an expired preview reproduces its original response but cannot reactivate it.
   - Verifies caller read + install permission, `publication_state == 'published'` (or `deprecated` with `acknowledgeDeprecation: true`), and non-revoked status.
   - Evaluates every `data_requirements[]` entry through the scope-aware data-owner authorization interface, including Registry/source membership and dataset rights; absent/unknown decisions fail closed; binds every `parameter_slots[]` entry to recipient-supplied values (validated against slot schema) — **never** copying author `tenant_id`, `user_id`, `strategy_id`, or credentials.
   - **Whole-template consistency:** If any required dependency (source, plugin, Registry checksum, or Factor Rule) is unavailable, `canActivate = false` and `missingDependencies[]` lists the affected Widgets in Agora product language.
     - The recipient may explicitly pass `saveUnavailableDraft: true` (or `deselectedOptionalWidgetIds: [...]`) to produce a **new recipient-owned private draft/revision** (`origin_type='copied'`) clearly marking unavailable Widgets; this NEVER creates an active `library_installations` record claiming the original release installed intact.
   - Otherwise, calls the canonical Workspace preview operation through `WorkspaceRevisionPort` to materialize a standard `TradingRoomWorkspaceProposal` (for `workspace_template` or workspace-level install) or `WidgetRevisionProposal` (for `widget` install) tagged with `generation_meta.sourceKind = "library_install"`, `libraryReleaseId`, `recipientBindings`, and captured `baseWorkspaceEtag` / `acceptanceMode`.
2. **Apply (`POST /bff/agora/library/installations/apply`):**
   - Requires `If-Match` (`"tr-workspace:none"` for new workspace creation, or exact current workspace ETag for existing workspace update) and `Idempotency-Key`.
   - Inside **one** shared PostgreSQL UoW (preserving the existing `commit_library_workspace_operation` semantics through the narrow ports, with locks acquired in §1.1 order):
     1. Acquire locks in §1.1 order: idempotency, quotas, Workspace adapter, then asset/release/installation rows. Replay any matching completed receipt before mutation. Verify Workspace `If-Match` CAS through the port against its locked authoritative state.
     2. Re-verify authenticated recipient source/query/dataset authorization through the data owner, `publication_state == 'published'` (or acknowledged `deprecated`) and non-revoked plugin/release status using the already locked rows. If the release was unlisted or revoked after preview, abort with `409 RESOURCE_CONFLICT` (`library_release_unlisted` / `library_release_revoked`) and leave Workspace untouched. No callback acquires a preceding lock class out of order.
     3. Commit Workspace + `TradingRoomDashboardVersion` + proposal `accepted` + `workspace_revision_decisions` + `library_installations` (`status='active'`) + quota/search/local audit + completed idempotency result atomically; any required existing-outbox effect is part of the same commit.

### 3.5 Deprecation, Unlisting, Grant Removal, Revocation, Entitlement Loss, and Author Deletion Matrix

| Lifecycle Event | Discovery & Search | New Installs (Direct ID + Post-Preview Apply) | Existing Installations & Runtime | Tombstone / Retention Rule |
|---|---|---|---|---|
| **Unlist release** (`published -> unlisted`) | Immediately removed from `library_search_index` in same TX; hidden from all discovery | **DENIED** (`409 library_release_unlisted`) for direct ID, stale search result, AND apply after earlier preview | Existing active installations, pins, copies, and rollback history remain intact; no implicit upgrade | Release row kept while referenced by installations; unreferenced retired releases eligible for 30-day cleanup |
| **Remove sharing grant** (`revoked_at = now()`) | Immediately excluded by access predicate on search/read | **DENIED** (`404 library_resource_not_found`) | Previously exported/imported copies cannot be recalled; recipient's own live data queries still checked independently by `TradingDataService` | Grant row soft-revoked for audit lineage |
| **Deprecate release** (`published -> deprecated`) | Visible with `compatibility_status='deprecated'` and `replacement_release_id` | Permitted ONLY with explicit `acknowledgeDeprecation: true`; otherwise `409 library_release_deprecated_ack_required` | Continue working while dependencies remain supported/authorized; UI shows explicit upgrade comparison | Preserved per normal release retention |
| **Security/safety revoke** (`* -> revoked`) | Removed from `library_search_index` in same TX | **BLOCKED** (`409 library_release_revoked`) | **BLOCKED despite exact pins:** effective installation state is derived as `revoked_blocked` from the committed release/plugin authority. Workspace open/refresh and activation check that authority; mounted disposal uses the explicit Plugin Runtime freshness policy. Preserve layout/config and offer a compatible replacement preview; no unbounded installation fan-out write | **NEVER deleted** by quota cleanup or author deletion (permanent safety tombstone) |
| **Lose source entitlement** | Source capability marked unavailable per owner | Install preview marks `canActivate: false` with missing capability | Future reads denied by `TradingDataService` / BFF owner; clear protected cached results per owner policy | No mutation to shared release |
| **Delete private asset** (`DELETE /assets/{id}`) | Removed from owner's private search rows | No new releases; existing shared releases remain governed by their own state | Never cascade-deletes other users' authorized copies or referenced immutable releases | If unreferenced: hard-delete asset + private drafts; if referenced by any release/installation: transition to `status='deleted_tombstone'` retaining minimal tombstone + referenced revisions |
| **Uninstall from workspace** | No change to shared release | No change | New `TradingRoomDashboardVersion` removes selected installed widgets/views; unrelated widgets & rollback record preserved; `installation.status='uninstalled'` | Keeps audit + rollback reference; frees 1 slot against user's 200 active installation cap |

A release revoke/unlist updates its one authority row, bounded local audit/receipt and at most the permitted search rows; it cannot synchronously rewrite every collection or installation. Search/count projections join current release/grant policy before projection, so stale materialized collection rows cannot leak revoked visibility. If status materialization is useful, the existing owner may process bounded batches within §4 limits; enforcement never waits for that work. Revocation generation/status checks and mounted-host invalidation are the WP-7 release-control contract, not a new Library scheduler.

The typed live plugin status/freshness boundary is owned by the Plugin Runtime freeze and its WP-7 release-control task; Library supplies the authoritative release tombstone to that operation. This document defines no competing status endpoint or authority.

### 3.6 Complete Error & Status Mapping (Doc 06 §9 → Pantheon `ErrorCode`)

Every error maps to `services/control-plane/bff/models.py:ErrorCode` and `BffErrorEnvelope` with Agora-only vocabulary (zero Pantheon/MCP/worker/internal URLs):

| Doc 06 §9 Category | HTTP | `ErrorCode` (`bff/models.py`) | `detail_type` / `reason` | `retryable` | Agora Product Recovery Behavior |
|---|---|---|---|---|---|
| Not found / unauthorized private asset | `404` | `RESOURCE_NOT_FOUND` | `library_resource_not_found` | `false` | Mask existence; return user to their Library collection |
| Action permission denied on visible asset (e.g. export or view-only grant) | `403` | `FORBIDDEN` | `library_export_forbidden_by_sensitivity` / `library_install_permission_required` | `false` | Explain missing permission without leaking author data |
| Source unavailable / entitlement missing | `422` | `BUSINESS_RULE_VIOLATION` | `library_source_entitlement_missing` | `false` | Name required permitted Agora capability; offer rebinding or saving a recipient draft |
| Unsupported schema / Registry checksum drift | `422` | `VALIDATION_FAILED` | `library_schema_or_registry_incompatible` | `false` | Keep saved asset unchanged; display compatibility status & migration path |
| Unpinned version (`latest` / range) | `422` | `VALIDATION_FAILED` | `library_unpinned_dependency_rejected` | `false` | Require exact immutable version/digest |
| Plugin unavailable or safety-revoked | `409` | `RESOURCE_CONFLICT` | `library_release_revoked` / `library_plugin_unavailable` | `false` | Preserve configuration, halt affected execution, offer reviewed compatible replacement |
| Release unlisted (direct ID or post-preview) | `409` | `RESOURCE_CONFLICT` | `library_release_unlisted` | `false` | Stop new install; refresh Library search |
| Deprecated release without acknowledgement | `409` | `CONFIRMATION_REQUIRED` | `library_release_deprecated_ack_required` | `false` | Show replacement release & require explicit acknowledgement |
| Import invalid / digest mismatch / forbidden content | `422` | `VALIDATION_FAILED` | `library_import_digest_mismatch` / `library_import_forbidden_content` / `library_import_schema_invalid` | `false` | Reject package completely; create zero draft/workspace changes |
| Package or config exceeds byte ceiling | `413` | `REQUEST_TOO_LARGE` | `library_package_too_large` | `false` | Show 256 KiB package / 128 KiB per-widget cap |
| Missing `If-Match` precondition | `428` | `PRECONDITION_FAILED` | `missing_if_match` | `false` | Refresh workspace/asset ETag and retry |
| Workspace or asset apply conflict (CAS) | `412` | `PRECONDITION_FAILED` | `workspace_etag_mismatch` / `workspace_already_exists` / `library_asset_etag_mismatch` | `true` | Refresh latest workspace revision and regenerate preview |
| Idempotency key reused with different payload | `409` | `IDEMPOTENCY_CONFLICT` | `idempotency_payload_mismatch` | `false` | Generate a new `Idempotency-Key` for distinct requests |
| Transient persistence failure | `503` | `DEPENDENCY_UNAVAILABLE` | `library_persistence_retryable` | `true` | Retry with the **same** `Idempotency-Key` for safe replay; never report active prematurely |
| Daily rate or storage/count quota reached | `429` | `RATE_LIMITED` | `library_daily_quota_exceeded` / `library_quota_reached` | `true` | Show specific owner quota reached; offer pruning unreferenced drafts or reusing existing revisions; never silently delete pins |

---

## 4. Writer, Retention, Scale Budgets, and `storage-manifest.json` Registration Spec (Doc 06 §10)

All constants below are frozen in `services/control-plane/bff/agora/trading_room/library_budgets.py` (which serves as the `bound_proof` anchor for `docs/operations/storage-manifest.json` when WP-8 implementation lands). These are initial acceptance ceilings; WP-8 hosted acceptance must measure actual hosted user count, encoded sizes, and `pg_total_relation_size` overhead.

### 4.1 Global Admission Ceilings

| Constant (`library_budgets.py`) | Frozen Ceiling | Enforcement Point |
|---|---|---|
| `LIBRARY_DAILY_MUTATIONS_PER_USER` | `200` / user / UTC day | Checked & incremented atomically in `agora.library_quota_usage` inside commit TX (retries replay without consuming quota) |
| `LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER` | `20` / user / UTC day (subset of 200) | Applies to draft revision create, publish with a sanitized revision, import, and any operation needing a new immutable replay payload (§1.6); an operation creating both counts once |
| `LIBRARY_MAX_METADATA_BYTES_PER_OP` | `16,384` bytes (16 KiB) aggregate changed metadata | Pre-write validation (excludes separately bounded canonical payload, separately bounded immutable replay payload, idempotency, audit, and search rows) |
| `LIBRARY_MAX_PORTABLE_PACKAGE_BYTES` | `262,144` bytes (256 KiB) | Pre-write validation on save/publish/export/import |
| `LIBRARY_MAX_REPLAY_PAYLOAD_BYTES` | `262,144` bytes (256 KiB) per immutable replay artifact | At most one new artifact/receipt; scope/count/TTL/ref integrity and shared retained-byte quotas apply (§1.6) |
| `LIBRARY_MAX_WIDGET_CONFIG_BYTES` | `131,072` bytes (128 KiB) | Per-widget SD §8.5 cap validated independently inside packages and templates |
| `LIBRARY_TENANT_AGGREGATE_CAP_BYTES` | `68,719,476,736` bytes (64 GiB) | Atomic pre-write byte reservation in `library_quota_usage` (`tenant:<id>`) calibrated against measured `pg_total_relation_size` overhead |

### 4.2 Per-Writer Cadence, Count, Size, Growth, Cap, and Cleanup Table

*(Illustrative acceptance load: `N = 1,000` active users)*

| Writer Table (`agora.*`) | Cadence | Per-Row / Per-User / Per-Tenant Cap | Pessimistic Daily Write Volume (`N=1,000`) | Retained Ceiling (`N=1,000`) | Retention & Cleanup Owner (0 New Schedulers) |
|---|---|---|---|---|---|
| `library_collections` + `library_installations` | User action only (within 200/day cap) | <= 200 collections/user, <= 200 active installs/user, <= 4 KiB/row | Within 3.05 GiB/day aggregate metadata bound (`1,000 × 200 × 16 KiB`) | <= 400,000 rows (`1.53 GiB` max) | Explicit remove/uninstall deletes or marks `uninstalled`; retain only required audit/tombstone refs |
| `library_assets` + `library_asset_revisions` | Explicit save / publish / import (within 20 payload ops/day) | <= 50 saved assets/user, <= 20 retained revisions/asset, <= 256 KiB/payload, <= 32 MiB retained payload/user | `4.88 GiB/day` gross (`1,000 × 20 × 256 KiB`) before dedup/quota/cleanup | `31.25 GiB` personal retained (`1,000 × 32 MiB`) | Existing persistence owner cleanup pass (<= 1×/day + quota-triggered): prune unreferenced superseded drafts > 30 days; NEVER prune current drafts, active installs, rollback versions, or artifact lineage |
| `library_releases` + `library_access_grants` | Explicit publish / grant / state change | <= 10,000 retained tenant releases, <= 8 KiB listing metadata/release | Subset of daily metadata & payload caps | `78.13 MiB` listing metadata + `2.44 GiB` max independent shared-only payload | Reclaim unreferenced retired releases > 30 days; NEVER delete referenced releases or `revoked` safety tombstones |
| `library_search_index` | Synchronous in same commit as metadata write | <= 2 KiB/row; <= 8 row changes (16 KiB) per admitted op; **0** per-recipient duplication of shared releases | <= `3.05 GiB/day` write churn | `260,000` rows (`1,000 × (50 + 200) + 10,000`) = `507.82 MiB` | Revoked/unlisted rows deleted synchronously in source TX; rebuild replaces rows in place under same cap (never creates duplicate index generations) |
| `trading_room_idempotency` | 1 row per admitted mutation (retries only replay the same immutable result) | <= 4 KiB/row; <= 200 new/user/day; <= 1,400 retained/user | `781.25 MiB/day` | `5.34 GiB` (`1,000 × 1,400 × 4 KiB`) | Completed rows TTL 7 days via existing persistence cleanup; all rows count toward the 1,400 cap and block new admission if full. Failed pre-commit attempts leave no durable pending receipt |
| `trading_room_idempotency_payloads` | <= 1 new immutable payload/admitted op needing it; consumes the same 20 payload-writing ops/user/day | <= 256 KiB/artifact, <= 1,400 artifacts/user; bytes share the existing 32 MiB/user and 64 GiB tenant caps | <= `4.88 GiB/day` additional gross bytes (`1,000 × 20 × 256 KiB`), before dedup/quota admission; not a new 20-op allowance | **Not additive to 31.25 GiB personal retained payload:** canonical + replay payloads share that cap, with no separate replay retention allowance | Exact immutable refs and serializer/shape protected for the referring 7-day receipt TTL; existing bounded receipt-first/orphan cleanup |
| `library_audit_events` | 1 final row per admitted mutation (0 on retries; denied excess uses existing diagnostic counters) | <= 2 KiB/row; <= 200/user/day | `390.625 MiB/day` | `11.45 GiB` over 30-day operational retention | 30-day operational retention via existing persistence cleanup; mandatory longer retention remains under central audit owner |

### 4.3 `docs/operations/storage-manifest.json` Registration Blueprint (For WP-8 Implementation PR)

WP-8 implementation MUST register one `runtime_budgets` entry in `docs/operations/storage-manifest.json` citing:
- `name`: `"Agora Widget & Workspace Template Library persistence and atomic idempotency (agora.trading_room_idempotency, agora.library_*)"`
- `owner`: `"Agora Library application owner / PostgresLibraryRepository with shared UoW and WorkspaceRevisionPort"`
- `register_class`: `"RC4"`
- `cadence`, `cap`, `size`, `growth_per_day`, `count_at_hosted_scale`, `cleanup`, `readers` matching §§4.1–4.2 above
- `bound_proof`: `{"file": "services/control-plane/bff/agora/trading_room/library_budgets.py", "contains": "LIBRARY_TENANT_AGGREGATE_CAP_BYTES = 68719476736"}`

The storage manifest must register `trading_room_idempotency_payloads` count/byte/TTL/cleanup limits, the 4 KiB descriptor distinction, pinned-version retention and measured physical/index overhead; counting only 4 KiB receipts understates replay retention. Canonical payload writes and optional replay payload writes may together reach 9.77 GiB/day gross at the illustrative load, while their combined retained payload remains capped at 31.25 GiB before other tenant-budget terms. Admission rejects writes when required retained refs prevent reclamation.

The current `storage-manifest.json` entry documents global Library JSONB storage and a conditional normalization follow-up. The implementation PR must replace that physical description after verified cutover; a 512 MiB per-tenant cap cannot satisfy the aggregate/multi-tenant design or excuse missing tables. Acceptance includes actual SQL query plans, ACL-before-projection checks, concurrent tenants, index/row measurements and bounded cleanup. Existing external audit outbox effects remain under that outbox's declared budget; no unbounded duplicate audit queue is introduced.

> **Residual note (out of scope, already tracked):** `docs/operations/storage-manifest.json` (lines 6922–6966) already documents an existing RC4 residual for unbounded terminal decision events inside `agora.trading_room_store_state`. This Library contract does NOT add any Library records to `trading_room_store_state` and preserves that RC4 residual disposition intact.

---

## 5. PR Ownership and TaskStore Dependencies (Document 08)

Each worker authors its own reviewable PR through the existing Supervisor, CI and cross-family review flow. Shared changes are actual thin wiring PRs with one accountable author and TaskStore `depends_on` edges on their merged producers; there is no patch-request transport to a permanent manual Integration Owner. File ownership is exclusive for an active task/PR, not permanent ownership by an agent. Document 08 is the single DAG/claim authority; the table below provides the Library-specific boundaries. Claimed paths are checked against current source before scheduling.

### 5.1 `ajoe734/pantheon` ownership boundaries

Paths are relative to the repository. New files below are **target paths**, not evidence of implementation. Keeping them inside `trading_room/` minimizes relocation; the repair is independent SQL/port/UoW dependencies, not a directory rename.

| Task / PR boundary | Owned files / surfaces | Dependency and completion evidence |
|---|---|---|
| **BE Library/Workspace seam PR** (Workspace lifecycle owner) | Target `services/control-plane/bff/agora/trading_room/workspace_revision_port.py` and `transaction.py`; minimal adapter extraction from existing `service.py` / `store.py` | Merge concrete port/request/result types, shared-connection transaction semantics and consumer fixtures first. Preserve canonical Workspace API and operation behavior. No Library domain mixin on `TradingRoomStore` |
| **Normalized Library repository/migration PR** | Target `services/control-plane/bff/agora/trading_room/library_repository.py` and `migrations/001_agora_library_and_idempotency.sql`; existing `library_models.py`, `library_budgets.py`; focused repository/migration tests | `depends_on` seam PR. Implement normalized tables/indexes/ACL SQL, quota/receipt operations, equivalent memory adapter, bounded backfill/cutover and rollback evidence. Do not edit shared routes or add a competing `LibraryService` |
| **Library domain PR (`LIB-DOMAIN`)** | Existing `library_service.py` and focused import/export/access/replay tests; model/budget changes belong to `LIB-REPOSITORY` | `depends_on` merged port/UoW/repository-interface seam and applicable canonical contracts. Refactor the one existing Library service to narrow dependencies. It can run in parallel with normalized repository work against those merged interfaces; no shared-route edits |
| **Library wiring / JSONB retirement PR (`LIB-BE-WIRE`)** | Existing `routes/library.py`, `router.py`, `routes/common.py`, necessary injection changes in `library_service.py`, `library_store.py` and affected `service.py` / `store.py` branches; `docs/operations/storage-manifest.json`; corresponding tests | `depends_on` `LIB-PORT`, `LIB-REPOSITORY` and `LIB-DOMAIN`, including migration/backfill/receipt parity proof. Wire the merged domain/repository, gate affected writers, switch one authority and remove global Library JSONB/receipt branches and obsolete wrappers. This is the subsequent sole writer for any already-touched service file |
| **Alias retirement wiring PR** (WP-8 Backend Workspace lifecycle correction task `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`) | `routes/workspaces.py`, `test_agora_projections_workspace_pool_identity.py`, `bff/contract_snapshots/backend_routes_manifest.json`, `docs/bff/contract_snapshots/route-diff-baseline.json` | `depends_on` actual FE caller/test migration task(s); perform the §6 removal and source/route checks. Overall acceptance requires this PR and its dependencies. This is distinct from Library storage cutover |
| **Canonical Contract PR** (one contract owner) | Library schema group `services/control-plane/specs/agora/v16/agora_library_v1.schema.json` / `capability_manifest_v1_15.json`; combined `services/control-plane/specs/agora/bundle_index.v1_15.json`; `services/control-plane/openapi/agora_v1_15.openapi.yaml`; affected schema/build consumers | Library stays in `v16`; Registry/chart members stay in `v3_1`. One `v1_15` extends `v1_14` and includes all required members. Verify `v1_15` is unused at implementation start, or allocate one agreed unused successor and update every reference. Do not create competing bundle files or two owners for one bundle |

The combined contract PR explicitly updates every pinned consumer, including FE `scripts/contract-drift-check.mjs` (still reading `v1_13` at the correction baseline), its generator inputs, generated `types.ts`/`contract-snapshot.json`, CI snapshot checks, OpenAPI and build/deployment packaging. Existing `v1_14` on disk does not prove any consumer selects it. Cross-repository changes use linked PRs and actual TaskStore dependencies; generated consumers never guess the next bundle identity.

### 5.2 `ajoe734/execute-plans` ownership boundaries

This is a separate repository, never nested in Pantheon. Library UI and client workers can use the merged schema/seam fixtures in parallel with SQL implementation; production fixtures remain forbidden.

| Task / PR boundary | Owned files / surfaces | Dependency and completion evidence |
|---|---|---|
| **Library UI/client PR** | Existing/planned `src/lib/bff-v1/agora/library.ts` / `library.test.ts`; `src/agora/library/LibraryBrowserPanel.tsx`, `LibraryAssetDetailDrawer.tsx`, `LibrarySavePublishDialog.tsx`, `LibraryInstallBindingDialog.tsx`, `LibraryImportExportDialog.tsx`; corresponding tests and `fixtures/libraryContractFixtures.ts` | `depends_on` merged canonical contract and client seam. Fixtures are test-only. Installation delegates to the existing preview/accept operation contract and requires real backend/runtime evidence before acceptance |
| **FE Library wiring/caller migration PR** | `src/lib/bff-v1/agora/tradingRoom.ts` / tests, `src/agora/TradingDeskLayout.tsx`, `src/agora/pages/trading-room/TradingRoomWorkspace.tsx`, `src/agora/trading-room/WorkspaceGridEditor.tsx`, `src/agora/drawers/GlobalDrawers.tsx`, `e2e/agora-shell-hosted.spec.ts` | `depends_on` UI/client producer(s); wire headers and panels through existing entry points, migrate all Alias A uses to B and remove redundant stubs. Its actual task/merge identity is an upstream dependency of the BE Alias retirement PR |
| **Canonical Contract consumer PR** | `scripts/contract-drift-check.mjs`, `src/lib/bff-v1/agora/types.ts`, `src/lib/bff-v1/agora/contract-snapshot.json` and all discovered pinned consumers | Same contract owner as BE bundle; regenerate through the existing tool against the single selected successor. No independently edited schema copy |

The Library module plan does not assert D1 proposal/review storage or allowlist CI already exists. WP-7 first publishes the reviewed plugin release-record/ABI seam and executable fixtures; compatible artifact CI, host lifecycle and activation/revocation implementations can then proceed in parallel according to document 08. Required missing pipeline work is implementation scope, not documentation reuse.

---

## 6. Strategy Workspace Alias Inventory and One Retirement Owner

### 6.1 Historical Verified Caller Inventory and Required Current Recheck

The following original inventory was inspected via full-repository `git grep` across `ajoe734/pantheon@d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` and `ajoe734/execute-plans@d6c109ad29975d64d5227759f92c26c6888ddc14`:

The correction baseline still exposes Alias A; the original list below is provenance, not proof of zero current external callers or completed removal. Before deletion, the retirement PR reruns source/consumer/route inventory against both actual PR heads and records any real supported external consumers and their migration. Historical line numbers must not be treated as current edit offsets.

#### Alias B — `GET /bff/agora/strategies/{strategy_id}/trading-room/workspace` → **CANONICAL (`KEEP`)**

| Repository | Exact Path & Line(s) | Caller Kind | Details |
|---|---|---|---|
| `pantheon` | `services/control-plane/bff/agora/trading_room/routes/workspaces.py:230-252` | Route handler | `@router.get("/bff/agora/strategies/{strategy_id}/trading-room/workspace")` → `get_strategy_workspace` → `ctx.service.get_strategy_workspace` |
| `pantheon` | `services/control-plane/bff/agora/trading_room/test_agora_projections_workspace_pool_identity.py:118` | BE unit test | Verifies 200 lookup by strategy + version |
| `pantheon` | `services/control-plane/bff/tests/test_bff_test_architecture.py:2649` | BE architecture test | Verifies cross-instance store isolation |
| `pantheon` | `services/control-plane/bff/contract_snapshots/backend_routes_manifest.json:437` | Route snapshot | Registered route entry |
| `pantheon` | `docs/bff/contract_snapshots/route-diff-baseline.json:1294-1296` | Route diff baseline | Registered route entry |
| `execute-plans` | `src/lib/bff-v1/agora/tradingRoom.ts:1353-1359` | **Production FE BFF client** | `getTradingRoomWorkspaceByStrategyWithMeta(strategyId, strategyVersion)` — sole production client, sends `?strategy_version=...` |
| `execute-plans` | `src/agora/pages/trading-room/TradingRoomWorkspace.tsx:8,732` | **Production FE page** | Calls `getTradingRoomWorkspaceByStrategyWithMeta` |
| `execute-plans` | `src/agora/drawers/GlobalDrawers.tsx:34,1653,2014` | **Production FE drawer** | Calls `getTradingRoomWorkspaceByStrategyWithMeta` (2 call sites) |
| `execute-plans` | `e2e/agora-servant-core-hosted.spec.ts:699` | E2E spec | Intercepts Alias B |
| `execute-plans` | `e2e/agora-shell-hosted.spec.ts:741` | E2E spec | Intercepts Alias B (with `\|\|` Alias A) |
| `execute-plans` | `e2e/agora-trading-room-performance-align.spec.ts:252` | E2E spec | Intercepts Alias B |
| `execute-plans` | `src/lib/bff-v1/agora/tradingRoom.test.ts:20,918,925,938` | FE client test | Asserts exact URL `${BASE}/bff/agora/strategies/.../trading-room/workspace?strategy_version=...` |
| `execute-plans` | `src/agora/pages/trading-room/SystemSuggestionsPanel.test.tsx:530` | FE unit test | Matches `/trading-room/workspace` |
| `execute-plans` | `src/agora/TradingDeskLayout.test.tsx:105,119,120,186,1121,1171`, `TradingRoomPage.test.tsx:25,737`, `TradingRoomWorkspace.test.tsx:51,245,250,256,274,282,290,310,324` | FE unit tests | Mock `getTradingRoomWorkspaceByStrategyWithMeta` |

**Rationale for designating Alias B canonical:**
1. 100% of production frontend callers (`TradingRoomWorkspace.tsx`, `GlobalDrawers.tsx`, `tradingRoom.ts:getTradingRoomWorkspaceByStrategyWithMeta`) already invoke Alias B.
2. Matches the strategy-scoped workspace proposal hierarchy already published in `src/lib/bff-v1/agora/types.ts:578-580,802-804` (`POST/GET /bff/agora/strategies/{strategy_id}/trading-room/proposals...`).
3. Canonical query parameter is `strategy_version`; the legacy `version` query parameter on `workspaces.py:236` is retained as a bounded `TEMP_COMPAT` parameter alias until `test_agora_projections_workspace_pool_identity.py` migrates to `strategy_version` in the same WP-8 lifecycle PR.

#### Alias A — `GET /bff/agora/trading-room/strategies/{strategy_id}/workspace` → **`TEMP_COMPAT` (RETIRE)**

| Repository | Exact Path & Line(s) | Caller Kind | Migration Action |
|---|---|---|---|
| `pantheon` | `services/control-plane/bff/agora/trading_room/routes/workspaces.py:225,229` | Route decorator | Add `Deprecation: true` + `Link: </bff/agora/strategies/{strategy_id}/trading-room/workspace>; rel="successor-version"` during compat window; delete decorator on trigger |
| `pantheon` | `services/control-plane/bff/agora/trading_room/test_agora_projections_workspace_pool_identity.py:86,110` | BE unit test | Migrate lines 86 & 110 to Alias B (`?strategy_version=...`) and add 404 regression test asserting Alias A is removed |
| `pantheon` | `services/control-plane/bff/contract_snapshots/backend_routes_manifest.json:527` | Route snapshot | Regenerate without Alias A in same PR |
| `pantheon` | `docs/bff/contract_snapshots/route-diff-baseline.json:1392-1394` | Route diff baseline | Regenerate without Alias A in same PR |
| `execute-plans` | `e2e/agora-shell-hosted.spec.ts:742` | E2E test stub | Delete redundant `\|\| path === \`/bff/agora/trading-room/strategies/${STRATEGY_ID}/workspace\`` branch |
| `pantheon` / `execute-plans` | Production FE, production BE, OpenClaw skills, scripts | **0 production callers** | Verified 0 active production callers across both repositories |

#### Related Strategy Lookup Route (Historical Inventory)

- `GET /bff/agora/trading-room/workspaces/lookup?strategy_id=...&strategy_version=...` (`workspaces.py:202`, `service.py:2230`):
  - **Callers:** 0 production FE callers in `execute-plans`; 1 BE unit test (`test_agora_projections_workspace_pool_identity.py:91,123`); 2 route manifests (`backend_routes_manifest.json:545`, `route-diff-baseline.json:1413-1415`).
  - **Disposition:** `KEEP` as a distinct query-parameter lookup endpoint delegating to the same `store.get_workspace_for_strategy(...)` read owner (not a duplicate writer or conflicting strategy-path alias).

### 6.2 Mandatory `TEMP_COMPAT` Closure Contract for Alias A (Doc 07 §7)

| Required Field | Frozen Decision |
|---|---|
| **Artifact / Symbol** | `pantheon:services/control-plane/bff/agora/trading_room/routes/workspaces.py:229` (`@router.get("/bff/agora/trading-room/strategies/{strategy_id}/workspace")`) |
| **Accountable Owner** | **One WP-8 Backend Workspace lifecycle owner**, using the existing correction task `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` for document 08's **Alias retirement wiring PR**; do not create a competing Alias task. Its TaskStore `depends_on` names the actual FE caller/test migration task(s); FE contributors do not become a second accountable retirement owner. The canonical workflow must verify/update actual artifact scope and dependencies; this document does not claim those TaskStore writes occurred |
| **Supported Consumers During Window** | The historical test sites above plus any supported consumers discovered by the current PR-head/deployment inventory; list each migrated caller and its replacement. Do not infer a new universal retention window from possible browser sessions |
| **Behavior During Window** | Strictly delegates to `ctx.service.get_strategy_workspace` (zero independent validation or logic); emits `Deprecation: true` and `Link: </bff/agora/strategies/{strategy_id}/trading-room/workspace>; rel="successor-version"` |
| **Exact Removal Trigger** | All supported callers are migrated to Alias B and the actual FE migration dependencies have merged; BE callers/tests switch, the Alias A decorator is removed, route manifests are regenerated, and the old route returns 404 while B retains its scope/query behavior. Recheck observed deployment traffic for real supported consumers where available; there is no arbitrary seven-calendar-day prerequisite |
| **Exact Release Boundary / Hard Deadline** | Removal and dependent caller migrations are a **prerequisite for overall implementation acceptance**. One retirement task owns completion; WP-3 and Library storage lanes must not each assume the other deletes it, and no merged component PR implies retirement is complete |
| **Required Removal Evidence** | Current source/manifest inventory showing no active Alias A callers or registration (an explicit negative 404 test and historical documentation may mention the string), regenerated route snapshots, targeted BE/FE route tests, and dependency/merge identities recorded in the document 07 ledger and TaskStore |

### 6.3 Current Disposition Obligations for Document 07

| Correction baseline / surface | Current source fact | Target owner and action | Required evidence |
|---|---|---|---|
| `ead9b7c...` / Alias A route, tests and manifests | Legacy route remains registered; old freeze did not remove it | WP-8 Backend Workspace lifecycle **Alias retirement wiring PR**, `depends_on` actual FE migration; `MIGRATE_DELETE` | §6.2 removal/404/canonical-B checks and merged dependency identities before overall acceptance |
| Canonical Alias B | Existing strategy-scoped Workspace lookup | Existing Workspace read operation; `KEEP` | Current inventory plus canonical `strategy_version` client/query behavior |
| Workspace atomic helpers / request-hash replay | `library_store.py:commit_workspace_mutation` and `commit_library_workspace_operation` already exist; original d541 gaps are historical | Seam/wiring PR preserves those behaviors through Workspace revision port + shared UoW and normalized receipt storage; `EXTEND` | CAS/create/replace/concurrent-retry/crash parity on PostgreSQL and memory; delete only superseded boolean/idempotency paths after all live callers migrate |
| Library application/routes | Existing `LibraryService`, routes and global JSONB implementation | Keep single application API; normalized repository/migration + wiring retirement chain; `MIGRATE_DELETE` old persistence branch | Actual table/index migration, backfill identity/quota/ACL/receipt checks, no `library-v1` runtime writer and no second Workspace operation |

---

## 7. Frozen Contract Fixtures & Verification Matrix (SD §14.2 Row 9)

The original freeze recorded request/payload fixture verification at `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9`. Fixture C below corrects the Registry checksum spelling and recomputes the canonical package digest at revision 2.3. These document calculations are distinct from executing the full current schema/import/hosted acceptance suite.

### 7.1 Fixture A — Valid `accept_workspace_proposal` (Initial Create + Idempotency Request Hash)

- **Request:** `POST /bff/agora/strategies/strat-wb-001/trading-room/proposals/trp_a1b2c3d4e5f6/accept`
- **Headers:** `If-Match: "tr-workspace:none"`, `Idempotency-Key: 9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d`
- **Body:** `{"expectedStatus": "preview"}`
- **Canonical `request_sha256`:** `57d953ec6db64b8a52e1e70d2d051d02baf99ea3d17d79be411b1fb1fda2f20f`
- **Expected outcomes:**
  - First call (no existing workspace): `200 OK`, workspace created at `dashboardVersion: 1`, `version.id = "trdv_<ws_id>_v1"`, proposal `status = "accepted"`, `ETag: "tr-workspace:<ws_id>:v1:<hash8>"`.
  - Exact retry (same key + same `If-Match` + same body): `200 OK`, identical `ETag` & body, `Idempotency-Replayed: true`, **0** extra versions/audit rows.
  - Same key + changed body (`{"expectedStatus": "preview", "note": "drift"}`): `409 IDEMPOTENCY_CONFLICT` (`detail_type: "idempotency_payload_mismatch"`).
  - Different key after workspace already exists (`If-Match: "tr-workspace:none"`): `412 PRECONDITION_FAILED` (`detail_type: "workspace_already_exists"`).
  - Missing `If-Match`: `428 PRECONDITION_FAILED` (`detail_type: "missing_if_match"`), **0** idempotency receipt written.

### 7.2 Fixture B — Valid `accept_workspace_proposal` (Replace Existing Workspace)

- **Request:** `POST /bff/agora/strategies/strat-wb-001/trading-room/proposals/trp_f6e5d4c3b2a1/accept`
- **Headers:** `If-Match: "tr-workspace:trw_112233445566:v2:9a8b7c6d"`, `Idempotency-Key: 6e8bc430-9c3a-11d9-9669-0800200c9a66`
- **Body:** `{"expectedStatus": "preview"}`
- **Canonical `request_sha256`:** `1c2908dbd47a7072076875372f90096950dacc7614bf33f58c46b30dc12dcc63`
- **Expected outcomes:**
  - Matching current ETag & `baseDashboardVersion == 2`: `200 OK`, advances atomically to `dashboardVersion: 3`, records `trdv_trw_112233445566_v3`, marks proposal `"accepted"`, appends `workspace_revision_decisions`.
  - Stale ETag (workspace moved to `v3` concurrently): `412 PRECONDITION_FAILED` (`detail_type: "workspace_etag_mismatch"`), includes `current_etag`, `current_version: 3`, `latest_href`.

### 7.3 Fixture C — Corrected `agora.library.package.v1` Export/Import Envelope

The original freeze recorded the payload validator result below. At correction revision 2.3 the pinned Registry file digest and the content/package canonical byte hashes were recomputed; this is not a claim that the corrected complete package passed a hosted end-to-end import. Implementing consumer fixtures must validate it against the selected schema/Registry and actual import pipeline.

- **Original recorded payload validator result (`_validate_widget_spec`):** `{"valid": true, "errors": [], "registry_version": "widget_registry.v1", "schema_hash": "add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4"}`
- **Verified `content_sha256`:** `a972930f88d29f9ae2d3aa0fd21ba261e8975217e5ebb015f1d6e48bd10f0f9b` (`1,067` bytes <= 128 KiB)
- **Original recorded `query_param_schema_digest`:** `4e1ed1651cb6c609d5fa254f781d4e66676144dc346f57ee35d28d9960f72ebe`
- **Verified `package_sha256`:** `0aca498dd2820e7a86d6504e77b2a1e7e1c0c16e8c172dd6b2daf5a446abee88` (`2,628` canonical bytes before the digest field; `2,712` full canonical envelope bytes <= 256 KiB)

```json
{
  "package_format": "agora.library.package.v1",
  "asset_kind": "widget",
  "exported_at": "2026-12-07T16:00:00Z",
  "metadata": {
    "title": "Branch Accumulation Heatmap",
    "description": "Sanitized portable widget configuration for branch accumulation heatmap.",
    "categories": ["flow_analysis"],
    "tags": ["winner-branch", "heatmap"],
    "sensitivity": "user_private",
    "can_export": true
  },
  "attribution": {
    "origin_release_id": "librel_01jfk7w9q5c1",
    "origin_release_version": "1.0.0",
    "publisher_display_name": "Desk Research",
    "verified": false
  },
  "parameter_slots": [
    {
      "slot_key": "lookback_days",
      "label": "Lookback Window (Days)",
      "value_type": "integer",
      "required": true,
      "default_value": 20,
      "constraints": {"minimum": 1, "maximum": 120}
    }
  ],
  "dependency_lock": {
    "lock_schema_version": "1.0",
    "registry": {
      "registry_version": "widget_registry.v1",
      "registry_checksum": "sha256:add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4"
    },
    "widget_definitions": [
      {
        "widget_type": "branch_accumulation_heatmap",
        "renderer_mode": "chart_spec",
        "chart_spec_version": "1.0"
      }
    ],
    "content": {
      "canonical_schema_id": "https://pantheon/agora/widget_spec/v2",
      "revision_id": "librev_01jfk7w8m2a9",
      "content_sha256": "a972930f88d29f9ae2d3aa0fd21ba261e8975217e5ebb015f1d6e48bd10f0f9b"
    },
    "plugins": [],
    "vega_runtime": null,
    "factor_rules": [],
    "data_requirements": [
      {
        "data_source_id": "winner_branch.branch_flow_daily",
        "required_fields": ["branch_id", "trade_date", "net_value"],
        "query_param_schema_digest": "4e1ed1651cb6c609d5fa254f781d4e66676144dc346f57ee35d28d9960f72ebe",
        "dataset_version": null,
        "dataset_digest": null
      }
    ],
    "constituent_widgets": []
  },
  "payload": {
    "spec_version": "2.0",
    "widget_id": "w_branch_accum_heatmap",
    "widget_type": "branch_accumulation_heatmap",
    "title": "Branch Accumulation Heatmap",
    "description": "Portable sanitized heatmap of daily net accumulation by branch.",
    "why_this_widget": "Highlights branch concentration across trading sessions.",
    "data_source_id": "winner_branch.branch_flow_daily",
    "query": {
      "filters": {"window_days": "${slot.lookback_days}"},
      "sort": {"trade_date": "desc"},
      "limit": 500,
      "window": "20d"
    },
    "chart_spec": {
      "spec_version": "1.0",
      "kind": "heatmap",
      "encodings": {
        "row": {"field": "branch_id", "type": "nominal"},
        "column": {"field": "trade_date", "type": "temporal"},
        "value": {"field": "net_value", "type": "quantitative"}
      },
      "transforms": [],
      "tooltip_fields": ["branch_id", "trade_date", "net_value"],
      "thresholds": [],
      "click_action": {"kind": "filter_workspace"},
      "options": {}
    },
    "interactions": [{"kind": "filter_workspace"}],
    "sensitivity": "user_private",
    "can_export": true,
    "registry_version": "widget_registry.v1",
    "layout_constraints": {"min_w": 4, "min_h": 3, "max_w": 12, "max_h": 8},
    "version": 1,
    "created_at": "2026-12-07T00:00:00Z"
  },
  "package_sha256": "0aca498dd2820e7a86d6504e77b2a1e7e1c0c16e8c172dd6b2daf5a446abee88"
}
```

### 7.4 Negative Contract Fixtures (Mandatory Rejection Suite)

| Fixture ID | Mutation Applied to Fixture C / Install Request | Expected HTTP & Error Code / Validator Code |
|---|---|---|
| `NEG-IMP-DIGEST` | Tamper `payload.title` without updating `content_sha256` / `package_sha256` | `422 VALIDATION_FAILED` (`library_import_digest_mismatch`) |
| `NEG-IMP-SENSITIVITY` | `widget_type: "related_branch_network"` (registry minimum `restricted`) with `sensitivity: "public_market"` | `422 VALIDATION_FAILED` (live validator code `SENSITIVITY_DOWNGRADED`) |
| `NEG-IMP-SCRIPT` | `chart_spec.options: {"formatter": "javascript:alert(1)"}` | `422 VALIDATION_FAILED` (`library_import_forbidden_content` / live validator code `FORBIDDEN_CONTENT`) |
| `NEG-IMP-FORBIDDEN-ACTION` | `interactions: [{"kind": "place_order"}]` | `422 VALIDATION_FAILED` (`library_import_forbidden_content` / live validator code `INTERACTION_FORBIDDEN`) |
| `NEG-IMP-EXTERNAL-URL` | `data_source_id: "https://evil.example/feed"` | `422 VALIDATION_FAILED` (`library_import_forbidden_content` / `DATA_SOURCE_NOT_ALLOWED`) |
| `NEG-IMP-UNPINNED` | `plugins: [{"plugin_version": "latest", ...}]` or `release_version: "^1.0.0"` | `422 VALIDATION_FAILED` (`library_unpinned_dependency_rejected`) |
| `NEG-IMP-SIZE` | Package > `262,144` bytes OR single widget > `131,072` bytes | `413 REQUEST_TOO_LARGE` (`library_package_too_large`) |
| `NEG-EXPORT-RESTRICTED` | Export `related_branch_network` (`sensitivity: "restricted"`) | `403 FORBIDDEN` (`library_export_forbidden_by_sensitivity`) |
| `NEG-INSTALL-UNLISTED-RACE` | Release unlisted between `installations/preview` and `installations/apply` | `409 RESOURCE_CONFLICT` (`library_release_unlisted`); workspace untouched |
| `NEG-INSTALL-REVOKED` | Release or pinned plugin revoked before `apply` or before runtime mount | `409 RESOURCE_CONFLICT` (`library_release_revoked`); effective installation read is `revoked_blocked` from the authoritative release tombstone; no unbounded fan-out mutation |
| `NEG-AUTH-PRIVATE-MASK` | User B (same or foreign tenant) reads/searches User A's private `asset_id` | `404 RESOURCE_NOT_FOUND` (`library_resource_not_found`); 0 search hits, 0 count leak |

Additional receipt/migration fixtures cover: a 256 KiB export whose original timestamp/body/ETag replay identically after its asset changes; a large Workspace response from the exact immutable version; access loss denying replay without a new commit; receipt-pinned payload/serializer surviving normal cleanup; byte-quota exhaustion rolling back the effect; a committed install receipt held only in `trading-room-v1`; and racing Workspace/Library writers fenced during the two-row cutover. A truncated legacy receipt without provable original bytes is a migration failure, never silently compared with today's asset. Revocation tests use more installations than the per-operation metadata budget and verify immediate authoritative blocking without fan-out writes.

### 7.5 Verification & Acceptance Gate Mapping (Doc 06 §11 + Doc 07 §4)

| Verification Level | Target Tests / Probes | Proves |
|---|---|---|
| **Local Unit & Contract (Memory + Postgres)** | `test_workspace_atomic_cas.py` + `test_library_persistence.py` + `test_postgres_store.py` (`TEST_DATABASE_URL`) | Doc 07 §4 gaps 1–5 (CAS, single-TX rollback on injected crash, request-hash replay, `If-Match` create/replace) + Doc 06 §11 journeys 1–10 + quota/cleanup enforcement + 100% adapter parity |
| **Frontend Component & Client** | `library.test.ts` + `LibraryBrowserPanel.test.tsx` + `LibraryWorkflows.test.tsx` + updated `tradingRoom.test.ts` | Exact client headers (`If-Match`, `Idempotency-Key`), recipient binding UX, denied/unlisted/revoked states, zero production fixture fallback |
| **Integrated Source & Alias Retirement** | Targeted BE/FE route tests, `scripts/contract-drift-check.mjs`, current source inventory and TaskStore dependency/merge records | One canonical Workspace operation, single selected bundle/types, Alias A retirement by its one owner after actual FE caller migration |
| **Migration and Normalized Scale** | Versioned SQL + exact migration-spec digest, bounded backfill/rollback artifacts, catalog readback, SQL plans and concurrent-tenant tests | Normalized tables/constraints/indexes, both legacy receipt sets and immutable response reconstruction, IDs/pins/ACL parity, gated atomic cutover, quotas/search and old Library JSONB retirement |
| **Hosted Dev Read-Only Acceptance Probe** *(separate delivery gate)* | Executable read-only probe verifying hosted `AGORA_TRADING_ROOM_STORE_BACKEND=postgres`, `agora.library_*` tables present, `GET /bff/agora/library/search` auth boundary, `storage-manifest.json` bounds, and the actual Alias retirement/canonical-B behavior | Required before reporting WP-8 as `accepted` on hosted dev (never claimed by this doc freeze) |

---

## 8. Downstream Consumer Handoff and Runtime Dependencies

| Consumer | Available contract | Required producer/runtime evidence |
|---|---|---|
| **WP-8 Library repository/migration** | Existing API semantics, normalized DDL, ACLs, budgets and selected atomic transaction | Merged Workspace port/UoW seam, migration/backfill fixtures, production PostgreSQL adapter evidence and the single combined schema bundle |
| **WP-8 Library UI/client** | API/errors/headers, recipient binding, stable operation identities and corrected fixtures | Merged generated contracts; actual backend wiring and plugin/Vega/data capabilities for the respective journeys. Test fixtures never become production data |
| **Workspace lifecycle / BE wiring** | CAS/create-vs-replace/replay contract and narrow port | Single shared-connection adapter, repository migration checks and compatible caller updates; no second Workspace writer |
| **Alias retirement wiring PR** | §6 inventory and removal criteria, canonical Alias B | Explicit `depends_on` actual FE migration tasks; one WP-8 Backend Workspace lifecycle owner; current source/route and release evidence |
| **WP-7 plugin implementation** | Dependency pin/revocation consumption contract; D1 governance only | Implemented release-record seam, reviewed artifact/CI allowlist, host lifecycle and activation/revocation before Library plugin journey can pass |
| **Boundary review** | ACL-before-projection, existence masking, sanitization and recipient authority rules | Live call traces through normalized repository and existing Workspace operation, with no OpenClaw/MCP chart-refresh path |
| **Canonical contract / SD owner** | Corrected freeze and current-source distinctions | Reconcile Schema/Data freezes, one bundle and generated consumers; update document 08 actual task DAG and document 09 correction evidence. Original v1 reviewer attribution is not new approval |

### Residual Findings Outside This Task Scope

1. **`agora.trading_room_store_state` terminal decision-event retention (existing RC4 residual):** Confirmed in `docs/operations/storage-manifest.json:6944-6966` (`AGORA-DECISION-PROJECTION-TRADING-ROOM-WIRE-20261203`), terminal decision events in `trading_room_store_state` remain uncapped. Already attached to RC4; the corrected normalized design removes the existing global Library JSONB branch and avoids adding Library data to the retained Workspace value and bounds all new `agora.library_*` and `agora.trading_room_idempotency` tables explicitly under §4.
2. **Group-based sharing claims in `identity/scope.py`:** Verified `services/control-plane/bff/agora/identity/scope.py` currently resolves `tenant_id`, `user_id`, and `capabilities`/`roles`, with no standardized JWT `groups` claim extractor yet. This freeze defines `principal_type IN ('user', 'role', 'group')` so `user` and `role` grants work immediately against existing authenticated claims while `group` grants fail closed unless a verified `groups` claim is present on the authenticated token.
