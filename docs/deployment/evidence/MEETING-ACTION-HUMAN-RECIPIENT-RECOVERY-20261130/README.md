# MEETING-ACTION-HUMAN-RECIPIENT-RECOVERY-20261130

Owner Codex; independent reviewer Claude2. RC2 WP2.3, existing meeting action
follow-through; composes with merged source reader #8079 and return feedback
#8084. This packet contains local source/integration validation and the supplied
read-only hosted incident receipt. It does not claim deployment, a hosted human
response, or hosted acceptance. `MEETING-HOSTED-ACCEPTANCE-20261115` retains the
natural same-series meeting, genuine response, review and later result-use proof.

## Recipient authority

Persona proposes a concrete missing requirement; the trusted daily controller
chooses the same tenant's `operator` inbox, the existing direct Consultation
human-work convention. A model's optional legacy `human_actor_id` is ignored,
including omitted, service, Persona, invented and foreign identities. The prompt
explicitly leaves technical HTTP/auth/timeouts to the next daily owner retry.
The existing execution gate refuses requests when source reads have a technical
failure (including HTTP 400/403/503). Missing authorized source content can still
produce a specific evidence request. No extra retry loop or dispatcher exists.

Research enforces the boundary independently of the model and controller:
normal Persona/service callers cannot select named humans. Known internal
controllers and the assigned Persona cannot become human recipients. Named-human
support remains for an authenticated same-tenant human operator/admin acting as
the selecting authority, as already supported by Research's operator override.
There is no cross-tenant user directory in this owner: an operator must validate
that named recipient; a model or service cannot assert this authority. Tokens
with service/persona roles, even combined with operator, cannot delegate named
humans or authorize recovery. No issuer, audience, tenant selection, general
visibility or paper/live authority is changed. Historical named-human/direct
human assignments and their response paths remain intact.
For provide_input, the `operator` sentinel requires an actual human operator/admin;
an account merely named operator with human/viewer role cannot claim the inbox,
and service/persona tokens cannot supply a human response through operator role.
The named recipient's existing human/approver response remains supported.

## Existing-row recovery

The existing Research PATCH command accepts `recover_input_recipient` only from
a same-tenant authenticated human operator/admin. It requires the exact revision,
a bounded idempotency key and reason, a Persona-owned waiting ticket whose last
request event matches its current revision/request, and a provably internal old
recipient (the assigned Persona or the two existing action controllers). Unknown
names, including unknown services, are not guessed or bulk migrated.

`resolution=retry_persona` returns the original ticket to `in_progress` and its
original Persona after the operator verifies the failed reads. The previous
input_request remains in the immutable request event; the effective
`input_request` is cleared to null, including the recovery event snapshot, so
detail/list readers and the action card's current Persona next step cannot
append its obsolete recipient or technical failure reason. Exact replay,
including after the Persona submits its result, never restores that request.
No human evidence is invented. Alternatively,
`resolution=operator_input` requires a concrete `missing_requirement`, leaves the
ticket waiting, and sets its effective recipient to `operator`. It preserves the
original request in immutable prior history and records the operator's reason,
former/effective actor and resolution in one new transition. Neither resolution
creates a note, ticket, review or acceptance. Original assignment, source subject,
owner, ID, criterion and review feedback are unchanged. CAS/replay and the existing
history/byte bounds apply. Exact retries add no event, including after a later
human reply; stale or conflicting requests fail without overwriting newer work.

## Hosted handoff and once-only procedure

The supplied `hosted-before.redacted.json` is the coordinator's authenticated
read at 2026-11-30T10:15:21Z: Root 46279698137, BFF 7a71cef60, FE 14c5441fe.
The original ticket is `rt-action-16f4b51de06f6629684a6ab4402dbc5a`, tenant
`tenant-dev`, Persona `persona-ee7112a829d38b9135ac`, meeting
`mtg-34ee6bcfe9cf8d22`, revision 1, waiting for `consultation-svc`.
Operator ticket and inbox agree; unrelated viewer ticket read is 404. The existing
inbox operator override already permitted a response; that permission does not
make the service a human recipient. No hosted writes were performed for this task.

Coordinator, after the exact source PR is merged and both Research and Persona
services run that release, use the current origin from deployment plan §3.1 and
the existing legitimate operator's login/tenant. Verify the hosted manifest and
service versions, then GET `/bff/me`, the original ticket and its Human Inbox
detail. The reader must be the existing tenant-dev operator with operator/admin
role, not consultation-svc or a newly minted substitute. Save the exact original
history before mutation. If state/revision/recipient differ from the receipt,
stop this rev1 procedure and inspect current owner truth; never reset the row.

Verify the formerly failing source reader from the existing Persona runtime,
using its legitimate configured Consultation credential. This read-only snippet
performs one <=1-MiB meeting read with a 10-second timeout, outputs identifiers
and the case digest only, and never prints credentials or content:

```python
import os
from services.consultation.client import ConsultationServiceClient
from services.service_token_file import configured_service_token
client = ConsultationServiceClient(
    base_url=os.environ['PANTHEON_CONSULTATION_API_URL'],
    token=configured_service_token('CONSULTATION_SERVICE_TOKEN', os.environ),
    timeout_seconds=10, tenant_id='tenant-dev',
    service_actor='persona:persona-ee7112a829d38b9135ac')
m = client.get_meeting('mtg-34ee6bcfe9cf8d22', max_response_bytes=1048576)
assert m['tenant_id'] == 'tenant-dev' and m['meeting_id'] == 'mtg-34ee6bcfe9cf8d22'
c = m['case_file']
required = {
    'facts:strategy_pool:persona-ee7112a829d38b9135ac@6',
    'facts:member_virtual_book:artifact-persona-paper-a81b4fd15944698341aa',
    'facts:registry_entry:artifact-persona-paper-a81b4fd15944698341aa',
}
items = {i['item_id']: i for g in c['groups'].values() for i in g.get('items', [])}
assert c['digest'] and required <= items.keys()
assert all(items[r].get('status') != 'unavailable' and items[r].get('excerpt') for r in required)
print({'meeting_id': m['meeting_id'], 'case_digest': c['digest'], 'resolved_source_ids': sorted(required)})
```

If these reads now resolve, the original criterion permits the Persona to
record unsupported baseline/coverage metrics as unavailable without imputation.
Return the technical barrier to that Persona; do not demand invented performance
numbers from a human. Save the source verification receipt and use the existing
BFF operator PATCH path, forwarded to Research with the real caller identity:

```json
{
  "action": "recover_input_recipient",
  "expected_revision": 1,
  "resolution": "retry_persona",
  "reason": "Verified the three original meeting source reads through the tenant-scoped Persona Consultation client; return the technical read barrier to its original Persona."
}
```

With `OPERATOR_AUTH_HEADER_FILE` pointing to the operator's existing protected
Authorization header file, and the JSON above in `RECOVERY_JSON`, the single
write is:

```sh
curl --fail-with-body --silent --show-error \
  --header @"$OPERATOR_AUTH_HEADER_FILE" \
  --header 'Content-Type: application/json' \
  --header 'X-Tenant-Id: tenant-dev' \
  --header 'Idempotency-Key: recover-w48-16f4b51d-rev1-20261130' \
  --request PATCH --data-binary @"$RECOVERY_JSON" \
  "$ACCEPTANCE_BFF_URL/api/v1/research/tickets/rt-action-16f4b51de06f6629684a6ab4402dbc5a"
```

If a concrete authorized human source really remains absent, choose
`resolution=operator_input` instead, include `missing_requirement` describing
that exact evidence and a reason documenting the source read findings. Preserve
the former request in the saved and owner history. Choose one resolution once;
never reuse a successful key with a different body. For a lost reply retry the
exact same actor, body and key. A different/stale revision requires inspection.
Do not use provide_input to manufacture a recovery, rewrite persistence, accept
the ticket, create another action or run a synthetic hosted human reply.

GET readback must show the same ticket/tenant/owner/assignment and unchanged
prior events, revision 2 and one recovery event attributed to the actual operator.
Retry mode has no human input, no review, and required_actor=the original Persona;
its detail and meeting-linked list have `input_request=null`, its revision-1
request event is unchanged, and it is absent from the Human Inbox. The current
Persona next step must no longer append the former HTTP 400 request reason;
the next ordinary daily cycle reads/submits it under the original criterion.
Operator-input mode retains one inbox item for that ID/revision, the exact
concrete requirement and `can_respond=true`; only an actual authorized human
response may then provide_input and return that same ticket to its Persona.
Repeat the unrelated-viewer 404/list-negative proof. Keep all post-deploy receipts
with the existing hosted acceptance task and record the exact dev merge there.

## Read-only acceptance

The existing `acceptance/probes/meeting-action-followthrough` remains the single
GET-only product probe. Configure its existing operator/viewer dev-login secrets
via the approved environment, plus M1=mtg-34ee6bcfe9cf8d22, tenant=tenant-dev,
type=MT-1, subject=pool:persona-ee7112a829d38b9135ac, the naturally subsequent M2
and actual ordinary packet IDs. Run `python3 -I acceptance/probes/meeting-action-followthrough`.
A waiting request now joins the exact authenticated inbox detail, recipient and
revision. A service/Persona recipient is a violation even if an administrative
operator override says can_respond. A valid pending request remains pending;
recovery never counts as a response. Actual operator responses bind provided_by
to the real provider and its owner evidence, rather than to the inbox alias.
Reviewed evidence and later decision/next-meeting proofs remain required.

At most one extra GET per waiting original (<=8 adopted actions per meeting;
the validator's defensive <=24-action limit remains). The existing overall
96-request, 8-MiB-response, 240-second caps remain; pending/unavailable never pass.
No acceptance credentials were supplied to this worker; the supplied before
receipt is historical incident evidence, not a fresh post-deploy observation.

## Runtime budget and residual findings

The modified writer is already registered as `research.research_tickets` in
`docs/operations/storage-manifest.json`; no new store, table, recurring job,
queue, directory of runtime implementation or writer is introduced. Recovery is
an explicit once-only operator command for this historical incident; steady
scheduled growth is 0 B/day for recovery. Normal Persona requests use the existing
daily cadence and the original per-ticket event/size limits. Runtime measurements
and hosted-scale counts are in `runtime-budget.json`.

Residual findings for coordinator disposition: (1) the existing RW-01 whole-table
retention/DB maintenance remains unbounded under RC3 WP3.1; this repair neither
prunes obligations nor changes that policy; (2) the supplied original still awaits
post-deploy recovery and natural follow-through under RC2 WP2.3 and
MEETING-HOSTED-ACCEPTANCE-20261115; (3) no authoritative named-human directory is
available to this writer, so human operators retain responsibility for validating
named delegation. No unrelated product defect was found. This source work must
not be reported as accepted until its hosted probe passes.
