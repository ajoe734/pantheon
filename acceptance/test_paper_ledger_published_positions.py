"""Controls for the read-only published-positions probe; ledgers are written by the real runtime, summaries by the real store."""
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "acceptance" / "probes" / "paper-ledger-published-positions"
loader = importlib.machinery.SourceFileLoader("paper_ledger_published_positions_probe", str(PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
probe = importlib.util.module_from_spec(spec)
loader.exec_module(probe)

from services.execution.lean_runtime.paper_runtime import (  # noqa: E402
    PaperExecutionAlgorithm, paper_account_identity, paper_account_state_filename,
)
from services.execution.lean_runtime import test_paper_runtime as _tpr  # noqa: E402
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore  # noqa: E402

SYM = "2330.TW"


class Fixture:
    def __init__(self, root, *, hold=True):
        self.root = Path(root)
        self.bindings = _tpr.PaperAccountCarryTest.native_bindings()
        self.binding = self.bindings[-1]
        self.identity = paper_account_identity(self.binding)
        self.path = self.root / paper_account_state_filename(self.binding)
        algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=self.path)
        algo._ensure_starting_cash()
        algo._ledger_started_at = "2026-11-01T00:00:00Z"
        algo._paper_account, algo._binding_lineage = dict(self.identity), ["old", "new"]
        algo._performance_binding_id = "new"
        if hold:  # the hosted Agora row: 2330.TW x10 average 2140.0
            algo._commit_fill(SYM, next_quantity=10.0, next_cash=1_000_000.0 - 21_400.0 - 30.495, cost_delta=30.495,
                              execution_price=2140.0, price_as_of="2026-12-03T01:00:00Z",
                              filled_at="2026-12-03T05:00:00Z", is_market=True)
        else:
            algo._persist_state()
        self.algo = algo
        self.store = RuntimeSummaryProjectionStore(None)
        self.runtime_id = self.binding["runtime_id"]

    def publish(self, *, positions=True):
        base = {k: v for k, v in self.identity.items() if k != "deployment_mode"}
        facts = self.algo.published_ledger_book()
        if facts["positions"]:
            # the real fill event of the held row: its currency is a label only a fill carries
            self.store.project_event({
                "event_id": "fill-1", "event_type": "paper_fill_simulated", "created_at": "2026-12-03T05:00:00Z",
                **base, "binding_id": "new", "deployment_stage": "paper", "environment": "paper",
                "metrics": {"fill_quantity": 10.0, "fill_price": 2140.0},
                "metadata": {"symbol": SYM, "sim_fill_flag": True, "currency": "TWD", "ledger_fill_count": 1}})
        self.store.project_event({
            "event_id": "hb-1", "event_type": "runtime_state_snapshot", "created_at": "2026-12-04T01:00:00Z",
            **base, "binding_id": "new", "deployment_stage": "paper", "environment": "paper",
            "metrics": {"state_snapshot": 1}, "metadata": {"account_facts": facts}})
        # Tests mutate the served snapshot. A duplicate publication must not
        # be needed to repair accidental writes into the projection itself.
        return self.store.get(self.runtime_id)

    def snapshot(self, summary):
        path = self.root / "snapshot.json"
        path.write_text(json.dumps({"bindings": self.bindings, "summaries": {self.runtime_id: summary}}))
        return path

    def args(self, summary, **kw):
        return SimpleNamespace(snapshot=str(self.snapshot(summary)), state_root=str(self.root), window=0.0,
                               interval=0.0, runtime_manager_url=None, telemetry_url=None, **kw)


@pytest.fixture
def fx(tmp_path):
    return Fixture(tmp_path)


def run(args):
    return probe.judge(args, sleep=lambda _s: None)


def strict_owner_reads(monkeypatch, tenant, bindings, telemetry_url, telemetry_payload):
    """Use the real inbound validators at the two paper probes' HTTP boundary."""
    from flask import Flask
    from services.runtime_auth_inbound import AuthError, validate_request_auth
    from services.telemetry.auth import resolve_telemetry_authority

    manager_url = "https://rm.invalid/api/runtime-bindings"
    strict_env = {
        "PANTHEON_RUNTIME_AUTH_MODE": "strict",
        "PANTHEON_RUNTIME_JWT_SECRET": "test-only-paper-signing-key",
        "PANTHEON_RUNTIME_JWT_ISSUER": "test-issuer",
        "PANTHEON_RUNTIME_JWT_AUDIENCE": "test-runtime",
    }
    for key, value in strict_env.items():
        monkeypatch.setenv(key, value)
        monkeypatch.delenv(key.replace("RUNTIME_", "RUNTIME_MANAGER_"), raising=False)
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_TOKEN", "legacy:operator")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_ROLES", "operator")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_TENANT_ID", "other-tenant")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_JWT_TTL_SECONDS", "86400")
    monkeypatch.setenv("PANTHEON_TENANT_ID", tenant)
    monkeypatch.setenv("PANTHEON_TELEMETRY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "test-telemetry-only")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TENANTS", tenant)
    app = Flask(__name__)
    reads = []

    def urlopen(request, timeout):
        assert request.get_method() == "GET"
        assert request.get_header("X-tenant-id") == tenant
        reads.append(request.full_url)
        if request.full_url == manager_url:
            try:
                ctx = validate_request_auth(
                    authorization=request.get_header("Authorization"), env=strict_env,
                    required_roles=("viewer",), allow_shared_secret=True,
                )
            except AuthError as exc:
                raise HTTPError(manager_url, exc.status_code, exc.code, {}, None) from exc
            assert ctx.roles == {"viewer"}
            assert ctx.claims["tenant_id"] == tenant
            assert ctx.claims["allowed_tenants"] == [tenant]
            assert 0 < ctx.claims["exp"] - ctx.claims["iat"] <= 120
            payload = {"bindings": bindings}
        else:
            assert request.full_url == telemetry_url
            with app.test_request_context(headers=request.headers):
                authority = resolve_telemetry_authority(required_roles=("service",))
                assert (authority.token_kind, authority.tenant_id) == ("service", tenant)
            payload = telemetry_payload
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(HTTPError) as rejected:
        urlopen(urllib.request.Request(manager_url, headers={
            "Authorization": "Bearer legacy:operator", "X-Tenant-Id": tenant,
        }), timeout=35)
    assert (rejected.value.code, rejected.value.reason) == (401, "AUTH_TOKEN_FORMAT")
    reads.clear()
    return reads


def test_published_positions_with_strict_runtime_manager(fx, monkeypatch, capsys):
    summary_url = f"https://tel.invalid/api/telemetry/runtime-summaries/{fx.runtime_id}"
    reads = strict_owner_reads(monkeypatch, "tenant-a", fx.bindings, summary_url, fx.publish())
    args = ["--runtime-manager-url", "https://rm.invalid", "--telemetry-url", "https://tel.invalid",
            "--state-root", str(fx.root), "--window", "0"]
    assert probe.main(args) == 0
    assert json.loads(capsys.readouterr().out)["runtimes_with_open_position"] == [fx.runtime_id]
    assert reads == ["https://rm.invalid/api/runtime-bindings", summary_url]

    reads.clear()
    monkeypatch.delenv("PANTHEON_RUNTIME_JWT_SECRET")
    assert probe.main(args) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "paper_ledger_published_positions_unreadable"
    assert reads == []


def test_equal_book_and_rows_with_an_open_position_pass_and_name_the_holder(fx):
    code, out = run(fx.args(fx.publish()))
    assert code == 0, out
    assert out["runtimes_with_open_position"] == [fx.runtime_id]
    assert out["accounts"][0]["differences"] == []
    assert "realized_pnl_reported_not_judged" not in out["accounts"][0]
    row = fx.publish()["positions"][0]  # built by the real store from the published book
    assert (row["gross_realized_pnl"], row["realized_pnl"], row["costs"]) == (0.0, -30.495, 30.495)


def test_ledger_cash_and_row_currency_are_judged(fx):
    assert fx.publish()["positions"][0]["currency"] == "TWD"
    for mutate, code in ((lambda s: s.update(ledger_cash=1.0), "summary_ledger_cash"),
                         (lambda s: s.pop("ledger_cash"), "summary_ledger_cash"),
                         (lambda s: s.update(ledger_cash_fill_count=0), "summary_ledger_cash_fill_count"),
                         (lambda s: s["positions"][0].pop("currency"), "summary_row_currency")):
        summary = fx.publish()
        mutate(summary)
        status, out = run(fx.args(summary))
        assert status == 1 and code in out["accounts"][0]["differences"], (code, out)
    summary = fx.publish()
    summary["ledger_cash"] += 5e-7
    assert run(fx.args(summary))[0] == 0


def test_realized_pnl_is_judged_per_row_against_the_book(fx):
    for field, value, code in (("realized_pnl", 99999.0, "summary_realized_pnl"),
                               ("gross_realized_pnl", 5.0, "summary_gross_realized_pnl")):
        summary = fx.publish()
        summary["positions"][0][field] = value
        status, out = run(fx.args(summary))
        assert status == 1 and code in out["accounts"][0]["differences"], out
    summary = fx.publish()
    summary["positions"][0]["realized_pnl"] += 5e-7
    assert run(fx.args(summary))[0] == 0


def test_positions_source_must_be_the_ledger_book(fx):
    assert fx.publish()["positions_source"] == "ledger_book"
    for value in ("recompute", "ledger_book_unavailable", None):
        summary = fx.publish()
        summary["positions_source"] = value
        status, out = run(fx.args(summary))
        assert status == 1 and "summary_positions_source" in out["accounts"][0]["differences"], out


def test_bff_read_model_realized_pnl_is_judged_against_the_ledger_file(fx):
    summary = fx.publish()
    served = probe.bff_read_model().extract_binding_ledger_performance(
        fx.binding, summary, snapshot_at="2026-12-04T01:00:00Z")
    assert served["realized_pnl"] == -30.495
    # The read model follows the summary's book: a stale book net is a BFF difference too.
    summary["ledger_book"]["account_facts"]["total_costs"] = 1.0
    status, out = run(fx.args(summary))
    assert status == 1 and "bff_realized_pnl" in out["accounts"][0]["differences"], out
    # A summary the read model refuses (another binding) has no realized PnL to show.
    summary = fx.publish()
    summary["binding_id"] = summary["runtime_binding_id"] = "other"
    assert "bff_realized_pnl" in run(fx.args(summary))[1]["accounts"][0]["differences"]


def test_null_lineage_and_republication_match_the_saved_book(fx):
    from services.execution.lean_runtime.paper_runtime import ledger_book_from_state

    assert fx.publish()["paper_account_lineage_binding_ids"] == ["old", "new"]
    saved = json.loads(fx.path.read_text())
    for second, lineage in enumerate((None, ["old", "new"]), 1):
        saved["binding_lineage"] = lineage
        facts = {**ledger_book_from_state(saved), "ledger_revision": saved["ledger_revision"]}
        summary = fx.store.project_event({
            **{k: v for k, v in fx.identity.items() if k != "deployment_mode"},
            "event_id": f"republish-{second}", "event_type": "runtime_state_snapshot",
            "created_at": f"2026-12-04T01:00:0{second}Z", "binding_id": "new",
            "deployment_stage": "paper", "metrics": {"state_snapshot": 1},
            "metadata": {"account_facts": facts}})
        assert probe.compare_account(saved, summary, fx.binding) == []
        if lineage is None:
            assert "paper_account_lineage_binding_ids" not in summary
        else:
            assert summary["paper_account_lineage_binding_ids"] == lineage


def test_positions_status_and_lineage_are_judged(fx):
    summary = fx.publish()
    summary.update(positions=[], position_count=None, positions_status="unavailable")
    assert "summary_positions_status" in run(fx.args(summary))[1]["accounts"][0]["differences"]
    summary = fx.publish()
    summary["paper_account_lineage_binding_ids"] = ["new"]
    assert "summary_lineage" in run(fx.args(summary))[1]["accounts"][0]["differences"]
    summary = fx.publish()
    summary.pop("paper_account_lineage_binding_ids")
    assert "summary_lineage" in run(fx.args(summary))[1]["accounts"][0]["differences"]
    summary = fx.publish()
    summary["ledger_book"]["refusal"] = {"code": "paper_ledger_persist_error", "at": "x"}
    summary.update(positions=[], position_count=None, positions_status="unavailable")
    assert "summary_positions_status" not in run(fx.args(summary))[1]["accounts"][0]["differences"]


@pytest.mark.parametrize("mutate,code", [
    (lambda s: s["ledger_book"].update(revision=s["ledger_book"]["revision"] - 1), "revision"),
    (lambda s: s["ledger_book"]["account_facts"].update(cash=1.0), "cash"),
    (lambda s: s["ledger_book"]["account_facts"]["positions"][0].update(quantity=11.0), "rows"),
    (lambda s: s["ledger_book"]["account_facts"].update(binding_lineage=["new"]), "binding_lineage"),
    (lambda s: s["ledger_book"]["account_facts"].update(turnover_by_session={}), "turnover_by_session"),
    (lambda s: s["positions"][0].update(quantity=9.0), "summary_quantity"),
    (lambda s: s["positions"][0].update(average_price=2141.0), "summary_average_price"),
    (lambda s: s["positions"][0].update(costs=1.0), "summary_costs"),
    (lambda s: s.update(positions=[]), "summary_position_count"),
    (lambda s: s["ledger_book"].update(refusal={"code": "paper_ledger_persist_error", "at": "x"}), "ledger_book_refused"),
])
def test_any_difference_fails_with_its_code(fx, mutate, code):
    summary = fx.publish()
    mutate(summary)
    status, out = run(fx.args(summary))
    assert status == 1
    assert code in out["accounts"][0]["differences"], out


def test_tolerance_is_1e_6(fx):
    summary = fx.publish()
    summary["positions"][0]["average_price"] += 5e-7
    assert run(fx.args(summary))[0] == 0
    summary["positions"][0]["average_price"] += 2e-6
    assert run(fx.args(summary))[0] == 1


def test_missing_book_or_summary_fails(fx):
    summary = fx.publish()
    summary.pop("ledger_book")
    assert run(fx.args(summary))[1]["accounts"][0]["differences"] == ["ledger_book_missing"]
    args = fx.args(summary)
    Path(args.snapshot).write_text(json.dumps({"bindings": fx.bindings, "summaries": {}}))
    assert run(args)[0] == 1


def test_all_accounts_flat_is_77_and_a_flat_difference_is_still_1(tmp_path):
    flat = Fixture(tmp_path, hold=False)
    summary = flat.publish()
    code, out = run(flat.args(summary))
    assert (code, out["code"]) == (77, "all_accounts_flat")
    summary["ledger_book"]["account_facts"]["cash"] = 1.0
    assert run(flat.args(summary))[0] == 1


def test_a_difference_is_re_read_until_the_window_ends_and_a_catch_up_passes(fx):
    stale = fx.publish()
    stale["ledger_book"]["account_facts"]["cash"] = 1.0
    fresh = fx.publish()
    reads, sleeps = [], []
    args = fx.args(stale)
    args.window, args.interval = 60.0, 5.0
    ticks = iter(range(0, 1000, 5))
    real_read = probe.read_inputs

    def read_inputs(a):
        catalog, _ = real_read(a)
        def summary_of(_rid):
            reads.append(1)
            return stale if len(reads) < 3 else fresh
        return catalog, summary_of
    probe.read_inputs = read_inputs
    try:
        code, out = probe.judge(args, sleep=sleeps.append, clock=lambda: next(ticks))
    finally:
        probe.read_inputs = real_read
    assert code == 0 and len(reads) == 3 and sleeps == [5.0, 5.0]
    # never catches up: re-read for the whole window, then fail
    reads.clear(), sleeps.clear()
    ticks = iter(range(0, 1000, 5))
    probe.read_inputs = lambda a: (real_read(a)[0], lambda _rid: stale)
    try:
        code, _ = probe.judge(args, sleep=sleeps.append, clock=lambda: next(ticks))
    finally:
        probe.read_inputs = real_read
    assert code == 1 and 11 <= len(sleeps) <= 12


def test_main_prints_no_path_token_or_exception_text(fx, tmp_path, capsys, monkeypatch):
    summary = fx.publish()
    snapshot = fx.snapshot(summary)
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "secret-token-value")
    code = probe.main(["--snapshot", str(snapshot), "--state-root", str(fx.root), "--window", "0"])
    printed = capsys.readouterr().out
    assert code == 0
    assert "secret-token-value" not in printed and str(fx.root) not in printed
    code = probe.main(["--snapshot", str(snapshot), "--state-root", str(tmp_path / "missing"), "--window", "0"])
    printed = capsys.readouterr().out
    assert code == 1 and json.loads(printed) == {"status": "failed", "code": "paper_ledger_published_positions_unreadable"}
    assert probe.main([]) == 77


def test_probe_writes_nothing_and_is_declared_as_a_state_probe(fx):
    before = sorted(p.name for p in fx.root.iterdir())
    run(fx.args(fx.publish()))
    assert sorted(p.name for p in fx.root.iterdir()) == before + ["snapshot.json"]
    listed = json.loads((ROOT / "acceptance" / "state_probes.json").read_text())["probes"]
    assert {"id": "paper-ledger-published-positions"}.items() <= next(
        p for p in listed if p["id"] == "paper-ledger-published-positions").items()
    head = PATH.read_text().splitlines()[:20]
    assert "# acceptance-owner: PAPER-LEDGER-PUBLISH-POSITIONS-20261210" in head
    assert "# acceptance-compose-service: paper-fleet-reconciler" in head
    assert PATH.stat().st_mode & 0o111


def test_executable_runs_without_arguments_as_unavailable():
    done = subprocess.run([sys.executable, str(PATH)], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin"}, cwd=str(ROOT))
    assert done.returncode == 77
