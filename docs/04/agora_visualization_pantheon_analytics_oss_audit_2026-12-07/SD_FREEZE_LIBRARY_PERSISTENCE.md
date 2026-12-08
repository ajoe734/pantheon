# SD Freeze — Agora Library Operations, Atomic CAS Persistence, and Workspace Alias Inventory

- **Task ID:** `AGORA-VIZ-SD-LIBRARY-PERSISTENCE-20261207` (v2.3 reconciled under `AGORA-VIZ-ARCH-V23-DOCS-20261208`)
- **Contract Freeze ID:** `agora.sd-freeze.library-persistence.v2`
- **Revision:** `2.3` (2026-12-08)
- **Work Package:** WP-0 / WP-8 / `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208`
- **Contract State:** `SPECIFIED (v2.3 reconciled; P0 migration required)` *(PR #8571 implemented a temporary `library-v1` JSONB row with a 512 MiB cap, unwired `library_entitlement_fn`, and `libprev_*` store because BFF lacked a SQL migration runner; v2.3 explicitly forbids keeping the single-JSONB cell as final hosted persistence and assigns full normalized-table + migration delivery to `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208`)*
- **Owner / Reviewer:** `Antigravity` / `Claude`
- **Parent Authorities:**
  - [SD v2.2 §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract)
  - [ADR 2.1 — Scope Decision & Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
  - [Existing Entry Points & Retirement Ledger (§§3, 4, 6, 7)](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md)
  - [Agent Work Packages & Dependencies (§2, §3, §4 Card 3, §5, §7)](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md)

## Verified Source Baselines & Cross-Stream Boundaries

| Artifact / Repository | Exact Verified Identity | Role in This Freeze |
|---|---|---|
| `ajoe734/pantheon` (`dev` base) | `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` | Inspected `TradingRoomService`, `TradingRoomStore`, `PostgresTradingRoomStore`, `workspaces.py`, `router.py`, `widget_registry.py`, `identity/scope.py`, `models.py`, `trading_data/service.py`, `storage-manifest.json`, and route snapshots |
| `ajoe734/execute-plans` (`origin/dev`) | `d6c109ad29975d64d5227759f92c26c6888ddc14` | Inspected `tradingRoom.ts`, `TradingRoomWorkspace.tsx`, `GlobalDrawers.tsx`, `TradingDeskLayout.tsx`, `WorkspaceGridEditor.tsx`, unit tests, and E2E specs |
| Canonical Widget Registry baseline | `services/control-plane/specs/agora/widget_registry.v1.json` (`sha256: add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4`) | Live registry checksum verified via `bff/agora/widget_registry.py:_load_widget_registry` |
| Latest Agora spec bundle baseline | `services/control-plane/specs/agora/bundle_index.v1_14.json` | Current bundle predecessor for the WP-8 Library & atomic workspace schema additions (`bundle_index.v1_15.json` via Canonical Contract Owner) |

### Explicit Scope Guard & Deferred Commercial Boundary

- **In scope (frozen here):** Personal Widget & Workspace Template collection, private drafts, authorized discovery/search, explicit sharing grants, tenant publication with sanitization preview, recipient-bound installation/reuse/upgrade/rollback/uninstall converging on `TradingRoomService`, portable `agora.library.package.v1` export/import, exact dependency pinning, deprecation/unlisting/safety revocation, Doc 06 §10 writer/scale/retention budgets, Doc 07 §4 atomic CAS/`If-Match`/idempotency gap closure, and complete `get_strategy_workspace` GET alias inventory with bounded `TEMP_COMPAT` retirement.
- **Deferred (out of scope):** Commercial marketplace payments, commissions, seller settlement, and paid billing/subscriptions remain **DEFERRED**. Optional in-product `follow_updates` preference on `agora.library_collections` is non-commercial read-time update visibility and IS in scope.
- **No parallel authority:** No new microservice, no second Widget definition registry, no second recipe store, no second workspace mutation writer, and no new background scheduler are authorized.

### Cross-Stream Contract vs Runtime Dependencies

| Boundary | Status in This Freeze | External Dependency |
|---|---|---|
| Atomic CAS, `If-Match`, request-hash idempotency, and workspace mutation commit (`TradingRoomService` + `PostgresTradingRoomStore`) | `SPECIFIED` (ready for WP-8 / WP-3 backend implementation immediately) | None — self-contained under existing `trading_room` owner |
| Library relational schema, keys, access predicates, REST API, sanitization, export/import envelope (`agora.library.package.v1`), recipient binding, revocation, and Doc 06 §10 writer budgets | `SPECIFIED` (ready for WP-8 Persistence and WP-8 Library UI immediately against `WidgetSpec 2.0` / `ChartSpec 1.0` / `widget_registry.v1` + `trading_room_workspace_v1_7.schema.json`) | **Contract-only subset for v2 payloads:** exact wire fields for `WidgetSpec 2.1`, `ChartSpec 2.0`, and `widget_registry.v2` plugin descriptors come from `AGORA-VIZ-SD-SCHEMA-REGISTRY-20261207` (WP-0/WP-2); exact Factor Rule series pin fields and allowlisted `data_source_id` map come from `AGORA-VIZ-SD-DATA-FACTOR-20261207` (WP-0/WP-1/WP-4). Library `dependency_lock` envelope and validator dispatch by `canonical_schema_id` and `registry_version` are frozen here so WP-8 does not block on those streams. |
| `get_strategy_workspace` GET alias inventory and `TEMP_COMPAT` exit trigger | `SPECIFIED` | Coordinated cleanup PR across `pantheon` (Backend Integrator) and `execute-plans` (Frontend Integrator) before WP-8 closes |

---

## 1. Closure of Doc 07 §4 Persistence, Atomic CAS, `If-Match`, and Idempotency Gaps

### 1.1 Deployed vs Test Backend Truth and Single Selected Atomic Model (SD §14.4)

Verified source configuration across deployment manifests:

| Surface | Verified Source Path & Line | Configured Backend |
|---|---|---|
| Local / dev compose | `docker-compose.yml:1661` | `AGORA_TRADING_ROOM_STORE_BACKEND: ${AGORA_TRADING_ROOM_STORE_BACKEND:-postgres}` |
| Control-plane compose | `docker-compose.control.yml:258` | `AGORA_TRADING_ROOM_STORE_BACKEND: ${AGORA_TRADING_ROOM_STORE_BACKEND:-postgres}` |
| Staging compose | `deploy/staging/docker-compose.staging.yml:244` | `AGORA_TRADING_ROOM_STORE_BACKEND: postgres` |
| Production compose | `deploy/production/docker-compose.prod-control.yml:233` | `AGORA_TRADING_ROOM_STORE_BACKEND: postgres` |
| Store factory default | `services/control-plane/bff/agora/trading_room/store.py:1038-1060` (`make_trading_room_store`) | Default `"off"` (`TradingRoomStore`, in-memory) for isolated unit tests; `"postgres"` constructs `PostgresTradingRoomStore(dsn=AGORA_TRADING_ROOM_STORE_DSN, schema=AGORA_TRADING_ROOM_STORE_SCHEMA or "agora")` |

> **Evidence boundary:** Compose declarations prove target configuration in source; hosted runtime durability proof remains a separate delivery gate.

#### Selected Atomic Persistence Architecture (v2.3 Reaffirmed — Temporary `library-v1` JSONB Deviation Must Be Retired)

**Chosen design: Single-Database PostgreSQL Normalized Relational Schema + SQL Migration Runner (`agora.library_*` & `agora.trading_room_idempotency`) + Equivalent Copy-on-Write `RLock` Transaction (`TradingRoomStore`).**

> **v2.3 Post-PR #8571 Architectural Correction:** PR #8571 (`AGORA-VIZ-WP8-LIBRARY-BACKEND-20261207`) temporarily placed Library state in a second single-cell JSONB row (`state_id = 'library-v1'` in `agora.trading_room_store_state`) capped at `LIBRARY_PHYSICAL_CEILING_BYTES = 512 MiB` (128× below the 64 GiB design) because `services/control-plane/bff/` lacked a SQL migration runner. **Revision 2.3 explicitly rejects keeping single-JSONB `library-v1` as final hosted persistence.** `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` MUST ship an idempotent SQL migration runner + `migrations/001_agora_library_and_idempotency.sql` implementing the 10 normalized tables below inside the **same BFF process and `agora` PostgreSQL schema** (decoupled from the legacy JSONB blob while retaining single-TX ACID atomicity with `trading_room_store_state`), converge `libprev_*` onto canonical `TradingRoomWorkspaceProposal`, retire the remaining 8 legacy `check_idempotency` sites in `service.py`, wire fail-closed `library_entitlement_fn` via `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`, and verify against real PostgreSQL (`TEST_DATABASE_URL`). Until that P0 migration lands, `storage-manifest.json` MUST state the active 512 MiB temporary physical ceiling honestly.

No pending/reconciliation state machine or background reconciliation scheduler is selected or permitted, because **both** the existing workspace state (`"agora"."trading_room_store_state"`, `state_id = 'trading-room-v1'`) **and** the normalized Library/idempotency tables (`"agora"."trading_room_idempotency"` and `"agora"."library_*"`) reside in the **exact same PostgreSQL database (`AGORA_TRADING_ROOM_STORE_DSN`) and schema (`AGORA_TRADING_ROOM_STORE_SCHEMA`, default `agora`)**, owned within the same BFF domain owner.

1. **PostgreSQL adapter (`PostgresTradingRoomStore`):**
   - Every logical mutation opens **one** `psycopg` connection/transaction (`with self._connect() as conn:`) and commits or rolls back ALL participating writes atomically.
   - **Deterministic lock acquisition order (deadlock-free):**
     1. `"agora"."trading_room_idempotency"` — `SELECT ... FOR UPDATE` / `INSERT ... ON CONFLICT DO NOTHING` on the composite primary key `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)` to serialize duplicate concurrent retries.
     2. `"agora"."library_quota_usage"` — `SELECT ... FOR UPDATE` on `scope_key` (`tenant:<tenant_id>` then `user:<tenant_id>:<user_id>`) when the operation is a Library mutation, reserving mutation count and aggregate byte headroom before any write.
     3. `"agora"."trading_room_store_state"` — `SELECT payload FROM "agora"."trading_room_store_state" WHERE state_id = 'trading-room-v1' FOR UPDATE` whenever workspace, workspace version, proposal, or revision decision state participates in the mutation. Library-only mutations (e.g., collection edit, draft save, grant update, search-only update) do **not** lock `trading_room_store_state`.
     4. `"agora"."library_assets"` — `SELECT ... FOR UPDATE` ordered by `asset_id ASC`.
     5. `"agora"."library_releases"` — `SELECT ... FOR UPDATE` ordered by `release_id ASC`.
     6. `"agora"."library_installations"` — `SELECT ... FOR UPDATE` ordered by `installation_id ASC`.
     7. Remaining writes (`library_asset_revisions`, `library_access_grants`, `library_collections`, `library_search_index`, `library_audit_events`, and `UPDATE trading_room_store_state` if workspace changed) followed by writing the final `(response_status, response_etag, response_body)` into `"agora"."trading_room_idempotency"`, then single `COMMIT`.
   - **Why Library tables are normalized relational tables instead of inside the `trading-room-v1` JSONB blob:** Doc 06 §10 specifies up to 10,000 tenant releases, 260,000 search rows (~508 MiB), 32 MiB/user retained payload, and a 64 GiB aggregate tenant cap. Storing Library state inside the single `trading_room_store_state` JSONB row would hit PostgreSQL's 1 GiB field limit, cause full-blob rewrites on every read/write, and break bounded search projection and retention. Normalized `"agora"."library_*"` tables inside the same Postgres schema solve scale while retaining single-transaction ACID atomicity with `trading_room_store_state`.

2. **In-memory adapter (`TradingRoomStore`):**
   - Retains the exact same public store contract for unit tests and `"off"` mode.
   - Adds `self._lock = threading.RLock()` and an internal `_atomic_transaction()` context manager that snapshots affected collections before applying the mutation and restores the snapshot on any exception before re-raising.
   - Enforces the exact same CAS checks, idempotency request-hash/replay rules, quota checks, and cross-tenant guards as `PostgresTradingRoomStore`.

### 1.2 Closure of All Five Doc 07 §4 `TARGET_GAP` Items

| Doc 07 §4 Gap | Verified Baseline Defect (`d541fac0b7`) | Frozen Target Contract (`SPECIFIED`) |
|---|---|---|
| **Gap 1: Pre-read ETag check & unguarded `upsert_workspace`** | `service.py:422` (`require_workspace_etag`) validates a previously loaded workspace snapshot; `store.py:480` (`upsert_workspace`) accepts no expected version/ETag argument. Concurrent writers can overwrite each other. | Move authoritative CAS **inside** the `FOR UPDATE` / `RLock` transaction via `store.commit_workspace_mutation(...)` accepting `expected_workspace_etag: Optional[str]`, `expected_dashboard_version: Optional[int]`, and `create_if_absent: bool`. Keep `require_workspace_etag` only as a fast pre-check for `428 missing_if_match` syntax; the store transaction is the sole concurrency gate and raises `WorkspaceConflictError` (`412 PRECONDITION_FAILED`) on mismatch. |
| **Gap 2: Non-atomic multi-call `persist_workspace_with_version`** | `service.py:480` calls `store.upsert_workspace(...)` then `store.record_workspace_version(...)` in two separate `PostgresTradingRoomStore._call` transactions; `accept_workspace_proposal` (`service.py:2116-2161`) and `accept_widget_revision_proposal` (`service.py:2776-2820`) execute 4 separate `_call` transactions (workspace, version, proposal status, revision decision log). | Replace multi-call sequences with single-transaction store operations: `commit_workspace_mutation(...)`, `commit_workspace_proposal_acceptance(...)`, `commit_widget_revision_acceptance(...)`, `commit_workspace_rollback(...)`, `commit_proposal_rejection(...)`, and `commit_library_install_apply(...)` / `commit_library_uninstall_apply(...)`. Every workspace write + `TradingRoomDashboardVersion` creation + proposal status transition + `workspace_revision_decisions` entry + Library installation/audit/search update + idempotency receipt commits in **one** transaction. `persist_workspace_with_version` delegates to `commit_workspace_mutation` and stops issuing separate `upsert_workspace` + `record_workspace_version` calls. |
| **Gap 3: Boolean early `check_idempotency` without hash/replay** | `service.py:313` calls `store.check_and_record_idempotency_key` *before* validation/CAS/write and stores only `Dict[str, bool]`, returning `409 IDEMPOTENCY_CONFLICT` even on legitimate network retries of identical requests and permanently poisoning keys after 4xx validation errors. | Replace with `"agora"."trading_room_idempotency"` (and mirrored dict on `TradingRoomStore`). Composite key: `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`. Canonical request hash: `request_sha256 = sha256(canonical_json({"method", "normalized_path", "if_match", "body"}))` using `sort_keys=True, separators=(",", ":"), ensure_ascii=False`. Pre-commit validation/auth/CAS/4xx/5xx failures roll back and write **no** receipt. Committed mutations persist `(request_sha256, response_status, response_etag, response_body)` atomically in the same transaction. Retry with same key + same `request_sha256` replays exact persisted status/ETag/body with header `Idempotency-Replayed: true` and **0** new versions, **0** new audit rows, and **0** quota decrement. Same key + different `request_sha256` returns `409 IDEMPOTENCY_CONFLICT` (`detail_type: "idempotency_payload_mismatch"`). |
| **Gap 4: Missing `If-Match` on `accept_workspace_proposal`** | `routes/workspaces.py:135` (`accept_workspace_proposal`), `service.py:2048`, and `execute-plans/src/lib/bff-v1/agora/tradingRoom.ts:1277` (`acceptTradingRoomWorkspaceProposalWithMeta`) have no `If-Match` parameter, unlike `accept_widget_revision_proposal` and `rollback_workspace_version`. | Add `if_match: Optional[str] = Header(default=None, alias="If-Match")` to `routes/workspaces.py:accept_workspace_proposal` and `service.py:accept_workspace_proposal`; extend `execute-plans/src/lib/bff-v1/agora/tradingRoom.ts:acceptTradingRoomWorkspaceProposalWithMeta` to accept `TradingRoomWorkspaceMutationOptions` (`ifMatch`, `idempotencyKey`) via `mutationHeaders(options)`. See §1.3 for exact Create vs Replace rules. |
| **Gap 5: Missing Library persistence owner, schema, and migration** | No Library tables, models, access predicates, or routes exist at `d541fac0b7`. | Closed in §§2–5 below under existing `services/control-plane/bff/agora/trading_room/` owner (`PostgresTradingRoomStore` + exclusive `library_*.py` modules + `routes/library.py`), sharing the same `agora` Postgres schema and single-transaction boundary. |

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

| Scenario | Exact Behavior (Both `PostgresTradingRoomStore` and `TradingRoomStore`) | Observable HTTP / State Outcome |
|---|---|---|
| **Crash before `COMMIT`** (validation, serialization, or DB error mid-transaction) | Transaction rolls back completely. Zero workspace, version, proposal, decision, Library, audit, or idempotency rows written. | `500 INTERNAL_ERROR` (or 4xx on validation); workspace remains at `vN`; client retries cleanly with same `Idempotency-Key`. |
| **Crash after `COMMIT` before HTTP response reaches client** | All mutations AND the `(request_sha256, response_status, response_etag, response_body)` idempotency row are durably committed. | Client retries with same `Idempotency-Key` and identical payload → `200`/`201` with exact original `ETag` & body + `Idempotency-Replayed: true`; **0** duplicate versions, installations, or audit rows. |
| **Concurrent retry with same `Idempotency-Key` & identical payload** | Request 2 blocks on idempotency PK lock / `RLock` until Request 1 commits, then reads committed receipt. | Request 1 executes once; Request 2 receives exact replay (`Idempotency-Replayed: true`). |
| **Reuse of `Idempotency-Key` with different payload or `If-Match`** | `request_sha256` differs from committed receipt for `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`. | `409 IDEMPOTENCY_CONFLICT` (`detail_type: "idempotency_payload_mismatch"`, `retryable: false`). |
| **Two concurrent workspace edits with same `If-Match` (different keys)** | Transaction 1 acquires `FOR UPDATE` on `trading_room_store_state`, verifies CAS, commits `v(N+1)`. Transaction 2 acquires lock, observes `v(N+1) != vN` / ETag mismatch, rolls back. | Request 1 → `200`; Request 2 → `412 PRECONDITION_FAILED` (`workspace_etag_mismatch`) with latest ETag and version. |
| **Two concurrent initial-create accepts (`If-Match: "tr-workspace:none"`)** | Transaction 1 creates `v1` for `(tenant_id, user_id, strategy_id)` and commits. Transaction 2 observes existing workspace inside `FOR UPDATE` and rolls back. | Request 1 → `200` (`v1`); Request 2 → `412 PRECONDITION_FAILED` (`workspace_already_exists`). |
| **Validation/auth/CAS failure on first attempt with `Idempotency-Key: K`** | Transaction aborts before writing idempotency receipt. | `400`/`403`/`412`/`422`; key `K` is NOT poisoned and no receipt row is consumed. |
| **Cross-tenant or cross-user workspace mutation attempt** | Authenticated scope from `resolve_canonical_agora_scope(identity)` checked inside transaction before any mutation. | Workspace routes → `403 FORBIDDEN` (`cross_user_workspace_access_forbidden`); Library private routes → `404 RESOURCE_NOT_FOUND` (masked); 0 writes. |

### 1.5 Frozen Atomic Store & Service Method Signatures (`store.py` / `service.py` Patch Request for Backend Integrator)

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

# New single-transaction methods on TradingRoomStore & PostgresTradingRoomStore:
def commit_workspace_mutation(
    self,
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: Optional[str],
    expected_etag: Optional[str],
    expected_dashboard_version: Optional[int],
    create_if_absent: bool,
    strategy_id_for_create: Optional[str],
    idempotency: Optional[IdempotencyContext],
    mutate_fn: Callable[[Optional[Dict[str, Any]]], Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]], Optional[Dict[str, Any]], int, Dict[str, Any]]],
    # mutate_fn(current_workspace) -> (next_workspace, version_kwargs, proposal_update, decision_entry, http_status, response_body)
) -> AtomicCommitResult: ...

def commit_proposal_rejection(
    self,
    *,
    tenant_id: str,
    user_id: str,
    proposal_kind: Literal["workspace_proposal", "widget_revision_proposal"],
    proposal_id: str,
    reason: str,
    now: str,
    idempotency: Optional[IdempotencyContext],
) -> AtomicCommitResult: ...
```

- `mutate_fn` runs **inside** the `FOR UPDATE` / `RLock` transaction on the freshly loaded authoritative workspace record so derived fields (`dashboardVersion`, `_touch_workspace`, `beforeSpec` hash verification, and ETag) are computed against live locked state, never against a stale pre-read snapshot.
- Library installation/upgrade/rollback/uninstall calls `store.commit_library_workspace_operation(...)` which executes **both** `library_*` checks/writes (rechecking `publication_state == 'published'`, `revocation_state`, quota reservation, installation pin upsert, audit, search projection) **and** the workspace CAS + version + proposal + decision writes inside that **single** transaction!

---

## 2. Frozen Library Data Model, Normalized PostgreSQL Schema, Keys, Indexes, and Access Predicates

### 2.1 Authority Mapping & Non-Duplication Invariants

| Logical Object | Canonical Authority (Reused — Never Duplicated) | Library Table / Responsibility |
|---|---|---|
| Widget definition & renderer/data/interaction allowlists | A3 Canonical Registry (`services/control-plane/specs/agora/widget_registry.v1.json`, successor `widget_registry.v2` via WP-2) | Read-only reference via `(widget_type, registry_version, registry_checksum)`; Library never defines or weakens allowlists |
| Widget configuration | `WidgetSpecV2` (`https://pantheon/agora/widget_spec/v2`, successor `2.1`) / `TradingRoomWidgetSpec` | `agora.library_asset_revisions.canonical_payload` stores immutable validated snapshot + `content_sha256` |
| Workspace template | `DashboardRecipeV2` (`https://pantheon/agora/dashboard_recipe/v2`) / `TradingRoomViewSpec[]` with declared `parameter_slots` | `agora.library_asset_revisions.canonical_payload` stores sanitized recipe/views + slots; active workspaces remain solely in `trading_room_store_state` |
| Asset identity & private draft pointer | Agora Trading Room owner | `agora.library_assets` (stable `asset_id`, kind, visibility, owner, status) |
| Immutable publication release | Agora Trading Room owner | `agora.library_releases` (monotonic `release_number`, SemVer `release_version`, sanitized `revision_id` FK, `dependency_lock`, `publication_state`) |
| Explicit sharing grants | Agora Trading Room owner | `agora.library_access_grants` (tenant-scoped user/role/group grants) |
| Personal collection & update-following preference | Agora Trading Room owner | `agora.library_collections` (bookmarks, personal folders/tags, `follow_updates` boolean — never copies payload or grants access) |
| Installed pin & workspace binding | Agora Trading Room owner | `agora.library_installations` (exact pinned `release_id`, `dependency_lock`, `recipient_bindings`, `workspace_id`, `workspace_version_id`) |
| Authorized search projection | Agora Trading Room owner | `agora.library_search_index` (bounded 2 KiB rows, zero per-recipient duplication of shared releases) |
| Shared idempotency & audit & quotas | Agora Trading Room owner | `agora.trading_room_idempotency`, `agora.library_audit_events`, `agora.library_quota_usage` |

### 2.2 Exact Relational Schema in `"agora"` Schema (DDL-Grade Contract)

All tables are created in `"${AGORA_TRADING_ROOM_STORE_SCHEMA}"` (default `"agora"`), bootstrapped idempotently by `PostgresTradingRoomStore._bootstrap()` delegating to `library_store.bootstrap_library_schema(conn, schema)` and tracked by `services/control-plane/bff/agora/trading_room/migrations/001_agora_library_and_idempotency.sql`.

#### Table 1: `"agora"."trading_room_idempotency"` (Shared by Workspace + Library Mutations)
- **Columns:**
  - `tenant_id TEXT NOT NULL`
  - `user_id TEXT NOT NULL`
  - `operation_id TEXT NOT NULL`
  - `resource_scope_id TEXT NOT NULL`
  - `idempotency_key TEXT NOT NULL CHECK (char_length(idempotency_key) BETWEEN 1 AND 128)`
  - `request_sha256 CHAR(64) NOT NULL`
  - `state TEXT NOT NULL CHECK (state IN ('completed', 'unresolved'))`
  - `response_status INTEGER NOT NULL`
  - `response_etag TEXT`
  - `response_body JSONB NOT NULL CHECK (octet_length(response_body::text) <= 4096)`
  - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
  - `expires_at TIMESTAMPTZ NOT NULL` *(default `created_at + INTERVAL '7 days'` for `completed`; `NULL`/non-expiring while `unresolved`)*
- **Primary Key:** `(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)`
- **Indexes:**
  - `idx_tr_idem_user_created ON (tenant_id, user_id, created_at DESC)` *(enforces 1,400 retained cap per user)*
  - `idx_tr_idem_expires ON (expires_at) WHERE state = 'completed'` *(daily bounded TTL cleanup)*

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
  - `prunable_after TIMESTAMPTZ` *(NULL for current draft or referenced by any release/installation; set to `now() + INTERVAL '30 days'` when superseded and unreferenced)*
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

Authenticated scope is resolved exclusively via `services/control-plane/bff/agora/identity/scope.py:resolve_canonical_agora_scope(identity)` returning `(tenant_id, user_id)`, plus authenticated `roles = TradingRoomService._identity_roles(identity)` and verified JWT `groups` claim (if present on verified token claims; **never** read from request headers/body).

| Resource / Visibility | Authorized Read / Discovery Predicate | Authorized Install Predicate | Unauthorized Response |
|---|---|---|---|
| `visibility = 'private'` | `row.tenant_id == caller.tenant_id AND row.owner_user_id == caller.user_id AND row.status != 'deleted_tombstone'` | Same as read (owner's own private asset/draft or self-published release) | `404 RESOURCE_NOT_FOUND` (`library_resource_not_found`) — existence masked |
| `visibility = 'shared'` | `row.tenant_id == caller.tenant_id AND (row.owner_user_id == caller.user_id OR EXISTS active grant in library_access_grants matching caller.user_id OR authenticated caller.roles/groups)` | Read predicate + grant permission IN `('install', 'export')` (or owner) + `release.publication_state IN ('published', 'deprecated')` | `404 RESOURCE_NOT_FOUND` if no read access; `403 FORBIDDEN` (`library_install_permission_required`) if only `view` grant exists |
| `visibility = 'tenant_published'` | `row.tenant_id == caller.tenant_id AND release.publication_state IN ('published', 'deprecated')` *(owner may still read their own `unlisted`/`revoked` release detail)* | Same + `release.publication_state IN ('published', 'deprecated')` *(for `deprecated`, requires `acknowledgeDeprecation: true`)* | `404 RESOURCE_NOT_FOUND` across tenants or for non-owner on `unlisted`; `409 RESOURCE_CONFLICT` (`library_release_unlisted` / `library_release_revoked`) on install attempt against known release ID |
| `library_collections` entry | `col.tenant_id == caller.tenant_id AND col.user_id == caller.user_id` **JOIN** active read predicate on underlying asset/release | Collection entry NEVER grants access on its own; if underlying grant was revoked or release unlisted, entry surfaces as `access_status: "unavailable"` without leaking updated private title/payload and blocks install | `404 RESOURCE_NOT_FOUND` for foreign `collection_entry_id` |
| Search / counts / autocomplete / thumbnails | Filter `library_search_index` by `tenant_id = caller.tenant_id` AND (`owner_scope_user_id = caller.user_id` OR `visibility = 'tenant_published'` OR `EXISTS active library_access_grants`) **before** `COUNT(*)`, pagination, faceting, or snippet extraction | N/A | Zero rows / zero count contribution for unauthorized assets |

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
| `library.assets.delete` | `DELETE /bff/agora/library/assets/{asset_id}` | Auth, `If-Match`, `Idempotency-Key` | `delete_asset` | Owner-only; hard-deletes if 0 shared releases/installations reference it; otherwise sets `status='deleted_tombstone'` preserving referenced releases/revisions & revocation tombstones |
| `library.assets.publish_preview` | `POST /bff/agora/library/assets/{asset_id}/publish-preview` | Auth | `preview_publish` | Read-only; runs sanitization & redaction scanner on draft payload + metadata; returns `sanitizedPayload`, `redactedFields[]`, `audienceSummary`, `sanitizationRequired: bool`, `previewDigest` (`sha256`), and signed/bounded short-lived `confirmationToken` (15 min TTL, bound to `(tenant_id, user_id, asset_id, draft_revision_id, previewDigest, targetVisibility)`) |
| `library.releases.publish` | `POST /bff/agora/library/assets/{asset_id}/releases` | Auth, `If-Match`, `Idempotency-Key` | `publish_release` | Verifies `confirmationToken` + `previewDigest`; if sanitization modified content, persists a NEW `revision_kind='sanitized_publication'` row so listing NEVER exposes author's private draft revision ID; creates monotonic immutable `library_releases` row + optional initial grants + search row + audit in 1 TX |
| `library.releases.get` | `GET /bff/agora/library/releases/{release_id}` | Auth | `get_release` | Returns immutable release, exact `dependency_lock`, compatibility status for caller, and newer eligible release summary if any |
| `library.releases.deprecate` | `POST /bff/agora/library/releases/{release_id}/deprecate` | Auth, `Idempotency-Key` | `deprecate_release` | Publisher/admin; transitions `published -> deprecated` with optional `replacementReleaseId` & `reason`; updates search `compatibility_status='deprecated'` |
| `library.releases.unlist` | `POST /bff/agora/library/releases/{release_id}/unlist` | Auth, `Idempotency-Key` | `unlist_release` | Publisher/admin; transitions `published|deprecated -> unlisted`; deletes `shared_release` row from `library_search_index` in same TX; denies all new installs (including direct ID & post-preview apply); preserves existing installations |
| `library.releases.revoke` | `POST /bff/agora/library/releases/{release_id}/revoke` | Auth (`agora:security:revoke` / admin role in `identity/scope.py`), `Idempotency-Key` | `revoke_release` | Transitions any non-revoked state → `revoked`; deletes search row; marks active `library_installations` referencing `release_id` as `revoked_blocked` (preserving layout/config for repair); blocks new installs AND runtime activation/execution. Role constant MUST be explicitly mapped in `services/control-plane/bff/agora/identity/scope.py` (never implied). |
| `library.grants.put` | `PUT /bff/agora/library/assets/{asset_id}/grants` | Auth, `If-Match`, `Idempotency-Key` | `upsert_grant` | Owner-only; adds/updates explicit `(principalType, principalId, permission)` grant inside same tenant; rejects cross-tenant principals |
| `library.grants.delete` | `DELETE /bff/agora/library/assets/{asset_id}/grants/{grant_id}` | Auth, `Idempotency-Key` | `revoke_grant` | Owner-only; sets `revoked_at = now()`; immediately stops further reads/downloads/installs under that grant |
| `library.collections.list` | `GET /bff/agora/library/collections` | Auth | `list_collections` | Lists caller's personal bookmarks, folders, personal tags, `followUpdates`, and read-time `updateAvailable` badge (computed on Library read — ZERO background polling scheduler) |
| `library.collections.add` | `POST /bff/agora/library/collections` | Auth, `Idempotency-Key` | `add_collection_entry` | Verifies caller read access first; adds bookmark (max 200/user) without copying payload |
| `library.collections.update` | `PATCH /bff/agora/library/collections/{entry_id}` | Auth, `Idempotency-Key` | `update_collection_entry` | Updates `folderName`, `personalTags`, `followUpdates` |
| `library.collections.delete` | `DELETE /bff/agora/library/collections/{entry_id}` | Auth, `Idempotency-Key` | `remove_collection_entry` | Deletes personal bookmark + its `collection_entry` search row only; does NOT affect shared release or installed workspace |
| `library.export` | `POST /bff/agora/library/assets/{asset_id}/export` and `POST /bff/agora/library/releases/{release_id}/export` | Auth, `Idempotency-Key` | `export_package` | Checks separate export permission + A3 sensitivity rules + redaction; returns signed-digest `agora.library.package.v1` JSON (<= 256 KiB); writes bounded audit event |
| `library.import` | `POST /bff/agora/library/import` | Auth, `Idempotency-Key` | `import_package` | Runs 8-step untrusted validation pipeline (§3.3); creates private draft asset (`origin_type='imported'`, `attribution_verified=false` unless publisher release verified locally); NEVER mutates active workspace |
| `library.install.preview` | `POST /bff/agora/library/installations/preview` | Auth, `Idempotency-Key` | `preview_installation` | Resolves release, rechecks auth + `publication_state` + revocation + Registry checksum + recipient source entitlements (`TradingDataService.list_allowlist()`), binds `parameterSlots` to recipient context, and delegates to `TradingRoomService` to create a canonical `TradingRoomWorkspaceProposal` (for `workspace_template` or full-workspace install) or `WidgetRevisionProposal` / widget-add proposal (for `widget`) with `sourceKind='library_install'` and captured `baseWorkspaceEtag` |
| `library.install.apply` | `POST /bff/agora/library/installations/apply` | Auth, `If-Match`, `Idempotency-Key` | `apply_installation` | Rechecks auth + `publication_state == 'published'` (or acknowledged `deprecated`) + non-revoked + Registry checksum + workspace `If-Match` CAS **inside the single atomic Postgres TX**, committing workspace + `TradingRoomDashboardVersion` + proposal `accepted` + `workspace_revision_decisions` + `library_installations` + audit + idempotency together |
| `library.install.list` / `get` | `GET /bff/agora/library/installations`, `GET /bff/agora/library/installations/{installation_id}` | Auth | `list_installations`, `get_installation` | Lists/gets recipient's installations + read-time `updateAvailable` diff summary (`newerReleaseId`, `newerReleaseVersion`, `compatibilityClass`, `dataDelta`, `rendererDelta`, `factorRuleDelta`) |
| `library.install.upgrade_preview` / `upgrade_apply` | `POST /bff/agora/library/installations/{installation_id}/upgrade-preview`, `.../upgrade-apply` | Auth, (`If-Match` on apply), `Idempotency-Key` | `preview_upgrade`, `apply_upgrade` | Compares installed pin vs target exact release; explicit apply creates new workspace version + new active installation row linking `previous_installation_id` (marking prior `upgraded`); NEVER mutates an existing pin in place |
| `library.install.rollback_preview` / `rollback_apply` | `POST /bff/agora/library/installations/{installation_id}/rollback-preview`, `.../rollback-apply` | Auth, (`If-Match` on apply), `Idempotency-Key` | `preview_rollback`, `apply_rollback` | Validates target prior installation/version lock is compatible, authorized, and NOT revoked; delegates apply atomically to `TradingRoomService.rollback_workspace_version` core + installation pointer update |
| `library.install.uninstall_preview` / `uninstall_apply` | `POST /bff/agora/library/installations/{installation_id}/uninstall-preview`, `.../uninstall-apply` | Auth, (`If-Match` on apply), `Idempotency-Key` | `preview_uninstall`, `apply_uninstall` | Previews removal of selected installed widgets/views while preserving unrelated widgets; explicit apply commits new `TradingRoomDashboardVersion` + `installation.status='uninstalled'` atomically, keeping rollback history intact |

### 3.2 Exact Dependency Lock Envelope (`LibraryDependencyLockV1`)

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
    "chart_spec_version": "2.0",
    "adapter_contract_version": "<exact SemVer X.Y.Z>",
    "release_build_manifest_ref": "<immutable frontend build/manifest ID>"
  },
  "factor_rules": [
    {
      "rule_ref": "<canonical rule id>",
      "rule_version": "<exact rule version>",
      "rule_digest": "sha256:<64-hex>",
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
  5. Validate canonical payload(s) against pinned Registry release & `_validate_widget_spec` (plus WP-2 successor validator when `spec_version == "2.1"` / `ChartSpec 2.0`), verifying no sensitivity downgrade and no unpinned version tokens.
  6. Check plugin/release revocation table; revoked plugin/release → reject or flag `revoked_dependency` (cannot activate).
  7. Check caller's source entitlements (`TradingDataService.list_allowlist()` + tenant/user scope) and record explicit `missingDependencies[]` / `unavailableSources[]` without granting new rights.
  8. Persist as **private draft** (`visibility='private'`, `status='draft'`, `origin_type='imported'`). Set `attribution_verified = true` ONLY if `origin_release_id` resolves in caller's own tenant AND its stored `content_sha256` matches the imported `content_sha256`; otherwise `attribution_verified = false` (displayed as unverified). Never modifies any active workspace.

### 3.4 Recipient Binding, Partial Draft Handling, and Post-Preview Race Protection

1. **Preview (`POST /bff/agora/library/installations/preview`):**
   - Verifies caller read + install permission, `publication_state == 'published'` (or `deprecated` with `acknowledgeDeprecation: true`), and non-revoked status.
   - Evaluates every `data_requirements[]` entry against the recipient's authenticated scope and `TradingDataService.list_allowlist()`; binds every `parameter_slots[]` entry to recipient-supplied values (validated against slot schema) — **never** copying author `tenant_id`, `user_id`, `strategy_id`, or credentials.
   - **Whole-template consistency:** If any required dependency (source, plugin, Registry checksum, or Factor Rule) is unavailable, `canActivate = false` and `missingDependencies[]` lists the affected Widgets in Agora product language.
     - The recipient may explicitly pass `saveUnavailableDraft: true` (or `deselectedOptionalWidgetIds: [...]`) to produce a **new recipient-owned private draft/revision** (`origin_type='copied'`) clearly marking unavailable Widgets; this NEVER creates an active `library_installations` record claiming the original release installed intact.
   - Otherwise, calls `TradingRoomService` to materialize a standard `TradingRoomWorkspaceProposal` (for `workspace_template` or workspace-level install) or `WidgetRevisionProposal` (for `widget` install) tagged with `generation_meta.sourceKind = "library_install"`, `libraryReleaseId`, `recipientBindings`, and captured `baseWorkspaceEtag` / `acceptanceMode`.
2. **Apply (`POST /bff/agora/library/installations/apply`):**
   - Requires `If-Match` (`"tr-workspace:none"` for new workspace creation, or exact current workspace ETag for existing workspace update) and `Idempotency-Key`.
   - Inside **one** atomic Postgres transaction (`commit_library_workspace_operation`):
     1. Re-reads `library_releases` `FOR UPDATE` and re-verifies caller authorization, `publication_state == 'published'` (or acknowledged `deprecated`), and non-revoked plugin/release status. **If the release was unlisted or revoked between preview and apply → abort with `409 RESOURCE_CONFLICT` (`library_release_unlisted` / `library_release_revoked`) and leave workspace untouched!**
     2. Re-verifies workspace `If-Match` CAS inside `trading_room_store_state FOR UPDATE`.
     3. Commits workspace + `TradingRoomDashboardVersion` + proposal `accepted` + `workspace_revision_decisions` + `library_installations` (`status='active'`) + `library_audit_events` + `trading_room_idempotency` atomically.

### 3.5 Deprecation, Unlisting, Grant Removal, Revocation, Entitlement Loss, and Author Deletion Matrix

| Lifecycle Event | Discovery & Search | New Installs (Direct ID + Post-Preview Apply) | Existing Installations & Runtime | Tombstone / Retention Rule |
|---|---|---|---|---|
| **Unlist release** (`published -> unlisted`) | Immediately removed from `library_search_index` in same TX; hidden from all discovery | **DENIED** (`409 library_release_unlisted`) for direct ID, stale search result, AND apply after earlier preview | Existing active installations, pins, copies, and rollback history remain intact; no implicit upgrade | Release row kept while referenced by installations; unreferenced retired releases eligible for 30-day cleanup |
| **Remove sharing grant** (`revoked_at = now()`) | Immediately excluded by access predicate on search/read | **DENIED** (`404 library_resource_not_found`) | Previously exported/imported copies cannot be recalled; recipient's own live data queries still checked independently by `TradingDataService` | Grant row soft-revoked for audit lineage |
| **Deprecate release** (`published -> deprecated`) | Visible with `compatibility_status='deprecated'` and `replacement_release_id` | Permitted ONLY with explicit `acknowledgeDeprecation: true`; otherwise `409 library_release_deprecated_ack_required` | Continue working while dependencies remain supported/authorized; UI shows explicit upgrade comparison | Preserved per normal release retention |
| **Security/safety revoke** (`* -> revoked`) | Removed from `library_search_index` in same TX | **BLOCKED** (`409 library_release_revoked`) | **BLOCKED despite exact pins:** active installations marked `revoked_blocked`; workspace open/refresh & plugin activation refuse execution, dispose affected instance, preserve layout/config for repair, and offer compatible replacement preview | **NEVER deleted** by quota cleanup or author deletion (permanent safety tombstone) |
| **Lose source entitlement** | Source capability marked unavailable per owner | Install preview marks `canActivate: false` with missing capability | Future reads denied by `TradingDataService` / BFF owner; clear protected cached results per owner policy | No mutation to shared release |
| **Delete private asset** (`DELETE /assets/{id}`) | Removed from owner's private search rows | No new releases; existing shared releases remain governed by their own state | Never cascade-deletes other users' authorized copies or referenced immutable releases | If unreferenced: hard-delete asset + private drafts; if referenced by any release/installation: transition to `status='deleted_tombstone'` retaining minimal tombstone + referenced revisions |
| **Uninstall from workspace** | No change to shared release | No change | New `TradingRoomDashboardVersion` removes selected installed widgets/views; unrelated widgets & rollback record preserved; `installation.status='uninstalled'` | Keeps audit + rollback reference; frees 1 slot against user's 200 active installation cap |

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
| `LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER` | `20` / user / UTC day (subset of 200) | Applies to draft revision create, publish with new sanitized revision, and import |
| `LIBRARY_MAX_METADATA_BYTES_PER_OP` | `16,384` bytes (16 KiB) aggregate changed metadata | Pre-write validation (excludes separately bounded canonical payload, idempotency, audit, and search rows) |
| `LIBRARY_MAX_PORTABLE_PACKAGE_BYTES` | `262,144` bytes (256 KiB) | Pre-write validation on save/publish/export/import |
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
| `trading_room_idempotency` | 1 row per admitted mutation (retries update/replay same row) | <= 4 KiB/row; <= 200 new/user/day; <= 1,400 retained/user | `781.25 MiB/day` | `5.34 GiB` (`1,000 × 1,400 × 4 KiB`) | Completed rows TTL 7 days via existing persistence cleanup; `unresolved` rows count toward 1,400 cap and block new admission if full (no silent expiry) |
| `library_audit_events` | 1 final row per admitted mutation (0 on retries; denied excess uses existing diagnostic counters) | <= 2 KiB/row; <= 200/user/day | `390.625 MiB/day` | `11.45 GiB` over 30-day operational retention | 30-day operational retention via existing persistence cleanup; mandatory longer retention remains under central audit owner |

### 4.3 `docs/operations/storage-manifest.json` Registration Blueprint (For WP-8 Implementation PR)

WP-8 implementation MUST register one `runtime_budgets` entry in `docs/operations/storage-manifest.json` citing:
- `name`: `"Agora Widget & Workspace Template Library persistence and atomic idempotency (agora.trading_room_idempotency, agora.library_*)"`
- `owner`: `"Agora trading-room persistence owner (services/control-plane/bff/agora/trading_room/store.py + library_store.py)"`
- `register_class`: `"RC4"`
- `cadence`, `cap`, `size`, `growth_per_day`, `count_at_hosted_scale`, `cleanup`, `readers` matching §§4.1–4.2 above
- `bound_proof`: `{"file": "services/control-plane/bff/agora/trading_room/library_budgets.py", "contains": "LIBRARY_TENANT_AGGREGATE_CAP_BYTES = 68719476736"}`

> **Residual note (out of scope, already tracked):** `docs/operations/storage-manifest.json` (lines 6922–6966) already documents an existing RC4 residual for unbounded terminal decision events inside `agora.trading_room_store_state`. This Library contract does NOT add any Library records to `trading_room_store_state` and preserves that RC4 residual disposition intact.

---

## 5. Exclusive New Filenames & Write-Ownership Assignment (Doc 08 §§2, 4, 5)

Zero files overlap between component workers and shared integration owners. Component workers author only their exclusive files and hand exact patch requests to the named Integration Owner for shared surfaces.

### 5.1 `ajoe734/pantheon` Exclusive Ownership Map

| Lane / Owner | Exclusive Files | Rule |
|---|---|---|
| **WP-8 Backend Library Persistence Worker** *(exclusive new files under existing `trading_room` owner)* | `services/control-plane/bff/agora/trading_room/library_budgets.py`<br>`services/control-plane/bff/agora/trading_room/library_models.py`<br>`services/control-plane/bff/agora/trading_room/library_store.py`<br>`services/control-plane/bff/agora/trading_room/library_service.py`<br>`services/control-plane/bff/agora/trading_room/routes/library.py`<br>`services/control-plane/bff/agora/trading_room/migrations/001_agora_library_and_idempotency.sql`<br>`services/control-plane/bff/agora/trading_room/test_workspace_atomic_cas.py`<br>`services/control-plane/bff/agora/trading_room/test_library_persistence.py` | Creates and owns all Library logic, DDL, budgets, and focused tests; submits exact wiring patch request to Backend Integrator |
| **Backend Integration Owner** *(shared existing files)* | `services/control-plane/bff/agora/trading_room/store.py`<br>`services/control-plane/bff/agora/trading_room/service.py`<br>`services/control-plane/bff/agora/trading_room/router.py`<br>`services/control-plane/bff/agora/trading_room/routes/workspaces.py`<br>`services/control-plane/bff/agora/trading_room/routes/common.py`<br>`services/control-plane/bff/agora/trading_room/test_agora_projections_workspace_pool_identity.py`<br>`services/control-plane/bff/contract_snapshots/backend_routes_manifest.json`<br>`docs/bff/contract_snapshots/route-diff-baseline.json`<br>`docs/operations/storage-manifest.json` | Sole writer applying atomic CAS/`If-Match`/idempotency hooks, mounting `build_library_router(ctx)`, registering `storage-manifest.json`, and retiring Alias A |
| **Canonical Contract Owner** *(shared spec files)* | `services/control-plane/specs/agora/v3_1/agora_library_v1.schema.json`<br>`services/control-plane/specs/agora/v3_1/capability_manifest_v1_15.json`<br>`services/control-plane/specs/agora/bundle_index.v1_15.json`<br>`services/control-plane/openapi/agora_v1_15.openapi.yaml` | Publishes canonical Library JSON Schemas and OpenAPI bundle consumed by `execute-plans/scripts/contract-drift-check.mjs --write` (reconciled to `v3_1/` + `bundle_index.v1_15.json`, retiring any separate `v16/` path) |

### 5.2 `ajoe734/execute-plans` Exclusive Ownership Map

*(Separate repository `ajoe734/execute-plans` — NEVER materialized inside Pantheon)*

| Lane / Owner | Exclusive Files | Rule |
|---|---|---|
| **WP-8 Frontend Library UI Worker** *(exclusive new files under existing `src/agora/` & `src/lib/bff-v1/agora/` owners)* | `src/lib/bff-v1/agora/library.ts`<br>`src/lib/bff-v1/agora/library.test.ts`<br>`src/agora/library/LibraryBrowserPanel.tsx`<br>`src/agora/library/LibraryAssetDetailDrawer.tsx`<br>`src/agora/library/LibrarySavePublishDialog.tsx`<br>`src/agora/library/LibraryInstallBindingDialog.tsx`<br>`src/agora/library/LibraryImportExportDialog.tsx`<br>`src/agora/library/LibraryBrowserPanel.test.tsx`<br>`src/agora/library/LibraryWorkflows.test.tsx`<br>`src/agora/library/fixtures/libraryContractFixtures.ts` | Test fixtures live strictly under `fixtures/` and are NEVER imported in production bundles; Library install delegates to existing workspace preview/accept client |
| **Frontend Integration Owner** *(shared existing files)* | `src/lib/bff-v1/agora/tradingRoom.ts`<br>`src/lib/bff-v1/agora/tradingRoom.test.ts`<br>`src/agora/TradingDeskLayout.tsx`<br>`src/agora/pages/trading-room/TradingRoomWorkspace.tsx`<br>`src/agora/trading-room/WorkspaceGridEditor.tsx`<br>`src/agora/drawers/GlobalDrawers.tsx`<br>`e2e/agora-shell-hosted.spec.ts` | Sole writer wiring `If-Match` onto `acceptTradingRoomWorkspaceProposalWithMeta`, mounting Library panels/triggers in Trading Desk navigation/workspace, and deleting Alias A E2E stub |
| **Canonical Contract Owner (FE generated outputs)** | `src/lib/bff-v1/agora/types.ts`<br>`src/lib/bff-v1/agora/contract-snapshot.json` | Regenerated exclusively via `scripts/contract-drift-check.mjs --write` |

---

## 6. Exhaustive Caller Inventory of Both `get_strategy_workspace` GET Aliases & `TEMP_COMPAT` Retirement Trigger

### 6.1 Complete Verified Caller Inventory

Inspected via full-repository `git grep` across `ajoe734/pantheon@d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` and `ajoe734/execute-plans@d6c109ad29975d64d5227759f92c26c6888ddc14`:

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

#### Related Strategy Lookup Route (Explicitly Inventoried — Zero Blind Spots)

- `GET /bff/agora/trading-room/workspaces/lookup?strategy_id=...&strategy_version=...` (`workspaces.py:202`, `service.py:2230`):
  - **Callers:** 0 production FE callers in `execute-plans`; 1 BE unit test (`test_agora_projections_workspace_pool_identity.py:91,123`); 2 route manifests (`backend_routes_manifest.json:545`, `route-diff-baseline.json:1413-1415`).
  - **Disposition:** `KEEP` as a distinct query-parameter lookup endpoint delegating to the same `store.get_workspace_for_strategy(...)` read owner (not a duplicate writer or conflicting strategy-path alias).

### 6.2 Mandatory `TEMP_COMPAT` Closure Contract for Alias A (Doc 07 §7)

| Required Field | Frozen Decision |
|---|---|
| **Artifact / Symbol** | `pantheon:services/control-plane/bff/agora/trading_room/routes/workspaces.py:229` (`@router.get("/bff/agora/trading-room/strategies/{strategy_id}/workspace")`) |
| **Accountable Owner** | `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` (`pantheon` `workspaces.py` + route snapshots + BE test) & `AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208` (`execute-plans` `e2e/agora-shell-hosted.spec.ts:742`) |
| **Supported Consumers During Window** | Only the 2 test call sites listed above (`test_agora_projections_workspace_pool_identity.py:86,110` and `e2e/agora-shell-hosted.spec.ts:742`) plus any pre-cutover dev browser sessions in flight |
| **Behavior During Window** | Strictly delegates to `ctx.service.get_strategy_workspace` (zero independent validation or logic); emits `Deprecation: true` and `Link: </bff/agora/strategies/{strategy_id}/trading-room/workspace>; rel="successor-version"` |
| **Exact Removal Trigger** | All four conditions satisfied: (1) `e2e/agora-shell-hosted.spec.ts:742` branch deleted on `execute-plans` `dev`; (2) `test_agora_projections_workspace_pool_identity.py:86,110` migrated to Alias B + 404 assertion added; (3) `backend_routes_manifest.json` & `route-diff-baseline.json` regenerated; (4) hosted dev BFF access logs show `0` non-synthetic requests to `/bff/agora/trading-room/strategies/*/workspace` for 7 consecutive calendar days after WP-8 lifecycle PR deploys |
| **Exact Release Boundary / Hard Deadline** | Must be removed **before WP-8 closes** (hard ceiling: `agora.library.v1` WP-8 hosted acceptance release; cannot be deferred to a post-WP-8 cleanup task) |
| **Required Removal Evidence** | `git grep` across `pantheon` and `execute-plans` returning 0 active source/test/manifest hits, regenerated route snapshots, green `test_agora_projections_workspace_pool_identity.py` + `e2e/agora-shell-hosted.spec.ts`, and merge commit SHAs recorded in Doc 07 §6 ledger |

### 6.3 Updated Doc 07 §6 Disposition Ledger Rows (Ready for SD Integrator Sync)

| Repo + Base SHA | File + Symbol | All Callers | Target Owner | Action | Migration Dependency & Responsible Lane | Verification & Deletion Timing |
|---|---|---|---|---|---|---|
| `pantheon@d541fac0b7` | `services/control-plane/bff/agora/trading_room/routes/workspaces.py:229` (`GET /bff/agora/trading-room/strategies/{strategy_id}/workspace`) | `test_agora_projections_workspace_pool_identity.py:86,110`, `e2e/agora-shell-hosted.spec.ts:742`, 2 route snapshots (0 prod callers) | `TradingRoomService.get_strategy_workspace` via Alias B | `TEMP_COMPAT` | Migrate 2 test sites + 7d 0-traffic dev log check; Backend + Frontend Integrators | Delete before WP-8 closes (see §6.2) |
| `pantheon@d541fac0b7` | `services/control-plane/bff/agora/trading_room/routes/workspaces.py:230` (`GET /bff/agora/strategies/{strategy_id}/trading-room/workspace`) | `tradingRoom.ts:1353`, `TradingRoomWorkspace.tsx:732`, `GlobalDrawers.tsx:1653,2014`, 3 E2E specs, 7 test files | Same (`TradingRoomService.get_strategy_workspace`) | `KEEP` | None (canonical alias); migrate `?version=` test param to `?strategy_version=` | Retain permanently |
| `pantheon@d541fac0b7` | `services/control-plane/bff/agora/trading_room/service.py:313` (`check_idempotency`) & `store.py:422` (`check_and_record_idempotency_key` boolean dict) | All workspace/decision/intent mutation methods in `service.py` | Atomic `agora.trading_room_idempotency` in `TradingRoomStore` / `PostgresTradingRoomStore` | `MIGRATE_DELETE` | WP-8 / WP-3 Backend Integrator | Migrate callers to `IdempotencyContext` + request-hash replay; delete boolean-only `_idempotency_keys` path in same PR |
| `pantheon@d541fac0b7` | `services/control-plane/bff/agora/trading_room/service.py:480` (`persist_workspace_with_version` split 2-call write) | `accept_workspace_proposal`, `update_workspace_layout`, `add/patch_workspace_view`, `add/patch_workspace_widget`, `accept_widget_revision_proposal`, `rollback_workspace_version` | Single-TX `store.commit_workspace_mutation` | `EXTEND` | WP-8 / WP-3 Backend Integrator | Refactor all callers to single atomic TX; prove via `test_workspace_atomic_cas.py` |
| `pantheon@d541fac0b7` | `services/control-plane/bff/agora/trading_room/routes/library.py` & `library_*.py` | Planned Library UI (`execute-plans/src/agora/library/*`) & Servant flows | `TradingRoomService` + `PostgresTradingRoomStore` (`agora.library_*`) | `EXTEND` *(replaces Doc 07 `NOT_FOUND`)* | WP-8 Persistence & Library UI lanes | Frozen in §§2–5; verified via `test_library_persistence.py` & `LibraryWorkflows.test.tsx` |

---

## 7. Frozen Contract Fixtures & Verification Matrix (SD §14.2 Row 9)

All digests below were computed and verified programmatically against `services/control-plane/bff/agora/widget_registry.py:_validate_widget_spec` at `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9`.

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

### 7.3 Fixture C — Valid `agora.library.package.v1` Export/Import Envelope (Validated Against Live `widget_registry.v1`)

- **Live validator result (`_validate_widget_spec`):** `{"valid": true, "errors": [], "registry_version": "widget_registry.v1", "schema_hash": "add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4"}`
- **Verified `content_sha256`:** `a972930f88d29f9ae2d3aa0fd21ba261e8975217e5ebb015f1d6e48bd10f0f9b` (`1,067` bytes <= 128 KiB)
- **Verified `query_param_schema_digest`:** `4e1ed1651cb6c609d5fa254f781d4e66676144dc346f57ee35d28d9960f72ebe`
- **Verified `package_sha256`:** `7b70a0a942e2fd5261a293f85ff442cb0ea867f86f501b95521c57b1fe267cd5` (`2,621` bytes <= 256 KiB)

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
      "registry_checksum": "add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4"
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
  "package_sha256": "7b70a0a942e2fd5261a293f85ff442cb0ea867f86f501b95521c57b1fe267cd5"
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
| `NEG-INSTALL-REVOKED` | Release or pinned plugin revoked before `apply` or before runtime mount | `409 RESOURCE_CONFLICT` (`library_release_revoked`); existing installation marked `revoked_blocked` |
| `NEG-AUTH-PRIVATE-MASK` | User B (same or foreign tenant) reads/searches User A's private `asset_id` | `404 RESOURCE_NOT_FOUND` (`library_resource_not_found`); 0 search hits, 0 count leak |

### 7.5 Verification & Acceptance Gate Mapping (Doc 06 §11 + Doc 07 §4)

| Verification Level | Target Tests / Probes | Proves |
|---|---|---|
| **Local Unit & Contract (Memory + Postgres)** | `test_workspace_atomic_cas.py` + `test_library_persistence.py` + `test_postgres_store.py` (`TEST_DATABASE_URL`) | Doc 07 §4 gaps 1–5 (CAS, single-TX rollback on injected crash, request-hash replay, `If-Match` create/replace) + Doc 06 §11 journeys 1–10 + quota/cleanup enforcement + 100% adapter parity |
| **Frontend Component & Client** | `library.test.ts` + `LibraryBrowserPanel.test.tsx` + `LibraryWorkflows.test.tsx` + updated `tradingRoom.test.ts` | Exact client headers (`If-Match`, `Idempotency-Key`), recipient binding UX, denied/unlisted/revoked states, zero production fixture fallback |
| **Integrated Source & Alias Retirement** | `test_agora_projections_workspace_pool_identity.py` + `e2e/agora-shell-hosted.spec.ts` + `scripts/contract-drift-check.mjs` + `git grep` | Single canonical workspace mutation path, regenerated contract types/manifests, Alias A retirement |
| **Hosted Dev Read-Only Acceptance Probe** *(separate delivery gate)* | Executable read-only probe verifying hosted `AGORA_TRADING_ROOM_STORE_BACKEND=postgres`, `agora.library_*` tables present, `GET /bff/agora/library/search` auth boundary, `storage-manifest.json` bounds, and 0 Alias A traffic | Required before reporting WP-8 as `accepted` on hosted dev (never claimed by this doc freeze) |

---

## 8. Downstream Consumer Handoff & Residual Findings (Doc 08 §7)

| Consumer Lane | Unblocked Immediately by This Freeze | Remaining Dependency Before Integrated Acceptance |
|---|---|---|
| **WP-8 Library Persistence (BE)** | Full relational schema, atomic transaction helpers, REST API, access predicates, sanitization, export/import v1, budgets, exclusive filenames | Backend Integrator wiring into `store.py`/`service.py`/`router.py`/`workspaces.py`; WP-2 v2 schema plugin/Vega validator hook when `spec_version == "2.1"` lands |
| **WP-8 Library UI (FE)** | Full REST API contract, error codes, ETag/`If-Match`/`Idempotency-Key` headers, exclusive filenames, frozen contract fixtures for unit tests | Generated `types.ts` from Canonical Contract Owner; real hosted backend + Frontend Integrator wiring |
| **WP-3 Proposal Factory & Shared BE Integrator** | Atomic CAS/`If-Match` (`create` vs `replace`)/request-hash idempotency spec on `TradingRoomService` + `PostgresTradingRoomStore` and Alias A `TEMP_COMPAT` retirement plan | Coordinated FE `acceptTradingRoomWorkspaceProposalWithMeta` `If-Match` update |
| **WP-6 Boundary Review** | Access predicate truth table, 404 existence masking, redaction rules, zero-OpenClaw-on-Library-read guarantee, Agora-only error vocabulary | Live call traces once WP-8 wires to `TradingRoomService` |
| **SD Integrator** | Doc 07 §6 updated ledger rows (§6.3) and Doc 06/SD §14 closure cross-reference | Reconcile sibling freezes (`AGORA-VIZ-SD-SCHEMA-REGISTRY-20261207`, `AGORA-VIZ-SD-DATA-FACTOR-20261207`) into `02_SD` §14.3 closure table |

### Residual Findings Outside This Task Scope

1. **`agora.trading_room_store_state` terminal decision-event retention (existing RC4 residual):** Confirmed in `docs/operations/storage-manifest.json:6944-6966` (`AGORA-DECISION-PROJECTION-TRADING-ROOM-WIRE-20261203`), terminal decision events in `trading_room_store_state` remain uncapped. Already attached to RC4; this Library freeze avoids adding any Library data to `trading_room_store_state` and bounds all new `agora.library_*` and `agora.trading_room_idempotency` tables explicitly under §4.
2. **Group-based sharing claims in `identity/scope.py`:** Verified `services/control-plane/bff/agora/identity/scope.py` currently resolves `tenant_id`, `user_id`, and `capabilities`/`roles`, with no standardized JWT `groups` claim extractor yet. This freeze defines `principal_type IN ('user', 'role', 'group')` so `user` and `role` grants work immediately against existing authenticated claims while `group` grants fail closed unless a verified `groups` claim is present on the authenticated token.
