# Freshness incident replay

Owner: market-data coordinator `cb4f6795`. Worker scope is source delivery;
workers do not access hosted. After the first Root serves the change, the owner
runs this against an immutable source-ingest data snapshot mounted read-only.
This is an offline historical replay, not a new collection or a live health check.

The clock is fixed at `2026-12-02T16:10:00Z`. The probe streams
`ingest_schedule.jsonl`, `connector_config.jsonl`, and `connector_schedule.jsonl`.
It reconstructs runs, receipts and watermarks at/before that clock, using the
snapshot's connector metadata and schedule policy. Supply the incident snapshot
if later journal retention has removed its receipts. Configuration history is
not reconstructed: use a capture with the incident policy, and set the two
numeric options to the served service's values if they differ from defaults.

The baseline is the actual `runtime.py` from origin/dev commit
`61046bd01bead95fa84aff1bfc37f2f676f61e84`, pinned by SHA-256. Only its original
freshness method is compiled; unchanged helpers come from the served service.
The second evaluation uses the service's real current method. Both receive
identical actual receipts and policy. No store/runtime constructor is called,
so no locks, initialization, writers, requests or jobs are created.

Before entering the offline container, materialize the baseline from a source
checkout that has that commit (this writes one local input file, not hosted data):

```bash
git show 61046bd01bead95fa84aff1bfc37f2f676f61e84:services/source_ingestion/runtime.py > /tmp/source-freshness-baseline-runtime.py
```

Read the current hosted manifest for the exact served source-ingest image.
Set `SERVED_SOURCE_INGEST_IMAGE` to that immutable image digest and
`INCIDENT_SNAPSHOT` to the absolute path of the immutable snapshot. Run on the
host that holds the snapshot; no deployment, service restart or hosted mutation:

```bash
timeout 180s docker run --rm --pull never --network none --read-only \
  --memory 1g --cpus 1 \
  --cap-drop ALL --security-opt no-new-privileges \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -e PYTHONPATH=/workspace \
  -w /workspace \
  --mount "type=bind,src=${INCIDENT_SNAPSHOT},dst=/snapshot,readonly" \
  --mount type=bind,src=/tmp/source-freshness-baseline-runtime.py,dst=/baseline-runtime.py,readonly \
  --entrypoint python "$SERVED_SOURCE_INGEST_IMAGE" \
  /workspace/docs/deployment/evidence/SOURCE-FRESHNESS-NEWEST-VALID-RECEIPT-20261202/replay_hosted.py \
  --snapshot-dir /snapshot --baseline-runtime /baseline-runtime.py
```

`-e PYTHONPATH=/workspace` and `-w /workspace` ensure `services.*` imports resolve when Python executes the probe script by path inside the served image. The incident receipt (`ingest-3ec22b9a1f2f`, status `completed`) is matched by the collector bundle run label after the final `#` of its cursor watermark (`status-recollect-2025-12-02`); any other label or a watermark missing `#` exits 77. If running the committed `origin/dev` probe against an already-served image built before the probe-only update, bind-mount the committed `replay_hosted.py` read-only and pass that mounted path instead of `/workspace/.../replay_hosted.py`.

Exit 0 requires baseline `stale` and served code `fresh`, a current-session
source timestamp, and unchanged completion/run/scheduling/failure fields.
The output records input hashes and runtime hashes without dumping config or
evidence bodies. Exit 77 means the retained snapshot lacks incident inputs;
it is unavailable evidence, never a pass. Exit 1 means a mismatch; exceptions,
timeouts and killed containers also fail. Never run a backfill just to manufacture
the incident. Record terminal output, exit code, Root identity and the served
image digest in the owner's acceptance record.

Runtime budget: no new recurring job or persistent writer. Probe cadence is
one manual invocation after delivery; three read-only journal streams and one
bounded JSON summary on stdout per invocation, zero runtime files and zero
storage growth/day. Memory retains target connector runs/receipts plus one
journal row. Docker `--rm` removes the stopped container; baseline input and
captured stdout are operator-owned task evidence, outside runtime storage.

Pending hosted replay is recorded explicitly in `evidence.json`; local synthetic
replay validates the executable but does not establish hosted acceptance.

Reproduce local executable verification with the provisioned Python interpreter:

```bash
.venv-pantheon/bin/python3 docs/deployment/evidence/SOURCE-FRESHNESS-NEWEST-VALID-RECEIPT-20261202/verify_replay_local.py --baseline-runtime /tmp/source-freshness-baseline-runtime.py
```

It creates temporary synthetic journals using the collector cursor watermark
format (`<timestamp>#<run-label>`), runs the actual replay under a Python audit
hook that rejects file writes and sockets, checks exit 0 (real cursor form),
exit 77 (wrong label, missing `#`, and missing incident receipt), exit 1
(baseline-fresh and candidate-stale), and the historical clock cutoff, verifies
snapshot bytes remain unchanged, then cleans the temporary directory. These
inputs are explicitly synthetic local tests.
