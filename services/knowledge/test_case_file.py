"""Unit tests for the decision case file composer (owner calls stubbed at http_json)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import jsonschema
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from services.knowledge import case_file as cf  # noqa: E402

SCHEMA = json.loads((Path(__file__).with_name("case_file.schema.json")).read_text())
OWNERS = cf.Owners(*(cf.OwnerEndpoint("http://x") for _ in range(6)))


def subject(**kw):
    base = dict(decision_type="trial_admission", persona_id="persona-a", tenant_id="t1",
                strategy_family="momentum", underlyings=("2330",), instrument_class="equity",
                member_artifact_refs=("reg-1",), backtest_run_refs=("bt-1",),
                persona_capital_binding_id="bind-1")
    base.update(kw)
    return cf.Subject(**base)


OP = cf.Caller("op-1", ("operator",), "sess-1")
SELF = cf.Caller("sess-a", ("persona_session",), "sess-1", persona_id="persona-a")


def fake(overrides=None, down=()):
    overrides = overrides or {}

    def call(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=10.0):
        for name in down:
            if name in path:
                raise cf.OwnerUnavailable("http_503")
        for prefix, value in overrides.items():
            if path.startswith(prefix):
                return value(params) if callable(value) else value
        if path.startswith("/api/registry/entries/"):
            return {"registry_id": path.rsplit("/", 1)[1], "strategy_id": "momentum", "artifact_state": "candidate"}
        if "/entries" in path:
            return []
        if "owner-binding" in path:
            return {"status": "done", "gate_verdict": {"passed": True}}
        if path.endswith("/strategy-pool"):
            return {"pool_version": 3, "members": []}
        if path.endswith("/versions"):
            return {"versions": [], "refusals": []}
        if path.startswith("/api/telemetry"):
            return {"summaries": [{"persona_capital_binding_id": "bind-1", "tenant_id": "t1",
                                   "member_virtual_books": [{"member_id": "reg-1", "pnl": 1}]}]}
        if path.startswith("/api/memory/retrieve"):
            return {"hits": []}
        if path.startswith("/api/search"):
            return {"retrieval_mode": "hybrid", "results": []}
        raise AssertionError(path)
    return call


def compose(sub=None, caller=OP, **kw):
    with mock.patch.object(cf, "http_json", fake(**kw)):
        return cf.compose_case_file(sub or subject(), caller, OWNERS)


class CaseFileTests(unittest.TestCase):
    def test_schema_valid_with_four_groups(self):
        out = compose()
        jsonschema.validate(out, SCHEMA)
        self.assertEqual(set(out["groups"]), set(cf.GROUPS))
        kinds = {i["kind"] for i in out["groups"]["facts"]["items"]}
        self.assertEqual(kinds, {"registry_entry", "backtest_gate_verdict", "strategy_pool", "member_virtual_book"})

    def test_missing_subject_fails_closed(self):
        for kw in ({"strategy_family": ""}, {"member_artifact_refs": ()}, {"decision_type": "yolo"}):
            with self.assertRaises(cf.CaseFileError):
                compose(subject(**kw))

    def test_unavailable_owner_recorded_not_silent(self):
        out = compose(down=("/api/registry/entries/",))
        facts = out["groups"]["facts"]
        self.assertEqual(facts["status"], "partial")
        self.assertIn({"owner": "registry:reg-1", "reason": "http_503"}, facts["unavailable"])
        out = compose(down=("/api/search",))
        self.assertEqual(out["groups"]["evidence"]["status"], "unavailable")
        self.assertIn("search_gateway", out["groups"]["evidence"]["reason"])

    def test_lesson_query_and_tags_from_subject(self):
        seen = []
        compose(overrides={"/api/memory/retrieve": lambda p: seen.append(dict(p, _l=p)) or {"hits": []}})
        inst = [p for p in seen if ("scope", "institutional") in p["_l"]][0]["_l"]
        d = dict(inst)
        self.assertIn("momentum", d["query"]); self.assertIn("2330", d["query"])
        tags = [v for k, v in inst if k == "tags"]
        for t in ("family:momentum", "underlying:2330", "instrument:equity", "decision:trial_admission"):
            self.assertIn(t, tags)

    def test_subject_anchors_passed_to_lessons_and_negative_memory(self):
        seen = []
        hit = {"type": "institutional", "relevance_score": 1.0,
               "entry": {"entry_id": "mem-1", "content": {"summary": "s", "tags": ["family:momentum", "negative_memory"]}}}
        other_decision_hit = {"type": "institutional", "relevance_score": 1.0,
                              "entry": {"entry_id": "mem-other-decision", "content": {
                                  "summary": "removal only", "tags": ["family:momentum", "decision:member_removal", "negative_memory"]}}}
        out = compose(overrides={"/api/memory/retrieve": lambda p: seen.append(list(p)) or {
            "hits": [hit, other_decision_hit], "retrieval_mode": "hindsight", "llm_layers": "disabled"}})
        self.assertTrue(seen)
        for params in seen:
            anchors = [v for k, v in params if k == "subject_anchors"]
            self.assertEqual(anchors, ["family:momentum", "underlying:2330", "instrument:equity"])
        items = out["groups"]["lessons"]["items"] + [
            i for i in out["groups"]["similar_history"]["items"] if i["kind"] == "memory_negative_memory"]
        self.assertTrue(items)
        for item in items:
            self.assertEqual(item["source_id"], "mem-1")
            self.assertEqual(item["retrieval_mode"], "hindsight")
            self.assertEqual(item["llm_layers"], "disabled")

    def test_regime_anchor_only_when_subject_carries_it(self):
        self.assertFalse([a for a in cf.subject_anchors(subject()) if a.startswith("regime:")])
        self.assertIn("regime:bull", cf.subject_anchors(subject(regime_tag="Bull")))
        self.assertFalse([a for a in cf.subject_anchors(subject()) if a.startswith("decision:")])

    def _persona_hits(self, params):
        scope = dict(params)["scope"]
        if scope == "institutional":
            return {"hits": []}
        roles = [v for k, v in params if k == "actor_roles"]
        hits = [{"type": "persona", "relevance_score": 2.0, "entry": {
            "memory_id": "pm-private", "persona_id": "persona-a", "relevance_scope": "persona_private",
            "content": {"summary": "private lesson"}}},
            {"type": "persona", "relevance_score": 1.0, "entry": {
                "memory_id": "pm-shared", "persona_id": "persona-a", "relevance_scope": "persona_and_committee",
                "content": {"summary": "shared lesson"}}},
            {"type": "persona", "relevance_score": 3.0, "entry": {
                "memory_id": "pm-other", "persona_id": "persona-b", "relevance_scope": "persona_and_committee",
                "content": {"summary": "other persona"}}}]
        return {"hits": hits, "roles": roles}

    def test_private_only_for_own_persona(self):
        ids = lambda out: {i["source_id"] for i in out["groups"]["lessons"]["items"]}
        op = compose(caller=OP, overrides={"/api/memory/retrieve": self._persona_hits})
        self.assertEqual(ids(op), {"pm-shared"})
        me = compose(caller=SELF, overrides={"/api/memory/retrieve": self._persona_hits})
        self.assertEqual(ids(me), {"pm-private", "pm-shared"})
        self.assertNotIn("pm-other", ids(me))

    def test_bounds_id_digest(self):
        big = {"hits": [{"type": "institutional", "relevance_score": i, "entry": {
            "entry_id": f"e{i}", "content": {"summary": "x" * 900}}} for i in range(20)]}
        with mock.patch.object(cf, "http_json", fake(overrides={"/api/memory/retrieve": big})):
            out = cf.compose_case_file(subject(), OP, OWNERS, budgets=cf.Budgets(3, 50, 200))
        lessons = out["groups"]["lessons"]
        self.assertLessEqual(len(lessons["items"]), 3)
        self.assertTrue(all(len(i["excerpt"]) <= 50 for g in out["groups"].values() for i in g["items"]))
        self.assertLessEqual(sum(len(i["excerpt"]) for g in out["groups"].values() for i in g["items"]), 200)
        self.assertTrue(lessons["truncated"])
        self.assertEqual(out["case_file_id"], "casefile-" + out["digest"][:24])
        from datetime import datetime, timezone
        fixed = lambda: datetime(2026, 11, 13, tzinfo=timezone.utc)
        with mock.patch.object(cf, "http_json", fake()):
            a = cf.compose_case_file(subject(), OP, OWNERS, now=fixed)
            b = cf.compose_case_file(subject(), OP, OWNERS, now=fixed)
        self.assertEqual(a, b)

    def test_hosted_member_entry_pool_weights_and_zero_observation_virtual_book_facts(self):
        ref = "artifact-persona-paper-039ad01f8bcd2b4aa466"
        pid = "persona-2448c7053e33ea48da47"
        binding_id = "pcb-persona-paper-039ad01f8bcd2b4aa466"
        hosted_entry = {
            "registry_id": ref,
            "artifact_type": "execution_bundle",
            "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
            "version": "1.0.0",
            "artifact_state": "approved",
            "owner_tenant": "t1",
            "metadata": {
                "market": "TW",
                "tenant_id": "t1",
                "persona_id": pid,
                "execution_context": "paper",
                "persona_capital_binding_id": binding_id,
                "strategy_artifact": {
                    "artifact_id": ref,
                    "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
                    "version": "1.0.0",
                    "strategy_logic": {
                        "kind": "close_to_close_momentum",
                        "positive_action": "BUY",
                        "non_positive_action": "SELL",
                    },
                    "parameters": {
                        "market": "TW",
                        "symbols": ["2330.TWSE"],
                        "data_source": "source-ingest:tw_price_daily",
                        "bar_frequency": "1d",
                        "lookback_bars": 2,
                        "momentum_threshold": 0.0,
                        "order_quantity": 1,
                        "quantity_type": "SHARES",
                        "zero_momentum_action": "SELL",
                        "strength_scale_k": 1.0,
                        "strength_floor_momentum": 0.01,
                    },
                },
            },
        }
        hosted_pool = {
            "pool_version": 4,
            "persona_id": pid,
            "tenant_id": "t1",
            "change_reason": "paper pool reweight: refused; virtual_book_source_missing",
            "members": [
                {
                    "artifact_ref": ref,
                    "stage": "active",
                    "risk_weight": 1.0,
                    "checksum": "sha256:" + "d" * 64,
                }
            ],
            "decision": {
                "action": "reweight",
                "status": "refused",
                "reasons": ["virtual_book_source_missing"],
                "health": {
                    "demand_reasons": ["health_inputs_unknown"],
                    "effective_bets": {"status": "unknown", "value": None, "reason": "health_window_missing_or_invalid"},
                },
            },
        }
        hosted_telemetry = {
            "summaries": [
                {
                    "persona_capital_binding_id": binding_id,
                    "tenant_id": "t1",
                    "member_virtual_books": [
                        {
                            "member_id": ref,
                            "artifact_id": ref,
                            "observation_count": 0,
                            "total_return": 0.0,
                            "sharpe_ratio": None,
                            "sharpe_undefined_reason": "insufficient_or_constant_returns",
                            "max_drawdown": 0.0,
                            "marks_complete": False,
                        }
                    ],
                }
            ]
        }
        sub = cf.Subject(
            decision_type="consult",
            persona_id=pid,
            tenant_id="t1",
            strategy_family="MT-1",
            member_artifact_refs=(ref,),
        )
        out = compose(
            sub,
            caller=OP,
            overrides={
                f"/api/registry/entries/{ref}": hosted_entry,
                f"/api/personas/{pid}/strategy-pool/versions": {"versions": [], "refusals": []},
                f"/api/personas/{pid}/strategy-pool": hosted_pool,
                "/api/telemetry/runtime-summaries": hosted_telemetry,
            },
        )
        jsonschema.validate(out, SCHEMA)
        facts = out["groups"]["facts"]
        by_kind = {i["kind"]: json.loads(i["excerpt"]) for i in facts["items"]}
        self.assertEqual(by_kind["registry_entry"]["strategy_family"], "close_to_close_momentum")
        self.assertEqual(by_kind["registry_entry"]["approved_scope"], "paper")
        self.assertEqual(by_kind["registry_entry"]["parameters"]["lookback_bars"], 2)
        self.assertEqual(by_kind["registry_entry"]["parameters"]["symbols"], ["2330.TWSE"])
        self.assertEqual(by_kind["strategy_pool"]["pool_version"], 4)
        self.assertEqual(
            by_kind["strategy_pool"]["members"],
            [{"artifact_ref": ref, "stage": "active", "risk_weight": 1.0}],
        )
        self.assertIn("virtual_book_source_missing", by_kind["strategy_pool"]["pool_health"]["unavailable_reason"])
        self.assertEqual(by_kind["member_virtual_book"]["observation_count"], 0)
        self.assertIn("zero_observations", by_kind["member_virtual_book"]["unavailable_reason"])
        self.assertIn(
            {"owner": f"telemetry:virtual_book:{ref}", "reason": "zero_observations:insufficient_or_constant_returns"},
            facts["unavailable"],
        )

    def test_bounded_owner_reads_and_structured_subject_fields(self):
        calls = []

        def tracking_http(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=10.0):
            calls.append(path)
            if path.startswith("/api/registry/entries/"):
                raise cf.OwnerUnavailable("http_404")
            if "owner-binding" in path:
                return {"status": "done", "gate_verdict": {"passed": True}}
            if path.endswith("/strategy-pool"):
                return {
                    "pool_version": 4,
                    "change_reason": "z" * 1000,
                    "members": [{"artifact_ref": f"m-{i}", "stage": "active", "risk_weight": 0.1} for i in range(20)],
                }
            if path.endswith("/versions"):
                return {"versions": [], "refusals": []}
            if path.startswith("/api/telemetry"):
                return {"summaries": []}
            if path.startswith("/api/memory/retrieve"):
                return {"hits": []}
            if path.startswith("/api/search"):
                return {"retrieval_mode": "hybrid", "results": []}
            return []

        many_sub = subject(
            member_artifact_refs=tuple(f"reg-{i}" for i in range(20)),
            backtest_run_refs=tuple(f"bt-{i}" for i in range(20)),
            strategy_families=tuple(f"fam-{i}" for i in range(20)),
        )
        with mock.patch.object(cf, "http_json", tracking_http):
            out = cf.compose_case_file(many_sub, OP, OWNERS)
        jsonschema.validate(out, SCHEMA)
        reg_reads = [p for p in calls if p.startswith("/api/registry/entries/")]
        bt_reads = [p for p in calls if "owner-binding" in p]
        fam_reads = [p for p in calls if "/api/registry/strategies/" in p]
        self.assertEqual(len(reg_reads), 8)
        self.assertEqual(len(bt_reads), 8)
        self.assertEqual(len(fam_reads), 8)
        facts = out["groups"]["facts"]
        self.assertTrue(facts["truncated"])
        self.assertLessEqual(len(facts["items"]), 8)
        for grp in out["groups"].values():
            for item in grp["items"]:
                self.assertLessEqual(len(item["excerpt"]), 400)
                self.assertLessEqual(len(json.dumps(item["subject_fields"])), 400)

        def heavy_http(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=10.0):
            if path.startswith("/api/registry/entries/"):
                rid = path.rsplit("/", 1)[1]
                return {
                    "registry_id": rid,
                    "strategy_id": "momentum",
                    "approved_scope": "paper",
                    "artifact_state": "approved",
                    "evaluation_summary": "x" * 400,
                    "parameters": {"note": "y" * 310},
                }
            if "/api/registry/strategies/" in path:
                return [
                    {
                        "registry_id": f"ret-{i}",
                        "strategy_id": "m-" + ("s" * 350),
                        "version": "1.0",
                        "artifact_state": "retired",
                        "evaluation_summary": "r" * 400,
                    }
                    for i in range(8)
                ]
            if path.endswith("/strategy-pool"):
                return {"pool_version": 4, "members": []}
            if path.endswith("/versions"):
                return {"versions": [], "refusals": []}
            if path.startswith("/api/telemetry"):
                return {"summaries": []}
            if path.startswith("/api/memory/retrieve"):
                return {
                    "hits": [
                        {
                            "type": "institutional",
                            "relevance_score": float(i),
                            "entry": {
                                "entry_id": f"mem-{i}",
                                "memory_type": "lesson",
                                "content": {
                                    "summary": "m" * 400,
                                    "tags": ["family:momentum", "negative_memory", "t:" + ("q" * 300)],
                                },
                            },
                        }
                        for i in range(8)
                    ]
                }
            if path.startswith("/api/search"):
                return {
                    "retrieval_mode": "hybrid",
                    "results": [
                        {
                            "result_id": f"s-{i}",
                            "relevance_score": 1.0,
                            "matched_items": [{"id": f"ev-{i}", "excerpt": "e" * 400}],
                        }
                        for i in range(8)
                    ],
                }
            return []

        with mock.patch.object(cf, "http_json", heavy_http):
            heavy_out = cf.compose_case_file(
                subject(member_artifact_refs=tuple(f"reg-{i}" for i in range(8)), backtest_run_refs=()),
                OP,
                OWNERS,
            )
        jsonschema.validate(heavy_out, SCHEMA)
        independent_total = sum(
            len(item["excerpt"]) + len(json.dumps(item["subject_fields"], sort_keys=True))
            for grp in heavy_out["groups"].values()
            for item in grp["items"]
        )
        self.assertLessEqual(independent_total, 12000)
        self.assertTrue(any(grp["truncated"] for grp in heavy_out["groups"].values()))

        def unicode_and_escaped_http(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=10.0):
            if path.startswith("/api/registry/entries/reg-zh"):
                return {
                    "registry_id": "reg-zh",
                    "strategy_id": "策略-" + ("中" * 20000),
                    "approved_scope": "paper",
                    "artifact_state": "approved",
                    "parameters": {"note": "中" * 20000},
                }
            if path.startswith("/api/registry/entries/reg-esc"):
                return {
                    "registry_id": "reg-esc",
                    "strategy_id": "strat-" + ('"' * 20000),
                    "approved_scope": "scope-" + ("\\" * 20000),
                    "artifact_state": "approved",
                    "parameters": {"note": '"' * 20000},
                }
            if path.endswith("/strategy-pool"):
                return {
                    "pool_version": 4,
                    "unavailable_reason": "原因-" + ("中" * 20000) + ('"' * 20000),
                    "members": [],
                }
            if path.endswith("/versions"):
                return {"versions": [], "refusals": []}
            if path.startswith("/api/telemetry"):
                return {"summaries": []}
            if path.startswith("/api/memory/retrieve"):
                return {
                    "hits": [
                        {
                            "type": "institutional",
                            "relevance_score": 1.0,
                            "entry": {
                                "entry_id": "mem-zh-esc",
                                "memory_type": "lesson-" + ('"' * 20000),
                                "content": {
                                    "summary": "中" * 1000,
                                    "tags": ["family:momentum", "中" * 20000, '"' * 20000],
                                },
                            },
                        }
                    ]
                }
            if path.startswith("/api/search"):
                return {"retrieval_mode": "hybrid", "results": []}
            return []

        with mock.patch.object(cf, "http_json", unicode_and_escaped_http):
            ue_out = cf.compose_case_file(
                subject(member_artifact_refs=("reg-zh", "reg-esc"), backtest_run_refs=()),
                OP,
                OWNERS,
            )
        jsonschema.validate(ue_out, SCHEMA)
        for grp in ue_out["groups"].values():
            for item in grp["items"]:
                self.assertLessEqual(len(item["excerpt"]), 400)
                self.assertLessEqual(len(json.dumps(item["subject_fields"], sort_keys=True)), 400)
                self.assertTrue(item["subject_fields"])

    def test_consult_empty_member_refs_resolves_active_pool_members_and_binds_search_jwt_identity(self):
        from scripts.issue_dev_paper_principals import issue_environment
        from scripts.test_issue_dev_paper_principals import configured

        values = issue_environment(configured())
        search_jwt = values["PANTHEON_SEARCH_SERVICE_TOKEN"]
        ref = "artifact-persona-paper-039ad01f8bcd2b4aa466"
        pid = "persona-2448c7053e33ea48da47"
        binding_id = "pcb-persona-paper-039ad01f8bcd2b4aa466"
        hosted_entry = {
            "registry_id": ref,
            "artifact_type": "execution_bundle",
            "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
            "version": "1.0.0",
            "artifact_state": "approved",
            "owner_tenant": "tenant-dev",
            "metadata": {
                "market": "TW",
                "tenant_id": "tenant-dev",
                "persona_id": pid,
                "execution_context": "paper",
                "persona_capital_binding_id": binding_id,
                "strategy_artifact": {
                    "artifact_id": ref,
                    "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
                    "version": "1.0.0",
                    "strategy_logic": {
                        "kind": "close_to_close_momentum",
                        "positive_action": "BUY",
                        "non_positive_action": "SELL",
                    },
                    "parameters": {"market": "TW", "symbols": ["2330.TWSE"], "lookback_bars": 2},
                },
            },
        }
        hosted_pool = {
            "pool_version": 4,
            "persona_id": pid,
            "tenant_id": "tenant-dev",
            "members": [
                {"artifact_ref": ref, "stage": "active", "risk_weight": 1.0},
                {"artifact_ref": "artifact-removed-old", "stage": "removed", "risk_weight": 0.0},
            ],
        }
        hosted_telemetry = {
            "summaries": [
                {
                    "persona_capital_binding_id": binding_id,
                    "tenant_id": "tenant-dev",
                    "member_virtual_books": [
                        {
                            "member_id": ref,
                            "artifact_id": ref,
                            "observation_count": 5,
                            "total_return": 0.012,
                            "sharpe_ratio": 1.4,
                            "max_drawdown": 0.004,
                            "marks_complete": True,
                        }
                    ],
                }
            ]
        }
        seen_search_bodies: list[dict] = []

        def fake_http(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=10.0):
            if path == f"/api/personas/{pid}/strategy-pool":
                return hosted_pool
            if path == f"/api/registry/entries/{ref}":
                return hosted_entry
            if path == "/api/telemetry/runtime-summaries":
                return hosted_telemetry
            if path == "/api/search/v2/query":
                seen_search_bodies.append(dict(body or {}))
                return {"retrieval_mode": "hybrid", "results": []}
            if path.endswith("/versions"):
                return {"versions": [], "refusals": []}
            if path.startswith("/api/memory/retrieve"):
                return {"hits": []}
            return []

        owners = cf.Owners(
            registry=cf.OwnerEndpoint("http://registry"),
            research=cf.OwnerEndpoint("http://research"),
            pool=cf.OwnerEndpoint("http://persona"),
            telemetry=cf.OwnerEndpoint("http://telemetry", values["CONSULTATION_TELEMETRY_READ_TOKEN"]),
            memory=cf.OwnerEndpoint("http://memory", values["CONSULTATION_MEMORY_READ_TOKEN"]),
            search=cf.OwnerEndpoint("http://search", search_jwt),
        )
        mem_caller = cf.Caller(
            actor_id="pantheon-dev-consultation-memory-reader",
            actor_roles=("consultation_session",),
            session_id="meeting-mtg-1",
            persona_id="",
        )
        sub = cf.Subject(
            decision_type="consult",
            persona_id=pid,
            tenant_id="tenant-dev",
            strategy_family="MT-1",
            member_artifact_refs=(),
        )
        with mock.patch.object(cf, "http_json", fake_http):
            out = cf.compose_case_file(sub, mem_caller, owners)

        jsonschema.validate(out, SCHEMA)
        # 1. Active pool member ref was resolved from Registry even though member_artifact_refs started empty
        self.assertEqual(out["subject"]["member_artifact_refs"], [ref])
        self.assertEqual(out["subject"]["strategy_family"], "strategy-persona-039ad01f8bcd2b4aa466")
        self.assertEqual(out["subject"]["underlyings"], ["2330"])
        facts_kinds = {i["kind"]: i for i in out["groups"]["facts"]["items"]}
        self.assertIn("registry_entry", facts_kinds)
        self.assertIn("member_virtual_book", facts_kinds)
        self.assertEqual(facts_kinds["registry_entry"]["source_id"], ref)
        self.assertEqual(facts_kinds["member_virtual_book"]["source_id"], ref)

        # 2. Search query bound actor_ref and role_refs to PANTHEON_SEARCH_SERVICE_TOKEN JWT claims
        self.assertEqual(len(seen_search_bodies), 1)
        self.assertEqual(seen_search_bodies[0]["actor_ref"], "persona_cycle_controller")
        self.assertEqual(seen_search_bodies[0]["role_refs"], ["researcher", "persona_session"])


def test_http_json_memory_owner_timeout_default_and_override():
    import io

    with mock.patch.object(cf.urllib.request, "urlopen") as open_url:
        open_url.return_value.__enter__.side_effect = lambda: io.BytesIO(b'{"hits": []}')
        endpoint = cf.OwnerEndpoint("http://memory.invalid", "synthetic-token")
        assert cf.http_json(endpoint, "/api/memory/retrieve", tenant_id="t1") == {"hits": []}
        assert open_url.call_args.kwargs["timeout"] == 15.0
        cf.http_json(endpoint, "/api/memory/retrieve", tenant_id="t1", timeout=23.0)
        assert open_url.call_args.kwargs["timeout"] == 23.0


# ---- PUBLICATION-PANEL-CASE-FILE-SOURCES-AND-CLAIM-SUBJECT-20261127 -------------------------------

def _research_owner_binding_roles() -> frozenset:
    """The roles the real research owner admits on GET .../owner-binding, read from its source.

    Parsed (not imported) so the double enforces exactly what services/research/main.py enforces.
    """
    import ast

    from services.deployment.auth import AUTHENTICATED_SERVICE_ROLES

    tree = ast.parse((Path(__file__).resolve().parents[1] / "research" / "main.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_BACKTEST_OWNER_READ_ROLES" for t in node.targets):
            roles = set()
            for element in ast.walk(node.value):
                if isinstance(element, ast.Constant) and isinstance(element.value, str):
                    roles.add(element.value)
                if isinstance(element, ast.Starred) and getattr(element.value, "id", "") == "AUTHENTICATED_SERVICE_ROLES":
                    roles.update(AUTHENTICATED_SERVICE_ROLES)
            return frozenset(roles)
    raise AssertionError("_BACKTEST_OWNER_READ_ROLES not found in research main")


def _unsigned_token(subject: str, roles: list) -> str:
    import base64

    enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    return ".".join([enc(b'{"alg":"none"}'), enc(json.dumps({"sub": subject, "roles": roles}).encode()), "sig"])


class _OwnersDouble:
    """Local HTTP owners: a research owner enforcing roles and a search gateway with a delay."""

    def __init__(self, *, search_delay: float = 0.0):
        import base64
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        accepted = _research_owner_binding_roles()
        self.seen_research_subjects: list = []
        double = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if "/owner-binding" in self.path:
                    bearer = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                    try:
                        payload = bearer.split(".")[1]
                        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                    except Exception:
                        return self._send(401, {"detail": "Missing or invalid bearer"})
                    double.seen_research_subjects.append(claims.get("sub"))
                    roles = list(claims.get("roles") or [])
                    if not set(roles) & accepted:
                        return self._send(403, {"detail": f"Role {roles} not authorized; need one of {sorted(accepted)}"})
                    return self._send(200, {"status": "completed", "gate_verdict": {"admission_status": "admitted"},
                                            "evaluation_digest": "d1", "dataset_id": "ds1"})
                return self._send(404, {"detail": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path.startswith("/api/search"):
                    import time as _t
                    _t.sleep(search_delay)
                    try:
                        return self._send(200, {"retrieval_mode": "hybrid", "results": []})
                    except OSError:  # client gave up (bounded timeout)
                        return None
                return self._send(404, {"detail": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _offline_http(real, *, research=True):
    """Real http_json for research/search (the doubles); the default fake for every other owner."""
    other = fake()

    def call(endpoint, path, **kw):
        if ("/owner-binding" in path and research) or path.startswith("/api/search"):
            return real(endpoint, path, **kw)
        return other(endpoint, path, **kw)
    return call


def _env_with_token_file(tmp_path, url, variable, token, **extra):
    path = tmp_path / variable
    path.write_text(token)
    path.chmod(0o600)
    return {"PANTHEON_RESEARCH_API_URL": url, "PANTHEON_SEARCH_API_URL": url,
            "PANTHEON_RESEARCH_SERVICE_TOKEN": _unsigned_token("persona-pool-cycle", ["viewer"]),
            variable + "_FILE": str(path), **extra}


def test_issued_case_file_research_reader_role_is_admitted_by_owner_binding_and_no_broader():
    from scripts.issue_dev_paper_principals import CONSUMER_FILES, READERS

    subject_id, role = READERS["CONSULTATION_CASE_FILE_RESEARCH_READ_TOKEN"]
    roles = [role] if isinstance(role, str) else list(role)
    accepted = _research_owner_binding_roles()
    assert roles == ["service"] and set(roles) <= accepted
    # No decision/operator/registry-mutation role and no viewer (which the route refuses).
    assert not {"viewer", "operator", "admin", "approver", "automated_gate", "registry-writer",
                "governance_reviewer", "risk_owner", "governance_committee"} & set(roles)
    # Distinct read subject: the research write owner honours "service" only for these named subjects.
    assert subject_id not in {"consultation-svc", "persona-pool-cycle", "research-orchestrator"}
    assert "CONSULTATION_CASE_FILE_RESEARCH_READ_TOKEN" in CONSUMER_FILES["consultation-svc"]
    # The 2026-11-24 403: the shared PANTHEON_RESEARCH_SERVICE_TOKEN is persona-pool-cycle/viewer.
    assert READERS["PERSONA_RESEARCH_SERVICE_TOKEN"] == ("persona-pool-cycle", "viewer")
    assert "viewer" not in accepted


def test_owners_from_env_token_keys_selects_issued_research_reader(tmp_path):
    key = "CONSULTATION_CASE_FILE_RESEARCH_READ_TOKEN"
    issued = _unsigned_token("pantheon-dev-consultation-case-file-research-reader", ["service"])
    env = _env_with_token_file(tmp_path, "http://research.invalid", key, issued)
    assert cf.Owners.from_env(env).research.token == env["PANTHEON_RESEARCH_SERVICE_TOKEN"]  # other callers
    assert cf.Owners.from_env(env, token_keys={"research": key}).research.token == issued
    # Unconfigured override -> shared default; configured-but-unreadable -> no credential, never the default.
    bare = {k: v for k, v in env.items() if not k.startswith(key)}
    assert cf.Owners.from_env(bare, token_keys={"research": key}).research.token == bare["PANTHEON_RESEARCH_SERVICE_TOKEN"]
    (tmp_path / key).chmod(0o644)
    assert cf.Owners.from_env(env, token_keys={"research": key}).research.token == ""


def test_case_file_research_facts_available_with_issued_reader_and_403_with_viewer(tmp_path):
    key = "CONSULTATION_CASE_FILE_RESEARCH_READ_TOKEN"
    double = _OwnersDouble()
    try:
        env = _env_with_token_file(tmp_path, double.url, key,
                                   _unsigned_token("pantheon-dev-consultation-case-file-research-reader", ["service"]))
        real = cf.http_json
        run = "persona-provisioning-forward-artifact-039ad01f8bcd2b4aa466"
        for owners, expect_ok in ((cf.Owners.from_env(env, token_keys={"research": key}), True),
                                  (cf.Owners.from_env(env), False)):
            owners = cf.Owners(*(getattr(owners, n) or cf.OwnerEndpoint("http://x")
                                 for n in ("registry", "research", "pool", "telemetry", "memory", "search")))
            with mock.patch.object(cf, "http_json", _offline_http(real)):
                out = cf.compose_case_file(subject(backtest_run_refs=(run,)), OP, owners)
            facts = out["groups"]["facts"]
            verdicts = [i for i in facts["items"] if i["kind"] == "backtest_gate_verdict"]
            missing = {u["owner"]: u["reason"] for u in facts["unavailable"]}
            if expect_ok:
                assert verdicts and f"research:{run}" not in missing
            else:  # reproduces the hosted 2026-11-24 answer
                assert not verdicts and missing[f"research:{run}"].startswith("http_403:Role ['viewer'] not authorized")
        assert double.seen_research_subjects == ["pantheon-dev-consultation-case-file-research-reader",
                                                 "persona-pool-cycle"]
    finally:
        double.close()


def test_search_gateway_timeout_is_bounded_named_and_does_not_fail_other_sources(tmp_path, monkeypatch):
    # The search call must carry the search budget (1s), not the 15s owner default, and a
    # timeout at that budget must be named without failing the other sources. The socket
    # layer is replaced by one that records the timeout it was given and times out.
    monkeypatch.setenv(cf.SEARCH_TIMEOUT_ENV, "1")
    search_timeouts: list = []

    def timing_out_urlopen(request, timeout=None):
        search_timeouts.append(timeout)
        raise TimeoutError("timed out")

    other = fake()
    real_http_json = cf.http_json

    def call(endpoint, path, **kw):
        if path.startswith("/api/search"):
            return real_http_json(endpoint, path, **kw)
        return other(endpoint, path, **kw)

    owners = cf.Owners(*(cf.OwnerEndpoint("http://x") for _ in range(6)))
    with mock.patch.object(cf, "http_json", call), mock.patch.object(cf.urllib.request, "urlopen", timing_out_urlopen):
        out = cf.compose_case_file(subject(), OP, owners)
    assert search_timeouts and set(search_timeouts) == {1.0}, search_timeouts  # search budget, not 15s default
    evidence = out["groups"]["evidence"]
    assert evidence["status"] == "unavailable"
    assert evidence["unavailable"] == [{"owner": "search_gateway", "reason": "owner_timeout:1s"}]
    assert evidence["reason"] == "search_gateway:owner_timeout:1s"
    assert out["groups"]["facts"]["status"] == "ok" and out["groups"]["facts"]["items"]
    baseline = compose()  # same owners, search answering normally
    for name in ("facts", "similar_history", "lessons"):
        assert out["groups"][name] == baseline["groups"][name], name
    jsonschema.validate(out, SCHEMA)


def _compose_with_search_outcomes(*outcomes):
    """Compose while the Search query returns or raises ``outcomes`` in order."""
    other, queue, sent, waits = fake(), list(outcomes), [], []

    def call(endpoint, path, **kw):
        if path != "/api/search/v2/query":
            return other(endpoint, path, **kw)
        sent.append(json.dumps([kw["tenant_id"], kw["method"], kw["timeout"], kw["body"]], sort_keys=True))
        outcome = queue.pop(0)
        if isinstance(outcome, str):
            raise cf.OwnerUnavailable(outcome)
        return outcome

    owners = cf.Owners(*(cf.OwnerEndpoint("http://x") for _ in range(6)))
    with mock.patch.object(cf, "http_json", call):
        out = cf.compose_case_file(subject(), OP, owners, record_search_request=True, sleep=waits.append)
    assert not queue, "fewer Search attempts than expected"
    return out["groups"]["evidence"], sent, waits


@pytest.mark.parametrize("first", ["owner_timeout:8s", "http_504:search_timeout"])
def test_search_timeout_is_retried_once_with_the_identical_request(first):
    answer = {"retrieval_mode": "hybrid", "results": [
        {"result_id": "ko-1", "answer_context": "2330 news", "citations": ["c1"]}]}
    evidence, sent, waits = _compose_with_search_outcomes(first, answer)
    assert len(sent) == 2 and sent[0] == sent[1]
    assert waits == [cf.SEARCH_RETRY_BACKOFF_SECONDS] and 0 < waits[0] <= 0.5
    assert evidence["status"] == "ok" and not evidence["unavailable"]
    assert [i["source_id"] for i in evidence["items"]] == ["ko-1"]


@pytest.mark.parametrize("failure,reason", [
    ("owner_timeout:8s", "owner_timeout:8s"),
    ("http_504:search_timeout", "owner_timeout:http_504"),
])
def test_search_two_timeouts_fail_closed_with_the_existing_reason(failure, reason):
    evidence, sent, waits = _compose_with_search_outcomes(failure, failure)
    assert len(sent) == 2 and len(waits) == 1
    assert evidence["status"] == "unavailable" and not evidence["items"]
    assert evidence["unavailable"] == [{"owner": "search_gateway", "reason": reason}]
    assert evidence["search_request_id"] == json.loads(sent[0])[3]["request_id"]


@pytest.mark.parametrize("failure,reason", [
    ("http_401:credential_missing", "http_401:credential_missing"),
    ("http_403:authz_denied", "http_403:authz_denied"),
    ("http_400:bad request", "http_400"),
    ("http_408:request timeout", "http_408:timeout"),
    ("http_429:rate_limited", "http_429"),
    ("http_503:timeout", "http_503:timeout"),
    ("http_504", "http_504"),
    ("owner_unreachable:OSError", "owner_unreachable:OSError"),
])
def test_search_refusals_and_other_errors_are_not_retried(failure, reason):
    evidence, sent, waits = _compose_with_search_outcomes(failure)
    assert len(sent) == 1 and not waits
    assert evidence["unavailable"] == [{"owner": "search_gateway", "reason": reason}]


def test_search_refusal_after_a_timeout_stops_and_reports_the_refusal():
    evidence, sent, waits = _compose_with_search_outcomes("owner_timeout:8s", "http_403:authz_denied")
    assert len(sent) == 2 and len(waits) == 1
    assert evidence["unavailable"] == [{"owner": "search_gateway", "reason": "http_403:authz_denied"}]


@pytest.mark.parametrize("decision_type,before,first,second_timeout", [
    ("research_demand", 0.0, 8.0, None),  # a default client timeout leaves no room inside a 10 s caller
    ("research_demand", 0.0, 6.0, 1.7),   # 8 s budget - 6 s first attempt - 0.25 s backoff
    ("research_demand", 0.5, 6.0, 1.2),   # time spent on the other sources counts too
    ("research_demand", 1.0, 6.0, None),  # under the minimum Search timeout: no retry
    ("research_demand", 0.0, 3.0, 4.7),
    ("evolution_proposal", 3.8, 8.0, 8.0),  # only the research-demand caller is bounded
])
def test_research_demand_retry_waits_only_for_the_remaining_budget(decision_type, before, first, second_timeout):
    other, now, timeouts, waits, spent = fake(), [100.0], [], [], [before]

    def call(endpoint, path, **kw):
        if path != "/api/search/v2/query":
            now[0] += spent.pop() if spent else 0.0  # earlier sources, charged once
            return other(endpoint, path, **kw)
        timeouts.append(kw["timeout"])
        now[0] += first if len(timeouts) == 1 else kw["timeout"]
        raise cf.OwnerUnavailable("http_504:search_timeout" if first < kw["timeout"] and len(timeouts) == 1
                                  else f"owner_timeout:{kw['timeout']:g}s")

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    owners = cf.Owners(*(cf.OwnerEndpoint("http://x") for _ in range(6)))
    with mock.patch.object(cf, "http_json", call):
        out = cf.compose_case_file(subject(decision_type=decision_type), OP, owners,
                                   sleep=sleep, clock=lambda: now[0])
    assert timeouts == [8.0] + ([second_timeout] if second_timeout else [])
    assert len(waits) == len(timeouts) - 1
    assert out["groups"]["evidence"]["status"] == "unavailable"
    if decision_type == "research_demand":
        # The meeting dispatcher gives up after 10 s; keep 2 s for transit and the save.
        assert now[0] - 100.0 <= 8.0 == cf.RESEARCH_DEMAND_SEARCH_BUDGET_SECONDS


def test_research_demand_short_retry_still_succeeds():
    answer = {"retrieval_mode": "hybrid", "results": [
        {"result_id": "ko-1", "answer_context": "2330 news", "citations": ["c1"]}]}
    other, queue, sent = fake(), ["http_504:search_timeout", answer], []

    def call(endpoint, path, **kw):
        if path != "/api/search/v2/query":
            return other(endpoint, path, **kw)
        sent.append((kw["timeout"], kw["body"]["request_id"]))
        outcome = queue.pop(0)
        if isinstance(outcome, str):
            raise cf.OwnerUnavailable(outcome)
        return outcome

    owners = cf.Owners(*(cf.OwnerEndpoint("http://x") for _ in range(6)))
    with mock.patch.object(cf, "http_json", call):
        out = cf.compose_case_file(subject(decision_type="research_demand"), OP, owners,
                                   sleep=lambda _: None, clock=lambda: 0.0)
    assert len(sent) == 2 and sent[0][1] == sent[1][1] and sent[1][0] == 7.7
    assert [i["source_id"] for i in out["groups"]["evidence"]["items"]] == ["ko-1"]


def test_search_timeout_seconds_default_and_clamped():
    assert cf.search_timeout_seconds({}) == cf.SEARCH_TIMEOUT_DEFAULT
    assert cf.search_timeout_seconds({cf.SEARCH_TIMEOUT_ENV: "0"}) == 1.0
    assert cf.search_timeout_seconds({cf.SEARCH_TIMEOUT_ENV: "600"}) == 15.0
    assert cf.search_timeout_seconds({cf.SEARCH_TIMEOUT_ENV: "nan"}) == cf.SEARCH_TIMEOUT_DEFAULT
    assert cf.search_timeout_seconds({cf.SEARCH_TIMEOUT_ENV: "junk"}) == cf.SEARCH_TIMEOUT_DEFAULT


def test_http_json_names_timeouts_and_keeps_other_transport_errors():
    import socket

    endpoint = cf.OwnerEndpoint("http://owner.invalid")
    for exc in (TimeoutError("slow"), socket.timeout("slow"), cf.urllib.error.URLError(TimeoutError("slow"))):
        with mock.patch.object(cf.urllib.request, "urlopen", side_effect=exc):
            try:
                cf.http_json(endpoint, "/x", tenant_id="t1", timeout=2.5)
            except cf.OwnerUnavailable as err:
                assert err.reason == "owner_timeout:2.5s"
            else:
                raise AssertionError("expected OwnerUnavailable")
    with mock.patch.object(cf.urllib.request, "urlopen", side_effect=ConnectionRefusedError()):
        try:
            cf.http_json(endpoint, "/x", tenant_id="t1")
        except cf.OwnerUnavailable as err:
            assert err.reason == "owner_unreachable:ConnectionRefusedError"


class CaseFileQueryAttributionTests(unittest.TestCase):
    """RETRIEVAL-CASE-FILE-QUERY-ATTRIBUTION-20261130: Search request carries caller attribution only."""

    def _search_body(self, caller, sub=None):
        bodies = []
        base = fake()

        def call(endpoint, path, **kw):
            if path == "/api/search/v2/query":
                bodies.append(kw.get("body"))
                if kw.get("body", {}).get("source_event_id") is None and (sub is not None):
                    return {"retrieval_mode": "hybrid", "results": [{"result_id": "r1", "relevance_score": 0.5,
                            "matched_items": [{"object_id": "s1", "excerpt": "an excerpt"}], "citations": []}]}
            return base(endpoint, path, **kw)

        with mock.patch.object(cf, "http_json", call):
            out = cf.compose_case_file(sub or subject(), caller, OWNERS,
                                       now=lambda: __import__("datetime").datetime(2026, 11, 30, tzinfo=__import__("datetime").timezone.utc))
        self.assertEqual(len(bodies), 1)
        return bodies[0], out

    def test_decision_type_and_owned_event_are_forwarded(self):
        caller = cf.Caller("op-1", ("operator",), "sess-1", source_event_id="ooda-persona-" + "a" * 64)
        body, _ = self._search_body(caller)
        self.assertEqual(body["caller_decision_type"], subject().decision_type)
        self.assertEqual(body["source_event_id"], "ooda-persona-" + "a" * 64)

    def test_missing_or_invalid_event_is_sent_as_missing_not_invented(self):
        for bad in ("", "   ", "a b", "evt\n1", "x" * 257, None, 42):
            with self.subTest(bad=bad):
                body, _ = self._search_body(cf.Caller("op-1", ("operator",), "sess-1", source_event_id=bad))
                self.assertIsNone(body["source_event_id"])
                self.assertEqual(body["caller_decision_type"], subject().decision_type)
                self.assertEqual(body["request_id"], "case-file-sess-1")  # never substituted

    def test_attribution_does_not_change_query_scope_or_case_file_digest(self):
        plain, out_plain = self._search_body(OP)
        attributed, out_attr = self._search_body(
            cf.Caller("op-1", ("operator",), "sess-1", source_event_id="evt-1"))
        strip = lambda b: {k: v for k, v in b.items() if k not in {"caller_decision_type", "source_event_id"}}
        self.assertEqual(strip(plain), strip(attributed))
        self.assertEqual(out_plain["digest"], out_attr["digest"])
        self.assertNotIn("evt-1", json.dumps(out_attr))

    def test_empty_and_unavailable_search_keep_the_query_actually_sent(self):
        from dataclasses import replace
        import jsonschema
        from pathlib import Path
        schema = json.loads(Path(cf.__file__).with_name("case_file.schema.json").read_text())
        for mode in ("empty", "unavailable"):
            sent = []
            base = fake()

            def call(endpoint, path, **kw):
                if path == "/api/search/v2/query":
                    sent.append(kw["body"])
                    if mode == "unavailable":
                        raise cf.OwnerUnavailable("controlled_owner_unavailable")
                    return {"retrieval_mode": "hybrid", "results": []}
                return base(endpoint, path, **kw)

            with mock.patch.object(cf, "http_json", call):
                out = cf.compose_case_file(replace(subject(), question="Why did exits lag in March?"), OP, OWNERS,
                                           record_search_request=True)
            group = out["groups"]["evidence"]
            self.assertEqual(group["status"], mode)
            self.assertEqual(group["search_query"], sent[0]["query"])
            self.assertEqual(group["search_request_id"], sent[0]["request_id"])
            self.assertNotEqual(group["search_query"], out["lesson_query"]["query"])  # not the Memory lesson query
            self.assertFalse(group["items"])  # no fabricated hit
            with mock.patch.object(cf, "http_json", call):
                default = cf.compose_case_file(replace(subject(), question="Why did exits lag in March?"), OP, OWNERS)
            self.assertNotIn("search_query", default["groups"]["evidence"])
            jsonschema.validate(default, schema)  # the schema-conformant default is unchanged
            with mock.patch.object(cf, "http_json", call):
                plain = cf.compose_case_file(subject(), OP, OWNERS)
            self.assertNotIn("search_query", plain["groups"]["evidence"])

    def test_same_strategy_two_questions_issue_distinct_search_queries(self):
        from dataclasses import replace
        q1, out1 = self._search_body(OP, replace(subject(), question="Why did exits lag in March?"))
        q2, out2 = self._search_body(OP, replace(subject(), question="Should the concentration cap be lowered?"))
        plain, out_plain = self._search_body(OP, subject())
        self.assertNotEqual(q1["query"], q2["query"])
        # CASE-FILE-EVIDENCE-REAL-QUESTION: the typed question is now part of a sentence about the company and
        # mechanism (it no longer leads with the strategy family, an internal name).
        self.assertIn("Why did exits lag in March?", q1["query"])
        self.assertNotIn(subject().strategy_family, q1["query"].split())
        for body, out in ((q1, out1), (q2, out2)):
            items = out["groups"]["evidence"]["items"]
            self.assertTrue(items)
            self.assertTrue(all(i["subject_fields"]["search_query"] == body["query"] for i in items))
        # no typed question: the sentence is built from the underlying only, and lesson_query is untouched
        self.assertEqual(plain["query"], "Recent news, filings and research about 台積電 (2330)")
        self.assertEqual(cf.lesson_query(subject())[0], "momentum 2330 equity trial admission")
        import jsonschema
        from pathlib import Path
        schema = json.loads(Path(cf.__file__).with_name("case_file.schema.json").read_text())
        for out in (out1, out_plain):
            jsonschema.validate(out, schema)

    def test_source_event_ref_bounds(self):
        self.assertEqual(cf.source_event_ref("  rd-abc  "), "rd-abc")
        self.assertEqual(cf.source_event_ref("x" * 256), "x" * 256)
        self.assertIsNone(cf.source_event_ref("x" * 257))


class CaseFileSearchSourceTypesTests(unittest.TestCase):
    """KNOWLEDGE-CASE-FILE-SEARCH-SOURCE-TYPES-20261203: composer requests only valid narrative SourceTypes."""

    def _captured_search_body(self, sub=None, caller=OP):
        bodies = []
        base = fake()

        def call(endpoint, path, **kw):
            if path == "/api/search/v2/query":
                bodies.append(kw.get("body"))
            return base(endpoint, path, **kw)

        from datetime import datetime, timezone
        fixed = lambda: datetime(2026, 12, 3, tzinfo=timezone.utc)
        with mock.patch.object(cf, "http_json", call):
            out = cf.compose_case_file(sub or subject(), caller, OWNERS, now=fixed)
        self.assertEqual(len(bodies), 1)
        return bodies[0], out

    def test_every_composer_source_type_is_a_valid_search_source_type(self):
        from services.source_ingestion.connectors.base import SourceType

        body, _ = self._captured_search_body()
        sent = body["source_types"]
        valid = {st.value for st in SourceType}
        self.assertTrue(sent)
        self.assertEqual(len(sent), len(set(sent)), f"duplicate source_types: {sent}")
        invalid = set(sent) - valid
        self.assertEqual(
            invalid,
            set(),
            f"case_file composer sent source_types unknown to Search SourceType: {sorted(invalid)}",
        )

    def test_composer_requests_exact_narrative_evidence_source_types(self):
        body, out = self._captured_search_body()
        sent = body["source_types"]
        expected = {"news", "social", "paper", "filing", "macro", "internal_note"}
        self.assertEqual(len(sent), len(set(sent)))
        self.assertEqual(set(sent), expected)
        for removed in ("research_finding", "source_document"):
            self.assertNotIn(removed, sent)
        for owner_fact_type in ("market", "telemetry", "alpha_db", "repo"):
            self.assertNotIn(owner_fact_type, sent)
        # Other evidence request fields and questionless digest remain unchanged.
        # The evidence query is the real question now; the memory lesson query is unchanged.
        self.assertEqual(body["query"], "Recent news, filings and research about 台積電 (2330)")
        self.assertEqual(cf.lesson_query(subject())[0], "momentum 2330 equity trial admission")
        self.assertEqual(body["keyword_terms"], ["台積電", "2330"])
        self.assertEqual(body["top_k"], cf.Budgets().max_items_per_group)
        self.assertIs(body["require_citations"], True)
        self.assertEqual(body["caller_decision_type"], subject().decision_type)
        self.assertIsNone(body["source_event_id"])
        self.assertNotIn("search_query", out["groups"]["evidence"])
        self.assertEqual(
            out["digest"],
            # Re-pinned: the evidence group now records its typed ``question`` object (new field), so the body of
            # the same inputs hashes differently. Facts, history and lessons groups are asserted unchanged in
            # test_case_file_question.py.
            "d59fd61ce697e0b27bd4ba74fa0d44838700c09c571a6e18fd24cee3cdc49df5",
        )

    def test_case_file_production_module_does_not_import_source_ingestion(self):
        import ast

        tree = ast.parse(Path(cf.__file__).read_text(encoding="utf-8"))
        ingestion_imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "source_ingestion" in alias.name:
                        ingestion_imports.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if "source_ingestion" in mod or any("source_ingestion" in a.name for a in node.names):
                    ingestion_imports.append(mod or ",".join(a.name for a in node.names))
        self.assertEqual(ingestion_imports, [])


class CaseFileSearchCitationResolutionTests(unittest.TestCase):
    """CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203: common CaseFile exact Search citation client."""

    def test_search_owner_from_env_uses_existing_chair_and_persona_credentials(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            chair_file = Path(td) / "chair_search_token"
            persona_file = Path(td) / "persona_search_token"
            chair_file.write_text("chair-jwt-token\n", encoding="utf-8")
            persona_file.write_text("persona-jwt-token\n", encoding="utf-8")
            os.chmod(chair_file, 0o600)
            os.chmod(persona_file, 0o600)
            env = {
                "PANTHEON_SEARCH_API_URL": "http://search-svc:8098/",
                "PANTHEON_SEARCH_SERVICE_TOKEN_FILE": str(chair_file),
                "PERSONA_SEARCH_SERVICE_TOKEN_FILE": str(persona_file),
            }
            chair_ep = cf.search_owner_from_env(env, persona_reader=False)
            persona_ep = cf.search_owner_from_env(env, persona_reader=True)
            self.assertEqual(chair_ep, cf.OwnerEndpoint("http://search-svc:8098", "chair-jwt-token"))
            self.assertEqual(persona_ep, cf.OwnerEndpoint("http://search-svc:8098", "persona-jwt-token"))
            # Persona falls back to shared PANTHEON_SEARCH_SERVICE_TOKEN when PERSONA_SEARCH_SERVICE_TOKEN is absent.
            shared_only = {
                "PANTHEON_SEARCH_API_URL": "http://search-svc:8098",
                "PANTHEON_SEARCH_SERVICE_TOKEN": "shared-search-token",
            }
            self.assertEqual(
                cf.search_owner_from_env(shared_only, persona_reader=True),
                cf.OwnerEndpoint("http://search-svc:8098", "shared-search-token"),
            )
            # Unreadable configured token file fails closed rather than falling back.
            broken = {**shared_only, "PERSONA_SEARCH_SERVICE_TOKEN_FILE": str(Path(td) / "missing")}
            self.assertEqual(
                cf.search_owner_from_env(broken, persona_reader=True),
                cf.OwnerEndpoint("http://search-svc:8098", ""),
            )

    def test_resolve_search_citation_against_installed_search_app_and_fault_bounds(self):
        import io
        import os
        import tempfile
        import time
        from urllib.error import HTTPError
        from fastapi.testclient import TestClient
        from services.knowledge.evidence import EvidenceBundle, EvidenceItem, InMemoryEvidenceRepository, KnowledgeObject
        from services.runtime_auth_inbound import encode_jwt_hs256
        from services.search.main import create_app
        from services.search.retriever import MockVectorEmbeddingBackend
        from services.source_ingestion.connectors import SourceRecord

        secret = "case-file-citation-test-secret-0123456789"
        repo = InMemoryEvidenceRepository()
        src = SourceRecord(
            source_id="src-news-1", connector_id="collector-news-rss", source_type="news",
            title="Real market news", content_ref="https://news.example/secret-url",
            status="normalized", metadata={"tenant_id": "tenant-a", "license_scope": "internal", "access_scope": ["research"]},
        )
        item = EvidenceItem(
            evidence_item_id="evi-news-1", source_id=src.source_id, item_type="text_chunk",
            content_ref="https://news.example/secret-url", citation_label="news#1",
            body="Private raw body text that must not appear in citation receipt.",
            access_scope=["research"], metadata={"tenant_id": "tenant-a"},
        )
        bundle = EvidenceBundle(
            evidence_bundle_id="evbundle-news-1", source_ids=[src.source_id], evidence_item_ids=[item.evidence_item_id],
            summary="s", citation_refs=[item.citation_label], confidence=0.9, license_scope="internal",
            access_scope=["research"], created_by="source-ingest", metadata={"tenant_id": "tenant-a"},
        )
        ko = KnowledgeObject(
            knowledge_object_id="ko-news-1", source_id=src.source_id, evidence_item_id=item.evidence_item_id,
            evidence_bundle_id=bundle.evidence_bundle_id, title=src.title, text=item.body, source_type="news",
            license_scope="internal", access_scope=["research"], metadata={"tenant_id": "tenant-a"},
        )
        repo.add_source_record(src)
        repo.add_evidence_item(item)
        repo.add_bundle(bundle)
        repo.add_knowledge_object(ko)

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {
                "PANTHEON_SEARCH_AUTH_MODE": "strict",
                "PANTHEON_SEARCH_JWT_SECRET": secret,
                "PANTHEON_SEARCH_BACKEND": "jsonl",
            }):
                app = create_app(
                    index_store_path=Path(td) / "idx.jsonl",
                    evidence_store_path=Path(td) / "ev.jsonl",
                    materialize_store_path=Path(td) / "mat.jsonl",
                    pipeline_store_path=Path(td) / "pipe.jsonl",
                    vector_embedding_backend=MockVectorEmbeddingBackend(),
                    evidence_repository=repo,
                )
                client = TestClient(app)
                token = encode_jwt_hs256({
                    "sub": "persona_cycle_controller", "service": "persona_cycle_controller",
                    "tenant_id": "tenant-a", "allowed_tenants": ["tenant-a"],
                    "roles": ["researcher", "persona_session"],
                    "access_scopes": ["operator", "research", "public"],
                    "exp": int(time.time()) + 600,
                }, secret=secret)
                ep = cf.OwnerEndpoint("http://search.invalid", token)
                captured = []

                def fake_urlopen(req, timeout=None):
                    captured.append((req.method, req.full_url, json.loads(req.data.decode("utf-8")), timeout))
                    resp = client.post(
                        "/api/search/v2/citations/resolve",
                        content=req.data,
                        headers=dict(req.header_items()),
                    )
                    if resp.status_code >= 400:
                        raise HTTPError(req.full_url, resp.status_code, "secret-upstream-detail", None, io.BytesIO(resp.content))
                    return io.BytesIO(resp.content)

                with mock.patch.object(cf.urllib.request, "urlopen", fake_urlopen):
                    receipt = cf.resolve_search_citation(
                        ep, knowledge_object_id="ko-news-1", evidence_bundle_id="evbundle-news-1",
                        tenant_id="tenant-a", persona_id="persona-1",
                    )
                    self.assertEqual(receipt, {
                        "eligible": True, "knowledge_object_id": "ko-news-1",
                        "evidence_bundle_id": "evbundle-news-1", "source_type": "news",
                    })
                    sent_body = captured[0][2]
                    self.assertEqual(sent_body["purpose"], "decision_case_file")
                    self.assertEqual(sent_body["source_types"], list(cf.CASE_FILE_SEARCH_SOURCE_TYPES))
                    self.assertTrue(sent_body["shared_visibility_only"])
                    self.assertEqual(sent_body["actor_ref"], "persona_cycle_controller")
                    self.assertEqual(sent_body["role_refs"], ["researcher", "persona_session"])
                    self.assertEqual(sent_body["access_context"]["tenant_id"], "tenant-a")

                    mismatch = cf.resolve_search_citation(
                        ep, knowledge_object_id="ko-news-1", evidence_bundle_id="evbundle-old",
                        tenant_id="tenant-a", persona_id="persona-1",
                    )
                    self.assertEqual(mismatch["eligible"], False)
                    self.assertEqual(mismatch["reason"], "search_source_bundle_mismatch")

                    with self.assertRaisesRegex(ValueError, "search_source_owner_http_403"):
                        cf.resolve_search_citation(
                            ep, knowledge_object_id="ko-news-1", evidence_bundle_id="evbundle-news-1",
                            tenant_id="tenant-b", persona_id="persona-1",
                        )

                # Unconfigured, timeout, oversized reply, and non-JSON errors stay fixed and leak-free.
                with self.assertRaisesRegex(ValueError, "search_source_owner_unconfigured"):
                    cf.resolve_search_citation(None, knowledge_object_id="k", evidence_bundle_id="b", tenant_id="t")
                with mock.patch.object(cf.urllib.request, "urlopen", side_effect=TimeoutError("secret-timeout")):
                    with self.assertRaisesRegex(ValueError, "^search_source_read_budget_exceeded$"):
                        cf.resolve_search_citation(ep, knowledge_object_id="k", evidence_bundle_id="b", tenant_id="tenant-a")
                with mock.patch.object(cf.urllib.request, "urlopen", side_effect=HTTPError(
                    "http://search.invalid", 504, "Gateway Timeout", None, io.BytesIO(b"private")
                )):
                    with self.assertRaisesRegex(ValueError, "^search_source_read_budget_exceeded$"):
                        cf.resolve_search_citation(ep, knowledge_object_id="k", evidence_bundle_id="b", tenant_id="tenant-a")
                with mock.patch.object(cf.urllib.request, "urlopen", return_value=io.BytesIO(b"x" * (cf.CITATION_RESOLVE_MAX_REPLY_BYTES + 1))):
                    with self.assertRaisesRegex(ValueError, "^search_source_response_budget_exceeded$"):
                        cf.resolve_search_citation(ep, knowledge_object_id="k", evidence_bundle_id="b", tenant_id="tenant-a")
                with mock.patch.object(cf.urllib.request, "urlopen", side_effect=OSError("secret-url-and-token")):
                    with self.assertRaisesRegex(ValueError, "^search_source_owner_unavailable$"):
                        cf.resolve_search_citation(ep, knowledge_object_id="k", evidence_bundle_id="b", tenant_id="tenant-a")

    def test_case_file_ranked_and_exact_align_for_verified_collector_grants_and_preserve_legacy(self):
        import io
        import os
        import tempfile
        import time
        from datetime import datetime, timedelta, timezone
        from urllib.error import HTTPError
        from fastapi.testclient import TestClient
        from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem, InMemoryEvidenceRepository
        from services.runtime_auth_inbound import encode_jwt_hs256
        from services.search.main import create_app
        from services.search.retriever import MockVectorEmbeddingBackend
        from services.source_ingestion.connectors import SourceRecord
        from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter

        secret = "case-file-collector-scope-secret-0123456789"
        repo = InMemoryEvidenceRepository()
        builder = EvidenceBundleBuilder(repo)
        connector = CollectorBundleAdapter(
            connector_id="isolated-collector",
            source_id="isolated-paper",
            source_type="paper",
            attribution_required=True,
        ).connector()
        now = datetime.now(timezone.utc)
        tenant = "tenant-collector"
        meta = {
            **connector.metadata,
            "license_scope": connector.license_policy.license_scope,
            "tenant_id": tenant,
            "license_policy": connector.license_policy.to_dict(),
            "attribution": "Isolated local paper fixture",
        }
        src = SourceRecord(
            source_id="src-2330",
            connector_id=connector.connector_id,
            source_type="paper",
            title="2330 momentum strategy baseline",
            content_ref="note://isolated/2330",
            metadata=meta,
            trace_id="trace-2330",
        )
        item = EvidenceItem(
            evidence_item_id="ei-2330",
            source_id=src.source_id,
            item_type="text_chunk",
            content_ref=src.content_ref,
            citation_label="2330 momentum baseline",
            body="2330 Taiwan daily momentum evaluation research note.",
            event_time=now - timedelta(days=2),
            available_time=now - timedelta(days=1),
            access_scope=["research"],
            metadata={"tenant_id": tenant},
        )
        bundle = builder.build_bundle(
            source_records=[src], evidence_items=[item], summary="2330 paper",
            created_by="isolated-owner", evidence_bundle_id="b-2330", metadata=meta,
        )
        builder.build_knowledge_object(
            knowledge_object_id="paper-2330", source_record=src, evidence_item=item,
            evidence_bundle=bundle, title=src.title, text=item.body, metadata=meta,
        )

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {
                "PANTHEON_SEARCH_AUTH_MODE": "strict",
                "PANTHEON_SEARCH_JWT_SECRET": secret,
                "PANTHEON_SEARCH_BACKEND": "jsonl",
            }):
                app = create_app(
                    index_store_path=Path(td) / "idx.jsonl",
                    evidence_store_path=Path(td) / "ev.jsonl",
                    materialize_store_path=Path(td) / "mat.jsonl",
                    pipeline_store_path=Path(td) / "pipe.jsonl",
                    vector_embedding_backend=MockVectorEmbeddingBackend(),
                    evidence_repository=repo,
                )
                client = TestClient(app)

                def _bridge_http(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=15.0):
                    if path == "/api/search/v2/query":
                        headers = {"X-Tenant-Id": tenant_id}
                        if endpoint and endpoint.token:
                            headers["Authorization"] = f"Bearer {endpoint.token}"
                        # The in-memory jsonl backend has no any-term keyword leg (Postgres only); this test is about
                        # access alignment, so the keyword terms are not sent to it.
                        resp = client.post(path, json={k: v for k, v in body.items() if k != "keyword_terms"},
                                           headers=headers)
                        if resp.status_code >= 400:
                            raise cf.OwnerUnavailable(f"http_{resp.status_code}")
                        return resp.json()
                    return {} if path != "/api/memory/retrieve" else {"hits": []}

                def _bridge_urlopen(req, timeout=None):
                    resp = client.post(
                        "/api/search/v2/citations/resolve",
                        content=req.data,
                        headers=dict(req.header_items()),
                    )
                    if resp.status_code >= 400:
                        raise HTTPError(req.full_url, resp.status_code, "err", None, io.BytesIO(resp.content))
                    return io.BytesIO(resp.content)

                # 1. Legacy token without collector_public_web / paper-research returns empty & exact rejects.
                legacy_jwt = encode_jwt_hs256({
                    "sub": "legacy-reader", "roles": ["researcher"], "tenant_id": tenant,
                    "allowed_personas": ["p-2330"], "allowed_workspaces": [tenant],
                    "exp": int(time.time()) + 600,
                }, secret=secret)
                legacy_ep = cf.OwnerEndpoint("http://search.invalid", legacy_jwt)
                sub = cf.Subject("consult", "p-2330", tenant, "momentum", ("2330",), question="2330 momentum")
                caller = cf.Caller("legacy-reader", ("researcher",), "sess-legacy")
                with mock.patch.object(cf, "http_json", _bridge_http):
                    legacy_cf = cf.compose_case_file(sub, caller, cf.Owners(search=legacy_ep), record_search_request=True)
                self.assertEqual(legacy_cf["groups"]["evidence"]["status"], "empty")
                self.assertEqual(legacy_cf["groups"]["evidence"]["items"], [])
                with mock.patch.object(cf.urllib.request, "urlopen", _bridge_urlopen):
                    legacy_exact = cf.resolve_search_citation(
                        legacy_ep, knowledge_object_id="paper-2330", evidence_bundle_id="b-2330",
                        tenant_id=tenant, persona_id="p-2330",
                    )
                self.assertEqual(legacy_exact["eligible"], False)
                self.assertEqual(legacy_exact["reason"], "search_source_not_accessible")

                # 2. Explicitly granted principal gets paper-2330 in BOTH ranked compose_case_file and exact citation resolve.
                granted_jwt = encode_jwt_hs256({
                    "sub": "granted-reader", "roles": ["researcher"], "tenant_id": tenant,
                    "allowed_personas": ["p-2330"], "allowed_workspaces": [tenant],
                    "access_scopes": ["operator", "research", "public"],
                    "license_scopes": ["internal", "open", "collector_public_web"],
                    "entitlements": ["paper-research"],
                    "exp": int(time.time()) + 600,
                }, secret=secret)
                granted_ep = cf.OwnerEndpoint("http://search.invalid", granted_jwt)
                with mock.patch.object(cf, "http_json", _bridge_http):
                    granted_cf = cf.compose_case_file(
                        sub, cf.Caller("granted-reader", ("researcher",), "sess-granted"),
                        cf.Owners(search=granted_ep), record_search_request=True,
                    )
                self.assertEqual(granted_cf["groups"]["evidence"]["status"], "ok")
                self.assertEqual([i["source_id"] for i in granted_cf["groups"]["evidence"]["items"]], ["paper-2330"])
                with mock.patch.object(cf.urllib.request, "urlopen", _bridge_urlopen):
                    granted_exact = cf.resolve_search_citation(
                        granted_ep, knowledge_object_id="paper-2330", evidence_bundle_id="b-2330",
                        tenant_id=tenant, persona_id="p-2330",
                    )
                self.assertEqual(granted_exact, {
                    "eligible": True,
                    "knowledge_object_id": "paper-2330",
                    "evidence_bundle_id": "b-2330",
                    "source_type": "paper",
                })

                # 3. License without entitlement still fails closed on both ranked and exact.
                lic_only_jwt = encode_jwt_hs256({
                    "sub": "lic-only-reader", "roles": ["researcher"], "tenant_id": tenant,
                    "allowed_personas": ["p-2330"], "allowed_workspaces": [tenant],
                    "access_scopes": ["operator", "research", "public"],
                    "license_scopes": ["internal", "open", "collector_public_web"],
                    "entitlements": [],
                    "exp": int(time.time()) + 600,
                }, secret=secret)
                lic_only_ep = cf.OwnerEndpoint("http://search.invalid", lic_only_jwt)
                with mock.patch.object(cf, "http_json", _bridge_http):
                    lic_only_cf = cf.compose_case_file(
                        sub, cf.Caller("lic-only-reader", ("researcher",), "sess-lic-only"),
                        cf.Owners(search=lic_only_ep), record_search_request=True,
                    )
                self.assertEqual(lic_only_cf["groups"]["evidence"]["status"], "empty")
                with mock.patch.object(cf.urllib.request, "urlopen", _bridge_urlopen):
                    lic_only_exact = cf.resolve_search_citation(
                        lic_only_ep, knowledge_object_id="paper-2330", evidence_bundle_id="b-2330",
                        tenant_id=tenant, persona_id="p-2330",
                    )
                self.assertEqual(lic_only_exact["eligible"], False)
                self.assertEqual(lic_only_exact["reason"], "search_source_not_accessible")

    def test_incomplete_search_refill_maps_to_unavailable_or_partial_and_preserves_true_empty(self):
        """Bounded unfinished Search refill never renders as a complete empty evidence group."""
        sub = cf.Subject("consult", "p-2330", "tenant-a", "momentum", ("2330",), question="2330 momentum")
        caller = cf.Caller("reader-1", ("researcher",), "sess-incomplete")
        ep = cf.OwnerEndpoint("http://search.invalid", "tok")

        def _search_only(payload: dict):
            def _call(endpoint, path, **kwargs):
                if endpoint is None:
                    raise cf.OwnerUnavailable("owner_unconfigured")
                return payload
            return _call

        # 1. Incomplete with 0 results -> status=unavailable, truncated=True, schema-valid
        with mock.patch.object(
            cf,
            "http_json",
            side_effect=_search_only({
                "retrieval_mode": "hybrid",
                "results": [],
                "results_incomplete": True,
                "incomplete_reason": "refill_time_budget_exceeded",
            }),
        ):
            view = cf.compose_case_file(sub, caller, cf.Owners(search=ep), record_search_request=False)
        jsonschema.validate(view, SCHEMA)
        ev = view["groups"]["evidence"]
        self.assertEqual(ev["status"], "unavailable")
        self.assertTrue(ev["truncated"])
        self.assertEqual(
            ev["unavailable"],
            [{"owner": "search_gateway", "reason": "search_incomplete:refill_time_budget_exceeded"}],
        )
        self.assertIn("search_incomplete:refill_time_budget_exceeded", ev["reason"])

        # 2. Incomplete with admissible partial result -> status=partial, truncated=True, item preserved
        with mock.patch.object(
            cf,
            "http_json",
            side_effect=_search_only({
                "retrieval_mode": "hybrid",
                "results": [
                    {
                        "result_id": "paper-2330",
                        "evidence_bundle_id": "b-2330",
                        "relevance_score": 0.9,
                        "answer_context": "2330 momentum note",
                        "citations": ["cite:paper-2330"],
                        "matched_items": [{"object_id": "paper-2330", "excerpt": "2330 momentum note"}],
                    }
                ],
                "results_incomplete": True,
                "incomplete_reason": "refill_round_limit_reached",
            }),
        ):
            partial_view = cf.compose_case_file(sub, caller, cf.Owners(search=ep), record_search_request=False)
        jsonschema.validate(partial_view, SCHEMA)
        pev = partial_view["groups"]["evidence"]
        self.assertEqual(pev["status"], "partial")
        self.assertTrue(pev["truncated"])
        self.assertEqual([i["source_id"] for i in pev["items"]], ["paper-2330"])
        self.assertEqual(
            pev["unavailable"],
            [{"owner": "search_gateway", "reason": "search_incomplete:refill_round_limit_reached"}],
        )

        # 3. Unknown upstream reason collapses to closed fallback code (no raw leak)
        with mock.patch.object(
            cf,
            "http_json",
            side_effect=_search_only({
                "retrieval_mode": "hybrid",
                "results": [],
                "results_incomplete": True,
                "incomplete_reason": "SECRET_RAW_LEAK_42",
            }),
        ):
            sanitized = cf.compose_case_file(sub, caller, cf.Owners(search=ep), record_search_request=False)
        jsonschema.validate(sanitized, SCHEMA)
        self.assertEqual(
            sanitized["groups"]["evidence"]["unavailable"],
            [{"owner": "search_gateway", "reason": "search_incomplete:search_refill_incomplete"}],
        )

        # 4. True exhausted empty -> status=empty, truncated=False, unavailable=[]
        with mock.patch.object(
            cf,
            "http_json",
            side_effect=_search_only({
                "retrieval_mode": "hybrid",
                "results": [],
                "results_incomplete": False,
                "incomplete_reason": None,
            }),
        ):
            empty_view = cf.compose_case_file(sub, caller, cf.Owners(search=ep), record_search_request=False)
        jsonschema.validate(empty_view, SCHEMA)
        eev = empty_view["groups"]["evidence"]
        self.assertEqual(eev["status"], "empty")
        self.assertFalse(eev["truncated"])
        self.assertEqual(eev["unavailable"], [])


def _issued_search_token(tmp_path, consumer):
    """The persona Search principal as each case-file reader receives it from the dev issuer's rotating file."""
    from scripts.issue_dev_paper_principals import refresh_files
    env = {
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
        "PANTHEON_DEV_BFF_JWT_SECRET": "case-file-grant-secret-0123456789abcdef",
        "PANTHEON_DEV_BFF_JWT_ISSUER": "dev-issuer", "PANTHEON_DEV_BFF_JWT_AUDIENCE": "dev-aud",
    }
    refresh_files(tmp_path, env)
    return tmp_path / consumer / "PERSONA_SEARCH_SERVICE_TOKEN"


def test_both_case_file_readers_present_the_granted_search_claims(tmp_path):
    from services.knowledge import case_file as cf
    persona_file = _issued_search_token(tmp_path, "persona")
    meeting_file = tmp_path / "consultation-svc" / "PERSONA_SEARCH_SERVICE_TOKEN"
    base = {"PANTHEON_SEARCH_API_URL": "http://search-svc:8098"}
    persona_env = {**base, "PERSONA_SEARCH_SERVICE_TOKEN_FILE": str(persona_file),
                   "PANTHEON_SEARCH_SERVICE_TOKEN_FILE": str(persona_file)}
    # consultation-svc: stale deploy-written env value is overridden by the rotating file.
    meeting_env = {**base, "PANTHEON_SEARCH_SERVICE_TOKEN": "stale.env.value",
                   "PANTHEON_SEARCH_SERVICE_TOKEN_FILE": str(meeting_file)}
    granted = (["operator", "research", "public"], ["internal", "open", "collector_public_web"],
               ["news-research", "social-research", "macro-research", "paper-research", "collector-research"])
    assert cf._search_caller_grants(cf.search_owner_from_env(persona_env, persona_reader=True)) == granted
    assert cf._search_caller_grants(cf.Owners.from_env(meeting_env).search) == granted
    # Without a token (or without the claims) the reader stays on the legacy internal/open ceiling.
    assert cf._search_caller_grants(cf.OwnerEndpoint("http://search-svc:8098", "")) == (
        ["operator", "research", "public"], ["internal", "open"], [])


def _load_case_file_relevance_probe():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    probe_path = Path(__file__).resolve().parents[2] / "acceptance" / "probes" / "case-file-research-evidence"
    loader = SourceFileLoader("case_file_research_evidence_probe_test", str(probe_path))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class CaseFileEvidenceRelevanceRegressionTests(unittest.TestCase):
    """FIX-CASE-RELEVANCE-20261220: offline composer dedupe, ranking, excerpt windowing, and negative guards."""

    def _compose_with_search(
        self, sub, search_payload, *, budgets=cf.Budgets(), search_error=None, instruments=None
    ):
        sent = []
        base = fake()

        def call(endpoint, path, **kw):
            if path == "/api/search/v2/query":
                sent.append(dict(kw.get("body") or {}))
                if search_error is not None:
                    raise search_error
                return search_payload
            if instruments is not None and path.endswith("/instruments"):
                return {"persona_id": sub.persona_id, "instruments": list(instruments)}
            return base(endpoint, path, **kw)

        with mock.patch.object(cf, "http_json", call):
            out = cf.compose_case_file(sub, OP, OWNERS, budgets=budgets)
        jsonschema.validate(out, SCHEMA)
        return out, sent

    @staticmethod
    def _three_page_topic_results(topic: str, prefix: str = "topic") -> list[dict]:
        return [
            {
                "result_id": f"{prefix}-{i}",
                "relevance_score": 0.9 - i * 0.1,
                "citations": [f"doc:{prefix}-{i}"],
                "answer_context": ctx,
                "matched_items": [
                    {
                        "knowledge_object_id": f"{prefix}-{i}",
                        "content_ref": f"https://news.example/{prefix}-{i}",
                        "citation_label": f"doc:{prefix}-{i}",
                    }
                ],
            }
            for i, ctx in enumerate((f"{topic} 財報摘要", f"{topic} 法說會", "市場動態"), start=1)
        ]

    def test_search_http_detail_is_not_saved_and_timeout_still_fails(self):
        probe = _load_case_file_relevance_probe()
        for detail in ("private timeout", "private Timed Out"):
            case, _ = self._compose_with_search(subject(), None, search_error=cf.OwnerUnavailable("http_504:" + detail))
            self.assertEqual(case["groups"]["evidence"]["reason"], "search_gateway:http_504:timeout")
            self.assertEqual(probe._judge(case)["why"], "search_timeout")

    def test_empty_search_reason_requires_complete_counts_and_precedes_budget_trimming(self):
        probe = _load_case_file_relevance_probe()
        for response in (
            {"results": [], "rejected_items_count": 0},
            {"results": [], "results_incomplete": False},
            {"results": [], "results_incomplete": False, "rejected_items_count": False},
            {"results": [], "results_incomplete": False, "rejected_items_count": -1},
        ):
            case, _ = self._compose_with_search(subject(), response)
            self.assertNotIn("reason", case["groups"]["evidence"])

        hits = {"results": self._three_page_topic_results("2330"), "results_incomplete": False,
                "rejected_items_count": 0}
        full, _ = self._compose_with_search(subject(), hits)
        self.assertEqual(probe._judge(full)["verdict"], "relevant")
        trimmed, _ = self._compose_with_search(subject(), hits, budgets=cf.Budgets(max_total_chars=1))
        evidence = trimmed["groups"]["evidence"]
        self.assertEqual(evidence["items"], [])
        self.assertTrue(evidence["truncated"])
        self.assertNotIn("reason", evidence)
        self.assertEqual(probe._failure_reason(evidence, probe._judge(trimmed)), "unknown")

    def test_duplicates_ranked_ahead_of_distinct_relevant_pages_keep_probe_relevant(self):
        probe = _load_case_file_relevance_probe()
        results = [
            {
                "result_id": f"dup-{i}",
                "relevance_score": 0.99 - i * 0.01,
                "citations": ["doc:dup"],
                "matched_items": [
                    {
                        "object_id": f"dup-ko-{i}",
                        "source_dedupe_key": (
                            "https://news.example/story-1/"
                            + (f"?utm_source=feed&idx={i}" if i % 2 else "?utm_source=rss")
                            if i < 4
                            else f"https://syndicated.example/copy-{i}"
                        ),
                        "excerpt": (
                            "台積電 2330 先進製程需求強勁"
                            if i >= 4
                            else "台積電 2330 熱門轉載報導"
                        ),
                    }
                ],
            }
            for i in range(7)
        ]
        # Distinct relevant pages appear behind the 7 duplicate/tracking-param/syndicated items.
        results += [
            {
                "result_id": "distinct-a",
                "relevance_score": 0.50,
                "citations": ["doc:a"],
                "matched_items": [
                    {
                        "knowledge_object_id": "ko-a",
                        "source_dedupe_key": "https://news.example/distinct-a",
                        "excerpt": "台積電 Q4 財報毛利率展望優於預期",
                    }
                ],
            },
            {
                "result_id": "distinct-b",
                "relevance_score": 0.45,
                "citations": ["doc:b"],
                "matched_items": [
                    {
                        "evidence_item_id": "ko-b",
                        "source_dedupe_key": "https://news.example/distinct-b",
                        "excerpt": "2330 擴充先進封裝產能時程",
                    }
                ],
            },
            {
                "result_id": "distinct-c",
                "relevance_score": 0.40,
                "citations": ["doc:c"],
                "matched_items": [
                    {
                        "object_id": "ko-c",
                        "source_dedupe_key": "https://news.example/distinct-c",
                        "excerpt": "Taiwan semiconductor supply chain update",
                    }
                ],
            },
        ]
        out, sent = self._compose_with_search(
            subject(underlyings=("2330",), question="台積電法說與資本支出"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(sent[0]["top_k"], cf.Budgets().max_items_per_group)
        ev_items = out["groups"]["evidence"]["items"]
        self.assertGreaterEqual(len(ev_items), 3)
        self.assertEqual(len({i["page_ref"] for i in ev_items}), len(ev_items))
        verdict = probe._judge(out)
        self.assertEqual(verdict["verdict"], "relevant")
        self.assertGreaterEqual(verdict["distinct_pages"], 3)
        self.assertGreaterEqual(verdict["term_matches"], 2)

    def test_same_page_prefers_term_matching_copy_and_preserves_distinct_fragments(self):
        probe = _load_case_file_relevance_probe()
        results = [
            {
                "result_id": "same-nonmatch",
                "relevance_score": 0.99,
                "citations": ["doc:same-1"],
                "matched_items": [
                    {
                        "object_id": "same-1",
                        "source_dedupe_key": "https://news.example/same-page",
                        "excerpt": "Market summary without company mention",
                    }
                ],
            },
            {
                "result_id": "same-match",
                "relevance_score": 0.50,
                "citations": ["doc:same-2"],
                "matched_items": [
                    {
                        "object_id": "same-2",
                        "source_dedupe_key": "https://news.example/same-page?utm_campaign=x",
                        "excerpt": "台積電法說釋出最新資本支出指引",
                    }
                ],
            },
            {
                "result_id": "frag-1",
                "relevance_score": 0.45,
                "matched_items": [
                    {
                        "object_id": "f1",
                        "citation_label": "forum:1",
                        "source_dedupe_key": "https://www.cmoney.tw/forum/stock/2330#article-1",
                        "excerpt": "討論串一：台積電良率進展",
                    }
                ],
            },
            {
                "result_id": "frag-2",
                "relevance_score": 0.44,
                "matched_items": [
                    {
                        "object_id": "f2",
                        "citation_label": "forum:2",
                        "source_dedupe_key": "https://www.cmoney.tw/forum/stock/2330#article-2",
                        "excerpt": "討論串二：2330 外資買超追蹤",
                    }
                ],
            },
            {
                "result_id": "frag-3",
                "relevance_score": 0.43,
                "matched_items": [
                    {
                        "object_id": "f3",
                        "citation_label": "forum:3",
                        "source_dedupe_key": "https://www.cmoney.tw/forum/stock/2330#article-3",
                        "excerpt": "討論串三：供應鏈產能變化",
                    }
                ],
            },
        ]
        out, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": results},
        )
        items = out["groups"]["evidence"]["items"]
        self.assertEqual(len(items), 4)
        same_page_item = next(i for i in items if i["page_ref"].startswith("https://news.example/same-page"))
        self.assertEqual(same_page_item["source_id"], "same-2")
        self.assertIn("台積電", same_page_item["excerpt"])
        frag_refs = {i["page_ref"] for i in items if "cmoney.tw/forum/stock/2330#article-" in i["page_ref"]}
        self.assertEqual(
            frag_refs,
            {
                "https://www.cmoney.tw/forum/stock/2330#article-1",
                "https://www.cmoney.tw/forum/stock/2330#article-2",
                "https://www.cmoney.tw/forum/stock/2330#article-3",
            },
        )
        self.assertEqual(items[1]["citations"], ["forum:1"])
        self.assertEqual(probe._judge(out)["verdict"], "relevant")

    def test_long_answer_context_windows_real_match_and_handles_whitespace_matched_item(self):
        prefix = "Background commentary on global macro trends. " * 12  # > 500 chars
        long_hit = prefix + "台積電 (2330) raised full-year capex outlook for leading-edge nodes." + (" end" * 30)
        long_miss = "Unrelated botany observation about alpine moss growth. " * 15
        results = [
            {
                "result_id": "ko-long-hit",
                "relevance_score": 0.8,
                "answer_context": long_hit,
                "citations": ["doc:long-hit"],
                "matched_items": [{"knowledge_object_id": "ko-long-hit", "excerpt": "   ", "text": ""}],
            },
            {
                "result_id": "ko-long-miss",
                "relevance_score": 0.7,
                "answer_context": long_miss,
                "citations": ["doc:long-miss"],
                "matched_items": [],
            },
        ]
        out, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": results},
        )
        by_id = {i["source_id"]: i for i in out["groups"]["evidence"]["items"]}
        self.assertIn("ko-long-hit", by_id)
        self.assertLessEqual(len(by_id["ko-long-hit"]["excerpt"]), 400)
        self.assertIn("台積電", by_id["ko-long-hit"]["excerpt"])
        self.assertIn("ko-long-miss", by_id)
        self.assertLessEqual(len(by_id["ko-long-miss"]["excerpt"]), 400)
        self.assertTrue(by_id["ko-long-miss"]["excerpt"].startswith("Unrelated botany"))
        self.assertNotIn("台積電", by_id["ko-long-miss"]["excerpt"])
        self.assertNotIn("2330", by_id["ko-long-miss"]["excerpt"])

    def test_negative_cases_stay_not_relevant_without_fabricating_terms(self):
        probe = _load_case_file_relevance_probe()
        # 1. Eight distinct unrelated pages -> term_matches == 0, not_relevant
        unrelated = [
            {
                "result_id": f"u-{i}",
                "relevance_score": 0.9 - i * 0.01,
                "citations": [f"doc:u-{i}"],
                "matched_items": [
                    {
                        "object_id": f"u-{i}",
                        "source_dedupe_key": f"https://paper.example/u-{i}",
                        "excerpt": f"Protein folding benchmark study number {i}",
                    }
                ],
            }
            for i in range(8)
        ]
        out, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": unrelated},
        )
        verdict = probe._judge(out)
        self.assertEqual(verdict["verdict"], "not_relevant")
        self.assertEqual(verdict["term_matches"], 0)
        self.assertEqual(verdict["distinct_pages"], 8)

        # 2. Eight copies of only two distinct matching pages -> deduplicated to 2 (< 3), not_relevant
        two_pages = [
            {
                "result_id": f"tp-{i}",
                "relevance_score": 0.9 - i * 0.01,
                "citations": [f"doc:tp-{i % 2}"],
                "matched_items": [
                    {
                        "object_id": f"tp-{i}",
                        "source_dedupe_key": f"https://news.example/page-{i % 2}",
                        "excerpt": f"台積電 2330 page {i % 2}",
                    }
                ],
            }
            for i in range(8)
        ]
        out_two, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": two_pages},
        )
        self.assertEqual(len(out_two["groups"]["evidence"]["items"]), 2)
        v_two = probe._judge(out_two)
        self.assertEqual(v_two["verdict"], "not_relevant")
        self.assertEqual(v_two["distinct_pages"], 2)

        # 3. Only two distinct matching excerpts -> preserves MIN_EXCERPTS=3, not_relevant
        out_short, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": two_pages[:2]},
        )
        self.assertEqual(probe._judge(out_short)["verdict"], "not_relevant")

        # 4. Empty Search results -> status empty, not no_question, not_relevant
        out_empty, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": []},
        )
        self.assertEqual(out_empty["groups"]["evidence"]["status"], "empty")
        self.assertNotEqual(out_empty["groups"]["evidence"].get("reason"), "no_question")
        self.assertEqual(probe._judge(out_empty)["verdict"], "not_relevant")

    def test_timeout_and_incomplete_are_never_misclassified_as_relevant_or_empty(self):
        probe = _load_case_file_relevance_probe()
        out_to, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            None,
            search_error=cf.OwnerUnavailable("owner_timeout:8s"),
        )
        self.assertEqual(out_to["groups"]["evidence"]["status"], "unavailable")
        self.assertFalse(out_to["groups"]["evidence"]["truncated"])
        self.assertEqual(probe._judge(out_to)["verdict"], "failed")
        self.assertEqual(probe._judge(out_to)["why"], "search_timeout")

        out_inc, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {
                "retrieval_mode": "hybrid",
                "results": [],
                "results_incomplete": True,
                "incomplete_reason": "refill_time_budget_exceeded",
            },
        )
        self.assertEqual(out_inc["groups"]["evidence"]["status"], "unavailable")
        self.assertTrue(out_inc["groups"]["evidence"]["truncated"])
        self.assertNotEqual(out_inc["groups"]["evidence"].get("reason"), "no_question")
        self.assertEqual(probe._judge(out_inc)["verdict"], "not_relevant")

        partial_three_results = [
            {
                "result_id": "p-1",
                "relevance_score": 0.9,
                "citations": ["doc:p-1"],
                "answer_context": "2330 Q4 wafer shipments rose sharply",
                "matched_items": [
                    {
                        "knowledge_object_id": "p-1",
                        "content_ref": "https://news.example/partial-1",
                        "citation_label": "doc:p-1",
                    }
                ],
            },
            {
                "result_id": "p-2",
                "relevance_score": 0.8,
                "citations": ["doc:p-2"],
                "answer_context": "2330 advanced node capex update",
                "matched_items": [
                    {
                        "knowledge_object_id": "p-2",
                        "content_ref": "https://news.example/partial-2",
                        "citation_label": "doc:p-2",
                    }
                ],
            },
            {
                "result_id": "p-3",
                "relevance_score": 0.7,
                "citations": ["doc:p-3"],
                "answer_context": "Global shipping freight rates eased",
                "matched_items": [
                    {
                        "knowledge_object_id": "p-3",
                        "content_ref": "https://news.example/partial-3",
                        "citation_label": "doc:p-3",
                    }
                ],
            },
        ]
        out_partial_rel, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {
                "retrieval_mode": "hybrid",
                "results": partial_three_results,
                "results_incomplete": True,
                "incomplete_reason": "refill_time_budget_exceeded",
            },
        )
        pev_rel = out_partial_rel["groups"]["evidence"]
        self.assertEqual(pev_rel["status"], "partial")
        self.assertTrue(pev_rel["truncated"])
        self.assertEqual(
            pev_rel["unavailable"],
            [{"owner": "search_gateway", "reason": "search_incomplete:refill_time_budget_exceeded"}],
        )
        self.assertEqual(len(pev_rel["items"]), 3)
        v_partial_rel = probe._judge(out_partial_rel)
        self.assertEqual(v_partial_rel["verdict"], "relevant")
        self.assertEqual(v_partial_rel["distinct_pages"], 3)
        self.assertEqual(v_partial_rel["term_matches"], 2)

        out_partial_short, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {
                "retrieval_mode": "hybrid",
                "results": partial_three_results[:2],
                "results_incomplete": True,
                "incomplete_reason": "refill_time_budget_exceeded",
            },
        )
        pev_short = out_partial_short["groups"]["evidence"]
        self.assertEqual(pev_short["status"], "partial")
        self.assertTrue(pev_short["truncated"])
        v_partial_short = probe._judge(out_partial_short)
        self.assertEqual(v_partial_short["verdict"], "not_relevant")
        self.assertEqual(v_partial_short["distinct_pages"], 2)

    def test_cross_duplicate_page_and_text_preserves_reachable_relevant_combination(self):
        probe = _load_case_file_relevance_probe()
        gateway_results = [
            {
                "result_id": "a-y",
                "relevance_score": 0.95,
                "citations": ["doc:a-y"],
                "answer_context": "General market wrap unrelated",
                "matched_items": [
                    {
                        "knowledge_object_id": "a-y",
                        "content_ref": "https://news.example/page-a",
                        "citation_label": "doc:a-y",
                    }
                ],
            },
            {
                "result_id": "a-x",
                "relevance_score": 0.85,
                "citations": ["doc:a-x"],
                "answer_context": "2330 quarterly revenue update",
                "matched_items": [
                    {
                        "knowledge_object_id": "a-x",
                        "content_ref": "https://news.example/page-a",
                        "citation_label": "doc:a-x",
                    }
                ],
            },
            {
                "result_id": "b-x",
                "relevance_score": 0.75,
                "citations": ["doc:b-x"],
                "answer_context": "2330 quarterly revenue update",
                "matched_items": [
                    {
                        "knowledge_object_id": "b-x",
                        "content_ref": "https://news.example/page-b",
                        "citation_label": "doc:b-x",
                    }
                ],
            },
            {
                "result_id": "c-z",
                "relevance_score": 0.65,
                "citations": ["doc:c-z"],
                "answer_context": "2330 foundry utilization outlook",
                "matched_items": [
                    {
                        "knowledge_object_id": "c-z",
                        "content_ref": "https://news.example/page-c",
                        "citation_label": "doc:c-z",
                    }
                ],
            },
        ]
        out, sent = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": gateway_results},
        )
        self.assertEqual(sent[0]["top_k"], cf.Budgets().max_items_per_group)
        items = out["groups"]["evidence"]["items"]
        self.assertEqual([i["source_id"] for i in items], ["b-x", "c-z", "a-y"])
        self.assertEqual(
            {i["page_ref"] for i in items},
            {
                "https://news.example/page-a",
                "https://news.example/page-b",
                "https://news.example/page-c",
            },
        )
        verdict = probe._judge(out)
        self.assertEqual(verdict["verdict"], "relevant")
        self.assertEqual(verdict["distinct_pages"], 3)
        self.assertEqual(verdict["term_matches"], 2)

        chain_results = [
            {
                "result_id": "ch-a-y",
                "relevance_score": 0.99,
                "citations": ["doc:ch-a-y"],
                "answer_context": "Unrelated commodity index note",
                "matched_items": [
                    {
                        "knowledge_object_id": "ch-a-y",
                        "content_ref": "https://news.example/chain-a",
                        "citation_label": "doc:ch-a-y",
                    }
                ],
            },
            {
                "result_id": "ch-a-x1",
                "relevance_score": 0.90,
                "citations": ["doc:ch-a-x1"],
                "answer_context": "2330 node ramp summary one",
                "matched_items": [
                    {
                        "knowledge_object_id": "ch-a-x1",
                        "content_ref": "https://news.example/chain-a",
                        "citation_label": "doc:ch-a-x1",
                    }
                ],
            },
            {
                "result_id": "ch-b-x1",
                "relevance_score": 0.80,
                "citations": ["doc:ch-b-x1"],
                "answer_context": "2330 node ramp summary one",
                "matched_items": [
                    {
                        "knowledge_object_id": "ch-b-x1",
                        "content_ref": "https://news.example/chain-b",
                        "citation_label": "doc:ch-b-x1",
                    }
                ],
            },
            {
                "result_id": "ch-b-x2",
                "relevance_score": 0.70,
                "citations": ["doc:ch-b-x2"],
                "answer_context": "2330 packaging demand summary two",
                "matched_items": [
                    {
                        "knowledge_object_id": "ch-b-x2",
                        "content_ref": "https://news.example/chain-b",
                        "citation_label": "doc:ch-b-x2",
                    }
                ],
            },
            {
                "result_id": "ch-c-x2",
                "relevance_score": 0.60,
                "citations": ["doc:ch-c-x2"],
                "answer_context": "2330 packaging demand summary two",
                "matched_items": [
                    {
                        "knowledge_object_id": "ch-c-x2",
                        "content_ref": "https://news.example/chain-c",
                        "citation_label": "doc:ch-c-x2",
                    }
                ],
            },
        ]
        out_chain, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": chain_results},
        )
        chain_items = out_chain["groups"]["evidence"]["items"]
        self.assertEqual(len(chain_items), 3)
        self.assertEqual(
            {i["page_ref"] for i in chain_items},
            {
                "https://news.example/chain-a",
                "https://news.example/chain-b",
                "https://news.example/chain-c",
            },
        )
        v_chain = probe._judge(out_chain)
        self.assertEqual(v_chain["verdict"], "relevant")
        self.assertEqual(v_chain["distinct_pages"], 3)
        self.assertEqual(v_chain["term_matches"], 2)

    def test_pre_clip_test_source_and_blank_candidates_never_inflate_distinct_pages(self):
        probe = _load_case_file_relevance_probe()
        valid_two = [
            {
                "result_id": "v-1",
                "relevance_score": 0.9,
                "citations": ["doc:v-1"],
                "answer_context": "2330 quarterly earnings report",
                "matched_items": [
                    {
                        "knowledge_object_id": "v-1",
                        "content_ref": "https://news.example/valid-1",
                        "citation_label": "doc:v-1",
                    }
                ],
            },
            {
                "result_id": "v-2",
                "relevance_score": 0.8,
                "citations": ["doc:v-2"],
                "answer_context": "2330 foundry margin guidance",
                "matched_items": [
                    {
                        "knowledge_object_id": "v-2",
                        "content_ref": "https://news.example/valid-2",
                        "citation_label": "doc:v-2",
                    }
                ],
            },
        ]
        for label, third in (
            (
                "leading_marker_clipped_by_window",
                {
                    "result_id": "t-lead",
                    "relevance_score": 0.7,
                    "citations": ["doc:t-lead"],
                    "answer_context": "fixture " + ("x" * 500) + " 2330",
                    "matched_items": [
                        {
                            "knowledge_object_id": "t-lead",
                            "content_ref": "https://news.example/page-c",
                            "citation_label": "doc:t-lead",
                        }
                    ],
                },
            ),
            (
                "trailing_marker_past_prefix_clip",
                {
                    "result_id": "t-trail",
                    "relevance_score": 0.7,
                    "citations": ["doc:t-trail"],
                    "answer_context": ("x" * 500) + " fixture 2330",
                    "matched_items": [
                        {
                            "knowledge_object_id": "t-trail",
                            "content_ref": "https://news.example/page-c",
                            "citation_label": "doc:t-trail",
                        }
                    ],
                },
            ),
            (
                "whitespace_answer_context",
                {
                    "result_id": "ko-blank",
                    "relevance_score": 0.7,
                    "citations": ["doc:blank"],
                    "answer_context": "   \n\t  ",
                    "matched_items": [
                        {
                            "knowledge_object_id": "ko-blank",
                            "content_ref": "https://news.example/page-c",
                            "citation_label": "doc:blank",
                        }
                    ],
                },
            ),
            (
                "empty_answer_context",
                {
                    "result_id": "ko-empty",
                    "relevance_score": 0.7,
                    "citations": ["doc:empty"],
                    "answer_context": "",
                    "matched_items": [
                        {
                            "knowledge_object_id": "ko-empty",
                            "content_ref": "https://news.example/page-c",
                            "citation_label": "doc:empty",
                        }
                    ],
                },
            ),
        ):
            with self.subTest(case=label):
                out, _ = self._compose_with_search(
                    subject(underlyings=("2330",)),
                    {"retrieval_mode": "hybrid", "results": [*valid_two, third]},
                )
                items = out["groups"]["evidence"]["items"]
                self.assertEqual([i["source_id"] for i in items], ["v-1", "v-2"])
                verdict = probe._judge(out)
                self.assertEqual(verdict["verdict"], "not_relevant")
                self.assertEqual(verdict["excerpts"], 2)
                self.assertEqual(verdict["distinct_pages"], 2)

    def test_tail_trimming_preserves_distinct_term_matching_pages_first(self):
        results = [
            {
                "result_id": f"nonmatch-{i}",
                "relevance_score": 0.99 - i * 0.01,
                "citations": [f"doc:nm-{i}"],
                "matched_items": [
                    {
                        "object_id": f"nm-{i}",
                        "source_dedupe_key": f"https://news.example/nm-{i}",
                        "excerpt": f"General market chatter {i} " + ("x" * 350),
                    }
                ],
            }
            for i in range(4)
        ] + [
            {
                "result_id": f"match-{i}",
                "relevance_score": 0.30 - i * 0.01,
                "citations": [f"doc:m-{i}"],
                "matched_items": [
                    {
                        "object_id": f"m-{i}",
                        "source_dedupe_key": f"https://news.example/m-{i}",
                        "excerpt": f"台積電 2330 news {i} " + ("y" * 350),
                    }
                ],
            }
            for i in range(3)
        ]
        # Force trimming on the evidence group tail while keeping the top 3 matching items.
        out, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": results},
            budgets=cf.Budgets(max_items_per_group=8, max_excerpt_chars=400, max_total_chars=2600),
        )
        ev = out["groups"]["evidence"]
        self.assertTrue(ev["truncated"])
        self.assertGreaterEqual(len(ev["items"]), 3)
        self.assertEqual([i["source_id"] for i in ev["items"][:3]], ["m-0", "m-1", "m-2"])

    def test_ambiguous_uni_verb_and_lowercase_collision_do_not_match_1216(self):
        probe = _load_case_file_relevance_probe()
        results = [
            {
                "result_id": "food-1",
                "relevance_score": 0.9,
                "citations": ["doc:food-1"],
                "answer_context": "1216 食品營收公告",
                "matched_items": [
                    {
                        "knowledge_object_id": "food-1",
                        "content_ref": "https://news.example/food-1",
                        "citation_label": "doc:food-1",
                    }
                ],
            },
            {
                "result_id": "food-2",
                "relevance_score": 0.8,
                "citations": ["doc:food-2"],
                "answer_context": "1216 飲料業務銷量成長",
                "matched_items": [
                    {
                        "knowledge_object_id": "food-2",
                        "content_ref": "https://news.example/food-2",
                        "citation_label": "doc:food-2",
                    }
                ],
            },
            {
                "result_id": "food-3",
                "relevance_score": 0.7,
                "citations": ["doc:food-3"],
                "answer_context": "新款飲品上市",
                "matched_items": [
                    {
                        "knowledge_object_id": "food-3",
                        "content_ref": "https://news.example/food-3",
                        "citation_label": "doc:food-3",
                    }
                ],
            },
        ]
        out_verb, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2330",), question="請統一整理台積電法說摘要"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_verb["groups"]["evidence"]["question"]["underlyings"], ["2330"])
        self.assertEqual(out_verb["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
        v_verb = probe._judge(out_verb)
        self.assertEqual(v_verb["verdict"], "not_relevant")
        self.assertEqual(v_verb["term_matches"], 0)

        out_lower, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2330",), question="統一7-eleven 策略"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_lower["groups"]["evidence"]["question"]["underlyings"], ["2330"])
        self.assertEqual(out_lower["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
        v_lower = probe._judge(out_lower)
        self.assertEqual(v_lower["verdict"], "not_relevant")
        self.assertEqual(v_lower["term_matches"], 0)

        out_explicit, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="統一企業法說摘要"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_explicit["groups"]["evidence"]["question"]["underlyings"], ["1216"])
        self.assertEqual(out_explicit["groups"]["evidence"]["question"]["keyword_terms"], ["統一", "1216"])
        v_explicit = probe._judge(out_explicit)
        self.assertEqual(v_explicit["verdict"], "relevant")
        self.assertEqual(v_explicit["distinct_pages"], 3)
        self.assertEqual(v_explicit["term_matches"], 2)

    def test_hex_hash_e2e_source_id_kept_while_explicit_test_refs_and_ids_excluded(self):
        from services.source_ingestion.pipeline import stable_ref

        probe = _load_case_file_relevance_probe()
        source_id = "social:stocktwits:1234567890:ac841f8ac4402e2e"
        evidence_item_id = stable_ref("evi", source_id)
        ko_id = stable_ref("ko", evidence_item_id)
        base_two = [
            {
                "result_id": "res-1",
                "relevance_score": 0.9,
                "citations": ["doc:res-1"],
                "answer_context": "2330 earnings",
                "matched_items": [
                    {
                        "knowledge_object_id": "res-1",
                        "source_id": "news:reuters:1",
                        "content_ref": "https://news.example/page-1",
                        "citation_label": "doc:res-1",
                    }
                ],
            },
            {
                "result_id": "res-2",
                "relevance_score": 0.8,
                "citations": ["doc:res-2"],
                "answer_context": "台積電資本支出",
                "matched_items": [
                    {
                        "knowledge_object_id": "res-2",
                        "source_id": "news:reuters:2",
                        "content_ref": "https://news.example/page-2",
                        "citation_label": "doc:res-2",
                    }
                ],
            },
        ]
        real_hash_third = {
            "result_id": ko_id,
            "relevance_score": 0.7,
            "citations": ["doc:res-3"],
            "answer_context": "foreign exchange report",
            "matched_items": [
                {
                    "knowledge_object_id": ko_id,
                    "evidence_item_id": evidence_item_id,
                    "source_id": source_id,
                    "content_ref": "https://news.example/page-3",
                    "citation_label": "doc:res-3",
                }
            ],
        }
        out_real, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": [*base_two, real_hash_third]},
        )
        real_items = out_real["groups"]["evidence"]["items"]
        self.assertEqual(len(real_items), 3)
        self.assertTrue(all(not probe._is_test(item) for item in real_items))
        v_real = probe._judge(out_real)
        self.assertEqual(v_real["verdict"], "relevant")
        self.assertEqual(v_real["distinct_pages"], 3)
        self.assertEqual(v_real["term_matches"], 2)

        for label, third in (
            (
                "fixture_protocol_content_ref",
                {
                    "result_id": "res-fixture",
                    "relevance_score": 0.7,
                    "citations": ["doc:res-fixture"],
                    "answer_context": "foreign exchange report",
                    "matched_items": [
                        {
                            "knowledge_object_id": "res-fixture",
                            "source_id": "news:ordinary:3",
                            "content_ref": "fixture://source/protocol",
                            "citation_label": "doc:res-fixture",
                        }
                    ],
                },
            ),
            (
                "urn_pantheon_l12_e2e_content_ref",
                {
                    "result_id": "res-urn",
                    "relevance_score": 0.7,
                    "citations": ["doc:res-urn"],
                    "answer_context": "foreign exchange report",
                    "matched_items": [
                        {
                            "knowledge_object_id": "res-urn",
                            "source_id": "news:ordinary:4",
                            "content_ref": "urn:pantheon:l12-e2e:run-1",
                            "citation_label": "doc:res-urn",
                        }
                    ],
                },
            ),
            (
                "token_bounded_e2e_source_id",
                {
                    "result_id": "res-bounded",
                    "relevance_score": 0.7,
                    "citations": ["doc:res-bounded"],
                    "answer_context": "foreign exchange report",
                    "matched_items": [
                        {
                            "knowledge_object_id": "res-bounded",
                            "source_id": "src-l12-e2e-1",
                            "content_ref": "https://news.example/page-4",
                            "citation_label": "doc:res-bounded",
                        }
                    ],
                },
            ),
        ):
            with self.subTest(case=label):
                out_excl, _ = self._compose_with_search(
                    subject(underlyings=("2330",)),
                    {"retrieval_mode": "hybrid", "results": [*base_two, third]},
                )
                self.assertEqual([i["source_id"] for i in out_excl["groups"]["evidence"]["items"]], ["res-1", "res-2"])
                v_excl = probe._judge(out_excl)
                self.assertEqual(v_excl["verdict"], "not_relevant")
                self.assertEqual(v_excl["distinct_pages"], 2)

    def test_empty_and_root_url_paths_collapse_while_preserving_fragments(self):
        probe = _load_case_file_relevance_probe()
        root_results = [
            {
                "result_id": "u-1",
                "relevance_score": 0.9,
                "citations": ["doc:u-1"],
                "answer_context": "2330 earnings",
                "matched_items": [
                    {
                        "knowledge_object_id": "u-1",
                        "content_ref": "https://news.example",
                        "citation_label": "doc:u-1",
                    }
                ],
            },
            {
                "result_id": "u-2",
                "relevance_score": 0.8,
                "citations": ["doc:u-2"],
                "answer_context": "台積電資本支出",
                "matched_items": [
                    {
                        "knowledge_object_id": "u-2",
                        "content_ref": "https://news.example/",
                        "citation_label": "doc:u-2",
                    }
                ],
            },
            {
                "result_id": "u-3",
                "relevance_score": 0.7,
                "citations": ["doc:u-3"],
                "answer_context": "foreign exchange report",
                "matched_items": [
                    {
                        "knowledge_object_id": "u-3",
                        "content_ref": "https://news.example/other",
                        "citation_label": "doc:u-3",
                    }
                ],
            },
        ]
        out_root, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": root_results},
        )
        root_items = out_root["groups"]["evidence"]["items"]
        self.assertEqual(len(root_items), 2)
        v_root = probe._judge(out_root)
        self.assertEqual(v_root["verdict"], "not_relevant")
        self.assertEqual(v_root["distinct_pages"], 2)

        frag_results = [
            {
                "result_id": "f-1",
                "relevance_score": 0.9,
                "citations": ["doc:f-1"],
                "answer_context": "2330 earnings",
                "matched_items": [
                    {
                        "knowledge_object_id": "f-1",
                        "content_ref": "https://news.example#post-1",
                        "citation_label": "doc:f-1",
                    }
                ],
            },
            {
                "result_id": "f-2",
                "relevance_score": 0.8,
                "citations": ["doc:f-2"],
                "answer_context": "2330 earnings duplicate root",
                "matched_items": [
                    {
                        "knowledge_object_id": "f-2",
                        "content_ref": "https://news.example/#post-1",
                        "citation_label": "doc:f-2",
                    }
                ],
            },
            {
                "result_id": "f-3",
                "relevance_score": 0.7,
                "citations": ["doc:f-3"],
                "answer_context": "台積電資本支出",
                "matched_items": [
                    {
                        "knowledge_object_id": "f-3",
                        "content_ref": "https://news.example/#post-2",
                        "citation_label": "doc:f-3",
                    }
                ],
            },
            {
                "result_id": "f-4",
                "relevance_score": 0.6,
                "citations": ["doc:f-4"],
                "answer_context": "foreign exchange report",
                "matched_items": [
                    {
                        "knowledge_object_id": "f-4",
                        "content_ref": "https://news.example/other",
                        "citation_label": "doc:f-4",
                    }
                ],
            },
        ]
        out_frag, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": frag_results},
        )
        frag_items = out_frag["groups"]["evidence"]["items"]
        self.assertEqual(len(frag_items), 3)
        v_frag = probe._judge(out_frag)
        self.assertEqual(v_frag["verdict"], "relevant")
        self.assertEqual(v_frag["distinct_pages"], 3)
        self.assertEqual(v_frag["term_matches"], 2)

    def test_bare_amount_and_quantity_units_do_not_fabricate_peer_keywords(self):
        probe = _load_case_file_relevance_probe()
        results = [
            {
                "result_id": "mtk-1",
                "relevance_score": 0.9,
                "citations": ["doc:mtk-1"],
                "answer_context": "聯發科發表新手機晶片",
                "matched_items": [
                    {
                        "knowledge_object_id": "mtk-1",
                        "content_ref": "https://news.example/mtk-1",
                        "citation_label": "doc:mtk-1",
                    }
                ],
            },
            {
                "result_id": "mtk-2",
                "relevance_score": 0.8,
                "citations": ["doc:mtk-2"],
                "answer_context": "聯發科法說會摘要",
                "matched_items": [
                    {
                        "knowledge_object_id": "mtk-2",
                        "content_ref": "https://news.example/mtk-2",
                        "citation_label": "doc:mtk-2",
                    }
                ],
            },
            {
                "result_id": "mtk-3",
                "relevance_score": 0.7,
                "citations": ["doc:mtk-3"],
                "answer_context": "手機市場展望",
                "matched_items": [
                    {
                        "knowledge_object_id": "mtk-3",
                        "content_ref": "https://news.example/mtk-3",
                        "citation_label": "doc:mtk-3",
                    }
                ],
            },
        ]
        out_amt, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2330",), question="台積電目標價上調至 2454 元，合理嗎？"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_amt["groups"]["evidence"]["question"]["underlyings"], ["2330"])
        self.assertEqual(out_amt["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
        v_amt = probe._judge(out_amt)
        self.assertEqual(v_amt["verdict"], "not_relevant")
        self.assertEqual(v_amt["distinct_pages"], 3)
        self.assertEqual(v_amt["term_matches"], 0)

        mtk_topic_results = self._three_page_topic_results("聯發科", prefix="mtk-barrier")
        out_barrier, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2330",), question="台積電挑戰 2454 元大關"),
            {"retrieval_mode": "hybrid", "results": mtk_topic_results},
        )
        self.assertEqual(out_barrier["groups"]["evidence"]["question"]["underlyings"], ["2330"])
        self.assertEqual(out_barrier["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
        v_barrier = probe._judge(out_barrier)
        self.assertEqual(v_barrier["verdict"], "not_relevant")
        self.assertEqual(v_barrier["distinct_pages"], 3)
        self.assertEqual(v_barrier["term_matches"], 0)

        out_yuanta, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="2454 元大研究報告"),
            {"retrieval_mode": "hybrid", "results": mtk_topic_results},
            instruments=(),
        )
        self.assertEqual(out_yuanta["groups"]["evidence"]["question"]["underlyings"], ["2454"])
        self.assertEqual(out_yuanta["groups"]["evidence"]["question"]["keyword_terms"], ["聯發科", "2454"])
        v_yuanta = probe._judge(out_yuanta)
        self.assertEqual(v_yuanta["verdict"], "relevant")
        self.assertEqual(v_yuanta["distinct_pages"], 3)
        self.assertEqual(v_yuanta["term_matches"], 2)

        out_qty, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2330",), question="台積電外資買超 2454 張，後續怎麼看？"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_qty["groups"]["evidence"]["question"]["underlyings"], ["2330"])
        self.assertEqual(out_qty["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
        v_qty = probe._judge(out_qty)
        self.assertEqual(v_qty["verdict"], "not_relevant")
        self.assertEqual(v_qty["term_matches"], 0)

        out_pos, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2330",), question="比較台積電與聯發科（2454）"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_pos["groups"]["evidence"]["question"]["underlyings"], ["2330", "2454"])
        self.assertEqual(out_pos["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330", "聯發科", "2454"])
        v_pos = probe._judge(out_pos)
        self.assertEqual(v_pos["verdict"], "relevant")
        self.assertEqual(v_pos["distinct_pages"], 3)
        self.assertEqual(v_pos["term_matches"], 2)

    def test_company_name_prefix_with_different_explicit_code_does_not_expand_parent_code(self):
        probe = _load_case_file_relevance_probe()
        results = [
            {
                "result_id": "ship-1",
                "relevance_score": 0.9,
                "citations": ["doc:ship-1"],
                "answer_context": "2603 貨櫃運價下滑",
                "matched_items": [
                    {
                        "knowledge_object_id": "ship-1",
                        "content_ref": "https://news.example/ship-1",
                        "citation_label": "doc:ship-1",
                    }
                ],
            },
            {
                "result_id": "ship-2",
                "relevance_score": 0.8,
                "citations": ["doc:ship-2"],
                "answer_context": "2603 海運航線調整",
                "matched_items": [
                    {
                        "knowledge_object_id": "ship-2",
                        "content_ref": "https://news.example/ship-2",
                        "citation_label": "doc:ship-2",
                    }
                ],
            },
            {
                "result_id": "ship-3",
                "relevance_score": 0.7,
                "citations": ["doc:ship-3"],
                "answer_context": "貨櫃船供給增加",
                "matched_items": [
                    {
                        "knowledge_object_id": "ship-3",
                        "content_ref": "https://news.example/ship-3",
                        "citation_label": "doc:ship-3",
                    }
                ],
            },
        ]
        out_neg, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2618",), question="長榮航（2618）客運量與票價展望"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_neg["groups"]["evidence"]["question"]["underlyings"], ["2618"])
        self.assertEqual(out_neg["groups"]["evidence"]["question"]["keyword_terms"], ["2618"])
        v_neg = probe._judge(out_neg)
        self.assertEqual(v_neg["verdict"], "not_relevant")
        self.assertEqual(v_neg["distinct_pages"], 3)
        self.assertEqual(v_neg["term_matches"], 0)

        out_pos, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=("2618",), question="比較長榮與長榮航（2618）"),
            {"retrieval_mode": "hybrid", "results": results},
        )
        self.assertEqual(out_pos["groups"]["evidence"]["question"]["underlyings"], ["2618", "2603"])
        self.assertEqual(out_pos["groups"]["evidence"]["question"]["keyword_terms"], ["2618", "長榮", "2603"])
        v_pos = probe._judge(out_pos)
        self.assertEqual(v_pos["verdict"], "relevant")
        self.assertEqual(v_pos["distinct_pages"], 3)
        self.assertEqual(v_pos["term_matches"], 2)

        ship_topic_results = self._three_page_topic_results("2603", prefix="ship-topic")
        for q_text in ("2618.TW 長榮航客運量與票價展望", "長榮航客運量與票價展望"):
            with self.subTest(question=q_text):
                out_eva, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=("2618",), question=q_text),
                    {"retrieval_mode": "hybrid", "results": ship_topic_results},
                )
                self.assertEqual(out_eva["groups"]["evidence"]["question"]["underlyings"], ["2618"])
                self.assertEqual(out_eva["groups"]["evidence"]["question"]["keyword_terms"], ["2618"])
                v_eva = probe._judge(out_eva)
                self.assertEqual(v_eva["verdict"], "not_relevant")
                self.assertEqual(v_eva["distinct_pages"], 3)
                self.assertEqual(v_eva["term_matches"], 0)

        out_csc, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="中鋼構（2013）鋼構接單"),
            {"retrieval_mode": "hybrid", "results": self._three_page_topic_results("2002", prefix="csc-topic")},
            instruments=(),
        )
        self.assertEqual(out_csc["groups"]["evidence"]["question"]["underlyings"], ["2013"])
        self.assertEqual(out_csc["groups"]["evidence"]["question"]["keyword_terms"], ["2013"])
        v_csc = probe._judge(out_csc)
        self.assertEqual(v_csc["verdict"], "not_relevant")
        self.assertEqual(v_csc["distinct_pages"], 3)
        self.assertEqual(v_csc["term_matches"], 0)

        out_eva_pos, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="長榮航 2618 客運量與票價展望"),
            {"retrieval_mode": "hybrid", "results": self._three_page_topic_results("2618", prefix="eva-pos")},
            instruments=(),
        )
        self.assertNotEqual(out_eva_pos["groups"]["evidence"].get("reason"), "no_question")
        self.assertEqual(out_eva_pos["groups"]["evidence"]["question"]["underlyings"], ["2618"])
        self.assertEqual(out_eva_pos["groups"]["evidence"]["question"]["keyword_terms"], ["2618"])
        v_eva_pos = probe._judge(out_eva_pos)
        self.assertEqual(v_eva_pos["verdict"], "relevant")
        self.assertEqual(v_eva_pos["distinct_pages"], 3)
        self.assertEqual(v_eva_pos["term_matches"], 2)

        out_eva_neg, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="長榮航 2618 客運量與票價展望"),
            {"retrieval_mode": "hybrid", "results": ship_topic_results},
            instruments=(),
        )
        self.assertNotEqual(out_eva_neg["groups"]["evidence"].get("reason"), "no_question")
        self.assertEqual(out_eva_neg["groups"]["evidence"]["question"]["underlyings"], ["2618"])
        self.assertEqual(out_eva_neg["groups"]["evidence"]["question"]["keyword_terms"], ["2618"])
        v_eva_neg = probe._judge(out_eva_neg)
        self.assertEqual(v_eva_neg["verdict"], "not_relevant")
        self.assertEqual(v_eva_neg["distinct_pages"], 3)
        self.assertEqual(v_eva_neg["term_matches"], 0)

    def test_year_override_range_paren_amounts_and_code_span_slicing_regressions(self):
        probe = _load_case_file_relevance_probe()
        # Issue 1: year-parenthesis around 中鋼年報 must preserve 中鋼/2002 and reject unrelated 2026 pages.
        year_unrelated = [
            {
                "result_id": f"yr-{i}",
                "relevance_score": 0.9 - i * 0.1,
                "citations": [f"doc:yr-{i}"],
                "answer_context": ctx,
                "matched_items": [
                    {
                        "knowledge_object_id": f"yr-{i}",
                        "content_ref": f"https://news.example/yr-{i}",
                        "citation_label": f"doc:yr-{i}",
                    }
                ],
            }
            for i, ctx in enumerate(("2026 世界盃賽程公布", "2026 冬季奧運滑雪項目", "今年國際足球賽事"), start=1)
        ]
        csc_results = self._three_page_topic_results("中鋼", prefix="csc-2002")
        for q_text in ("中鋼年報（2026）", "（2026）中鋼年報"):
            with self.subTest(issue1_neg=q_text):
                out_neg, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=(), question=q_text),
                    {"retrieval_mode": "hybrid", "results": year_unrelated},
                    instruments=(),
                )
                self.assertEqual(out_neg["groups"]["evidence"]["question"]["underlyings"], ["2002"])
                self.assertEqual(out_neg["groups"]["evidence"]["question"]["keyword_terms"], ["中鋼", "2002"])
                v_neg = probe._judge(out_neg)
                self.assertEqual(v_neg["verdict"], "not_relevant")
                self.assertEqual(v_neg["distinct_pages"], 3)
                self.assertEqual(v_neg["term_matches"], 0)
            with self.subTest(issue1_pos=q_text):
                out_pos, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=(), question=q_text),
                    {"retrieval_mode": "hybrid", "results": csc_results},
                    instruments=(),
                )
                v_pos = probe._judge(out_pos)
                self.assertEqual(v_pos["verdict"], "relevant")
                self.assertEqual(v_pos["distinct_pages"], 3)
                self.assertEqual(v_pos["term_matches"], 2)

        out_cscc, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="中鋼構（2013）鋼構接單"),
            {"retrieval_mode": "hybrid", "results": self._three_page_topic_results("2013", prefix="cscc-2013")},
            instruments=(),
        )
        self.assertEqual(out_cscc["groups"]["evidence"]["question"]["underlyings"], ["2013"])
        self.assertEqual(out_cscc["groups"]["evidence"]["question"]["keyword_terms"], ["2013"])
        v_cscc = probe._judge(out_cscc)
        self.assertEqual(v_cscc["verdict"], "relevant")
        self.assertEqual(v_cscc["distinct_pages"], 3)
        self.assertEqual(v_cscc["term_matches"], 2)

        # Issue 2: monetary ranges and parenthetical amounts must not match unrelated companies (鴻海/聯發科).
        honhai_results = self._three_page_topic_results("鴻海", prefix="hh-range")
        mtk_results = self._three_page_topic_results("聯發科", prefix="mtk-range")
        tsmc_results = self._three_page_topic_results("台積電", prefix="tsmc-range")
        for q_text in ("台積電目標價由 2317 調升至 2454 元", "台積電目標價區間 2317–2454 元"):
            for topic_name, topic_results in (("鴻海", honhai_results), ("聯發科", mtk_results)):
                with self.subTest(issue2_neg=q_text, topic=topic_name):
                    out_neg, _ = self._compose_with_search(
                        subject(decision_type="consult", underlyings=(), question=q_text),
                        {"retrieval_mode": "hybrid", "results": topic_results},
                        instruments=(),
                    )
                    self.assertEqual(out_neg["groups"]["evidence"]["question"]["underlyings"], ["2330"])
                    self.assertEqual(out_neg["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
                    v_neg = probe._judge(out_neg)
                    self.assertEqual(v_neg["verdict"], "not_relevant")
                    self.assertEqual(v_neg["distinct_pages"], 3)
                    self.assertEqual(v_neg["term_matches"], 0)

        out_paren_neg, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="台積電目標價（2454）元"),
            {"retrieval_mode": "hybrid", "results": mtk_results},
            instruments=(),
        )
        self.assertEqual(out_paren_neg["groups"]["evidence"]["question"]["underlyings"], ["2330"])
        self.assertEqual(out_paren_neg["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
        v_paren_neg = probe._judge(out_paren_neg)
        self.assertEqual(v_paren_neg["verdict"], "not_relevant")
        self.assertEqual(v_paren_neg["distinct_pages"], 3)
        self.assertEqual(v_paren_neg["term_matches"], 0)

        out_paren_pos, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="台積電目標價（2454）元"),
            {"retrieval_mode": "hybrid", "results": tsmc_results},
            instruments=(),
        )
        v_paren_pos = probe._judge(out_paren_pos)
        self.assertEqual(v_paren_pos["verdict"], "relevant")
        self.assertEqual(v_paren_pos["distinct_pages"], 3)
        self.assertEqual(v_paren_pos["term_matches"], 2)

        out_hh_pos, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="2317 目標價調升至 2454 元"),
            {"retrieval_mode": "hybrid", "results": honhai_results},
            instruments=(),
        )
        self.assertEqual(out_hh_pos["groups"]["evidence"]["question"]["underlyings"], ["2317"])
        v_hh_pos = probe._judge(out_hh_pos)
        self.assertEqual(v_hh_pos["verdict"], "relevant")
        self.assertEqual(v_hh_pos["distinct_pages"], 3)
        self.assertEqual(v_hh_pos["term_matches"], 2)

        # Issue 3: adjacent full ticker spans must not be sliced into false inner codes (6208, 0878).
        for q_text, expected_codes, expected_terms, bad_topic, good_topic in (
            ("富邦金006208.TW配息", ["2881", "006208"], ["富邦金", "2881", "006208"], "6208", "006208"),
            ("國泰金00878.TW", ["2882", "00878"], ["國泰金", "2882", "00878"], "0878", "00878"),
        ):
            with self.subTest(issue3_neg=q_text, topic=bad_topic):
                out_neg, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=(), question=q_text),
                    {"retrieval_mode": "hybrid", "results": self._three_page_topic_results(bad_topic, prefix=f"bad-{bad_topic}")},
                    instruments=(),
                )
                self.assertEqual(out_neg["groups"]["evidence"]["question"]["underlyings"], expected_codes)
                self.assertEqual(out_neg["groups"]["evidence"]["question"]["keyword_terms"], expected_terms)
                v_neg = probe._judge(out_neg)
                self.assertEqual(v_neg["verdict"], "not_relevant")
                self.assertEqual(v_neg["distinct_pages"], 3)
                self.assertEqual(v_neg["term_matches"], 0)
            with self.subTest(issue3_pos=q_text, topic=good_topic):
                out_pos, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=(), question=q_text),
                    {"retrieval_mode": "hybrid", "results": self._three_page_topic_results(good_topic, prefix=f"good-{good_topic}")},
                    instruments=(),
                )
                v_pos = probe._judge(out_pos)
                self.assertEqual(v_pos["verdict"], "relevant")
                self.assertEqual(v_pos["distinct_pages"], 3)
                self.assertEqual(v_pos["term_matches"], 2)

    def test_headcount_price_context_priority_and_zh_variant_regressions(self):
        probe = _load_case_file_relevance_probe()
        tsmc_results = self._three_page_topic_results("台積電", prefix="tsmc-hp")
        tsmc_tai_results = self._three_page_topic_results("臺積電", prefix="tsmc-tai")
        mtk_results = self._three_page_topic_results("聯發科", prefix="mtk-hp")
        honhai_results = self._three_page_topic_results("鴻海", prefix="hh-hp")
        n8000_results = self._three_page_topic_results("8000", prefix="n8000-hp")

        # Findings 1 & 2: headcount and price-context numbers must not override or add peer codes.
        for q_text, bad_cases in (
            ("台積電擴廠徵才 2454 人", (("聯發科", mtk_results),)),
            ("台積電徵才 8000 人", (("8000", n8000_results),)),
            ("台積電今年新增 2454 名員工", (("聯發科", mtk_results),)),
            ("台積電目標價由 2317 上漲至 2454 元", (("鴻海", honhai_results), ("聯發科", mtk_results))),
            ("台積電目標價為 2454", (("聯發科", mtk_results),)),
        ):
            for bad_topic, bad_results in bad_cases:
                with self.subTest(neg=q_text, bad_topic=bad_topic):
                    out_neg, _ = self._compose_with_search(
                        subject(decision_type="consult", underlyings=(), question=q_text),
                        {"retrieval_mode": "hybrid", "results": bad_results},
                        instruments=(),
                    )
                    self.assertEqual(out_neg["groups"]["evidence"]["question"]["underlyings"], ["2330"])
                    self.assertEqual(out_neg["groups"]["evidence"]["question"]["keyword_terms"], ["台積電", "2330"])
                    v_neg = probe._judge(out_neg)
                    self.assertEqual(v_neg["verdict"], "not_relevant")
                    self.assertEqual(v_neg["distinct_pages"], 3)
                    self.assertEqual(v_neg["term_matches"], 0)
            with self.subTest(pos=q_text):
                out_pos, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=(), question=q_text),
                    {"retrieval_mode": "hybrid", "results": tsmc_results},
                    instruments=(),
                )
                v_pos = probe._judge(out_pos)
                self.assertEqual(v_pos["verdict"], "relevant")
                self.assertEqual(v_pos["distinct_pages"], 3)
                self.assertEqual(v_pos["term_matches"], 2)

        # Preserved real codes and comparison sentences.
        out_hh, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="2317 目標價為 2454"),
            {"retrieval_mode": "hybrid", "results": honhai_results},
            instruments=(),
        )
        self.assertEqual(out_hh["groups"]["evidence"]["question"]["underlyings"], ["2317"])
        self.assertEqual(probe._judge(out_hh)["verdict"], "relevant")

        out_hh_neg, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="2317 目標價為 2454"),
            {"retrieval_mode": "hybrid", "results": mtk_results},
            instruments=(),
        )
        self.assertEqual(probe._judge(out_hh_neg)["verdict"], "not_relevant")
        self.assertEqual(probe._judge(out_hh_neg)["term_matches"], 0)

        out_cmp, _ = self._compose_with_search(
            subject(decision_type="consult", underlyings=(), question="比較台積電股價與 2454 股價"),
            {"retrieval_mode": "hybrid", "results": mtk_results},
            instruments=(),
        )
        self.assertEqual(out_cmp["groups"]["evidence"]["question"]["underlyings"], ["2330", "2454"])
        self.assertEqual(probe._judge(out_cmp)["verdict"], "relevant")

        # Finding 3: actual Traditional Chinese spelling (臺積電) preserved in keyword_terms for matching.
        for topic_name, topic_results, expected_verdict, expected_matches in (
            ("臺積電", tsmc_tai_results, "relevant", 2),
            ("台積電", tsmc_results, "relevant", 2),
            ("聯發科", mtk_results, "not_relevant", 0),
        ):
            with self.subTest(zh_variant_topic=topic_name):
                out_zh, _ = self._compose_with_search(
                    subject(decision_type="consult", underlyings=(), question="臺積電展望"),
                    {"retrieval_mode": "hybrid", "results": topic_results},
                    instruments=(),
                )
                self.assertEqual(out_zh["groups"]["evidence"]["question"]["underlyings"], ["2330"])
                self.assertEqual(
                    out_zh["groups"]["evidence"]["question"]["keyword_terms"],
                    ["臺積電", "2330", "台積電"],
                )
                v_zh = probe._judge(out_zh)
                self.assertEqual(v_zh["verdict"], expected_verdict)
                self.assertEqual(v_zh["distinct_pages"], 3)
                self.assertEqual(v_zh["term_matches"], expected_matches)

    def test_shared_fallback_citation_preserves_distinct_excerpts_without_inflating_probe(self):
        probe = _load_case_file_relevance_probe()
        # 1. Three distinct excerpts with empty page_ref and identical fallback citation stay present
        #    while the unmodified probe still counts them as 1 page (not_relevant).
        shared_three = [
            {
                "result_id": f"shared-{i}",
                "relevance_score": 0.9 - i * 0.01,
                "citations": ["Shared hypothesis title"],
                "matched_items": [
                    {
                        "object_id": f"ko-shared-{i}",
                        "excerpt": f"2330 research observation number {i}",
                    }
                ],
            }
            for i in range(1, 4)
        ]
        out_shared, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": shared_three},
        )
        shared_items = out_shared["groups"]["evidence"]["items"]
        self.assertEqual(
            {i["source_id"] for i in shared_items},
            {"ko-shared-1", "ko-shared-2", "ko-shared-3"},
        )
        v_shared = probe._judge(out_shared)
        self.assertEqual(v_shared["verdict"], "not_relevant")
        self.assertEqual(v_shared["excerpts"], 3)
        self.assertEqual(v_shared["distinct_pages"], 1)

        # 2. High-scored shared-citation fallback items never crowd out lower-scored distinct pages.
        crowded = [
            {
                "result_id": f"hi-{i}",
                "relevance_score": 0.99 - i * 0.01,
                "citations": ["Shared hypothesis title"],
                "matched_items": [
                    {
                        "object_id": f"ko-hi-{i}",
                        "excerpt": f"2330 shared citation excerpt {i}",
                    }
                ],
            }
            for i in range(6)
        ] + [
            {
                "result_id": f"lo-{i}",
                "relevance_score": 0.50 - i * 0.01,
                "citations": [f"doc:lo-{i}"],
                "matched_items": [
                    {
                        "object_id": f"ko-lo-{i}",
                        "source_dedupe_key": f"https://news.example/p-{i}",
                        "excerpt": (
                            f"2330 distinct page commentary {i}"
                            if i < 3
                            else "Global shipping update"
                        ),
                    }
                ],
            }
            for i in range(1, 4)
        ]
        out_crowded, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": crowded},
        )
        crowded_items = out_crowded["groups"]["evidence"]["items"]
        self.assertEqual(len(crowded_items), 8)
        primary_sources = {i["source_id"] for i in crowded_items[:4]}
        self.assertTrue({"ko-lo-1", "ko-lo-2", "ko-lo-3"}.issubset(primary_sources))
        self.assertTrue(primary_sources & {f"ko-hi-{i}" for i in range(6)})
        v_crowded = probe._judge(out_crowded)
        self.assertEqual(v_crowded["verdict"], "relevant")
        self.assertEqual(v_crowded["distinct_pages"], 4)
        self.assertGreaterEqual(v_crowded["term_matches"], 2)

        # 3. Negative guards: duplicate excerpt text collapses to 1, and citation-only URL variants
        #    with different raw strings still collapse so probe distinct_pages is never inflated.
        dup_text = [
            {
                "result_id": f"dt-{i}",
                "relevance_score": 0.9 - i * 0.01,
                "citations": ["Shared hypothesis title"],
                "matched_items": [
                    {
                        "object_id": f"ko-dt-{i}",
                        "excerpt": "2330 identical repeated observation",
                    }
                ],
            }
            for i in range(3)
        ]
        out_dup_text, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": dup_text},
        )
        self.assertEqual(len(out_dup_text["groups"]["evidence"]["items"]), 1)

        url_variants = [
            {
                "result_id": "uv-1",
                "relevance_score": 0.9,
                "citations": ["https://news.example"],
                "matched_items": [
                    {
                        "object_id": "ko-uv-1",
                        "excerpt": "2330 earnings summary variant one",
                    }
                ],
            },
            {
                "result_id": "uv-2",
                "relevance_score": 0.8,
                "citations": ["https://news.example/"],
                "matched_items": [
                    {
                        "object_id": "ko-uv-2",
                        "excerpt": "2330 capex update variant two",
                    }
                ],
            },
            {
                "result_id": "uv-3",
                "relevance_score": 0.7,
                "citations": ["https://news.example/other"],
                "matched_items": [
                    {
                        "object_id": "ko-uv-3",
                        "excerpt": "Foreign exchange daily note",
                    }
                ],
            },
        ]
        out_uv, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": url_variants},
        )
        uv_items = out_uv["groups"]["evidence"]["items"]
        self.assertEqual(len(uv_items), 2)
        v_uv = probe._judge(out_uv)
        self.assertEqual(v_uv["verdict"], "not_relevant")
        self.assertEqual(v_uv["distinct_pages"], 2)

    def test_lone_visible_test_id_retained_for_audit_while_hidden_and_mixed_stay_excluded(self):
        probe = _load_case_file_relevance_probe()
        # 1. Sole ID-marked test result stays visible in groups.evidence.items for audit/probe rejection.
        lone_id_marked = [
            {
                "result_id": "ko-l12-e2e-1",
                "relevance_score": 0.85,
                "citations": ["news-2330"],
                "answer_context": "台積電 (2330) 月營收",
                "matched_items": [
                    {
                        "knowledge_object_id": "ko-l12-e2e-1",
                        "content_ref": "urn:news:2330",
                        "citation_label": "news-2330",
                    }
                ],
            }
        ]
        out_lone, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": lone_id_marked},
        )
        lone_items = out_lone["groups"]["evidence"]["items"]
        self.assertEqual([i["source_id"] for i in lone_items], ["ko-l12-e2e-1"])
        v_lone = probe._judge(out_lone)
        self.assertEqual(v_lone["verdict"], "not_relevant")
        self.assertEqual(v_lone["excerpts"], 0)
        self.assertEqual(v_lone["distinct_pages"], 0)

        # 2. Hidden test sources (markers absent from item_id/source_id) are still dropped unconditionally.
        for label, hidden_res in (
            (
                "fixture_content_ref",
                {
                    "result_id": "ko-clean-1",
                    "relevance_score": 0.85,
                    "citations": ["doc:clean-1"],
                    "answer_context": "2330 quarterly earnings",
                    "matched_items": [
                        {
                            "knowledge_object_id": "ko-clean-1",
                            "content_ref": "fixture://source/protocol",
                        }
                    ],
                },
            ),
            (
                "metadata_is_test",
                {
                    "result_id": "ko-clean-2",
                    "relevance_score": 0.85,
                    "citations": ["doc:clean-2"],
                    "answer_context": "2330 quarterly earnings",
                    "metadata": {"is_test": True},
                    "matched_items": [
                        {
                            "knowledge_object_id": "ko-clean-2",
                            "content_ref": "https://news.example/clean-2",
                        }
                    ],
                },
            ),
            (
                "excerpt_only_marker",
                {
                    "result_id": "ko-clean-3",
                    "relevance_score": 0.85,
                    "citations": ["doc:clean-3"],
                    "answer_context": "fixture 2330 quarterly earnings",
                    "matched_items": [
                        {
                            "knowledge_object_id": "ko-clean-3",
                            "content_ref": "https://news.example/clean-3",
                        }
                    ],
                },
            ),
        ):
            with self.subTest(hidden=label):
                out_hidden, _ = self._compose_with_search(
                    subject(underlyings=("2330",)),
                    {"retrieval_mode": "hybrid", "results": [hidden_res]},
                )
                self.assertEqual(out_hidden["groups"]["evidence"]["items"], [])
                self.assertEqual(probe._judge(out_hidden)["verdict"], "not_relevant")

        # 3. ID-marked test result paired with real non-test results stays excluded.
        real_two = [
            {
                "result_id": "real-1",
                "relevance_score": 0.7,
                "citations": ["doc:real-1"],
                "answer_context": "2330 foundry utilization",
                "matched_items": [
                    {
                        "knowledge_object_id": "real-1",
                        "content_ref": "https://news.example/real-1",
                    }
                ],
            },
            {
                "result_id": "real-2",
                "relevance_score": 0.6,
                "citations": ["doc:real-2"],
                "answer_context": "台積電資本支出展望",
                "matched_items": [
                    {
                        "knowledge_object_id": "real-2",
                        "content_ref": "https://news.example/real-2",
                    }
                ],
            },
        ]
        out_mixed, _ = self._compose_with_search(
            subject(underlyings=("2330",)),
            {"retrieval_mode": "hybrid", "results": [*lone_id_marked, *real_two]},
        )
        self.assertEqual(
            [i["source_id"] for i in out_mixed["groups"]["evidence"]["items"]],
            ["real-1", "real-2"],
        )
        self.assertEqual(probe._judge(out_mixed)["verdict"], "not_relevant")
