# PERSONA-MEETING-ACTION-RETURN-FEEDBACK-20261130

Owner: Codex. Assigned reviewer: Codex2. Root cause: RC2 WP2.3,
existing meeting action follow-through. This repairs the merged Persona reader;
it is local source/integration evidence, not a hosted return or hosted acceptance.

## Delivery behavior

The existing tenant-and-assignee-scoped Research list already includes the
current `review_decision` and prior submission references. The Persona reader
now carries a valid independent return's exact reason, actor, review source,
review time and submission revision into Observe and the ticket's existing
`facts:meeting_action_ticket:<id>` decision anchor. The original action ID,
owner and acceptance criterion remain attached to that same work order.

The correction also survives Research's existing `return -> start` and
`return -> request_input -> provide_input` routes. An `in_progress` row uses
the still-current return's `submission_revision` and original submission refs,
independently of the newer runnable revision. The scoped list does not expose
history: Research's transition contract preserves these fields until a new
submit or review. Submitted/accepted rows do not inherit the old correction;
an unrelated review does not become a correction. Human-supplied evidence uses
the existing approved-source reader and stays separate from returned prior work.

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

The public-projection revision's final full batch reports **308 passed, zero
skips** across the existing follow-through acceptance tests, Persona action and
cycle suites, real PostgreSQL Research ticket suite and Consultation/Persona
loop. The final focused public acceptance plus real PostgreSQL loop batch reports
99 passed. Intermediate failures and their corrections are recorded explicitly
in `validation.txt`; they are not counted as passes.

## Read-only acceptance probe

The single existing `acceptance/probes/meeting-action-followthrough` probe uses
`acceptance/meeting_action_followthrough.py`. The separate docs-only snapshot
probe was removed; the real PostgreSQL caller now uses the shared validator with
the actual BFF `project_packet` projection and raw `persona_cycle.case_files`
removed. No fixture or duplicate hosted workflow is added.

Use the normal probe configuration and original meeting/ticket/packet IDs:

```sh
python3 -I acceptance/probes/meeting-action-followthrough
```

Authentication uses the existing two dev logins; all product observations use
GET, within the existing 96-request / 8-MiB-response / 240-second probe caps.
There are no extra queries for return checks. `return_feedback` is conditional:
accept-first tickets are `not_applicable`; a real return is `pending` until a
matching ordinary packet is supplied, `seen` after its Observe correction and
specific decision case ID/digest/anchor bind, and `resubmitted` after the existing
cycle validator and owner history bind the corrected receipt. Pending/seen
returns keep the probe nonzero without inventing missing natural events.
The existing independent acceptance, human response, next meeting and later
reviewed-result use checks from #8080 remain required.

The resumed-route revision joins the contiguous owner history from each return
through legitimate start/request/provide-input transitions to the first corrected
submission. Every transition keeps the original review and evidence, owner,
state/revision sequence and timestamps; human input binds the requested actor
and tenant-scoped evidence. A recorded Persona request receipt binds its actual
command, case citation, run, human and owner event. The correction observation
and final submission receipt may come from separate normal cycles, in either
input order. The final receipt binds the actual resumed revision, rather than
requiring an immediate return-revision-plus-one submission. Another return starts
its own chain; gaps, stale packets and another owner's work cannot complete it.

The exact reason/reviewer/source/submission revision binds Research history to
Observe, with prior refs/checksums marked `returned_prior_work`, outside approved
source support. Public case items omit `subject_fields` and evidence refs: the
probe resolves the ticket anchor within the specific case ID AND digest actually
cited by the decision. It does not claim to read protected case fields. Research
detail resolves only current note bodies, so historical prior work binds through
the owner's historical refs/checksums without an additional note read. The local
PostgreSQL normal-cycle test separately verifies the actual broker prompt and
raw fact metadata and rejects substituted feedback through the shared public
validator. Public shape evidence supplied by the operator at 06:47–06:48Z is
consistent with this projection; it is shape evidence, not a hosted return.

Hosted observation stays with
`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112`, on original tickets and a
genuine future return if one occurs. Do not create a hosted rejection to test
this repair. No hosted acceptance is claimed here.

## Runtime budget

No new cadence: three enrolled trading Personas, one existing ordinary daily
cycle each per trading day. Scheduler, page/cursor limits and journal are
unchanged. The existing three scoped list reads remain three; no list query,
history scan or separate feedback read is added. Each returned or resumed
`in_progress` row with a still-current return can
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

The resumed route has these same caps and cadence, including when a Human
supplies up to eight evidence refs via the existing input route. Its original
submission adds at most eight prior reads per row (32/cycle, 96/day), replacing
the direct-return context rather than accumulating reviews. Existing aggregate
byte guards fail closed when combined original/human/prior content exceeds a
cap. Neither intermediate history nor a feedback log is copied into Observe;
the read-only acceptance probe uses already-fetched owner history and packets
without additional requests or persistence. Growth and cleanup remain the
packet and Research owner budgets above.

## Resumed-route review handoff

The latest validation appended to `validation.txt` supersedes the earlier
direct-path-only final-source statements: full affected batch **331 passed,
zero skips**, then final focused regressions **203 passed, zero skips** after
preserving direct-return prompts and binding the request decision state.
PR #8084 and this task remain the
single delivery. Reviewer Codex2 is the existing canonical assignment, per the
audited 2026-11-30 06:48:10Z reassignment and recorded capacity exception already
carried by PR #8084; the owner has not substituted a reviewer or issued approval.
Source review and merge remain pending at handoff. Hosted verification
remains with the original acceptance task; no hosted rejection was arranged.

Residual findings outside scope: none newly identified in this revision.

## Handoff and residuals

Current reviewer assignment is audited by canonical event
`human-ops-task-reassigned-fef86a124089837582571bef392daf383cb509345beab0d316b515fc0dc487c3`
(2026-11-30 06:48:10Z). Its same-family exception records: the operator excluded
Antigravity/Antigravity2; both Claude accounts had terminal quota observations at
06:46:50Z / 06:46:46Z; Copilot and Piastra configured parallel capacity was zero.
Codex2 is a distinct configured identity; this manifest records that existing
exception and does not attest a review. The new head's Reviewer trailer matches
Codex2. Earlier commits retain the historically assigned reviewer.

Independent review and supervisor integration into `dev` are required after
owner handoff; this manifest does not attest approval or deployment. The
concurrent frontend card task is disjoint. No additional out-of-scope defect
was found. Hosted return/correction proof remains an explicitly separate
acceptance obligation as above; local success does not close it.
