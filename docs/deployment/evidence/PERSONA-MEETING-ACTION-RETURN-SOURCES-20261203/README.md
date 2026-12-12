# Returned work: reviewing sources on the original ticket

Task: PERSONA-MEETING-ACTION-RETURN-SOURCES-20261203. RC2 WP2.3.
Owner Codex; independent reviewer Claude. Source delivery targets `dev`.

A returned Research ticket now follows Research's recorded `review_source` with
its existing tenant-scoped Consultation client. It admits the reviewing case only
when a closed, same-tenant, same-series meeting has the original ticket's exact
submitted revision, owner, criterion and evidence checksums and its structured
chair decision matches Research's independent return. No lookup is chosen from
model text. Issuing and reviewing snapshots remain identifiable, and the previous
submission remains rejected work to correct, outside the source allowlist.

The existing proposal path resolves references against every supplied snapshot,
then writes the complete canonical identity (kind, artifact ID, digest, meeting
and case ID) through the unchanged Research note writer. Equal IDs cannot choose
a snapshot implicitly. Distinct legacy IDs remain usable. Digest swaps and ambiguous
IDs fail explicitly. Public case scope/visibility/test flags are checked; frozen
Search excerpts additionally require the Source provenance check below. Available independent
sources survive a missing issuing item; a correction then has to cite its verified
replacement. Permission failures still fail closed.

The normal subsequent Consultation reader resolves the stored note's references
against its issuing meeting and the actual return preceding that note's submission,
using Research lifecycle history. A newer return/accept does not replace a note's
historical snapshot. Source failures are named per reference while independently
usable sources survive. This uses existing Consultation/Research reads, not a
second registry, service, queue or writer.

The review return on head `28cf8f455` demonstrated that case flags alone did not
exclude three historical Search fixtures from the November 30 meetings (six
admitted references across two cases). `archived-search-provenance.json` retains
the three actual GET-only provenance receipts and the rejected-head replay.
The existing tenant-bound Source Ingestion knowledge-object GET now verifies each
archived Search ID, tenant metadata and exact recorded evidence bundle, then
applies `services.search.filters.is_test_origin_record` to that Source object.
Fixture connector/content provenance causes `test_source_forbidden`, regardless
of excerpt wording. The frozen meeting stays unchanged. The ordinary Persona
source reader and independent Consultation note reader apply the same check;
the latter does not trust the earlier submission's admission.

The claim is limited to recorded public-case flags and Source knowledge-object
provenance understood by that deployed classifier; it is not universal detection
of synthetic content. No text matching or blanket exclusion of Search is used.
Tests reconstruct the three recorded Source identities/provenance through the
real Source builder, repository, strict tenant authenticator and existing GET
route. An independently built ordinary Source object with comparable text passes
both submission and independent readback, including PostgreSQL correction,
lost-response retry and owner restart. These remain local controlled tests.
Source refusal, missing credentials, tenant/bundle mismatch and unavailable
ownership have fixed explicit reasons; independent usable facts remain visible.
Persona uses its existing `PERSONA_SOURCE_INGEST_SERVICE_TOKEN` (or existing pool
read token). Consultation uses an existing configured Source read token only;
without one, archived Search is explicitly unavailable, never silently admitted
and never read with a fabricated or borrowed Persona credential.

## Evidence and limits

* `hosted-public-sources.json` is a GET-only projection read on December 3 from
  the existing Persona principal: Qinghe's real returned ticket, issuing case
  `mtg-dab680d691cfab61` (pool version 8), reviewing case
  `mtg-1c19d48e07b2e695` (version 14), and the submitted note. The member-book ID
  is equal across cases and their owner digests differ. The case projection
  includes only public action sources; its recorded digest identifies the full
  owner case, not a recomputed digest of this reduced projection.
* `read_hosted_sources.py` reproduces those fixed GETs within the existing Persona
  container. It never calls a model, submits, edits or returns hosted work.
* Tests use the real owner projection for an in-memory reader/planner check.
  PostgreSQL execution tests use the same public snapshots with isolated local
  tenant/persona/ticket bindings, the real Research HTTP routes and owner, the
  ordinary Persona broker-record/controller path and independent Consultation
  readback. The production Consultation source reader uses `consultation-svc`
  for both snapshot GETs, authenticated separately from the Persona principal.
  The model and Consultation HTTP fixture are doubles; these tests do
  not claim a natural model event or hosted product acceptance.
* The read-only followthrough report adds `return_sources`: accessible evidence
  in ordinary Observe is distinct from a natural same-ticket resubmission whose
  stored note actually cites that evidence. Historical packets without the new
  fields remain `legacy_unrecorded`. Existing return/submission proof still
  requires its original owner/cycle/case joins.

## Runtime and retention budget

No new recurring job, service, table, queue, permission, event type or persistent
writer. The existing daily Persona cycle has the same page size (4 runnable and
4 result tickets), 3 bounded Research list reads, <=8 original/human source reads,
<=8 prior-note reads per runnable ticket and <=8 result reads per result ticket.
Returned work adds at most one reviewing-meeting GET per runnable ticket (4 per
Persona cycle, 12 for the three enrolled trading Personas/day). Issuing and
reviewing reads share one per-Observe cache, including failures: <=8 distinct
meetings x1 MiB response, 10 s/read; no cross-cycle cache or persistent copy of
whole meetings. Existing detail projections may separately refresh live action
status through their existing owner reads; frozen snapshots are used for proofs.

Archived Search adds at most 64 unique tenant-bound Source GETs per Observe or
independent readback invocation, sharing successful and failed receipts across
all tickets/snapshots. The Source allocation has one 10 s admission window from
its first lookup; each socket timeout uses only the remaining allocation. After
expiration, remaining sources report `search_source_read_budget_exceeded`.
Each response is capped at 1 MiB; only small eligibility receipts (bounded IDs,
bundle, test/public booleans or fixed failure reason) survive in this invocation's
cache, not Source text. At three enrolled daily Personas this is <=192 GETs/day,
<=192 MiB/day worst-case transferred, zero persistent growth; existing meetings
and on-demand independent reads each retain the same per-invocation cap. This is
request-driven read traffic, not a new recurring job or stored cache. Receipts
are released at the end of the existing call. No new write or cleanup is added.

Up to 8 reviewer public items are projected per ticket, each <=800 excerpt bytes;
extra items carry `has_more`. Together with the existing issuing sources, the
unchanged 192 KiB Observe and 64 KiB action-case ceilings remain hard limits.
Duplicate case fields become prompt anchors. Only duplicate prior-work previews
and source excerpts are shortened when necessary; checksums, source IDs, return
reasons, owner/revision and obligations survive. Repeated snapshot fields can be
grouped by digest in a large prompt; the host still fills identities exclusively
from the full stored allowlist. Omitted previews are explicit, never evidence of
having read their contents. The unchanged broker turn ceiling is 64 KiB.
`budget.json` measures four returns, each with 8 issuing +8 reviewer +8 prior refs
and a 2000-character CJK reason. Stored Observe retains all bounded previews.

The existing immutable Research note remains one note per correction revision,
using its deterministic ticket/revision key; retries write zero additional notes.
At most 6 cited sources plus the existing execution provenance; the complete note
command remains <=14,000 bytes and the owner retains its 16 KiB/128-notes-per-ticket
caps. At hosted scale, at most 4 fresh correction proposals per Persona daily
cycle means <=12 fresh notes/day (<=168,000 command bytes/day); the existing
<=4 recovery plans per Persona can additionally create <=12 previously uncreated
notes/day, still within the same ticket lifetime caps. This delta adds snapshot
fields inside those existing bytes, without adding a note, row or event per
correction. One final packet gains at most the existing 192+64 KiB action
allocations (<=768 KiB/day over three Personas), within its existing retention.

Writers are already registered as `research.research_notes` and
`/data/bff/ooda_packets.json` in `docs/operations/storage-manifest.json`.
Packets retain their existing 30-day/1000-record compaction and replay watermark.
Research evidence retains its existing immutable obligation/audit retention and
128-note ticket cap; whole-table retention is still unbounded under RC3 WP3.1.
There is no new cleanup worker or speculative evidence deletion.

## Residual findings and hosted handoff

* Natural resubmission of Qinghe's original hosted ticket, an independent later
  chair readback and later decision use remain with
  PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112. No hosted correction was
  manufactured. This task is a source repair; no deployment/acceptance claim.
* The historical duplicate `rt-action-5ee04f8ab2ab649d87a377035cdac83e` remains an
  owner disposition obligation in the same WP2.3 register row; this task makes
  no hosted mutation. P0-C retains native child execution/meeting suspension.
* Existing Research whole-table retention and existing Consultation detail
  live-status fanout remain their RC3/owner obligations; this task preserves
  those readers and caps, without a new table or fanout mechanism.
* Consultation has no newly issued Source principal in this change. If the
  deployed consumer has no admitted Source credential/base URL, archived Search
  readback reports `search_source_owner_unconfigured`; deployment observation
  remains with the existing RC2 hosted acceptance owner. Independent facts and
  note content remain readable. This task does not expand permissions to hide
  that configuration boundary.
