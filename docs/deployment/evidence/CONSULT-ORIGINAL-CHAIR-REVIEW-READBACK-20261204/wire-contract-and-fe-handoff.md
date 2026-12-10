# Wire Contract & FE Handoff: `CONSULT-ORIGINAL-CHAIR-REVIEW-READBACK-20261204`

Target downstream consumer task: **`FE-ORIGINAL-CHAIR-REVIEW-READBACK-20261204`** (`execute-plans`)
Register linkage: **RC6 WP6.4** (Research items / meeting tickets) linked to **RC2 WP2.3** (`MEETING-ACTION-REVIEW-EVIDENCE-BINDING-20261201`)

## 1. Shared Optional Read-Only Reference (`last_failed_chair_review`)

All four existing authorized consumer paths return the **exact same optional read-only object** under key `last_failed_chair_review` when (and only when) Research's current authoritative state for the ticket is `submitted` at an integer revision matching an unambiguous, unrecovered Consultation failed chair review in the exact same `(tenant_id, action_id, origin_meeting_id, meeting_type, subject_ref, submitted_revision)`:

```json
{
  "action_id": "rt-action-2062525f1f69efb40a3dee02571203bc",
  "origin_meeting_id": "mtg-9857b34f04dac356",
  "reviewing_meeting_id": "mtg-59471efd53feb455",
  "reviewing_meeting_href": "/management/meetings/mtg-59471efd53feb455?action=rt-action-2062525f1f69efb40a3dee02571203bc",
  "submitted_revision": 1,
  "reason": "invalid_review_criterion_or_evidence",
  "detail": "criterion_changed",
  "reviewed_at": "2026-12-03T10:08:00Z"
}
```

### Field Reference

| Field | Type | Bounds / Guarantees |
|---|---|---|
| `action_id` | `string` | Non-empty ticket/action ID (`<= 256` chars), matches the visible ticket/action |
| `origin_meeting_id` | `string` | Non-empty issuing meeting ID (`<= 256` chars), differs from `reviewing_meeting_id` |
| `reviewing_meeting_id` | `string` | Non-empty closed same-series reviewing meeting ID (`<= 256` chars) |
| `reviewing_meeting_href` | `string` | Canonical deep link `/management/meetings/<reviewing_meeting_id>?action=<action_id>` |
| `submitted_revision` | `integer` | Strict non-negative integer matching current Research `revision` |
| `reason` | `string` | Recorded safe code (`"invalid_review_criterion_or_evidence"`) |
| `detail` | `string \| null` | Recorded safe detail code (e.g. `"criterion_changed"`, `"incomplete_evidence_set"`, or `null` for legacy rows without `detail`) |
| `reviewed_at` | `string \| null` | Reviewing meeting `closed_at` (or `created_at` fallback), ISO-8601 (`<= 64` chars) |

**Never included:** raw unrecorded model chair decision (`accept`/`return`), model free-text rationale, private memory text, persona IDs, or trader identities. Effective ticket status/decision always remains Research's (`action_state`, `revision`, `review_decision`).

## 2. Where the Field Appears Across the 4 Existing Caller Paths

1. **Authorized linked Research list** — `GET /api/v1/research/tickets?meeting_linked=true`
   - Location: `data[i].last_failed_chair_review` (present only on matched submitted rows; omitted otherwise).
   - Readback availability: `meta.surfaces.chair_review_readback` (`{"status": "ok" | "unavailable", "source": "consultation", ...}`, omitted when the page had zero eligible submitted tickets).
2. **Single original Research ticket** — `GET /api/v1/research/tickets/{ticket_id}`
   - Location: top-level `last_failed_chair_review` (present only when matched; omitted otherwise).
   - Readback availability: `meta.surfaces.chair_review_readback` (omitted when ticket is non-meeting or not an eligible submitted ticket).
3. **Original issuing meeting** — `GET /bff/management/meetings/{meeting_id}` and `GET /bff/meetings/{meeting_id}` (e.g. `mtg-9857b34f04dac356`)
   - Location: `actions[i].last_failed_chair_review`, `synthesis.actions[i].last_failed_chair_review`, `data.actions[i].last_failed_chair_review`, `data.synthesis.actions[i].last_failed_chair_review`.
   - Readback availability: `meta.surfaces.chair_review_readback` (when submitted actions are evaluated or Research/Consultation lookup is unavailable).
4. **Reviewing meeting** — `GET /bff/management/meetings/{meeting_id}` and `GET /bff/meetings/{meeting_id}` (e.g. `mtg-59471efd53feb455`)
   - Location on prior-work card (current-revision-bound): `prior_actions[i].last_failed_chair_review` and `data.prior_actions[i].last_failed_chair_review` (supplied exclusively by Consultation's read-only projection and presented by BFF only when Research live state is still `submitted` at the matching revision and no subsequent effective chair decision superseded it).
   - Separate factual meeting-level list of actual saved review attempts recorded by THIS meeting: `prior_action_review_failures` and `data.prior_action_review_failures` (`List[FailedChairReviewRef]`, supplied exclusively by Consultation's read-only projection and filtered by BFF for caller visibility; empty `[]` for index-only proposal rejections such as `mtg-b6daec0bc86b1651`, open rev-0 rejections such as `mtg-c7bc36c4e4522551`, recovered reviews such as `mtg-10c3352ec89c3bfd`, and legacy Consultation payloads).
   - Existing `conclusion` 5-field aggregate (`proposal_count`, `adopted_action_count`, `rejected_action_count`, `has_dissent_memo`, `convened_by_kind`) is **strictly unchanged**.

## 3. Outage / Legacy Fallback Semantics for FE

- **Single derivation owner:** Only Consultation (`ConsultationStore` / `PostgresConsultationStore` read-only projection) determines both active `last_failed_chair_review` and historical `prior_action_review_failures`. BFF validates wire fields, caller visibility, and Research's current submitted revision without re-deriving from `rejected_actions` and without issuing a secondary lookup call on meeting detail (`1` Consultation `get_meeting` call per meeting detail page; `<=1` bounded batch lookup on linked Research pages with visible submitted tickets, `0` on empty/ineligible pages).
- When Consultation lookup is unavailable/unconfigured, Research `live_owner_status` is unavailable on a meeting card, or a legacy Consultation meeting detail omits `chair_review_readback`, the ticket / meeting route still returns **HTTP 200** with all ordinary fields intact, omits `last_failed_chair_review`, and sets `meta.surfaces.chair_review_readback = {"status": "unavailable", "source": "consultation" | "research", "reason": "<safe_code>", "snapshot_at": "..."}`.
- On legacy servers (where `chair_review_readback` is absent or `unavailable`), FE must fall back cleanly to ordinary submitted next-step wording without assuming either a failed review or a proven absence of prior reviews.
- On `detail === "criterion_changed"`, FE renders that the previous chair review in `reviewing_meeting_id` did not take effect because the acceptance criterion did not match, links to `reviewing_meeting_href`, keeps `submitted` state and existing issuing-meeting link, and indicates the chair must re-review (never implying worker resubmission or a business return/acceptance).
