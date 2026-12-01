# Anonymous meeting action references

RC6 WP6.2 follow-up to owner display PR #8110. Owner: Codex; independent
reviewer: Claude2. This candidate changes the existing BFF projection only.
It has not been deployed or accepted on hosted dev.

The existing anonymous actor projection now discovers actor identifiers before
removing their fields, including typed owners and nested live Research snapshots.
It replaces those identifiers in review prose with `#?`, retaining the condition,
meeting type, scope, punctuation and week. It withholds actor-qualified source
references instead of inventing replacement evidence targets. Safe citation IDs,
links and technical metadata survive; an unsafe href on a safe evidence ID is
removed so the consumer can resolve the original safe ID. A reference with no
safe identifier is withheld. Human-owned records retain ordinary actor fields.
Public roster shaping, operator original evidence, private/trader/tenant filters,
Research storage and ticket authorization remain their existing owners.

Fixtures use synthetic identities and preserve unrelated artifact IDs and longer
identifier prefixes. Tests exercise original, synthesis and explicit-null fallback,
prior actions, nested live state, same-tenant evidence, human work, original ticket
identity, actual research/advisory eligibility, anonymous round mapping and source
immutability. The normal consumer remains execute-plans `src/lib/bff-v1/meetings.ts`
and `src/management/pages/meetings/MeetingActionCards.tsx`. No frontend source changes.
Its ticket-readback identity defense still serves its separate direct-ticket input.

## Reproduce

From the Pantheon task checkout, with a Python environment containing BFF test
requirements and an existing execute-plans checkout containing npm dependencies:

```bash
$PYTHON -m pytest -q services/control-plane/bff/tests/test_meetings_views.py services/control-plane/bff/meetings/test_client_execution_state.py services/control-plane/bff/tests/test_management_display_names.py
node docs/deployment/evidence/BFF-MEETING-ACTION-ANONYMOUS-REFERENCES-20261201/read-ui.mjs "$FRONTEND" "$PYTHON"
git diff --check
```

`read-ui.mjs` builds the existing normalizer and card in memory, feeds the BFF's
synthetic projection to Chromium, opens the real technical disclosure, and checks
review text, permitted evidence hrefs and the original ticket href for both roles
in English and Traditional Chinese. All browser requests are intercepted; no
credentials, remote service or frontend source writes are needed. `ui-read.json`
records the exact frontend source commit. This is local component evidence,
not hosted full-page acceptance.

## Hosted acceptance and residual findings

The pre-change observation is
`/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/meeting-followthrough-20261130.1uo81kGt/w48-browser-20261201T112632Z.json`.
On Root 46602999841 (BFF `82426939a355e03bdd9babb41fb2f06290caf167`,
FE `84ab1549435b122f5e553108b57211c26e55ae5c`) operator ownership and the two
capabilities passed; viewer round mapping was protected but action text leaked.
The paired field audit `w48-original-viewer-action-field-audit-root37.json`
identified `action.next_review`, `action.source_refs[]`, and
`action.live_owner_status.ticket.next_review`. These observations diagnose this
candidate; they do not accept it.

After the governed paired-dev release, the coordinator must reuse
`browser-w48-read.mjs` from that directory with the current manifest FE/BFF/Root
and the two existing scoped sessions (credentials supplied privately on stdin).
Use `MEETING_CHECK_REGISTERED_OWNER=1`, the `hosted` surface and a bounded run.
Check the same original meeting `mtg-9857b34f04dac356` and original ticket
`rt-action-2062525f1f69efb40a3dee02571203bc`: operator names and research/advisory
limits, anonymous viewer review conditions, protected round labels/mapping,
permitted evidence targets and existing ticket-detail access. Also inspect the
viewer detail's raw references and nested snapshot, and open the technical
values; a main-path label alone is insufficient. Record served manifest and
steady-service identity and the probe's terminal result. Do not create a new
meeting/ticket, tick a cycle or change a Research record for this read-only check.

Residual obligations handed to the RC6 WP6.2 coordinator:

- Hosted proof is pending the candidate's independent review, merge and governed
  paired release. No new hosted observation was made by this worker.
- The prior hosted browser run stopped at viewer anonymity before reaching its
  ticket-detail check. Candidate viewer ticket-detail visibility must still be
  observed; source projection does not change that authorization boundary.
- December 1 lessons/reason acceptance and the original work's open/submission
  state remain independent of this projection repair; no claims of loop completion.

## Runtime budget

Projection only: zero recurring jobs, persistent writers or extra network calls.
Hosted cadence, size/count, daily growth, cap and cleanup: not applicable; zero
new runtime bytes/day and zero objects. Evidence files are bounded, task-scoped
repository artifacts; local browser temporary profiles are closed in `finally`.
