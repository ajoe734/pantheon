# Qualified chair public summary repair

RC2 / WP2.3; owner Codex2; independent reviewer Antigravity2. This is the
existing Consultation closure and detail projection, composing with the Research
recipient repair and the existing hosted meeting acceptance owner. No shared
probe, frontend, Research or operator grant/action tool is changed.

The verified provider public envelope already requires a nonempty summary and
checks tenant and request. Closure additionally checks the chair persona and
participant type. A nonempty nested synthesis retains its valid summary override;
only absent/null/blank summaries use the public envelope summary. Empty decisions,
invalid proposals, explicit errors/unreadable output and REVIEW remain subject to
their existing rejection/review rules. Action reviews are independently checked
against submitted evidence and the original criterion. An unsubmitted ticket
cannot be accepted or returned. No round suggestion becomes new work.

For historical closed REVIEW records with the exact model_output_missing
placeholder and a separately saved substantive no_action_reason, the read-only
Consultation detail appends that reason with “historical REVIEW unchanged”. The
stored placeholder, outcome, error cause, actions, tickets and operator disposition
are untouched. The existing BFF copies that summary; no second reconstruction or
provider replay exists there. No reason means no reconstructed conclusion.

## Validation and review

See evidence.json for exact commands and terminal results. The integration tests
use the real Consultation HTTP service, HTTP executor proxy, HttpContributionProvider
and adapter HTTP app; only model output and downstream service boundaries are
doubled. They reproduce the public envelope missing its nested summary, verify
saved closure and readback, five calls, next schedule, tenant isolation, zero
writes to the original open ticket, zero duplicate tickets and zero human response.
Missing/blank/override summaries and accept/return are parameterized. Additional
HTTP provider regressions cover error, REVIEW, cross-identity, true empty and
malformed proposals/reviews. Route tests verify historical reads do not mutate
storage; BFF tests preserve the conclusion and REVIEW/cause.

Antigravity2 must review the exact PR head through the canonical handoff. This
manifest is owner evidence, not a claim of independent approval. The supervisor
integrator owns merge. The existing hosted acceptance owner obtains the exact
dev merge SHA from that PR and the deployment manifest before running this probe.
No local test or source merge is a hosted acceptance claim.

## Hosted read-only acceptance

Resolve the current environment origin from §3.1 of
`docs/deployment/vm-dev-staging-prod-management-plan.md` and its hosted manifest.
Use the existing authenticated operator token in the two environment variables
below; do not print or commit the token. Once the exact merge is deployed:

```bash
PANTHEON_ACCEPTANCE_BFF_ORIGIN=<current-origin> \
PANTHEON_ACCEPTANCE_BFF_TOKEN=<existing-operator-token> \
python3 docs/deployment/evidence/MEETING-CHAIR-QUALIFIED-SUMMARY-20261130/acceptance.py
```

This performs exactly one GET of the existing BFF meeting detail, at most 1 MiB
and 15 seconds, with redirects disabled. It verifies W49's exact historical ID,
REVIEW/model_output_missing, the recorded reason within the conclusion, no
proposal/new action, and the rejected invalid review. Record the receipt alongside
the hosted exact deployment identity. No meeting is rerun and no private preround,
provider replay database, operator review or grant is read or changed.

For an ordinary *natural future* no-proposal/no-new-action meeting, run the same
script with `--future --meeting-id <id>`. Compare its public conclusion to that
meeting's authenticated provider output during normal observation; verify the
next schedule, preserved no_action_reason, completed_no_proposal, no new work and
no spurious missing-output cause. Do not use an explicit intentional REVIEW or a
meeting with legitimate adopted work as the future no-action fixture. The existing
meeting/action followthrough probe retains its own work-execution contract.

## Runtime budget and residual findings

No new job, table, queue, row, model call, store, retention policy or cleanup.
The existing closure runs once per natural meeting; current catalog limits remain
3 meetings/persona/ISO week and 16 calls/meeting, 5 in the two-person/two-round
regression. Three hosted trading personas imply at most 9 scheduled meetings/week
(~1.3/day), with explicit operator meetings on their existing budget.

Only an existing summary value changes: <= one outer summary per affected
closure, copied through the existing meeting snapshots, summary memo, minutes and
memory writeback fields. The actual sanitized W49 public summary is about 1 KB;
its exact UTF-8 size and existing reason size are in evidence.json. No historical
GET persists the appended text (zero bytes/day). The existing no_action_reason
schema limit remains 2000 characters; no new prompt/output limit is claimed.

Residual finding for the coordinator: there is no verified public-summary length
cap or whole-store retention cap in QualifiedContribution, ConsultMemo or
ConsultationStore. Therefore a hard maximum bytes/day for summary preservation
cannot honestly be asserted. Existing lifecycle/memo/outbox writers are already
registered in docs/operations/storage-manifest.json as unreviewed under RC3 WP3.1;
whole-writer measurement remains RC3 WP3.3. This task leaves those writers and
cleanup unchanged. For summary size S and affected meetings M/day, incremental
summary text is O(M*S) in the existing bounded-count closure copies, not additional
records. The coordinator should attach the missing summary cap to that existing
class; the 2000-character operator-review or no-action-reason limits are not a
summary cap. This residual is not a new one-off task or a claim of bounded storage.
