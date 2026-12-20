"""The evidence question: built in one place from the company, code and strategy mechanism (not ids)."""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import jsonschema

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from services.knowledge import case_file as cf  # noqa: E402

SCHEMA = json.loads((Path(__file__).with_name("case_file.schema.json")).read_text())
OWNERS = cf.Owners(*(cf.OwnerEndpoint("http://x") for _ in range(6)))
CALLER = cf.Caller("persona-cycle", ("persona_session",), "sess-1", persona_id="persona-2448c7053e33ea48da47")
NOW = lambda: datetime(2026, 12, 10, tzinfo=timezone.utc)  # noqa: E731
TENANT = "tenant-a"
MEMBER = "artifact-persona-paper-a81b4fd15944698341aa"
FAMILY = "daily_learning_paper_momentum"

# Hosted registry entry shape (strategy_logic kind close_to_close_momentum, parameters.symbols [0050.TWSE]).
ENTRY = {
    "registry_id": MEMBER, "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466", "artifact_type": "strategy_artifact",
    "artifact_state": "approved",
    "metadata": {"strategy_artifact": {
        "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
        "strategy_logic": {"kind": "close_to_close_momentum"},
        "parameters": {"symbols": ["0050.TWSE"], "lookback": 20}}},
}
INTERNAL_SCAN = (
    "persona-2448c7053e33ea48da47", "strategy-persona-039ad01f8bcd2b4aa466", MEMBER, "e181450a", "2026-W50", "MT-1",
    "MT-2", FAMILY, "weight_change", "trial_admission", "missing_dataset", "close_to_close_momentum",
)


class Run:
    """Composes one case file with the owner calls stubbed; records what was sent."""

    def __init__(self, subject, *, pool_members=(), instruments=("2330.TWSE",), instruments_down=False, search_down=False, registry_down=False):
        self.search, self.instrument_reads, self.paths = [], 0, []
        members = [{"artifact_ref": m, "stage": "active"} for m in pool_members]

        def call(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=10.0):
            self.paths.append(path)
            if path.endswith("/instruments"):
                self.instrument_reads += 1
                if instruments_down:
                    raise cf.OwnerUnavailable("http_404")
                return {"persona_id": "p", "instruments": list(instruments)}
            if path.startswith("/api/registry/entries/"):
                if registry_down:
                    raise cf.OwnerUnavailable("http_404")
                return ENTRY
            if path.endswith("/strategy-pool"):
                return {"pool_version": 1, "members": members}
            if path.endswith("/versions"):
                return {"versions": [], "refusals": []}
            if path.startswith("/api/telemetry"):
                return {"summaries": []}
            if path.startswith("/api/memory/retrieve"):
                return {"hits": []}
            if path == "/api/search/v2/query":
                self.search.append(body)
                if search_down:
                    raise cf.OwnerUnavailable("timeout")
                return {"retrieval_mode": "hybrid", "results": [{
                    "result_id": "r1", "relevance_score": 0.5, "citations": ["doc:1"],
                    "matched_items": [{"object_id": "o1", "excerpt": "x", "source_dedupe_key": "page-1"}]}]}
            return [] if "/entries" in path else {}

        with mock.patch.object(cf, "http_json", call):
            self.out = cf.compose_case_file(subject, CALLER, OWNERS, now=NOW, record_search_request=True)
        jsonschema.validate(self.out, SCHEMA)
        self.evidence = self.out["groups"]["evidence"]


def subj(decision_type, family, **kw):
    base = dict(decision_type=decision_type, persona_id="persona-2448c7053e33ea48da47", tenant_id=TENANT,
                strategy_family=family)
    base.update(kw)
    return cf.Subject(**base)


def hosted_runs():
    return {
        "empty_pool_instrument": Run(subj("weight_change", FAMILY, member_artifact_refs=("artifact-removed",)),
                                   registry_down=True),
        "active_member_0050": Run(subj("weight_change", FAMILY, member_artifact_refs=(MEMBER,)),
                                  pool_members=(MEMBER,)),
        "weekly_pool_meeting": Run(subj("consult", "MT-1", question=""), pool_members=(MEMBER,)),
        "research_demand": Run(subj("research_demand", FAMILY, strategy_families=(FAMILY,),
                                    missing_datasets=("daily_bars_volume",))),
        "evolution_proposal": Run(subj("evolution_proposal", FAMILY, member_artifact_refs=(MEMBER,),
                                       strategy_families=("strategy-persona-039ad01f8bcd2b4aa466",))),
    }


class EvidenceQuestionTests(unittest.TestCase):
    def test_real_subjects_send_no_internal_id_in_query_or_terms(self):
        runs = hosted_runs()
        self.assertEqual(len(runs["empty_pool_instrument"].search), 1)
        for name, run in runs.items():
            self.assertEqual(len(run.search), 1, name)
            body = run.search[0]
            text = " ".join([body["query"], *body["keyword_terms"]])
            for needle in INTERNAL_SCAN:
                self.assertNotIn(needle, text, (name, needle))
            self.assertFalse(cf.contains_internal_id(text), (name, text))
            self.assertEqual(run.evidence["question"]["version"], cf.QUESTION_VERSION)

    def test_empty_pool_uses_persona_record_instrument_once(self):
        run = Run(subj("research_demand", FAMILY, strategy_families=(FAMILY,)), pool_members=())
        self.assertEqual(run.instrument_reads, 1)
        body = run.search[0]
        self.assertEqual(body["keyword_terms"], ["台積電", "2330"])
        self.assertIn("台積電 (2330)", body["query"])
        self.assertEqual(run.evidence["question"]["underlying_source"], "persona_record")

    def test_active_member_0050_from_registry_with_mechanism_and_no_persona_read(self):
        run = Run(subj("weight_change", FAMILY, member_artifact_refs=(MEMBER,)), pool_members=(MEMBER,))
        body = run.search[0]
        self.assertEqual(run.instrument_reads, 0)
        self.assertEqual(body["keyword_terms"], ["0050"])  # no name for 0050 in the vocabulary: the code as it is
        self.assertIn("close to close momentum", body["query"])
        self.assertIn("0050", body["query"])
        self.assertEqual(run.evidence["question"]["mechanism_terms"], ["momentum"])
        self.assertEqual(run.evidence["question"]["underlying_source"], "registry")
        self.assertEqual(run.out["subject"]["underlyings"], [])  # the facts subject is not rewritten

    def test_subject_underlyings_come_first_and_skip_persona_read(self):
        run = Run(subj("trial_admission", FAMILY, underlyings=("2317.TWSE",), member_artifact_refs=(MEMBER,)))
        self.assertEqual(run.instrument_reads, 0)
        self.assertEqual(run.search[0]["keyword_terms"][:2], ["鴻海", "2317"])
        self.assertEqual(run.evidence["question"]["underlying_source"], "subject")

    def test_persona_read_is_at_most_one_even_with_no_answer(self):
        run = Run(subj("research_demand", FAMILY, strategy_families=(FAMILY,)), instruments=(), instruments_down=True)
        self.assertEqual(run.instrument_reads, 1)

    def test_nothing_known_sends_no_search_and_records_no_question(self):
        run = Run(subj("research_demand", FAMILY, strategy_families=(FAMILY,)), instruments=())
        self.assertEqual(run.search, [])
        ev = run.evidence
        self.assertEqual((ev["status"], ev["reason"], ev["items"], ev["unavailable"]), ("empty", "no_question", [], []))
        self.assertEqual(ev["question"]["missing"], ["underlying", "mechanism"])
        self.assertNotIn("search_query", ev["question"])

    def test_search_failure_is_still_unavailable_not_no_question(self):
        run = Run(subj("weight_change", FAMILY, member_artifact_refs=(MEMBER,)), pool_members=(MEMBER,), search_down=True)
        self.assertEqual(run.evidence["status"], "unavailable")
        self.assertEqual(run.evidence["unavailable"], [{"owner": "search_gateway", "reason": "timeout"}])

    def test_typed_topic_joins_sentence_without_ids_and_generated_topic_does_not(self):
        typed = Run(subj("consult", "MT-2", member_artifact_refs=(), underlyings=("2330",),
                         question="Should we cut persona-2448c7053e33ea48da47 exposure in 2026-W50 for MT-1?"))
        q = typed.search[0]["query"]
        self.assertIn("Should we cut", q)
        self.assertIn("台積電 (2330)", q)
        self.assertFalse(cf.contains_internal_id(q), q)
        title = "Pool evolution review for persona-2448c7053e33ea48da47 (2026-W50)"
        generated = Run(subj("consult", "MT-1", underlyings=("2330",), question=""))
        self.assertNotIn("Pool evolution", generated.search[0]["query"])
        self.assertNotIn(title, generated.search[0]["query"])

    def test_keyword_terms_cap_and_unknown_code_used_as_is(self):
        q = cf.build_evidence_question(subj("consult", "x", underlyings=("2330", "9999", "2317", "2454", "2308", "2382")))
        self.assertEqual(q["keyword_terms"], ["台積電", "2330", "9999", "鴻海", "2317", "聯發科", "2454"])  # first four codes only
        self.assertEqual(len(q["underlyings"]), 4)

    def test_vocabulary_unreadable_degrades_to_codes(self):
        cf._security_names_by_code.cache_clear()
        try:
            with mock.patch.object(cf, "_SECURITY_VOCABULARY", Path("/nonexistent/vocab.json")):
                q = cf.build_evidence_question(subj("consult", "x", underlyings=("2330",)))
            self.assertEqual(q["keyword_terms"], ["2330"])
        finally:
            cf._security_names_by_code.cache_clear()

    def test_memory_query_tags_and_other_groups_unchanged(self):
        sub = subj("weight_change", FAMILY, underlyings=("2330",), member_artifact_refs=(MEMBER,),
                   missing_datasets=("daily_bars_volume",))
        self.assertEqual(cf.lesson_query(sub), (
            f"{FAMILY} 2330 daily_bars_volume weight change",
            [f"family:{FAMILY}", "decision:weight_change", "dataset:daily_bars_volume", "underlying:2330"]))
        with_q, without = Run(sub, pool_members=(MEMBER,)), Run(sub, pool_members=(MEMBER,))
        a, b = with_q.out, without.out
        for g in ("facts", "similar_history", "lessons"):
            self.assertEqual(a["groups"][g], b["groups"][g])
        self.assertEqual(a["lesson_query"], b["lesson_query"])
        self.assertEqual(a["lesson_query"]["query"], cf.lesson_query(sub)[0])

    def test_normalize_underlying_supports_zh_names_variants_prefixes_and_fullwidth(self):
        cases = {
            "台積電": "2330",
            "臺積電": "2330",
            "鴻海": "2317",
            "TWSE:2330": "2330",
            "tpex: 6488": "6488",
            "２３３０.TWSE": "2330",
            "台積電（2330）": "2330",
            "台積電 (2330)": "2330",
            "0050.TWSE": "0050",
            "unknown-label": "",
            "": "",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(cf.normalize_underlying(raw), expected)

    def test_typed_question_extracts_zh_names_variants_etf_and_preserves_cjk_next_to_id(self):
        cases = (
            ("台積電法說會毛利率與資本支出", ["2330"], ["台積電", "2330"]),
            ("臺積電擴產", ["2330"], ["臺積電", "2330", "台積電"]),
            ("台積電", ["2330"], ["台積電", "2330"]),
            ("鴻海", ["2317"], ["鴻海", "2317"]),
            ("0050 成分股調整", ["0050"], ["0050"]),
            ("TWSE:2317 法說重點", ["2317"], ["鴻海", "2317"]),
            ("2330.TW法說重點", ["2330"], ["台積電", "2330"]),
            ("6488.TWO營收", ["6488"], ["6488"]),
            ("2330.TWSE法說", ["2330"], ["台積電", "2330"]),
            ("6488.TPEX營收", ["6488"], ["6488"]),
            ("中鋼（2002）法說", ["2002"], ["中鋼", "2002"]),
            ("2002.TW營收", ["2002"], ["中鋼", "2002"]),
        )
        for text, underlyings, keywords in cases:
            with self.subTest(text=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], underlyings)
                self.assertEqual(run.evidence["question"]["underlying_source"], "subject")
                self.assertEqual(run.search[0]["keyword_terms"], keywords)
                self.assertEqual(run.instrument_reads, 0)

        mixed_id = Run(
            subj("consult", "MT-2", question="評估persona-2448c7053e33ea48da47的台積電風險"),
            pool_members=(),
            instruments=(),
        )
        self.assertEqual(len(mixed_id.search), 1)
        q = mixed_id.search[0]["query"]
        self.assertFalse(cf.contains_internal_id(q), q)
        self.assertIn("評估", q)
        self.assertIn("的台積電風險", q)
        self.assertEqual(mixed_id.search[0]["keyword_terms"], ["台積電", "2330"])

    def test_typed_question_collision_year_and_longest_name_guards(self):
        for text in ("東南亞供應鏈展望", "兩岸統一議題", "2026 年總經回顧", "經濟史（2002）回顧", "TW 2026 經濟回顧"):
            with self.subTest(text=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(run.search, [])
                self.assertEqual(run.evidence["status"], "empty")
                self.assertEqual(run.evidence["reason"], "no_question")
                self.assertEqual(run.evidence["question"]["underlyings"], [])
                self.assertEqual(run.evidence["question"]["keyword_terms"], [])

        nanya_tech = Run(subj("consult", "MT-2", question="南亞科營收創高"), pool_members=(), instruments=())
        self.assertEqual(nanya_tech.evidence["question"]["underlyings"], ["2408"])
        self.assertEqual(nanya_tech.search[0]["keyword_terms"], ["南亞科", "2408"])
        self.assertNotIn("1303", nanya_tech.evidence["question"]["underlyings"])

    def test_ambiguous_uni_president_context_and_case_insensitive_collisions(self):
        with_tsmc = Run(
            subj("consult", "MT-2", underlyings=("2330",), question="請統一整理台積電法說摘要"),
            pool_members=(),
            instruments=(),
        )
        self.assertEqual(with_tsmc.evidence["question"]["underlyings"], ["2330"])
        self.assertEqual(with_tsmc.search[0]["keyword_terms"], ["台積電", "2330"])

        tsmc_only = Run(subj("consult", "MT-2", question="請統一整理台積電法說摘要"), pool_members=(), instruments=())
        self.assertEqual(tsmc_only.evidence["question"]["underlyings"], ["2330"])
        self.assertEqual(tsmc_only.search[0]["keyword_terms"], ["台積電", "2330"])

        for text in (
            "統一7-eleven 展店策略",
            "統一7-ELEVEN 展店策略",
            "統一超商營收",
            "統一證券財報",
            "統一投信基金",
            "統一發票",
        ):
            with self.subTest(blocked_text=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(run.search, [])
                self.assertEqual(run.evidence["status"], "empty")
                self.assertEqual(run.evidence["reason"], "no_question")
                self.assertEqual(run.evidence["question"]["underlyings"], [])

        for text, expected_codes, expected_terms in (
            ("統一", ["1216"], ["統一", "1216"]),
            ("統一企業法說摘要", ["1216"], ["統一", "1216"]),
            ("統一營收與毛利率", ["1216"], ["統一", "1216"]),
            ("統一股價展望", ["1216"], ["統一", "1216"]),
            ("統一（1216）法說", ["1216"], ["統一", "1216"]),
            ("請統一檢視統一企業法說與台積電營收", ["1216", "2330"], ["統一", "1216", "台積電", "2330"]),
            ("比較台積電與統一", ["2330", "1216"], ["台積電", "2330", "統一", "1216"]),
        ):
            with self.subTest(explicit_text=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

    def test_bare_monetary_and_quantity_units_excluded_while_codes_preserved(self):
        for text in (
            "台積電目標價上調至 2454 元，合理嗎？",
            "台積電目標價上調至2454元",
            "台積電目標價區間 2317-2454 元",
            "台積電挑戰 2454 元大關",
            "台積電挑戰2454元大關",
            "台積電挑戰 2454 大關",
            "台積電目標價 2454 元太高",
            "台積電目標價 NT$ 2454",
            "台積電目標價 $2454",
            "台積電目標價 USD 2454",
            "台積電目標價 2454 TWD",
            "台積電外資買超 2454 張",
            "持有 2454 股台積電",
            "台積電營收 2454 億元",
            "台積電出貨 2454 萬片",
        ):
            with self.subTest(neg_with_tsmc=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], ["2330"])
                self.assertEqual(run.search[0]["keyword_terms"], ["台積電", "2330"])

        for text in ("大盤漲至 2454 點", "2454 bps", "挑戰 2454 元大關"):
            with self.subTest(neg_empty=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(run.search, [])
                self.assertEqual(run.evidence["status"], "empty")
                self.assertEqual(run.evidence["reason"], "no_question")
                self.assertEqual(run.evidence["question"]["underlyings"], [])

        for text, expected_codes, expected_terms in (
            ("比較台積電與聯發科（2454）", ["2330", "2454"], ["台積電", "2330", "聯發科", "2454"]),
            ("2454 目標價上調", ["2454"], ["聯發科", "2454"]),
            ("2454 股價與股利政策", ["2454"], ["聯發科", "2454"]),
            ("2454 部位調整與支撐位", ["2454"], ["聯發科", "2454"]),
            ("2454 手機晶片展望", ["2454"], ["聯發科", "2454"]),
            ("2454 元大研究報告", ["2454"], ["聯發科", "2454"]),
            ("2454 元大投顧看法", ["2454"], ["聯發科", "2454"]),
            ("2454 元大證券目標價", ["2454"], ["聯發科", "2454"]),
            ("2454 元大評等", ["2454"], ["聯發科", "2454"]),
            ("2454 元大", ["2454"], ["聯發科", "2454"]),
            ("2454 元富投顧", ["2454"], ["聯發科", "2454"]),
            ("2454 元月營收", ["2454"], ["聯發科", "2454"]),
            ("比較 2330 與 2454 營收", ["2330", "2454"], ["台積電", "2330", "聯發科", "2454"]),
            ("2330 萬海比較", ["2330", "2615"], ["台積電", "2330", "萬海", "2615"]),
        ):
            with self.subTest(positive=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

    def test_short_name_prefix_with_explicit_different_code_suppressed_while_comparisons_preserved(self):
        for text, subj_underlyings, expected_codes, expected_terms in (
            ("長榮航（2618）客運量與票價展望", ("2618",), ["2618"], ["2618"]),
            ("長榮航（2618）客運量提升，長榮航票價展望", (), ["2618"], ["2618"]),
            ("2618.TW 長榮航客運量與票價展望", ("2618",), ["2618"], ["2618"]),
            ("2618.TW 長榮航客運量與票價展望", (), ["2618"], ["2618"]),
            ("TWSE:2618 長榮航客運量與票價展望", (), ["2618"], ["2618"]),
            ("（2618）長榮航客運量與票價展望", (), ["2618"], ["2618"]),
            ("2618 長榮航客運量與票價展望", (), ["2618"], ["2618"]),
            ("長榮航客運量與票價展望", ("2618",), ["2618"], ["2618"]),
            ("長榮航 2618 客運量與票價展望", (), ["2618"], ["2618"]),
            ("長榮航太（2645）訂單展望", (), ["2645"], ["2645"]),
            ("長榮鋼（2211）營收", (), ["2211"], ["2211"]),
            ("台塑化（6505）煉油利差", (), ["6505"], ["6505"]),
            ("台塑化煉油利差", ("6505",), ["6505"], ["6505"]),
            ("中鋼構（2013）鋼構接單", ("2013",), ["2013"], ["2013"]),
            ("中鋼構（2013）鋼構接單", (), ["2013"], ["2013"]),
            ("2013.TW 中鋼構鋼構接單", (), ["2013"], ["2013"]),
            ("（2013）中鋼構鋼構接單", (), ["2013"], ["2013"]),
            ("中鋼構鋼構接單", ("2013",), ["2013"], ["2013"]),
            ("富邦金乙特（2881B）殖利率", (), ["2881B"], ["2881B"]),
            ("宏碁遊戲-創（6908）財報", (), ["6908"], ["6908"]),
            ("長榮航 2618.TW 展望", (), ["2618"], ["2618"]),
            ("長榮航 TWSE:2618 展望", (), ["2618"], ["2618"]),
            ("統一台灣高息動能（00939）配息", (), ["00939"], ["00939"]),
        ):
            with self.subTest(suppressed=text, subj_underlyings=subj_underlyings):
                run = Run(
                    subj("consult", "MT-2", underlyings=subj_underlyings, question=text),
                    pool_members=(),
                    instruments=(),
                )
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

        for text in ("長榮航客運量與票價展望", "中鋼構鋼構接單", "長榮航（2026）展望"):
            with self.subTest(empty_prefix_no_question=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(run.search, [])
                self.assertEqual(run.evidence["status"], "empty")
                self.assertEqual(run.evidence["reason"], "no_question")
                self.assertEqual(run.evidence["question"]["underlyings"], [])

        for text, subj_underlyings, expected_codes, expected_terms in (
            ("長榮（2603）貨櫃運價展望", (), ["2603"], ["長榮", "2603"]),
            ("比較長榮與長榮航（2618）", (), ["2603", "2618"], ["長榮", "2603", "2618"]),
            ("比較長榮與長榮航", ("2618",), ["2618", "2603"], ["2618", "長榮", "2603"]),
            ("比較 2618 長榮航與長榮", (), ["2618", "2603"], ["2618", "長榮", "2603"]),
            ("比較長榮與 2618.TW 長榮航", (), ["2603", "2618"], ["長榮", "2603", "2618"]),
            ("長榮航 2618 與長榮比較", (), ["2618", "2603"], ["2618", "長榮", "2603"]),
            ("長榮（2603）與長榮航（2618）比較", (), ["2603", "2618"], ["長榮", "2603", "2618"]),
            ("長榮航（2618）與長榮比較", (), ["2618", "2603"], ["2618", "長榮", "2603"]),
            (
                "比較長榮、長榮航（2618）與陽明（2609）",
                (),
                ["2603", "2618", "2609"],
                ["長榮", "2603", "2618", "陽明", "2609"],
            ),
            ("台塑與台塑化（6505）利差比較", (), ["1301", "6505"], ["台塑", "1301", "6505"]),
            ("台積電（2026）展望", (), ["2330"], ["台積電", "2330"]),
            ("台積電法說（2026）展望", (), ["2330"], ["台積電", "2330"]),
            ("0050 台積電權重調整", (), ["0050", "2330"], ["0050", "台積電", "2330"]),
        ):
            with self.subTest(preserved=text):
                run = Run(
                    subj("consult", "MT-2", underlyings=subj_underlyings, question=text),
                    pool_members=(),
                    instruments=(),
                )
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

    def test_year_parens_preserve_20xx_companies_and_range_or_paren_amounts_and_full_code_spans(self):
        # Issue 1: probable years must not override 20xx companies in either direction, while 中鋼構 (2013) is kept.
        for text, subj_underlyings, expected_codes, expected_terms in (
            ("中鋼年報（2026）", (), ["2002"], ["中鋼", "2002"]),
            ("（2026）中鋼年報", (), ["2002"], ["中鋼", "2002"]),
            ("中鋼年報（2013）", (), ["2002"], ["中鋼", "2002"]),
            ("（2013）中鋼年報", (), ["2002"], ["中鋼", "2002"]),
            ("中鋼（2026）展望", (), ["2002"], ["中鋼", "2002"]),
            ("（2026）中鋼展望", (), ["2002"], ["中鋼", "2002"]),
            ("中鋼（2002）年報（2026）", (), ["2002"], ["中鋼", "2002"]),
            ("中鋼構（2013）鋼構接單", (), ["2013"], ["2013"]),
            ("（2013）中鋼構鋼構接單", (), ["2013"], ["2013"]),
            ("2013.TW 中鋼構鋼構接單", (), ["2013"], ["2013"]),
            ("中鋼構 2013 鋼構接單", (), ["2013"], ["2013"]),
            ("比較中鋼與中鋼構（2013）", (), ["2002", "2013"], ["中鋼", "2002", "2013"]),
        ):
            with self.subTest(issue1_pos=text):
                run = Run(
                    subj("consult", "MT-2", underlyings=subj_underlyings, question=text),
                    pool_members=(),
                    instruments=(),
                )
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

        for text in ("中鋼構（2026）展望", "（2026）中鋼構展望", "中鋼構 2013 年報"):
            with self.subTest(issue1_neg=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(run.search, [])
                self.assertEqual(run.evidence["status"], "empty")
                self.assertEqual(run.evidence["reason"], "no_question")
                self.assertEqual(run.evidence["question"]["underlyings"], [])

        # Issue 2: monetary/quantity ranges and parenthetical amounts excluded on bare and paren paths alike.
        for text in (
            "台積電目標價由 2317 調升至 2454 元",
            "台積電目標價從 2317 上修到 2454 元",
            "台積電目標價區間 2317–2454 元",
            "台積電目標價（2454）元",
            "台積電目標價（2317–2454）元",
            "台積電目標價由（2317）調升至（2454）元",
            "台積電（2454）元",
            "台積電目標價（1500）元",
            "台積電目標價 NT$ 2317–2454",
        ):
            with self.subTest(issue2_neg=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], ["2330"])
                self.assertEqual(run.search[0]["keyword_terms"], ["台積電", "2330"])

        for text, expected_codes, expected_terms in (
            ("2317 目標價調升至 2454 元", ["2317"], ["鴻海", "2317"]),
            ("2330 調升至 1500 元", ["2330"], ["台積電", "2330"]),
            ("聯發科（2454）元大研究報告", ["2454"], ["聯發科", "2454"]),
            ("比較台積電與聯發科（2454）", ["2330", "2454"], ["台積電", "2330", "聯發科", "2454"]),
        ):
            with self.subTest(issue2_pos=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

        # Issue 3: greedy tail must never slice inside an adjacent ticker span.
        for text, expected_codes, expected_terms in (
            ("富邦金006208.TW配息", ["2881", "006208"], ["富邦金", "2881", "006208"]),
            ("國泰金00878.TW", ["2882", "00878"], ["國泰金", "2882", "00878"]),
            ("國泰金00878.TW配息", ["2882", "00878"], ["國泰金", "2882", "00878"]),
            ("統一台灣高息動能00939.TW配息", ["00939"], ["00939"]),
            ("長榮航2618.TW展望", ["2618"], ["2618"]),
        ):
            with self.subTest(issue3=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

    def test_headcount_price_context_and_zh_surface_variants(self):
        # Headcount and price-context negatives: must only keep the subject company (台積電/2330).
        for text in (
            "台積電擴廠徵才 2454 人",
            "台積電徵才 8000 人",
            "台積電今年新增 2454 名員工",
            "台積電招募 2454 位工程師",
            "台積電徵才（2454）人",
            "台積電徵才 2317–2454 人",
            "台積電員工人數 2454",
            "台積電目標價由 2317 上漲至 2454 元",
            "台積電目標價由 2317 上漲至 2454",
            "台積電目標價為 2454",
            "台積電目標價 2454",
            "台積電目標價（2454）",
            "台積電目標價區間 2317–2454",
            "台積電股價跌破 2317",
            "台積電目標價上看 2454",
            "台積電營收為 2454",
        ):
            with self.subTest(neg_tsmc_only=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], ["2330"])
                self.assertEqual(run.search[0]["keyword_terms"], ["台積電", "2330"])

        # Positives and non-collisions: genuine codes and comparisons stay intact.
        for text, expected_codes, expected_terms in (
            ("2454 徵才 8000 人", ["2454"], ["聯發科", "2454"]),
            ("2454 人工智慧晶片展望", ["2454"], ["聯發科", "2454"]),
            ("2454 名列買超前十", ["2454"], ["聯發科", "2454"]),
            ("2454 位階偏低", ["2454"], ["聯發科", "2454"]),
            ("台積電徵才 2454 人與鴻海比較", ["2330", "2317"], ["台積電", "2330", "鴻海", "2317"]),
            ("2317 目標價由 180 上漲至 2454 元", ["2317"], ["鴻海", "2317"]),
            ("2317 目標價為 2454", ["2317"], ["鴻海", "2317"]),
            ("2330 目標價 1500、2454 目標價 1800", ["2330", "2454"], ["台積電", "2330", "聯發科", "2454"]),
            ("比較台積電股價與 2454 股價", ["2330", "2454"], ["台積電", "2330", "聯發科", "2454"]),
            ("比較台積電與聯發科（2454）", ["2330", "2454"], ["台積電", "2330", "聯發科", "2454"]),
            ("標的改為 2454", ["2454"], ["聯發科", "2454"]),
            ("法說與營收 2454", ["2454"], ["聯發科", "2454"]),
        ):
            with self.subTest(pos=text):
                run = Run(subj("consult", "MT-2", question=text), pool_members=(), instruments=())
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)

        # Traditional Chinese surface spelling (臺 vs 台) preserved only when actually present, within cap 8.
        for text, subj_underlyings, expected_codes, expected_terms in (
            ("臺積電展望", (), ["2330"], ["臺積電", "2330", "台積電"]),
            ("臺達電法說", (), ["2308"], ["臺達電", "2308", "台達電"]),
            ("", ("臺積電",), ["2330"], ["臺積電", "2330", "台積電"]),
            (
                "比較臺積電、臺達電、臺塑與臺化",
                (),
                ["2330", "2308", "1301", "1326"],
                ["臺積電", "2330", "臺達電", "2308", "臺塑", "1301", "臺化", "1326"],
            ),
            ("臺積電擴廠徵才 2454 人", (), ["2330"], ["臺積電", "2330", "台積電"]),
            ("臺塑化（6505）煉油利差", (), ["6505"], ["6505"]),
            ("台積電展望", (), ["2330"], ["台積電", "2330"]),
        ):
            with self.subTest(zh_surface=text, subj_underlyings=subj_underlyings):
                run = Run(
                    subj("consult", "MT-2", underlyings=subj_underlyings, question=text),
                    pool_members=(),
                    instruments=(),
                )
                self.assertEqual(len(run.search), 1)
                self.assertEqual(run.evidence["question"]["underlyings"], expected_codes)
                self.assertEqual(run.search[0]["keyword_terms"], expected_terms)
                self.assertLessEqual(len(run.search[0]["keyword_terms"]), 8)


if __name__ == "__main__":
    unittest.main()
