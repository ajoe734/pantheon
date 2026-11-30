# PERSONA-MEETING-ACTION-RETURN-FEEDBACK-20261130

Owner: Codex. Independent reviewer: Antigravity2. Root cause: RC2 WP2.3,
existing meeting action follow-through. This repairs the merged Persona reader;
it is local source/integration evidence, not a hosted return or hosted acceptance.

## Delivery behavior

The existing tenant-and-assignee-scoped Research list already includes the
current `review_decision` and prior submission references. The Persona reader
now carries a valid independent return's exact reason, actor, review source,
review time and submission revision into Observe and the ticket's existing
`facts:meeting_action_ticket:<id>` decision anchor. The original action ID,
owner and acceptance criterion remain attached to that same work order.

Prior submission notes/artifacts go through the existing bounded evidence reader,
including ticket/tenant binding, visibility and checksum checks. Their excerpts
and references are labeled `prior_submission.status=returned_prior_work` in
Observe and the case file. They never enter the approved source `evidence_refs`
or execution allowlist. The broker prompt explains this distinction when a
returned action is present. The corrected submission uses the existing note,
command, revision and receipt path; no new writer, service or feedback pipeline.

Self reviews, stale submission revisions, malformed/unbounded review metadata
and invalid prior evidence fail closed for execution while retaining the
original work order and citation anchor. Valid review metadata remains visible
when the prior artifact read fails. Missing legacy review metadata is explicitly
`return_feedback_missing`; no reason, actual reviewer or submission revision is
reconstructed. Such legacy assignments retain their existing retry behavior
using original approved sources. A subsequent submitted ticket does not carry
an old return as a current correction. Accepted result behavior is unchanged.

## Local verification

`services/consultation/tests/test_persona_meeting_action_loop.py` uses a uniquely
scoped real PostgreSQL Research owner and authenticated real Research routes.
The new test creates an original ticket, saves/submits a prior note and has the
independent Consultation service return it with an explicit correction. Through
the ordinary `consume_run` cycle and broker record protocol it checks the actual
broker prompt, decision case, same-ticket corrected note/submission, revision
and original-owner receipt. Replaying the same cron run adds no calls or model
turn. The next submitted-state observation does not expose the stale correction.
The adapter/model and Consultation transport fixtures remain local test doubles;
this is not a live provider or hosted execution claim.

Focused Persona regressions cover self/stale/malformed or absent feedback,
tenant/owner/assignee-role/required-actor isolation, private/wrong-ticket/wrong-
tenant/checksum-mismatched prior evidence, source allowlist enforcement, full
page budgets and existing accepted/submitted, pagination, ordinary no-work,
restart and journal behavior. Existing Research tests cover authenticated review
permissions, same-ticket return/correction/acceptance and command idempotency.

Final suite results and commands are recorded in `validation.txt`. Tests use an
isolated disposable PostgreSQL 16 container named
`pantheon-return-feedback-codex-20261130`; no hosted data is changed. The checkout was provisioned with `scripts/dev/provision_python_distribution.py`
and the supervisor-supplied dependency interpreter. The provisioned affected
suites report 210 passed, zero skips; final guard regressions report 16 passed.
The earlier ad hoc environment skipped four optional registry tests for missing
NumPy; those skips are not counted as passes and the provisioned run covers them.

## Read-only acceptance probe

Run against an authenticated original Research ticket detail snapshot after the
corrected submission and its ordinary cycle packet (one JSON object each):

```sh
python3 -I docs/deployment/evidence/PERSONA-MEETING-ACTION-RETURN-FEEDBACK-20261130/probe.py \
  --ticket /path/to/original-ticket-detail.json --packet /path/to/correction-cycle-packet.json
```

The probe performs no network requests or writes. It checks the owner-recorded
return event against the exact Observe/case correction, prior refs/checksums,
original-owner identity, citation and same-ticket corrected-submit receipt.
The real PostgreSQL loop test calls it and also proves a substituted reason
fails. A pass proves consistency of supplied snapshots; their provenance and
served version must be established separately. It does not by itself prove
that a hosted broker saw the prompt (the local integration test checks that).

Hosted observation stays with
`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112`, on original tickets and a
genuine future return if one occurs. Do not create a hosted rejection to test
this repair. No hosted acceptance is claimed here.

## Runtime budget

No new cadence: three enrolled trading Personas, one existing ordinary daily
cycle each per trading day. Scheduler, page/cursor limits and journal are
unchanged. The existing three scoped list reads remain three; no list query,
history scan or separate feedback read is added. Each returned runnable row can
resolve at most eight prior evidence references through the existing reader,
with at most 800 UTF-8 bytes of excerpt each. Four runnable rows mean at most
32 additional bounded evidence reads per Persona cycle (96/day across three
Personas if every page is full of returned work). Existing HTTP timeout and
1 MiB response caps apply; sequential worst-case latency remains a limitation
of the existing synchronous reader. There is no independent retry job.

Review reason <=2,000 characters; source, actor and time each <=256 characters;
only six known review fields are copied. An absent legacy review creates no
invented content. Existing aggregate caps remain: Observe meeting-action
196,608 bytes, case action items 65,536 bytes, broker turn input 524,288 bytes.
Oversize representations fail closed under those same caps.

`runtime-budget.json` measures four returns, each with a 2,000 CJK-character
reason and eight prior excerpts of up to 800 bytes: 58,793 Observe bytes,
59,396 action case bytes, 133,765 prompt bytes, 139,702 full packet bytes;
three list reads and 32 prior evidence reads. The three-Persona daily snapshot
representation is 354,567 bytes for Observe plus one case's action items, or
419,106 bytes for three full packets in this local fixture. These are full
representations, not a claim that every byte is incremental or a hosted sample.

Existing packet retention remains 30 days / 1,000 retained records with write-
time cleanup and deduplication, also compacted on startup. At the measured
full-page fixture rate: three final packets/day, ~12.6 MB of full packets over
30 days. The strict action slice ceiling is 196,608 + 21 * 65,536 = 1,572,864
bytes per packet (cycle case plus up to 20 proposal cases), <=4,718,592 bytes/day
at three daily cycles and <=1,572,864,000 bytes at the global 1,000-record cap;
this is a conservative action-slice bound, not a whole-store size guarantee.
Existing Research result-note writes, <=8 KiB analysis and one command per
executed action, have no changed cadence or retention. Exact retries add no
note/event. No writer is added; existing packet/note owners and cleanup are
already registered in `docs/operations/storage-manifest.json` under the OODA
packet and meeting-action follow-through entries. This task adds only bounded
fields to those existing snapshots.

## Handoff and residuals

Independent review and supervisor integration into `dev` are required after
owner handoff; this manifest does not attest approval or deployment. The
concurrent frontend card task is disjoint. No additional out-of-scope defect
was found. Hosted return/correction proof remains an explicitly separate
acceptance obligation as above; local success does not close it.
