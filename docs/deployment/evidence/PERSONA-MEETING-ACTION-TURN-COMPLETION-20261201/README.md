# Daily Persona meeting-action turn completion

Owner: Codex2. Independent reviewer: Claude2. Existing class: RC2 WP2.3,
meeting-action execution/followthrough. Hosted observation remains with
`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112` and the coordinator.

## Original incident and authority

The supplied authentic December 1 evidence is hashed in
`source-evidence-hashes.json`. The bound broker run registered at
10:04:36.831206Z. Its three accepted tool proposals were recorded at
10:06:16.706197Z, .713867Z and .720040Z: two independently cited Research
submissions and one no-action proposal, approximately 100 seconds after
registration. The bound gateway run logged timeout at 10:06:38.958Z and
abort/error at 10:06:39.006Z, approximately 122 seconds after registration.
The packet ended with `agent_turn_or_schema_unavailable:ValueError`, no
decisions or owner attempts. Both original tickets remained open, revision 0,
with no notes. `original-ticket-state.json` contains only this task's facts.

The existing H9 authority is documented in
`docs/04/pantheon_persona_cycle_reconnect_2026-11-12/SD_MEMORY_HINDSIGHT_ADOPTION_2026-11-13.md`
and implemented in `services/openclaw-gateway-adapter/persona_tool_broker.py`:
the plugin supplies host agent/session/run identity, the broker binds that
registered session to one run and records schema-validated proposals. Recording
a proposal never executes Research or proves terminal model success. Its public
record has no terminal-success signal and omits session_user; therefore a lost,
aborted or ambiguous reply cannot be recovered from this record. This change
does not replay or salvage the December 1 proposals.

`hosted-readonly-runtime.json` records a read-only inspection of the current
gateway/persona containers, effective configuration and exact compiled source
hashes. There is no agent timeout override. The served resolver defaults to
`2880 * 60` seconds (48 hours); non-stream OpenResponses forwards a client
disconnect abort signal. The served abort-settle helper separately defaults
to 2000 ms. The old normal daily caller passed no timeout and inherited
`run_persona_ooda_turn`'s 120-second socket timeout. That caller budget is the
short bound consistent with the observed 122-second abort timeline. The
2000 ms log must not be treated as the original model's whole-turn allowance.
The old packet discarded the exception class, so it cannot retrospectively
prove the precise Python exception or rule out every other abort cause.

## Repair and local proof

Only daily proposal turns explicitly request a 180-second whole-turn budget.
This permits the recorded approximately 100-second multi-proposal workload
and a final reply, within the verified gateway allowance, with a finite caller
bound. The existing optional decision-case revision is also bounded to 180
seconds and is reached only after a successful original turn; it is never a
retry of a failed or ambiguous turn. All other callers retain their original
120-second default and transport behavior. The separate installed-caller
inspection confirms the old daily call and its effective 120-second default;
`hosted-broker-config-readonly.json` confirms the enabled broker's 3600-second
run TTL, above the new turn budget.

Daily HTTP/HTTPS uses request-local sockets with an absolute recv deadline
through response headers, success/error body reads and final parsing checks.
The implementation is extracted from the established adapter deadline transport
into `integrations/openclaw/deadline_transport.py`; both callers import it without
importing the CLI provider or changing process-global socket classes. The adapter
keeps its `_urlopen_with_deadline` seam and Persona keeps `_whole_turn_post`. No timer or detached
thread is created. A late reply is discarded. Daily responses must explicitly
report completed, without errors/incomplete details. A returned model identity
must match the requested persona; the response id is checked against the
broker's bound host run when present. Existing registered-run/persona/purpose,
citation, owner capability, Research tenant and CAS/idempotency checks remain
in force before writes. Missing calls keep their existing diagnostic.

Timeout, abort, incomplete, failed, transport failure and invalid response use
fixed bounded reasons in the existing `persona_cycle.failure_reason`, audit
reference, cycle health and reconciliation report. Exception URLs, tokens and
provider bodies are not persisted. Schema/citation failures keep their own
existing classifications. No additional paid turn follows failure.

The focused tests use the actual normal registrar/cron/controller/HTTP/broker
record/owner/packet entry, the existing Research CAS contract fixture and the
existing read-only execution probe. They cover two original runnable tickets,
three recorded proposals, a deterministic 165-second successful model clock,
actual HTTP timeout after proposals were recorded with zero owner attempts,
abort/cancel/incomplete/late output, wrong persona/run/reference/citations,
safe failure text, and a later normal run without duplicate notes/actions.
Separate real HTTP and certificate-verified HTTPS slow drips cover headers,
success bodies and error bodies. These are local fixtures, not hosted model
or original-ticket execution evidence. Final combined-source results are 451 passed and 4 skipped, including all six real
PostgreSQL Consultation lifecycle cases; the four existing regime cases require
uninstalled numpy and are not counted passed. Adapter suite: 341 passed;
closure/harness: 22 passed; reader-inventory guard: 3 passed. Exact commands,
terminal exit codes, source/log hashes and logs are in `evidence.json`.
These are local fixtures, not hosted original-ticket execution evidence.

## Runtime budget and storage

The effective hosted cron list contains exactly three enabled daily jobs,
`0 10 * * 1-5`; the persona poll override is absent, so it sleeps 120 seconds
after each completed reconciliation. This task adds zero jobs, schedulers,
services, tables, queues, response stores or periodic requests.

One existing reconciliation worker and the existing cycle file lock remain
occupied synchronously. Three primary turns can consume at most 540 seconds
(9 minutes) of turn budget per trading day, up from 360 seconds; including
one optional successful decision-case revision per persona, the existing
two-turn path can consume 1080 seconds (18 minutes), up from 720 seconds.
Per-turn broker registration/read each retain a 15-second timeout: the
three-persona primary path adds up to 90 seconds of these owner waits, or
180 seconds with all revisions. These figures bound this turn stage, not
the entire cycle's separate observation, lesson, meeting and owner work.
The next poll follows that work plus 120 seconds. No extra worker is spawned.

The existing registered writer `/data/bff/ooda_packets.json` is already in
`docs/operations/storage-manifest.json` (persona, RC3). Hosted read at
10:40Z: 35 retained snapshots, 3,527,686 on-disk bytes; 2,958-byte replay index;
largest compact packet 125,846 bytes, mean 64,610 bytes. December 1's three
daily compact packets are 125,846, 123,258 and 121,753 bytes (370,857 bytes
total, approximately 362 KiB per trading day at this measured workload).
At 22 trading days per 30-calendar-day window that is approximately 8.2 MB
compact packet content, before JSON formatting/record overhead. The existing
30-day/1000-record write-time retention and startup compaction deduplicate
snapshots and retain per-job replay watermarks. Claims, journal updates and
final snapshots collapse to one retained packet per persona/run; three new
identities per trading day. This change adds no packet identities or new
persisted fields; shorter fixed failures use the existing reason field.

## Residual findings and hosted acceptance

1. The two original December 1 tickets are deliberately untouched. Deployment,
   the next genuine natural daily run and the existing Management UI must be
   observed by the coordinator; local tests do not prove their delivery.
   Reuse `acceptance/probes/meeting-action-followthrough` and
   `docs/deployment/evidence/PERSONA-MEETING-ACTION-EXECUTION-20261123/probe.py`.
   Do not force a cron, replay broker output, create replacement tickets,
   synthesize acceptance or dispatch a trade.
2. RC3 packet sizing: the manifest's historical approximately 10 KB/packet
   estimate is stale against measured approximately 122 KB daily packets.
   Retention bounds count/age, not an absolute byte size; this task does not
   add a byte cap or alter the writer. Coordinator should attach the measured
   sizing to the existing RC3 writer class rather than close it by omission.
3. RC2/RC1 controller liveness: `run_controller` emits its heartbeat only
   after a full reconciliation, using a 300-second lease. Three old 120-second
   primary turns already exceeded that interval; the new explicit maximum
   is longer. This task does not add a renewal thread or change scheduling.
   Coordinator must retain this pre-existing multi-stage heartbeat gap with
   the controller liveness owner; a turn timeout is not an entire-cycle SLA.
4. Network name resolution is still the standard synchronous resolver, as in
   the existing adapter transport; socket/connect/read deadlines and rejection
   of late replies do not prove a hard OS DNS stall bound. Hosted internal
   gateway routing is the verified target; there is no detached DNS worker.


## Reopened source composition (PR #8179)

The production daily transport alone receives the 180-second and whole-turn
options. Injected `(pid, prompt, session_user=None)` runners keep their existing
contract. No TypeError fallback reruns a turn; the unchanged pool autonomy
regression and an internal-TypeError case verify that distinction. Lesson and
risk draft callers retain the same runner and invocation behavior.

#8183 source is now independently approved at
`12b41b1946797b88d1385bb62730f110eb3a1370`, merged into dev as
`75812f2d4e4e80c0d1b8279edddb62bf9e28e4cc` (PR #8183), and its canonical
functional milestone is done. This branch merges that accepted dev source.
It retains byte-exact in-budget prompts, positions and risk arrays, the 65536-byte
initial/revision ceiling and byte/time diagnostics. Both callers use #8183's
single `is_turn_timeout` classifier and public `agent_turn_timeout`, including
its gateway `aborted` classification; cancellation remains `turn_aborted`.
The production daily caller alone selects the absolute transport. No failed
or ambiguous turn is retried and proposals from it never authorize owner writes.

Combined-source validation is complete for independent review at source commit
`257a524907b988fc7414fdac4aa771e2db8da2d0`. The initial combined batch exposed
one non-daily elapsed-clock regression (450 passed, 4 skipped, 1 failed); that
regression was fixed, runtime 38/38 passed, and the entire combined batch was
rerun to 451 passed / 4 skipped. No failed batch is counted passed. See
`composition-exploratory.json` for the original failure and missing-yaml
collection issue. The final reader guard uses the system PyYAML path without
modifying the shared venv. The local disposable PostgreSQL is removed after
terminal output collection. Earlier precomposition checks remain historical.

No deployment or original-ticket completion is claimed. After independent
Claude2 review and supervisor merge, retain the separate hosted acceptance on
this task: verify the served exact release, then observe the next genuine
weekday daily run and the two original tickets in the existing Management UI
with the existing read-only probes. No forced cron, paid retry, replay or trade.

The runtime-budget baseline above is the preprojection 12/01 hosted read.
Accepted #8183 replay projects 226933 bytes/day (three packets) versus the
original 370857 bytes/day. No new post-deploy sizing measurement is claimed;
the same 30-day/1000-record cap and cleanup apply. All four residual findings
above remain assigned to their existing coordinator domains.

After final tests, dev advanced to `88edc824d72ccf1c18e96b0204b7f34d90b7c2c4`
with PR #8178 (problem register only). This base is merged for fresh exact-head
admission. Every tested source/test and final log hash remains unchanged;
manifest, scoped diff and whitespace checks were repeated.
