"""Expression-layer inputs from the pool policy and the published ledger truth."""

from __future__ import annotations

import json
import os
import unittest
import urllib.error
from typing import Any, Mapping
from unittest.mock import patch

from services.capital.risk_policy import (
    RiskPolicy,
    capital_pool_approval_digest,
    resolve_pool_risk_policy_binding,
    risk_policy_digest,
)
from services.execution.lean_runtime import expression_policy as ep
from services.execution.lean_runtime.test_expression_policy import (
    PARAMS as EP_PARAMS_FACTS,
    TJ_2317_CANDIDATES as TJ_2317_CANDIDATES_FOR_FACTS,
)
from services.execution.lean_runtime.test_instrument_candidates import write_daily_bars_store
from services.execution.lean_runtime.expression_inputs import (
    CapitalPoolReadError,
    CapitalPoolReader,
    ExpressionInputsProvider,
    ExpressionInputsUnavailable,
    RuntimeSummaryReader,
    build_expression_inputs,
    capital_pool_reader_from_env,
    runtime_summary_reader_from_env,
)

def _compose_environment(service_name: str, token_file: str | None) -> dict[str, str]:
    """The producer/reconciler environment exactly as docker-compose.yml and the issuer set it."""
    import re
    from pathlib import Path

    import yaml

    from scripts.issue_dev_paper_principals import issue_environment

    root = Path(__file__).resolve().parents[3]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    issued = issue_environment(
        {
            "PANTHEON_ENV": "dev",
            "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
            "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
            "PANTHEON_DEV_BFF_JWT_SECRET": "compose-environment-key-" * 2,
            "PANTHEON_DEV_BFF_JWT_ISSUER": "compose-issuer",
            "PANTHEON_DEV_BFF_JWT_AUDIENCE": "compose-audience",
        },
        now=2_000_000_000,
    )
    env: dict[str, str] = {}
    for name, raw in compose["services"][service_name]["environment"].items():
        match = re.match(r"^\$\{([A-Z0-9_]+):-(.*)\}$", str(raw))
        env[name] = (match.group(2) or issued.get(match.group(1), "")) if match else str(raw)
    assert env["DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE"] == "/run/pantheon-principals/DEPLOYMENT_CAPITAL_SERVICE_TOKEN"
    if token_file is None:
        env.pop("DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE")
    else:
        # The mounted principals directory, relocated into a temporary directory.
        env["DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE"] = token_file
    return env


POLICY = {
    "risk_policy_id": "rp-pool-1",
    "version": "1.0",
    "status": "active",
    "allowed_stages": ["paper"],
    "gross_limit": 2.0,
    "net_limit": 2.0,
    "max_leverage": 2.0,
    "allowed_asset_classes": ["equity", "future"],
}


def _ensure_default_pool_owner_transport(pool_snapshot: Mapping[str, Any]) -> None:
    from services.capital import risk_policy as _rp_mod
    from services.governance.test_approval_authority import SnapshotApprovalReader

    current_http = getattr(_rp_mod, "_capital_owner_http_get_json", None)
    if callable(current_http) and not getattr(current_http, "_pool_1_fixture_wrapped", False):
        base_http = current_http

        def _wrapped_owner_http(url: str, headers: Mapping[str, str], timeout: float) -> Any:
            if url.rstrip("/") in {
                "http://capital/api/capital-pools/pool-1/approvals/apv-pool-1",
                "http://capital:8092/api/capital-pools/pool-1/approvals/apv-pool-1",
            }:
                return _approval_evidence_json(pool_snapshot, decision_id="apv-pool-1")
            return base_http(url, headers, timeout)

        setattr(_wrapped_owner_http, "_pool_1_fixture_wrapped", True)
        setattr(_rp_mod, "_capital_owner_http_get_json", _wrapped_owner_http)

    if not getattr(getattr(_rp_mod, "configured_approval_reader", None), "_pool_1_fixture_reader", False):

        def _fixture_approval_reader(_domain: str = "capital", **_kwargs: Any) -> Any:
            return SnapshotApprovalReader(_approval_evidence_json(pool_snapshot, decision_id="apv-pool-1"))

        setattr(_fixture_approval_reader, "_pool_1_fixture_reader", True)
        setattr(_rp_mod, "configured_approval_reader", _fixture_approval_reader)


def _pool(**overrides: Any) -> dict[str, Any]:
    pool: dict[str, Any] = {
        "pool_id": "pool-1",
        "tenant_id": "default",
        "owner_id": "default",
        "owner_type": "org",
        "status": "active",
        "currency": "TWD",
        "budget": 100000.0,
        "single_runtime_enforced": True,
        "metadata": {
            "risk_policy": dict(POLICY),
            "requested_risk_profile": "low",
            "require_approved_profile_mapping": True,
            "profile_mapping_approval_id": "apv-pool-1",
        },
    }
    pool.update(overrides)
    if "approval_digest" not in pool and isinstance(pool.get("metadata"), Mapping):
        pool["approval_digest"] = capital_pool_approval_digest(pool)
    snapshot = json.loads(json.dumps(pool))
    meta = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), Mapping) else {}
    if snapshot.get("pool_id") == "pool-1" and meta.get("profile_mapping_approval_id") == "apv-pool-1":
        _ensure_default_pool_owner_transport(snapshot)
    return snapshot


def _approval_evidence_json(
    pool: Mapping[str, Any] | None = None,
    *,
    decision_id: str | None = None,
) -> dict[str, Any]:
    from services.governance.test_approval_authority import approval_snapshot

    target_pool = dict(pool or _pool())
    meta = dict(target_pool.get("metadata") or {})
    policy = dict(meta.get("risk_policy") or POLICY)
    pool_id = str(target_pool.get("pool_id") or "pool-1")
    tenant_id = str(target_pool.get("tenant_id") or "default")
    resolved_decision_id = str(
        decision_id
        or meta.get("profile_mapping_approval_id")
        or f"apv-capital-pool-{pool_id}"
    )
    target_version = str(
        target_pool.get("approval_digest")
        or capital_pool_approval_digest(target_pool)
    )
    return json.loads(
        json.dumps(
            approval_snapshot(
                decision_id=resolved_decision_id,
                tenant_id=tenant_id,
                owner_user_id="proposer-1",
                target_type="capital_pool_activation",
                target_id=pool_id,
                target_version=target_version,
                metadata={
                    "subject": {
                        "pool_id": pool_id,
                        "risk_direction": "increase",
                        "risk_policy_id": str(policy.get("risk_policy_id") or "rp-pool-1"),
                        "risk_policy_version": str(policy.get("version") or "1.0"),
                        "risk_policy_digest": risk_policy_digest(policy),
                        "requested_risk": str(meta.get("requested_risk_profile") or "low"),
                    },
                    "approvals": [
                        {"actor_id": "reviewer-1", "actor_role": "governance_reviewer"},
                        {"actor_id": "reviewer-2", "actor_role": "governance_reviewer"},
                    ],
                },
            )
        )
    )


def _summary(**overrides: Any) -> dict[str, Any]:
    summary = {
        "runtime_id": "rt-1",
        "binding_id": "rb-1",
        "ledger_fill_count": 0,
        "executed_trade_count": 0,
        "positions": None,
    }
    summary.update(overrides)
    return summary


def _book(turnover: Any) -> dict[str, Any]:
    return {"revision": 3, "account_facts": {"turnover_by_session": turnover}, "refusal": None}


def _binding() -> dict[str, Any]:
    return {"binding_id": "rb-1", "runtime_id": "rt-1", "capital_pool_id": "pool-1"}


class BuildExpressionInputsTests(unittest.TestCase):
    def _policy(self, **overrides: Any) -> RiskPolicy:
        return RiskPolicy.from_mapping({**POLICY, **overrides})

    def test_fresh_ledger_uses_the_pool_budget_and_policy_multiples(self) -> None:
        inputs = build_expression_inputs(pool=_pool(), policy=self._policy(), summary=_summary())
        budget = inputs["risk_budget"]
        self.assertEqual(budget["equity"], 100000.0)
        self.assertEqual(budget["available_cash"], 100000.0)
        self.assertEqual(budget["gross_limit"], 200000.0)
        self.assertEqual(budget["gross_used"], 0.0)
        self.assertEqual(budget["max_leverage"], 2.0)
        self.assertEqual(inputs["persona_book"], {"positions": [], "gross_notional": 0.0})

    def test_the_limit_is_the_policy_multiple_not_a_constant(self) -> None:
        inputs = build_expression_inputs(
            pool=_pool(budget=50000.0), policy=self._policy(gross_limit=3.5), summary=_summary()
        )
        self.assertEqual(inputs["risk_budget"]["gross_limit"], 175000.0)

    def test_cash_share_position_and_ledger_cash(self) -> None:
        summary = _summary(
            ledger_fill_count=1,
            executed_trade_count=1,
            ledger_cash=55650.0,
            positions=[
                {
                    "symbol": "2330.TWSE",
                    "quantity": 20.0,
                    "average_price": 2235.0,
                    "mark_price": 2300.0,
                    "market_value": 46000.0,
                    "currency": "TWD",
                }
            ],
        )
        inputs = build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)
        self.assertEqual(
            inputs["persona_book"]["positions"],
            [
                {
                    "underlying": "2330",
                    "instrument_id": "eq:2330",
                    "kind": "cash_share",
                    "direction": "LONG",
                    "units": 20,
                    "multiplier": 1.0,
                    "notional": 46000.0,
                }
            ],
        )
        self.assertEqual(inputs["persona_book"]["gross_notional"], 46000.0)
        budget = inputs["risk_budget"]
        self.assertEqual(budget["equity"], 101650.0)  # cash + holdings value
        self.assertEqual(budget["available_cash"], 55650.0)
        self.assertEqual(budget["gross_used"], 46000.0)
        self.assertEqual(budget["gross_limit"], 2.0 * 101650.0)

    def test_stock_future_position_reserves_margin_and_adds_unrealized(self) -> None:
        summary = _summary(
            ledger_fill_count=1,
            executed_trade_count=1,
            ledger_cash=100000.0,
            positions=[
                {
                    "symbol": "2330.TWSE",
                    "instrument_id": "ssf:QFF:202611",
                    "kind": "stock_future",
                    "quantity": -1.0,
                    "multiplier": 100.0,
                    "average_price": 2300.0,
                    "mark_price": 2290.0,
                    "unrealized_pnl": 1000.0,
                    "margin_reserved": 30000.0,
                }
            ],
        )
        inputs = build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)
        [position] = inputs["persona_book"]["positions"]
        self.assertEqual(position["instrument_id"], "ssf:QFF:202611")
        self.assertEqual(position["direction"], "SHORT")
        self.assertEqual(position["units"], 1)
        budget = inputs["risk_budget"]
        self.assertEqual(budget["equity"], 101000.0)
        self.assertEqual(budget["margin_reserved"], 30000.0)
        self.assertEqual(budget["available_cash"], 71000.0)
        self.assertEqual(budget["gross_used"], 229000.0)

    def test_stale_mark_still_prices_the_position(self) -> None:
        summary = _summary(
            ledger_fill_count=1,
            executed_trade_count=1,
            ledger_cash=50000.0,
            positions=[
                {"symbol": "0050.TWSE", "quantity": 100.0, "mark_stale": True, "last_known_mark_price": 92.5}
            ],
        )
        inputs = build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)
        self.assertEqual(inputs["persona_book"]["gross_notional"], 9250.0)

    def test_fills_without_ledger_cash_are_unavailable(self) -> None:
        summary = _summary(ledger_fill_count=2, executed_trade_count=2, positions=[])
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)
        self.assertEqual(caught.exception.missing, "ledger")

    def test_projection_fill_gap_is_unavailable(self) -> None:
        summary = _summary(
            ledger_fill_count=3,
            positions=[],
            positions_status="unavailable",
            positions_unavailable_reason="fill_event_gap: runtime ledger fill_count=3 but 1 fill event(s) projected",
        )
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)
        self.assertEqual(caught.exception.missing, "ledger")
        self.assertIn("fill_event_gap", caught.exception.detail)

    def test_an_unpriced_position_is_unavailable(self) -> None:
        summary = _summary(
            ledger_fill_count=1,
            executed_trade_count=1,
            ledger_cash=1000.0,
            positions=[{"symbol": "2330.TWSE", "quantity": 1.0}],
        )
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)
        self.assertEqual(caught.exception.missing, "ledger")

    def test_missing_policy_limit_and_missing_budget_are_named(self) -> None:
        no_limit = RiskPolicy.from_mapping({k: v for k, v in POLICY.items() if k != "gross_limit"})
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            build_expression_inputs(pool=_pool(), policy=no_limit, summary=_summary())
        self.assertEqual(caught.exception.missing, "risk_policy")
        for budget in (None, 0, -5.0, True):
            with self.subTest(budget=budget), self.assertRaises(ExpressionInputsUnavailable) as caught:
                build_expression_inputs(pool=_pool(budget=budget), policy=self._policy(), summary=_summary())
            self.assertEqual(caught.exception.missing, "pool_budget")

    def test_non_positive_equity_is_unavailable(self) -> None:
        summary = _summary(
            ledger_fill_count=1,
            executed_trade_count=1,
            ledger_cash=-500.0,
            positions=[],
        )
        with self.assertRaises(ExpressionInputsUnavailable):
            build_expression_inputs(pool=_pool(), policy=self._policy(), summary=summary)


class ProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        from services.capital import risk_policy as _rp_mod

        super().setUp()
        env_patcher = patch.dict(
            os.environ,
            {
                "PANTHEON_CAPITAL_API_URL": "http://capital:8092",
                "DEPLOYMENT_CAPITAL_SERVICE_TOKEN": "capital-token",
                "PANTHEON_TENANT_ID": "default",
            },
            clear=False,
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        def fetch_owner_approval(url: str, headers: Mapping[str, str], timeout: float) -> Any:
            self.assertEqual(headers["Authorization"], "Bearer capital-token")
            self.assertEqual(headers["X-Pantheon-Service"], "runtime-manager")
            self.assertTrue(url.endswith("/api/capital-pools/pool-1/approvals/apv-pool-1"))
            return _approval_evidence_json()

        http_patcher = patch.object(_rp_mod, "_capital_owner_http_get_json", fetch_owner_approval)
        http_patcher.start()
        self.addCleanup(http_patcher.stop)

    def test_provider_reads_the_pool_policy_through_the_governed_resolver(self) -> None:
        pools: list[str] = []

        def reader(pool_id: str) -> dict[str, Any]:
            pools.append(pool_id)
            return _pool()

        provider = ExpressionInputsProvider(
            capital_pool_reader=reader, runtime_summary_reader=lambda rid: _summary(runtime_id=rid)
        )
        inputs = provider(_binding())
        self.assertEqual(pools, ["pool-1"])
        self.assertEqual(inputs["risk_budget"]["gross_limit"], 200000.0)

    def test_each_missing_input_is_named(self) -> None:
        def boom(_: str) -> Any:
            raise CapitalPoolReadError("capital down")

        def summary(_: str) -> Any:
            raise ExpressionInputsUnavailable("ledger", "telemetry down")

        cases = {
            "capital_pool": ExpressionInputsProvider(capital_pool_reader=boom, runtime_summary_reader=lambda _: _summary()),
            "capital_pool ": ExpressionInputsProvider(capital_pool_reader=lambda _: None, runtime_summary_reader=lambda _: _summary()),
            "risk_policy": ExpressionInputsProvider(
                capital_pool_reader=lambda _: _pool(metadata={}), runtime_summary_reader=lambda _: _summary()
            ),
            "ledger": ExpressionInputsProvider(capital_pool_reader=lambda _: _pool(), runtime_summary_reader=summary),
        }
        for expected, provider in cases.items():
            with self.subTest(expected=expected), self.assertRaises(ExpressionInputsUnavailable) as caught:
                provider(_binding())
            self.assertEqual(caught.exception.missing, expected.strip())

    def test_inactive_policy_is_unavailable(self) -> None:
        pool = _pool(metadata={"risk_policy": {**POLICY, "status": "retired"}})
        provider = ExpressionInputsProvider(
            capital_pool_reader=lambda _: pool, runtime_summary_reader=lambda _: _summary()
        )
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            provider(_binding())
        self.assertEqual(caught.exception.missing, "risk_policy")

    def test_unconfigured_readers_name_their_input(self) -> None:
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            ExpressionInputsProvider(capital_pool_reader=None, runtime_summary_reader=None)(_binding())
        self.assertEqual(caught.exception.missing, "capital_pool")
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            ExpressionInputsProvider(capital_pool_reader=lambda _: _pool(), runtime_summary_reader=None)(_binding())
        self.assertEqual(caught.exception.missing, "ledger")
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            ExpressionInputsProvider(capital_pool_reader=lambda _: _pool(), runtime_summary_reader=lambda _: _summary())(
                {"binding_id": "rb-1", "runtime_id": "rt-1"}
            )
        self.assertEqual(caught.exception.missing, "capital_pool")


class HttpReaderTests(unittest.TestCase):
    ENV = {
        "PANTHEON_CAPITAL_API_URL": "http://capital:8092/",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN": "capital-token",
        "PANTHEON_TELEMETRY_API_URL": "http://telemetry:8083",
        "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-token",
        "PANTHEON_TENANT_ID": "tenant-a",
    }

    def test_capital_reader_urls_headers_and_cache(self) -> None:
        calls: list[tuple[str, dict[str, str]]] = []

        def fetch(url: str, headers: Any, timeout: float) -> Any:
            calls.append((url, dict(headers)))
            return _pool()

        reader = capital_pool_reader_from_env(self.ENV, fetch_json=fetch)
        assert reader is not None
        self.assertEqual(reader("pool/1")["pool_id"], "pool-1")
        reader("pool/1")
        self.assertEqual(len(calls), 1)  # cached
        url, headers = calls[0]
        self.assertEqual(url, "http://capital:8092/api/capital-pools/pool%2F1")
        self.assertEqual(headers["Authorization"], "Bearer capital-token")
        self.assertEqual(headers["X-Tenant-Id"], "tenant-a")

    def test_capital_reader_failure_modes(self) -> None:
        def missing(url: str, headers: Any, timeout: float) -> Any:
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)

        def denied(url: str, headers: Any, timeout: float) -> Any:
            raise urllib.error.HTTPError(url, 403, "denied", {}, None)

        def down(url: str, headers: Any, timeout: float) -> Any:
            raise OSError("refused")

        self.assertIsNone(capital_pool_reader_from_env(self.ENV, fetch_json=missing)("p"))
        for fetch in (denied, down, lambda *_: ["not", "an", "object"]):
            with self.assertRaises(CapitalPoolReadError):
                capital_pool_reader_from_env(self.ENV, fetch_json=fetch)("p")

    def test_unconfigured_environment_builds_no_reader(self) -> None:
        self.assertIsNone(capital_pool_reader_from_env({}))
        self.assertIsNone(capital_pool_reader_from_env({"PANTHEON_CAPITAL_API_URL": "http://capital:8092"}))
        self.assertIsNone(runtime_summary_reader_from_env({}))

    def test_summary_reader_maps_every_failure_to_the_ledger_input(self) -> None:
        seen: list[str] = []

        def ok(url: str, headers: Any, timeout: float) -> Any:
            seen.append(url)
            assert headers["Authorization"] == "Bearer telemetry-token"
            assert headers["X-Tenant-Id"] == "tenant-a"
            return _summary()

        reader = runtime_summary_reader_from_env(self.ENV, fetch_json=ok)
        assert isinstance(reader, RuntimeSummaryReader)
        self.assertEqual(reader("rt-1")["runtime_id"], "rt-1")
        self.assertEqual(seen, ["http://telemetry:8083/api/telemetry/runtime-summaries/rt-1"])

        def not_found(url: str, headers: Any, timeout: float) -> Any:
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)

        for fetch in (not_found, lambda *_: (_ for _ in ()).throw(OSError("down")), lambda *_: "text"):
            with self.assertRaises(ExpressionInputsUnavailable) as caught:
                runtime_summary_reader_from_env(self.ENV, fetch_json=fetch)("rt-1")
            self.assertEqual(caught.exception.missing, "ledger")
        with self.assertRaises(ExpressionInputsUnavailable):
            reader("")


class ProducerComposeEnvironmentTest(unittest.TestCase):
    """Build the provider the way the entrypoint does, from the compose environment."""

    def _provider(self, service: str, file_present: bool) -> ExpressionInputsProvider:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "DEPLOYMENT_CAPITAL_SERVICE_TOKEN"
            if file_present:
                path.write_text("issued-capital-reader-token", encoding="utf-8")
                path.chmod(0o600)  # the issuer writes principal files 0600
            env = _compose_environment(service, str(path))
            env["PANTHEON_PAPER_EXPRESSION_LAYER"] = "on"
            from services.execution.lean_runtime.expression_inputs import build_production_expression_inputs

            return build_production_expression_inputs(env)

    def test_mounted_principal_configures_capital_and_ledger_readers(self) -> None:
        provider = self._provider("paper-signal-producer", True)
        self.assertTrue(provider.capital_reader_configured)
        self.assertTrue(provider.ledger_reader_configured)

    def test_absent_mount_reproduces_the_hosted_capital_service_not_configured(self) -> None:
        provider = self._provider("paper-signal-producer", False)
        self.assertFalse(provider.capital_reader_configured)
        with self.assertRaises(ExpressionInputsUnavailable) as caught:
            provider({"capital_pool_id": "pool-1", "runtime_id": "rt-1"})
        self.assertEqual(caught.exception.missing, "capital_pool")

    def test_reconciler_environment_resolves_the_same_principal(self) -> None:
        self.assertTrue(self._provider("paper-fleet-reconciler", True).capital_reader_configured)

    def test_composed_producer_and_reconciler_environments_resolve_json_pool_and_owner_approval_without_callable_metadata(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path
        from services.capital import risk_policy as _rp_mod
        from services.execution.lean_runtime import expression_inputs as _ei_mod

        for service in ("paper-signal-producer", "paper-fleet-reconciler"):
            with self.subTest(service=service), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "DEPLOYMENT_CAPITAL_SERVICE_TOKEN"
                path.write_text("issued-capital-reader-token", encoding="utf-8")
                path.chmod(0o600)
                env = _compose_environment(service, str(path))
                env["PANTHEON_PAPER_EXPRESSION_LAYER"] = "on"
                self.assertEqual([k for k in env if "GOVERNANCE" in k], [])

                tenant_id = "tenant-dev"
                pool_json = _pool(
                    pool_id="pool-review",
                    tenant_id=tenant_id,
                    owner_id=tenant_id,
                    metadata={
                        "risk_policy": dict(POLICY, risk_policy_id="rp-pool-review"),
                        "requested_risk_profile": "low",
                        "require_approved_profile_mapping": True,
                        "profile_mapping_approval_id": "apv-review",
                    },
                )
                self.assertNotIn("approval_reader", pool_json["metadata"])
                approval_json = _approval_evidence_json(pool_json, decision_id="apv-review")
                seen_approval_urls: list[str] = []

                def fetch_capital_or_summary(url: str, headers: Mapping[str, str], timeout: float) -> Any:
                    if "/api/capital-pools/" in url:
                        self.assertEqual(headers["Authorization"], "Bearer issued-capital-reader-token")
                        return pool_json
                    if "/api/telemetry/runtime-summaries/" in url:
                        return _summary(runtime_id="rt-review")
                    raise AssertionError(url)

                def fetch_owner_approval(url: str, headers: Mapping[str, str], timeout: float) -> Any:
                    seen_approval_urls.append(url)
                    self.assertEqual(headers["Authorization"], "Bearer issued-capital-reader-token")
                    self.assertEqual(headers["X-Pantheon-Service"], "runtime-manager")
                    self.assertEqual(headers["X-Tenant-Id"], tenant_id)
                    if url.endswith("/api/capital-pools/pool-review/approvals/apv-review"):
                        return approval_json
                    raise urllib.error.HTTPError(url, 404, "not found", {}, None)

                with patch.dict(os.environ, env, clear=True), patch.object(
                    _ei_mod, "_http_get_json", fetch_capital_or_summary
                ), patch.object(_rp_mod, "_capital_owner_http_get_json", fetch_owner_approval):
                    res = resolve_pool_risk_policy_binding(pool=pool_json)
                    self.assertTrue(res.resolved, res.reason)
                    self.assertEqual(res.profile_mapping_status, "approved_profile_mapping")
                    self.assertEqual(res.profile_mapping_approval_id, "apv-review")

                    provider = _ei_mod.build_production_expression_inputs(env)
                    inputs = provider({"capital_pool_id": "pool-review", "runtime_id": "rt-review"})
                    self.assertEqual(inputs["risk_budget"]["gross_limit"], 200000.0)
                    self.assertTrue(
                        seen_approval_urls
                        and all(
                            u == "http://capital:8092/api/capital-pools/pool-review/approvals/apv-review"
                            for u in seen_approval_urls
                        )
                    )

                def deny_owner_approval(url: str, headers: Mapping[str, str], timeout: float) -> Any:
                    raise urllib.error.HTTPError(url, 404, "not found", {}, None)

                with patch.dict(os.environ, env, clear=True), patch.object(
                    _ei_mod, "_http_get_json", fetch_capital_or_summary
                ), patch.object(_rp_mod, "_capital_owner_http_get_json", deny_owner_approval):
                    denied = resolve_pool_risk_policy_binding(pool=pool_json)
                    self.assertFalse(denied.resolved)
                    self.assertEqual(denied.reason_code, "risk_policy_profile_mapping_unapproved")
                    provider_denied = _ei_mod.build_production_expression_inputs(env)
                    with self.assertRaises(ExpressionInputsUnavailable) as caught:
                        provider_denied({"capital_pool_id": "pool-review", "runtime_id": "rt-review"})
                    self.assertEqual(caught.exception.missing, "risk_policy")
                    self.assertIn("risk_policy_profile_mapping_unapproved", caught.exception.detail)

    def test_build_expression_inputs_surfaces_policy_identity_net_single_name_reserve_and_reservations(self) -> None:
        policy = RiskPolicy.from_mapping(
            {
                **POLICY,
                "version": "1.2",
                "gross_limit": 1.8,
                "net_limit": 1.2,
                "max_leverage": 1.5,
                "max_single_name_weight": 0.30,
                "min_cash_reserve_pct": 0.10,
            }
        )
        summary = _summary(
            ledger_fill_count=1,
            executed_trade_count=1,
            ledger_cash=80000.0,
            positions=[
                {
                    "symbol": "2317.TWSE",
                    "quantity": 100.0,
                    "average_price": 200.0,
                    "mark_price": 200.0,
                    "market_value": 20000.0,
                    "currency": "TWD",
                }
            ],
            order_reservations=[
                {
                    "reservation_id": "res-competing-1",
                    "symbol": "2330.TW",
                    "side": "buy",
                    "kind": "cash_share",
                    "quantity": 10,
                    "price": 1000.0,
                    "notional": 10000.0,
                    "cash_reserved": 10014.25,
                }
            ],
        )
        inputs = build_expression_inputs(pool=_pool(budget=100000.0), policy=policy, summary=summary)
        budget = inputs["risk_budget"]
        self.assertEqual(budget["risk_policy_id"], "rp-pool-1")
        self.assertEqual(budget["risk_policy_version"], "1.2")
        self.assertEqual(budget["risk_policy_digest"], risk_policy_digest(policy))
        self.assertEqual(budget["equity"], 100000.0)
        self.assertEqual(budget["raw_cash"], 80000.0)
        self.assertEqual(budget["cash_reserved"], 10014.25)
        self.assertEqual(budget["cash_reserve_required"], 10000.0)
        self.assertEqual(budget["available_cash"], 59985.75)
        self.assertEqual(budget["available_buying_power"], 59985.75)
        self.assertEqual(budget["gross_limit"], 180000.0)
        self.assertEqual(budget["gross_used"], 30000.0)
        self.assertEqual(budget["net_limit"], 120000.0)
        self.assertEqual(budget["net_used"], 30000.0)
        self.assertEqual(budget["signed_net_used"], 30000.0)
        self.assertEqual(budget["max_leverage"], 1.5)
        self.assertEqual(budget["max_single_name_weight"], 0.30)
        self.assertEqual(budget["max_single_name_notional"], 30000.0)
        self.assertEqual(budget["underlying_exposures"], {"2317": 20000.0, "2330": 10000.0})
        self.assertEqual(len(budget["order_reservations"]), 1)
        self.assertEqual(set(inputs["persona_book"].keys()), {"positions", "gross_notional"})

    def test_low_profile_bounds_reduce_the_2317_452_share_request_and_name_the_limit(self) -> None:
        """Risk-officer drafted `low` policy (single name 20% / cash reserve 10% of NAV) governs sizing.

        100,000 TWD, 2317 @ 221 with Taiwan fees: the old inline v1.0 sized 451-452 shares (~100% of NAV);
        the drafted limits reach sizing through build_expression_inputs -> evaluate_pre_trade_sizing.
        """
        from services.execution.lean_runtime import expression_policy as ep
        from services.execution.lean_runtime.test_expression_policy import (
            PARAMS as EP_PARAMS, TJ_2317_CANDIDATES, TJ_2317_VIEW,
        )

        policy = RiskPolicy.from_mapping({
            **POLICY, "risk_policy_id": "rp-pool-low", "version": "2.0",
            "max_single_name_weight": 0.20, "min_cash_reserve_pct": 0.10,
        })
        inputs = build_expression_inputs(pool=_pool(budget=100000.0), policy=policy, summary=_summary())
        budget = inputs["risk_budget"]
        self.assertEqual(budget["max_single_name_notional"], 20000.0)
        self.assertEqual(budget["cash_reserve_required"], 10000.0)
        sizing = ep.evaluate_pre_trade_sizing(
            TJ_2317_VIEW, TJ_2317_CANDIDATES, {"positions": [], "gross_notional": 0.0}, budget, EP_PARAMS
        )
        self.assertEqual(sizing["permitted_units"], 90)
        self.assertLess(sizing["permitted_units"], 452)
        self.assertEqual(sizing["binding_limit"], "max_single_name_weight")
        self.assertLessEqual(sizing["order_notional"], 0.20 * 100000.0)
        self.assertGreaterEqual(sizing["remaining_cash"], 0.10 * 100000.0)
        self.assertLessEqual(sizing["after_trade_concentration_of_initial_capital"], 0.20)

    def test_blueprint_limits_sector_turnover_and_liquidity_facts_surface_in_risk_budget(self) -> None:
        import tempfile
        from pathlib import Path
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        policy = RiskPolicy.from_mapping(
            {
                **POLICY,
                "risk_policy_id": "rp-pool-blueprint",
                "version": "2.0",
                "max_single_name_weight": 0.20,
                "min_cash_reserve_pct": 0.10,
                "max_sector_exposure": {"24": 0.30, "*": 0.25},
                "turnover_limit": 1.2,
                "liquidity_constraints": {
                    "min_avg_daily_volume": 300_000.0,
                    "max_order_pct_adv": 0.05,
                },
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ind_dir = root / "normalized" / "tw_industry_classification" / "date=2026-11-24"
            ind_dir.mkdir(parents=True)
            with (ind_dir / "ingest-ind.jsonl").open("w", encoding="utf-8") as handle:
                for sym, code in (("2330", "24"), ("2303", "24"), ("2317", "25")):
                    handle.write(
                        json.dumps(
                            {
                                "source_id": "tw_official_industry_classification",
                                "metadata": {
                                    "normalized_row": {
                                        "symbol": sym,
                                        "industry_code": int(code),
                                        "industry_code_raw": code,
                                        "venue": "TWSE",
                                        "observed_at": "2026-11-24T02:00:00Z",
                                    }
                                },
                            }
                        )
                        + "\n"
                    )
            write_daily_bars_store(root, [f"2026-11-{day_idx:02d}" for day_idx in range(1, 21)], {"2330": 500_000.0})
            summary = _summary(
                ledger_fill_count=1,
                executed_trade_count=1,
                ledger_cash=80_000.0,
                positions=[
                    {
                        "symbol": "2330.TW",
                        "quantity": 20.0,
                        "average_price": 1000.0,
                        "mark_price": 1000.0,
                        "market_value": 20_000.0,
                        "currency": "TWD",
                    }
                ],
                ledger_book=_book({"2026-11-25": 20_000.0}),
            )
            inputs = build_expression_inputs(
                pool=_pool(budget=100_000.0),
                policy=policy,
                summary=summary,
                normalized_root=root,
                as_of_trading_day="2026-11-24",
                fill_session="2026-11-25",
            )
            budget = inputs["risk_budget"]
            self.assertEqual(budget["max_sector_exposure"], {"24": 0.30, "*": 0.25})
            self.assertEqual(budget["sector_by_underlying"]["2330"], "24")
            self.assertEqual(budget["sector_exposures"], {"24": 0.20})
            self.assertEqual(budget["missing_sector_underlyings"], [])
            self.assertEqual(budget["turnover_limit"], 1.2)
            self.assertEqual(budget["turnover_limit_notional"], 120_000.0)
            self.assertEqual(budget["turnover_used_notional"], 20_000.0)
            self.assertEqual(budget["turnover_used"], 0.20)
            self.assertFalse(budget["turnover_unavailable"])
            self.assertEqual(budget["avg_daily_volume_by_underlying"]["2330"], 500_000.0)
            self.assertEqual(set(inputs["persona_book"].keys()), {"positions", "gross_notional"})

            # When fills exist on the ledger without turnover history, turnover_unavailable is flagged.
            summary_no_turnover = _summary(
                ledger_fill_count=2,
                executed_trade_count=2,
                ledger_cash=80_000.0,
                positions=summary["positions"],
            )
            inputs_no_turnover = build_expression_inputs(
                pool=_pool(budget=100_000.0),
                policy=policy,
                summary=summary_no_turnover,
                normalized_root=root,
                as_of_trading_day="2026-11-24",
            )
            self.assertIsNone(inputs_no_turnover["risk_budget"]["turnover_used"])
            self.assertTrue(inputs_no_turnover["risk_budget"]["turnover_unavailable"])


HOSTED_3_0 = {
    "2330": {"max_sector_exposure": {"24": 0.15, "*": 0.15}, "liquidity_constraints": {"max_order_pct_adv": 0.0001}},
    "0050": {"max_sector_exposure": None, "liquidity_constraints": {"max_order_pct_adv": 0.001}},
    "2317": {"max_sector_exposure": None},
}
FACT_PRICE = {"2330": 1000.0, "0050": 60.0, "2317": 221.0}


def _cash_candidate(code: str) -> dict[str, Any]:
    return {**TJ_2317_CANDIDATES_FOR_FACTS[0], "instrument_id": f"eq:{code}", "underlying": code,
            "price": FACT_PRICE[code]}


def _facts_root(tmp: str, codes: dict[str, str], volumes: dict[str, float]):
    from pathlib import Path

    root = Path(tmp)
    ind = root / "normalized" / "tw_industry_classification" / "date=2026-11-24"
    ind.mkdir(parents=True)
    with (ind / "ingest-ind.jsonl").open("w", encoding="utf-8") as handle:
        for sym, code in codes.items():
            row = {"symbol": sym, "industry_code": int(code), "industry_code_raw": code,
                   "venue": "TWSE", "observed_at": "2026-11-24T02:00:00Z"}
            handle.write(json.dumps({"source_id": "tw_official_industry_classification",
                                     "metadata": {"normalized_row": row}}) + "\n")
    write_daily_bars_store(root, [f"2026-11-{d:02d}" for d in range(1, 21)], volumes)
    return root


class UsedTurnoverTests(unittest.TestCase):
    def test_window_counts_trading_sessions_ending_with_the_fill_session(self) -> None:
        from services.execution.lean_runtime.expression_inputs import used_turnover_notional as used

        book = {"2026-11-27": 5.0, "2026-11-30": 7.0, "2026-12-01": 11.0}
        self.assertEqual(used(book, "2026-11-30", 1), 7.0)  # the fill of the previous decision (27th) is not charged
        self.assertEqual(used(book, "2026-11-30", 2), 12.0)  # a window of two sessions reaches the Friday
        self.assertEqual(used(book, "2026-12-01", 1), 11.0)  # one session after a fill
        self.assertEqual(used(book, "2026-12-02", 1), 0.0)  # no entry: zero
        self.assertEqual(used({}, "2026-12-02", 1), 0.0)
        self.assertIsNone(used(None, "2026-12-02", 1))
        self.assertIsNone(used(book, None, 1))

    def test_friday_and_holiday_decisions_fill_at_the_next_trading_session(self) -> None:
        from datetime import datetime, timezone
        from services.execution.lean_runtime.expression_inputs import target_fill_session

        def at(text: str) -> str:
            return target_fill_session(datetime.fromisoformat(text).astimezone(timezone.utc)).isoformat()

        self.assertEqual(at("2026-12-04T14:00:00+08:00"), "2026-12-07")  # Friday after the close: Monday
        self.assertEqual(at("2026-12-07T08:30:00+08:00"), "2026-12-07")  # before the open: today
        self.assertEqual(at("2026-12-07T14:00:00+08:00"), "2026-12-08")  # one session after
        self.assertEqual(at("2026-12-31T14:00:00+08:00"), "2027-01-04")  # 2027-01-01 holiday, then the weekend
        self.assertEqual(at("2026-12-04T20:00:00-05:00"), "2026-12-07")  # the zone is Taiwan, not the caller's


class SingleSourceDecisionTests(unittest.TestCase):
    def _inputs(self, code: str, root, book: Any, **kw):
        policy = RiskPolicy.from_mapping({
            **POLICY, "risk_policy_id": f"rp-{code}", "version": "3.0", "gross_limit": 3.0, "net_limit": 3.0,
            "max_leverage": 3.0, "max_single_name_weight": 0.2, "turnover_limit": 0.3, **HOSTED_3_0[code]})
        summary = _summary(ledger_fill_count=2, executed_trade_count=2, ledger_cash=100_000.0, positions=[],
                           **({} if book is False else {"ledger_book": book}))
        return build_expression_inputs(pool=_pool(budget=100_000.0), policy=policy, summary=summary,
                                       normalized_root=str(root), as_of_trading_day="2026-11-24",
                                       fill_session="2026-11-25", **kw)

    def test_hosted_3_0_limits_with_a_flat_book_that_has_fills_open_a_long_and_never_stop_a_short(self) -> None:
        import tempfile
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        with tempfile.TemporaryDirectory() as tmp:
            root = _facts_root(tmp, {"2330": "24", "0050": "00", "2317": "25"},
                               {"2330": 5_000_000.0, "0050": 50_000_000.0, "2317": 9_000_000.0})
            for code in ("2330", "0050", "2317"):
                inputs = self._inputs(code, root, _book({"2026-11-20": 9_000.0}), symbols=[code])
                budget = inputs["risk_budget"]
                self.assertEqual(budget["turnover_used_notional"], 0.0, code)
                for direction in ("LONG", "SHORT"):
                    view = {"decision_id": "d1", "underlying": code, "direction": direction, "strength": 0.9}
                    out = ep.decide_validated(view, [_cash_candidate(code)], inputs["persona_book"], budget, EP_PARAMS_FACTS)
                    self.assertNotIn(out.get("detail"), ("turnover_unavailable", "sector_exposures_unavailable"))
                    if direction == "LONG":
                        self.assertEqual(out.get("instrument_id"), f"eq:{code}", (code, out))

    def test_a_missing_or_null_ledger_book_blocks_an_increase_and_never_a_close(self) -> None:
        import tempfile
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        held = {"positions": [{"underlying": "2317", "instrument_id": "eq:2317", "direction": "LONG", "units": 5}]}
        with tempfile.TemporaryDirectory() as tmp:
            root = _facts_root(tmp, {"2317": "25"}, {"2317": 9_000_000.0})
            for book in (False, _book(None)):
                budget = self._inputs("2317", root, book, symbols=["2317"])["risk_budget"]
                self.assertTrue(budget["turnover_unavailable"])
                long = {"decision_id": "d1", "underlying": "2317", "direction": "LONG", "strength": 0.9}
                out = ep.decide_validated(long, [_cash_candidate("2317")], {"positions": [], "gross_notional": 0.0},
                                          budget, EP_PARAMS_FACTS)
                self.assertEqual((out["reason_code"], out["detail"]), ("no_feasible_instrument", "turnover_unavailable"))
                flat = {**long, "direction": "FLAT"}
                out = ep.decide_validated(flat, [_cash_candidate("2317")], held, budget, EP_PARAMS_FACTS)
                self.assertEqual(out["reason_code"], "close_leg")

    def test_a_refused_ledger_book_is_unavailable_even_when_stale_account_facts_remain(self) -> None:
        import tempfile
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        with tempfile.TemporaryDirectory() as tmp:
            root = _facts_root(tmp, {"2317": "25"}, {"2317": 9_000_000.0})
            refused = {**_book({"2026-11-25": 1_000.0}), "refusal": {"code": "ledger_unreadable", "at": "2026-11-25T01:00:00Z"}}
            budget = self._inputs("2317", root, refused, symbols=["2317"])["risk_budget"]
            self.assertTrue(budget["turnover_unavailable"])
            self.assertIsNone(budget["turnover_used"])

    def test_zero_in_window_plus_open_reservations_is_used_and_allowed_up_to_the_limit(self) -> None:
        import tempfile
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        with tempfile.TemporaryDirectory() as tmp:
            root = _facts_root(tmp, {"2317": "25"}, {"2317": 9_000_000.0})
            reserved = {"order_reservations": [
                {"underlying": "2317", "instrument_id": "eq:2317", "direction": "LONG", "notional": 10_000.0}]}
            policy = RiskPolicy.from_mapping({
                **POLICY, "risk_policy_id": "rp-2317", "version": "3.0", "gross_limit": 3.0, "net_limit": 3.0,
                "max_leverage": 3.0, "max_single_name_weight": 0.2, "turnover_limit": 0.3, **HOSTED_3_0["2317"]})
            summary = _summary(ledger_fill_count=2, executed_trade_count=2, ledger_cash=100_000.0, positions=[],
                               ledger_book=_book({"2026-11-20": 9_000.0}), **reserved)
            budget = build_expression_inputs(
                pool=_pool(budget=100_000.0), policy=policy, summary=summary, normalized_root=str(root),
                as_of_trading_day="2026-11-24", fill_session="2026-11-25", symbols=["2317"])["risk_budget"]
            self.assertFalse(budget["turnover_unavailable"])
            self.assertEqual(budget["turnover_used_notional"], 10_000.0)  # zero in window + the open reservation
            self.assertEqual(budget["turnover_used"], 0.1)
            self.assertLessEqual(budget["turnover_used"], budget["turnover_limit"])

    def test_the_recorded_budget_carries_sectors_only_for_held_and_decided_symbols(self) -> None:
        import tempfile
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        with tempfile.TemporaryDirectory() as tmp:
            codes = {f"{1100 + i}": "24" for i in range(2000)}
            codes["2330"] = "24"
            root = _facts_root(tmp, codes, {"2330": 5_000_000.0})
            budget = self._inputs("2330", root, _book({}), symbols=["2330"])["risk_budget"]
            self.assertEqual(set(budget["sector_by_underlying"]), {"2330"})
            self.assertEqual(set(budget["avg_daily_volume_by_underlying"]), {"2330"})


if __name__ == "__main__":
    unittest.main()
