"""Cross-layer card registration contract: formal registration entry -> offline readback probe.

Isolated owner-shaped checks, not a hosted observation. Single-layer identity cases stay in
services/research/alpha_replication/test_card_registration_identity.py.
"""
import json
import urllib.request

import pytest

from acceptance import discovery_paper_lineage as probe
from acceptance.test_discovery_evolution import export
from acceptance.test_discovery_paper_lineage import publication_of, source_record, statuses
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.registry.storage import get_store, reset_store
from services.research.alpha_replication.admission import CardAdmissionError
from services.research.strategy_spec import conversion
from services.research.tests import test_candidate_registration as registration
from services.research.tests import test_hypothesis_card_gate_candidate as card

REAL_ID = "card-rule-988c4cd90fb29b19090352c5"
BORROWED_ID = "card-rule-4b019a2c1d42e614b9e83718"
OTHER_SEGMENTS = ("factor_rule", "oos_admission", "pool_publication", "paper_runtime")


@pytest.fixture(autouse=True)
def _isolated_globals(monkeypatch):
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    opener = urllib.request._opener
    reset_store()
    yield
    urllib.request._opener = opener
    reset_store()


@pytest.fixture
def formal_flow(tmp_path, monkeypatch):
    """Run the real card flow; returns observation dict (env, registered results, errors, counts)."""
    environments = []
    build = registration.OwnerEnvironment.__init__
    monkeypatch.setattr(registration.OwnerEnvironment, "__init__",
                        lambda env, *args: (build(env, *args), environments.append(env))[0])
    evaluation = card._governed_passing_evaluation_for_artifact
    monkeypatch.setattr(card, "_governed_passing_evaluation_for_artifact", lambda *a, **k: (
        lambda ev: ev | {"artifact_ref": "vectorbt://backtest-runs/" + ev["backtest_run_id"]})(evaluation(*a, **k)))
    observed = {"environments": environments, "registered": [], "rejected": [], "counts": [],
                "before_register": lambda entry: None}
    real_register = card.register_card_pass

    def counts(env):
        return (len(env.governance.decisions), len(env.research.alpha_replication_queue.list_all()),
                len(env.research.alpha_replication_admission_store.list_admissions()),
                len(get_store().list_all_entries()))

    def register(**kw):
        env, = environments
        before = counts(env)
        observed["before_register"](kw["entry"])
        try:
            result = real_register(**kw)
        except CardAdmissionError as exc:
            observed["rejected"].append(str(exc))
            observed["counts"].append((before, counts(env)))
            raise
        observed["registered"].append(result)
        return result

    monkeypatch.setattr(card, "register_card_pass", register)

    def run():
        (tmp_path / "card").mkdir(exist_ok=True)
        card.test_stored_text_to_registered_candidate_end_to_end(tmp_path / "card", monkeypatch)
        return observed

    observed["run"] = run
    return observed


def _readback(observed):
    env, = observed["environments"]
    registered, = observed["registered"]
    entry = env.registry_client.get("/api/registry/entries/" + registered["registry_id"],
                                    headers=env.registry_headers(card.TENANT)).json()
    return entry, entry["entry"]


def _evaluate(tmp_path, name, entry, member):
    artifact = member["metadata"]["strategy_artifact"]
    cited, = (r for r in artifact["provenance_refs"] if r.startswith("source:"))
    origin = {"source_record": source_record(cited.split(":", 1)[1], card.TENANT)}
    files = publication_of(member, artifact, origin) | {"member.json": entry}
    return probe.evaluate(export(tmp_path / name, files), card.TENANT, "persona-alpha")


def _rebind_artifact_id(entry, artifact_id):
    """Isolated copy only: carry ``artifact_id`` through every field of the readback that names it.

    Every occurrence of the registered id is replaced, then the digests derived from the artifact
    are recomputed, so the only defect left is that the id is not the one its content derives.
    """
    old = entry["entry"]["registry_id"]
    renamed = json.loads(json.dumps(entry).replace(old, artifact_id))
    member = renamed["entry"]
    member["checksum"] = strategy_artifact_checksum(member["metadata"]["strategy_artifact"])
    member["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = member["checksum"]
    member["approval_evidence"]["candidate_digest"] = member["checksum"]
    return renamed


def test_formal_registration_rejects_borrowed_artifact_id(formal_flow, monkeypatch):
    """Formal registration refuses a card whose artifact_id is borrowed, with no registration side effects."""
    real_build_card = conversion.build_card_strategy_artifact
    ids, submitted = {}, []

    def borrowed_id_build(*args, **kwargs):
        real_artifact = real_build_card(*args, **kwargs)
        borrowed_artifact = real_build_card(*args, **dict(kwargs, strategy_id="other-strategy"))
        ids["real"], ids["borrowed"] = real_artifact["artifact_id"], borrowed_artifact["artifact_id"]
        return dict(real_artifact, artifact_id=borrowed_artifact["artifact_id"])

    def restore_before_formal_registration(entry):
        # The borrowed builder only shapes the distillation input; formal verification rebuilds
        # its expected artifact with the original builder.
        monkeypatch.setattr(conversion, "build_card_strategy_artifact", real_build_card)
        submitted.append(entry["metadata"]["strategy_spec"]["metadata"]["strategy_artifact"]["artifact_id"])

    formal_flow["before_register"] = restore_before_formal_registration
    monkeypatch.setattr(conversion, "build_card_strategy_artifact", borrowed_id_build)
    with pytest.raises(CardAdmissionError, match="^card_identity_artifact_id_mismatch$"):
        formal_flow["run"]()
    assert conversion.build_card_strategy_artifact is real_build_card
    assert submitted == [BORROWED_ID]
    assert ids == {"real": REAL_ID, "borrowed": BORROWED_ID}
    assert formal_flow["rejected"] == ["card_identity_artifact_id_mismatch"]
    assert formal_flow["registered"] == []
    (before, after), = formal_flow["counts"]
    assert after == before


def test_legit_registration_reads_back_and_probe_rejects_borrowed_id_in_isolated_copy(formal_flow, tmp_path):
    """Legit registration passes the probe unedited; only an isolated copy carries a borrowed artifact_id."""
    formal_flow["run"]()
    assert formal_flow["rejected"] == []
    entry, member = _readback(formal_flow)
    assert member["metadata"]["strategy_artifact"]["artifact_id"] == REAL_ID
    legit = _evaluate(tmp_path, "legit", entry, member)
    assert legit["passed"], legit

    forged_entry = _rebind_artifact_id(entry, BORROWED_ID)
    report = _evaluate(tmp_path, "borrowed-card", forged_entry, forged_entry["entry"])
    assert not report["passed"]
    assert report["segments"]["origin"] == {"status": "missing", "reason": "mismatch_artifact_id"}
    for seg in OTHER_SEGMENTS:
        assert statuses(report)[seg] == "passed", report["segments"][seg]
    # The registered original is untouched by the isolated copy.
    assert _readback(formal_flow)[1]["metadata"]["strategy_artifact"]["artifact_id"] == REAL_ID
