"""Cross-demand reuse, process memory projections, and receipt consumers."""
from datetime import date, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.probe_template_search_same_day_reuse import audit
from services.registry.alpha_template import alpha_template_definition_checksum
from services.research import template_demand_search as search_module
from services.research.alpha_replication import admission
from services.research.tests.test_template_demand_search import BODY, entries, setup_search
from services.research.tests.test_research_orchestrator_http_service import _load_service_module


@pytest.fixture(autouse=True)
def isolated_search_memory(monkeypatch):
    monkeypatch.setattr(search_module, "_SEARCH_MEMORY", search_module._SearchMemory())


@pytest.fixture
def pair(tmp_path):
    search, store, first, context = setup_search(tmp_path, run_budget=1)
    other = store.open("tenant-a", {**BODY, "persona_id": "other"})
    return search, first, other, context


def result(row):
    return row["discovery"]["template_search"]


def test_real_gate_reused_once_before_compile_and_compaction(pair, monkeypatch):
    search, first, other, context = pair
    original = search.run(first)
    (aid, fresh), = result(original)["attempts"].items()
    assert fresh["status"] == "insufficient_history"
    calls = []
    read = search.store.list
    monkeypatch.setattr(search.store, "list", lambda *args: calls.append(args) or read(*args))
    monkeypatch.setattr(search_module, "compile_template", lambda *a, **k: pytest.fail("compiled twice"))
    context["universe"].reverse()
    second = search.run(other)
    reused, = result(second)["attempts"].values()
    assert calls == [("tenant-a",)]
    assert reused["reused_from"] == {"demand_id": first["demand_id"], "attempt_id": aid,
                                     "gate_run_id": fresh["gate"]["gate_run_id"]}
    assert reused["status"] == fresh["status"] and 0 < len(reused["summary"]) <= 96
    assert not {"gate", "artifact", "family_trial_count"}.intersection(reused)
    assert len(json.dumps(reused)) <= len(json.dumps({k: v for k, v in fresh.items() if k != "gate"}))
    assert result(second)["templates_attempted"] == 0
    assert search.gate.get_family_total_trial_count(fresh["family_id"]) == 1
    assert result(search.run(other))["attempts"] == result(second)["attempts"]
    assert search.store._compact_attempts(original)
    assert not search.store._compact_attempts(second)
    assert result(original)["attempts"][aid]["attempt_day"] == reused["attempt_day"]


def test_reuse_does_not_spend_the_one_fresh_attempt(pair):
    search, first, other, context = pair
    search.run(first)
    context["templates"] = entries("qlib_alpha158:KMID", "qlib_alpha158:ROC5", "qlib_alpha158:RSV5")
    row = result(search.run(other))
    assert row["templates_attempted"] == 1 and row["reason"] == "run_budget_exhausted"
    reused, evaluated = row["attempts"].values()
    assert "reused_from" in reused and evaluated["template_id"] == "qlib_alpha158:ROC5"
    assert evaluated["family_trial_count"] == 1


@pytest.mark.parametrize("change", ["day", "dataset", "symbols", "checksum", "config", "compile", "closed", "tenant"])
def test_distinct_identity_requires_another_trial(pair, change, monkeypatch):
    search, first, other, context = pair
    search.run(first)
    if change == "day":
        tomorrow = search.store._now() + timedelta(days=1)
        monkeypatch.setattr(search.store, "_now", lambda: tomorrow)
        search.run(first)  # A new run_at must not re-date a cumulative attempt.
    elif change == "dataset":
        context["dataset"]["dataset_id"] += "-new"
    elif change == "symbols":
        context["universe"].pop()
    elif change == "checksum":
        entry = context["templates"][0]["entry"]
        template = entry["metadata"]["alpha_template"]
        template["name"] += " revised"
        entry["checksum"] = alpha_template_definition_checksum(template)
    elif change == "config":
        search.gate.config.min_oos_round_trips += 1
    elif change == "compile":
        monkeypatch.setattr(search_module, "_COMPILE_CONVENTION", ("next", "screen"))
    elif change == "closed":
        rows = search.store.list("tenant-a")
        rows[0]["status"] = "expired"
        search.store._save(rows)
    elif change == "tenant":
        other = search.store.open("tenant-b", BODY)
    row = result(search.run(other))
    assert row["templates_attempted"] == 1, row["reason"]
    receipt, = row["attempts"].values()
    assert "reused_from" not in receipt and receipt["family_trial_count"] == 2


@pytest.mark.parametrize("status", ["admitted", "needs_clarification", "rejected"])
def test_only_terminal_negative_is_reused(pair, status, monkeypatch):
    search, first, other, _ = pair
    evaluated = []

    def evaluate(**kwargs):
        evaluated.append(kwargs["artifact"]["artifact_id"])
        return SimpleNamespace(passed=status == "admitted", admission_status=SimpleNamespace(value=status),
                               to_dict=lambda: {"gate_run_id": "gate-test", "summary": "s" * 1000})

    monkeypatch.setattr(admission, "evaluate_template_candidate", evaluate)
    search.run(first)
    second, = result(search.run(other))["attempts"].values()
    if status == "rejected":
        assert len(evaluated) == 1 and len(second["summary"]) <= 96
    else:
        assert len(set(evaluated)) == 2 and second["family_trial_count"] == 2
        if status == "admitted":
            assert second["artifact"]["artifact_id"] == evaluated[-1]


def test_peak_projection_and_failure_recovery(monkeypatch):
    memory = search_module._SearchMemory()
    mib = 1024**2
    cold = search_module.SEARCH_COLD_BYTES
    assert cold >= 563 * mib
    readings = iter([100, 663, 150, 170, 160, 250, 230, 240, 240, None, 250, 260, 260])
    monkeypatch.setattr(search_module, "_peak_bytes", lambda: (next(readings) or 0) * mib or None)
    writes = []
    monkeypatch.setattr(Path, "write_text", lambda path, value: writes.append((path, value)))
    assert memory.begin(cold) == (cold, 100 * mib)
    memory.finish(100 * mib)
    assert memory.begin(cold) == (cold, 150 * mib)
    memory.finish(150 * mib)
    assert memory.begin(cold) == (52 * mib, 160 * mib)
    memory.finish(160 * mib)
    assert memory.begin(cold) == (122 * mib, 230 * mib)
    memory.finish(230 * mib)
    assert memory.begin(cold) == (122 * mib, 240 * mib)
    memory.finish(240 * mib)  # unreadable final peak
    assert memory.begin(cold) == (cold, 250 * mib)
    memory.finish(250 * mib)
    assert memory.begin(cold) == (122 * mib, 260 * mib)
    assert writes == [(Path("/proc/self/clear_refs"), "5")] * 7

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(Path, "write_text", denied)
    assert memory.begin(cold) == (cold, None)


@pytest.mark.parametrize("warm", [False, True])
def test_high_rss_needs_a_warm_sample(pair, monkeypatch, warm):
    search, first, _, _ = pair
    mib = 1024**2
    memory = search_module._SEARCH_MEMORY
    peaks = iter([663, 740, 950, 990] if warm else [663, 950])
    monkeypatch.setattr(search_module, "_peak_bytes", lambda: next(peaks) * mib)
    memory.finish(100 * mib)  # 563 MiB cold increase
    if warm:
        memory.finish(700 * mib)  # 40 MiB warm increase
    write_text = Path.write_text

    def write(path, data, *args, **kwargs):
        if path == Path("/proc/self/clear_refs"):
            assert data == "5"
            return 1
        return write_text(path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(search_module, "process_rss_bytes", lambda *_: 950 * mib)
    monkeypatch.setattr(search_module, "container_memory_limit_bytes", lambda *_: 1536 * mib)
    row = result(search.run(first))
    if warm:
        assert row["templates_attempted"] == 1
        assert row["reason"] == "search_completed"
    else:
        assert not row["attempts"]
        assert row["reason"] == (
            f"template_search_unavailable:market_evaluation_over_memory:{950 * mib}+{640 * mib}:{1536 * mib}"
        )


@pytest.mark.parametrize("missing", ["rss", "limit", "over", "exact"])
def test_guard_boundary_and_unreadable_inputs(pair, missing, monkeypatch):
    search, first, _, _ = pair
    limit = 1000 * 1024**2
    rss = limit * 9 // 10 - search_module.SEARCH_COLD_BYTES
    monkeypatch.setattr(search_module, "process_rss_bytes",
                        lambda *_: None if missing == "rss" else rss + int(missing == "over"))
    monkeypatch.setattr(search_module, "container_memory_limit_bytes",
                        lambda *_: None if missing == "limit" else limit)
    row = result(search.run(first))
    if missing == "exact":
        assert row["templates_attempted"] == 1
    else:
        assert row["reason"].startswith("template_search_unavailable:market_evaluation_over_memory:")
        assert not row["attempts"] and row["refused_template_id"] == "qlib_alpha158:KMID"


def test_readers_and_utc_probe(pair, tmp_path, monkeypatch):
    from services.control_plane.bff.agora.servant import institutional_knowledge as knowledge
    from services.control_plane.bff.console_gap import alpha_factory
    from services.control_plane.bff.research.routes import tasks

    search, first, other, context = pair
    original = search.run(first)
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    module = _load_service_module(data_dir=str(tmp_path / "service"))
    monkeypatch.setattr(module, "research_demand_store", search.store)
    monkeypatch.setattr(module, "_template_search_context", lambda _: context)
    params = {"action_type": "template_search", "demand_id": other["demand_id"],
              "tenant_id": "tenant-a", "persona_id": "other"}
    module.store.put_run({"run_id": "test", "parameters": params, "status": "queued"})
    with pytest.raises(module._RetrainFinished):
        module._execute_template_search("test", params)
    run = module.get_run("test")
    assert run["template_search"]["templates_attempted"] == 0
    assert module.list_alpha_replication_entries("tenant-a") == []
    row, = search.store.list("tenant-a", "other")
    assert tasks._project_demand(row, None)["last_template_search_reason"] == "search_completed"
    assert tasks._demand_join([run], {}, {})["attempt_count"] == 1  # one run
    assert not knowledge._is_positively_validated_research_record(row)
    assert knowledge._extract_validation_id_and_link(row, tenant_id="tenant-a")[0] == other["demand_id"]
    del run["template_search"]["templates_attempted"]
    assert alpha_factory._search_items([row], [run], {})[0]["templates_attempted"] == 0
    day = date.fromisoformat(result(row)["run_at"][:10])
    runs = {"test": run, "again": run}
    report = audit(day, runs, [original, row])
    assert report["errors"] == []
    family, = report["families"].values()
    assert family["trials_added"] == family["distinct_templates"] == 1
    assert len(report["demands"][other["demand_id"]]["reused"]) == 1
    result(row)["attempts"] = result(original)["attempts"]
    result(row)["reason"] = "template_search_unavailable:market_evaluation_over_memory:60+30:100"
    errors = audit(day, runs, [original, row])["errors"]
    assert any("duplicate" in error for error in errors)
    assert any("memory_refusal_within_limit" in error for error in errors)
