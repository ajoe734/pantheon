# SA — Agora Dynamic Visualization & Pantheon Capability Architecture

- Revision: 2.3 — independent Library persistence, bounded calculations and actual release/task mechanisms
- Date: 2026-12-08
- Status: corrected target design; required feature scope remains binding, with the v2.3 corrections in document 09; runtime acceptance remains separate
- Original audit baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`; current correction pins are recorded in §2

## 1. Executive decision

The source review shows that the platform already has the principal architecture required for individualized trader workspaces and governed analytics. The problem is incomplete convergence between existing contracts and runtime implementations, not the absence of another framework.

> **Agora owns the trader-facing product and presentation. Pantheon owns governed data, calculation, research and artifacts. OpenClaw owns agent runtime mechanics. New work extends the existing domain authority; it does not create a second authority.**

Binding non-goals:
1. No second Widget Catalog, Widget data-binding domain model or Workspace platform.
2. No second Indicator DSL or calculation engine.
3. No generic Workspace Compiler service or new Persona runtime.
4. No OpenClaw/MCP/autonomous-agent hop for ordinary Widget data refresh.

The required program connects WidgetSpec source/query to the Agora renderer, generalizes the existing Workspace Proposal Generator, exposes chart-ready Factor Rule series, and delivers Vega-Lite, Widget Plugin Runtime and the Widget / Workspace Template Library. These capabilities extend existing owners. Their implementation can be sequenced, but none of the three product capabilities is optional or conditioned on an ECharts limitation.

The [scope decision and Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md) records this correction. Commercial marketplace payments, commissions, settlement and paid billing/subscriptions remain deferred. Non-commercial publishing, sharing, discovery, installation and reuse are included.

One authoritative implementation/current writer per business operation is mandatory. Different UI callers and transports converge on that operation; different product capabilities may still need distinct routes. Each work package includes caller migration and removal of the obsolete code it supersedes, with bounded compatibility evidence. [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract), the [source/retirement map](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) and [parallel agent plan](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) turn these requirements into owned deliverables.

**Domain authority is not a Python class or a global JSONB row.** Library persistence must be a separate normalized Postgres Repository under the same BFF/database/`agora` schema, using a narrow Workspace Revision port and shared transaction for cross-domain changes. Factor work needs a bounded execution component under its existing owner, not synchronous unbudgeted CPU in the HTTP path. D1 is a governing design whose executable stages still need implementation. [Document 09](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md) records these corrections and the source evidence.

## 2. Evidence baseline and limits

The original review was pinned to Pantheon merge commit `29f8b9161e163bf97c978645ef150d42a787be9e` (PR #8528) and execute-plans merge commit `3a082b207e9fdb615501d25099a1f3c6036f8f85` (PR #1196). These are historical source snapshots, not claims about the latest live deployment.

Key source paths:
- Agora Registry: `execute-plans/src/agora/widgets/registry.ts`
- Agora renderer: `execute-plans/src/agora/widgets/ChartSpecRenderer.tsx`
- Workspace composition/data path: `execute-plans/src/agora/trading-room/WorkspaceGridEditor.tsx`
- WidgetSpec schema: `services/control-plane/specs/agora/v2/widget_spec_v2.schema.json`
- Factor Rule: `services/registry/factor_rule.py`
- Strategy conversion: `services/research/strategy_spec/conversion.py`
- Trader-facing Servant tools: `services/control-plane/bff/agora/servant/data_tools.py`
- Persona policy: `services/control-plane/persona/persona_policy_resolver.py`
- Persona/OpenClaw sync: `integrations/openclaw/persona_agent_sync.py`
- Persona OODA runtime: `integrations/openclaw/persona_ooda_runtime.py`
- Workspace proposal generator: `integrations/openclaw/skills/agora/trading_room_workspace/skill.py`
- Internal tool broker: `services/openclaw-gateway-adapter/persona_tool_broker.py`

Source presence does not prove hosted activation, current worker image, traffic or production acceptance. Mark those states unknown until independently read back.

Revision 2.2's entrypoint/persistence review used Pantheon `975f608ca37c5a72c99acb49f2562cae2f25327d` and the same frontend baseline. Its type/data-switch and atomic-write findings describe that historical state; current document 07 records later source progress and the remaining defects.

Revision 2.3 adds the 2026-12-08 snapshots Pantheon `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e` and execute-plans `03484ef46bdfeb953468ab39fce39f811b631ee6`. Documents 07/09 distinguish completed source consolidation and atomic Workspace improvements from remaining Library, query, Factor and plugin delivery gaps. Historical observations above are not statements of current implementation state.

## 3. System responsibilities

### 3.1 Agora — product and presentation authority

Agora owns:
- Trader-facing workspace, pages, views, layout, dashboard composition and interaction.
- Widget identity as a product/presentation component, Widget instances and presentation configuration.
- Frontend Registry projection, ChartSpec rendering and renderer selection, including the required Vega-Lite adapter.
- Widget Plugin Runtime for reviewed, versioned modules; implement D1-specific proposal/build/allowlist/activation/revocation stages using existing repository CI and release mechanisms.
- Widget / Workspace Template Library: personal/private collection, search, sharing/publication, installation/reuse, export/import, exact version pins and explicit upgrades.
- Workspace Proposal / Revision / Preview / Apply / Version / Rollback UX.
- Trader-facing Servant product vocabulary and user-facing capability explanations.
- Visual composition, chart interactions, accessibility and frontend performance.

The Widget renderer is an Agora frontend concern. A schema or BFF implementation residing in the Pantheon repository does not transfer product ownership of the renderer to Pantheon.

### 3.2 Pantheon — governed capability and research authority

Pantheon owns:
- Market/source data acquisition, source semantics, entitlements and freshness.
- Canonical Factor Rule AST and calculation semantics.
- Governed analytics and research execution.
- Existing Research Workers and OSS adapters.
- Research runs, StrategyArtifact / ResearchArtifact lineage and formal StrategySpec conversion.
- Autonomous Pantheon Persona identity, policy and capability authority.
- Internal owner routing, task execution and technical provenance.

Pantheon decides whether a data/calculation/research capability is available, how it is computed, and what evidence is retained. It does not own the trader's visual layout.

### 3.3 OpenClaw — agent runtime authority

OpenClaw owns agent loop/harness, runtime selection, sessions, prompt assembly, tool wiring/effective tool catalog, channels and agent-level delegation.

Pantheon integrates Persona definitions and policies with OpenClaw through existing sync/runtime integration. Pantheon remains the domain authority for Persona identity, grants and business policy; OpenClaw remains the runtime authority for sessions and agent execution.

OpenClaw is not the Widget renderer, trader workspace database, canonical market-data store, Factor Rule engine or Research Artifact authority.

### 3.4 Two distinct Persona surfaces

Do not conflate:
1. **Agora Trader-facing Servant:** product-facing assistant with Agora vocabulary and existing Servant data tools. It must not expose Pantheon branding, internal service names, worker IDs, MCP names or internal routing. This is the Magic Ring boundary.
2. **Pantheon autonomous Persona:** internal governed agent identity integrated with OpenClaw, using assigned capabilities under existing Persona policy/tool contracts.

They may cooperate through existing product-facing operations, but are not aliases and must not be collapsed into a new Persona framework.

## 4. Domain model and single authorities

| Domain object | Authority | Permitted projections |
|---|---|---|
| Workspace / View / layout | Agora | Proposal/read projection |
| Widget definition / Registry release | Existing A3 Registry authority; Agora owns product semantics | Generated/pinned backend and OpenClaw projections |
| Widget instance / presentation config | Agora Workspace / WidgetSpec lifecycle | Validated schema snapshot |
| ChartSpec | Existing A3 canonical grammar and versioned extensions | ECharts/Recharts/Vega compiled renderer forms |
| Plugin definition and release | Existing A3 definition identity and D1 review/release owner | Pinned shipped module used by Agora Workspace runtime |
| Library collection/listing/publication/install reference | Existing Agora Library application authority; independent normalized Postgres Repository in the same BFF/database/schema | Indexed authorized queries; references to canonical definitions/revisions; shared UoW with Workspace Revision port for cross-domain writes |
| Data source and field semantics | Pantheon source/data owner | Widget references to approved source IDs |
| Factor Rule AST/calculation meaning | Pantheon Factor Rule registry/evaluator | UI editor representation compiled to canonical AST |
| Chart-ready calculated series | Existing Pantheon calculation owner via existing product-facing BFF contract | Agora renders typed result |
| Research run/artifact lineage | Pantheon Research / Artifact authority | Agora product-safe presentation |
| StrategySpec / strategy approval | Existing Pantheon governance | Agora read-only presentation |
| Trader interaction/presentation | Agora | Product-safe status/error |
| Autonomous Persona identity/policy | Pantheon | OpenClaw runtime materialization |
| Agent session/loop/tool wiring | OpenClaw | Pantheon desired-state/correlation metadata |

No second registry is introduced for an object already owned above.

## 5. KEEP / EXTEND / CONSOLIDATE / REMOVE / DEFER decisions

| Component | Decision | Direction |
|---|---|---|
| Dynamic UI Proposal / Revision / Preview / Apply / Version / Rollback | **KEEP** | Reuse existing product lifecycle |
| A3 Registry / WidgetSpec / ChartSpec / DashboardRecipe | **KEEP + EXTEND** | Canonical presentation contracts |
| Frontend Registry snapshot | **KEEP + CONSOLIDATE** | Runtime projection; pin/generate from one release/checksum |
| ECharts / ChartSpecRenderer | **KEEP + EXTEND** | Converged general chart path and existing dispatcher |
| Recharts | **MIGRATE + RETIRE Agora path** | Freeze new assignments; migrate the used subset with parity and bounded readers; global package deletion also requires remaining UI/Management consumer migration |
| Former WorkspaceGridEditor getWidgetData switch | **REMOVED IN PINNED SOURCE** | Preserve deletion; complete current resolver source/query V2 identity and data-provider wiring |
| Former two frontend ChartSpecV1 declarations | **CONSOLIDATED IN PINNED SOURCE** | Preserve generated re-exports; correct newer interaction drift through WidgetSpec 2.2 / ChartSpec 2.1 and versioned readers |
| New WidgetDataBinding domain/registry | **REMOVE** | Reuse WidgetSpec data_source_id + query |
| New generic Workspace Compiler service | **REMOVE** | Extend existing proposal generator/view_factory |
| New Indicator DSL/evaluator | **REMOVE** | Compile UI authoring to factor_rule_v1 |
| Chart-ready Factor Rule time-series read | **NEW, narrow contract only** | Extend existing calculation owner/API, not a new service |
| StrategyArtifact / StrategySpec conversion | **KEEP** | Existing formal research lineage |
| Agora Servant tools | **KEEP + EXTEND** | Existing product vocabulary and BFF facade |
| Pantheon Persona + OpenClaw sync/OODA | **KEEP** | Existing autonomous runtime integration |
| New Persona runtime | **REMOVE** | Existing OpenClaw integration owns runtime |
| New generic Capability Manager | **REMOVE** | Existing policy, broker, owner adapters and workers retain their authorities |
| Vega-Lite renderer | **INTEGRATE — required** | Versioned adapter in existing renderer; ECharts remains the general path, with bounded Recharts migration/retirement |
| Widget Plugin Runtime | **IMPLEMENT — required** | Reviewed/pinned modules in existing Workspace; D1 specifies the required lifecycle but does not prove an executable pipeline exists |
| Widget / Workspace Template Library | **IMPLEMENT — required** | Personal/private collection, search, share/publish, install/reuse, import/export, version pin/update/rollback |
| Commercial marketplace | **DEFER** | Payments, commissions, settlement and paid billing/subscriptions only |
| Research Workers / OSS adapters | **KEEP + EXTEND** | Extend existing owners only for concrete method gaps |

`REMOVE` rows for proposed new frameworks reject architecture concepts; they are not claims that source code exists or has already been removed. Concrete path/symbol/caller dispositions and deletion evidence are required by document 07 and Roadmap §4.

## 6. Runtime topology and call paths

### 6.1 Ordinary Widget data refresh

The Agora Workspace resolves the WidgetSpec's approved source/query through an in-application WidgetDataResolver and the existing product BFF client. The BFF calls the existing Pantheon source or calculation owner and returns typed results. Agora dispatches those results to the selected ChartSpec renderer or reviewed plugin host.

WidgetDataResolver names an application responsibility: reuse an existing resolver/client hook before adding a missing module. It does not authorize a service, binding registry or redundant wrapper. The same source entitlement, request identity, cancellation and freshness semantics apply to builtin, ECharts/Recharts, Vega and plugin views. OpenClaw, MCP, Persona OODA and Research Workers are not ordinary chart-refresh dependencies.

### 6.2 Workspace design/change

A trader request enters the existing Agora Servant/product operation and Workspace Proposal Generator. Its `view_factory` composes strategy-lens templates, validates them against the canonical Registry, then returns a proposal for preview/edit/apply. Applying uses existing Workspace Revision / Version / Rollback. Library installation uses that proposal flow. Import alone validates and saves a recipient-owned private Library draft; only a later explicit install/apply enters Workspace mutation.

The Library application does not manipulate the entire Workspace store or call arbitrary private helpers. A narrow Revision port retains Workspace business validation/CAS/version creation. Its transaction-aware implementation and the normalized Library Repository share one UoW for install/upgrade effects. This separates storage responsibilities without duplicating apply semantics.

### 6.3 Indicator calculation and rendering

Agora's indicator editor compiles supported expressions to `factor_rule_v1`. The existing owner normalizes timestamp identity and per-bar data availability, applies the explicitly versioned evaluator semantics and returns null/validity for undefined results while preserving real zero. A bounded process executor, cost admission and finite queue isolate CPU work from HTTP orchestration; provider activation requires that implementation and its load evidence. Historical strategy/research identities keep their original semantics. Formal research remains on StrategySpec / Research Worker / StrategyArtifact; chart refresh creates no Research Run.

### 6.4 Autonomous Persona work

Pantheon Persona Registry/policy is materialized by existing Persona-to-OpenClaw synchronization. OpenClaw runs agent sessions/tools using the existing broker, owner adapters and workers. This path supports reasoning, proposals and delegated research. Any result entering Agora uses the product facade and vocabulary.

### 6.5 Library and plugin release

| Operation | Existing owner / integration | Required result |
|---|---|---|
| Save Widget or workspace template | Agora WidgetSpec / DashboardRecipe revision lifecycle | Private versioned configuration; no publication implied |
| Publish/share | Existing Agora product access/lifecycle owner | Immutable publication referencing compatible Registry and configuration versions |
| Search/install/import | Agora Library and existing proposal/apply flow | Authorized preview, recipient source rebinding and exact installation pins |
| Publish a new executable plugin | D1 governing design + A3 identity; missing product-specific stages implemented through actual repository CI/build/release | Reviewed module and generated artifact allowlist included in a known frontend release, with exact version/digest |
| Render a plugin | Existing Agora Workspace runtime | Host-provided typed data/events, lifecycle cleanup, bounded resources and explicit failure/disabled state |
| Revoke publication or plugin | Existing publication/release owner | Access or executable eligibility withdrawn; affected installations enter a clear state without silently switching versions |

Library visibility grants access to definitions/configuration only. It never grants the author's data entitlement, tenant context, credentials or permission to execute arbitrary code. A private plugin remains subject to D1 review before its executable module is available in the host.

## 7. Cross-repository contract governance

A3 already requires backend validator, Agora frontend renderer and OpenClaw workspace proposal skill to use the same Registry version and schema checksum.

Preserve that model:
- One canonical Registry release/version/checksum.
- Frontend Registry is a generated or pinned runtime projection.
- Backend validators consume the same release.
- OpenClaw proposal generation consumes the same release.
- WidgetSpec / ChartSpec / DashboardRecipe schema versions are explicit.
- The required Vega and plugin fields enter explicit versioned schema releases, generated types and validators; closed current schemas cannot accept undeclared fields. Do not hide new payloads in open-ended options.
- Release new readers before enabling new writers. Existing recipes retain their old version pins; migrations, explicit unavailable states and rollback are part of the SD contract.
- Do not independently hand-maintain three copies of the same Widget definition.

This is a release discipline in existing repositories, not a new Registry service.

## 8. Individualization model

A trader's customization is composition of existing product objects:
- Workspace and View.
- Widget instance from existing Registry.
- Existing WidgetSpec source/query and presentation config.
- Existing ChartSpec.
- Existing Workspace Proposal/Revision.
- Optional canonical Factor Rule reference.
- Optional read-only Research Artifact reference.

A personal Widget does not imply a new global Widget type. Configuration of an existing component is saved privately and can be collected, searched, reused or shared through a versioned publication. A new executable component receives an A3 definition and D1 review/release. Workspace templates reference exact compatible component/configuration versions. Library records do not duplicate canonical Widget definitions or calculation semantics.

Recipients install into their own authorized workspace context. Preview identifies missing capabilities, unsupported schema/renderer versions, incompatible pins and unavailable data sources before apply. Author updates are discoverable, but installations remain pinned until the recipient explicitly accepts an upgrade. The [Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md) defines publication, export/import, withdrawal/revocation and retention.

## 9. Extension policy

Before adding a module, service, registry, schema family or OSS dependency, answer:
1. Which existing owner already owns this domain?
2. What exact behavior is missing?
3. Can the existing contract/module be extended compatibly?
4. Does the proposal create a second source of truth?
5. Does it add a deployment unit, network hop, state store or operational owner?
6. Could it instead be a module, adapter, generated projection or template?

Preference order:
1. configuration/composition of existing capabilities;
2. extension of existing module/schema;
3. narrow adapter at existing boundary;
4. the approved Vega-Lite library integration and any further dependency supported by a concrete requirement;
5. any proposed new service belongs to a separate future architecture/scope decision supported by independent scaling, lifecycle, ownership or fault-isolation evidence. This is not permission to add a deployment unit in the current scope.

Before a feature closes, the owner also records which existing paths it replaces and proves migration plus deletion. A thin adapter may translate an interface to the same operation; it cannot independently authorize, evaluate or persist the same business meaning. A failed canonical path never silently invokes a retired one.

## 10. Explicit non-goals

No second Widget definition Catalog/data-binding registry; no second Indicator DSL/formula/research engine; no generic Workspace Compiler or Capability Manager; no new Persona runtime; no OpenClaw/MCP hop for ordinary chart refresh; no duplicate workspace/recipe authority; no replacement of Dynamic UI, A3, D1, Factor Rule, StrategyArtifact or Research Workers; no arbitrary remote executable plugin upload; no change to trading/order/capital authority.

Vega-Lite, Plugin Runtime and the Library are in scope. Commercial payments, commissions, settlement and paid billing/subscriptions are outside this revision. Bounded Library lifecycle metadata and versioned schema extensions are explicitly permitted within existing owners.

## 11. Prior design authorities

This SA consolidates and extends:
- Dynamic UI (2026-06-28): Workspace Proposal / Revision / Preview / Apply / Version / Rollback.
- A3 Widget Registry and ChartSpec Grammar (2026-06-20).
- D1 Custom Widget Plugin Pipeline (2026-06-20).
- Persona Tool Autonomy (2026-12-01).
- OpenClaw upstream agent runtime/session/tool wiring architecture.

Revision 2.1 takes precedence over earlier scope restrictions in this visualization program. Existing A3/D1/Dynamic UI/Persona authorities remain canonical; required successor schema/runtime versions follow their existing release process.

## 12. Architecture acceptance

Architecture acceptance requires one authority per domain object and the call paths above, plus end-to-end proof of all three required capabilities: a saved Vega view renders and interacts through ChartSpec; a reviewed/pinned plugin mounts, receives data, updates, disposes and handles disable/revoke; and a private Widget/template can be collected, published/shared, discovered, installed/imported with recipient rebinding, explicitly upgraded and rolled back.

All Registry consumers pin the same compatible release/checksum. Old recipes remain readable or enter a documented compatibility state. The roadmap includes resource budgets, permissions, error states and exact version evidence. Documentation, merged source, deployment and hosted acceptance are separate states; this SA alone proves none of the runtime outcomes.

Architecture acceptance also requires SD §14's concrete boundary closure and the retirement ledger. Document 08 uses actual task-owned module and thin wiring PRs, with `depends_on` and source-writer order for shared files. Each wiring task owns migration/removal; the automatic PR integrator does not write missing product code. P0 source/query identity, correct bounded Factor semantics and normalized Library storage precede dependent activation. Vega and the reviewed plugin host remain required; Recharts is a bounded migration dependency, not a permanent parallel chart investment.
