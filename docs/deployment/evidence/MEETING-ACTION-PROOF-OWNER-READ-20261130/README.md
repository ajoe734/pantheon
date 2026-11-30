# Meeting action proof owner-read repair

Task: `MEETING-ACTION-PROOF-OWNER-READ-20261130`. Owner Codex; assigned reviewer Codex2 (canonical recovery exception below).
Existing incident class: RC2 WP2.3, W47/W48 meeting-action execution row, register PR #8078.

The old executable in the running BFF image has SHA256
`ac537280bb1371a4ff3c96a54421212226dcb63c5f68e89295fa1cc2b58e3e97`.
Read directly from `/workspace/acceptance/probes/meeting-action-followthrough` in the served
`pantheon-operator-bff-1` container: it is byte-identical to the pre-repair repository executable.
It uses viewer credentials and exits before reading M1 when M2 is absent. The served pair during
inspection and normal-entry observation was BFF `7a71cef60ddde06310ca479e5b2e7843a23965fc`,
FE `14c5441fe09d57f30cd089f7512811bb9b72f431`, deployment Root `46279698137`,
frontend profile `operator-live`. These identities describe the observed product, not deployment
of this source repair.

`hosted-shapes.redacted.json` is a focused contract subset of the actual operator and viewer GET responses on
2026-11-30: `/bff/me`, Management minutes, Research ticket detail and the existing OODA detail UI
route. Private prose is replaced by `[redacted]`; prompts, auth sessions, unrelated telemetry and
private-memory content are omitted. IDs, relevant values and existing nesting remain. Duplicate viewer minutes, unrelated ticket rows,
unused source diagnostics and UI presentation fields are omitted; all six recorded citations remain. No `tenant_id`,
`meeting_series` or `prior_action_evidence` was added to the minutes. Component tests extend this
shape using Research's real note digest and lifecycle contracts; their synthetic completion is
only component validation, never hosted acceptance. The executable has no fixture mode.

The actual DTO contracts were inspected in BFF `meetings/client.py`, auth `handlers.py`,
Research `write_owner.py`, Consultation `meeting_outputs.py` and Persona
`persona_cycle_controller.py`. The runner uses the existing dev-login `roles` and `tenant_id`
options, dedicated operator-A credentials and unrelated viewer credentials from the served BFF's
existing credential configuration. No credentials, JWT signing material, private prompts or note
bodies are recorded. Tokens stay in the subprocess's memory; no browser refresh session is made.
Only authentication uses POST; all product observations are GETs. The source candidate was
executed from a temporary directory on the dev host, automatically removed afterwards; no image,
deployment, service or product record was changed.

`hosted-observation.json` summarizes four normal executable invocations, their terminal exit statuses,
exact candidate hashes and pair before/after. Common report fields are factored out. Both reduced
artifacts name the complete pre-reduction snapshot by commit, repository path and SHA256. The
observation summary also records each full sanitized report digest (sorted-key compact JSON). Every operator detail is readable; every unrelated
viewer ticket read is 404 and the corresponding scoped list is empty. Each real ticket remains
`open`, revision 0. The primary Persona packet records a cited but rejected action decision.
The result is **pending, exit 77**, with separate obligations for owner submission, independent
acceptance, human assignment/submission or request/input/resumption on the same work order,
Persona cycle submission receipt/citations, and natural M2. An unrelated viewer denial is positive
privacy evidence, not a broken Research reader.

M2 joins use the recorded public `prior_actions` evidence refs and `evidence_available`,
`action_read.pages`/owner queries and reviews, plus Research's submission/review history. The
Consultation owner sets `evidence_available` false when its frozen evidence read fails. No current
owner state can retroactively excuse missing M2 work. A partial owner scan or hidden historical
note/case file is unavailable, with field and owner named, and cannot pass. Cycle submission joins
the Persona, tenant, packet, tool run, ticket, Research receipt and recorded resolved case citations.
No new product route, privilege, recurring job, release gate or persistent writer is introduced.

Coordinator correction on the same PR #8080: the original component example at `3cf98a46c`
could pass with submission and M2 review but no later result use. The checker now requires a
separate subsequent eligible Persona packet using the independently reviewed result, in addition
to all prior human, submission and independent-review requirements. Its recorded `verified_results`
row must match the original action, series/subject, tenant-bound packet, reviewed ticket revision,
Research review decision and source evidence checksums. The result must be cited by a qualifying
decision in that decision's own case-file ID/digest, with a resolved `meeting_action_result` item
from Research. The public case projection does not expose raw subject fields or evidence refs;
the recorded Observe row supplies those joins. There is no test-only field or private read.

The result packet starts after the recorded review and M2 close and cannot reuse the ticket's
submission packet. A result observed without decision use is `observed_but_not_used`; a submitted
unreviewed result is `observed_unreviewed`; absent later data is `not_yet_observed`. These remain
pending. Wrong scope/revision/evidence is a violation; missing safe owner fields are unavailable.
The normal hosted executable was rerun at 05:01Z with the exact checker hashes now in
`hosted-observation.json`: all four invocations ended 77, all tickets remained open revision 0,
and all four result-use obligations remained unobserved. Operator reads and viewer denials held;
the served pair stayed unchanged. No hosted completion or candidate deployment is claimed.

Validation:

```bash
timeout 60 "$PANTHEON_DEPENDENCY_PYTHON" -m pytest -q \
  acceptance/test_meeting_action_followthrough.py scripts/test_dev_acceptance_stage.py
git diff --check
```

111 tests passed again after reduction and current-dev refresh (5.67 seconds, exit 0). The tests cover operator-positive/viewer-negative behavior through the actual
probe main entry point, missing M2 with valid/invalid M1, distinct denied/unavailable states,
legacy W47, changed series/tenant, note integrity and actors, self-review, pending human work,
incomplete scans, frozen M2 evidence/review inputs, future snapshots and cycle receipts/citations.
The broader release discovery tests pass; release-switch behavior and probe discovery are unchanged.
Result-use regressions include the original single-packet counterexample, a positive two-packet
chain, assignment-only and observation-only citations, wrong tenant/Persona/series/origin,
wrong review/revision/source digest, unresolved or other-decision case IDs/digests, unreviewed
results, failed cycles, packet reuse and event order. M2's missing/open/withheld frozen inputs
retain their existing pending/unavailable semantics.

To repeat the hosted observation, supply the existing operator/viewer client environment variables
from their approved credential source, then run the normal executable with the following nonsecret
observation inputs (do not put secrets in command arguments):

```bash
ACCEPTANCE_BFF_URL=https://api.dev.mvl-cap.tw \
ACCEPTANCE_MEETING_ACTION_TENANT=tenant-dev \
ACCEPTANCE_MEETING_ACTION_TYPE=MT-1 \
ACCEPTANCE_MEETING_ACTION_SUBJECT=pool:persona-6507750312870d03a241 \
ACCEPTANCE_MEETING_ACTION_M1=mtg-9857b34f04dac356 \
ACCEPTANCE_MEETING_ACTION_PACKETS=ooda-persona-4abbfbdd50fe623b5cf988bb25dd21529bc688e489986af7a7c1deb715fa14b0 \
python3 acceptance/probes/meeting-action-followthrough
```

Keep M2 unset until an actual later same-series meeting exists. Its current absence must not block
a release switch or trigger data fabrication. Continuing natural-event observation stays with
`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112`; the original
`MEETING-HOSTED-ACCEPTANCE-20261115` archive remains historical evidence.

Runtime budget: on demand only, at most 24 actions, 12 named packets, 96 requests including
2 dev-login exchanges, 8 MiB per response, 15 seconds per request and a 240-second total request
admission deadline plus one in-flight request (maximum 255 seconds). Output is stdout only.
New recurring cadence, stored product rows/files, daily growth and cleanup work: all zero.
The finite redacted fixture and evidence are committed task artifacts, not a new runtime store.

Residual findings to retain in handoff:

- The existing four work orders still need actual execution and acceptance, human handoff and
  natural M2 plus a later result-using Persona decision; these remain with RC2 WP2.3 and the existing Persona cycle hosted owner. No new task
  is opened by this proof repair. The separately owned Consultation reader repair must be deployed
  and observed in a real eligible cycle; an HTTP transport check alone does not prove execution.
- During contract inspection one operator dev-login request returned HTTP 502. A fresh bounded
  inspection and all four normal probe invocations succeeded. This availability instance belongs
  to existing RC1/BFF availability ownership; no auth, proxy or availability repair is in this task.
- If an older submitted note is no longer in Research detail, or a case citation is withheld by
  the existing safe UI projection, the probe names that field's owner and stays nonzero. It does
  not fetch private Consultation context or broaden the BFF projection.

Source publication requires the normal exact-head handoff to Codex2, canonical approval/checks
and supervisor integration. Whole-chain hosted acceptance remains pending.

Canonical recovery at 05:04:35Z changed reviewer Claude2 to Codex2 after
`terminal_quota:claude2`. Event
`supervisor-task-reassigned-28b1ea220f8fd4992bffe05abd6ced668d1dfc90fd71b2aba67b01d418956fc2`
records the same-family review exception: both Claude identities and both Antigravity identities
had terminal quota; Copilot and Piastra had configured zero capacity. This is task-scoped live
recovery evidence, not an inference from agent names. Governed `show` confirms Codex2 remains
assigned. The owner has not changed the assignment or issued review approval.

Review correction: original head `bbb345731` failed the 400-added-line evidence cap because the
fixture had 868 lines. The focused fixture now has 337 lines and the observation summary 180.
The old source snapshots remain in that immutable commit with their digests; retained DTO values
were checked recursively against it, and all four summary rows against their original reports.
Both runtime source hashes still match the 05:01Z hosted observation, so this evidence-only
reduction does not require a new hosted invocation. `diff_budget.py --base 7d99b7712 --head HEAD`
passes after anchor `4b39c176c`; `git diff --check` also passes. Required GitHub checks must run
again on the new head before source integration. The prior Service suites failure was the
aggregate rejecting skipped legs after Runtime mirror guard failed, not a failing service test.

Before re-handoff, dev advanced to `b6d1e1aa4` (PR #8079). Merge `3626a3fef` refreshed
the branch without overlapping task files; the 111 focused tests and diff budget passed again.
The prior head passed Runtime mirror guard and Commit trailers; final-head CI remains required.

Source-owned CI return at 05:31Z: the PostgreSQL leg reached the original real-owner
two-meeting integration test and failed at its obsolete `check_ticket(meeting_id=..., series=...)`
call (326 other Consultation tests passed). All Python callers were inspected. The affected
caller now supplies the actual dispatched action receipt, M1 with its frozen cited case item,
the explicit tenant/series scope and a normal Research GET reader to the single shared validator.
Its original submitted/submitter assertion remains, with an additional empty-unavailable check;
no compatibility branch or proof requirement was removed. The later result-use tests and hosted
pending observations remain separate.

Validation of anchor `4c4e24064` used a real `postgres:16-alpine` container with a random
loopback port, a generated in-memory password and tmpfs data. After task-scoped provisioning,
the terminal test command was:

```bash
RESEARCH_MEETING_TEST_DSN=<isolated-temporary-postgres-dsn> \
  .venv-pantheon/bin/python3 -m pytest -p no:cacheprovider -q --disable-warnings --tb=short \
  services/consultation/tests/test_persona_meeting_action_loop.py \
  services/research/tests/test_meeting_action_tickets.py \
  services/persona/test_meeting_action_execution.py
timeout 60 .venv-pantheon/bin/python3 -m pytest -q \
  acceptance/test_meeting_action_followthrough.py scripts/test_dev_acceptance_stage.py
```

Results: **98 passed, zero skips, exit 0** in 71.21s; PostgreSQL container cleanup exit 0.
The focused proof/release tests passed **111/111, exit 0** in 5.60s. An earlier identical
PostgreSQL batch using the coordinator's existing dependency interpreter also passed 98/98;
its suggested detached-worktree helper had first failed admission before launching any tests,
so the isolated database run used this task's existing clean checkout. Both test batches had
bounded subprocess timeouts and their terminal output/status were collected.

At **05:36:43Z**, the normal hosted executable ran again for all four real M1s with the same
runtime source hashes. Each final run exited **77/pending**, with operator-positive/viewer-negative
reads, open revision-0 tickets, no failed or unavailable joins, and no observed subsequent
result use. All four complete sanitized report digests exactly match the earlier observations;
the public manifest and BFF version pair before/after stayed unchanged. This does not deploy
the candidate or satisfy the natural human/M2/result-use obligations. The temporary hosted
candidate directory was removed; no product write occurred.

The rerun first inferred `pool:<owner>` for MT-2 and correctly got exit 1 for wrong-series
joins. Reading the actual authorized Research origin showed `persona:<owner>` for that
branch. The final four runs use those recorded origins; only the input was corrected.
`hosted-observation.json` retains the exact scopes and this correction. No validator was relaxed.
The current `dev` base remains `b6d1e1aa4`; final-head review and required CI remain outstanding.
