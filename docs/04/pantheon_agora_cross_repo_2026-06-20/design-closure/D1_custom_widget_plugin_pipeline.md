# D1 — Custom Widget Plugin Pipeline

> 狀態：治理設計契約；不代表已存在可執行的 plugin release pipeline。2026-12-08 補正。
> 原則：Agent 能提出新呈現能力，但不能自行生成／部署 production code。

## 實作狀態與交付責任（2026-12-08）

目前來源已有 plugin descriptor、version/digest pin 與 schema validator；這些不是完整的 proposal → review → build → allowlist → activation/revocation 執行鏈。本文件的流程圖是必須實作的要求，不能作為「沿用已存在 D1 pipeline」的證據。

沿用實際存在的 repository PR/review、CI、前端 build/artifact publication 與 release 機制，明確交付 D1 專屬的提案審查紀錄、可重現 module build、module-key/digest/host-API allowlist、Workspace host lifecycle，以及 activation/revocation 對新載入與已 mount 元件的行為。缺少任何階段，都不能只憑 schema tests 宣稱 plugin runtime 已可用；也不因此增加撤銷微服務或第二套 scheduler。

在 Agora visualization scope 中，Plugin Runtime 是必要交付，不再適用原本「不阻擋首發」作為該功能可省略的理由。執行與驗收依 [v2.3 修正決策](../../agora_visualization_pantheon_analytics_oss_audit_2026-12-07/09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md#4-d1-is-a-design-to-implement-not-an-existing-release-service) 及 [TaskStore/PR 工作拆解](../../agora_visualization_pantheon_analytics_oss_audit_2026-12-07/08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md)。每項接線有真實 task/PR 與 `depends_on`；自動 PR integrator 不代寫缺漏程式。

## Pipeline

```text
WidgetPluginProposal
→ triage
→ UX/data/security review
→ sandbox implementation in execute-plans feature branch
→ unit/visual/performance/privacy tests
→ registry entry candidate
→ review/approval
→ versioned WidgetRegistry release
→ controlled activation
→ usage/performance monitoring
→ deprecate/retire
```

## Proposal Required Fields

```text
problem
strategy lenses
why existing widgets insufficient
required data sources
visual grammar
interactions
sensitivity
performance estimate
example mock
```

## Gates

- Data source already governed or separately approved。
- No arbitrary remote code/iframe。
- Renderer follows semantic tokens/a11y。
- Max render budget and row/node limits。
- Security/privacy review。
- Contract/schema/version tests。

## Versioning

```text
widget_type immutable
plugin_version semver
registry_version pins plugin version
recipe stores plugin version
```

Breaking change requires new major and recipe migration.

## Rollout

```text
dev internal
→ selected Agora users
→ broader opt-in
→ default eligible
```

Agent 只能在 registry status `active` 後使用。
