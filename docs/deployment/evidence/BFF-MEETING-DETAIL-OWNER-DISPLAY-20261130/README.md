# BFF-MEETING-DETAIL-OWNER-DISPLAY-20261130 review and acceptance

Owner: Codex2. Independent reviewer: Antigravity2.
Root cause: RC6 WP6.2, continuation of #7675; incident #8107.

The detail shaper deliberately puts lifecycle status at `status` and
`data.status`; successful source reads use `meta.status = ok`. The name
annotator previously required `status = ok`, so real open/closed details were
never annotated. It now uses read availability, preserving lifecycle and source
status. Gate-panel details use the same contract.

The existing request-scoped DisplayNameResolver supplies names. No new resolver,
frontend directory read, store, credentials, recurring job, emitter or persistent
runtime writer is introduced. Production storage/cadence/growth/cap/cleanup:
not applicable. Directory cost remains at most one shared read per request.

Anonymous round positions and persona action/capability snapshots remove actor
ids and stale names recursively, including nested upstream metadata. Operators
retain the ordinary reveal. The public roster is preserved; a private servant
slot whose trader identity is withheld does not acquire directory names (also
when referenced as chair). Redacted trader subject/convenor references discard
nested stale identity names. Human work keeps its ordinary actor contract. Work
state, revisions, votes, action receipts and stored history are unchanged.

## Executable local acceptance

Provision with `python3 scripts/dev/provision_python_distribution.py`, then run:

```sh
docs/deployment/evidence/BFF-MEETING-DETAIL-OWNER-DISPLAY-20261130/acceptance.sh
```

This exercises the normal JWT-authenticated GET routes at both
`/bff/management/meetings/{id}` and `/bff/meetings/{id}` against Consultation HTTP
doubles and the production request/tenant directory cache. It covers open and
closed W48-shaped minutes, operator, unrelated viewer and owning trader, nested
stale names, anonymous actions/next actors/capabilities, private servant/trader
identity, missing and unavailable directories, unavailable source, and gate-panel
list/detail. The source fixture is checked unchanged. No hosted data is written.

Full regression command and terminal results are recorded in `evidence.json`.
Three Research PostgreSQL integration tests are skipped without their opt-in
integration environment; authenticated HTTP contract tests run locally.

## Existing frontend consumers inspected

Read-only inspection of execute-plans `origin/dev` at
`36e13adc2e7454017b07eb9b856c9a62d7d3a86e`:

- `src/management/pages/meetings/meetingDisplay.ts`, `formatMeetingActor`: an
  authorized actor id uses the matching participant's `persona_display_name`;
  the anonymous branch returns a scoped role label or anonymous participant
  before attempting any roster join.
- `src/management/pages/meetings/MeetingActionCards.tsx`: owner and required
  actor use `formatMeetingActor`; capabilities use the same formatter with the
  reveal flag. Human work resumes through that formatter and retains the
  original meeting href with `?action=<ticket id>`.
- `src/management/pages/oversight/HumanGateDetail.tsx`: the existing work page
  fetches the source ticket and related meeting; it supplies the meeting to
  MeetingActionResponseCard. No frontend changes are needed for this repair.
- Existing BFF `test_inbox_one_real_ticket_entry_and_partial_permission_failure`
  checks the original ticket id, resumes-with persona, action href and one
  Research owner page read. This is included in the full regression run.

This is source inspection and local contract evidence, not hosted/browser proof.

## Hosted acceptance handoff to coordinator

Use the current paired hosted manifest and approved credential transport. The
reference pair in the incident is Root 46403156841; do not infer that it contains
this fix. After this exact change merges and is deployed:

1. As the tenant-dev operator, GET both aliases for original W48
   `mtg-9857b34f04dac356`. Expect `status` and `data.status` to remain `closed`,
   `meta.status` to be `ok`, and chair/participant
   `persona-6507750312870d03a241` to have
   `澄川｜2317 台股 Paper 學習 R2` from the authorized directory.
2. In the normal meeting page, original
   `rt-action-2062525f1f69efb40a3dee02571203bc` shows that persona name for its
   owner/next actor and capabilities. Use the original Human Inbox work link;
   the related meeting supplies the same projected name. Round identity remains
   part of the ordinary operator reveal. Do not submit or change any work.
3. Read the same record as the unrelated viewer. Discussion/actions/capabilities
   contain no hidden actor name/id mapping or nested stale identity name; the
   public roster remains the roster. The original ticket remains 404 for that
   viewer. Verify private trader identity is absent. No work/vote/history change.
4. Capture exact hosted FE/BFF identities, both roles and normal browser results
   before declaring accepted. Independent canonical review binds the PR head.

Residual findings outside scope: none newly identified. Remaining evidence:
coordinator-owned hosted pair/browser acceptance is pending; local tests do not
satisfy it. Do not report this task as merged, deployed or accepted before the
corresponding delivery evidence exists.
