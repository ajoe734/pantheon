# CONSULT-CHAIR-ORIGINAL-RETURN-20261203

RC2 WP2.3, original owner chain `MEETING-ACTION-ADOPTION-AND-REVIEW-20261123`.
Source validation is local. This directory contains no fresh hosted fix proof.

## Historical observation

The two `qinghe-dec3-*.json` files are unchanged owner-read captures from
`/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/persona-meeting-openclaw-20261203.LFTW4k9a/ordinary-20261203-47058752143/`.
At 10:09–10:11 UTC on December 3, Root `47058752143` served FE
`7c8db4d5a5f47d6dc05e3c6ade59053fbf273f8c` with expected and actual BFF
`aec6ccbf0614165aa3b461a734b38b48de4a3668`.

The original W48 ticket `rt-action-978778a2e816de5292558b64c31fb79e`
was submitted at revision 1 and returned at revision 2 by genuine chair meeting
`mtg-1c19d48e07b2e695`. Its note is
`note-action-ad644ba5841d1d375347c42864cc1125`; the submission packet is
`ooda-persona-5a4f312b372a844dad1134b68a043bdcfae89b2004657fb5d64e32b2e662895e`.
The chair's recorded reason explicitly instructs amendment on the same ticket.
The newly issued `rt-action-5ee04f8ab2ab649d87a377035cdac83e` nevertheless has
exactly that original ticket ID as its source, and is open at revision 0.
Both belong to `persona-2448c7053e33ea48da47`, its pool and artifact
`artifact-persona-paper-06d4775a9b6a8f63b311`.

`historical-validator-replay.json` is the prior controlled local validator replay,
not an additional production event. `replay.py` reruns those exact historical
identities and assignment fields with explicitly synthetic local evidence and
case references. `replay-result.json` demonstrates the corrected validator:
original return retained, colliding assignment refused, independent work retained,
repeated independent source refused. No Research write or model turn occurs.

## Source behavior and replay

The chair prompt directs corrections to `action_reviews`: original action ID,
submitted revision, exact criterion, cited submitted evidence and an actionable
reason. `actions` is reserved for distinct work. The schema documents that
identity boundary; syntactically valid mixed output reaches the normal validator,
which can refuse one action without dropping the valid review.

Adoption and dispatch reserve Research's exact canonical ticket namespace:
`rt-action-` plus 32 lowercase hexadecimal digits, plain or prefixed with
`meeting_action:`. This is the deterministic identity issued by
`ResearchWriteOwner._create_meeting_ticket`; no shared identifier validator
exists to import. A reference outside the loaded page receives
`source_action_id_is_unresolved_research_ticket_reference`, whether the page
has more rows or its read is unavailable/denied. No ticket existence lookup,
continuation scan, cross-tenant read or invented review is performed. Foreign
and nonexistent canonical IDs receive the same diagnostic. Noncanonical source
IDs remain available for independent work, and prior ticket citations remain
valid evidence when actually read.

The same boundary also compares `source_action_id` against the IDs in the already
tenant/series-scoped Research snapshots (including the existing `meeting_action:`
context identity), preserving legacy loaded IDs. It never infers intent from prose. Prior research may remain
in `source_refs`, and distinct work may have the same assignee. Malformed action
collections are reported without suppressing independently valid reviews. Existing
revision/criterion/evidence/duplicate-review checks continue to refuse unread or
ambiguous reviews without manufacturing a disposition.

Frozen unfinished decisions from older writers receive the same identity guard.
An undelivered collision returns a visible terminal `state=rejected` and
`rejection_reason`, with no Research POST and no ledger insertion. Other actions
and valid reviews still dispatch through their existing keys. Existing acknowledged
ledger or stored meeting receipts remain historical evidence. They are never
relabelled completed or deleted. An old saved request without an acknowledged
receipt gets a scoped GET of its deterministic Research ticket identity:

- A matching existing owner receipt is retained, including an open duplicate.
- A 404 permits refusal without a new POST.
- An unavailable, denied or mismatching receipt stays visibly pending; valid
  reviews are still delivered before the existing close retry reports pending.

Normal repeated output and process restart reuse the frozen decision, ledger
and Research CAS/idempotency keys. Local tests cover lost POST and PATCH replies,
one return event, one distinct new ticket, and no further POST/PATCH once the
receipt is acknowledged. A lost response can require replay of an independent
request under its unchanged idempotency key; it cannot create a second ticket.
No async preparation, native child, P0-B rollout, trading or capital path changes.

The cached human-receipt follow-up restores the ordinary replay order: validate
the human assignee and bounded human requirement before reading an ordinary
cached receipt. An unresolvable target or invalid requirement stays
`dispatch_pending` with its existing specific error, without copying the cached
ticket into the frozen action or calling Research. A valid operator assignment
still replays `open`. Historical identity-collision receipts retain their earlier
readback exception, even with invalid human fields; the ledger remains unchanged
and no ticket is re-dispatched. Sixteen regression controls cover both paths,
all six invalid requirement shapes, the unresolvable target, the valid operator,
and repeated restart from the original frozen action. Before this repair, seven
ordinary invalid cases failed while the nine positive/history controls passed.

The unchanged supplied capture `8340-paged-prior-identity.json` and external
`replay-chair-paged-prior-identity.py` captured a controlled counterexample at
`a1fde34752f55e829c2615f79b0c9849cb543572`: the same actual original was refused
when loaded but adopted as new work on a later page in both plain and typed
forms. This continuation retains the historical followthrough verifier improvement
at that head. `replay.py` now covers both forms with ok/unavailable/denied page
reads, alongside valid independent work and refusal of an unread review.
The real-Research integration controls create two submitted tickets and read
the actual one-ticket page. An old frozen response cannot reissue the hidden
ticket; the loaded review and separate new work still dispatch once. Only after
the continuation page and evidence are read may the hidden original be returned.
Restart replay leaves one return per original and one independent ticket.

## Existing read-only acceptance and hosted handoff

`acceptance/probes/meeting-action-followthrough` continues to use
`check_chain` / `check_next_meeting`. M2's `new_work` now distinguishes independent
work, refused frozen actions and original-ID collisions. Issued M2 tickets are
read independently from Research and checked for identity, tenant, series, owner,
criterion and recorded sources. A valid return cannot conceal a duplicate.

After ordinary independent review and merge, the existing
`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112` owner must record the exact
served FE/BFF pair, confirm the Consultation service also serves the merged code,
and observe a **real new chair return** with independent original-ticket and
new-work owner reads. Source fixtures and the December 3 pre-fix pair cannot
attest that fresh hosted behavior. Use the existing authenticated GET-only probe;
do not trigger a product action to manufacture evidence.

## Residual findings and disposition

The historical duplicate is an outstanding Research obligation, open at revision
0 at the last supplied owner read. Its Research GET is
`/api/research/tickets/rt-action-5ee04f8ab2ab649d87a377035cdac83e`; the BFF proxy is
`/api/v1/research/tickets/<id>` and the existing Human Inbox link uses
`meeting_action:<id>`. The same-series Research list and Consultation minutes
already expose both originals and new work.

Research's `write_owner.py::_patch_meeting_ticket` routes all meeting tickets
through explicit revision-bound actions: start, request/provide input, recipient
recovery, submit, return and accept. An ordinary status PATCH is forbidden;
`canClose` and `canArchive` are false. There is no existing duplicate-cancel or
supersede action. The WP2.3 coordinator and Research write owner must resolve the
historical duplicate with an explicit authorized disposition. They must preserve
the genuine return, receipts, minutes and note provenance. This task neither
mutates hosted records nor calls an open duplicate completed. This residual is
attached to the existing WP2.3 register row and carried in the review handoff.
The unchanged supplied capture `qinghe-ordinary-runnable-preview.json` also shows the original
returned row and the open historical duplicate together on the ordinary Observe
path. Keeping that historical work on the original in ordinary prompt/read
context belongs to P0-C; blocking new duplicate adoption does not dispose of the
existing duplicate. The supplied `qinghe-8340-on-original-owner-history.json`
is historical owner-read evidence, not a fresh hosted fix observation. Both
captures are retained here with their original release and timestamps.

Validation initially hit host filesystem exhaustion (`ENOSPC`, root filesystem
100% used). One full Consultation attempt and one broader Persona loop attempt
failed; neither counts as a passing batch. Temporary test files were moved to
`/dev/shm/consult-original-return-validation` and only this worker's finished
pytest scratch directories were removed. Host storage pressure remains a
development-host operations / RC3 retention residual; this task performs no
broad cleanup or retention-policy change.

## Runtime budget

No new store, scheduler, recurring job, collection or write cadence. Existing
close-time bounds remain 8 actions and 8 reviews per meeting; 3 enrolled personas
at at most 3 scheduled meetings/week each give 9 meetings/week (72 possible
assignments/week, about 10.29/day), plus separately counted operator meetings.
Normal duplicate refusals add zero Research tickets/notes and zero ledger rows;
existing review writes remain one owner revision/history event per decision.
The old unacknowledged-request case adds at most one GET per colliding action
per retry (8/attempt), and only updates its existing ledger row on readback.

Ledger request/receipt shape, full-file replacement and temporary-file cleanup
are unchanged. Existing writer entries are in `docs/operations/storage-manifest.json`
(`meeting_output_dispatches.json`, Consultation lifecycle/outbox and RW-01/KW-02).
Whole-ledger and Consultation history retention remain unbounded RC3 WP3.1
obligations; this repair adds no TTL or deletion of open work. Rejections use the
existing bounded meeting action/rejection slots. A frozen refusal's extra fixed
diagnostic fields are under 256 encoded bytes/action, at most 2 KiB/meeting or
about 2.58 KiB/day at the scheduled maximum per snapshot; they replace attempted
dispatch fields and do not add lifecycle events. No additional persistent file
or table is introduced. The task evidence files are a finite source fixture set.
