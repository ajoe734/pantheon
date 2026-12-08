# ADR 2.3 — Required Renderer Scope, Normalized Library Persistence & Lifecycle Contract

- Revision: 2.3 — P0 normalized Postgres migration, fail-closed entitlement wiring, RBAC role closure, and storage-manifest honesty
- Date: 2026-12-08
- Decision status: product scope and v2.3 persistence remediation accepted by the operator; implementation and hosted acceptance remain pending
- Scope: design documentation; this decision does not change runtime code, create canonical tasks, install packages or deploy features
- Source baselines: Pantheon `ead9b7c60` (historical audit `29f8b9161e163bf97c978645ef150d42a787be9e`); execute-plans `03484ef46` (historical audit `3a082b207e9fdb615501d25099a1f3c6036f8f85`)
- Parents: [SA](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Roadmap](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md), [Library Persistence Freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md)

## 1. Decision and reason for correction

Vega-Lite integration, the Widget Plugin Runtime, and the Widget / Workspace Template Library are required deliverables. They are not optional investigations and do not depend on first proving that ECharts cannot implement a view. Delivery can follow contract and runtime dependencies; sequencing does not remove a feature from scope.

Revision 2.0 correctly required reuse of existing domain owners, but incorrectly turned that architecture constraint into a product deferral. A renderer adapter, a governed plugin host inside Agora, and Library metadata over existing definitions and revisions all fit the existing ownership model. The operator explicitly requested correcting the deferral and updating this design pack.

| Capability | Binding decision | Required product result |
|---|---|---|
| Vega-Lite | **INTEGRATE** | Governed declarative composition, selections and reusable chart definitions through the existing Agora renderer entry point |
| Widget Plugin Runtime | **IMPLEMENT** | Activate, mount, update, dispose and retire reviewed, versioned Widget components through existing A3 / D1 ownership |
| Widget Library | **IMPLEMENT** | Personal collection, private Widgets, authorized discovery, search, installation, reuse, publication, sharing, export/import and exact version pins |
| Workspace Template Library | **IMPLEMENT** | Save and share whole workspace templates; preview recipient bindings; create or update a workspace through existing proposal/apply/version/rollback |
| Author update visibility | **IMPLEMENT** | Show that a newer eligible version is available; let the user inspect and explicitly upgrade or retain a pin |
| Commercial marketplace | **DEFER** | Payments, commissions, seller settlement and billing subscriptions are outside this implementation scope |

ECharts remains supported while Recharts 2.15.4 is retired onto lazy-loaded ECharts/Vega-Lite (`SD_FREEZE_VEGA_LITE.md §2`). Renderer routing is a per-view decision within the accepted product scope. The term “marketplace” must not be used to defer the required discovery, publication, sharing or installation experience. Optional in-product update following is not a billing subscription.

This ADR supersedes conflicting scope statements in revision 2.0. It extends the frozen contracts through their existing owners; it does not silently amend a published schema or claim that the new runtimes already exist. [SD §8](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#8-required-vega-lite-integration-and-widget-plugin-runtime) defines the successor renderer contracts and migration requirements.

## 2. Existing authority and implementation boundary

[A3](../pantheon_agora_cross_repo_2026-06-20/design-closure/A3_widget_registry_and_chart_grammar_spec.md) already assigns canonical Widget definitions, data/interaction allowlists, Registry release/checksum and renderer validation. [D1](../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md) already assigns proposal, review, implementation, versioned release and controlled activation. The [Dynamic UI pack](../agora_design_pack_dynui_2026-06-28/README.md) already requires full workspace proposals, Widget revision preview, explicit apply, per-trader versions and rollback.

The Library is an Agora product feature implemented in the existing frontend and product BFF process (`agora` PostgreSQL schema). **Revision 2.3 persistence rule:** *"no new microservice"* does **not** mean stuffing Library data into `PostgresTradingRoomStore`'s single-row JSONB cell (`trading_room_store_state`). PR #8571's temporary `library-v1` JSONB row (512 MiB cap, global lock) MUST be replaced by `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` with a real SQL migration runner and the 10 normalized `agora.library_*` & `agora.trading_room_idempotency` tables (`SD_FREEZE_LIBRARY_PERSISTENCE.md §2.2`), decoupled from the JSONB blob while retaining single-TX ACID coordination with Workspace revisions. Similarly, `libprev_*` must converge onto canonical `TradingRoomWorkspaceProposal`, `library_entitlement_fn` MUST be wired fail-closed in `agora/router.py:400` (`P0-2`), and the `revoke` role MUST be explicitly mapped in `identity/scope.py` (`groups` claims fail closed until JWT `groups` extraction is wired).

Implementation first maps the existing owner records and operations. New field names, migrations and routes are then introduced through that owner's versioned contract and generated types. The logical model below specifies required semantics; it is not evidence that these fields or endpoints already exist.

[SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract) makes this mapping a required contract deliverable: exact API/schema/generated types, tables/keys/indexes, access predicates, concurrency/idempotency, chosen transaction/recovery mechanics and valid/invalid fixtures. A contract handed to an implementing consumer cannot leave these choices as “map later.” The [existing-entrypoint map](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) identifies current proposal/accept/revision/version/store operations; Library operations not found in that inspection remain target contracts under the same owner, not invented existing endpoints.

| Object | Authority and storage | Library responsibility |
|---|---|---|
| Widget definition | A3 Registry entry identified by immutable Widget type | Display an authorized projection; never redefine its data, renderer or interaction permissions |
| Widget instance / configuration | Existing WidgetSpec and Widget revision owner | Save a private reusable configuration and link to its revisions |
| Workspace template | Existing DashboardRecipe / Trading Room workspace schema and revision owner | Save a reusable recipe with parameter slots and dependency pins |
| Asset release | Immutable publication metadata referencing an exact existing configuration or recipe revision | Identify author, version, digest, dependency lock and compatibility; never replace the canonical revision payload |
| Listing and access policy | Metadata under the same product owner | Control authorized discovery, description, categories, visibility and publication state |
| Collection entry | Per-user reference metadata | Save, organize and remove a reference without copying the underlying definition or data |
| Installation | Recipient-owned reference and binding metadata associated with existing workspace revisions | Record exact installed release, dependencies, recipient bindings and upgrade history |

The design does not assume an existing generic Library API or metadata schema. Adding the required metadata is in scope; rebuilding the existing Widget or workspace lifecycle is not.

Each business operation has one authoritative implementation/current writer. Search, publish and install may have distinct routes, but manual/Servant/Library callers of the same Workspace mutation must delegate to the existing operation. Do not add another `/preview` or `/apply` implementation merely to match product vocabulary. Required caller migration and deletion of superseded wrappers/registrations belong to WP-8's delivery, with document 07's compatibility safeguards.

## 3. Asset identity, versions and dependency pins

A Library asset has a stable identity and one kind: `widget` or `workspace_template`. Its owner can edit a private draft through the existing revision lifecycle. Publishing creates an immutable release referring to one exact revision, with a digest of its validated, portable configuration. Later changes create another release; published payloads are never overwritten in place.

The release lock records the following logical identities. Implementation uses the successor schemas in SD and maps existing naming conventions instead of introducing a competing wire format.

| Dependency | Required pin |
|---|---|
| Widget definition | Immutable `widget_type` plus exact Registry version and checksum |
| Widget or workspace content | Canonical configuration / recipe revision identity and content digest |
| Custom plugin | Exact `plugin_version`, reviewed artifact digest and compatible `host_api_version`, as authorized by the pinned Registry release |
| Vega rendering | ChartSpec schema / adapter contract identity; compiler and package versions in the compatible release build manifest |
| Calculation | Existing Factor Rule revision / digest and parameter schema when used |
| Data | Approved semantic source ID, required fields and query parameter schema; frozen dataset version / digest only where the existing calculation or research contract requires one |
| Template composition | Exact constituent Widget release/configuration references and the whole dependency lock |

A live chart source is not a frozen dataset. Pinning a template does not freeze incoming market data; freshness, point-in-time rules and data versions still come from the existing source owner. A layout or color change creates a presentation revision without changing the Factor Rule digest. A calculation change creates a new rule revision and a new affected release lock.

Publication versions increase monotonically under the owning lifecycle. Plugin releases retain D1 SemVer. The contract owner defines an explicit compatibility policy for Library release versions; a compatible patch still creates a new immutable release. Neither a `latest` alias nor a version range is stored as the effective installation pin. Discovery may show the newest eligible release, but install/apply resolves and commits exact identities.

An installation does not mutate when an author publishes again. “Update available” opens a comparison of content, data requirements, renderer requirements and migration effects. Upgrade requires explicit apply through the existing revision flow. Rollback restores a previous compatible, authorized lock; it cannot revive a revoked plugin or restore lost data permissions.

## 4. Private, shared and published content

The minimum visibility states are private, explicitly shared and tenant-published. The shared state names permitted existing users or groups under the current identity/authorization model. Tenant publication enables discovery for eligible tenant users; it does not make content internet-public or cross-tenant by default. Cross-tenant reuse is supported through explicit sanitized export/import and recipient validation, without introducing an anonymous public execution surface.

Private Widgets and templates are first-class Library assets. Users can save configurations of existing approved renderers privately without requiring global Registry publication for every personal color, layout or filter change. A new executable Widget component still follows D1, including when intended for a private audience. Private visibility does not authorize arbitrary JavaScript, React, HTML, remote modules or iframe execution.

Access controls apply before search results, counts, autocomplete suggestions, thumbnails and version history are projected. A collection entry never grants access by itself. A forged asset, release, installation or workspace identifier is reauthorized against the authenticated tenant/user context on every operation.

Publication must review both the configuration and metadata. Titles, descriptions, defaults, previews and parameter values can reveal private positions, account IDs, strategy names or other users' data even without a result snapshot. The publish preview identifies the audience and fields that will be shared, redacts prohibited fields and requires explicit confirmation to publish the sanitized configuration. If sanitization changes content, create a new canonical publication revision; a listing must not expose a reference that lets recipients retrieve the author's original private revision. Treat titles and descriptions as text through existing escaping rules. Synthetic or authorized public examples may be used for thumbnails; current private query results are not copied into a listing.

Sharing a definition never shares its author's data entitlement, credentials, hidden owner routing or private results. Widget sensitivity cannot be reduced by copying, exporting or publishing. Source and action allowlists remain authoritative for the recipient. Broker/order/capital authority does not expand through a Library installation.

## 5. Recipient binding and installation transaction

Installation reuses the existing proposal / preview / apply lifecycle:

1. Resolve the requested immutable release, authorize access and verify that its publication state permits a new installation. An unlisted publication cannot be newly installed through a direct ID or stale search result.
2. Validate Registry/schema checksums, renderer/plugin availability, dependency pins and revocation state.
3. Present required sources, fields, calculation references and parameter slots in Agora product language. Bind them to the recipient's own allowed context; never copy the author's tenant/user scope or credentials.
4. Produce a proposed Widget or full workspace with a before/after preview. Show unavailable sources, incompatible dependencies and any effects on existing layout before applying.
5. On explicit apply, recheck authorization, publication eligibility, compatibility and the expected existing workspace revision; commit the installation metadata and resulting workspace revision as one logical operation. A publication unlisted after preview is denied at apply.
6. Return the persisted exact lock and revision. A retry with the same operation identity returns the same result instead of duplicating Widgets or workspaces.

Use an existing atomic transaction where the owner supports it. If existing persistence cannot atomically commit metadata and revision, extend that owner with an idempotent pending/apply record and reconciliation under its existing write path. Do not expose an installation as active while its workspace revision or dependency lock is missing. Concurrent edits return a conflict and a new preview; they do not silently overwrite the user's workspace.

These alternatives are a design constraint, not an unresolved implementation choice that can survive SD handoff. The Library/persistence contract owner must select and specify the actual mechanism for every supported backend, including unique keys, CAS inside the commit boundary, request-hash/result replay, crash/retry behavior and bounded recovery. Document 07 shows that separate existing store calls and pre-read ETag checks do not establish these guarantees. Extend the existing application/store operation; do not add another Workspace writer or independent reconciliation scheduler.

A template is installed consistently as a whole. Missing required dependencies prevent activation. A user may explicitly save a draft with clearly marked unavailable Widgets or deselect optional components in the preview; this creates a new recipient-owned revision rather than pretending the original release installed successfully. Existing workspace content remains usable if an installation fails.

After installation, normal data refresh follows the existing Agora WidgetDataResolver / BFF path. Installation does not copy a dataset, launch research, modify a StrategySpec or route chart refresh through OpenClaw/MCP.

## 6. Required user journeys

| Journey | Required behavior and result |
|---|---|
| Save a Widget | Save the selected validated configuration to “My Widgets,” private by default; retain origin and exact dependency pins |
| Save a workspace | Save the existing recipe as a private template; choose reusable parameter slots; omit user secrets and data snapshots |
| Collect and organize | Add/remove an authorized reference, assign personal folders/tags and find it again without creating a duplicate definition |
| Search | Search authorized names/descriptions/tags; filter by Widget/template, renderer, data requirements, compatibility and publisher |
| Install or reuse | Preview recipient bindings and placement; explicitly apply using existing Widget/workspace revision ownership |
| Share or publish | Preview audience and sanitized portable content; create an immutable release and listing metadata |
| Import or export | Use the validated declarative package described in §7; report missing dependencies and require a recipient preview |
| Follow updates | Record an optional in-product preference, show newer eligible versions on Library access and offer comparison; no automatic upgrade or separate recurring notification scheduler |
| Upgrade or rollback | Compare versions and data/renderer requirements; explicitly apply an exact compatible lock through existing revisions |
| Remove from collection | Delete the personal bookmark only; do not delete the shared release or installed workspace |
| Uninstall | Remove the installation association and the selected installed instances through preview/apply; preserve unrelated Widgets and the normal rollback record |

Search reads existing owner metadata and its authorized index/projection. It does not scan another user's configuration payloads or query source data. Thumbnail generation cannot become an unrestricted renderer execution path.

## 7. Portable export/import contract

Export produces a bounded declarative package containing a format version, asset kind, sanitized existing WidgetSpec / DashboardRecipe payload or references, immutable content digests, exact dependency lock, required source/field/parameter declarations, and permitted attribution. This is a transport envelope over canonical objects, not another executable Widget language. The 256 KiB package ceiling in §10 does not relax the SD's 128 KiB per-Widget runtime configuration ceiling or any tighter canonical schema limit.

The package excludes query result rows, credentials, authentication context, internal service URLs, worker/MCP identifiers, unpublished private strategy content and executable plugin artifacts. The author cannot make an ungoverned source portable by replacing its ID with an arbitrary URL. An export permission is checked separately from view/collect permission, respecting A3 sensitivity rules.

Import treats every package field as untrusted. It validates size, supported format/schema, digests, allowed fields, Registry identity, dependency status and recipient source permissions before creating a private draft. A digest detects corruption; it does not establish trust or prove publisher approval. Imported attribution is shown as unverified unless the existing publication owner can resolve and verify it. No remote script, plugin bundle or external data URL is fetched from package content.

If an exact dependency is unavailable, return a product-safe explanation with the affected Widgets. The user can retain a private draft or explicitly choose a compatible replacement in preview, producing a new revision and lock. Never silently substitute the current latest plugin, change Factor Rule meaning or copy the author's credentials. No install becomes active before the normal explicit apply.

## 8. Deprecation, revocation and deletion

| Change | Effect on discovery and new installs | Effect on existing installations |
|---|---|---|
| Unlist publication | Hide from broad discovery and deny all new installations from that publication, including direct IDs and stale search results; recheck at apply | Existing authorized installations, recipient copies, pins and version history remain; no implicit upgrade |
| Remove a sharing grant | Deny further reads/downloads/installs under that grant | Previously imported sanitized configuration cannot be recalled; recipient data access remains independently checked |
| Deprecate a release | Show replacement and warning; require explicit acknowledgement if policy still permits install | Continue only while dependencies remain supported and authorized; offer upgrade |
| Revoke unsafe release or plugin | Block installation and mark affected versions unavailable | Block affected execution despite pins; preserve layout/configuration for repair and route to a permitted replacement through preview |
| Lose source entitlement | Hide or mark unavailable source capabilities as the owner requires | Future reads are denied by the existing source/BFF owner; clear protected cached result data according to owner policy |
| Delete private working copy | Remove the owner's private asset under existing deletion/retention rules | Do not cascade-delete other users' authorized copies or immutable shared releases; dependency/reference checks apply |
| Uninstall from workspace | No change to the shared release | Remove only the selected recipient installation through the existing revision lifecycle |

Library visibility and runtime safety revocation are distinct. Revocation is checked at install/apply and by the existing runtime's manifest/activation checks; SD defines runtime disposal and failure handling. A stale Library search result cannot override a current revocation check. Revocation never relies on a browser voluntarily discarding an unsafe pin.

Author deletion does not silently destroy immutable shared releases that installations still reference. Keep a minimal tombstone and required referenced configuration under existing retention and deletion policy, or return an explicit dependency-unavailable state if policy requires removal. A pinned reference is not an exemption from mandatory deletion or authorization rules. Publicly or explicitly distributed configuration cannot be guaranteed erased from copies already exported.

## 9. Failure and recovery contract

The following are required error categories to map into existing product enums and the normal BFF envelope; they are not claims that these exact wire codes already exist.

| Category | User-visible recovery |
|---|---|
| Not found / not authorized | Do not reveal whether a private asset exists; let the user return to their collection |
| Source unavailable / permission missing | Identify the required permitted capability without exposing another user's binding; rebind or save a draft |
| Unsupported schema / Registry drift | Keep the saved asset unchanged; show compatibility status and the supported migration path |
| Plugin unavailable / revoked | Preserve configuration, stop affected execution and offer a reviewed compatible release |
| Import invalid / digest mismatch | Reject the package; create no installation or partial active workspace |
| Apply conflict | Refresh the workspace revision and generate a new preview |
| Partial persistence failure | Return a retryable operation identity; reconcile using the existing owner's write path; never report active prematurely |
| Quota reached | Show which owner quota applies; allow removal of unreferenced drafts or choose an existing revision; do not delete pins silently |

Operational logs retain correlation IDs, owner scope, operation type, release/revision IDs, result and bounded error categories. They do not contain raw queries, result datasets, credentials or full imported payloads. Trader-facing status and errors use Agora vocabulary.

## 10. Writer, retention and scale budgets

These are proposed initial acceptance ceilings, not measurements of current hosted usage. The implementation owner must record actual hosted user count and measured encoded sizes, apply any tighter existing owner policy, and register added writers in the existing storage manifest. **Honesty rule (`AGENTS.md` Runtime Budget):** `docs/operations/storage-manifest.json` `bound_proof` MUST cite the real enforced physical ceiling (e.g., recording PR #8571's temporary 512 MiB `LIBRARY_PHYSICAL_CEILING_BYTES` while JSONB `library-v1` is active, then updating to the 64 GiB normalized-table cap once `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` lands). Budget tuning may reduce or raise a ceiling with evidence under the same owner; it does not defer the Library feature.

Admission allows at most 200 total user-initiated Library mutations per user per day, including at most 20 operations that create revision, publication or import payloads. Collection edits, installation changes, sharing changes and update preferences consume the same 200-operation allowance. A retry reuses the admitted operation identity and receipt; it creates no additional audit or idempotency row. Denied or excess requests use the existing bounded diagnostic aggregation rather than an unbounded per-attempt Library writer. Each admitted operation has a maximum 16 KiB aggregate of changed Library metadata, excluding the separately bounded canonical payload, idempotency record, audit record and search projection. Large changes must respect these admission limits through the existing owner's bounded operation design; they cannot bypass the atomic installation contract.

| Writer or projection | Cadence / count and byte ceiling | Retention / cleanup owner |
|---|---|---|
| Collection and installation metadata | User action only, within the aggregate 200-mutation daily allowance; at most 200 collection entries and 200 installation references per user; each record at most 4 KiB excluding canonical payload | Delete on explicit remove/uninstall; retain only required audit/tombstone references under existing owner policy |
| Asset / template revision references and canonical payload | Explicit save/apply/publish only; at most 50 saved assets per user, 20 retained revisions per asset, 256 KiB per portable payload, and 32 MiB total retained Library-associated payload per user | Prune unreferenced drafts after 30 days and on quota pressure; keep active/pinned dependencies; reject a write when required references prevent reclamation |
| Shared publication metadata | At most 10,000 retained tenant release records, 8 KiB listing metadata per release; payload remains in canonical revision storage | Reclaim unreferenced retired releases after 30 days under the owner; preserve referenced release identity/tombstones |
| Search projection | Update on committed metadata changes; at most one encoded 2 KiB row per current private asset, shared release and collection entry; no per-recipient duplication of shared rows. At most eight row changes (16 KiB) per admitted mutation; no new polling scheduler | Delete revoked visibility entries at the source operation; rebuild only from authorized owner records, with the same row/count caps |
| Idempotency / reconciliation records | One record, at most 4 KiB, per admitted logical mutation; at most 200 new records per user per day and 1,400 retained records per user. Retries/progress update the same bounded record; no payload copy | Completed-record TTL is 7 days if existing policy permits. Unresolved records count toward the retained cap, remain visible to the existing owner and block new admission when the cap is reached; no silent expiry of unapplied work |
| Audit and diagnostics | One final Library operation audit record at most 2 KiB per admitted mutation, at most 200 per user per day, excluding any central audit envelope; pending status stays in the bounded reconciliation record. Reuse the existing audit sink and tighter diagnostic rate/retention policy | Proposed 30-day operational retention; mandatory longer audit retention stays under the existing audit owner |

For an illustrative acceptance load of `N = 1,000` active users, at most `R = 20` revision/publish/import writes per user per day and maximum payload `B = 256 KiB`, the pessimistic new payload volume is `N × R × B = 4.88 GiB/day` before deduplication, quota rejection and cleanup. This is a workload bound, not a promise to retain that volume indefinitely. The per-user 32 MiB cap bounds retained personal payload at 31.25 GiB for that population. Shared releases referencing those payloads do not duplicate bytes. Independent shared-only payload is additionally bounded by the 10,000-release cap (2.44 GiB at maximum payload size).

Metadata has a separate daily bound at the same illustrative load: `1,000 × 200 × 16 KiB = 3.05 GiB/day` of changed metadata bytes. Most such operations update existing rows, so this is a write-volume bound, not net retained growth. New idempotency records are bounded at `1,000 × 200 × 4 KiB = 781.25 MiB/day`, with at most 5.34 GiB retained across 1,400 records per user. New Library audit records are bounded at `1,000 × 200 × 2 KiB = 390.625 MiB/day`, or 11.45 GiB over the proposed 30-day operational retention. Search updates write at most another 3.05 GiB/day; retained search rows are capped at `1,000 × (50 private assets + 200 collection entries) + 10,000 shared releases = 260,000` rows, or 507.82 MiB at 2 KiB each. Cleanup/rebuild work may only delete or replace these bounded records; it cannot create duplicate index generations or an unbounded per-record diagnostic history. Actual encoded bytes and database/index overhead remain subject to the aggregate cap below.

The proposed aggregate tenant cap is 64 GiB for Library-associated payload, metadata, search projection and operational records combined, excluding existing backup/audit systems with their own manifests. Admission checks reserve bytes before accepting a write. Actual index, database and replication overhead must be measured; if overhead approaches the aggregate cap, reject or reduce admission rather than relying on the logical payload formula. Existing backup policies and legal retention remain with their current owners.

Cleanup runs through the existing persistence owner's cleanup mechanism, at most once daily plus quota-triggered reclamation; it must not create a second scheduler. Reference checks protect current saved assets and drafts, active installations, retained rollback versions and formal artifact lineage. “Unreferenced” means discarded or superseded content without a retained owner reference; quota pressure cannot silently delete a user's current saved draft. Cleanup never deletes an unsafe plugin's revocation tombstone to regain quota. Library access and chart refresh create no recurring revision writes, export snapshots or per-render audit payloads.

## 11. Acceptance evidence

The [parallel agent plan](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) separates Library contract, persistence and UI work so consumers can use frozen contract fixtures while the backend is implemented. Shared service/store/client/editor wiring has one writer; contract fixtures never become a production fallback. In addition to the journeys below, WP-8 requires concrete SD closure, shared-operation call-path evidence and deletion/compatibility disposition for every superseded path. A private duplicate store/SDK or deferred cleanup promise fails acceptance.

The Library work package must demonstrate the following with actual contract, runtime and permission behavior:

1. Save a private Widget and complete workspace template, collect them, search them and reuse them across the owner's eligible workspaces.
2. An unauthorized user cannot discover private names, counts, thumbnails, revisions or payloads through direct IDs or search.
3. Publish/share a sanitized release, then install it as another authorized user with that user's source bindings. Author credentials/results are absent from package, metadata, logs and target workspace.
4. Import a valid portable package into a private draft; reject executable content, forged identities, unsupported schemas and digests that do not match the payload.
5. Install one Vega-backed definition and one reviewed plugin-backed definition through the same Library and canonical Registry authority. Missing runtime dependencies stay explicit; these demonstrations are required scope.
6. Publish a new version without changing existing pins. Explicit upgrade and rollback produce normal workspace revisions and preserve independent Factor Rule identity.
7. Unlisting a release stops discovery and rejects new installations through direct IDs or stale search results, including when unlisting occurs between preview and apply, without deleting existing authorized installations, pins or recipient copies. Safety revocation prevents the affected plugin from executing even when installed and pinned.
8. Permission loss stops protected data reads; a copied definition cannot grant source access, research execution or broker/order/capital actions.
9. Retry an interrupted install without duplication; reject a concurrent workspace revision conflict; never activate a partial dependency lock.
10. Measure counts, retained bytes, growth and cleanup at the declared hosted load; enforce quotas without pruning referenced versions or leaking private data through search projections.

Record source SHAs, compatible Registry/schema release identities and executable acceptance results under the existing delivery flow. A merged design document is not evidence that these product journeys are implemented, deployed or accepted.

