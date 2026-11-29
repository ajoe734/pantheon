# MGMT-GATE-FULL-PASS-HOSTED-ACCEPTANCE-20261114

The original three management acceptance criteria have evidence for independent
review in **PR #7892**. AC1 is the official Root management step; AC2 is the
coordinator's later hosted timing rerun on its own exact pair. These are separate
observations. The whole release is **deployed, not accepted** for Root
46231017180 and Root 46254438802; both official verdicts failed discovery.
Neither a green job nor a controller/manifest `accepted` label substitutes for
that verdict. No approval, merge, load acceptance or business-write acceptance
is claimed by this evidence update.

| Criterion | Evidence |
|---|---|
| AC1: Root containing all fixes passes management | [Root 46231017180](https://github.com/ajoe734/pantheon/actions/runs/46231017180), official [artifact 15301042675](https://github.com/ajoe734/pantheon/actions/runs/46231017180/artifacts/15301042675): `check:management-crawl=passed`, exit 0, **111/111 routes**, `failedRoutes=[]`, every route `ok` and `dataPass=true`. All eight declared prerequisite merges are ancestors of their served commits. |
| AC2: hosted per-request timing rerun | Coordinator's normal-login crawl, **115/115 routes**, exit 0, no failed routes, `result.pass=true`, `overall=warn`, **12:42:23.203Z–12:48:31.144Z on 2026-11-29**. Public FE manifest and `/bff/version` agree before and after; exact newer pair below. `evidence.json.route_timings` records every route and its slowest completed attributed GET, status, start/finish offsets and duration. |
| AC3: remaining failures attributed before new tasks | No remaining management route failure in either cited crawl; no new task opened. Historical failures and existing owning chains remain linked below. |

AC1's pair was BFF `787c4b1cc33a4758ea4d9ca96ebe897d19c55377` and
FE `4152839957ff782fe095fe9e10d307129bbf122b`, pair ID
`616f35a35d650baf1d255c9e86b67931f02ccc4580ab5fa714a4dfefabd22e5c`.
The FE switch was 07:38:58.160Z; official crawl artifact initialized at
07:48:45Z; verdict generated at 07:54:21Z. Its crawl identity was viewer,
`nonGetRequests=[]`, `crawlOverall=warn`, transport errors `[]` with seven
requests terminated before send. The verdict failed only the executed
`probe:discovery-pipeline`; skipped probes remain skipped. Official route
summaries contain no successful-request timings; `seconds=334.97` measures the
whole process. These summaries alone never satisfied AC2.

The newer **Root 46254438802 official verdict** is now retained in [artifact 15311960999](https://github.com/ajoe734/pantheon/actions/runs/46254438802/artifacts/15311960999):
`check:management-crawl=passed`, exit 0, **111/111**, no failed routes, every
route `dataPass=true`, on the **same pair as AC2**. Crawl initialized at
12:52:20Z; verdict generated at **12:58:48Z**. Its overall acceptance is
`failed` solely on discovery (`hypothesis_cards`, `template_search`,
`gate_attempts`); template-search cites an **08:02:19Z** attempt. Skipped probes
remain skipped. Exact archive/file digests and identity are in
`evidence.json.official_root_46254438802_verdict`. This also independently
satisfies AC1; the original Root 46231017180 proof remains retained.

The AC2 crawl targeted `https://app.dev.mvl-cap.tw` and
`https://api.dev.mvl-cap.tw`, after [Root 46254438802](https://github.com/ajoe734/pantheon/actions/runs/46254438802)
switched the following pair:

- BFF: `1b49ad7b39773d4ffd35f30655384a8200b218b7`.
- FE: `4152839957ff782fe095fe9e10d307129bbf122b`.
- Pair ID: `5d7faffac74697c445d379695234d0a885714c8b6fa2644776b3331869a35d99`.
- Candidate: `f79c1446fe05469f466dbef92e5df818a910d6acee63e76ba780fc74fd77d88f`.
- Bookends: **12:42:21.297Z / 12:48:31.144Z**, exact pair unchanged.
- [Controller artifact 15310708924](https://github.com/ajoe734/pantheon/actions/runs/46254438802/artifacts/15310708924)
  independently agrees with both commits and pair; controller finished
  **12:39:49.132242Z**. Controller `outcome=accepted` proves its switch only.

The coordinator used the existing authorized **admintest normal UI login**,
which issued a genuine HttpOnly access cookie; the existing pinned crawler
reused its signed token only in process memory. The worker inspected the
retained evidence and did not repeat login or crawl. No fixture, provider,
synthetic valid principal or product-data write supplied this proof. The
crawler's invalid-session negative GET tests remain ordinary fail-closed RBAC
checks: `/bff/me` 200 for the authorized session; both negative checks 401.

**Two non-GET requests remain in the raw report**: `POST /bff/auth/refresh` on
`/management/performance?tab=shadow&decision=dec_001` and
`/management/loops/execution`. They are normal session refreshes; there were no
other non-GET records and no business/CTA writes. Do not describe the complete
network trace as GET-only. CTA clicking was disabled. The served operator-live
manifest has `VITE_BFF_REAL_WRITES=true`; this crawl makes no claim about safe
write defaults or authorized live business actions.

For each route, timings select the maximum `finishedAtMs-startedAtMs` across
**attributed completed GETs**, including shell/auth reads. `startMs` and
`finishMs` are relative to that route's `startedAt`. Pending reads remain
unmeasured; streaming reads are excluded from the unfinished nonstream count.
The full JSON retains all request events. Slowest completed read:
`GET /bff/personas?page_size=200` **14,390 ms**, HTTP 200, on
`/management/lineage?root=strategy-persona-a81b4fd15944698341aa`.
Route elapsed time was 15,567 ms. No latency target is inferred from this pass.

Raw evidence directory (on the shared development host):
`/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/chatbox-01a2203a-20261129/timing-post-switch-normal-session/`.
The full JSON SHA-256 is
`12b578a33f42afe8c4a7569c3b24d417c7be8e36768a09998c712787e02a5622`;
`route-slowest-reads.csv` SHA-256 is
`3e80fa5e4ca0406655958b89b14e1edf77c3699150be40a69afa986b15643eee`.
`evidence.json.evidence_files` binds sizes and digests for execution, terminal
exit, both bookends, full JSON, CSV and timing summary. The crawler's exact git
blob at FE `4152839957ff` matches SHA-256
`192d5ca88825b43e5d477b40621bac4b269aec1bea7dc5fe7847f5413b5451a7`.

Residual findings are retained in `evidence.json.residual_findings_outside_scope`:

- Discovery remains with `DISCOVERY-W2-HOSTED-ACCEPTANCE-20261110` /
  `DISCOVERY-PIPELINE-ACCEPTANCE-PROBE-20261125` (RC2 existing chain).
  Root 46231017180 failed `hypothesis_cards`, `template_search`, `gate_attempts`;
  template-search cites a historical 00:55:28Z attempt.
- Coordinator's 09:53:26Z stack sample observed 58 expected services at exact
  images without restart deltas, but `paper-fleet-reconciler` unhealthy (SPY
  timeout). Existing `PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112` and
  release/paper/market-data owners retain it. No fresh all-service-health claim.
- AC2 retains the **missing MGMT-LOAD-006/007 manifest** and advisory source-scan
  warning (**25/38 ungoverned `toast.success`**, `strict=false`). They remain
  outside this original read-crawl acceptance; no load or write closure claimed.
- RC1 WP1.2: official summary transport drops successful request timings and
  deletes the temporary raw report. The retained coordinator report supplies
  AC2; this task changes no workflow or crawler.

Historical evidence is preserved by immutable [acceptance record](https://github.com/ajoe734/pantheon/blob/c80db914553d6d32516a58656e8079626efe0e06/docs/deployment/evidence/MGMT-GATE-FULL-PASS-HOSTED-ACCEPTANCE-20261114/acceptance.md)
and [JSON snapshot](https://github.com/ajoe734/pantheon/blob/c80db914553d6d32516a58656e8079626efe0e06/docs/deployment/evidence/MGMT-GATE-FULL-PASS-HOSTED-ACCEPTANCE-20261114/evidence.json),
with exact file digests in `evidence.json.historical_evidence`. These retain
Root 45684275970's evolution-journal crash, Root 45740904149's **14 official
management failures** and named requests/owners, its separate 111-route operator
pass, all Nov26 route timings, and the rejected localhost preview from FE gate
46234938906. Historical timing is never relabelled as timing for either Nov29
pair. Compact summaries repair the existing evidence diff-budget failure
without weakening the 400-added-line cap.

Verification: fresh download and SHA-256 validation of official AC1 files;
parse every official route; recompute all 115 AC2 slowest reads from raw events
and compare CSV; verify before/after manifest and BFF version plus independent
controller; check eight prerequisite ancestries on both pairs; hash exact FE
crawler blob; parse evidence JSON; `git diff --check`; existing `diff_budget.py`.
No recurring job or product writer is added: cadence one-shot, count two scoped
versioned evidence files, runtime daily growth 0, cap 400 added lines per file;
worker `/tmp` downloads are disposable after review. Assigned reviewer remains
Codex2; no reviewer-family capacity exception or independent approval is asserted.
