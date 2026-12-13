# Tests do not assert on measured real elapsed time

Status: active rule, enforced by `scripts/check_test_wall_clock.py` (job *Test inventory guard* in `.github/workflows/branch-ci.yml`).
Task: TEST-WALL-CLOCK-GUARD-20261209.

## The rule

A test must not assert on measured real elapsed time or CPU time.

That means no `assert` and no unittest `assertLess`, `assertLessEqual`, `assertGreater` and so on whose operands
come from a real clock read: `time.monotonic`, `time.perf_counter`, `time.time`, `time.process_time`,
`time.thread_time` (and their `_ns` forms), `datetime.now`, `datetime.utcnow`, or event-loop `time()`, read
directly, through a local name, or through a helper in the same module that returns such a value.

Why: a required check that compares a measurement to a bound passes on an idle machine and fails under CI load
(0.252 s and 0.258 s against `< 0.25` in `test_mgmt_load_005_read_concurrency.py` on 2026-12-08). Each such failure
was fixed one line at a time more than thirty times between 2026-10-08 and 2026-12-08 (for example
SOURCE-INGEST-MULTIPROCESS-TEST-FLAKE-20261008, CI-REQUIRED-CHECK-TIMING-FLAKES-20261123 and R2/R3,
TRADE-JOURNEY-CAPACITY-TEST-NO-WALL-CLOCK-20261128, CI-INBOX-DEADLINE-TEST-EVENT-PROOF-20261129,
MARKET-DATA-BUDGET-TIMING-OFF-REQUIRED-PATH-20261203) and the next one appeared.

## What to use instead

| The test claims | Prove it with |
| --- | --- |
| something does not block, or two things overlap | an event proof: the slow side waits on a `threading.Event` / `asyncio.Event`; the test shows the fast side finished while the event is still unset, then releases it |
| a timeout, deadline or backoff is honoured | a patched or injected clock (`monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))`, or a constructor clock) and a recording sleep; assert on the recorded values |
| something is cheap or bounded in cost | a structural count: calls, queries, rows read, bytes, pages; or an opt-in benchmark that no required job runs |
| the code under test must not hang | a wait timeout on `Event.wait`, `join` or `future.result` that is **not itself asserted**: if it expires the test fails by itself |

Examples already on `dev`: `services/control-plane/bff/tests/test_meetings_human_inbox.py` (event proof),
the trade-journey capacity test (opt-in timing), `services/source_ingestion/tests/test_scheduled_connector.py`
(injected clock). No fake-clock library is used in this repository; use `monkeypatch`.

## What is not a fix

Retries, `flaky` / rerun markers, raising the threshold, a longer margin, and skipping the test do not remove the
dependence on the machine. They are not accepted as the replacement.

## What the check does

* Reads test sources with `ast`; never imports or runs them.
* File set: `scripts/ci_test_inventory.py` tracked test files minus the exemptions in
  `docs/operations/ci-test-inventory.json`.
* Not flagged: a patched clock (`monkeypatch.setattr` / `mock.patch` of a clock name in the function or an
  enclosing one), an injected clock, and wait timeouts. A clock value placed in a dict under a non-duration
  key (a token expiry) or passed as an argument to an unrelated call does not count as a measurement.
* Polling waits with deadlines and real sleeps used to order events are not in scope of the rule, but
  `assert time.monotonic() < deadline` is an assertion on a clock and is flagged like any other; replace it with
  a failing wait (`pytest.fail` after the loop) instead of an assertion on the clock.
* A test that freezes a module clock must also make sure that real waits derived from that clock (for example
  `Event.wait`, `Lock.acquire`, or `future.result` timeouts computed from a frozen logical deadline) and the
  thread pools it blocks cannot run out on a slow runner; the assertion guard does not detect this form.

## The baseline

`tooling.json`, `bff.json`, `source-data.json`, `other.json` list the assertions that exist today. The area is chosen by one
path-prefix table in the script (`AREA_PREFIXES`): `services/control-plane/bff` is bff; `.orchestrator` and
`scripts` are tooling; `services/source_ingestion`, `telemetry`, `search`, `memory`, `knowledge`, `incidents`,
`registry`, `loop-control`, `foundation` and `reconciliation-drift` are source-data; everything else is other.
Each area is cleaned up by one sweep task named in its entries
(TEST-WALL-CLOCK-SWEEP-TOOLING / -BFF / -SOURCE-DATA / -SERVICES-20261209).

An entry is `path`, `function` (qualified name, no line numbers), `count`, `sweep_task`. An entry may carry
`"allowed": true` with a `reason` only when the flagged expression does not bound elapsed time (a stored
timestamp compared to `now`, say).

The check fails when

* a flagged assertion is not in the baseline or exceeds its count: fix the test as above, do not add an entry;
* an entry is stale: its count is higher than found, or its file or function is gone (or the file is now exempt).
  Lower the count or delete the entry.

So the baseline only shrinks; delete a JSON file when its last entry goes. CI never rewrites the baseline.
`python3 scripts/check_test_wall_clock.py generate` exists for a person to regenerate after a deliberate change
(it keeps `allowed` entries and their reasons); review the diff by hand.
