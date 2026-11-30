# Assigned meeting evidence reader

Task: PERSONA-MEETING-ACTION-CONSULTATION-READ-20261130. RC2 WP2.3,
continuation of #7765. This is source/component evidence, not hosted acceptance.

## Caller and identity trace

The clean task branch started at dev `c3998533e`; `git fetch origin dev`
confirmed that base before editing. The existing incident attachment is register
PR #8078, under RC2 WP2.3. Its source packet is
`.orchestrator/assistant-dev-packets/sources/meeting-action-owner-read-20261130/EXECUTION_TASKS.md`
in the canonical coordination root.
The committed branch was subsequently rebased without conflicts onto current
dev `c0073da65`. Final post-rebase validation used the provisioned worktree
Python environment: 69 passed across the action and Consultation owner/W47
tests. The broader adjacent batch passed 331 tests with four opt-in skips;
exact commands and terminal results are in `evidence.json`.

The coordinator's read-only capture at 2026-11-30 04:28:13Z is
`/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/meeting-followthrough-20261130.1uo81kGt/owner-read-check.json`.
Hosted FE was `14c5441fe09d57f30cd089f7512811bb9b72f431`, BFF
`7a71cef60ddde06310ca479e5b2e7843a23965fc`, Root `46279698137`.
From the Persona service, the existing `_action_http(owner="consultation")`
received 400 (`X-Pantheon-Tenant-Id is required`). The established
`ConsultationServiceClient.get_meeting` with the same configured credential,
`tenant-dev` and Persona service actor received 200 for `mtg-9857b34f04dac356`:
six expected refs matched, all six had excerpts, and the case had a digest.
This proves the transport diagnosis, not execution of a cycle after this repair.
No credential or private note/prompt is copied into these artifacts.

Before: `consume_run -> observe -> observe_meeting_actions -> _action_evidence`
used the Research HTTP helper for string references. That helper sent only
`X-Tenant-Id`, whereas `services/consultation/auth.py` requires
`X-Pantheon-Tenant-Id` when auth is enabled.

After: the same normal cycle resolves strings using
`ConsultationServiceClient.get_meeting`, explicitly bound to the action's
Persona tenant, `persona:<persona_id>` service actor, configured Consultation
URL and credential. Request-time `configured_service_token` preserves the
existing safe rotating-file precedence and fail-closed behavior. Explicit
URL/token checks prevent fallback to process-global identity/configuration.
`meeting_triggers.default_opener/default_meeting_reader` already use this
tenant/actor client contract. No duplicate Consultation HTTP branch or owner
selector remains in `_action_http`; that helper keeps Research's distinct
`X-Tenant-Id`, token, routes and command contract.

## Bounds and failure semantics

The shared client's only extension is an optional per-read byte limit for
`get_meeting` / `_request_json`, needed because its existing read was unbounded.
Persona supplies the previous 1 MiB cap and 10 second timeout. Success and error
bodies read at most cap+1 bytes; oversized success is refused before decoding.
Other client consumers retain their existing default behavior. No HTTP retry
loop is added. The next ordinary cycle retries a failed read on the original
work order. HTTP status remains `owner_http_<status>`; non-HTTP Consultation
failure is `consultation_owner_unavailable`. Owner error bodies are not persisted
in the packet. `request_input` cannot turn a transport/auth/scope/size refusal
into a human obligation. Genuine missing origin content still supports the
existing same-ticket human supplement/resume flow.

Meeting/tenant checks, case digest, excerpt/content and private/shared-memory
checks stay on the resolved owner response. Evidence remains limited to eight
refs/ticket and 800 UTF-8 bytes/excerpt; submission accepts at most six approved
refs. Historical W47 consultation handling, paper controls, broker/citation
gates, note idempotency and Research ownership do not change.

The regression fixture uses the captured W48 meeting/ticket and six chair
string IDs, with local tenant/assignee aliases and redacted public excerpts.
It runs Consultation's real `authenticate` function with auth required, a
separate service token and tenant/actor assertions. Research remains an HTTP
contract stub; its fixture no longer accepts Consultation under Research auth.
The normal `consume_run` path must submit that original ticket, carry excerpts
and digests into the prompt and resolve the meeting once per Observe. Replaying
the same run does no new work. 400/401/403/503 failures cannot request human
input or submit; recovery on a later run submits the same ticket. Existing
human supplement, scope/privacy, broker, crash-recovery and paper-control tests
remain part of validation.

## Runtime and storage budget

No new recurring job, emitter, store, queue, persistent cache or cleanup is
introduced. The existing ordinary weekday cycle remains one tick per enrolled
trading Persona: three ticks/trading day at the current hosted scale. No hosted
write or cycle is triggered by this task. The existing HTTP ceiling stays at
three list reads + at most 64 evidence reads + at most 32 execution/recovery
calls = 99 calls/tick, 297 across three Personas; each has a 10 second timeout.
Meeting responses are cached only within Observe, at most eight distinct
meetings for four runnable and four result rows (up to 8 MiB of raw responses,
then bounded excerpts/output). No cache growth per day or cleanup process.

Existing outputs remain <=192 KiB Observe extension, <=64 KiB/case anchor,
<=512 KiB whole turn input, <=8,000 UTF-8 bytes analysis and <=14,000 bytes note
command. Existing packet writer cleanup remains 30 days / 1,000 shared JSON
records at write time with replay watermarks. The original conservative added
field ceiling stays <=1.6 MiB/packet, <=4.8 MiB/trading day for three Personas,
normally <=90 Persona packets/30 days. Research retains its existing note and
history caps (128 notes/ticket, 256 history entries/ticket, 256 KiB/ticket).
No writer registration changes are needed; no additional persistent bytes are
introduced by the transport change. Successful execution uses the already
registered original packet and Research note/ticket writers. Legacy JSONL and
the existing Research retention residual are unchanged.

## Remaining hosted observations and residual findings

`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112` owns post-deployment
observation, including the four original tickets:

* `rt-action-16f4b51de06f6629684a6ab4402dbc5a`
* `rt-action-2062525f1f69efb40a3dee02571203bc`
* `rt-action-978778a2e816de5292558b64c31fb79e`
* `rt-action-ac71eba28b4007b1941a4c4adceab910`

They were open at revision zero in the captured operator read. The coordinator
must read them again on the served exact FE/BFF pair after deployment, verify
correct citation resolution, and inspect what the next real eligible cycle
submits or genuinely requests. Natural M2 acceptance and actual human
input/resume remain observations, not assertions made from a fixture or a
service-client read. Use the existing executable read-only proof in
`docs/deployment/evidence/PERSONA-MEETING-ACTION-EXECUTION-20261123/probe.py`
for original ticket/note/broker-run/later-citation verification. The companion
`MEETING-ACTION-PROOF-OWNER-READ-20261130` owns the unrelated viewer/operator
probe correction; this repair does not broaden authorization.

Residual finding already owned by the source packet's companion task: the
old hosted proof reads private tickets as an unrelated viewer and cannot
establish execution. Hosted deployment, the next cycle, and W49 natural review
are not claimed by this component delivery.
