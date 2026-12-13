# Design Corrections and Delivery Plan — Revision 2.3

- Revision: 2.3
- Date: 2026-12-08
- Status: corrected design and implementation obligations; no product code, canonical task state, deployment or hosted acceptance is changed by this document
- Evidence: Pantheon `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e`; execute-plans `03484ef46bdfeb953468ab39fce39f811b631ee6`
- Contract authorities: [Schema/Registry](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor](./SD_FREEZE_DATA_FACTOR.md), [Library](./SD_FREEZE_LIBRARY_PERSISTENCE.md), [Vega-Lite](./SD_FREEZE_VEGA_LITE.md), [Plugin Runtime](./SD_FREEZE_PLUGIN_RUNTIME.md)
- Execution: [work packages and real task dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md)

## 1. Why the previous completion claim was insufficient

Revision 2.2 added ownership, retirement and parallel-work requirements, but several
requirements were not executable in the project's actual delivery model. It treated
an existing domain owner too narrowly as an existing class/store, described D1 as a
reusable implemented pipeline, and assigned shared-file work to an abstract integrator
without a task/PR dependency. Subsequent freezes also introduced conflicting wire
representations and incorrectly froze positional alignment and invalid numerical zeros.

Those are design and handoff defects. A merged PR, generated type or passing isolated
fixture cannot resolve them implicitly. The corrected freezes replace the conflicting
requirements in place; this document records the rationale, priorities and evidence.
It does not create another competing contract authority or implementation framework.

The original documentation PR [#8556][pr8556] is merged. The reviewed frontend resolver
PR [#1201][fe1201] is also merged and explicitly records that its Data Freeze was not
available and the request/response was inferred. Its source removes the legacy switch,
but its request/cache identity still lacks the Widget's full source/query. This is
evidence that dependency and artifact handoff must be enforced by real tasks and CI,
not evidence that every requested runtime behavior is complete.

The correction is consolidated into the already-open [PR #8587](https://github.com/ajoe734/pantheon/pull/8587),
whose original head `e513f1e60f36bb0b73669130d7e1bfe8c1cb765f` added Vega/Plugin
freezes and five P0 task references. Retain those useful additions and ownership
references while correcting remaining contradictions in place. A second docs PR,
duplicate task fleet or blanket Vega-before-Plugin implementation sequence is not
required. PR task references are evidence of the stated plan, not a live TaskStore
state readback or admission receipt.

The later [problem-register update at `aa5c7f269703ae675ad5ba89278e9f2ddf9410b3`](https://github.com/ajoe734/pantheon/blob/aa5c7f269703ae675ad5ba89278e9f2ddf9410b3/docs/operations/problem-register.md)
preserves the existing frontend [Plugin Runtime PR #1202](https://github.com/ajoe734/execute-plans/pull/1202)
under `AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261207` and names
`AGORA-VIZ-WP7-V23-D1-WIRING-20261208` for the corrected D1 follow-through.
PR #1202's inspected head `ab38c675e422a9f2f695695a45510a21e3252895` adds host,
catalog and `candidate-funnel-bars` component source; it is open, not a shipped
runtime. Reconcile that source with the corrected freeze and reuse the component,
rather than introducing another host or sample. Its source-byte digest, local
catalog, interaction `payload`, absent live status wiring and reported lack of the
freeze are concrete integration gaps. Document 08 distinguishes the repository's
serialized plan from the proposed parallel task graph; this docs change does not
modify the canonical TaskStore.

## 2. Findings with necessary factual qualifications

| Finding | Pinned evidence and precise interpretation | Correction |
|---|---|---|
| Library storage, P0 | The five reported Python files total 9,785 lines. Current persistence has two global JSONB rows, `trading-room-v1` and `library-v1`, rather than one shared row for everything. Library still loads/scans/rewrites its whole global collection. A per-tenant 512 MiB guard does not bound the combined multi-tenant row. | Separate Library persistence behind a normalized Repository, with indexed queries and migration, in the same BFF deployment/database/schema. |
| Library freeze versus implementation, P0 | The Library Freeze already requires normalized tables; the migration is absent at the inspected SHA. The storage manifest instead records a JSONB implementation and postpones normalization until capacity pressure. | The implementation deviation is not an approved scope reduction. Normalization, migration and old-writer removal are required before Library acceptance. |
| D1 assumption, P0 | D1 is a short governing design. Plugin schemas, pins and validators now exist, but they do not establish a proposal-to-build-to-runtime-to-revocation delivery chain. | Implement the missing D1-specific stages using existing PR, CI, build and release mechanisms. Do not describe their existence as established or say all plugin-related code is zero. |
| Factor CPU, P0 before provider activation | The synchronous owner call executes pure Python series work. Point/warmup/time guards exist, and the default Factor adapter has no providers and returns unavailable. There is no verified cost-weighted admission or process execution boundary. | Add bounded execution/admission before wiring a working provider; do not claim a measured current event-loop outage or current exploit from source alone. |
| Factor time/invalid values, P0 | Tail indexing cannot prove timestamp alignment; near-zero denominator and degenerate statistics return zero, and the freeze explicitly required those behaviors. Global cutoff checks do not establish per-feature, per-bar PIT availability. | Version the canonical evaluator's semantics, retain one AST/evaluator owner, join on the governed time axis, carry validity and enforce PIT. |
| Renderer investment, P1 | Registry v2 has 42 entries, one permitting `vega_lite` and none using plugin mode. Permissions are not proof that an engine is running. Existing source still uses Recharts for metric/line/area/bar. | Prioritize source correctness and persistence; converge general charts on ECharts, retain the required specialized Vega adapter, and treat plugins as component hosting over approved engines. Retire Agora Recharts after migration. |
| Scheduling, P1 with correctness impact | Task-owned PRs are the actual transport. `auto_integrator` merges reviewed PRs; it does not write absent wiring code. The previous patch-request handoff did not define a runnable task. | Use actual extension-seam and thin wiring tasks/PRs, explicit `depends_on`, exact producer commits and source-writer order. |

The count of Widgets lacking data is a source-inventory assertion, not a hosted
measurement. Adapter registration, a schema entry and `ok` with an empty result are
not interchangeable evidence of an operational authorized data path. The data owner
must publish a current per-entry coverage matrix and exercise the real data owners.

## 3. Domain ownership is independent of class and storage layout

One domain authority means one definition of an operation's business rules and one
current write authority. It does not require one Python class, one JSONB document,
one module directory or one database access object.

The target Library design preserves the existing API and `LibraryService` operation
ownership, but replaces its whole-`TradingRoomService`/`.store` dependency with narrow
ports. The corrected [Library freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md) specifies:

1. `PostgresLibraryRepository` implements normalized `agora.library_*` records,
   tenant-scoped keys/access predicates, bounded pagination and actual SQL indexes.
   JSONB is permitted for a bounded individual payload, not a global collection.
2. `WorkspaceRevisionPort` invokes the existing Workspace mutation semantics and
   CAS/version operation. It is not another Workspace service or writer.
3. Both participate in one transaction/unit of work on the same database connection
   for installation/upgrade/uninstall effects that span Library and Workspace.
   A repository must not open an independent nested commit. Fix lock order, receipt
   replay and failure behavior in that same operation.
4. Library-only search, collect and publish do not acquire the legacy global Workspace
   state lock. Workspace storage may remain on its existing adapter until its own
   scoped evolution requires otherwise; it must expose the transaction-aware port.
5. Deliver versioned SQL, migration identity/readback, bounded backfill, row counts,
   content digests, ACL and concurrency checks, cutover and removal of the replaced
   Library JSONB persistence branch. No indefinite dual writer is allowed.
6. Shared idempotency migration covers `_lib_receipts` from `library-v1` and
   `_idempotency_receipts` from `trading-room-v1`. Gate all affected receipt writers
   for final reconciliation, take locks in Workspace-then-Library order and switch
   one receipt authority atomically. Preserve committed replay across that cutover.
   Bounded immutable descriptors/payloads must reconstruct the original response;
   a 4 KiB receipt cannot pretend to inline a 256 KiB export or read mutable latest
   content as the original result. Pure import creates a private Library draft;
   it does not apply an active Workspace change.

The storage manifest must describe the chosen implementation and its measured limits;
it cannot downgrade a required normalized schema into a later capacity optimization.
Do not delete a working Workspace adapter or memory test implementation merely because
Library has a separate Repository. Independence of modules does not duplicate business
authority when the ports, transaction and single-writer cutover are explicit.

## 4. D1 is a design to implement, not an existing release service

The original [D1 design][d1] remains the governing intent. Reuse actual repository review,
CI, frontend build/artifact publication and release controls, then implement these
missing product-specific obligations as explicit WP-7 contributions:

| Stage | Required executable artifact | Dependency |
|---|---|---|
| Proposal and review evidence | A plugin proposal represented in the selected existing repository proposal/PR record, immutable identity/version, data/action capabilities and recorded review result; no assumed new generic proposal store | Canonical plugin contract and existing task/review policy |
| Build and allowlist | Reproducible module build, generated module-key/artifact-digest/host-API manifest, Registry pin comparison and CI rejection of unauthorized or mutated releases | Reviewed module and contract artifacts |
| Runtime host | Existing Workspace dispatch owns mount/update/resize/dispose, data/events, version errors and cleanup; no private query or independent chart engine | Data/event contracts and actual reviewed artifact |
| Activation and revocation | Existing release/Registry control blocks new loading and handles already mounted versions, stale clients, rollback and revoked pins with declared freshness/failure behavior | Host and published manifest/control path |
| End-to-end acceptance | Trace one reviewed plugin through build, pinned activation, private data authorization, upgrade, revocation and disposal | All preceding stages on exact compatible releases |

No new revocation microservice, plugin distributor or scheduler is authorized.
Schema validation is reusable work already present; it does not replace the stages
above. An installed plugin remains unavailable until those real dependencies exist.

## 5. Correct and bounded Factor execution

The [Data/Factor freeze](./SD_FREEZE_DATA_FACTOR.md) owns the exact query and numerical
contract. The correction retains `factor_rule_v1` as the AST and introduces an explicit
target `evaluator_semantics_version: "factor_rule_eval.v2"` for corrected chart-series
meaning. This is not evidence that legacy records already contain a semantics pin.

### 5.1 Time and point-in-time visibility

Resolve each feature onto the governed instrument/calendar/bar timestamp axis before
evaluation. Missing intermediate bars remain missing at their own timestamps; duplicate,
ambiguous, incompatible or unsorted inputs require the specified validation behavior.
Array length and tail indexing cannot substitute for timestamp identity.

For historical PIT, each output bar's decision time determines whether a feature's
event time plus availability/lag permits use. The end-of-request cutoff alone cannot
establish that past bars used only data visible then. An as-of-cutoff snapshot is a
different named mode. Without the required provider metadata, return unavailable rather
than asserting PIT. Null input validity must survive the canonical evaluator; a bare
`float(None)` failure is not the target error contract.

### 5.2 Invalid values and historical compatibility

Preserve mathematically valid zero. Undefined division/percentage change, degenerate
variance/correlation, unavailable input, non-finite results and insufficient history
produce null with the specified validity reason. Fix the canonical owner and its
versioned fixtures; do not convert all returned zero values in the BFF or renderer.

Keep the old result/evaluator identity for historical strategy, research and paper
artifacts. A new execution must choose its semantics explicitly; changing the numeric
meaning behind the same AST digest without an execution-version change is prohibited.
The intended correction does not silently rerun or mutate historical trading results.

### 5.3 Execution cost and cancellation

For 5,000 complete outputs at a 504-point window, a single full pass over every window
visits 2,520,000 elements. Several operators make multiple passes; AST width, repeated
subtrees and nested operators add work. Depth 12 is not a universal multiplier. This
is a complexity example, not a measured elapsed time or proof of current exhaustion.

BFF HTTP routing remains orchestration. Before activating providers, deliver a bounded
process execution component under the existing calculation owner and deployment unit,
with declared CPU capacity, weighted AST/point/window admission, tenant/user limits,
finite queue, deadline and cancellation. A timed-out response must not leave unlimited
orphaned Python computations running; define bounded termination/recycling. A management
read thread pool is not CPU isolation and must not be repurposed as this capacity.

An optional bounded cache uses authenticated scope/entitlement generation, full source
and query, cutoff, rule/dataset revisions and evaluator semantics. It is an optimization,
not the admission bound. The release evidence must include cold mixed-tenant requests,
worst admitted ASTs, CPU saturation and unrelated BFF latency under the declared load.

## 6. Renderer convergence and investment order

P0 delivery is usable authorized data identity, correct bounded calculations and sound
Library storage. Vega and plugin module work can still proceed in parallel against
specified contracts; activating them with fabricated or misidentified data is forbidden.
Both remain required product scope. Sequencing is not cancellation of those capabilities.

| Surface | Target policy |
|---|---|
| Existing builtin tables/metrics and general chart primitives | Reuse the existing host and ECharts where appropriate; preserve accessibility and current valid behavior |
| Declarative layer/facet/concat use cases | Required Vega-Lite adapter, lazy loaded for entries that need it, sharing host data/events/theme rules |
| Custom controls/components | Required reviewed plugin host; plugins reuse approved chart adapters rather than bringing an independent chart/query framework |
| Recharts in Agora | Stop new renderer assignments, migrate the used metric/line/area/bar subset with visual/interaction/accessibility parity, then remove its Agora dispatcher/import path |
| Recharts package across execute-plans | Check all consumers before deleting the dependency; UI and Management still import it at this snapshot. Their existing owners must migrate them before the global dependency is actually unused. No blind lockfile removal |

The Registry v2 allowlist and the kind-only frontend dispatcher must agree at runtime.
Testing only schema acceptance is insufficient when `chartRendererForKind` still selects
Recharts while v2 entries omit that adapter. Bind dispatch to the validated pinned
Widget/Registry contract and reject unsupported adapters explicitly.

The existing [bundle budget script][bundle-budget] measures the management initial
entry gzip at 800 × 1024 bytes and an Evidence chunk at 150 × 1024 bytes. Those are not
a measured total of every Agora/Vega/plugin chunk. Extend the existing build evidence
with initial loaded dependency closure, Agora route cost and incremental lazy renderer
chunks; do not assert a budget failure without a build measurement or hide eager imports
by counting only an entry facade. Keep one existing budget/report owner.

Compatibility is bounded and versioned. Preserve supported recipes during migration,
record which consumers require the old renderer, and give the retirement task an exact
cutover/release condition. The requirement to preserve old readers is not permission to
maintain four independently evolving chart stacks forever.

## 7. Single resolutions for the conflicting contracts

| Disputed item | Authoritative resolution | Migration and removal |
|---|---|---|
| `registry_checksum` | `sha256:` plus 64 lowercase hex, hashing the exact released Registry bytes; Schema Freeze owns this definition | Fix Library examples and dependent package digests. Other raw digest fields keep their own algorithms. Legacy raw pins require a bounded reader, original digest validation and explicit new revision; do not mutate immutable releases |
| Alias A | Canonical B is `/bff/agora/strategies/{strategy_id}/trading-room/workspace`; sole BE Workspace lifecycle target task is `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`, the PR-listed correction chain for this WP-8 responsibility | Reconcile its actual task artifacts/dependencies; FE migration is a producer, not a co-owner. Remove A decorator and obsolete tests/snapshots, prove A unavailable/B works. No parallel WP-3/WP-8 owner or arbitrary universal seven-day wait |
| Bundle paths | `v3_1` and Library `v16` are different schema groups, not mutually exclusive owners. Publish one complete manifest, candidate `bundle_index.v1_15.json` extending 1.14, through the contract owner | Preserve existing schema locations, add missing members, update FE default/generation snapshot/CI together, then remove the temporary hardcoded extra-schema list. If the candidate version is already occupied, the one owner reassigns it across every consumer |
| `payload` / `params` / `args` | Existing canonical ChartSpec 1.0 uses `params`; target new writes use ChartSpec 2.1 and WidgetSpec 2.2 with `params`. Existing 2.0 `args` schemas stay immutable | Version-specific readers normalize supported legacy representations into one runtime model; no same-version three-way union or third hand-written type. Preserve exact Registry v2 bytes when no definition change is required |
| Query identity | Existing `/bff/agora/trading-data/query` gains the specified `request_version: "2.0"` variant with `data_source_id` and typed `query`; widget type cross-checks capability, not source identity | BE validates source/query/entitlement. V1 reader maps only unambiguous known inputs to the same operation. FE request/cache/generated contracts change together; ambiguity or unknown fields are rejected, never silently discarded |

The old duplicate hand-written ChartSpec V1 declaration and `getWidgetData` switch have
already been removed from the inspected frontend source. Preserve that progress and
correct the remaining identity/version problems. Do not create tasks that merely
repeat a deletion already completed in source, and do not equate that source progress
with full workflow or hosted acceptance.

## 8. Real task/PR dependency execution

Use [document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) for the actual decomposition.
Every code contribution has an existing or governed task identity, owning repository,
artifact scope, owner/reviewer, input contract/producer commits and a PR. Planning labels
are not TaskIDs and this documentation revision does not dispatch workers.

First merge the required narrow extension interfaces at the current entry points.
Independent Repository, Factor, renderer, plugin and UI modules then progress in their
own disjoint files. Each runtime slice has a task-owned thin wiring PR whose `depends_on`
includes its actual producers. Two wiring PRs touching a shared file are ordered by
dependencies and rebased on the predecessor, rather than assigned to an absent helper.

The [dispatch contract][dispatch] defines string `depends_on` entries as terminal
dependencies and explicit `dependency_tracks` for functional/hosted completion. Respect
those meanings: a merge is not inferred to be hosted success, and module development
need not wait for unrelated hosted checks. Use the existing governed dependency commands;
do not edit canonical TaskStore JSON or invent a patch inbox or another scheduler.

`auto_integrator` merges exact reviewed PRs according to [GIT_WORKFLOW][workflow]. It
does not author missing runtime wiring. The thin wiring task owns real calls, caller
migration, deletion and regression evidence. “Another integrator will connect it” is
not an accepted residual disposition. If a required freeze cannot be read or has a
conflicting digest, the affected contract dependency is unresolved; inferring a wire
shape and merging anyway is not permitted.

## 9. Acceptance evidence and retirement

### 9.1 Additional P0 findings preserved from the existing PR

The original PR's broader P0 inventory remains relevant. These source findings
must not disappear while the architecture corrections are consolidated:

| Finding at the pinned snapshots | Concrete correction / evidence |
|---|---|
| FE `acceptTradingRoomWorkspaceProposalWithMeta` sends an idempotency header but has no `ifMatch` option/header; BE replacement now requires it | Forward preview/base ETag through the current caller. Test create versus replacement, 428/412 and successful CAS; do not remove the BE protection to make the old client work. |
| `SignalDecisionQueueWidgetAdapter` fallback calls `list_decision_events` without the supported `scope`; the store filters only when `scope` is supplied | Explicit authenticated provider injection and per-owner tenant/user predicates; cross-tenant same-strategy tests. This source gap is not a claim that a hosted data exposure was observed. |
| Agora router constructs trading-data with default service; several adapters use fallback imports/catch-to-empty behavior and Factor providers are unset | Inject actual scoped owners; unavailable on wiring/provider failure; no fabricated successful empty data. |
| `create_workspace_proposal` does not forward the selected lens/template through its generator call and retains `_WINNER_BRANCH_VIEW_IDS` enforcement | Wire the existing factory seam in its actual service caller; remove the superseded fixed-only postcheck after supported template tests. |
| Eight `service.py` call sites still call the old `check_idempotency`; Library entitlement injection defaults to absent | Inventory and migrate the affected mutations/receipts without breaking unrelated operations; bind real source authorization and explicit revoke-role policy. Exact operation/receipt contracts remain in Library Freeze. |
| `widget_registry.py` retains module-global v1 metadata alongside the newer versioned loader | Migrate current writers/validators to exact versioned release lookup, preserving bounded v1 readers; no second Registry and no mutation of published v2 to add Factor/plugin entries. |

Sources: [FE accept client](https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/lib/bff-v1/agora/tradingRoom.ts),
[data adapters](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/adapters.py),
[store](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/store.py),
[Agora router](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/router.py),
[Workspace service](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/service.py),
[Library wiring](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/router.py)
and [Registry loader](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/widget_registry.py).

The actual CSP template/readback and localized UI requirements are preserved in
the Vega/Plugin freezes. Source CSP changes and hosted header/behavior verification
belong to the deployment owner's PR-listed P0 chain; no full-pipeline activation
can be inferred from a CSP string or from a passing synthetic renderer fixture.

### 9.2 Required evidence per delivery slice

| Area | Required evidence before its feature can be accepted |
|---|---|
| Library | Normalized tables/migration readback; real SQL ACL/pagination/index plan; no Library-wide row lock/rewrite; concurrent tenants; CAS/retry/rollback; bounded quotas and deleted legacy Library writer |
| Factor | Missing-middle-bar/duplicate/calendar cases; per-bar lag and availability cases; valid zero versus undefined/null; versioned historical parity; bounded cold-request CPU/queue/cancellation evidence |
| Query | Two same-type Widgets with different sources/queries cannot share a request/cache result; BE rejects forged source/query scope; FE and BE consume the same generated contract |
| D1 | Real proposal/review/build/allowlist/host/activation/revocation trace, artifact hashes, existing CI checks and cleanup; schema fixtures alone are insufficient |
| Renderer | Real authorized data for representative views; Registry/runtime routing agreement; actual bundle/load evidence; Recharts caller migration/retirement and supported-recipe parity |
| Integration | Real task/PR dependency and producer-commit evidence; missing contracts do not get guessed; shared-file order and each slice's removal diff are recorded |

Partial source improvements remain useful evidence. Only the corresponding integration
and hosted probe can establish the remaining result. This correction updates documents;
it does not claim to have normalized a database, repaired calculations, removed a live
renderer or completed the product by publishing a new design revision.

[pr8556]: https://github.com/ajoe734/pantheon/pull/8556
[fe1201]: https://github.com/ajoe734/execute-plans/pull/1201
[d1]: ../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md
[bundle-budget]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/scripts/bundle-budget-check.mjs
[dispatch]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/.orchestrator/dispatch_policy_contract.md
[workflow]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/docs/conventions/GIT_WORKFLOW.md
