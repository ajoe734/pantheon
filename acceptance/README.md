# Dev acceptance stage

After a dev release has been switched and verified (`deployed`), the
`dev-acceptance-stage` job of `.github/workflows/nonprod-deploy.yml` runs
`scripts/dev_acceptance_stage.py`. It never rolls back and never fails the run.
Its result is the **acceptance verdict**: `pending`, `passed` or `failed`.
A release is `accepted` only when `acceptance=passed`; `deploymentState` of the
hosted manifest keeps its meaning (the deployed pair of record).

## Release probes only

The release acceptance stage judges **the release itself**. It runs only probes that can be
answered from the release right after the switch (identity of the deployed pair, a read of
the just-deployed `/bff/version` or a feature route). A probe that asks about daily system
state (for example "did the personas finish yesterday's cycle?") is **not** a release probe:
the answer does not depend on this release, so it would mark every later release `failed`
until that state recovers. Such daily state probes live outside `acceptance/probes/`, run from
their own daily workflow and report their verdict there. The persona-day probe
(`acceptance/persona_day.py`, workflow `persona-day-acceptance.yml`) is a daily state probe;
it is not discovered by the stage.

### Release probe or state probe: one criterion

A **release probe** is answered by the release itself right after the switch, from data that
existed before it. A probe whose answer waits for or depends on the daily cycle, a daily
ledger, a natural market or meeting event, data accumulated after the deploy, or an operator
decision is a **state probe**.

The stage lists state probes by id, owner and reason in `acceptance/state_probes.json`.
Every listed id must match a probe file in `acceptance/probes` or `scripts/acceptance`.
The release stage (`dev_acceptance_stage.py run`) skips these probes and names them in
the `stateProbes` field of its verdict.

`.github/workflows/dev-state-probes-acceptance.yml` runs the listed probes in `state` mode
after each successful `Pantheon Nonprod Deploy` dispatch on `dev`, even if release acceptance
failed. It also runs on weekdays at 11:30 UTC and on manual dispatch. Failed or cancelled
deploys skip the job and produce no state verdict. The separate `persona-day-acceptance.yml`
workflow keeps its own daily and manual checks.

Only the `acceptance-state-verdict-<run>-<attempt>` artifact (30 days) reports probe results
and owners. The workflow conclusion carries no probe result. `dev_acceptance_stage.py state` and
`dev-state-probes-acceptance.yml` also write a step summary reporting `acceptance`, separate
`passed`/`failed`/`skipped` counts, `servedPair`/`probeRevision`, stage exit/verdict presence,
and artifact upload outcome separately from advisory `exit 0`. If all state probes skip (exit 77)
with none passing, state mode records `pending` (`all_probes_skipped`) rather than `passed`. Compare `servedPair` with the
backend and frontend commits in the deploy-triggered run title. The stage reads `/bff/version`
and the frontend `deployment.json` before and after probing. A change makes the verdict
`pending`. A passing state probe on a stable pair whose backend contains a chain's merge
is hosted acceptance evidence for that chain.

### Accepted baseline of record

A release becomes the accepted baseline of record only when its acceptance verdict is `passed`
(the artifact `dev-acceptance-verdict-<run>-<attempt>`, see Verdict). A `failed` or `pending` verdict does not advance it, so
the baseline stays on the last release whose stage passed until the next release passes.
The deploy itself, its compensation and the restore of a captured baseline are unchanged:
acceptance never gates or rolls back a deploy.

## Feature acceptance probes

One executable, **read-only** probe per feature chain, placed directly in
`acceptance/probes/` (no subdirectories, no dotfiles, no symlinks, no `.md`/`.json`).

| Item | Contract |
|---|---|
| Owner | One of the first 20 lines must be `# acceptance-owner: <TASK-ID or chain-id>` (`//` also accepted). A probe without it is recorded as failed. |
| Compose service (optional) | One of the first 20 lines may declare `# acceptance-compose-service: <compose-service>` (`//` also accepted) when the probe needs hosted-internal inputs that already live in a running dev container. The stage runs it read-only on the dev VM through `scripts/dev_vm_ssh.sh` inside the running container of that service in compose project `pantheon` with that container's own environment: no runner secret or credential is passed into the container, nothing is written to the container filesystem or image, and the probe plus any helper it imports from `acceptance/` are streamed on stdin while `services/*` modules come from the deployed image. A missing running container (`probe_container_unavailable`) or transport error (`probe_transport_failed`) is recorded `failed`, never `skipped`. Probes without this header run on the runner as before. |
| Input (env) | `ACCEPTANCE_BACKEND_SHA`, `ACCEPTANCE_FRONTEND_SHA`, `ACCEPTANCE_FE_URL`, `ACCEPTANCE_BFF_URL` (runner probes only; compose-service probes receive only their own container environment) |
| Exit `0` | passed |
| Exit `77` | skipped (not applicable to this pair; not a failure) |
| Any other exit, timeout (300 s), non-executable | failed |
| Output | stdout/stderr, last 2000 characters, are kept as the result `detail` |
| Mutation | A probe must not mutate hosted state. The stage runs no state-mutating checks. |

Example (a probe file such as `acceptance/probes/<chain>-bff-version`):

```bash
#!/usr/bin/env bash
# acceptance-owner: SOME-TASK-OR-CHAIN-ID
set -euo pipefail
curl --fail --silent --show-error --max-time 30 "${ACCEPTANCE_BFF_URL%/}/bff/version" >/dev/null
```

The directory may be empty or absent; the stage then runs only the built-in check.
Each feature task adds its own probe (remediation plan RC2); the directory ships `persona-pool-member-rules` (below).

### Viewer identity and redaction

The dev acceptance stage gives release probes the read-only viewer identity in
`ACCEPTANCE_VIEWER_CLIENT_ID` and `ACCEPTANCE_VIEWER_CLIENT_SECRET` (only when the stage
declares output redaction). A probe must never print them. The stage also redacts, as
`[redacted]`, the value of `ACCEPTANCE_VIEWER_CLIENT_SECRET` and of every non-empty
environment value whose name ends in `_SECRET`, `_TOKEN` or `_PASSWORD` in all captured
check and probe output before it is clipped or written to the verdict. A probe that
needs the identity and does not receive it still exits 77 (skip).

## Verdict

`acceptance-verdict.json` (schema `pantheon.dev-acceptance-verdict.v1`):
`acceptance`, `deployment` (backend/frontend SHA), `evidenceRun` (run id, attempt, URL),
`checks[]` (every result) and `failed[]` (each failing check or probe with its
`owner`, so a coordinator can open or reopen that task or chain).

- The artifact `dev-acceptance-verdict-<run>-<attempt>` (30-day retention) is the single record
  of a release verdict. The job writes nothing on the dev VM and holds no lease; the verdict is
  not stored in or beside the hosted `deployment.json`.

## Persona-day probe (`acceptance/persona_day.py`) — daily workflow only

Task: PERSONA-DAY-ACCEPTANCE-PROBE-TRUTHFUL-20261118. Workflow `.github/workflows/persona-day-acceptance.yml`.

- **Green only on verdict `passed`.** The step runs under `pipefail`, so the probe exit code reaches the job:
  `failed`, an unreadable BFF or a missing credential all make the run red. A test
  (`scripts/test_acceptance_workflows_truthful.py`) fails if an acceptance workflow pipes a probe without `pipefail`.
- **Reads the BFF as the read-only viewer.** The probe exchanges the existing dev-login viewer identity
  (`DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID` var / `DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET` dev secret, passed as
  `ACCEPTANCE_VIEWER_CLIENT_ID/SECRET`) at `/bff/auth/dev-login`; the token lives in memory only and is never
  printed or written. No new secret. GET only apart from that exchange.
- **Failure reasons carry the status:** `auth_failed:401`, `read_failed:503`, `credential_missing:viewer_client`.
  Exit 77 is only for an unset `ACCEPTANCE_BFF_URL`.
- **Cycle day follows the weekday cron in UTC.** `PERSONA_DAILY_CYCLE_WORKFLOW` (`services/control-plane/cron/workflows.py`)
  fires at `10:00 UTC` Monday through Friday (`0 10 * * 1-5`), including weekday TWSE market holidays. A scheduled weekday
  is judged once its 45-minute settling window ends at `10:45 UTC`; earlier clocks (and Saturdays, Sundays, or Mondays before
  `10:45 UTC`) judge the latest prior scheduled weekday instead of the previous calendar UTC day. Reports state `cycle_day`
  and `cycle_due_at_utc`, so late-started or weekend/manual runs still judge the stated scheduled weekday, and a missing
  packet on a scheduled weekday (including a weekday TWSE holiday) still fails `daily_cycle_cron_job`. The workflow cron is
  `30 11 * * 1-5` (one run per weekday, no hosted writer).
- Artifact `persona-day.json`: a few KB (one line per persona report), 30-day retention.

## Regime originals capture and check (`acceptance/regime_capture.py`, `acceptance/regime_hosted.py`)

Task: REGIME-ENGINE-HOSTED-ACCEPTANCE-20261115. The daily persona-day workflow runs
`acceptance/regime_originals_hosted.sh` (REGIME-ENGINE-HOSTED-ACCEPTANCE-20261115-DEV-11), which does the capture with
`--originals` and the check below on the dev VM and uploads only `regime-originals.json`. It never passes the original
task.

| Original | Source |
|---|---|
| `evaluations.json`, `roster.json`, `runs.json` | Saved by the persona controller (`RegimeOriginals`) in the persona container, `/data/bff/regime_originals/<tenant>/<Taipei day>/`, kept 14 days |
| `strategies.json` | Registry owner: `RegimeStore.list_regimes` rows, exported by the script below. `GET /api/registry/regime/states` returns bare records without `owner_tenant` and is not a substitute |
| `models.json`, `market.json` | Registry GETs with an existing read identity (`ACCEPTANCE_REGISTRY_URL`, `ACCEPTANCE_REGISTRY_TOKEN`) |
| `packets.json`, roster personas | BFF GETs with the viewer identity. A redacted page leaves `packets.json` missing |

Coordinator run for one tenant and trading day, on a host already authorized to `docker compose` this stack, after that
day's daily cycle. It only reads from the services. The directories hold raw records: keep them private, never attach,
log or upload their contents, and remove them afterwards.

```bash
TENANT=tenant-dev SESSION=YYYY-MM-DD
umask 077; WORK=$(mktemp -d)
docker compose cp "persona:/data/bff/regime_originals/$TENANT/$SESSION" "$WORK/originals"
python3 -I acceptance/regime_capture.py --print-strategy-export \
  | docker compose exec -T registry python - "$TENANT" "$SESSION" > "$WORK/originals/strategies.json"
python3 -I acceptance/regime_capture.py --tenant "$TENANT" --session "$SESSION" \
  --originals "$WORK/originals" --out "$WORK/capture"
python3 -m acceptance.regime_hosted "$WORK/capture" --tenant "$TENANT" --session "$SESSION"
rm -r "$WORK"
```

- The export uses the registry container's own store settings with a read-only Postgres session and no schema
  bootstrap. It fails with `registry_store_not_durable` or `registry_read_failed` and leaves an unreadable file,
  which the capture lists as a gap. It copies rows of the tenant, plus builtin or ownerless rows so they are
  reported as `strategies.cross_tenant` or `strategies.owner_tenant_missing`; nothing is dropped to make a day pass.
- The capture reads the viewer and Registry identities from the `ACCEPTANCE_*` environment. Without one, or without
  permission, the affected original stays missing. Do not create or widen an identity, edit a saved file, or call
  evaluate to fill a gap.
- Only checker exit 0 passes. Release identity and Governance approval are verified separately by the original task.
- `model_history` in the summary gives each stored model's validation status, reason code and history depth in market
  sessions (`gates.history.value`, or `sessions` * `protocol.cadence_sessions` when no gate ran). Reasons are limited
  to the shapes `validation.py` writes; exception text after a prefix is dropped and anything else is null. A model
  refused before registration leaves no entry there; its reason has to come from the fit run's own record.

### Hosted entry point (`acceptance/regime_originals_hosted.sh`)

- Manual run: `gh workflow run persona-day-acceptance.yml --ref dev -f tenant=tenant-dev -f session=YYYY-MM-DD`.
  The scheduled run (`30 11 * * 1-5`) judges the latest cycle day. Saved originals are kept 14 days.
- Connection: `scripts/dev_vm_ssh.sh` with the existing dev deploy key, and `docker compose -p pantheon` in
  `<DEV_DEPLOY_WORKTREE_ROOT>/dev-root`, as in `nonprod-deploy.yml`.
- On the host: `compose ps/cp/exec` and `docker inspect` read the services. Capture and checker run in a throwaway
  `docker run --rm --read-only` container of the deployed persona image, which supplies their code and dependencies,
  so they are the deployed release's versions. Only the umask 077 temp directory is written; it is removed on exit.
- Identities: the viewer dev-login. The dev environment has **no** `ACCEPTANCE_REGISTRY_URL` /
  `ACCEPTANCE_REGISTRY_TOKEN`, and the per-service registry-reader tokens inside the stack are not borrowed. Until
  Human/Ops provides a read identity, the run lists `registry.read_identity_missing`, `models` and `market` stay
  missing, `model_history` is empty, and the verdict cannot be `passed`.
- Verdict: `regime-originals.json` field `verdict` (`passed` / `not_passed`) with `gaps`. The step is
  `continue-on-error`, so a green job does **not** mean the regime check passed; read the artifact. It is
  `not_passed` on any missing original, connection failure, unconfirmed cleanup, or a change of the deploy checkout or
  of the persona, Registry or BFF container or image during the run.
- Runtime budget: at most one scheduled run per weekday; one artifact file of a few KB, 30-day retention; no host
  growth.

## persona-pool-member-rules probe (`acceptance/probes/persona-pool-member-rules`)

Task: BFF-PERSONA-STRATEGY-VISIBILITY-20261119. Read-only release probe. Logs in at `/bff/auth/dev-login` with
`ACCEPTANCE_VIEWER_CLIENT_ID` / `ACCEPTANCE_VIEWER_CLIENT_SECRET` (never printed); exit 77 naming the missing variable
when either (or `ACCEPTANCE_BFF_URL`) is absent. Reads every page of `GET /bff/personas` (`page_size=200`, following `next_page_token`). For each non-retired, non-archived persona
whose `strategy_pool` surface is ok it fails when a current member has no ok `memberRules` row, or when `pool_health`
reports `cycle_pool_snapshot_mismatch` although the members of the version named by `observed_pool_version` equal the
current members. No cycle observation is not a failure. A run that checks no persona exits 1 with `reason: no_persona_checked`; the JSON report lists
each checked persona id with `ok`/`failed` plus `read`/`skipped` counts (never a token or body). Task:
PERSONA-POOL-PROBE-CHECKS-LIVE-PERSONAS-20261119. Tests: `acceptance/test_persona_pool_member_rules.py` with
`fixtures/hosted_persona_pool_20261119.json` and `fixtures/hosted_strategy_rules_20261119.json`.

## trade-journey-readable probe (`acceptance/probes/trade-journey-readable`)

Task: BFF-TRADE-JOURNEY-READABLE-20261120. Read-only release probe. Logs in at `/bff/auth/dev-login` with
`ACCEPTANCE_VIEWER_CLIENT_ID` / `ACCEPTANCE_VIEWER_CLIENT_SECRET` (never printed); exit 77 naming the missing variable
when either (or `ACCEPTANCE_BFF_URL`) is absent. Reads the first page of `GET /bff/management/trade-journeys`
(`page_size=50`) and fails when no row is read, when rows with a persona have no `persona_name`, when any row has
`persona_is_probe` true, or when `attention=recon_mismatch` has a total greater than or equal to the unfiltered total
(top-level `page_info.total`). The default page must also have timezone-aware `updated_at` values descending,
with `journey_id` descending for ties. This is the last business event time, independent of projector writes/replays
(TRADE-JOURNEY-LIST-EVENT-ORDER-20261201). The recorded 2026-12-01 page fails this check; the same rows in event order pass.
Tests: `acceptance/test_trade_journey_readable_probe.py` with `fixtures/hosted_trade_journeys_20261120.json`
and `fixtures/hosted_trade_journeys_list_order_20261201.json`.

## Governed paper risk and journey proof

`acceptance/probes/paper-risk-journey` belongs to `PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121`
(RC2 WP2.1 / RC6). It uses the existing policy probe to read all three trading
personas, active tenant bindings and pool policies, and requires current owner
approval of the requested profile. Both pool activation and catalog policy
targets are recognized; tenant, policy identity, version, content digest, target,
expiry, role authority and paper authorization scope must agree. A catalog
reference never falls back to nearby inline policy data. Journey details use
the served BFF contract: `identifiers.binding_id[]` and root `stage_events`.
Every inspected stage must also name the active binding before an immutable
owner event can qualify.

The journey probe requires the standard `ACCEPTANCE_BFF_URL`,
`ACCEPTANCE_FE_URL`, `ACCEPTANCE_BACKEND_SHA`, `ACCEPTANCE_FRONTEND_SHA` and
viewer credentials. Optional `ACCEPTANCE_POLICY_READER_CLIENT_ID/SECRET` are
used only for the governance approval GET. On the existing dev release runner,
the configured `DEV_DEPLOY_SSH_HOST`, `DEV_DEPLOY_SSH_USER`,
`DEV_DEPLOY_SSH_KEY_FILE` and `DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE` enable
`scripts/dev_vm_ssh.sh` owner reads. No additional owner URLs or tokens are
needed: the fixed read commands use installed paper-signal-producer service
credentials for tenant-scoped Capital policy and immutable telemetry GETs.
When no separate policy reader is configured, the existing dev risk-owner
identity is exchanged inside the BFF container solely for the approvals GET.
The transport is limited to the current dev BFF origin. Credentials stay in
the containers; returned errors omit remote exception text.

Alternatively, reference-backed pools accept `ACCEPTANCE_CAPITAL_OWNER_URL`
and `ACCEPTANCE_CAPITAL_OWNER_TOKEN` for the existing tenant-scoped
`/api/capital-pools/{id}/risk-policy?stage=paper` GET; fresh source reads accept
`ACCEPTANCE_TELEMETRY_URL` and `ACCEPTANCE_TELEMETRY_TOKEN` for
`/api/telemetry/events/{id}`. Missing authorized reads fail closed. The probe
creates no grants or policies. A public DTO alone lacks complete sizing metadata.

The exact FE/BFF pair is read before and after. `deployment.json.deployedAt`
sets the cutoff: only natural live source events strictly after it, belonging to
the active binding, persona, tenant and journey, qualify. The probe requires a
governed sizing decision for every expected persona, a pre-broker rejection
with its actual reason and required/available/limit amounts, and a fresh fill
with submission sizing and six passing broker/position/cash reconciliation
comparisons. Both historical URLs are read separately to verify recovered
insufficient-cash evidence and unavailable accounting evidence. They never
supply fresh samples. The companion browser observation and served service
version inventory remain task evidence; probe success alone does not assert
that the browser or every service was verified.

Exit 0 means all probe checks passed; 1 means failed, including unresolved policy,
identity, binding, history, source reads or a changed served pair; 77 means missing
initial release/auth configuration, or pending (`verdict: pending`, `pending: [...]`):
the findings are a non-empty subset of exactly `no_fresh_governed_decision:<persona>`,
`no_fresh_pre_broker_rejection_with_amounts` and
`no_fresh_broker_position_cash_reconciled_fill`. Any other finding alongside them exits 1. Run `timeout 245s acceptance/probes/paper-risk-journey`.
All product reads use GET; only existing dev-login token exchanges use POST.
No trades, policy activation, repair or replay are performed. Dev probes remain
post-switch and do not introduce a deploy gate.

Budget: at most 72 requests (including remote GETs and token exchanges), 240
seconds, 15 seconds per request or SSH call, 8 MiB per
response, 50 list rows and four detailed journeys per persona (three by default;
maximum ten configured personas). Budget exhaustion fails. This is a bounded
sample, not a global absence claim. The release runner owns cadence (one per
release) and its existing capped verdict; the probe writes only stdout and
adds no persistent runtime storage or daily growth. Standalone task evidence is
a fixed git snapshot, with no recurring writer or temporary product files.
Tests: `acceptance/test_paper_risk_journey.py` and
`acceptance/test_paper_risk_policy_binding.py`. Positive fresh events are
explicit synthetic fixtures, never represented as hosted acceptance.

## Daily paper risk journey check (`acceptance/paper_risk_journey_day.py`)

Task: PAPER-RISK-JOURNEY-DAILY-RUNS-20261125 (after PAPER-RISK-JOURNEY-PENDING-AND-DAILY-20261125), run by
`.github/workflows/paper-risk-journey-daily.yml`. Reuses the release probe's `check` unchanged (its pending/failed
split stays) and adds the deadline. Trading sessions are the distinct trade days of decisions released for the
configured personas, read from `GET /bff/management/trade-journeys` (list and detail) and the immutable
`trade_decision` event through the existing telemetry owner read; there is no calendar route and no weekday
arithmetic. The workflow prepares the same pinned SSH transport as the release stage with the existing dev
secrets and variables and removes it afterwards. Only decisions whose `decision_time` is after the cutoff are
judged; older parked decisions released later are ignored and listed (`ignored_before_cutoff`).

Operator HOLD rule (2026-11-25):

- a decision the strategy itself held (`flat_view`, `already_at_target`, no directional view) is neither pass nor failure;
- a directional view (LONG/SHORT) without `pre_trade_sizing` (or sizing not bound to the persona's policy), or a HOLD with
  `candidates_unavailable` / `budget_unavailable`, fails at once, naming persona, decision and reason;
- five trading days after the cutoff without any judgeable (sized) decision for a persona fail;
- five trading days without a refusal or reconciled fill fail (unchanged);
- seven calendar days without any released decision, or with unreadable journey reads, fail; before that they are pending.

Exit 0 passed or pending, 1 failed, 77 missing configuration. Reads: at most 72 + 3 x 13 + 2 requests, 280 seconds.
Tests: `acceptance/test_paper_risk_journey_day.py` (fixed clock, recorded hosted shapes, route/read registration) and
`scripts/test_dev_acceptance_stage.py`. Accepted only after the coordinator runs the workflow once against hosted.

## mgmt-strategy-meeting-research-readable probe (`acceptance/probes/mgmt-strategy-meeting-research-readable`)

Task: BFF-STRATEGY-SYNTHETIC-STUBS-20261120. Read-only release probe. Logs in at `/bff/auth/dev-login` with
`ACCEPTANCE_VIEWER_CLIENT_ID` / `ACCEPTANCE_VIEWER_CLIENT_SECRET` (never printed); exit 77 naming the missing variable
when either (or `ACCEPTANCE_BFF_URL`) is absent. GET only. Fails when `GET /bff/strategies?exclude_state=draft` (all pages)
lists a `SIMULATION paper-only`, `TW official` / `strat-tw-official` row or a retired/unbound `Pantheon Dev Paper Release`
row, or lacks `meta.hidden_unbound_stub_strategy_count` / `meta.hidden_test_persona_strategy_count`; when
`GET /bff/meetings?status=upcoming` lists a dead_letter meeting; or when `GET /bff/research-tasks?view=research` lists an `is_non_real`
row, lacks `meta.hidden_non_real_count`, reports `meta.surfaces.research_demands` other than `ok` (BFF-RESEARCH-DEMAND-READ-20261125:
open persona demands unreadable from the Research owner), or lists a row whose `persona_ids` are all test-scope personas
(`GET /bff/management/persona-fleet?data_scope=test`). Tests: `acceptance/test_mgmt_strategy_meeting_research_readable.py` with
`fixtures/hosted_mgmt_strategy_meeting_research_20261120.json`.

BFF-STRATEGY-PAPER-RESULTS-20261215 (same probe id, no new probe): for each listed strategy whose `runtimeStatus` is
`running` it also reads `GET /bff/strategies/{id}/paper-results` (GET only, one request per running strategy) and fails when
a section (`account`, `fills`, `costs`, `equity`) is unavailable, `costs.matches_ledger` is not true, `fills_total` differs
from the strategy's `totalTrades`, `slippage.status` is not `not_modeled`, or an equity row is earlier than
`equity.series_start`. A read error is a failure (`paper_results_read_failed`), never an empty pass. Tests use the three
recorded hosted paper accounts of 2026-12-15 (`services/control-plane/bff/tests/fixtures/hosted_paper_accounts_20261215.json`).

## mgmt-evolution-pages-readable probe (`acceptance/probes/mgmt-evolution-pages-readable`)

Task: BFF-EVO-JOURNAL-POOL-VERSIONS-20261125. Read-only (GET only), same viewer login as the other probes; exit 77 naming
the missing variable. Reads `GET /bff/management/evolution-journal?view=history` (at most 30 pages) and one
`GET /bff/management/evolution-qualification`. Fails when `meta.surfaces.strategy_pools` is unavailable or missing; when a
refused `pool_version` row is not `status=refused` / `refused=true` or is worded or flagged as an applied change; when a
decision lacks `subject_class` or an infrastructure/test entry is listed by default; when `summary.hidden_system_counts`
is missing; when `auto_proposal_counts` parts (`threshold`, `incident_followup`, `incident_severity`, `other`,
`infrastructure`) do not add up to `total` or `postmortem_draft` is not a separate integer; when
`summary.mutation_review_count` differs from the decisions that carry an `approval_decision_id`; or when
`member_baselines` / `member_baselines_surface` are missing, unavailable, or a row lacks persona_name, artifact_ref or status.
Tests: `acceptance/test_mgmt_evolution_pages_readable.py` with the recorded pool versions of
persona-ee7112a829d38b9135ac. Accepted only after the operator acceptance task runs it against hosted.

## mgmt-registry-pages-readable probe (`acceptance/probes/mgmt-registry-pages-readable`)

Task: REGISTRY-PAGES-ACCEPTANCE-PROBE-20261125 (RC6). Read-only (GET only), same viewer login as the other probes; exit
77 naming the missing variable, 1 failed, 0 passed. Eight checks, each naming the task that owns it:
`strategy_state_totals` (REGISTRY-STRATEGY-LIST-OWNER-HIDE-20261125: `GET /bff/strategies` with no filter, `state=draft`
and `state=retired` has `page_info.total` equal to `meta.visible_state_counts` for that filter, and the counts are not
null); `strategy_default_view_counts` (BFF-STRATEGY-DEFAULT-VIEW-COUNTS-20261125: the default view `exclude_state=draft&hide_retired_personas=true` answers non-null `meta.visible_state_counts`, equal to the unfiltered view's, with `page_info.total` equal to the visible non-draft non-retired rows minus `hidden_retired_persona_count`); `strategy_metrics_vs_pulse` (BFF-STRATEGY-METRICS-RUNTIME-20261125: a strategy with a running admitted binding
shows the same `pnl` / `totalTrades` as its one `GET /bff/management/trading-pulse` runtime row after one re-read of
both, and `metricsResolution: fresh` never comes with a null `pnl` and no `metricsReason`); `persona_artifact_scope`
(BFF-PERSONA-ARTIFACT-LIST-SCOPE-20261125: no `GET /bff/personas` row has `successRate` 0, every row has `listScope`, every
`GET /bff/artifacts?page_size=100` row (all pages) has `list_scope`); `lineage_node_names` (REGISTRY-LINEAGE-NODE-NAMES-20261125: every node of
`GET /bff/lineage?root_id=<running strategy>` has a `display_name`, at most 5 roots); `evidence_detail_paging`
(BFF-EVIDENCE-DETAIL-AND-PAGING-20261125: `GET /bff/management/evidence/{ref_id}` is one flat object, and the page at
offset total-1 is not empty while `meta.surfaces.evidence_refs` is ok); `cited_sources_visible`
(BFF-EVIDENCE-CITED-LIST-20261125: every source of `scope=cited` is reported, and a source that is not ok is in
`summary.sources_not_ok` with `summary.incomplete` true and the surface not ok); `postmortem_infra_hidden`
(POSTMORTEM-SKIP-INFRA-DRAFTS-20261125: the default `GET /api/v1/postmortems` list has no infrastructure or monitor-agent
draft, using the owner's `is_infrastructure_postmortem` rule, and `meta.hidden_infrastructure_count` is an integer).
A 401/403 for the viewer is reported as `DENIED <check>` and does not fail that check (lineage is operator-only);
a check with nothing to test (no running strategy, empty evidence) is `not_exercised`. Each failure prints
`FAILED <check> owner=<task> code=<code> route=<route> values=<json>`; the token is never printed. The `state=draft` read
time is printed as `INFO ... (information only)`; no time threshold decides the result. The evolution journal page
(BFF-EVO-JOURNAL-POOL-VERSIONS-20261125) stays covered by `mgmt-evolution-pages-readable`. Tests:
`acceptance/test_mgmt_registry_pages_readable.py` run the probe against a local fixture server with the recorded
hosted ids and the real handler envelopes, one passing world and at least one failing case per check. Accepted only
after the operator acceptance task runs it against hosted.

## meeting-action-followthrough probe (`acceptance/probes/meeting-action-followthrough`)

Original task: MEETING-ACTION-TWO-MEETING-PROOF-20261123; owner-read repair:
MEETING-ACTION-PROOF-OWNER-READ-20261130. This is an on-demand natural-event observation,
outside release switching. The continuing hosted cycle observation belongs to
PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112; original meeting evidence remains in
MEETING-HOSTED-ACCEPTANCE-20261115. No second job, scheduler or release gate.

Use the normal `/bff/auth/dev-login` exchange with existing dedicated operator and viewer credentials:
`ACCEPTANCE_BFF_URL`, `ACCEPTANCE_OPERATOR_CLIENT_ID` / `_CLIENT_SECRET` (existing operator-A
credential source), and `ACCEPTANCE_VIEWER_CLIENT_ID` / `_CLIENT_SECRET`. Login requests specify
the existing `roles` and `tenant_id` options; tokens stay in memory, no browser session is requested.
Every subsequent observation is GET-only. `/bff/me` must confirm distinct operator and viewer
actors in the expected tenant. Operator reads canonical Research details; the unrelated viewer
must still get 404 for each private ticket and an empty scoped ticket list. Product authorization
is unchanged. Never put credentials in command arguments or evidence.

Set `ACCEPTANCE_MEETING_ACTION_TENANT`, `_TYPE` and `_SUBJECT` explicitly (for example
`tenant-dev`, `MT-1`, `pool:persona-6507750312870d03a241`). `_M1` names the recorded meeting;
optional `_M2` names its natural next meeting; optional `_PACKETS` is a comma-separated list of
recorded OODA packet IDs. No fixture input exists in the executable. Without M1, exit 77/pending.
With M1 but no M2, authenticate and validate M1, report actual ticket IDs/states and recorded cycle
decisions, and enumerate pending submission, independent acceptance, human handoff, cycle receipt
and next-review obligations. A valid Persona-only M1 is valid evidence for its branch and leaves
the human obligation pending. Submitted is distinct from accepted; a request for human input
needs a recorded response and later owner submission on the same ticket, or a genuine submitted
human assignment. No natural events are created by this probe.

Minutes deliberately omit tenant_id and prior_action_evidence. Tenant comes from the authenticated
reader plus expected scope and Research origins; series uses `series_subject_ref`, not participant
`subject_ref`. Adopted actions join deterministic ticket IDs, assignee, criterion and recorded M1
case-file citations. M2 uses frozen `prior_actions` evidence refs / `evidence_available`, bounded
`action_read` owner-query receipts, and recorded reviews/citations, checked against Research
submission/review history. Later live acceptance cannot excuse an omitted M1 action. Cycle proof
joins the assigned Persona, tenant, ticket, packet, tool run, owner submission receipt and resolved
case-file citations from the existing OODA detail UI route. Missing historical note bodies or
owner receipts are reported with field and service owner; private evidence is never exposed to
repair a missing read surface.

A separate subsequent Persona decision must also use the independently reviewed result.
`verified_results` must match the original ticket, tenant, series/subject, reviewed revision,
Research review and submission evidence. The packet must start after the review and M2 close,
and differ from the packet that submitted that ticket. Its decision must cite
`facts:meeting_action_result:<ticket>` in its own resolved case-file ID and digest; an assignment
item, chair review, timestamp or result observation alone cannot satisfy this obligation. The safe
case projection omits raw subject fields and evidence refs, so those joins use the recorded
Observe result row, without new read privileges. `result_use` distinguishes `not_yet_observed`,
`observed_unreviewed`, `observed_but_not_used` and `used`. Missing natural events stay pending;
scope/revision/evidence violations and unavailable named owner fields stay nonzero. Supply the
later packet IDs along with the submission packet IDs in `_PACKETS` (same total bound of 12).

Exit 0 requires the whole observed chain; 77 means natural observations pending or missing
configuration; 1 means violation or denied/unavailable observation (safe HTTP codes and service/
field names distinguish these). Same meeting twice, W47 `mtg-0f7fa4993625ca47`, changed tenant/series,
unresolvable evidence, checksum drift, self-review, an incomplete owner scan, missing M2 opportunity,
and invented fixture-only contracts cannot pass. Limits: 24 actions, 12 explicitly named packets,
96 total requests including two logins, 8 MiB per response, 15s per request, 240s total admission
budget plus at most one in-flight 15s request. The executable writes stdout only: zero recurring
cadence, zero stored rows/files, zero daily growth, no retention or cleanup obligation. Test fixtures
and task evidence are finite committed artifacts. Focused tests:
`acceptance/test_meeting_action_followthrough.py`. The optional real-owner regression requires an
isolated `RESEARCH_MEETING_TEST_DSN`: `services/consultation/tests/test_persona_meeting_action_loop.py`.

### trading-pulse-operator consistent read

Heartbeats move `latest_report_at` and `pnl_at` every ~15 s, so comparing the
pulse with raw telemetry read many seconds later was unverifiable on three
releases. The probe now reads the pulse and then every raw telemetry summary
back to back (nothing else in between) and repeats that pair at most 6 times
until `latest_report_at` and `pnl_at` agree for every operator runtime. Every
existing comparison runs on the accepted pair; no tolerance is added. A pair
that never agrees exits 77 with `source_changed_during_read:attempts=6`. If the
raw summaries are identical between two consecutive attempts yet the pulse still
disagrees, the pulse is stale and the probe fails
(`pulse_stale_against_unchanged_source`). The roster bookend check is unchanged.
Budget (unchanged contract): read-only GETs, at most 200 runtimes, 5 MiB and
30 s per request, retries stop after 240 s inside the stage's 300 s timeout;
stdout only, no files, no new writer.

## daily-bars-volume probe (`acceptance/probes/daily-bars-volume`)

Owner DAILY-BARS-COLLECTOR-VOLUME-VALUE-20261125. Declares `# acceptance-compose-service: source-ingest-scheduler`, whose compose environment holds `SOURCE_INGEST_API_URL=http://source-ingest:8097`. Read-only: `GET <base>/api/source-ingest/health` where `<base>` is `ACCEPTANCE_SOURCE_INGEST_URL` if set, else `SOURCE_INGEST_API_URL`, field
`daily_bars.volume` (optional `ACCEPTANCE_SOURCE_INGEST_TOKEN`, `ACCEPTANCE_DAILY_BARS_FIX_DATE`, default 2026-11-26). It reports the
number of stored days whose traded value is null on more than 5 % of their traded rows (days the completion has examined; the
payload also counts `unexamined_days` and `unretained_days`) and fails when any such day is newer than the fix date. Older days
are reported while the completion fills them. Exit 77 when neither URL variable is set.

## discovery-pipeline probe (`acceptance/probes/discovery-pipeline`)

Task: DISCOVERY-PIPELINE-ACCEPTANCE-PROBE-20261125 (RC2: every discovery stage was merged and reported done while nothing came
out). Logic in `acceptance/discovery_pipeline_day.py`. Read-only: the viewer login at `/bff/auth/dev-login` (exit 77 naming the
missing variable), then exactly two GETs: `GET /bff/alpha-factory?page_size=1` and `GET /bff/v5/loop-health/strategy_distillation`.
Each stage is printed on its own line as `PASSED`, `FAILED` or `NOT_DUE` with `reason=` and `values=`; the last lines are
`STRATEGIES no strategy passed` (or the count) and `VERDICT`. Exit 0 when no stage failed, 1 otherwise.

| Stage | Reads | Passes when | Fails with |
|---|---|---|---|
| `external_records` | `counts.collected_text_records` | records admitted in the last 24 h > 0 | `no_external_records_last_24h`, `unreadable:<count>:<reason>` |
| `hypothesis_cards` | newest cards (ledger claim), `counts.llm_calls_today` and its cap | at least one card with a recorded claim in 24 weekday hours and calls <= cap | `no_verified_hypothesis_card_last_24h[:l2_extraction_disabled=N]`, `llm_calls_over_cap`, unreadable |
| `no_fallback_drafts` | the same newest cards | no draft in 24 h without a verified card (`Evidence suggests` text, `card_not_in_ledger`, `claim_missing`) | `external_text_drafts_without_verified_card`, `drafts_not_verifiable:<status>` |
| `governed_market_dataset` | `evaluation_context` of the evaluated templates | a `gmd-` snapshot id and day, newest day within 10 days | `no_governed_snapshot_recorded`, `governed_snapshot_stale` |
| `template_search` | newest template-search run per demand | last outcome answered (completed, `survivorship_limited`, `below_threshold`) within 48 weekday hours. `not_due` without an open demand or while demands are under 24 h old | `last_search_unavailable:<code>`, `last_search_stale`, `open_demands_never_searched` |
| `templates_evaluated` | `counts.templates_evaluated` | at least one template evaluated and the newest evaluation within 14 days | `no_template_evaluated`, `evaluation_stale` |
| `gate_attempts` | replicated, document-checked and scaffolded entries and template-search outcomes of the last 7 days | at least one gate result; the result counts by reason are printed | `gate_attempts_without_result`, `no_gate_result_in_window` |
| `distillation_dead_letters` | loop health `downstream_actual_state` written by the controller | tick within 6 h and 0 unresolved dead letters | `unresolved_dead_letters`, `distillation_state_stale`, `distillation_state_unobserved` |

Only card and search freshness pause from Saturday 00:00 through Monday 00:00 UTC. All Monday–Friday hours count,
including holidays. A verified card from Friday 10:16 UTC stays fresh through Monday 10:16 UTC, and a search from
the same time stays fresh through Tuesday 10:16 UTC. A missing verified card still fails on weekends.
The `hypothesis_cards` fields `verified_last_24h` and `drafts_last_24h` use this weekday window. The
`no_fallback_drafts` check, owner summary counts and new-demand grace period still use wall time.

A stage whose input could not be read (HTTP error, an owner surface `unavailable`, a count with `status: unavailable`, an invalid
payload) is `failed` with that reason; nothing is skipped or passed. Survivorship or threshold refusals are working gate output and
the report says `no strategy passed` when `counts.passes` is 0. The windows are owner cadences, not result thresholds.

This probe is registered with the release stage like the others and never rolls anything back. It does judge daily
system state, so while discovery produces nothing every release verdict stays `failed`; that is the intent of the RC2
instance (the operator wants the acceptance baseline held until discovery works). Bounds: one POST, two GETs, 30 s and 8 MiB each,
stdout only. Tests: `acceptance/test_discovery_pipeline_day.py` with `fixtures/hosted_discovery_pipeline_20261125.json`, which is
**reconstructed** from the coordinator's recorded hosted facts of 2026-11-25 (no hosted read by the task worker) and must fail every stage.

## cockpit-roster-under-concurrent-reads probe (`acceptance/probes/cockpit-roster-under-concurrent-reads`)

Task: `ACCEPTANCE-COCKPIT-READ-MODEL-20261209` (RC3 WP3.4, covering the tenant overview read model from `BFF-COCKPIT-TENANT-READ-MODEL-20261209`). Read-only release probe: exit `0` pass, `1` defect, `77` unverifiable (missing env or transport/HTTP error without a defect).

- **Requests and limits.** Uses `ACCEPTANCE_BFF_URL`, `ACCEPTANCE_VIEWER_CLIENT_ID`, and `ACCEPTANCE_VIEWER_CLIENT_SECRET` (never printed): one initial `/bff/auth/dev-login` POST and `/bff/me` GET, `1..5` rounds (`ACCEPTANCE_COCKPIT_ROUNDS`, default `5`) of four concurrent GETs (`/bff/management/cockpit?view=overview`, `/bff/management/quarterly-ranking?view=countdown`, `/bff/management/shell-summary`, `/bff/management/data-sources/summary?page_size=200`) spaced 20 s between round starts, one second `/bff/auth/dev-login` POST of the same account followed by one overview GET with the second token, and one standalone default cockpit GET (`/bff/management/cockpit`, checked for wrong data only). Bounds: 30 s per request, 5 MiB per response, stdout only, zero files written, zero new recurring jobs or persistent writers.
- **Read model rules** (replacing the retired last-good, cold-round-incomplete, and incomplete-section rules):
  - Round 1 may answer `meta.read_model.status: building` and is reported as `cold: true` (still rejecting `read_timeout` and wrong data). A `building` answer has read nothing, so one that carries `data.system_health.status: ok` fails (`system_health_ok_while_building`).
  - From round 2 every overview must answer `meta.read_model.status` `current` or `refreshing`, with every overview section present (`trading_pulse`, `today`, `attention`, `portfolio_book_summary`, `system_health`, `runtime_health`) and no section `unavailable` with reason `read_model_building` or `read_timeout`.
  - From round 2 `meta.read_model.built_at` must not be later than the probe clock plus 5 s and its age must be at most `refresh_after_seconds + 60` s; no section surface `built_at` may be later than `meta.read_model.built_at`; a section with `last_refresh_error` is printed with its reason in `section_refresh_errors` and fails the round only when its `built_at` is older than 10 minutes (600 s).
  - After the rounds, the second login of the same account reads the overview once and must not answer `status: building` (proving a new login shares the warm tenant+role read model).
  - Every round prints `wall_times` (all four concurrent paths) and `overview_wall_seconds`; from round 2 each overview read must finish within 1.5 s of wall time, and more than one slow round among rounds 2 to 5 fails (`overview_slow_rounds_exceeded`).
- **Roster and wrong-data rules (unchanged).** Overview and countdown view markers, `capital_snapshot` numeric `totalNav` / explicit degradation, `trading_pulse` verified `operator_scope` and `rankings`, and matching `today`, `system_health`, and `runtime_health` totals are enforced on every non-building overview (including kept sections with `last_refresh_error`) and on the standalone default cockpit read.
- **Tests.** `acceptance/test_cockpit_roster_under_concurrent_reads.py` feeds recorded hosted shapes (building round 1, warm `current`, `refreshing`, section refresh failures younger and older than 10 minutes, slow reads in rounds 2 to 5, second login answering `building`, and roster/wrong-data defects).

## Tests that import the BFF app (`acceptance/conftest.py`)

`services.control_plane.bff.main` opens durable state under `BFF_DATA_DIR` when it is
imported (`downstream_health.sqlite3` in SQLite WAL mode, among others); the default is the
fixed `/tmp/pantheon/bff`. The CI Test sweep runs several pytest processes per runner, so two
processes importing the app shared one SQLite file and one failed with
`database is locked` at `PRAGMA journal_mode = WAL` (Branch CI run 45715715898, shard 5).

`acceptance/conftest.py` therefore gives each test process its own data directory: when
`BFF_DATA_DIR` is unset it creates a new temporary directory (prefix
`pantheon-acceptance-bff-`), sets the variable before any test module is imported, and
removes the directory at process exit. An explicitly set `BFF_DATA_DIR` is kept and never
removed. `acceptance/test_acceptance_bff_data_dir.py` proves both cases and runs two
concurrent real imports with the conftest (both pass) and two on one shared directory while
its SQLite file is held locked past the 10 s busy timeout (both fail with `database is locked`).

## source-retention-dry-run state probe (`acceptance/probes/source-retention-dry-run`)

The scheduled state probe runs in the steady `persona` container. It reads
`GET /api/source-ingest/retention` and `GET /health` through `SOURCE_INGEST_API_URL` or
`ACCEPTANCE_SOURCE_INGEST_URL`. It never calls `/retention/run`.

For **pre-cutover evidence**, run `python -m acceptance.retention_dry_run` with the same URL.
Only exit 0 with current mode, last run mode and status all `dry_run` qualifies. Keep this
readback with the served revision. An enforcement report always fails this command.

For **routine health**, `acceptance/probes/source-retention-dry-run` retains its registered ID.
It checks the same dry-run conditions in `dry_run` mode. In `enforce` mode it requires a matching
`last_run_mode`, status `completed`, explicit pin resolution and valid actual deletion counts.
The summary labels planned counts in dry runs and actual counts in enforcement. A previous-mode
report cannot establish current health.

- Exit 77 skips an unset URL, confirmed `retention_never_ran` or a readable report dated on or
  before 2026-12-24. Invalid dates, unreadable responses and failed requests exit 1.
- Both checks require an ISO calendar date, no alarm or mode problem, no unresolved pins and an
  `ok` warrant step. Older dry-run reports signal unresolved pins through a blocked status.
- Each of `daily_bars`, `lineage`, `snapshot_current`, `keyed` and `volume_components` must have
  nonnegative integer `would_delete_rows`, `would_delete_partitions` and `would_delete_bytes` and
  no `blocked`, `refused` or `note` marker. The same numeric rules apply to `deleted_rows`,
  `deleted_partitions` and `deleted_bytes` in enforcement. Dry-run deletion counts must be zero
  when reported. Booleans are invalid.
- Both snapshot modes must be `dual`, with integer zero `snapshot_current.mismatch_count` and no
  `shadow_error`. The in-memory counter covers only the time since the last service restart.
