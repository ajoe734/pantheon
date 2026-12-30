"""Supervised Alpha Replication and Revalidation Loop Controller.

Reconciles approved StrategySpecs (desired state) to AlphaReplicationQueue (actual state)
and executes the AlphaRevalidationWorker to produce non-stub ExperimentRun records.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from services.research.alpha_replication.admission import ReplicationAdmissionStore
from services.research.alpha_replication.controller_state import ControllerState, ControllerStateStore, utc_now
from services.research.alpha_replication.queue import AlphaReplicationQueue
from services.research.alpha_replication.revalidation_worker import (
    CARD_EVALUATION_MAX_SECONDS,
    MARKET_WORK_DONE,
    AlphaRevalidationWorker,
)
from services.research.experiment_orchestrator.authority import ExperimentAuthority
from services.service_token_file import configured_service_token

REPO_ROOT = Path(__file__).resolve().parents[3]


class SeedLineageCounter:
    """Distinct seed ``source_id`` count, read incrementally from the append-only seed store.

    In-memory only (no cache file): keyed by the store's (st_dev, st_ino). An unchanged store costs
    one stat(); a grown store parses only the bytes after the last complete line already counted; a
    replaced or truncated store is re-read from the start. Lines are streamed, never loaded whole.
    """

    def __init__(self) -> None:
        self._identity: tuple[int, int] | None = None
        self._offset = 0  # byte offset just past the last newline-terminated line counted
        self._size = -1
        self._source_ids: set[str] = set()
        self.bytes_parsed = 0  # cumulative, for tests and evidence

    def count(self, path: Path) -> int:
        try:
            st = path.stat()
        except FileNotFoundError:
            self._reset(None)
            return 0
        identity = (st.st_dev, st.st_ino)
        if identity != self._identity or st.st_size < self._offset:
            self._reset(identity)
        if st.st_size == self._size:
            return len(self._source_ids)
        with path.open("rb") as handle:
            handle.seek(self._offset)
            offset = self._offset
            for raw in handle:
                self.bytes_parsed += len(raw)
                self._ingest(raw)
                if raw.endswith(b"\n"):
                    offset += len(raw)
                # an unterminated last line is counted now and re-read once it is completed
        self._offset = offset
        self._size = st.st_size
        return len(self._source_ids)

    def _reset(self, identity: tuple[int, int] | None) -> None:
        self._identity, self._offset, self._size = identity, 0, -1
        self._source_ids = set()

    def _ingest(self, raw: bytes) -> None:
        line = raw.decode("utf-8").strip()
        if not line:
            return
        payload = json.loads(line)
        if isinstance(payload, dict) and "source_id" in payload:
            source_id = str(payload["source_id"] or "").strip()
            if source_id:
                self._source_ids.add(source_id)


class _CardDraftHoldPass:
    """In-memory tally of drafts held for unserved gate inputs across one full cursor pass.

    Published counts are bounded by the number of catalogued datasets (no per-draft list, no new store).
    """

    def __init__(self) -> None:
        self._active = False
        self._held_ids: set[str] = set()
        self._missing_by_dataset: dict[str, set[str]] = {}
        self._last_full_pass: dict[str, Any] = {"held_drafts": 0, "missing_datasets": {}}

    def begin_if_start(self, cursor_before: str | None) -> None:
        if cursor_before is None:
            self._active = True
            self._held_ids = set()
            self._missing_by_dataset = {}

    def record_held(self, registry_id: str, missing_datasets: Sequence[str]) -> None:
        if not self._active:
            return
        key = registry_id or f"anon:{len(self._held_ids)}"
        self._held_ids.add(key)
        for dataset in missing_datasets:
            self._missing_by_dataset.setdefault(dataset, set()).add(key)

    def finish_if_wrapped(self, cursor_after: str | None) -> None:
        if self._active and cursor_after is None:
            self._last_full_pass = {
                "held_drafts": len(self._held_ids),
                "missing_datasets": {
                    ds: len(ids) for ds, ids in sorted(self._missing_by_dataset.items())
                },
            }
            self._active = False
            self._held_ids = set()
            self._missing_by_dataset = {}

    def snapshot(self) -> dict[str, Any]:
        return {
            "held_drafts": int(self._last_full_pass["held_drafts"]),
            "missing_datasets": dict(self._last_full_pass["missing_datasets"]),
        }


class ReplicationControllerConfig:
    def __init__(
        self,
        database_url: str | None = None,
        registry_url: str | None = None,
        interval_seconds: int = 60,
        max_ticks: int = 0,
        state_path: Path | None = None,
        data_dir: Path | None = None,
        seed_store_path: Path | None = None,
        authority: ExperimentAuthority | None = None,
        admission_store: ReplicationAdmissionStore | None = None,
        card_registrar: Any = None,
        card_matcher: Any = None,
        demands_provider: Any = None,
        dataset_resolver: Any = None,
        card_wiring_builder: Any = None,
    ) -> None:
        # Card-derived StrategySpec wiring (all optional; unset = no card path).
        # card_registrar: TemplateCandidateRegistrar; card_matcher(entry, demand)->bool is
        # the existing discovery scorer; demands_provider(tenant_id)->open demands;
        # dataset_resolver(binding)->governed dataset version.
        self.card_registrar = card_registrar
        self.card_matcher = card_matcher
        self.demands_provider = demands_provider
        self.dataset_resolver = dataset_resolver
        # card_wiring_builder() -> CardWiring, evaluated every tick by the production entry point
        # (main) so a mounted credential or dataset pointer that appears later enables the path and
        # one that disappears disables it, with the reason on the health file. Never a fallback.
        self.card_wiring_builder = card_wiring_builder
        # A card evaluation outlives the 240 s health window: while one runs, a thread re-saves the controller state
        # every ``evaluation_heartbeat_seconds`` for at most ``evaluation_max_seconds``; past that a hung evaluation
        # stops being refreshed and the container turns unhealthy.
        self.evaluation_heartbeat_seconds = float(os.getenv("ALPHA_REPLICATION_EVALUATION_HEARTBEAT_SECONDS", "60"))
        self.evaluation_max_seconds = float(
            os.getenv("ALPHA_REPLICATION_CARD_EVALUATION_MAX_SECONDS", str(CARD_EVALUATION_MAX_SECONDS)))
        self.memory_probe: Any = None  # tests only: () -> (rss_bytes, limit_bytes)
        self.card_draft_cursor: str | None = None
        self.card_draft_holds = _CardDraftHoldPass()
        self.card_admission_switch: Any = lambda: True  # production entry point installs the env switch
        self.card_path_status: dict[str, Any] = {
            "enabled": all((card_registrar, card_matcher, demands_provider)),
            "reason": None if all((card_registrar, card_matcher, demands_provider)) else "card_path_not_wired",
        }
        self.database_url = database_url or os.getenv("DATABASE_URL") or "postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon"
        self.registry_url = registry_url or os.getenv("PANTHEON_REGISTRY_URL") or "http://registry:8087"
        self.interval_seconds = int(os.getenv("ALPHA_REPLICATION_CONTROLLER_INTERVAL_SECONDS", str(interval_seconds)))
        self.max_ticks = int(os.getenv("ALPHA_REPLICATION_CONTROLLER_MAX_TICKS", str(max_ticks)))
        
        self.data_dir = data_dir or Path(os.getenv("ALPHA_REPLICATION_DATA_DIR") or "data/alpha-replication")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        
        self.state_path = state_path or Path(os.getenv("ALPHA_REPLICATION_CONTROLLER_STATE_PATH") or self.data_dir / "controller_state.json")
        self.seed_store_path = seed_store_path or Path(os.getenv("STRATEGY_SPEC_SEED_STORE_PATH") or "data/source-ingest/distill_seeds.jsonl")
        self.authority = authority
        self.admission_store = admission_store or ReplicationAdmissionStore(self.data_dir)
        self.seed_lineage = SeedLineageCounter()


def refresh_card_wiring(config: "ReplicationControllerConfig") -> dict[str, Any]:
    """Rebuild the four card collaborators from the deployed environment (production entry point only)."""
    if config.card_wiring_builder is None:
        return config.card_path_status
    if not config.card_admission_switch():
        # switch off: no wiring is built and nothing downstream reads Registry drafts
        config.card_registrar = config.card_matcher = config.demands_provider = config.dataset_resolver = None
        config.card_draft_cursor = None
        config.card_draft_holds = _CardDraftHoldPass()
        config.card_path_status = {"enabled": False, "reason": "card_path_disabled", "missing": []}
        return config.card_path_status
    wiring = config.card_wiring_builder()
    config.card_registrar = wiring.registrar
    config.card_matcher = wiring.matcher
    config.demands_provider = wiring.demands_provider
    config.dataset_resolver = wiring.dataset_resolver
    config.card_path_status = {"enabled": wiring.enabled, "reason": wiring.reason, "missing": list(wiring.missing)}
    return config.card_path_status


def _get_approved_specs_for_strategy(registry_url: str, strategy_id: str) -> list[dict]:
    url = f"{registry_url}/api/registry/strategies/{strategy_id}/strategy-specs?artifact_state=approved"
    try:
        headers = {}
        token = configured_service_token("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5) as response:
            views = json.loads(response.read().decode("utf-8"))
            return [view["entry"] for view in views if "entry" in view]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        raise
    except Exception as exc:
        raise RuntimeError(f"Failed to query registry for strategy {strategy_id}: {exc}") from exc


CARD_ADMISSION_PAGE_SIZE = 20
CARD_ADMISSION_MAX_PAGES_PER_TICK = 3  # hard cap: at most 60 admissible drafts read per tick


def card_admission_enabled(env: Mapping[str, str] | None = None) -> bool:
    """One switch, default off, checked before any Registry draft read."""
    raw = (os.environ if env is None else env).get("ALPHA_REPLICATION_CARD_ADMISSION_ENABLED", "0")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _list_card_admission_drafts(config: "ReplicationControllerConfig", tenant_id: str) -> list[dict]:
    """Bounded owner read: only gate-ready card drafts of the tenant, filtered in the Registry store.

    Pages of CARD_ADMISSION_PAGE_SIZE, at most CARD_ADMISSION_MAX_PAGES_PER_TICK per tick; the keyset
    cursor persists on the config so a backlog larger than the cap is walked across ticks.
    """
    headers = {}
    token = configured_service_token("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    entries: list[dict] = []
    cursor = getattr(config, "card_draft_cursor", None)
    for _ in range(CARD_ADMISSION_MAX_PAGES_PER_TICK):
        query = {"view": "card_admission_drafts", "tenant_id": tenant_id, "page_size": CARD_ADMISSION_PAGE_SIZE}
        if cursor:
            query["page_token"] = cursor
        url = f"{config.registry_url}/api/registry/strategy-specs?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5) as response:
            page = json.loads(response.read().decode("utf-8"))
        entries.extend(v["entry"] for v in page.get("items", []) if "entry" in v)
        cursor = page.get("next_page_token")
        if not cursor:
            break
    config.card_draft_cursor = cursor  # None = wrap to the start on the next tick
    return entries


# ``MARKET_WORK_DONE`` is imported from ``revalidation_worker`` so both modules share the single Event instance:
# set once this process image has read the whole market for a card/market evaluation, readiness load, or template
# batch (never by a refused or deferred step), so every replacement follows finished work.

# A refused or failed read is not finished work and may recur for ever, so replacements for refused reads alone are
# spaced: the first is immediate, the next waits until the new image is this old. The env marker survives execv.
REFUSED_READ_REPLACE_SECONDS = 900
_REPLACED_FOR_REFUSED_READ_ENV = "ALPHA_REPLICATION_REPLACED_FOR_REFUSED_READ"
_IMAGE_STARTED = time.monotonic()

# A card keeps the first turn of every process image (the template thread starts after the first tick), except after a
# replacement asked for by a template step that met card memory: then one template step finishes before the first tick.
TEMPLATE_WAITING = threading.Event()
TEMPLATE_STEP_DONE = threading.Event()
TEMPLATE_TURN_WAIT_SECONDS = 300
_TEMPLATE_TURN_ENV = "ALPHA_REPLICATION_TEMPLATE_TURN"


def card_evaluation_readiness(config: "ReplicationControllerConfig", *,
                              reuse_loaded_market: bool = False) -> Any:
    """``readiness(entry, demand)`` for the admission owner: None when a card can be evaluated now, else the reason.

    Asked after the demand match and before the Governance proposal. It applies the checks the evaluation itself
    will apply (the weekly template evaluation is not running a batch, memory allows a 60-symbol evaluation, and
    the governed evaluation dataset loads, and any declared fundamental inputs cover every filer in the governed boundary
    before the gate's in-sample window starts), so no card is approved while its data is unavailable."""
    from services.research import template_demand_search as tds
    from services.research.alpha_replication.admission import _card_strategy_inputs
    from services.research.alpha_replication.card_production_wiring import (
        GOVERNED_MARKET_DATASET_ID,
        WHOLE_MARKET_SCOPE,
    )
    from services.research.alpha_replication.revalidation_worker import (
        CARD_MARKET_READ,
        MARKET_EVALUATION_LOCK,
        TEMPLATE_BATCH_RUNNING_REASON,
        check_market_memory_or_in_flight,
        note_refused_market_read,
    )

    class ReadDeferred(Exception):
        """A resource hold, separate from a missing or corrupt market series."""

    loaded: dict[str, Any] = {}

    def readiness(entry: Mapping[str, Any], demand: Mapping[str, Any]) -> str | None:
        locked = False

        def guard_read() -> None:
            # Acquire once per call, but recheck headroom before each new series.
            nonlocal locked
            if not locked:
                locked = MARKET_EVALUATION_LOCK.acquire(blocking=False)
                if not locked:
                    raise ReadDeferred(TEMPLATE_BATCH_RUNNING_REASON)
            blocked = check_market_memory_or_in_flight(config.memory_probe)
            if blocked:
                raise ReadDeferred(blocked)

        try:
            resolved = loaded.get("resolved")
            if resolved is None:
                guard_read()
                reason, resolved = load()
                CARD_MARKET_READ.set()
                if reason is not None:
                    note_refused_market_read(config.memory_probe)
                    return reason
                MARKET_WORK_DONE.set()  # the dataset was loaded: its heap stays behind
                if reuse_loaded_market:
                    loaded["resolved"] = resolved
            gaps = tds.gate_market_fundamental_coverage_gaps(
                _card_strategy_inputs(entry), resolved.get("candidate_pool_market"),
                dataset=resolved, before_mixed_read=guard_read,
            )
            return tds.format_fundamental_coverage_reason(gaps)
        except ReadDeferred as exc:
            return str(exc)
        finally:
            if locked:
                MARKET_EVALUATION_LOCK.release()

    def load() -> tuple[str | None, Mapping[str, Any] | None]:
        if config.dataset_resolver is None:
            return "evaluation_data_unavailable:dataset_resolver_not_wired", None
        try:
            resolved = config.dataset_resolver(
                {"dataset_id": GOVERNED_MARKET_DATASET_ID, "scope": WHOLE_MARKET_SCOPE})
        except Exception as exc:  # noqa: BLE001 - named, never discarded
            return f"evaluation_data_unavailable:{type(exc).__name__}:{exc}"[:500], None
        if not isinstance(resolved, Mapping) or not resolved.get("records"):
            return "evaluation_data_unavailable:no_records", None
        return None, resolved

    def _loaded_resolved() -> Mapping[str, Any] | None:
        resolved = loaded.get("resolved")
        return resolved if isinstance(resolved, Mapping) else None

    def _loaded_market() -> Mapping[str, Any] | None:
        resolved = loaded.get("resolved")
        return resolved.get("candidate_pool_market") if isinstance(resolved, Mapping) else None

    readiness._loaded_resolved = _loaded_resolved  # type: ignore[attr-defined]
    readiness._loaded_market = _loaded_market  # type: ignore[attr-defined]
    return readiness


def _has_waiting_card_for_admission(queue: AlphaReplicationQueue, tenant_id: str) -> bool:
    """True while an admitted card is awaiting evaluation (excluding pending ``needs_data:`` holds).

    An already-admitted card deferred on missing fundamental coverage stays pending so it
    recovers automatically once coverage arrives, without starving fresh price-only drafts.
    """
    if not queue.has_waiting(tenant_id, source_kind="card"):
        return False
    return any(
        entry.get("tenant_id") == tenant_id
        and str(entry.get("source_kind") or "spec") == "card"
        and (
            entry.get("status") == "claimed"
            or (
                entry.get("status") == "pending"
                and not str(entry.get("deferred_reason") or "").startswith("needs_data:")
            )
        )
        for entry in queue.list_all()
    )


def _admit_card_specs(config: "ReplicationControllerConfig", tenant_id: str,
                      queue: AlphaReplicationQueue | None = None) -> list[dict[str, Any]]:
    """Research owner: admit card-derived specs the discovery scorer matched to an open demand.

    Bounded: no new admission while an admitted card waits for its evaluation (a Governance approval expires
    after 72 h, so approvals must not pile up), and at most one new admission per tick."""
    from services.research.alpha_replication.admission import (
        CardSpecAdmissionOwner,
        _card_wiring,
        card_fundamental_coverage_gaps,
        card_unserved_datasets,
        needs_data_missing_datasets,
    )

    queue = queue or AlphaReplicationQueue(config.data_dir)
    if _has_waiting_card_for_admission(queue, tenant_id):
        return [{"status": "waiting", "reason": "admitted_card_awaiting_evaluation"}]
    readiness = card_evaluation_readiness(config, reuse_loaded_market=True)
    owner = CardSpecAdmissionOwner(
        registrar=config.card_registrar, store=config.admission_store, matcher=config.card_matcher,
        readiness=readiness,
    )
    demands = list(config.demands_provider(tenant_id))
    cursor_before = getattr(config, "card_draft_cursor", None)
    drafts = _list_card_admission_drafts(config, tenant_id)
    cursor_after = getattr(config, "card_draft_cursor", None)
    holds = getattr(config, "card_draft_holds", None)
    if holds is not None:
        holds.begin_if_start(cursor_before)
    results: list[dict[str, Any]] = []
    admitting = True
    for entry in drafts:
        if (entry.get("metadata") or {}).get("tenant_id") != tenant_id:
            continue
        if not admitting:
            # Admission already stopped for this tick (newly_admitted or deferred); classify remaining
            # already-fetched drafts purely in memory so the full-pass held count stays exact with zero I/O.
            if (
                entry.get("artifact_type") == "strategy_spec"
                and _card_wiring(entry).get("status") == "gate_ready"
            ):
                missing = card_unserved_datasets(entry)
                if not missing:
                    loaded_resolved = readiness._loaded_resolved()
                    loaded_market = readiness._loaded_market()
                    if loaded_resolved is not None or loaded_market is not None:
                        gaps = card_fundamental_coverage_gaps(
                            entry, loaded_market, dataset=loaded_resolved
                        )
                        if gaps:
                            missing = tuple(sorted({
                                str(g.get("dataset") or "").strip()
                                for g in gaps
                                if isinstance(g, Mapping) and str(g.get("dataset") or "").strip()
                            }))
                if missing and holds is not None:
                    holds.record_held(str(entry.get("registry_id") or ""), missing)
            continue
        try:
            outcome = owner.admit(entry, demands)
        except Exception as exc:  # noqa: BLE001 - one spec never blocks the tick
            outcome = {"status": "error", "registry_id": entry.get("registry_id"),
                       "reason": f"{type(exc).__name__}:{str(exc)[:160]}"}
        reason = str(outcome.get("reason") or "")
        if outcome.get("status") == "draft" and reason.startswith("needs_data:"):
            missing_names = needs_data_missing_datasets(reason)
            if holds is not None and missing_names:
                holds.record_held(str(entry.get("registry_id") or ""), missing_names)
        if outcome["status"] != "draft" or reason == "no_open_demand_match":
            results.append(outcome)
        if outcome.get("status") == "deferred" or outcome.get("newly_admitted"):
            admitting = False
    if holds is not None:
        holds.finish_if_wrapped(cursor_after)
    return results


def _register_card_passes(config: "ReplicationControllerConfig", worker: Any, tenant_id: str,
                          approved: list[dict]) -> list[dict[str, Any]]:
    """Register passing card runs through the template path's registration function."""
    from services.research.alpha_replication.admission import (
        card_run_registered,
        discard_card_evaluation,
        register_card_pass,
    )

    demands = {d["demand_id"]: d for d in config.demands_provider(tenant_id)}
    results: list[dict[str, Any]] = []
    for entry in approved:
        spec = (entry.get("metadata") or {}).get("strategy_spec") or {}
        if ((spec.get("metadata") or {}).get("card_wiring") or {}).get("status") != "gate_ready":
            continue
        adm = config.admission_store.get_admission(tenant_id, entry["registry_id"]) or {}
        demand = demands.get(adm.get("demand_ref"))
        if demand is None:
            continue
        for run in worker.list_runs(tenant_id=tenant_id, strategy_spec_id=entry["registry_id"]):
            meta = run.get("metadata") or {}
            if run.get("status") != "completed" or (meta.get("replication_gate") or {}).get("admission_status") != "admitted":
                continue
            run_key = str(meta.get("backtest_run_id") or "")
            if run_key and card_run_registered(config.data_dir, run_key):
                continue  # registered: its evaluation was dropped from card_backtest_evaluations.json
            try:
                reg = register_card_pass(registrar=config.card_registrar, entry=entry, demand=demand,
                                         run_metadata=meta)
                if run_key:
                    discard_card_evaluation(config.data_dir, run_key)
                results.append({"registry_id": entry["registry_id"], "run_id": run.get("run_id"), **reg})
            except Exception as exc:  # noqa: BLE001
                results.append({"registry_id": entry["registry_id"], "run_id": run.get("run_id"),
                                "status": "error", "reason": f"{type(exc).__name__}:{str(exc)[:160]}"})
    return results


def _queue_payload_from_registry_entry(
    entry: Mapping[str, Any],
    *,
    tenant_id: str,
) -> dict[str, Any]:
    """Normalize one approved immutable registry view into the queue contract."""

    metadata = entry.get("metadata")
    if not isinstance(metadata, Mapping):
        raise ValueError("approved StrategySpec registry metadata is required")
    spec = metadata.get("strategy_spec")
    if not isinstance(spec, Mapping):
        raise ValueError("approved StrategySpec inline payload is required")
    bound_tenant = str(metadata.get("tenant_id") or spec.get("tenant_id") or "").strip()
    if not bound_tenant:
        raise ValueError("approved StrategySpec tenant_id is required")
    if bound_tenant != tenant_id:
        raise ValueError(
            f"approved StrategySpec tenant_id={bound_tenant!r} does not match "
            f"controller tenant_id={tenant_id!r}"
        )
    if entry.get("artifact_type") != "strategy_spec":
        raise ValueError("registry entry is not a StrategySpec")
    if entry.get("artifact_state") != "approved":
        raise ValueError("only approved StrategySpec registry entries may enqueue")
    strategy_id = str(entry.get("strategy_id") or "").strip()
    version = str(entry.get("version") or "").strip()
    if str(spec.get("strategy_id") or "").strip() != strategy_id:
        raise ValueError("embedded StrategySpec strategy_id does not match registry entry")
    payload = {
        "tenant_id": bound_tenant,
        "strategy_spec_id": entry.get("registry_id"),
        "strategy_id": strategy_id,
        "spec_version": version,
        "artifact_state": entry.get("artifact_state"),
        "checksum": entry.get("checksum"),
        "approval_decision_id": entry.get("approval_decision_id"),
        "approver": entry.get("approver"),
        "approved_at": entry.get("approved_at"),
    }
    if isinstance(spec.get("metadata"), Mapping) and isinstance(spec["metadata"].get("card_wiring"), Mapping):
        payload["source_kind"] = "card"  # queue default is "spec"
    return payload


def build_loop_writer(*, dsn: str, state: ControllerState) -> Any:
    if not dsn:
        return None
    # A configured durable writer must not silently disappear when an image
    # omits its driver. Unconfigured local use remains explicitly optional.
    module = importlib.import_module("services.loop-control")
    return module.LoopControllerWriter(
        dsn,
        tenant_id=state.tenant_id,
        environment=state.environment,
        controller_id=state.controller_id,
        controller_name=state.controller_name,
        deployment_sha=str(state.deployment.get("git_sha") or "unknown"),
    )


_TICK_TIMEOUT_SECONDS = 30


def _controller_lease_seconds(config: ReplicationControllerConfig) -> int:
    """Lease must outlive one steady-state interval plus one tick budget (a tick that may evaluate a card runs
    up to ``evaluation_max_seconds`` longer)."""
    lease = int(config.interval_seconds) + _TICK_TIMEOUT_SECONDS
    if config.card_registrar is not None:
        lease += int(config.evaluation_max_seconds)
    return lease


def _evaluation_guard(config: ReplicationControllerConfig, state: ControllerState, store: ControllerStateStore) -> Any:
    """Context manager factory held around work that outlives the health window (one card evaluation).

    While inside, a thread re-saves the controller state (the health file's mtime) every
    ``evaluation_heartbeat_seconds``, but only for ``evaluation_max_seconds``: an evaluation that hangs stops
    being refreshed, the file ages past the 240 s window and the container turns unhealthy."""

    @contextlib.contextmanager
    def guard() -> Any:
        stop = threading.Event()
        deadline = time.monotonic() + config.evaluation_max_seconds

        def beat() -> None:
            while not stop.wait(config.evaluation_heartbeat_seconds):
                if time.monotonic() >= deadline:
                    return
                state.heartbeat_at = utc_now()
                store.save(state)

        thread = threading.Thread(target=beat, name="card-evaluation-heartbeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=10)

    return guard


def _tick_evidence_ref(state: ControllerState) -> str:
    return f"alpha-replication-controller:{state.controller_id}:tick:{state.sequence_no}"


def run_controller_tick(
    *,
    config: ReplicationControllerConfig,
    state: ControllerState,
    store: ControllerStateStore,
    writer: Any,
) -> dict[str, Any]:
    state.record_tick_started()
    store.save(state)
    
    loop_id = os.getenv("PANTHEON_LOOP_ID") or "alpha_replication"
    
    desired_meta: dict[str, Any] = {}
    reconcile_meta: dict[str, Any] = {}
    actual_meta: dict[str, Any] = {}
    
    try:
        refresh_card_wiring(config)
        card_enabled = all((config.card_registrar, config.card_matcher, config.demands_provider))
        card_error: str | None = None
        card_admissions: list[dict[str, Any]] = []
        queue = AlphaReplicationQueue(config.data_dir)
        guard = _evaluation_guard(config, state, store)
        if card_enabled:
            try:
                with guard():  # the readiness check loads the evaluation dataset
                    card_admissions = _admit_card_specs(config, state.tenant_id, queue)
            except Exception as exc:  # noqa: BLE001 - a card owner outage never stops the queue
                card_error = f"card_admission_unavailable:{type(exc).__name__}:{str(exc)[:200]}"
        # 1. Read admissions from ReplicationAdmissionStore for current tenant
        admissions = config.admission_store.list_admissions(tenant_id=state.tenant_id)

        # Legacy seed file read: seed store is retained for lineage tracking (seed_lineage_count on the
        # controller health file), but seed source_ids do NOT directly grant admission without an
        # approved ReplicationAdmission. Counted incrementally: an unchanged store costs one stat().
        try:
            seed_lineage_count = config.seed_lineage.count(config.seed_store_path)
        except Exception as exc:
            raise RuntimeError(
                f"Failed to read StrategySpec discovery trigger store for lineage: {exc}"
            ) from exc

        # Look up registry entries ONLY for admitted strategy specs
        approved_specs = []
        for adm in admissions:
            strategy_id = adm["strategy_id"]
            strategy_spec_id = adm["strategy_spec_id"]
            try:
                entries = _get_approved_specs_for_strategy(config.registry_url, strategy_id)
                # Filter registry entries to the exact admitted strategy_spec_id
                matched_entries = [e for e in entries if e.get("registry_id") == strategy_spec_id]
                approved_specs.extend(matched_entries)
            except Exception as exc:
                raise RuntimeError(f"Registry lookup failed for strategy {strategy_id}: {exc}") from exc
        
        desired_meta = {
            "approved_spec_count": len(approved_specs),
            "strategy_spec_ids": [entry.get("registry_id") for entry in approved_specs],
            "tenant_id": state.tenant_id,
            "seed_lineage_count": seed_lineage_count,
        }
        
        # 2. Enqueue into AlphaReplicationQueue
        enqueued_count = 0
        for entry in approved_specs:
            try:
                spec_payload = _queue_payload_from_registry_entry(
                    entry,
                    tenant_id=state.tenant_id,
                )
                result = queue.enqueue(
                    spec_payload,
                    enqueued_by="alpha-replication-controller",
                )
                if result is not None:
                    enqueued_count += 1
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to enqueue StrategySpec {entry.get('registry_id')}: {exc}"
                ) from exc
        
        # 3. Process the queue using AlphaRevalidationWorker
        worker = AlphaRevalidationWorker(
            queue,
            config.data_dir,
            worker_id="alpha-revalidation-worker",
            authority=config.authority,
            registry_url=config.registry_url,
            dataset_resolver=config.dataset_resolver,
            evaluation_guard=guard,
            memory_probe=config.memory_probe,
        )
        tick_result = worker.run_once(tenant_id=state.tenant_id)
        if tick_result.get("card_evaluations") or tick_result.get("market_evaluations"):
            MARKET_WORK_DONE.set()  # kept even if a later step of this tick fails
        card_registrations: list[dict[str, Any]] = []
        if card_enabled:
            try:
                card_registrations = _register_card_passes(config, worker, state.tenant_id, approved_specs)
            except Exception as exc:  # noqa: BLE001
                card_error = card_error or f"card_registration_unavailable:{type(exc).__name__}:{str(exc)[:200]}"
        
        held_summary = config.card_draft_holds.snapshot()
        reconcile_meta = {
            "enqueued_new": enqueued_count,
            "processed": tick_result.get("processed", 0),
            "created_run_ids": tick_result.get("created_run_ids", []),
            "created_authority_task_ids": tick_result.get(
                "created_authority_task_ids",
                [],
            ),
            "created_authority_run_ids": tick_result.get(
                "created_authority_run_ids",
                [],
            ),
            "created_experiment_task_ids": tick_result.get(
                "created_experiment_task_ids",
                [],
            ),
            "created_experiment_run_ids": tick_result.get(
                "created_experiment_run_ids",
                [],
            ),
            "authority_receipts": tick_result.get("authority_receipts", []),
            "errors": tick_result.get("errors", []),
            "dispatch_mode": tick_result.get("dispatch_mode"),
            # Why an evaluation did not start (data unavailable, memory, weekly evaluation running): on the queue
            # entry too; nothing is spent. Verdicts are final: rejected entries are not retried.
            "deferred": tick_result.get("deferred", []),
            "rejected_strategy_spec_ids": tick_result.get("rejected_strategy_spec_ids", []),
            "card_evaluations": tick_result.get("card_evaluations", 0),
            "market_evaluations": tick_result.get("market_evaluations", 0),
            "card_admissions": card_admissions,
            "card_registrations": card_registrations,
            # Readable on the worker health file: why the card path is or is not running, plus the
            # bounded held-draft count and per-missing-dataset counts from the last full pass over drafts.
            "card_path": {
                **config.card_path_status,
                "error": card_error,
                "held_drafts": held_summary["held_drafts"],
                "held_by_missing_dataset": held_summary["missing_datasets"],
            },
        }
        
        # 4. Observe actual state: get metrics
        q_metrics = queue.get_metrics()
        w_metrics = worker.get_metrics()
        actual_meta = {
            "queue_total": q_metrics.get("total", 0),
            "queue_pending": q_metrics.get("pending", 0),
            "queue_revalidated": q_metrics.get("revalidated", 0),
            "queue_claimed": q_metrics.get("claimed", 0),
            "queue_dlq": q_metrics.get("dlq", 0),
            "queue_rejected": q_metrics.get("rejected", 0),
            "queue_deferred": q_metrics.get("deferred", 0),
            "worker_runs": w_metrics.get("run_count", 0),
            "worker_errors": w_metrics.get("error_count", 0),
        }
        
        state.record_success(
            desired_state=desired_meta,
            reconcile=reconcile_meta,
            schedule={},
            actual_readback=actual_meta,
        )
        store.save(state)
        
        # Write to loop control db
        if writer:
            try:
                import asyncio
                observed_at = datetime.now(timezone.utc).isoformat()
                evidence_refs: list[str] = [_tick_evidence_ref(state)]
                for receipt in tick_result.get("authority_receipts", []):
                    task_ref = (
                        "research-authority://experiment-tasks/"
                        f"{receipt['authority_task_id']}"
                    )
                    run_ref = (
                        "research-authority://experiment-runs/"
                        f"{receipt['authority_run_id']}"
                    )
                    for evidence_ref in (task_ref, run_ref):
                        if evidence_ref not in evidence_refs:
                            evidence_refs.append(evidence_ref)
                
                asyncio.run(writer.record_success(
                    loop_id=loop_id,
                    summary=f"Processed {tick_result.get('processed')} queue entries",
                    backlog=q_metrics.get("pending", 0),
                    desired_state={
                        "present": len(approved_specs) > 0,
                        "source": "registry.approved_strategy_specs",
                        "checked_at": observed_at,
                        "summary": f"{len(approved_specs)} approved StrategySpecs admitted",
                        "sources": ["registry.approved_strategy_specs"],
                    },
                    downstream_actual_state={
                        "status": "ready",
                        "source": "alpha-replication.queue_metrics",
                        "checked_at": observed_at,
                        "summary": (
                            f"{actual_meta['queue_pending']} pending, "
                            f"{actual_meta['queue_revalidated']} revalidated, "
                            f"{actual_meta['queue_dlq']} dlq"
                        ),
                        "sources": ["alpha-replication.queue_metrics"],
                    },
                    lease_duration_seconds=_controller_lease_seconds(config),
                    evidence_refs=evidence_refs,
                    payload={
                        "queue": q_metrics,
                        "worker": w_metrics,
                    }
                ))
            except Exception as exc:
                print(f"Warning: failed to write to LoopControllerWriter: {exc}", file=sys.stderr)
                
    except Exception as exc:
        state.record_failure(stage="tick", reason=str(exc))
        store.save(state)
        if writer:
            try:
                import asyncio
                asyncio.run(writer.record_failure(
                    loop_id=loop_id,
                    reason=str(exc),
                    evidence_refs=[_tick_evidence_ref(state)],
                    lease_duration_seconds=_controller_lease_seconds(config),
                ))
            except Exception:
                pass
        raise
        
    return state.to_dict()


def initialize_controller_state(store: ControllerStateStore) -> ControllerState:
    """Resume a checkpoint only within its configured tenant and deployment.

    Admissions and queue entries are separate stores and are never moved or
    rewritten here. An old health checkpoint must not choose the new worker's
    tenant or continue publishing an obsolete source identity after rollout.
    """
    state = store.load()
    tenant_id = os.getenv("PANTHEON_TENANT_ID") or "default"
    environment = os.getenv("PANTHEON_ENV") or "dev"
    git_sha = os.getenv("GIT_SHA") or "unknown"
    if state is None or (
        state.tenant_id != tenant_id
        or state.environment != environment
        or state.deployment.get("git_sha") != git_sha
    ):
        state = ControllerState(
            controller_id=os.getenv("PANTHEON_CONTROLLER_ID") or f"alpha-replication-controller-{os.getpid()}",
            controller_name=os.getenv("PANTHEON_CONTROLLER_NAME") or "alpha-replication-controller",
            environment=environment,
            tenant_id=tenant_id,
            deployment={"git_sha": git_sha},
        )
        store.save(state)
    return state


def build_production_config() -> ReplicationControllerConfig:
    """Controller configuration of the deployed worker: the card collaborators come from the environment."""
    from services.research.alpha_replication.card_production_wiring import build_card_wiring

    config = ReplicationControllerConfig()
    config.card_wiring_builder = lambda: build_card_wiring(
        data_dir=config.data_dir, admission_store=config.admission_store)
    config.card_admission_switch = card_admission_enabled
    return config


def start_template_evaluation(config: ReplicationControllerConfig) -> Any:
    """Run the scheduled AlphaTemplate evaluation beside the controller loop (own thread, never blocks a tick).

    Every whole-market read of the scheduler (the due check's market boundary and each batch) holds
    ``MARKET_EVALUATION_LOCK``, so none of it runs beside a hypothesis-card readiness load or gate evaluation (they
    would not fit the 1024 MiB container together); a card that finds the lock taken is deferred, nothing spent.
    Nor does it start on top of what a card left resident: the step is refused, nothing read or recorded as done,
    until ``replace_process_image_for_card`` gives it a new image. A weekly-limit check reads nothing and still runs.
    Same thread and ``ALPHA_TEMPLATE_EVAL_ENABLED`` switch as ``alpha_templates.schedule.start_background``.
    A failure to start is reported and never stops the controller."""
    try:
        from services.research.alpha_replication.revalidation_worker import (
            CARD_MARKET_READ,
            CORPORATE_ACTION_READ_IN_FLIGHT_REASON,
            DAILY_BARS_READ_IN_FLIGHT_REASON,
            MARKET_EVALUATION_LOCK,
            MARKET_READ_RETENTION_PENDING,
            SURVIVORSHIP_READ_IN_FLIGHT_REASON,
            check_market_memory_or_in_flight,
            market_read_in_flight_reason,
            note_refused_market_read,
        )
        from services.research.alpha_templates.schedule import build_production_scheduler
        from services.research.governed_market_dataset import GovernedMarketDatasetError

        if os.getenv("ALPHA_TEMPLATE_EVAL_ENABLED", "1").strip().lower() in ("0", "false", "no"):
            return None
        scheduler = build_production_scheduler(config.data_dir)

        def refuse_on_card_memory() -> None:
            in_flight = market_read_in_flight_reason()
            if in_flight:
                MARKET_READ_RETENTION_PENDING.set()
                raise GovernedMarketDatasetError(
                    in_flight,
                    f"abandoned market read still in flight ({in_flight})",
                )
            reason = (
                check_market_memory_or_in_flight(config.memory_probe)
                if CARD_MARKET_READ.is_set() or MARKET_READ_RETENTION_PENDING.is_set()
                else None
            )
            if reason:
                if reason in (
                    SURVIVORSHIP_READ_IN_FLIGHT_REASON,
                    CORPORATE_ACTION_READ_IN_FLIGHT_REASON,
                    DAILY_BARS_READ_IN_FLIGHT_REASON,
                ):
                    raise GovernedMarketDatasetError(
                        reason,
                        f"abandoned market read still in flight ({reason})",
                    )
                TEMPLATE_WAITING.set()
                raise GovernedMarketDatasetError(*reason.split(":", 1))

        boundary_read = [False]

        def exclusive(unit: Any, *, batch: bool) -> Any:
            def locked_unit(*args: Any, **kwargs: Any) -> Any:
                with MARKET_EVALUATION_LOCK:
                    if batch:
                        refuse_on_card_memory()  # evaluates a cached universe without a boundary read
                    boundary_read[0] = False
                    try:
                        result = unit(*args, **kwargs)
                    except BaseException:
                        if batch or boundary_read[0]:
                            note_refused_market_read(config.memory_probe)  # a failed read may have left its heap
                        raise
                    if batch:
                        MARKET_WORK_DONE.set()  # a finished batch leaves its heap behind (see card_blocked_by_...)
                    elif boundary_read[0]:
                        # A due check keeps its boundary read too, also when it finds nothing to do.
                        note_refused_market_read(config.memory_probe)
                    return result

            return locked_unit

        # ``_due`` reads the market boundary, ``_run_batch`` evaluates one batch; ``step`` calls them one after the
        # other (never nested), so the one non-reentrant lock covers every whole-market read of the scheduler.
        for name in ("_due", "_run_batch"):
            unit = getattr(scheduler, name, None)
            if unit is not None:
                setattr(scheduler, name, exclusive(unit, batch=name == "_run_batch"))
        read_boundary = getattr(scheduler, "_boundary", None)  # called inside both units, never by a weekly-limit check
        if read_boundary is not None:
            def guarded_boundary(*args: Any, **kwargs: Any) -> Any:
                refuse_on_card_memory()
                boundary_read[0] = True
                return read_boundary(*args, **kwargs)

            scheduler._boundary = guarded_boundary
        step = getattr(scheduler, "step", None)
        if step is not None:
            def tracked_step(*args: Any, **kwargs: Any) -> Any:
                try:
                    return step(*args, **kwargs)
                finally:
                    TEMPLATE_STEP_DONE.set()

            scheduler.step = tracked_step
        TEMPLATE_STEP_DONE.clear()
        stop = threading.Event()
        threading.Thread(target=scheduler.run_forever, args=(stop, print), name="alpha-template-evaluation",
                         daemon=True).start()
        return stop
    except Exception as exc:  # noqa: BLE001
        print(f"alpha template evaluation not started: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def card_blocked_by_retained_memory(tick: Mapping[str, Any]) -> bool:
    """True when this tick deferred a card on memory after this process image had already done whole-market work.

    One card evaluation leaves the backtest stack resident (vectorbt, plotly, numba: about 320 MiB RSS even on a tiny
    store; 700 MiB measured with the real backend) and a template batch or dataset load leaves its allocator arenas,
    all above the guard's 281 MiB start line at the 1024 MiB cap. Nothing in the process can give that back, so
    without a new process image no later card could ever start (measured: deferred on every tick, indefinitely)."""
    from services.research.alpha_replication.revalidation_worker import MARKET_READ_REFUSED

    reconcile = tick.get("reconcile") or {}
    admissions = reconcile.get("card_admissions") or []
    if reconcile.get("card_evaluations") or reconcile.get("market_evaluations"):
        MARKET_WORK_DONE.set()
    over_memory = any(str(row.get("reason") or "").startswith("market_evaluation_over_memory")
                      for row in [*(reconcile.get("deferred") or []), *admissions])
    return over_memory and (MARKET_WORK_DONE.is_set() or MARKET_READ_REFUSED.is_set())


def replace_process_image_for_card(tick: Mapping[str, Any]) -> None:
    """Exec this same worker again (same PID, container and state files) so a memory-deferred card can start, or a
    template step refused on card memory.

    Only between ticks and only while no template read or batch holds ``MARKET_EVALUATION_LOCK``; the queue, the
    controller state and the template cycle (a finished batch is never repeated) are all on disk. The memory guard
    is unchanged and checks again in the new image."""
    card_blocked = card_blocked_by_retained_memory(tick)  # first: it also records this tick's card work
    if not (card_blocked or TEMPLATE_WAITING.is_set()):
        return
    from services.research.alpha_replication.revalidation_worker import (
        MARKET_EVALUATION_LOCK,
        market_read_in_flight_reason,
    )

    if not MARKET_EVALUATION_LOCK.acquire(blocking=False):
        return  # a template step is running: a later tick replaces the process
    try:
        if market_read_in_flight_reason():
            return  # an abandoned survivorship, corporate-action, or daily-bars read is still in flight: wait until it exits
        if MARKET_WORK_DONE.is_set():
            os.environ.pop(_REPLACED_FOR_REFUSED_READ_ENV, None)
        elif (os.environ.get(_REPLACED_FOR_REFUSED_READ_ENV)
              and time.monotonic() - _IMAGE_STARTED < REFUSED_READ_REPLACE_SECONDS):
            return
        else:
            os.environ[_REPLACED_FOR_REFUSED_READ_ENV] = "1"
        if TEMPLATE_WAITING.is_set():
            os.environ[_TEMPLATE_TURN_ENV] = "1"
            reason = "template_step_refused_on_card_memory"
        else:
            os.environ.pop(_TEMPLATE_TURN_ENV, None)
            reason = "card_memory_deferred_after_market_work"
        print(f"alpha_replication_process_replaced reason={reason}", flush=True)
        sys.stderr.flush()
        os.execv(sys.executable, sys.orig_argv)
    except OSError as exc:  # the controller keeps running in this image; the next tick tries again
        print(f"alpha_replication_process_replace_failed {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        MARKET_EVALUATION_LOCK.release()  # reached only when exec failed


def _wait_for_template_turn(
    config: ReplicationControllerConfig,
    state: ControllerState,
    store: ControllerStateStore,
) -> bool:
    """Wait up to ``TEMPLATE_TURN_WAIT_SECONDS`` for one template step while keeping the health file fresh.

    Refreshes on entry (clearing the prior interval sleep) and every heartbeat interval so a long template
    turn never ages past the compose 240 s health window."""
    raw_hb = getattr(config, "evaluation_heartbeat_seconds", 60.0)
    heartbeat = float(raw_hb) if isinstance(raw_hb, (int, float)) and raw_hb > 0 else 60.0
    state.heartbeat_at = utc_now()
    store.save(state)
    deadline = time.monotonic() + float(TEMPLATE_TURN_WAIT_SECONDS)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return TEMPLATE_STEP_DONE.is_set()
        if TEMPLATE_STEP_DONE.wait(min(heartbeat, remaining)):
            return True
        state.heartbeat_at = utc_now()
        store.save(state)


def main() -> int:
    config = build_production_config()
    store = ControllerStateStore(config.state_path)
    state = initialize_controller_state(store)

    writer = None
    if config.database_url:
        writer = build_loop_writer(dsn=config.database_url, state=state)
        
    print(f"Starting Alpha Replication Controller loop, interval={config.interval_seconds}s")
    templates_started = bool(os.environ.pop(_TEMPLATE_TURN_ENV, None))
    if templates_started and start_template_evaluation(config) is not None:
        _wait_for_template_turn(config, state, store)
    
    tick_count = 0
    while True:
        tick: Mapping[str, Any] = {}
        try:
            tick = run_controller_tick(config=config, state=state, store=store, writer=writer)
        except Exception as exc:
            print(f"Error in controller tick: {exc}", file=sys.stderr)
        if not templates_started:  # after the first tick: a waiting card reads before the templates do
            templates_started = True
            start_template_evaluation(config)
            
        tick_count += 1
        if config.max_ticks > 0 and tick_count >= config.max_ticks:
            print("Max ticks reached. Exiting.")
            break
            
        time.sleep(config.interval_seconds)
        if config.max_ticks <= 0:  # a bounded run (dry run, test) must not restart its own tick count
            replace_process_image_for_card(tick)
    return 0


if __name__ == "__main__":
    sys.exit(main())
