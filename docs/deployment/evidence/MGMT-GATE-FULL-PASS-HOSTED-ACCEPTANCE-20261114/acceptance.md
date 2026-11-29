# MGMT-GATE-FULL-PASS-HOSTED-ACCEPTANCE-20261114 — Hosted Acceptance Evidence

## Current result: Root `46231017180` (2026-11-29)

**AC1 passed. AC2 remains pending. This task is not ready for acceptance or independent closeout review.**
Whole release state: **deployed, not accepted**. The official verdict failed
`probe:discovery-pipeline`; a green workflow, controller `outcome=accepted`, or
frontend `deploymentState=accepted` does not override that verdict. Skipped
probes remain skipped.

| Criterion | Evidence and disposition |
|---|---|
| AC1: a Root containing the fixes passes the management step | Passed: [Root 46231017180](https://github.com/ajoe734/pantheon/actions/runs/46231017180), official artifact `15301042675`, `check:management-crawl` passed, exit 0, **111/111 routes**, `failedRoutes=[]`, all route `dataPass=true`. All eight declared prerequisite merge commits are ancestors of their respective served commits (local `git merge-base --is-ancestor`, exit 0 for each). |
| AC2: hosted per-request timing rerun | **Pending**: official post-switch route entries contain only `path`, `kind`, `status`, `dataPass`; no route timing or successful-request timing survives. `seconds=334.97` is the total crawl process duration. |
| AC3: attribute remaining management failures | No failing management routes in this Root. No new tasks opened. Any failure from the pending timing rerun still requires named route/request attribution before new work. |

The post-switch crawl ran read-only as **viewer** against
`https://app.dev.mvl-cap.tw` and `https://api.dev.mvl-cap.tw`;
`nonGetRequests=[]`, `crawlOverall=warn`, no crawl failures, pinned transport
errors `[]` (seven requests terminated before send). The warning is retained.

Exact pair (official release controller and acceptance artifacts agree):

- Backend: `787c4b1cc33a4758ea4d9ca96ebe897d19c55377`.
- Frontend: `4152839957ff782fe095fe9e10d307129bbf122b`.
- Pair ID: `616f35a35d650baf1d255c9e86b67931f02ccc4580ab5fa714a4dfefabd22e5c`.
- Candidate: `a169197f48644fe43fcce16702ee190cac8865a81520a4f4983fbce6a0516632`.
- FE controller `switch.commit`: **07:38:58.160Z**; served-pair verification:
  **07:39:24.255530Z**; crawl artifact `generatedAt`: **07:48:45Z**;
  acceptance verdict: **07:54:21Z**, all on 2026-11-29. The crawl timestamp is
  artifact initialization, not an invented request timestamp.

### Retained artifact investigation for AC2

| Artifact | Inspected evidence | Why it cannot supply the hosted timing rerun |
|---|---|---|
| [Root verdict 15301042675](https://github.com/ajoe734/pantheon/actions/runs/46231017180/artifacts/15301042675) | `acceptance-crawl.json`, `acceptance-verdict.json` | Post-switch 111-route pass, route status summary only. Fresh download byte-matches coordinator backup. |
| [Root release 15301366904](https://github.com/ajoe734/pantheon/actions/runs/46231017180/artifacts/15301366904) | `release-controller-accepted.json`, release directory inventory | Exact pair and links to FE gate/deploy; no full post-switch request-timing crawl. |
| [FE gate 46234938906 / artifact 15300551914](https://github.com/ajoe734/execute-plans/actions/runs/46234938906/artifacts/15300551914) | `current-run/management-hosted-acceptance-2026-11-29.json`, `route-timing-2026-11-29.json`, `request-waterfall-2026-11-29.json`, `release-identity.json` | Detailed 115-route crawl has `timing` and `bffRequests`, but FE is **http://127.0.0.1:4173**, window **07:04:45.412Z–07:10:29.323Z**, before switch. The separate timing/waterfall covers only `/management/evidence` on the same preview. |
| [FE deploy 46236890044 / artifact 15300833722](https://github.com/ajoe734/execute-plans/actions/runs/46236890044/artifacts/15300833722) | `controller/evidence.json`, `browser-probe-post_switch.json`, `accepted-deployment.json`, deployment directory inventory | Contains the switch and hosted release-policy browser probe, not a full management timing crawl. |

File sizes, SHA-256 digests, archive digests and exact paths are recorded in
`evidence.json.current_acceptance_root_46231017180.retained_artifacts_inspected`.
Downloaded artifacts are bounded local evidence; no product writer or recurring
job is added.

### Exact missing timing transport and next action

At deployed backend commit `787c4b1cc33a4758ea4d9ca96ebe897d19c55377`,
[`scripts/dev_acceptance_stage.py`](https://github.com/ajoe734/pantheon/blob/787c4b1cc33a4758ea4d9ca96ebe897d19c55377/scripts/dev_acceptance_stage.py#L368)
`summarize_crawl` (lines 368–413) keeps status fields and bounded failed-read
details only; it drops successful `bffRequests` and route `timing`.
`_run_crawl` (lines 576–600) uses `TemporaryDirectory(prefix="acceptance-crawl-")`,
so the full `crawl-output/management-hosted-acceptance-*.json` is removed when
the context exits. `Upload acceptance verdict` retains only the two summary
files. This is an evidence transport gap, not a new failing product route.

Per the existing task brief, the coordinator must run the **existing read-only
per-request crawl** on the bookended hosted pair, preserving its full JSON,
SHA-256, identity/role, start/end timestamps and each route's slowest completed
attributed data read (method, path, HTTP status, start/finish/duration). Retain
routes without a qualifying read honestly. Verify FE/BFF identities before and
after; if the pair changes, record the new pair and never transplant timings.
Use `PANTHEON_ACCEPT_CLICK_WRITE_CTAS=0` and bounded foreground execution.
No viewer client credentials or bearer were provided in this dispatch; this
worker attempted no login and claims no new crawl. No deployment workflow,
crawler, product API or task contract is changed by this evidence update.

### Residual findings and delivery hold

- Discovery: official verdict `probe:discovery-pipeline` failed on
  `hypothesis_cards`, `template_search`, `gate_attempts`; retained by the existing
  `DISCOVERY-W2-HOSTED-ACCEPTANCE-20261110` chain. The template-search detail cites
  a historical **00:55:28Z** attempt, not a new post-switch regression.
- Steady health: coordinator backup at **09:53:26Z** observed 58 services on the
  expected images with no restart deltas, but `paper-fleet-reconciler` unhealthy
  (SPY market-input timeout). Already carried in
  `PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112` to paper/market-data/release
  owners; not re-probed here. No current all-service-health claim.
- Original **PR #7892** remains the delivery vehicle; owner **Codex**, assigned
  reviewer **Codex2** remain as dispatched. No approval or reviewer-family
  capacity exception is asserted. Independent review and merge await AC2.

### Verification performed

Downloaded the four named evidence artifacts with `gh run download`, inspected
their complete file inventories and parsed the cited JSON. Verified all 111
official route entries are `ok`/`dataPass=true`, none has request timing, and
the preview crawl finished before the FE switch event. Verified the exact pair
agrees across official crawl/verdict/controller records and all eight declared
fixes are included via `git merge-base --is-ancestor`. Recomputed file SHA-256
digests; `cmp` confirmed both official verdict files match the coordinator
backup. Focused local validation: JSON parsing, evidence assertions and
`git diff --check`. No product code changed or product test suite rerun.

## Historical evidence: Roots 45684275970 and 45740904149 (2026-11-26)

Everything below, and `historical_routes_root_45740904149` in JSON, is retained
for traceability. Its timings and then-open blockers apply to those older
releases only and **do not satisfy AC2 for Root 46231017180**.


## 1. Executive Summary: Root `45740904149` Verdict Truth vs. Post-Switch Operator Full-Pass Crawl (Acceptance 1 & 2)

- **Hosted Dev Release — Root [`45740904149`](https://github.com/ajoe734/pantheon/actions/runs/45740904149) (FE Gate [`45747260884`](https://github.com/ajoe734/execute-plans/actions/runs/45747260884), FE Switch [`45749895220`](https://github.com/ajoe734/execute-plans/actions/runs/45749895220))**:
  - **Deployed & Switched Pair**: BFF `8e67d240e034f4f133ffa926383b584536bc2e35` + FE `38e5337d1f832a8582ce4eaac63cb5febbfb943e` (`releaseCandidateId=923c2a3131e475fcf404e6f5ab4c11db4476eace48885a0648a6fd706c403b19`, `pairId=5b664426555909acda7a5db40b6b742ead1989c634698cc11851ee9932b6d218`, `deploymentState=accepted`, switched at `deployedAt=20261126T040009Z`, `Admit and switch exact FE/BFF release` job `139663390476` completed `2026-11-26T04:13:47Z`).
  - **Workflow Job Conclusions vs. Post-Deploy Acceptance Verdict Artifact (`dev-acceptance-verdict-45740904149-1`, ID `15086869630`)**:
    - `Deploy dev under shared environment lease`: job `conclusion=success`.
    - `Admit and switch exact FE/BFF release` (`139663390476`): job `conclusion=success`; FE Deploy `45749895220`: `conclusion=success`.
    - Pre-switch `Pantheon FE-BFF Integration Gate` (`45747260884`): workflow `conclusion=success`, while its advisory `mgmt_hosted_accept` step (`Management hosted production acceptance`) recorded `outcome=failure` (`Error: A short-lived BFF_AUTH_TOKEN is required for hosted production acceptance` because no token was minted in the gate job).
    - `Post-deploy acceptance verdict` (`139687776343`): GitHub Actions job `conclusion=success` (advisory exit code `0` per `scripts/dev_acceptance_stage.py`), **but the verdict JSON it produced (`acceptance-verdict.json`, generated at `2026-11-26T04:28:49Z`) is `acceptance: "failed"`** because two checks failed in that verdict:
      1. `probe:trading-pulse-operator` (owner `BFF-TRADING-PULSE-OPERATOR-FACTS-20261122`, follow-up fix `TRADING-PULSE-PROBE-CURRENCY-SOURCE-20261126`, `status=failed`, `exit_code=1`, `19.66s`): `failed=["pnl_group_denominator_mismatch", "pnl_group_scope_mismatch", "pnl_group_value_mismatch", "ranking_denominator_mismatch:pnl", "ranking_observation_coverage_mismatch:pnl"]` (`persona_count=3`, `runtime_count=3`).
      2. `check:management-crawl` (added by `ACCEPTANCE-STAGE-POST-SWITCH-CRAWL-20261126` `#7880` `711b3778a`, already included in `8e67d240e034`; `status=failed`, `exit_code=1`, `649.58s`): `acceptance-crawl.json` (`generatedAt=2026-11-26T04:17:59Z`) ran `scripts/accept-management-hosted-production.mjs` with `identity="viewer"` (`ACCEPTANCE_VIEWER_CLIENT_ID=pantheon-dev-viewer-v1`) and reported `crawlOverall="fail"`, `routeCount=110` (`96` passed, `14` `failedRoutes`, and `1` live-ID detail route `/management/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` omitted because `GET /bff/deployments` live-ID discovery did not resolve an ID during that run). All 14 `failedRoutes` are attributed per route and driving request in Section 5 below: 11 are `viewer` HTTP `403` responses on `GET /bff/approvals` / `GET /bff/approvals/ap_301` (tracked by `MGMT-VIEWER-APPROVALS-READ-20261126` and `FE-CRAWL-FAILED-READ-DETAIL-20261126`, opened by coordinator `6b39a12c` at `2026-11-26T05:23Z`), and 3 are non-identity BFF/settle failures during the `04:17Z–04:28Z` crawl window (`/management/runtimes` `503` on `GET /bff/management/persona-fleet`, `/management/risk` 20s settle timeout on `GET /bff/strategies`, and `/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` `503` `human_inbox_partial_read`). AC1 (`check:management-crawl` with `0` `failedRoutes` in a Root deploy) remains blocked on `MGMT-VIEWER-APPROVALS-READ-20261126` + `FE-CRAWL-FAILED-READ-DETAIL-20261126` and the next post-merge Root deploy (or explicit coordinator sign-off).
- **Post-Switch Operator-Identity Per-Request Timing Crawl on Quiescent Switched Pair (`BFF 8e67d240e034 + FE 38e5337d1f83`, `pairId=5b664426555909acda7a5db40b6b742ead1989c634698cc11851ee9932b6d218`)**:
  - **Post-Switch Crawl Window (UTC)**: `2026-11-26T05:06:18.903Z` → `2026-11-26T05:13:17.980Z` (strictly after `deployedAt=20261126T040009Z`, after `Admit and switch` completed at `04:13:47Z`, and after Root `45740904149` finished at `04:28:58Z`, with zero overlapping deploy jobs; `readOnly=true`, `PANTHEON_ACCEPT_CLICK_WRITE_CTAS=0`, `ROUTE_TIMEOUT_MS=45000`, `SETTLE_TIMEOUT_MS=20000`).
  - **Post-Switch Single-Crawl Outcome**: **`111/111` routes passed (`0` failing routes)** (`result.pass=True`, `result.failures=[]`, `11/11` live entity IDs resolved, `pinnedTransport.pass=true`, `sessionRbac=pass`, `loadGate=pass`).
  - **Raw Report Files & Digests (Retained on Host for Verification)**:
    - JSON: `/tmp/mgmt-gate-post-switch-45740904149/management-hosted-acceptance-2026-11-26.json` — `743815` bytes (SHA-256 `6796899c4fad98b15f48536cbea4b8cb31c3cc57c16e8f9ac2b254a5cea45945`)
    - Markdown: `/tmp/mgmt-gate-post-switch-45740904149/management-hosted-acceptance-2026-11-26.md` — `98991` bytes (SHA-256 `de00a037fbaeed0c34c04ab98e0c32c3428ede2f518df7557f6042327fc191c8`)
- **Earlier Crawl Context (Retained for Traceability)**:
  - **Historical Crawl A — Root [`45684275970`](https://github.com/ajoe734/pantheon/actions/runs/45684275970) (`BFF b3f93d448f44 + FE 38e5337d1f83`, `02:37:36Z` → `02:46:06Z`)**: `109/111` passed (`2` failures: `/management/evolution-journal` integer `target.version` crash fixed by `#7877` `BFF-EVO-JOURNAL-VERSION-STRING-20261126`, and transient `503` on `/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity`).
  - **Historical Crawl B — Initial Crawl on `8e67d240e034 + 38e5337d1f83` during Concurrent Runner Saturation (`03:05:37Z` → `03:15:04Z`)**: `107/111` passed while `45747260884` saturated the Dev VM (`load average 12.99`), causing settle timeouts on 4 late detail routes (`67`, `101`, `102`, `103`).
  - **Historical Crawl C — Pre-Switch/Overlapping-FE-Deploy Crawl on `8e67d240e034 + 38e5337d1f83` (`03:45:15Z` → `03:52:47Z`)**: `111/111` passed (JSON `745531` bytes, SHA-256 `ce70124a8d9a6b2129a7a04514d5846fe567f967589e998029f0a6ece3c45aae`), but overlapped FE deploy job `45749895220` (`03:35Z–04:04Z`) before `deployedAt=20261126T040009Z`; superseded by the post-switch crawl above.

## 2. Gate Checks on Post-Switch Operator Full-Pass Crawl (`8e67d240e034 + 38e5337d1f83`)

| Status | Gate Check | Note |
|---|---|---|
| `pass` | No route crashes, is blank, or fails to navigate. | `count:0` |
| `pass` | Every route and detail resolves auth/loading and completes its data checks. | `routes:0; discovery:0` |
| `pass` | No known alias direct-renders instead of redirecting to its canonical path. | `count:0` |
| `pass` | No detail route shows raw undefined/NaN/Invalid Date. | `count:0` |
| `pass` | No route claims seed fallback armed in strict-live mode. | `count:0` |
| `pass` | No route shows a mock/demo success claim as production truth. | `count:0` |
| `pass` | No CORS console errors on the hosted origin. | `count:0` |
| `pass` | No render-crash console errors. | `count:0` |
| `pass` | Session/RBAC: invalid session cannot read privileged management data. | `Authenticated /bff/me returns operator identity.:pass; Invalid/no-role token is rejected by /bff/me (401/403).:pass; Privileged management read is not served under an invalid session (fails closed).:pass` |
| `pass` | MGMT-LOAD-006/007 release-load-gate manifest reports result.pass=true. | `result.pass:true overall:pass failures:0 missing:0` |
| `warn` | Write-CTA source scan: toast.success() calls are backed by a governed/receipt signal (soft gate). | `ungoverned:25/39 (strict:false)` |

## 3. Prerequisite & Blocker Fix Inclusion in Deployed Pair

| Task ID | Repo | PR | Merge Commit | In `b3f93d448f44` + `38e5337d1f83` | In `8e67d240e034` + `38e5337d1f83` (Root `45740904149`) |
|---|---|---:|---|---|---|
| `BFF-QUARTERLY-RANKING-READ-LATENCY-20261114` | `ajoe734/pantheon` | #7331 | `d7141eb45a60` | yes | yes |
| `BFF-PERSONA-HEALTH-AND-LEAGUE-READS-20261114` | `ajoe734/pantheon` | #7336 | `a9284b68c115` | yes | yes |
| `BFF-DEPLOYMENTS-LIST-STAGE-TRUTH-20261114` | `ajoe734/pantheon` | #7333 | `0f4b0bed66c1` | yes | yes |
| `SOURCE-EVIDENCE-READ-COST-20261114` | `ajoe734/pantheon` | #7344 | `98b87aae226a` | yes | yes |
| `FE-MGMT-DETAIL-NOT-FOUND-AND-AUTH-PROBE-20261114` | `ajoe734/execute-plans` | #1010 | `a47e6eecff4d` | yes | yes |
| `FE-GATE-CRAWLER-ROUTE-ATTRIBUTION-20261114` | `ajoe734/execute-plans` | #1011 | `7a2f02e0bfde` | yes | yes |
| `FE-CRAWL-CANONICAL-READ-ATTRIBUTION-20261114` | `ajoe734/execute-plans` | #1014 | `452d5494b01a` | yes | yes |
| `FE-CRAWL-OPAQUE-DETAIL-ID-20261114` | `ajoe734/execute-plans` | #1015 | `25eb22021027` | yes | yes |
| `FE-MGMT-CRAWL-SHADOW-AND-TRANSPORT-20261125` | `ajoe734/execute-plans` | #1084 | `535556719a11` | yes | yes |
| `BFF-STRATEGIES-DEFAULT-PAGE-BOUNDED-READ-20261125` | `ajoe734/pantheon` | #7816 | `4fbb666ea29a` | yes | yes |
| `BFF-STRATEGY-DETAIL-OVERLAP-READS-20261125` | `ajoe734/pantheon` | #7858 | `4d88a04b9bc7` | yes | yes |
| `BFF-EVO-JOURNAL-VERSION-STRING-20261126` | `ajoe734/pantheon` | #7877 | `8d7ec076e7d7` | no | yes |
| `ACCEPTANCE-STAGE-POST-SWITCH-CRAWL-20261126` | `ajoe734/pantheon` | #7880 | `711b3778a885` | no | yes (introduced `check:management-crawl` as `viewer`) |
| `MGMT-VIEWER-APPROVALS-READ-20261126` | `ajoe734/pantheon` | pending | pending (`todo`) | no | no (opened `2026-11-26T05:23Z` for viewer 403 on `/bff/approvals`) |
| `FE-CRAWL-FAILED-READ-DETAIL-20261126` | `ajoe734/execute-plans` | pending | pending (`in_progress`) | no | no (opened `2026-11-26T05:23Z` for failed-read detail & fixture 404s) |
| `TRADING-PULSE-PROBE-CURRENCY-SOURCE-20261126` | `ajoe734/pantheon` | pending | pending (`in_progress`) | no | no (opened `2026-11-26T05:19Z` for `probe:trading-pulse-operator`) |

## 4. Live Entity Discovery (11/11 Resolved on Post-Switch Full-Pass Crawl)

| Entity | Discovery Endpoint | HTTP | Live ID | Detail Route |
|---|---|---:|---|---|
| `strategies` | `/bff/strategies` | 200 | `strat-collector:collector-news-rss:news-cna-202611250274-aspx:bb683a5750b5-9ef1eb2f8462` | `/management/strategies/strat-collector:collector-news-rss:news-cna-202611250274-aspx:bb683a5750b5-9ef1eb2f8462` |
| `personas` | `/bff/personas` | 200 | `persona-d57f6d76254c20418a9e` | `/management/personas/persona-d57f6d76254c20418a9e` |
| `capital` | `/bff/capital-pools` | 200 | `hosted-all12-h12-01a11-20261023-9aeb-pool` | `/management/capital/hosted-all12-h12-01a11-20261023-9aeb-pool` |
| `ranking-formulas` | `/bff/ranking-formulas` | 200 | `pm12-quarterly-ranking-formula` | `/management/ranking/formulas/pm12-quarterly-ranking-formula` |
| `rebalance` | `/bff/rebalances` | 200 | `(none)` | `(none)` |
| `evolution` | `/bff/evolution-programs` | 200 | `evp-c0ce26091e8b443495bfa61e3dac34ff` | `/management/evolution/evp-c0ce26091e8b443495bfa61e3dac34ff` |
| `meetings` | `/bff/management/meetings` | 200 | `mtg-492d824b116f9ace` | `/management/meetings/mtg-492d824b116f9ace` |
| `experiments` | `/bff/research-tasks` | 200 | `rtask-20261125-014` | `/management/experiments/rtask-20261125-014` |
| `artifacts` | `/bff/artifacts` | 200 | `artifact-persona-pool-039ad01f8bcd2b4aa466-v2` | `/management/artifacts/artifact-persona-pool-039ad01f8bcd2b4aa466-v2` |
| `deployments` | `/bff/deployments` | 200 | `plan-persona-pool-039ad01f8bcd2b4aa466-v2` | `/management/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` |
| `incidents` | `/bff/incidents` | 200 | `infra-bff-1effce744d4b292b60e1cbc4` | `/management/incidents/infra-bff-1effce744d4b292b60e1cbc4` |
| `tools` | `/bff/tools` | 200 | `(none)` | `(none)` |
| `mcp` | `/bff/mcp-servers` | 200 | `(none)` | `(none)` |
| `mcp-tools` | `/bff/mcp-tools` | 200 | `(none)` | `(none)` |
| `skills` | `/bff/skills` | 200 | `(none)` | `(none)` |
| `channels` | `/bff/channels` | 200 | `approval` | `/management/channels/approval` |

## 5. Attribution of All 14 Failed Routes & Probe Failures in Root `45740904149` Artifact `dev-acceptance-verdict-45740904149-1` (Acceptance 3)

In Root `45740904149`'s `Post-deploy acceptance verdict` job (`139687776343`, artifact `dev-acceptance-verdict-45740904149-1`, ID `15086869630`), `acceptance-verdict.json` recorded `acceptance: "failed"` with two failing items: `probe:trading-pulse-operator` and `check:management-crawl` (`acceptance-crawl.json`, `identity: "viewer"`, `routeCount: 110`, `14` `failedRoutes`). Every failure in that verdict is attributed below to its exact route, driving BFF request, HTTP status, and owning task/class, alongside its verified post-switch measurement under read-only operator auth:

| # | Failed Route / Check in `dev-acceptance-verdict-45740904149-1` | Verdict `error` / Detail | Driving Request | HTTP in Root Step | Root Cause & Code Call Site | Post-Switch Operator Crawl (`111/111`) Result & Slowest Read |
|---:|---|---|---|---:|---|---|
| 1 | `/management/runtimes` | `api_data_failure` | `GET /bff/management/persona-fleet` | `503` | RuntimesPage calls runtimesWithFleetFallback() (src/management/pages/runtimeFleetFallback.ts:152-155), which fires GET /bff/runtimes and GET /bff/management/persona-fleet in parallel. Primary GET /bff/runtimes returned HTTP 200 (so no_completed_route_data was not raised), while secondary GET /bff/management/persona-fleet returned HTTP 503/non-2xx (swallowed by .catch(() => []) in UI, but flagged as api_data_failure by accept-management-hosted-production.mjs). (`BFF-PERSONA-HEALTH-AND-LEAGUE-READS-20261114 / FE-CRAWL-FAILED-READ-DETAIL-20261126 residual`) | `ok` (`dataPass=True`, slowest `GET /bff/management/persona-fleet` HTTP `200` in `1491ms`, elapsed `2519ms`) |
| 2 | `/management/risk` | `loading_unresolved, data_reads_incomplete` | `GET /bff/strategies` | `200` | RiskCenter.tsx:99-128 fires 10 concurrent BFF slice reads on mount (/bff/personas, /bff/capital-pools, /bff/runtimes, /bff/tools, /bff/mcp-servers, /bff/skills, /bff/alerts, /bff/incidents, /bff/strategies, /bff/strategies/non-draft-counts). During the 04:17Z-04:28Z Root crawl immediately after /management/runtimes, GET /bff/strategies did not finish within SETTLE_TIMEOUT_MS=20000. (`BFF-STRATEGIES-DEFAULT-PAGE-BOUNDED-READ-20261125 / FE-CRAWL-FAILED-READ-DETAIL-20261126 residual`) | `ok` (`dataPass=True`, slowest `GET /bff/strategies` HTTP `200` in `8188ms`, elapsed `8775ms`) |
| 3 | `/management/approvals` | `no_completed_route_data, api_data_failure` | `GET /bff/approvals (and GET /api/v1/approval-decisions)` | `403` | Operations.tsx ApprovalsPage reads GET /bff/approvals and GET /api/v1/approval-decisions. Under check:management-crawl's identity=viewer (pantheon-dev-viewer-v1, roles=['viewer']), Governance _approval_reader rejects both with HTTP 403 ('Approval read role required'), yielding 0 valid route reads (no_completed_route_data) and status>=400 (api_data_failure). (`MGMT-VIEWER-APPROVALS-READ-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/approvals` HTTP `200` in `377ms`, elapsed `1149ms`) |
| 4 | `/management/governance` | `no_completed_route_data, api_data_failure` | `GET /bff/approvals` | `403` | GovernanceQueue.tsx:31 calls bffV1.approvals.list() (GET /bff/approvals). Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), yielding 0 valid route reads (no_completed_route_data) and api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/approvals` HTTP `200` in `532ms`, elapsed `960ms`) |
| 5 | `/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` | `rendered_data_error, no_completed_route_data, api_data_failure` | `GET /bff/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` | `503` | For a non-existent fixture inbox ID, BFF bff_get_human_inbox_item scans get_human_inbox(page_size=2000) across all 6 inbox contributors and returns HTTP 503 (human_inbox_partial_read) instead of HTTP 404 whenever any contributor times out. The 503 response renders the load-error alert in HumanGateDetailPage (rendered_data_error) with 0 valid reads (no_completed_route_data) and status>=400 (api_data_failure). (`FE-MGMT-DETAIL-NOT-FOUND-AND-AUTH-PROBE-20261114 / FE-CRAWL-FAILED-READ-DETAIL-20261126 residual`) | `ok` (`dataPass=True`, slowest `GET /bff/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` HTTP `404` in `1556ms`, elapsed `2105ms`) |
| 6 | `/management/strategies/stg_001` | `api_data_failure` | `GET /bff/approvals` | `403` | While primary GET /bff/strategies/stg_001 returns HTTP 404 (honest not-found), StrategyDetail.tsx:165 unconditionally calls bffV1.approvals.list() (GET /bff/approvals) on mount. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'); although StrategyDetail catches the 403, accept-management-hosted-production.mjs flags any non-404 status>=400 as api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126 / FE-CRAWL-FAILED-READ-DETAIL-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/jobs` HTTP `200` in `10623ms`, elapsed `11061ms`) |
| 7 | `/management/rebalance/rb_q2_2026` | `api_data_failure` | `GET /bff/approvals` | `403` | While primary GET /bff/rebalances/rb_q2_2026 returns HTTP 404 (honest not-found), RebalanceDetail.tsx:66 unconditionally calls bffV1.approvals.list() (GET /bff/approvals) on mount. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), triggering api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126 / FE-CRAWL-FAILED-READ-DETAIL-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/strategies` HTTP `200` in `5937ms`, elapsed `6530ms`) |
| 8 | `/management/evolution/ev_001` | `api_data_failure` | `GET /bff/approvals` | `403` | While primary GET /bff/evolution-programs/ev_001 returns HTTP 404 (honest not-found), EvolutionDetail.tsx:139 unconditionally calls bffV1.approvals.list() (GET /bff/approvals) on mount. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), triggering api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126 / FE-CRAWL-FAILED-READ-DETAIL-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/research-tasks` HTTP `200` in `2329ms`, elapsed `3170ms`) |
| 9 | `/management/deployments/dp_001` | `api_data_failure` | `GET /bff/approvals` | `403` | While primary GET /bff/deployments/dp_001 returns HTTP 404 (honest not-found) and GET /bff/runtimes returns HTTP 200, DeploymentDetail.tsx:51 unconditionally calls bffV1.approvals.list() (GET /bff/approvals) on mount. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), triggering api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126 / FE-CRAWL-FAILED-READ-DETAIL-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/runtimes` HTTP `200` in `923ms`, elapsed `1648ms`) |
| 10 | `/management/governance/ap_301` | `api_data_failure` | `GET /bff/approvals/ap_301` | `403` | GovernanceReview.tsx:45 calls bffV1.approvals.get('ap_301') (GET /bff/approvals/ap_301) alongside GET /bff/audit (HTTP 200). Under identity=viewer, Governance rejects GET /bff/approvals/ap_301 with HTTP 403 ('Approval read role required') before checking fixture ID existence (whereas operator receives HTTP 404 honest not-found). (`MGMT-VIEWER-APPROVALS-READ-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/approvals/ap_301` HTTP `404` in `400ms`, elapsed `901ms`) |
| 11 | `/management/rebalances/rb_q2_2026` | `api_data_failure` | `GET /bff/approvals` | `403` | Legacy plural alias redirects to /management/rebalance/rb_q2_2026 (RebalanceDetail.tsx:66), which fires GET /bff/rebalances/rb_q2_2026 (HTTP 404 honest not-found) and GET /bff/approvals. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), triggering api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126 / FE-CRAWL-FAILED-READ-DETAIL-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/strategies` HTTP `200` in `5722ms`, elapsed `6426ms`) |
| 12 | `/management/strategies/strat-collector:collector-news-rss:news-cna-202611250274-aspx:bb683a5750b5-9ef1eb2f8462` | `api_data_failure` | `GET /bff/approvals` | `403` | Live strategy detail GET /bff/strategies/strat-collector:... returns HTTP 200, and StrategyDetail.tsx:165 also calls bffV1.approvals.list() (GET /bff/approvals) on mount. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), triggering api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/jobs` HTTP `200` in `10902ms`, elapsed `11404ms`) |
| 13 | `/management/capital/hosted-all12-h12-01a11-20261023-9aeb-pool` | `api_data_failure` | `GET /bff/approvals` | `403` | Live capital pool detail GET /bff/capital-pools/hosted-all12-h12-01a11-20261023-9aeb-pool returns HTTP 200; once pool c is loaded, CapitalPoolDetail.tsx:137 loadRelated(c) calls bffV1.approvals.list() (GET /bff/approvals), which returns HTTP 403 under identity=viewer (fixture /management/capital/cp_alpha returned 404 on the pool read so loadRelated did not run there). (`MGMT-VIEWER-APPROVALS-READ-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/strategies` HTTP `200` in `5186ms`, elapsed `6020ms`) |
| 14 | `/management/evolution/evp-c0ce26091e8b443495bfa61e3dac34ff` | `api_data_failure` | `GET /bff/approvals` | `403` | Live evolution detail GET /bff/evolution-programs/evp-c0ce26091e8b443495bfa61e3dac34ff returns HTTP 200, and EvolutionDetail.tsx:139 calls bffV1.approvals.list() (GET /bff/approvals) on mount. Under identity=viewer, GET /bff/approvals returns HTTP 403 ('Approval read role required'), triggering api_data_failure. (`MGMT-VIEWER-APPROVALS-READ-20261126`) | `ok` (`dataPass=True`, slowest `GET /bff/research-tasks` HTTP `200` in `2585ms`, elapsed `3142ms`) |
| 15 | `/management/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` (omitted from `110`-route viewer crawl) | Omitted (`routeCount=110` vs `111`) | `GET /bff/deployments` | `timeout / empty` | During `resolveLiveIdRoutes()` in `check:management-crawl`, `GET /bff/deployments` did not resolve a live deployment ID, so only 10 live-ID routes were appended to the 100 baseline routes (`110` total). note: had it been crawled under `viewer`, `DeploymentDetail.tsx:51` also calls `GET /bff/approvals` (HTTP `403`). | `ok` (`dataPass=True`, slowest `GET /bff/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` HTTP `200` in `1454ms`, elapsed `2156ms`) |
| 16 | `probe:trading-pulse-operator` (in `acceptance-verdict.json`) | `pnl_group_denominator_mismatch`, `pnl_group_scope_mismatch`, `pnl_group_value_mismatch`, `ranking_denominator_mismatch:pnl`, `ranking_observation_coverage_mismatch:pnl` | `GET /bff/management/trading-pulse` | `200` (probe exit `1`) | Operator trading-pulse facts probe (`owner: BFF-TRADING-PULSE-OPERATOR-FACTS-20261122`, fixed by `TRADING-PULSE-PROBE-CURRENCY-SOURCE-20261126`, `19.66s`) detected PnL group denominator/scope/value and ranking PnL coverage mismatches after `#7872` changed BFF `pnl_currency` derivation. | Route `/management/trading-pulse` renders `ok` (`dataPass=True`, slowest `GET /bff/management/trading-pulse` HTTP `200` in `3343ms`, elapsed `6570ms`) |

### Historical Pre-Fix Failure Attributions (Resolved in `8e67d240e034 + 38e5337d1f83`)

- **`/management/evolution-journal`** (Historical Root `45684275970`, `BFF b3f93d448f44 + FE 38e5337d1f83`, `status=crash`, `GET /bff/management/evolution-journal` HTTP `200` in `7341 ms`): emitted integer `target.version` (`6`) on `pool_version` items from `#7832`, crashing `FE 38e5337d1f83` at `target.version.toLowerCase()`. Fixed by `BFF-EVO-JOURNAL-VERSION-STRING-20261126` (PR `#7877`, `8d7ec076e`) and `FE-EVO-JOURNAL-VERSION-GUARD-20261126` (PR `#1101`, `24a9ecc82`); verified passing (`status=ok`, `dataPass=true`) in both Root `45740904149`'s `check:management-crawl` and the post-switch operator full-pass crawl.
- **`/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity`** (Historical Root `45684275970` and Root `45740904149` `check:management-crawl`, `status=datafail`, `GET /bff/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` HTTP `503` `human_inbox_partial_read`): full-inbox fallback scan on a not-found fixture ID returns `503` whenever any contributor times out under concurrent load; returns HTTP `404` honest not-found (`status=ok`, `dataPass=true`) on the quiescent post-switch pair.

## 6. Per-Route Timing Crawl & Slowest Read Table (All 111 Crawled Routes — Post-Switch Full Pass on Root `45740904149`)

| # | Route | Kind | Post-Switch (`8e67d240e034`) Status / Elapsed | Slowest Route Read (or Shell Fallback) | HTTP | Start..Finish (ms) | Read (ms) | Pre-Switch Crawl C (`8e67d240e034`) Read (ms) | Historical Crawl A (`b3f93d448f44`) Status / Slowest Read (ms) |
|---:|---|---|---|---|---:|---:|---:|---:|---|
| 1 | `/management/performance` | `nav` | `ok` (3149ms) | `GET /bff/management/portfolio-book/holdings` | 200 | 1690..3098 | 1408 | 3128 | `ok` (`GET /bff/management/portfolio-book/holdings` 200, 4681ms) |
| 2 | `/management/performance?tab=attribution` | `detail-or-alias` | `ok` (5622ms) | `GET /bff/management/persona-fleet` | 200 | 577..5569 | 4992 | 3614 | `ok` (`GET /bff/management/performance-attribution` 200, 4979ms) |
| 3 | `/management/performance?tab=shadow` | `detail-or-alias` | `ok` (636ms) | `GET /bff/me` | 200 | 67..472 | 405 | 279 | `ok` (`GET /bff/me` 200, 548ms) |
| 4 | `/management/performance?tab=shadow&decision=dec_001` | `detail-or-alias` | `ok` (1341ms) | `GET /bff/management/attribution/shadow/dec_001` | 404 | 687..1318 | 631 | 1869 | `ok` (`GET /bff/management/attribution/shadow/dec_001` 404, 1242ms) |
| 5 | `/management/rankings` | `nav` | `ok` (4786ms) | `GET /bff/management/quarterly-ranking/recommendations` | 200 | 452..4731 | 4279 | 4546 | `ok` (`GET /bff/management/quarterly-ranking/recommendations` 200, 6465ms) |
| 6 | `/management/governance-decisions` | `nav` | `ok` (1565ms) | `GET /bff/management/human-inbox` | 200 | 504..1508 | 1004 | 934 | `ok` (`GET /bff/management/human-inbox` 200, 2758ms) |
| 7 | `/management/cockpit` | `nav` | `ok` (3647ms) | `GET /bff/management/cockpit` | 200 | 467..3582 | 3115 | 4531 | `ok` (`GET /bff/management/quarterly-ranking` 200, 8701ms) |
| 8 | `/management/trade-journeys` | `nav` | `ok` (4653ms) | `GET /bff/management/trade-journeys` | 200 | 479..3550 | 3071 | 1846 | `ok` (`GET /bff/management/trade-journeys` 200, 10699ms) |
| 9 | `/management/persona-fleet` | `nav` | `ok` (3133ms) | `GET /bff/management/persona-fleet` | 200 | 484..3061 | 2577 | 1157 | `ok` (`GET /bff/management/persona-fleet` 200, 3955ms) |
| 10 | `/management/human-inbox` | `nav` | `ok` (1908ms) | `GET /bff/management/human-inbox` | 200 | 570..1821 | 1251 | 1053 | `ok` (`GET /bff/management/human-inbox` 200, 1075ms) |
| 11 | `/management/trading-pulse` | `nav` | `ok` (6570ms) | `GET /bff/management/trading-pulse` | 200 | 579..3922 | 3343 | 8779 | `ok` (`GET /bff/management/trading-pulse` 200, 11061ms) |
| 12 | `/management/evolution-journal` | `nav` | `ok` (5053ms) | `GET /bff/management/evolution-journal` | 200 | 523..5007 | 4484 | 4402 | `crash` (`GET /bff/management/evolution-journal` 200, 7341ms) |
| 13 | `/management/evidence` | `nav` | `ok` (910ms) | `GET /bff/management/evidence` | 200 | 391..814 | 423 | 369 | `ok` (`GET /bff/management/evidence` 200, 767ms) |
| 14 | `/management/persona-intent` | `nav` | `ok` (3377ms) | `GET /bff/management/persona-intent` | 200 | 557..3317 | 2760 | 1811 | `ok` (`GET /bff/management/persona-intent` 200, 2106ms) |
| 15 | `/management/portfolio-book` | `detail-or-alias` | `ok` (1633ms) | `GET /bff/management/portfolio-book/holdings` | 200 | 955..1609 | 654 | 437 | `ok` (`GET /bff/management/portfolio-book/holdings` 200, 1531ms) |
| 16 | `/management/persona-league` | `detail-or-alias` | `ok` (3563ms) | `GET /bff/management/quarterly-ranking/recommendations` | 200 | 467..3497 | 3030 | 8674 | `ok` (`GET /bff/management/quarterly-ranking/recommendations` 200, 6816ms) |
| 17 | `/management/quarterly-ranking` | `detail-or-alias` | `ok` (2896ms) | `GET /bff/management/quarterly-ranking/recommendations` | 200 | 493..2839 | 2346 | 3365 | `ok` (`GET /bff/management/quarterly-ranking/recommendations` 200, 2737ms) |
| 18 | `/management/performance-attribution` | `detail-or-alias` | `ok` (3946ms) | `GET /bff/management/performance-attribution` | 200 | 1075..3911 | 2836 | 3191 | `ok` (`GET /bff/management/performance-attribution` 200, 4634ms) |
| 19 | `/management/readiness/ep5` | `nav` | `ok` (1131ms) | `GET /bff/management/readiness/ep5` | 200 | 445..1077 | 632 | 760 | `ok` (`GET /bff/management/readiness/ep5` 200, 634ms) |
| 20 | `/management/readiness/broker-live` | `nav` | `ok` (1238ms) | `GET /bff/management/readiness/broker-live` | 200 | 878..1175 | 297 | 545 | `ok` (`GET /bff/management/readiness/broker-live` 200, 409ms) |
| 21 | `/management/readiness/capital-binding-live` | `nav` | `ok` (2302ms) | `GET /bff/management/human-inbox` | 200 | 560..2245 | 1685 | 1511 | `ok` (`GET /bff/management/human-inbox` 200, 1153ms) |
| 22 | `/management/readiness/bff-ha` | `nav` | `ok` (1168ms) | `GET /bff/management/readiness/bff-ha` | 200 | 444..1124 | 680 | 477 | `ok` (`GET /bff/management/readiness/bff-ha` 200, 868ms) |
| 23 | `/management/readiness/strict-publish` | `nav` | `ok` (739ms) | `GET /bff/management/readiness/strict-publish` | 200 | 383..666 | 283 | 699 | `ok` (`GET /bff/management/readiness/strict-publish` 200, 660ms) |
| 24 | `/management/strategies` | `nav` | `ok` (5853ms) | `GET /bff/strategies` | 200 | 552..5822 | 5270 | 5327 | `ok` (`GET /bff/strategies` 200, 9110ms) |
| 25 | `/management/alpha-factory` | `nav` | `ok` (9592ms) | `GET /bff/alpha-factory` | 200 | 718..9455 | 8737 | 12524 | `ok` (`GET /bff/alpha-factory` 200, 7487ms) |
| 26 | `/management/personas` | `nav` | `ok` (4107ms) | `GET /bff/personas` | 200 | 473..3925 | 3452 | 7379 | `ok` (`GET /bff/personas` 200, 3759ms) |
| 27 | `/management/capital` | `detail-or-alias` | `ok` (2705ms) | `GET /bff/management/portfolio-book/exposure` | 200 | 615..2641 | 2026 | 4563 | `ok` (`GET /bff/management/portfolio-book/exposure` 200, 1224ms) |
| 28 | `/management/ranking` | `detail-or-alias` | `ok` (1173ms) | `GET /bff/ranking-formulas` | 200 | 790..1156 | 366 | 1495 | `ok` (`GET /bff/ranking-formulas` 200, 338ms) |
| 29 | `/management/rebalance` | `detail-or-alias` | `ok` (9150ms) | `GET /bff/management/persona-fleet` | 200 | 588..9100 | 8512 | 6001 | `ok` (`GET /bff/management/persona-fleet` 200, 1802ms) |
| 30 | `/management/evolution` | `nav` | `ok` (2004ms) | `GET /bff/management/evolution-qualification` | 200 | 583..1965 | 1382 | 4915 | `ok` (`GET /bff/management/evolution-qualification` 200, 1931ms) |
| 31 | `/management/meetings` | `nav` | `ok` (1936ms) | `GET /bff/management/meetings` | 200 | 948..1878 | 930 | 3026 | `ok` (`GET /bff/management/meetings` 200, 1726ms) |
| 32 | `/management/experiments` | `nav` | `ok` (3109ms) | `GET /bff/research-tasks` | 200 | 581..3072 | 2491 | 15358 | `ok` (`GET /bff/research-tasks` 200, 3206ms) |
| 33 | `/management/artifacts` | `nav` | `ok` (6057ms) | `GET /bff/artifacts` | 200 | 602..2439 | 1837 | 5153 | `ok` (`GET /bff/artifacts` 200, 2775ms) |
| 34 | `/management/lineage` | `nav` | `ok` (3787ms) | `GET /bff/lineage` | 200 | 817..3670 | 2853 | 6074 | `ok` (`GET /bff/lineage` 200, 3966ms) |
| 35 | `/management/loops` | `nav` | `ok` (1142ms) | `GET /bff/v5/loop-health` | 200 | 387..970 | 583 | 1390 | `ok` (`GET /bff/v5/loop-runs` 200, 1460ms) |
| 36 | `/management/deployments` | `nav` | `ok` (3673ms) | `GET /bff/deployments` | 200 | 465..3346 | 2881 | 1341 | `ok` (`GET /bff/deployments` 200, 2116ms) |
| 37 | `/management/runtimes` | `nav` | `ok` (2519ms) | `GET /bff/management/persona-fleet` | 200 | 659..2150 | 1491 | 7654 | `ok` (`GET /bff/management/persona-fleet` 200, 2372ms) |
| 38 | `/management/risk` | `nav` | `ok` (8775ms) | `GET /bff/strategies` | 200 | 525..8713 | 8188 | 8304 | `ok` (`GET /bff/strategies` 200, 11004ms) |
| 39 | `/management/incidents` | `nav` | `ok` (2453ms) | `GET /bff/incidents` | 200 | 563..2389 | 1826 | 2189 | `ok` (`GET /bff/incidents` 200, 3742ms) |
| 40 | `/management/jobs` | `nav` | `ok` (8076ms) | `GET /bff/jobs` | 200 | 447..8025 | 7578 | 7644 | `ok` (`GET /bff/jobs` 200, 9033ms) |
| 41 | `/management/alerts` | `nav` | `ok` (2236ms) | `GET /bff/alerts` | 200 | 452..2215 | 1763 | 1512 | `ok` (`GET /bff/alerts` 200, 1872ms) |
| 42 | `/management/approvals` | `nav` | `ok` (1149ms) | `GET /bff/approvals` | 200 | 731..1108 | 377 | 467 | `ok` (`GET /bff/approvals` 200, 521ms) |
| 43 | `/management/governance` | `nav` | `ok` (960ms) | `GET /bff/approvals` | 200 | 390..922 | 532 | 478 | `ok` (`GET /bff/approvals` 200, 478ms) |
| 44 | `/management/governance/policies` | `nav` | `ok` (2354ms) | `GET /bff/personas` | 200 | 461..2317 | 1856 | 1414 | `ok` (`GET /bff/personas` 200, 3644ms) |
| 45 | `/management/governance/permissions` | `nav` | `ok` (664ms) | `GET /bff/management/permissions` | 200 | 416..631 | 215 | 436 | `ok` (`GET /bff/management/permissions` 200, 887ms) |
| 46 | `/management/governance/memory` | `nav` | `ok` (3096ms) | `GET /bff/personas` | 200 | 758..3033 | 2275 | 2418 | `ok` (`GET /bff/personas` 200, 2687ms) |
| 47 | `/management/governance/consult` | `nav` | `ok` (2687ms) | `GET /bff/personas` | 200 | 887..2605 | 1718 | 1640 | `ok` (`GET /bff/personas` 200, 2104ms) |
| 48 | `/management/knowledge` | `nav` | `ok` (798ms) | `GET /bff/knowledge` | 200 | 486..763 | 277 | 309 | `ok` (`GET /bff/knowledge` 200, 431ms) |
| 49 | `/management/postmortems` | `nav` | `ok` (1913ms) | `GET /api/v1/postmortems` | 200 | 656..1816 | 1160 | 1253 | `ok` (`GET /api/v1/postmortems` 200, 1904ms) |
| 50 | `/management/tools` | `nav` | `ok` (986ms) | `GET /bff/tools` | 200 | 453..949 | 496 | 525 | `ok` (`GET /bff/tools` 200, 626ms) |
| 51 | `/management/mcp` | `nav` | `ok` (1139ms) | `GET /bff/mcp-servers` | 200 | 520..1110 | 590 | 999 | `ok` (`GET /bff/mcp-servers` 200, 370ms) |
| 52 | `/management/skills` | `nav` | `ok` (1349ms) | `GET /bff/skills` | 200 | 820..1295 | 475 | 621 | `ok` (`GET /bff/skills` 200, 505ms) |
| 53 | `/management/workflows` | `nav` | `ok` (927ms) | `GET /bff/workflows` | 200 | 542..888 | 346 | 351 | `ok` (`GET /bff/workflows` 200, 568ms) |
| 54 | `/management/hooks` | `nav` | `ok` (1059ms) | `GET /bff/hooks` | 200 | 530..1006 | 476 | 638 | `ok` (`GET /bff/hooks` 200, 363ms) |
| 55 | `/management/channels` | `nav` | `ok` (1246ms) | `GET /bff/channels` | 200 | 827..1207 | 380 | 465 | `ok` (`GET /bff/channels` 200, 340ms) |
| 56 | `/management/llm-provider-auth` | `nav` | `ok` (1151ms) | `GET /bff/assistant/providers/usage-summary` | 200 | 361..1112 | 751 | 856 | `ok` (`GET /bff/assistant/providers/usage-summary` 200, 2032ms) |
| 57 | `/management/data-sources` | `nav` | `ok` (7401ms) | `GET /bff/agora/operational-readiness` | 200 | 496..7325 | 6829 | 5708 | `ok` (`GET /bff/agora/operational-readiness` 200, 8806ms) |
| 58 | `/management/audit` | `nav` | `ok` (1332ms) | `GET /bff/audit` | 200 | 607..1267 | 660 | 288 | `ok` (`GET /bff/audit` 200, 584ms) |
| 59 | `/management/settings` | `nav` | `ok` (515ms) | `GET /bff/auth/readiness` | 200 | 68..366 | 298 | 276 | `ok` (`GET /bff/auth/readiness` 200, 708ms) |
| 60 | `/management/loops/execution` | `detail-or-alias` | `ok` (4563ms) | `GET /bff/v5/execution/persona-health` | 200 | 808..4379 | 3571 | 3278 | `ok` (`GET /bff/v5/execution/persona-health` 200, 6231ms) |
| 61 | `/management/loops/optimization` | `detail-or-alias` | `ok` (1026ms) | `GET /bff/v5/loop-runs` | 200 | 566..965 | 399 | 425 | `ok` (`GET /bff/v5/loop-runs` 200, 2020ms) |
| 62 | `/management/loops/research` | `detail-or-alias` | `ok` (4200ms) | `GET /bff/management/persona-fleet` | 200 | 461..4148 | 3687 | 7269 | `ok` (`GET /bff/management/persona-fleet` 200, 1842ms) |
| 63 | `/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` | `detail-or-alias` | `ok` (2105ms) | `GET /bff/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` | 404 | 526..2082 | 1556 | 1028 | `datafail` (`GET /bff/management/human-inbox/readiness_blocker%3Apersona%3Apersona-tw-equity` 503, 3893ms) |
| 64 | `/management/evidence/evref-demo-readiness-001` | `detail-or-alias` | `ok` (1281ms) | `GET /bff/management/evidence/evref-demo-readiness-001` | 404 | 623..1233 | 610 | 398 | `ok` (`GET /bff/management/evidence/evref-demo-readiness-001` 404, 2948ms) |
| 65 | `/management/evidence?ref_id=evref-demo-readiness-001` | `detail-or-alias` | `ok` (763ms) | `GET /bff/management/evidence/evref-demo-readiness-001` | 404 | 399..694 | 295 | 358 | `ok` (`GET /bff/management/evidence/evref-demo-readiness-001` 404, 914ms) |
| 66 | `/management/persona-intent/trace-001` | `detail-or-alias` | `ok` (1998ms) | `GET /bff/management/persona-intent` | 200 | 500..1953 | 1453 | 2225 | `ok` (`GET /bff/management/persona-intent` 200, 2072ms) |
| 67 | `/management/strategies/stg_001` | `detail-or-alias` | `ok` (11061ms) | `GET /bff/jobs` | 200 | 413..11036 | 10623 | 13244 | `ok` (`GET /bff/jobs` 200, 14084ms) |
| 68 | `/management/personas/per_quant` | `detail-or-alias` | `ok` (6301ms) | `GET /bff/strategies` | 200 | 474..6256 | 5782 | 6428 | `ok` (`GET /bff/strategies` 200, 7741ms) |
| 69 | `/management/personas/per_quant/onboarding` | `detail-or-alias` | `ok` (1007ms) | `GET /bff/personas/per_quant` | 404 | 372..979 | 607 | 748 | `ok` (`GET /bff/personas/per_quant` 404, 741ms) |
| 70 | `/management/capital/cp_alpha` | `detail-or-alias` | `ok` (2067ms) | `GET /bff/management/persona-fleet` | 200 | 885..2032 | 1147 | 1072 | `ok` (`GET /bff/management/persona-fleet` 200, 1990ms) |
| 71 | `/management/ranking/formulas` | `detail-or-alias` | `ok` (937ms) | `GET /bff/ranking-formulas` | 200 | 507..900 | 393 | 235 | `ok` (`GET /bff/ranking-formulas` 200, 1280ms) |
| 72 | `/management/ranking/formulas/rf_001` | `detail-or-alias` | `ok` (1245ms) | `GET /bff/audit` | 200 | 811..1189 | 378 | 383 | `ok` (`GET /bff/audit` 200, 805ms) |
| 73 | `/management/rebalance/rb_q2_2026` | `detail-or-alias` | `ok` (6530ms) | `GET /bff/strategies` | 200 | 555..6492 | 5937 | 6914 | `ok` (`GET /bff/strategies` 200, 6836ms) |
| 74 | `/management/evolution/ev_001` | `detail-or-alias` | `ok` (3170ms) | `GET /bff/research-tasks` | 200 | 803..3132 | 2329 | 2977 | `ok` (`GET /bff/research-tasks` 200, 2908ms) |
| 75 | `/management/meetings/mtg_001` | `detail-or-alias` | `ok` (893ms) | `GET /bff/agora/capabilities` | 200 | 480..863 | 383 | 657 | `ok` (`GET /bff/management/meetings/mtg_001` 404, 911ms) |
| 76 | `/management/experiments/rx_201` | `detail-or-alias` | `ok` (773ms) | `GET /bff/research-tasks/rx_201` | 404 | 412..730 | 318 | 352 | `ok` (`GET /bff/research-tasks/rx_201` 404, 422ms) |
| 77 | `/management/artifacts/art_stg001_v320` | `detail-or-alias` | `ok` (4302ms) | `GET /bff/deployments` | 200 | 521..4047 | 3526 | 2424 | `ok` (`GET /bff/deployments` 200, 3080ms) |
| 78 | `/management/deployments/dp_001` | `detail-or-alias` | `ok` (1648ms) | `GET /bff/runtimes` | 200 | 578..1501 | 923 | 1175 | `ok` (`GET /bff/runtimes` 200, 1429ms) |
| 79 | `/management/incidents/in_021` | `detail-or-alias` | `ok` (6821ms) | `GET /bff/strategies` | 200 | 540..6782 | 6242 | 6329 | `ok` (`GET /bff/strategies` 200, 7071ms) |
| 80 | `/management/governance/ap_301` | `detail-or-alias` | `ok` (901ms) | `GET /bff/approvals/ap_301` | 404 | 461..861 | 400 | 434 | `ok` (`GET /bff/approvals/ap_301` 404, 916ms) |
| 81 | `/management/governance/policies/rp_quant_v2` | `detail-or-alias` | `ok` (2499ms) | `GET /bff/personas` | 200 | 532..2472 | 1940 | 2144 | `ok` (`GET /bff/personas` 200, 2747ms) |
| 82 | `/management/tools/tl_market_data` | `detail-or-alias` | `ok` (897ms) | `GET /bff/audit` | 200 | 573..874 | 301 | 727 | `ok` (`GET /bff/audit` 200, 443ms) |
| 83 | `/management/mcp/mcp_alpha` | `detail-or-alias` | `ok` (2260ms) | `GET /bff/mcp-tools` | 200 | 510..2218 | 1708 | 629 | `ok` (`GET /bff/mcp-tools` 200, 323ms) |
| 84 | `/management/mcp-tools/mt_001` | `detail-or-alias` | `ok` (1710ms) | `GET /bff/mcp-tools/mt_001` | 404 | 798..1693 | 895 | 910 | `ok` (`GET /bff/mcp-tools/mt_001` 404, 406ms) |
| 85 | `/management/skills/sk_macro_brief` | `detail-or-alias` | `ok` (3286ms) | `GET /bff/personas` | 200 | 506..3208 | 2702 | 2301 | `ok` (`GET /bff/personas` 200, 3551ms) |
| 86 | `/management/channels/ch_slack_alerts` | `detail-or-alias` | `ok` (1083ms) | `GET /bff/audit` | 200 | 639..1043 | 404 | 452 | `ok` (`GET /bff/audit` 200, 715ms) |
| 87 | `/management/control-room` | `detail-or-alias` | `ok` (7337ms) | `GET /bff/management/quarterly-ranking` | 200 | 462..7291 | 6829 | 7376 | `ok` (`GET /bff/management/quarterly-ranking` 200, 5160ms) |
| 88 | `/management/one-ring` | `detail-or-alias` | `ok` (5437ms) | `GET /bff/management/quarterly-ranking` | 200 | 1051..5407 | 4356 | 3365 | `ok` (`GET /bff/management/quarterly-ranking` 200, 4548ms) |
| 89 | `/management/overview` | `detail-or-alias` | `ok` (15445ms) | `GET /bff/management/persona-league/rankings` | 200 | 620..15372 | 14752 | 10226 | `ok` (`GET /bff/management/quarterly-ranking` 200, 10561ms) |
| 90 | `/management/command-center` | `detail-or-alias` | `ok` (11288ms) | `GET /bff/management/quarterly-ranking` | 200 | 995..11230 | 10235 | 6650 | `ok` (`GET /bff/management/quarterly-ranking` 200, 4980ms) |
| 91 | `/management/risk-center` | `detail-or-alias` | `ok` (11398ms) | `GET /bff/strategies` | 200 | 1360..11385 | 10025 | 9826 | `ok` (`GET /bff/strategies` 200, 8676ms) |
| 92 | `/management/capital-pools` | `detail-or-alias` | `ok` (7977ms) | `GET /bff/management/human-inbox` | 200 | 1167..7919 | 6752 | 2455 | `ok` (`GET /bff/management/persona-fleet` 200, 5972ms) |
| 93 | `/management/ranking-formulas` | `detail-or-alias` | `ok` (6285ms) | `GET /bff/ranking-formulas` | 200 | 652..6265 | 5613 | 520 | `ok` (`GET /bff/ranking-formulas` 200, 245ms) |
| 94 | `/management/rebalances` | `detail-or-alias` | `ok` (5500ms) | `GET /bff/management/persona-fleet` | 200 | 1072..5480 | 4408 | 1536 | `ok` (`GET /bff/management/human-inbox` 200, 1156ms) |
| 95 | `/management/research` | `detail-or-alias` | `ok` (5233ms) | `GET /bff/research-tasks` | 200 | 1773..5190 | 3417 | 1788 | `ok` (`GET /bff/research-tasks` 200, 2166ms) |
| 96 | `/management/deployment` | `detail-or-alias` | `ok` (6227ms) | `GET /bff/deployments` | 200 | 601..5923 | 5322 | 1477 | `ok` (`GET /bff/deployments` 200, 2477ms) |
| 97 | `/management/capital-pools/cp_alpha` | `detail-or-alias` | `ok` (7739ms) | `GET /bff/management/persona-fleet` | 200 | 3220..7666 | 4446 | 1690 | `ok` (`GET /bff/management/persona-fleet` 200, 1326ms) |
| 98 | `/management/ranking-formulas/rf_001` | `detail-or-alias` | `ok` (1609ms) | `GET /bff/audit` | 200 | 543..1581 | 1038 | 503 | `ok` (`GET /bff/audit` 200, 298ms) |
| 99 | `/management/rebalances/rb_q2_2026` | `detail-or-alias` | `ok` (6426ms) | `GET /bff/strategies` | 200 | 679..6401 | 5722 | 6943 | `ok` (`GET /bff/strategies` 200, 6408ms) |
| 100 | `/management/research/rx_201` | `detail-or-alias` | `ok` (794ms) | `GET /bff/research-tasks/rx_201` | 404 | 472..770 | 298 | 530 | `ok` (`GET /bff/research-tasks/rx_201` 404, 406ms) |
| 101 | `/management/strategies/strat-collector:collector-news-rss:news-cna-202611250274-aspx:bb683a5750b5-9ef1eb2f8462` | `live-id-detail` | `ok` (11404ms) | `GET /bff/jobs` | 200 | 440..11342 | 10902 | 12556 | `ok` (`GET /bff/jobs` 200, 18193ms) |
| 102 | `/management/personas/persona-d57f6d76254c20418a9e` | `live-id-detail` | `ok` (7399ms) | `GET /bff/strategies` | 200 | 436..7338 | 6902 | 7335 | `ok` (`GET /bff/strategies` 200, 7982ms) |
| 103 | `/management/capital/hosted-all12-h12-01a11-20261023-9aeb-pool` | `live-id-detail` | `ok` (6020ms) | `GET /bff/strategies` | 200 | 789..5975 | 5186 | 9571 | `ok` (`GET /bff/strategies` 200, 6287ms) |
| 104 | `/management/ranking/formulas/pm12-quarterly-ranking-formula` | `live-id-detail` | `ok` (890ms) | `GET /bff/ranking-formulas/pm12-quarterly-ranking-formula` | 200 | 591..863 | 272 | 446 | `ok` (`GET /bff/audit` 200, 833ms) |
| 105 | `/management/evolution/evp-c0ce26091e8b443495bfa61e3dac34ff` | `live-id-detail` | `ok` (3142ms) | `GET /bff/research-tasks` | 200 | 528..3113 | 2585 | 2464 | `ok` (`GET /bff/research-tasks` 200, 1717ms) |
| 106 | `/management/meetings/mtg-492d824b116f9ace` | `live-id-detail` | `ok` (1384ms) | `GET /bff/management/meetings/mtg-492d824b116f9ace` | 200 | 539..1327 | 788 | 808 | `ok` (`GET /bff/management/meetings/mtg-492d824b116f9ace` 200, 539ms) |
| 107 | `/management/experiments/rtask-20261125-014` | `live-id-detail` | `ok` (4664ms) | `GET /bff/management/persona-fleet` | 200 | 2274..4616 | 2342 | 1398 | `ok` (`GET /bff/management/persona-fleet` 200, 1086ms) |
| 108 | `/management/artifacts/artifact-persona-pool-039ad01f8bcd2b4aa466-v2` | `live-id-detail` | `ok` (8109ms) | `GET /bff/deployments` | 200 | 592..7895 | 7303 | 2047 | `ok` (`GET /bff/artifacts/artifact-persona-pool-039ad01f8bcd2b4aa466-v2` 200, 2527ms) |
| 109 | `/management/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` | `live-id-detail` | `ok` (2156ms) | `GET /bff/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` | 200 | 648..2102 | 1454 | 1589 | `ok` (`GET /bff/deployments/plan-persona-pool-039ad01f8bcd2b4aa466-v2` 200, 1384ms) |
| 110 | `/management/incidents/infra-bff-1effce744d4b292b60e1cbc4` | `live-id-detail` | `ok` (8239ms) | `GET /bff/strategies` | 200 | 482..8215 | 7733 | 6046 | `ok` (`GET /bff/strategies` 200, 6799ms) |
| 111 | `/management/channels/approval` | `live-id-detail` | `ok` (1085ms) | `GET /bff/audit` | 200 | 602..1022 | 420 | 484 | `ok` (`GET /bff/audit` 200, 695ms) |
