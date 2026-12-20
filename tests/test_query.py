"""无模型、只读查询协议回归；测试数据只在内存建立。"""
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skill" / "statute-compare" / "scripts" / "query.py"
SPEC = importlib.util.spec_from_file_location("statute_query", SCRIPT)
query = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(query)
from common import SCHEMA, sha256  # noqa: E402

SQL_CONNECT = sqlite3.connect
QUESTIONS = (
    ("q6", "公司向股东分配利润之前，是否必须先弥补亏损并提取公积金？",
     ["公积金", "利润分配", "弥补亏损", "法定公积金"]),
    ("q10", "公司的住所必须设在哪里？", ["住所", "主要办事机构"]),
    ("q60", "发明专利保护多少年？从申请日还是从授权日起算？", ["发明专利权的期限", "二十年"]),
    ("q64", "注册商标的有效期是几年？期满后能否申请续展？", ["有效期", "续展"]),
)
BODIES = {
    "q6": "公司向股东分配利润之前，应当先弥补亏损并提取法定公积金。",
    "q10": "公司的住所应当登记为其主要办事机构所在地。",
    "q60": "发明专利权的期限为二十年，自申请日起计算。",
    "q64": "注册商标的有效期为十年，期满后可以申请续展。",
}


def fixture():
    conn = SQL_CONNECT(":memory:")
    conn.executescript(SCHEMA)
    conn.execute("ALTER TABLE question ADD COLUMN in_terms TEXT NOT NULL DEFAULT '[]'")
    for qid, text, terms in QUESTIONS:
        encoded = json.dumps(terms, ensure_ascii=False)
        conn.execute("INSERT INTO question VALUES (?, ?, ?, ?, '[]', '[]', ?)",
                     (qid, text, encoded, encoded, encoded))
    for code in ("cn", "vn", "in"):
        conn.execute("INSERT INTO instrument VALUES (?, ?, ?, 'zh', '', '法律', ?, ?, ?)",
                     (code + "-law", code, "可信法律名称", "库内版本标签", "官方来源待核验", "未收录历史版本"))
        for number, (qid, body) in enumerate(BODIES.items(), 1):
            pid = code + "-" + qid
            conn.execute("INSERT INTO provision VALUES (?, ?, ?, ?, '', '', ?, ?)",
                         (pid, code + "-law", number, f"第{number}条", body, sha256(body)))
            conn.execute("INSERT INTO finding (question_id, jurisdiction, provision_id, quote, quote_start, "
                         "quote_end, gloss_zh, status) VALUES (?, ?, ?, ?, 0, ?, '', 'draft')",
                         (qid, code, pid, body, len(body)))
    conn.commit()
    conn.execute("PRAGMA query_only=ON")
    return conn


class LiteralTest(unittest.TestCase):
    def setUp(self):
        query._literal_tree.cache_clear()
        self.addCleanup(query._literal_tree.cache_clear)

    def test_same_source_is_parsed_once_for_all_names_and_queries(self):
        source = "QUESTION_TITLE = {'q60': '发明专利期限'}\nLAW_FACE = {'cn-law': '法律'}\n"
        conn = fixture()
        self.addCleanup(conn.close)
        with mock.patch.object(Path, "read_text", return_value=source) as read, \
                mock.patch.object(query.ast, "parse", wraps=query.ast.parse) as parse:
            self.assertEqual(query.literal("QUESTION_TITLE"), {"q60": "发明专利期限"})
            self.assertEqual(query.literal("LAW_FACE"), {"cn-law": "法律"})
            first = query.run_query(question_id="q60", sides=["cn"], conn=conn, include_cases=False)
            second = query.run_query(question_id="q60", sides=["cn"], conn=conn, include_cases=False)
            self.assertEqual(first, second)
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(read.call_count, 6)
            self.assertTrue(all(call.kwargs == {"encoding": "utf-8"} for call in read.call_args_list))

    def test_source_content_change_invalidates_without_metadata_checks(self):
        before = "QUESTION_TITLE = {'q60': '甲'}\nLAW_FACE = {'cn-law': '甲法'}\n"
        after = before.replace("甲", "乙")
        self.assertEqual(len(before), len(after))
        current = [before]
        with mock.patch.object(Path, "read_text", side_effect=lambda **kwargs: current[0]), \
                mock.patch.object(Path, "stat", side_effect=AssertionError("不能依赖文件元数据")), \
                mock.patch.object(query.ast, "parse", wraps=query.ast.parse) as parse:
            self.assertEqual(query.literal("QUESTION_TITLE"), {"q60": "甲"})
            self.assertEqual(query.literal("LAW_FACE"), {"cn-law": "甲法"})
            current[0] = after
            self.assertEqual(query.literal("QUESTION_TITLE"), {"q60": "乙"})
            self.assertEqual(query.literal("LAW_FACE"), {"cn-law": "乙法"})
            self.assertEqual(parse.call_count, 2)

    def test_cache_is_bounded_and_literal_values_are_fresh(self):
        source = "QUESTION_TITLE = {'q60': ['原值']}\nLAW_FACE = {}\n"
        with mock.patch.object(Path, "read_text", return_value=source):
            value = query.literal("QUESTION_TITLE")
            value["q60"].append("改动")
            self.assertEqual(query.literal("QUESTION_TITLE"), {"q60": ["原值"]})
        limit = query._literal_tree.cache_info().maxsize
        self.assertLessEqual(limit, 4)
        for index in range(limit + 2):
            with mock.patch.object(Path, "read_text", return_value=f"VALUE = {index}\n"):
                self.assertEqual(query.literal("VALUE"), index)
        self.assertEqual(query._literal_tree.cache_info().currsize, limit)

    def test_literal_preserves_first_assignment_missing_and_parse_errors(self):
        source = "import ignored\nVALUE = ALIAS = {'a': 1}\nVALUE = {'a': 2}\nDYNAMIC = ignored()\n"
        with mock.patch.object(Path, "read_text", return_value=source), \
                mock.patch.object(query.ast, "parse", wraps=query.ast.parse) as parse:
            self.assertEqual(query.literal("VALUE"), {"a": 1})
            self.assertEqual(query.literal("ALIAS"), {"a": 1})
            with self.assertRaisesRegex(ValueError, "viewer.py 里没有 MISSING"):
                query.literal("MISSING")
            with self.assertRaises(ValueError):
                query.literal("DYNAMIC")
            self.assertEqual(parse.call_count, 1)
        with mock.patch.object(Path, "read_text", return_value="VALUE = ["):
            with self.assertRaises(SyntaxError):
                query.literal("VALUE")
        with mock.patch.object(Path, "read_text", side_effect=FileNotFoundError("missing")):
            with self.assertRaises(FileNotFoundError):
                query.literal("VALUE")

    def test_source_update_refreshes_public_metadata_and_invalidates_cursor(self):
        before = "QUESTION_TITLE = {'q60': '甲'}\nLAW_FACE = {'cn-law': '甲法', 'vn-law': '甲法'}\n"
        current = [before]
        conn = fixture()
        self.addCleanup(conn.close)
        kwargs = {"question_id": "q60", "sides": ["cn", "vn"], "conn": conn,
                  "include_cases": False, "max_hits": 1}
        with mock.patch.object(Path, "read_text", side_effect=lambda **kwargs: current[0]), \
                mock.patch.object(query.ast, "parse", wraps=query.ast.parse) as parse:
            first = query.run_query(**kwargs)
            self.assertEqual(first["questions"][0]["title"], "甲")
            self.assertEqual(first["hits"][0]["instrument"], "甲法")
            cursor = first["pagination"]["next_cursor"]
            self.assertTrue(cursor)
            current[0] = before.replace("甲", "乙")
            with self.assertRaisesRegex(ValueError, "来源已变化"):
                query.run_query(**kwargs, cursor=cursor)
            fresh = query.run_query(**kwargs)
            self.assertEqual(fresh["questions"][0]["title"], "乙")
            self.assertEqual(fresh["hits"][0]["instrument"], "乙法")
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)

    def test_questions_remains_compatible_with_single_argument_literal_mock(self):
        conn = fixture()
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        values = {"QUESTION_TITLE": {"q60": "兼容标题"}, "LAW_FACE": {"cn-law": "兼容法律"}}
        with mock.patch.object(query, "literal", side_effect=lambda name: values[name]) as literal:
            rows, faces = query.questions(conn)
        self.assertEqual(next(row for row in rows if row["id"] == "q60")["title"], "兼容标题")
        self.assertEqual(faces, values["LAW_FACE"])
        self.assertEqual(literal.call_args_list, [mock.call("QUESTION_TITLE"), mock.call("LAW_FACE")])


class QueryTest(unittest.TestCase):
    def test_comparison_words_never_select_income_tax_for_patent_protection(self):
        self.add_topic("q84", "企业所得税是否区分居民企业和非居民企业？两类企业的纳税义务有什么不同？",
                       ["居民企业", "纳税义务"], "居民企业应当就企业所得缴纳企业所得税。")
        self.add_topic("q139", "企业与关联方的交易不符合独立交易原则的，税务机关能否调整其应纳税所得额？", [],
                       "关联交易的转让定价需要核对。")
        self.conn.row_factory = sqlite3.Row
        rows, _ = query.questions(self.conn)
        for text in ("中美两国的企业对于专利的保护有什么不同啊？？",
                     "中美两国的企业对于专利的保护有什么差异啊？？",
                     "中美两国的企业对于专利的保护有何异同？",
                     "请问有什么不同？", "比较一下异同和差异？", "对比有什么区别？"):
            with self.subTest(text=text):
                self.assertEqual(query.rank(text, rows, None)[0], [])
                result = self.run_query(text)
                self.assertEqual(result["questions"], [])
                self.assertEqual(result["hits"], [])
                self.assertEqual(result["request"]["question"], text)
                self.assert_spans(result)
                if text.startswith("中美"):
                    self.assertEqual(result["scope"]["requested"], ["cn", "us"])
                    self.assertEqual(result["scope"]["resolved"], ["cn"])
                    self.assertEqual(result["scope"]["unsupported"], ["us"])

    def test_catalog_variants_keep_the_whole_question_without_broadening_topics(self):
        dividends = "公司向股东分配利润，必须先满足哪些条件？"
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE question SET text=? WHERE id='q6'", (dividends,))
        self.add_topic("q109", "外国投资者能否取得土地所有权？", [])
        self.conn.row_factory = sqlite3.Row
        rows, _ = query.questions(self.conn)
        for text, qid in ((dividends, "q6"), ("请问，" + dividends, "q6"),
                          ("外国投资者能不能取得土地所有权？", "q109")):
            with self.subTest(text=text):
                self.assertEqual([r["id"] for r in query.rank(text, rows, None)[0]], [qid])
                result = self.run_query(text)
                self.assert_spans(result)
                self.assertEqual([i["question_ids"] for i in result["intents"]], [[qid]])
        for text in ("股东能不能分红？", "外国投资者能不能续租土地？"):
            self.assertEqual(query.rank(text, rows, None)[0], [])

    def test_comparison_only_terms_are_not_rare_topic_credits(self):
        for word in ("不同", "异同", "差异", "区别", "差别", "不同之处", "不同点", "不一样",
                     "相同", "相似", "比较", "对比", "对照", "请问", "有何"):
            rows = [{"id": "q84", "title": "企业所得税", "text": "纳税人分类", "terms": [word]}]
            with self.subTest(word=word):
                self.assertEqual(query.rank(word, rows, None)[0], [])
                self.assertEqual(query.rank("请问有何" + word + "啊？？", rows, None)[0], [])
        self.assertEqual([row["id"] for row in query.rank("企业所得税", rows, None)[0]], ["q84"])
        self.assertEqual([row["id"] for row in query.rank("不同", rows, "q84")[0]], ["q84"])

    def test_comparison_phrases_preserve_subject_action_and_intent_scope(self):
        self.add_natural_topics()
        for word in ("不同", "异同", "差异", "区别"):
            text = f"中国股东会和董事会各管什么，有何{word}？越南股东能看公司账本吗？"
            with self.subTest(word=word):
                result = self.run_query(text)
                self.assertEqual([row["id"] for row in result["questions"]], ["q5", "q14"])
                self.assertEqual(result["intents"][0]["question_ids"], ["q5"])
                self.assertEqual(result["intents"][0]["jurisdictions"], ["cn"])
                self.assertEqual(result["intents"][-1]["question_ids"], ["q14"])
                self.assertEqual(result["intents"][-1]["jurisdictions"], ["vn"])
                self.assert_spans(result)

    def test_subsidiary_label_does_not_imply_parent_debt_responsibility(self):
        rows = [{"id": "q25", "title": "母公司对子公司债务的责任", "text": "母公司对子公司债务承担什么责任？",
                 "terms": ["母公司", "子公司", "债务责任"]}]
        for text in ("越南子公司事项的内部决策权限", "越南子公司事项的内部决策权限、股东表决",
                     "越南子公司的股东会表决机制", "中国子公司要设几个董事", "中国母公司的办公地址在哪儿"):
            with self.subTest(text=text):
                self.assertEqual(query.rank(text, rows, None)[0], [])
        for text in ("母公司对子公司债务的责任", "中国母公司对子公司债务要承担责任吗？",
                     "越南母公司要替子公司偿还欠款吗？"):
            with self.subTest(text=text):
                self.assertEqual([row["id"] for row in query.rank(text, rows, None)[0]], ["q25"])
        self.assertEqual([row["id"] for row in query.rank("越南子公司事项的内部决策权限", rows, "q25")[0]], ["q25"])

    def test_case_public_preserves_material_limits(self):
        row = {"id": "case-1", "jurisdiction": "au", "origin": "open-data", "category_zh": "公司与商法",
               "case_number": "A1", "title": "案例", "decided": "", "summary": "<p>甲&amp;乙</p>",
               "full_text": "澳大利亚联邦法院公开的裁判要旨。\n材料…", "citations": "https://example.test/source"}
        result = query.case_public(row)
        self.assertEqual(result["summary"], "甲&乙")
        self.assertEqual(result["material_type"], "catchwords")
        self.assertEqual(result["body_sha256"], sha256(row["full_text"]))
        self.assertEqual(result["source_review"], "not_checked")
        self.assertEqual(result["status"], "draft")

    def test_pack_hit_quarantines_known_cross_law_targets(self):
        conn = mock.Mock()
        conn.execute.return_value = [{"dst_id": "vn-enterprise-35", "snippet": "Điều 35"}]
        row = {"provision_id": "vn-enterprise-217", "body": "83/2015/QH13 Điều 35", "id": 1,
               "instrument_id": "vn-enterprise", "title": "企业法", "number": 217, "number_label": "Điều 217",
               "status": "draft", "body_sha256": "hash", "in_force_label": "版本待审",
               "in_force_source": "待回源", "limitation": "待核实"}
        result = query.pack_hit(conn, row, "q17", "vn", {}, row["body"], 0, len(row["body"]))
        self.assertEqual(result["cites"], [])

    def setUp(self):
        self.conn = fixture()

    def tearDown(self):
        self.conn.close()

    def run_query(self, text="", **kwargs):
        return query.run_query(text, conn=self.conn, include_cases=False, **kwargs)

    def assert_spans(self, result):
        original = result["request"]["question"]
        for intent in result["intents"]:
            self.assertEqual(original[intent["start"]:intent["end"]], intent["text"])
        for gap in result["gaps"]:
            self.assertEqual(original[gap["start"]:gap["end"]], gap["text"])

    def test_contract_and_original_request(self):
        text = "  中国发明专利保护多少年？\n"
        result = self.run_query(text, sides=["cn"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["outcome"], "materials_available")
        self.assertEqual(result["request"], {"question": text, "id": "", "sides": ["cn"], "accepted_only": False,
                                             "include_cases": False, "max_hits": 50, "byte_budget": 65536, "cursor": ""})
        self.assertTrue({"questions", "hits", "gaps", "cases", "trace", "message", "intents", "scope"} <= result.keys())
        self.assertEqual(set(result["scope"]), {"requested", "resolved", "unsupported", "excluded", "conflicts"})
        self.assert_spans(result)

    def test_long_question_at_start_middle_end_and_boundary(self):
        short = "发明专利保护多少年？"
        expected = self.run_query(short, sides=["cn"])
        for position in (0, 1, 2):
            for length in (299, 300, 301, 320, 1000):
                background = "背景说明" + "详" * (length - 5) + "。"
                text = (short + background if position == 0 else
                        background + short if position == 2 else background + short + background)
                with self.subTest(position=position, length=length):
                    result = self.run_query(text, sides=["cn"])
                    self.assertEqual(result["questions"], expected["questions"])
                    self.assertEqual(result["hits"], expected["hits"])
                    self.assertEqual(result["outcome"], expected["outcome"])
                    self.assertEqual(result["request"]["question"], text)
                    self.assert_spans(result)
        result = self.run_query("背景说明。" * 64 + short, sides=["cn"])
        self.assertEqual(result["questions"], expected["questions"])
        self.assertEqual(result["outcome"], "materials_available")

    def test_three_intents_and_connectives(self):
        for text in ("发明专利期限？商标有效期？公司住所？",
                     "发明专利期限、商标有效期、公司住所",
                     "发明专利保护多少年和商标有效期以及公司住所？"):
            with self.subTest(text=text):
                result = self.run_query(text, sides=["cn"])
                self.assertEqual({row["id"] for row in result["questions"]}, {"q60", "q64", "q10"})
                self.assertEqual(result["outcome"], "materials_available")
                self.assertEqual(len(result["intents"]), 3)
                self.assert_spans(result)

    def test_weak_intent_not_suppressed(self):
        text = "公司分配利润之前如何弥补亏损提取公积金和法定公积金？公司住所？"
        result = self.run_query(text, sides=["cn"])
        self.assertEqual({row["id"] for row in result["questions"]}, {"q6", "q10"})
        self.assertEqual(result["intents"][-1]["question_ids"], ["q10"])
        self.assertEqual(result["outcome"], "materials_available")

    def test_excluded_topic_not_queried(self):
        text = "不要讨论注册商标的有效期与续展，只回答发明专利保护多少年？"
        result = self.run_query(text, sides=["cn"])
        self.assertEqual([row["id"] for row in result["questions"]], ["q60"])
        self.assertEqual(result["intents"][0]["status"], "excluded")
        self.assertEqual(result["intents"][0]["question_ids"], [])
        self.assertEqual(result["outcome"], "materials_available")
        self.assert_spans(result)

    def test_synonyms_do_not_rewrite_request(self):
        for text, qid in (("一项技术获得发明授权后，独占权益能够维持多久？", "q60"),
                          ("公司注册地址？", "q10"), ("公司利润分配之前如何提取公积金？", "q6")):
            result = self.run_query(text, sides=["cn"])
            self.assertEqual([row["id"] for row in result["questions"]], [qid])
            self.assertEqual(result["request"]["question"], text)
            self.assert_spans(result)

    def test_us_never_falls_back(self):
        for text in ("美国发明专利保护多少年？", "United States 发明专利期限？"):
            result = self.run_query(text)
            self.assertEqual(result["outcome"], "unsupported_scope")
            self.assertEqual(result["scope"]["resolved"], [])
            self.assertEqual(result["scope"]["unsupported"], ["us"])
            self.assertEqual(result["hits"], [])
            self.assertTrue(any(gap["kind"] == "unsupported_scope" for gap in result["gaps"]))

    def test_china_us_and_short_compound(self):
        for text in ("中国和美国的发明专利保护多少年？", "中美发明专利期限？"):
            result = self.run_query(text)
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(result["scope"]["requested"], ["cn", "us"])
            self.assertEqual(result["scope"]["resolved"], ["cn"])
            self.assertEqual(result["scope"]["unsupported"], ["us"])
            self.assertEqual({hit["jurisdiction"] for hit in result["hits"]}, {"cn"})

    def test_longest_country_name_and_all_21_aliases(self):
        for name in ("印度尼西亚", "印尼", "Indonesia"):
            result = self.run_query(name + "发明专利期限？")
            self.assertEqual(result["scope"]["requested"], ["id"])
            self.assertEqual(result["scope"]["resolved"], [])
            self.assertEqual(result["outcome"], "unsupported_scope")
        self.assertEqual(len(query.ALIASES), 21)
        for code, names in query.ALIASES:
            for name in names:
                with self.subTest(code=code, name=name):
                    self.assertEqual(query.sides_in(name), [code])

    def test_country_negation(self):
        result = self.run_query("不是韩国，只问中国发明专利期限？")
        self.assertEqual(result["scope"]["excluded"], ["kr"])
        self.assertEqual(result["scope"]["resolved"], ["cn"])
        self.assertEqual(result["outcome"], "materials_available")
        result = self.run_query("不要比较中国和韩国，只问越南公司住所？")
        self.assertEqual(set(result["scope"]["excluded"]), {"cn", "kr"})
        self.assertEqual(result["scope"]["resolved"], ["vn"])
        self.assertEqual(result["outcome"], "materials_available")

    def test_explicit_unsupported_and_invalid_sides(self):
        result = self.run_query("发明专利期限？", sides=["us"])
        self.assertEqual(result["outcome"], "unsupported_scope")
        self.assertEqual(result["hits"], [])
        self.assertEqual(query.parse_sides(["中国,vn", "cn"]), ["cn", "vn"])
        for value in (["xx"], [""], [1], 3, {}, "cn,,vn"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_query("公司住所？", sides=value)

    def test_parameter_conflicts_are_visible(self):
        result = self.run_query("美国发明专利期限？", sides=["cn"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual(result["scope"]["resolved"], ["cn"])
        self.assertEqual(result["scope"]["unsupported"], ["us"])
        self.assertEqual(result["scope"]["conflicts"][0]["parameter"], "sides")
        result = self.run_query("不是韩国，只问中国公司住所？", sides=["kr"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertTrue(result["scope"]["conflicts"])
        result = self.run_query("发明专利期限？", question_id="q64", sides=["cn"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual([row["id"] for row in result["questions"]], ["q64"])
        self.assertEqual(result["intents"][0]["status"], "needs_clarification")
        self.assertEqual(result["intents"][0]["question_ids"], [])
        self.assertEqual(result["gaps"][0]["kind"], "needs_clarification")

    def test_partial_id_does_not_hide_other_intents(self):
        result = self.run_query("发明专利期限？公司住所？", question_id="q60", sides=["cn"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual(result["intents"][1]["status"], "needs_clarification")
        self.assertTrue(any(gap["text"] == "公司住所" for gap in result["gaps"]))

    def test_each_unmatched_intent_reported(self):
        text = "发明专利保护多少年？离婚冷静期多久？火星签证多久？"
        result = self.run_query(text, sides=["cn"])
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual([intent["status"] for intent in result["intents"]], ["materials_available", "no_match", "no_match"])
        missed = [gap["text"] for gap in result["gaps"] if gap["kind"] == "unmatched_intent"]
        self.assertEqual(missed, ["离婚冷静期多久", "火星签证多久"])
        self.assert_spans(result)

    def test_unmatched_connected_intents_and_output_directions(self):
        for text in ("发明专利期限以及离婚冷静期多久？", "发明专利期限和火星签证多久？"):
            result = self.run_query(text, sides=["cn"])
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(len(result["intents"]), 2)
            self.assertEqual(result["intents"][1]["status"], "no_match")
            self.assertTrue(any(gap["kind"] == "unmatched_intent" for gap in result["gaps"]))
            self.assert_spans(result)
        result = self.run_query("请查询火星签证和离婚冷静期。", sides=["cn"])
        self.assertEqual(len(result["intents"]), 2)
        self.assertEqual(len(result["gaps"]), 2)
        result = self.run_query("中国公司住所，请列出可核对的依据。", sides=["cn"])
        self.assertEqual(result["outcome"], "materials_available")

    def test_more_negative_country_forms(self):
        for cue in ("不用", "不需要", "无需", "排除", "不包括"):
            result = self.run_query(cue + "韩国，只问中国公司住所？")
            self.assertEqual(result["scope"]["resolved"], ["cn"])
            self.assertEqual(result["scope"]["excluded"], ["kr"])
            self.assertEqual(result["outcome"], "materials_available")

    def test_explicit_mixed_scope_reports_unsupported_for_each_intent(self):
        result = self.run_query("中国公司住所？商标有效期？", sides=["cn", "us"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual({gap["intent_index"] for gap in result["gaps"] if gap["jurisdiction"] == "us"}, {0, 1})

    def test_no_match_and_only_exclusions(self):
        result = self.run_query("火星签证多久？", sides=["cn"])
        self.assertEqual(result["outcome"], "no_match")
        self.assertEqual(result["hits"], [])
        self.assertTrue(result["gaps"])
        self.assertEqual(self.run_query("不要讨论商标有效期", sides=["cn"])["outcome"], "needs_clarification")

    def test_each_intent_uses_its_actual_country(self):
        result = self.run_query("中国公司住所？印度发明专利期限？")
        self.assertEqual({(hit["question_id"], hit["jurisdiction"]) for hit in result["hits"]},
                         {("q10", "cn"), ("q60", "in")})
        result = self.run_query("中国公司住所？美国发明专利期限？")
        self.assertEqual(result["intents"][1]["status"], "unsupported_scope")
        self.assertFalse(any(hit["question_id"] == "q60" for hit in result["hits"]))

    def test_id_only_and_build_wiki_compatibility(self):
        result = self.run_query(question_id="q60", sides=["cn"])
        self.assertEqual(result["request"]["question"], "")
        self.assertEqual(result["intents"][0]["text"], "")
        self.assertEqual(result["outcome"], "materials_available")
        self.conn.row_factory = sqlite3.Row
        rows, faces = query.questions(self.conn)
        hits, gaps = query.collect(self.conn, rows, ["cn"], faces)
        self.assertEqual(len(hits), 4)
        self.assertEqual(gaps, [])
        self.assertIsInstance(query.literal("LAW_FACE"), dict)

    def test_exact_catalog_question_preserves_punctuation_without_swallowing_followups(self):
        text = '外国投资者租用土地，最长可以租多少年？'
        self.add_topic('q158', text, ['租用土地'], '外国投资者租用土地的期限由合同约定。')
        result = self.run_query('  ' + text + '  ', sides=['cn'])
        self.assert_spans(result)
        self.assertEqual([i['question_ids'] for i in result['intents']], [['q158']])
        self.assertEqual(result['intents'][0]['text'], text)
        extended = self.run_query(text + '火星签证多久？', sides=['cn'])
        self.assert_spans(extended)
        self.assertEqual(extended['intents'][-1]['status'], 'no_match')
        self.assertIn('火星签证', extended['intents'][-1]['text'])

    def test_new_topic_rephrasing_requires_the_actual_subject_and_question(self):
        for qid, text, terms in [('q4', '外国人或外国企业能否成为股东？是否需要事先批准，有没有持股比例限制？', ['外国投资者', '外商投资', '负面清单', '准入']),
                                 ('q27', '外国投资者能否把在当地赚得的利润汇出境外？', ['利润', '自由汇入', '人民币或者外汇']),
                                 ('q122', '数据电文在什么时间视为收到？', []),
                                 ('q102', '设立公司有没有最低注册资本（股本）要求？', []),
                                 ('q103', '公司最少要有几名董事？', []),
                                 ('q158', '外国投资者租用土地，最长可以租多少年？', [])]:
            self.add_topic(qid, text, terms, '待核对的条文原文。')
        for text, qid in [('中国公司董事会最少要几个人？', 'q103'),
                          ('设立公司最低注册资金是多少？', 'q102'),
                          ('外国投资者能否成为股东？', 'q4'),
                          ('外国投资者能把利润汇回母国吗？', 'q27'),
                          ('外资企业租地有多长时间？', 'q158'),
                          ('外国投资者在韩国租地最长多久？', 'q158'),
                          ('外国投资者在韩国和缅甸租土地，最长能租几年？', 'q158')]:
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assert_spans(result)
                self.assertEqual([i['question_ids'] for i in result['intents']], [[qid]])
        self.assertEqual(result['intents'][0]['jurisdictions'], ['kr', 'mm'])
        for text in ('股东退出公司时可以要求支付违约金吗？', '董事会决议至少需要几个人同意？',
                     '独立董事最少要几名？', '房屋租赁合同到期怎么续租？', '外国投资者租地的租金如何计算？',
                     '韩国外国投资者租地多久能续租？', '外国投资者', '外国投资者在韩国', '外国投资者能否续租土地？'):
            with self.subTest(text=text):
                self.assertEqual(self.run_query(text)['questions'], [])
        extra = self.run_query('外国投资者在韩国租地最长多久，火星签证需要多久？')
        self.assertEqual(extra['intents'][-1]['status'], 'no_match')
        self.assertIn('火星签证', extra['intents'][-1]['text'])

    def test_catalog_uses_current_titles_and_omits_retired_questions(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.executescript("CREATE TABLE qset_question(question_id TEXT, decision TEXT, title TEXT);"
                                "INSERT INTO qset_question VALUES ('q10','retire',NULL),('q60','new','新版专利期限');")
        self.conn.row_factory = sqlite3.Row
        rows, _ = query.questions(self.conn)
        titles = {r['id']: r['title'] for r in rows}
        self.assertNotIn('q10', titles)
        self.assertEqual(titles['q60'], '新版专利期限')
        self.assertIn('q64', titles)

    def test_unrelated_finding_is_excluded_even_when_keywords_match(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.executescript("CREATE TABLE qset_finding_check(finding_id INTEGER, verdict TEXT);"
                                "INSERT INTO qset_finding_check SELECT id,'unrelated' FROM finding WHERE provision_id='cn-q60';")
        result = self.run_query(question_id='q60', sides=['cn', 'vn'])
        self.assertEqual([hit['jurisdiction'] for hit in result['hits']], ['vn'])
        self.assertEqual(result['gaps'][0]['kind'], 'unrelated')

    def test_missing_terms_explain_why_a_located_quote_is_not_evidence(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE question SET vn_terms='[]' WHERE id='q60'")
        self.conn.commit()
        with mock.patch.object(query, 'title_tokens', return_value=[]):
            result = self.run_query(question_id='q60', sides=['vn'])
        self.assertEqual(result['hits'], [])
        self.assertEqual(result['gaps'][0]['kind'], 'missing_terms')
        self.assertIn('另行检索原文', result['gaps'][0]['sentence'])

    def test_accepted_only_filters_drafts(self):
        result = self.run_query("发明专利期限？", sides=["cn"], accepted_only=True)
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["outcome"], "no_match")
        self.assertEqual(result["gaps"][0]["kind"], "not_accepted")
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET status='accepted' WHERE jurisdiction='cn' AND question_id='q60'")
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        result = self.run_query("发明专利期限？", sides=["cn"], accepted_only=True)
        self.assertEqual(result["outcome"], "materials_available")
        self.assertEqual({hit["status"] for hit in result["hits"]}, {"accepted"})

    def test_body_hash_offsets_and_trusted_version_metadata(self):
        hit = self.run_query("发明专利期限？", sides=["cn"])["hits"][0]
        self.assertEqual(hit["body_sha256"], sha256(BODIES["q60"]))
        self.assertEqual(hit["limitation"], "未收录历史版本")
        self.assertEqual(hit["version"]["in_force_source"], "官方来源待核验")
        self.assertEqual(BODIES["q60"][hit["quote_start"]:hit["quote_end"]], hit["quote"])
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE provision SET body_sha256='forged' WHERE id='cn-q60'")
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        result = self.run_query("发明专利期限？", sides=["cn"])
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["gaps"][0]["kind"], "no_verified_quote")

    def test_repeated_quote_uses_saved_span_and_rejects_bad_offset(self):
        body = BODIES["q60"]
        self.conn.execute("PRAGMA query_only=OFF")
        repeated = body + "\n" + body
        self.conn.execute("UPDATE provision SET body=?, body_sha256=? WHERE id='cn-q60'", (repeated, sha256(repeated)))
        self.conn.execute("UPDATE finding SET quote_start=?,quote_end=? WHERE provision_id='cn-q60'",
                          (len(body) + 1, len(repeated)))
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        hit = self.run_query("发明专利期限？", sides=["cn"])["hits"][0]
        self.assertEqual(hit["quote_start"], len(body) + 1)
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET quote_start=1 WHERE provision_id='cn-q60'")
        self.conn.execute("PRAGMA query_only=ON")
        self.assertEqual(self.run_query("发明专利期限？", sides=["cn"])["hits"], [])

    def test_mismatched_jurisdiction_not_trusted(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET jurisdiction='kr' WHERE provision_id='cn-q60'")
        self.conn.execute("PRAGMA query_only=ON")
        self.assertEqual(self.run_query("发明专利期限？", sides=["kr"])["hits"], [])

    def test_cap_per_question_per_country_and_dedup(self):
        self.conn.execute("PRAGMA query_only=OFF")
        for qid in ("q60", "q64", "q10"):
            for number in range(10, 17):
                body = BODIES[qid] + str(number)
                pid = f"cn-{qid}-{number}"
                self.conn.execute("INSERT INTO provision VALUES (?, 'cn-law', ?, ?, '', '', ?, ?)",
                                  (pid, number, str(number), body, sha256(body)))
                self.conn.execute("INSERT INTO finding (question_id,jurisdiction,provision_id,quote,quote_start,"
                                  "quote_end,status) VALUES (?, 'cn', ?, ?, 0, ?, 'draft')",
                                  (qid, pid, body, len(body)))
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        result = self.run_query("发明专利期限？商标有效期？公司住所？公司住所？", sides=["cn"])
        counts = Counter((hit["question_id"], hit["jurisdiction"]) for hit in result["hits"])
        self.assertEqual(counts, {("q60", "cn"): 5, ("q64", "cn"): 5, ("q10", "cn"): 5})
        self.assertEqual(len({hit["finding_id"] for hit in result["hits"]}), 15)

    def add_topic(self, qid, text, terms, body=None):
        self.conn.execute("PRAGMA query_only=OFF")
        encoded = json.dumps(terms, ensure_ascii=False)
        self.conn.execute("INSERT INTO question VALUES (?, ?, ?, ?, '[]', '[]', ?)",
                          (qid, text, encoded, encoded, encoded))
        if body:
            pid = "cn-" + qid
            self.conn.execute("INSERT INTO provision VALUES (?, 'cn-law', 100, '第100条', '', '', ?, ?)",
                              (pid, body, sha256(body)))
            self.conn.execute("INSERT INTO finding (question_id,jurisdiction,provision_id,quote,quote_start,quote_end,status) "
                              "VALUES (?, 'cn', ?, ?, 0, ?, 'draft')", (qid, pid, body, len(body)))
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")

    def add_natural_topics(self):
        for qid, text, terms in (
            ("q5", "股东会和董事会分别有权决定哪些事项？", ["股东会", "董事会", "职权"]),
            ("q13", "股东把股权转让给他人，是否需要其他股东同意？其他股东有没有优先购买权？", ["股权转让", "优先购买权"]),
            ("q14", "股东能否查阅公司章程、股东名册和会计账簿？", ["查阅", "会计账簿"]),
            ("q15", "股东会通过决议，法律要求多少表决权同意？", ["表决权", "决议"]),
            ("q21", "谁有权代表公司对外签字？代表人超出权限签约的，后果由谁承担？", ["签字", "签约", "代表"]),
            ("q29", "有限责任公司的股东，是否只以认缴的出资额为限对公司债务承担责任？", ["认缴", "出资额"]),
            ("q99", "当事人能否请求法院撤销仲裁裁决？法院只能根据哪些法定事由撤销？", ["仲裁裁决", "撤销"]),
        ):
            self.add_topic(qid, text, terms, text.replace("？", "。"))

    def test_controlled_natural_paraphrases_require_subject_and_action(self):
        self.add_natural_topics()
        pairs = {
            "q5": ("中国和越南的股东会和董事会分别决定哪些事项？", "股东大会和董事会各管什么？", "董事会能做哪些决策？"),
            "q6": ("公司亏损没补完能分红吗？", "派息前要先留公积金吗？"),
            "q10": ("公司注册地址应当放在哪里？", "公司办公地点必须在哪儿？"),
            "q13": ("卖股份要其他股东点头吗？", "股权转让时谁能先买？", "我想把股份卖给外人，其他股东能先买吗？"),
            "q14": ("股东能看公司的账本吗？", "持股人能查看公司章程吗？", "股东有什么知情权？", "中越股东查阅权有什么差异？"),
            "q15": ("股东大会决议需要几成同意？", "股东会要多少票才能通过决议？"),
            "q21": ("谁能替公司签合同？", "公司代表越权签约由谁承担后果？"),
            "q29": ("股东是不是只赔认缴出资那么多？", "股东责任上限是出资额吗？"),
            "q60": ("发明专利能保几年？", "发明专利年限从申请日算吗？"),
            "q64": ("商标几年到期，还能续吗？", "商标注册后能用多少年？"),
            "q99": ("法院能撤掉仲裁结果吗？", "仲裁裁决要满足哪些条件才能撤销？"),
        }
        for qid, paraphrases in pairs.items():
            for text in paraphrases:
                with self.subTest(question=qid, text=text):
                    result = self.run_query(text, sides=["cn"])
                    self.assertEqual([row["id"] for row in result["questions"]], [qid])
                    self.assertEqual({hit["question_id"] for hit in result["hits"]}, {qid})
                    self.assertEqual(result["clarifications"], [])
                    self.assertEqual(result["request"]["question"], text)
                    self.assert_spans(result)

        self.assertEqual(query.natural_ids("背景说明" * 2500 + "公司股东"), [])
        self.assertEqual(query.natural_ids("背景说明" * 2500 + "股东能看公司的账本吗"), ["q14"])

    def test_annotated_question_texts_keep_compound_subject_action_context(self):
        self.add_natural_topics()
        rows = self.conn.execute("SELECT id,text FROM question").fetchall()
        for qid, text in rows:
            with self.subTest(question=qid):
                result = self.run_query(text, sides=["cn"])
                self.assertEqual([row["id"] for row in result["questions"]], [qid])
                self.assertEqual({hit["question_id"] for hit in result["hits"]}, {qid})
                self.assert_spans(result)

    def test_document_lists_keep_lookup_context_instead_of_matching_register_topic(self):
        self.add_natural_topics()
        self.add_topic("q48", "股东名册应记载哪些事项？", ["股东名册", "记载"],
                       "公司应当置备股东名册，记载股东姓名。")
        for text in ("中国、越南：股东能否查阅公司章程、股东名册和会计账簿？",
                     "股东能看公司章程，股东名册和会计账簿吗？"):
            with self.subTest(text=text):
                result = self.run_query(text, sides=None if "中国" in text else ["cn"])
                self.assertEqual([row["id"] for row in result["questions"]], ["q14"])
                self.assertEqual(len(result["intents"]), 1)
                if "中国" in text:
                    self.assertEqual(result["intents"][0]["jurisdictions"], ["cn", "vn"])
                self.assert_spans(result)
        separate = self.run_query("股东能看公司章程吗？股东名册应记载哪些事项？", sides=["cn"])
        self.assertEqual({row["id"] for row in separate["questions"]}, {"q14", "q48"})
        self.assertEqual(len(separate["intents"]), 2)

    def test_nearby_subjects_do_not_force_unrelated_questions(self):
        self.add_natural_topics()
        pairs = {
            "q5": ("董事会成员任期是多少年？", "大学董事会能决定什么？", "股东会要几个人出席才能开会？"),
            "q6": ("公司分红汇到境外要交多少税？", "派息所得税率是多少？"),
            "q10": ("公司应向哪个登记机关申请注册？", "公司注册地址变更登记费用是多少？"),
            "q13": ("公司增资时原股东能优先认购股份吗？", "卖股份的所得税率是多少？"),
            "q14": ("股东能看其他股东的个人医疗资料吗？", "股东能查看员工个人信息吗？"),
            "q15": ("股东大会可以委托别人代理投票吗？", "股东会要几个人到场才能开会？", "股东会不召集，持股达到法定比例的股东能自行召集吗？", "股东会出席比例是多少？"),
            "q21": ("股东可以委托他人代为投票吗？", "替公司签合同要交多少印花税？"),
            "q29": ("一人公司股东财产混同要承担连带责任吗？", "股东出资尚未到期能要求加速到期吗？"),
            "q60": ("实用新型专利能保护几年？", "作者去世后的著作权保护多少年？"),
            "q64": ("商标近似侵权怎么赔偿？", "商标侵权诉讼时效多少年？"),
            "q99": ("劳动仲裁裁决怎么撤销？", "第三人能请求撤销法院判决吗？", "公司决议可以撤销吗？", "法院可以撤销民事判决吗？", "撤销有哪些条件？"),
        }
        for qid, texts in pairs.items():
            for text in texts:
                with self.subTest(question=qid, text=text):
                    result = self.run_query(text, sides=["cn"])
                    self.assertNotIn(qid, [row["id"] for row in result["questions"]])
                    self.assertNotIn(qid, [hit["question_id"] for hit in result["hits"]])
                    self.assert_spans(result)

    def test_broad_topics_offer_catalog_choices_without_evidence_or_cases(self):
        self.add_natural_topics()
        for text, options in (
            ("中国股东权益", {"q6", "q14", "q15", "q13", "q29"}),
            ("中国股东会有哪些规定？", {"q5", "q15", "q21"}),
            ("中国公司法如何规定？", {"q5", "q6", "q14", "q21", "q29"}),
            ("中国股东能不能分红？", {"q6"}),
            ("中国专利保护多少年？", {"q60"}),
        ):
            with self.subTest(text=text), mock.patch.object(query, "related_cases") as cases:
                result = query.run_query(text, conn=self.conn, include_cases=True)
                self.assertEqual(result["outcome"], "needs_clarification")
                self.assertEqual(result["questions"], [])
                self.assertEqual(result["hits"], [])
                self.assertEqual(result["cases"], [])
                cases.assert_not_called()
                self.assertTrue(result["clarifications"])
                selected = {option["question_id"] for item in result["clarifications"] for option in item["options"]}
                self.assertEqual(selected, options)
                for item in result["clarifications"]:
                    intent = result["intents"][item["intent_index"]]
                    self.assertEqual(intent["text"], item["text"])
                    self.assertEqual(intent["status"], "needs_clarification")
                    for option in item["options"]:
                        row = self.conn.execute("SELECT text FROM question WHERE id=?", (option["question_id"],)).fetchone()
                        self.assertEqual(option["question"], row[0])
                self.assertFalse(result["task_coverage"]["complete_legal_answer"])
                self.assert_spans(result)
        self.assertEqual(self.run_query("中美股东权益有何区别？")["scope"]["unsupported"], ["us"])

    def test_broad_comparisons_return_bounded_source_checked_overviews(self):
        self.add_natural_topics()
        self.add_topic("q35", "异议股东能否请求公司回购股权？", ["股权回购"])
        self.add_topic("q36", "增资时股东有没有优先认缴权？", ["优先认缴"])
        for text, expected in (
            ("中美之间的公司股东的权益差异体现在哪里？", {"q6", "q14", "q15", "q13", "q35", "q36", "q29"}),
            ("中国和越南的公司股东权益有什么区别？", {"q6", "q14", "q15", "q13", "q35", "q36", "q29"}),
            ("中美股东权益有何区别？", {"q6", "q14", "q15", "q13", "q35", "q36", "q29"}),
            ("中国公司治理有哪些差异？", {"q5", "q15", "q21"}),
            ("中国公司治理有哪些规定？", {"q5", "q15", "q21"}),
            ("中美公司法有什么区别？", {"q5", "q6", "q14", "q21", "q29"}),
        ):
            with self.subTest(text=text), mock.patch.object(query, "related_cases") as cases:
                result = query.run_query(text, conn=self.conn, include_cases=True)
                self.assertTrue(result["hits"])
                self.assertEqual({row["id"] for row in result["questions"]}, expected)
                self.assertEqual(result["clarifications"], [])
                self.assertEqual(result["cases"], [])
                cases.assert_not_called()
                overview = result["overviews"][0]
                self.assertEqual(overview["text"], result["intents"][0]["text"])
                self.assertEqual({d["question_id"] for d in overview["dimensions"]}, expected)
                for dimension in overview["dimensions"]:
                    for coverage in dimension["coverage"]:
                        count = sum(h["question_id"] == dimension["question_id"] and
                                    h["jurisdiction"] == coverage["jurisdiction"] for h in result["hits"])
                        self.assertEqual(coverage["hit_count"], count)
                        if coverage["jurisdiction"] == "us":
                            self.assertEqual(coverage["status"], "unsupported_scope")
                for hit in result["hits"]:
                    body = self.conn.execute("SELECT body FROM provision WHERE id=?", (hit["provision_id"],)).fetchone()[0]
                    self.assertEqual(body[hit["quote_start"]:hit["quote_end"]], hit["quote"])
                self.assertFalse(result["task_coverage"]["complete_legal_answer"])
                self.assertFalse(result["task_coverage"]["publishable"])
                self.assert_spans(result)
        missing = {d["question_id"]: d["coverage"][0] for d in self.run_query("中国股东权益有哪些差异？")["overviews"][0]["dimensions"]}
        self.assertEqual(missing["q35"]["status"], "no_materials")
        self.assertEqual(missing["q36"]["hit_count"], 0)

    def test_overview_never_expands_concrete_or_foreign_subjects(self):
        self.add_natural_topics()
        for text in ("中国股东权益差异，特别是股东能看员工病历吗？", "中国公司股东权益差异，董事任期是多少？",
                     "中国投资人的劳动权益有何差异？", "大学董事会治理结构有什么不同？"):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual(result["overviews"], [])
                self.assertEqual(result["hits"], [])
        concrete = self.run_query("中美股东能看公司的账本吗？")
        self.assertEqual([q["id"] for q in concrete["questions"]], ["q14"])
        self.assertEqual(concrete["overviews"], [])

    def test_overview_phrasing_synonyms_keep_original_unicode_and_us(self):
        self.add_natural_topics()
        self.add_topic("q35", "异议股东能否请求公司回购股权？", ["股权回购"])
        self.add_topic("q36", "增资时股东有没有优先认缴权？", ["优先认缴"])
        expected = {"q6", "q14", "q15", "q13", "q35", "q36", "q29"}
        for phrase in ("体现在哪里", "体现在哪儿", "体现在哪些方面", "体现在哪些地方",
                       "表现在哪儿", "反映在哪里", "有哪些不同之处", "有什么不一样", "有何差别"):
            text = "背景说明：𠮷。  中美之间的公司股东的权益差异" + phrase + "？\n"
            with self.subTest(phrase=phrase):
                result = self.run_query(text)
                self.assertEqual({q["id"] for q in result["questions"]}, expected)
                self.assertEqual(len(result["overviews"]), 1)
                self.assertEqual(result["scope"]["requested"], ["cn", "us"])
                self.assertEqual(result["scope"]["unsupported"], ["us"])
                self.assertEqual({h["jurisdiction"] for h in result["hits"]}, {"cn"})
                self.assertEqual(result["request"]["question"], text)
                self.assert_spans(result)

    def test_absent_focus_topic_never_emits_unknown_catalog_id(self):
        result = self.run_query("中美股东权益差异有哪些，尤其是知情权？")
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["overviews"], [])
        self.assertNotIn("q14", [qid for i in result["intents"] for qid in i["question_ids"]])
        self.assert_spans(result)

    def test_recognized_focus_retains_overview_and_inherits_only_its_context(self):
        self.add_natural_topics()
        for cue in ("，尤其是", ",特别是", "尤其是", "，重点关注"):
            for focus in ("知情权", "股东知情权", "股东能看公司的账本吗", "知情权如何行使"):
                text = "背景说明：𠮷。越南公司住所？中美股东权益差异有哪些" + cue + focus + "？"
                with self.subTest(cue=cue, focus=focus):
                    result = self.run_query(text)
                    self.assertEqual(len(result["overviews"]), 1)
                    overview = result["intents"][result["overviews"][0]["intent_index"]]
                    focused = next(i for i in result["intents"] if i["question_ids"] == ["q14"])
                    self.assertEqual(overview["jurisdictions"], ["cn"])
                    self.assertEqual(focused["jurisdictions"], ["cn"])
                    self.assertEqual(focused["unsupported"], ["us"])
                    self.assertNotIn("retrieval_mode", focused)
                    self.assertEqual({h["jurisdiction"] for h in result["hits"] if h["question_id"] == "q14"}, {"cn"})
                    self.assertEqual(result["clarifications"], [])
                    self.assert_spans(result)

    def test_focus_explicit_local_scope_and_exclusions_are_not_overwritten(self):
        self.add_natural_topics()
        for local, supported, unsupported in (("美国", [], ["us"]), ("越南", ["vn"], []),
                                               ("中国", ["cn"], [])):
            text = "中美股东权益差异有哪些，尤其是" + local + "的知情权？"
            with self.subTest(local=local):
                result = self.run_query(text)
                self.assertEqual(len(result["overviews"]), 1)
                focused = next(i for i in result["intents"] if i["question_ids"] == ["q14"])
                self.assertEqual(focused["jurisdictions"], supported)
                self.assertEqual(focused["unsupported"], unsupported)
                self.assertEqual(focused["text"], "尤其是" + local + "的知情权")
                self.assert_spans(result)
        excluded = self.run_query("中国、美国除外：股东权益差异有哪些，尤其是知情权？")
        self.assertEqual(excluded["scope"]["excluded"], ["us"])
        self.assertTrue(excluded["overviews"])
        self.assertTrue(all("us" not in i.get("unsupported", []) for i in excluded["intents"]))
        for phrase in ("不要讨论知情权", "不包括知情权", "不需要查询美国知情权"):
            text = "中美股东权益差异有哪些，尤其是" + phrase + "？"
            with self.subTest(phrase=phrase):
                result = self.run_query(text)
                self.assertEqual(result["overviews"], [])
                self.assertEqual(result["hits"], [])
                self.assertEqual(result["intents"][0]["status"], "needs_clarification")
                self.assertEqual(result["intents"][-1]["status"], "excluded")
                self.assertEqual(result["intents"][-1]["question_ids"], [])
                self.assertIn(phrase, result["intents"][-1]["text"])
                self.assert_spans(result)
        denied = self.run_query("不要讨论股东权益差异，尤其是知情权？", sides=["cn"])
        self.assertEqual(denied["overviews"], [])
        self.assertEqual(denied["hits"], [])
        conflict = self.run_query("中美股东权益差异有哪些，尤其是知情权？", sides=["kr"])
        self.assertTrue(conflict["scope"]["conflicts"])
        self.assertEqual(conflict["overviews"], [])

    def test_unknown_or_excluded_focus_does_not_trigger_overview(self):
        self.add_natural_topics()
        for focus in ("董事任期是多少", "股东能看员工病历吗", "医疗资料有哪些差异",
                      "股东会可以委托代理投票吗", "知情权和董事任期是多少",
                      "不是知情权而是医疗资料", "知情权不涉及哪些医疗资料", "知情权以外的医疗资料"):
            text = "中美公司股东权益差异有哪些，尤其是" + focus + "？"
            with self.subTest(focus=focus):
                result = self.run_query(text)
                self.assertEqual(result["overviews"], [])
                self.assert_spans(result)
        for text in ("中美医疗权益有什么不一样？", "大学董事会差别体现在哪儿？",
                     "中国公司的董事任期有什么不同？", "中美股东权益有哪些医疗差异？"):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual(result["overviews"], [])
                self.assertEqual(result["hits"], [])

    def test_company_form_is_not_shareholder_liability_intent(self):
        self.add_natural_topics()
        for text in ("中国有限责任公司股东会要多少票才能通过决议？",
                     "有限责任公司的股东大会决议需要几成同意？",
                     "有限责任公司股东能看公司的账本吗？",
                     "有限责任公司股东会可以委托代理投票吗？",
                     "有限责任公司董事会成员任期是多少年？",
                     "有限责任公司股东会的责任上限是出资额吗？",
                     "有限责任 公司股东会要多少票通过决议？"):
            with self.subTest(text=text):
                result = self.run_query(text, sides=["cn"])
                self.assertNotIn("q29", query.natural_ids(text))
                self.assertNotIn("q29", [q["id"] for q in result["questions"]])
                self.assert_spans(result)
        vote = self.run_query("中国有限责任公司股东会要多少票才能通过决议？")
        self.assertEqual([q["id"] for q in vote["questions"]], ["q15"])
        for text in ("股东是否承担有限责任？", "有限责任公司股东承担什么责任？",
                     "股东在有限责任公司中承担什么责任？",
                     "有限责任公司股东对公司债务是否承担有限责任？",
                     "有限责任公司的股东是否只以认缴的出资额为限对公司债务承担责任？",
                     "股东是不是只赔认缴出资那么多？"):
            with self.subTest(text=text):
                result = self.run_query(text, sides=["cn"])
                self.assertEqual([q["id"] for q in result["questions"]], ["q29"])
                self.assert_spans(result)
        broad = self.run_query("中美有限责任公司股东权益有哪些差异？")
        self.assertTrue(broad["overviews"])
        english = [{"id": "q29", "title": "Shareholder liability", "text": "Shareholder liability cap",
                    "terms": ["shareholder liability cap"]}]
        self.assertEqual([row["id"] for row in query.rank("shareholder liability cap", english, None)[0]], ["q29"])

    def add_multilingual_boundary_topics(self):
        """保留真实目录中的英文词，避免纯中文 fixture 掩盖通用排名误匹配。"""
        self.add_natural_topics()
        self.add_topic("q11", "股东可以用哪些财产出资？财产权是否转移？",
                       ["出资", "share", "share capital"], "股东的出资财产应转移到公司名下。")
        self.add_topic("q23", "国家出资公司管理者由谁任免？",
                       ["国有独资", "doanh nghiệp nhà nước"], "国有独资公司管理者由国家任免。")
        self.conn.execute("PRAGMA query_only=OFF")
        for qid, terms in (("q5", ["director", "Board of Directors"]),
                           ("q14", ["inspect", "inspection", "books of account"]),
                           ("q21", ["director", "managing director"])):
            self.conn.execute("UPDATE question SET in_terms=? WHERE id=?",
                              (json.dumps(terms, ensure_ascii=False), qid))
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")

    def test_additional_subject_action_rephrasings_preserve_exact_request(self):
        self.add_natural_topics()
        for text, qid in (
            ("中国持股人可以翻公司的账册吗？", "q14"),
            ("中国持股人能调阅公司财务报表吗？", "q14"),
            ("中国股东大会和董事会分别负责哪些事项？", "q5"),
            ("中国把股权转卖给外人要其他股东点头吗？", "q13"),
            ("中国谁获授权签署公司协议？", "q21"),
            ("中国股东大会决议需超过半数同意吗？", "q15"),
        ):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual([row["id"] for row in result["questions"]], [qid])
                self.assertEqual({hit["question_id"] for hit in result["hits"]}, {qid})
                self.assertEqual(result["outcome"], "materials_available")
                self.assertEqual(result["request"]["question"], text)
                self.assertFalse(result["task_coverage"]["publishable"])
                self.assert_spans(result)

    def test_unlisted_subject_action_paraphrases_report_a_gap_without_substitution(self):
        self.add_natural_topics()
        for text in ("中国出资人能翻公司账册吗？", "中国股东能查公司的财务账册吗？",
                     "中国持股人可以调阅员工健康档案吗？"):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual(result["outcome"], "no_match")
                self.assertEqual(result["questions"], [])
                self.assertEqual(result["hits"], [])
                self.assertTrue(any(gap["kind"] == "unmatched_intent" for gap in result["gaps"]))
                self.assertEqual(result["overviews"], [])
                self.assert_spans(result)

    def test_local_negation_does_not_spread_to_independent_positive_requests(self):
        self.add_natural_topics()
        text = ("中国股东能调阅公司章程吗？不查日本的表决门槛，"
                "只回答中国股东大会决议需三分之二同意吗？")
        result = self.run_query(text)
        self.assertEqual(result["scope"]["resolved"], ["cn"])
        self.assertEqual(result["scope"]["excluded"], ["jp"])
        self.assertEqual(result["scope"]["unsupported"], [])
        self.assertEqual(result["outcome"], "materials_available")
        self.assertEqual([i["question_ids"] for i in result["intents"]], [["q14"], [], ["q15"]])
        self.assertEqual(result["intents"][1]["status"], "excluded")
        self.assertEqual({(h["question_id"], h["jurisdiction"]) for h in result["hits"]},
                         {("q14", "cn"), ("q15", "cn")})
        self.assert_spans(result)

    def test_uncollected_countries_with_natural_actions_never_default_to_seven_sides(self):
        self.add_natural_topics()
        for text, code, qid in (("菲律宾持股人能调阅公司章程吗？", "ph", "q14"),
                                ("意大利谁获授权签署公司协议？", "it", "q21"),
                                ("New Zealand invention patent duration?", "nz", "q60")):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual(result["outcome"], "unsupported_scope")
                self.assertEqual(result["scope"]["requested"], [code])
                self.assertEqual(result["scope"]["resolved"], [])
                self.assertEqual(result["scope"]["unsupported"], [code])
                self.assertEqual([q["id"] for q in result["questions"]], [qid])
                self.assertEqual(result["hits"], [])
                self.assertTrue(any(g["kind"] == "unsupported_scope" and g["jurisdiction"] == code
                                    for g in result["gaps"]))
                self.assert_spans(result)

    def test_long_unknown_professional_issue_keeps_gap_with_supported_connectives(self):
        self.add_natural_topics()
        known = "中国持股人能调阅公司财务报表吗"
        unknown = "business judgment rule有哪些例外"
        for separator in ("？", "以及", "，"):
            for position in (0, 1, 2):
                background = "背景说明：𠮷" + "详" * 310 + "。"
                text = (background + known + separator + unknown + "？" if position == 0 else
                        known + separator + background + unknown + "？" if position == 1 else
                        known + separator + unknown + "？" + background)
                with self.subTest(separator=separator, position=position):
                    result = self.run_query(text)
                    self.assertEqual(result["outcome"], "partial")
                    self.assertEqual([q["id"] for q in result["questions"]], ["q14"])
                    self.assertTrue(any(g["kind"] == "unmatched_intent" and g["text"] == unknown
                                        for g in result["gaps"]))
                    self.assertEqual(result["request"]["question"], text)
                    self.assertFalse(result["task_coverage"]["publishable"])
                    self.assert_spans(result)

    def test_non_shareholder_inspection_subject_is_not_silently_replaced(self):
        self.add_multilingual_boundary_topics()
        for text in ("In China, may employees inspect books of account?",
                     "中国员工能查阅会计账簿吗？",
                     "In China, can shareholders inspect medical records?",
                     "In China, can shareholders inspect comic books?"):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual(result["outcome"], "no_match")
                self.assertEqual(result["questions"], [])
                self.assertEqual(result["hits"], [])
                self.assertTrue(any(g["kind"] == "unmatched_intent" for g in result["gaps"]))
                self.assert_spans(result)

    def test_unlisted_shareholder_alias_does_not_authorize_financial_assistance(self):
        self.add_natural_topics()
        self.add_topic("q40", "公司能否出钱或提供担保，帮助他人购买本公司的股份？",
                       ["财务资助", "financial assistance"], "公司为他人购买股份提供财务资助。")
        text = "中国股份持有人可以调阅会计账册吗？"
        result = self.run_query(text)
        self.assertEqual(result["outcome"], "no_match")
        self.assertEqual(result["questions"], [])
        self.assertEqual(result["hits"], [])
        self.assertTrue(any(g["kind"] == "unmatched_intent" for g in result["gaps"]))
        self.assert_spans(result)

    def test_english_shareholders_does_not_become_share_contribution(self):
        self.add_multilingual_boundary_topics()
        text = "In China, can shareholders inspect books of account?"
        result = self.run_query(text)
        self.assertEqual([q["id"] for q in result["questions"]], ["q14"])
        self.assertEqual({h["question_id"] for h in result["hits"]}, {"q14"})
        self.assertEqual(result["request"]["question"], text)
        self.assert_spans(result)

    def test_unknown_english_director_issue_is_not_decision_authority(self):
        self.add_multilingual_boundary_topics()
        text = "In China, what is the director business judgment rule?"
        result = self.run_query(text)
        self.assertEqual(result["outcome"], "no_match")
        self.assertEqual(result["questions"], [])
        self.assertEqual(result["hits"], [])
        self.assertTrue(any(g["kind"] == "unmatched_intent" for g in result["gaps"]))
        self.assert_spans(result)

    def test_adversative_negation_never_retrieves_excluded_topic_in_inherited_country(self):
        self.add_natural_topics()
        for cue in ("但不问", "可是不问", "不过不问"):
            text = "中国股东能查阅公司章程，" + cue + "韩国商标续展？"
            with self.subTest(cue=cue):
                result = self.run_query(text)
                self.assertEqual(result["scope"]["excluded"], ["kr"])
                self.assertEqual([q["id"] for q in result["questions"]], ["q14"])
                self.assertFalse(any(h["question_id"] == "q64" for h in result["hits"]))
                self.assertEqual(result["intents"][-1]["status"], "excluded")
                self.assertEqual(result["intents"][-1]["question_ids"], [])
                self.assertEqual(result["outcome"], "materials_available")
                self.assert_spans(result)

    def test_english_country_negation_is_not_a_positive_unsupported_request(self):
        self.add_multilingual_boundary_topics()
        text = "Do not query Germany; only query China invention patent duration?"
        result = self.run_query(text)
        self.assertEqual(result["scope"]["requested"], ["cn"])
        self.assertEqual(result["scope"]["excluded"], ["de"])
        self.assertEqual(result["scope"]["unsupported"], [])
        self.assertEqual([q["id"] for q in result["questions"]], ["q60"])
        self.assertEqual(result["intents"][0]["status"], "excluded")
        self.assertEqual(result["outcome"], "materials_available")
        self.assert_spans(result)
        phrase_rows = [{"id": "q23", "title": "任免事项", "text": "任免事项", "terms": ["doanh nghiệp nhà nước"]}]
        self.assertEqual([row["id"] for row in query.rank("doanh nghiệp nhà nước", phrase_rows, None)[0]], ["q23"])
        self.assertEqual(query.rank("Do not query anything", phrase_rows, None)[0], [])

    def test_unknown_professional_issue_after_english_or_verb_connector_is_not_swallowed(self):
        self.add_natural_topics()
        for text, qid, unknown in (
            ("In China, how long is the trademark duration and what is the patent exhaustion doctrine?",
             "q64", "patent exhaustion doctrine"),
            ("中国持股人能调阅公司财务报表吗 and what is the business judgment rule?",
             "q14", "business judgment rule"),
            ("中国持股人能翻公司的账册并解释商业判断规则的免责范围吗？",
             "q14", "商业判断规则"),
            ("背景说明：𠮷。" + "背景说明。" * 70 +
             "中国持股人能调阅公司财务报表吗 and what is the business judgment rule?",
             "q14", "business judgment rule"),
        ):
            with self.subTest(text=text):
                result = self.run_query(text)
                self.assertEqual(result["request"]["question"], text)
                self.assertEqual([q["id"] for q in result["questions"]], [qid])
                self.assertFalse(result["task_coverage"]["publishable"])
                self.assertEqual(result["outcome"], "partial")
                self.assertTrue(any(unknown in g["text"] and g["kind"] in
                                    ("unmatched_intent", "needs_clarification") for g in result["gaps"]))
                self.assert_spans(result)

    def test_scope_report_distinguishes_raw_only_missing_and_supported(self):
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("INSERT INTO instrument VALUES ('us-bank', 'us', '银行原文', 'en', '', '法典', '', '', '')")
        self.conn.execute("INSERT INTO provision VALUES ('us-bank-1', 'us-bank', 1, '1', '', '', 'shareholders', ?)", (sha256("shareholders"),))
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        result = self.run_query("中国和美国以及西班牙的公司股东权益有什么区别？")
        coverage = {item["jurisdiction"]: item for item in result["scope_coverage"]}
        self.assertEqual(coverage["cn"]["status"], "question_flow_supported")
        self.assertEqual(coverage["us"]["status"], "raw_only")
        self.assertEqual(coverage["us"]["raw_instrument_count"], 1)
        self.assertEqual(coverage["us"]["raw_provision_count"], 1)
        self.assertEqual(coverage["us"]["stored_extract_count"], 0)
        self.assertFalse(coverage["us"]["question_flow_supported"])
        self.assertEqual(coverage["es"]["status"], "not_collected")
        self.assertEqual(result["scope"]["unsupported"], ["us", "es"])
        self.assertNotIn("us", {hit["jurisdiction"] for hit in result["hits"]})
        self.assertIn("选择争点也不会补齐", result["message"])

    def test_overview_metadata_survives_pagination_and_changed_request_is_rejected(self):
        self.add_natural_topics()
        text = "中美公司股东权益有什么区别？"
        first = self.run_query(text, max_hits=1)
        second = self.run_query(text, max_hits=1, cursor=first["pagination"]["next_cursor"])
        self.assertTrue(first["overviews"])
        self.assertNotEqual(first["hits"], second["hits"])
        for key in ("overviews", "scope_coverage", "intents", "gaps", "material_coverage"):
            self.assertEqual(first[key], second[key])
        count = sum(c["hit_count"] for d in first["overviews"][0]["dimensions"] for c in d["coverage"])
        self.assertEqual(count, first["material_coverage"]["hit_count"])
        self.assertGreater(count, len(first["hits"]))
        with self.assertRaises(ValueError):
            self.run_query("中美股东能看公司账本吗？", max_hits=1, cursor=first["pagination"]["next_cursor"])

    def test_overview_preserves_exclusions_conflicts_and_accepted_only(self):
        self.add_natural_topics()
        excluded = self.run_query("中国、美国除外：公司股东权益有什么区别？")
        self.assertNotIn("us", {c["jurisdiction"] for d in excluded["overviews"][0]["dimensions"] for c in d["coverage"]})
        conflict = self.run_query("中美公司股东权益有什么区别？", sides=["kr"])
        self.assertTrue(conflict["scope"]["conflicts"])
        self.assertEqual(conflict["overviews"], [])
        accepted = self.run_query("中国公司股东权益有什么区别？", accepted_only=True)
        self.assertTrue(accepted["overviews"])
        self.assertEqual(accepted["hits"], [])
        self.assertTrue(all(c["hit_count"] == 0 for d in accepted["overviews"][0]["dimensions"] for c in d["coverage"]))
        self.assertFalse(accepted["task_coverage"]["publishable"])

    def test_specific_and_overview_intents_keep_separate_scope_and_evidence(self):
        self.add_natural_topics()
        for separator in ("？", "，", "以及"):
            with self.subTest(separator=separator):
                text = "中国发明专利能保几年" + separator + "中美股东权益有什么区别？"
                with mock.patch.object(query, "related_cases", return_value=[]) as cases:
                    result = query.run_query(text, conn=self.conn, include_cases=True)
                self.assertEqual({row["id"] for row in result["questions"]},
                                 {"q60", "q6", "q14", "q15", "q13", "q29"})
                self.assertEqual(result["clarifications"], [])
                self.assertEqual(len(result["overviews"]), 1)
                overview = result["overviews"][0]
                self.assertNotIn("q60", {d["question_id"] for d in overview["dimensions"]})
                specific = next(intent for intent in result["intents"] if "q60" in intent["question_ids"])
                self.assertEqual(specific["jurisdictions"], ["cn"])
                self.assertNotIn("retrieval_mode", specific)
                self.assertEqual(result["intents"][overview["intent_index"]]["unsupported"], ["us"])
                self.assertEqual(cases.call_count, 1)
                self.assertFalse(result["task_coverage"]["publishable"])
                self.assert_spans(result)

    def test_specific_and_broad_intents_keep_both_materials_and_refinement(self):
        self.add_natural_topics()
        for separator in ("？", "，", "以及"):
            with self.subTest(separator=separator):
                text = "中国发明专利能保几年" + separator + "股东权益还需要考虑哪些具体事实？"
                result = self.run_query(text, sides=["cn"])
                self.assertEqual([row["id"] for row in result["questions"]], ["q60"])
                self.assertEqual({hit["question_id"] for hit in result["hits"]}, {"q60"})
                self.assertEqual(result["outcome"], "partial")
                self.assertEqual(len(result["clarifications"]), 1)
                self.assertEqual(result["clarifications"][0]["text"], "股东权益还需要考虑哪些具体事实")
                self.assert_spans(result)

    def test_natural_profiles_do_not_suppress_other_independent_topics(self):
        self.add_natural_topics()
        self.add_topic("q90", "处理个人信息有哪些合法事由？", ["处理个人信息", "合法事由"],
                       "处理个人信息必须符合合法事由，包括取得个人的同意。")
        for text, expected in (
            ("股东能看公司账本吗以及股东会要多少票通过决议？", {"q14", "q15"}),
            ("公司处理个人信息有哪些合法事由以及谁能替公司签合同？", {"q90", "q21"}),
            ("股东大会和董事会各管什么，董事会成员任期多少年？", {"q5"}),
        ):
            with self.subTest(text=text):
                result = self.run_query(text, sides=["cn"])
                self.assertEqual({row["id"] for row in result["questions"]}, expected)
                self.assertEqual({hit["question_id"] for hit in result["hits"]}, expected)
                self.assert_spans(result)

    def test_shareholder_convening_ratio_does_not_become_voting_threshold(self):
        self.add_natural_topics()
        text = "董事会不召集股东会时，持股达到法定比例的股东能否自行召集？"
        self.add_topic("q45", text, ["自行召集", "法定比例"],
                       "董事会不召集股东会时，达到法定比例的股东可以自行召集。")
        result = self.run_query(text, sides=["cn"])
        self.assertEqual([row["id"] for row in result["questions"]], ["q45"])
        self.assertEqual({hit["question_id"] for hit in result["hits"]}, {"q45"})
        self.assert_spans(result)

    def test_material_paging_preserves_clarifications_and_rejects_refined_request_cursor(self):
        text = "中国发明专利期限？公司住所？股东权益还需要考虑哪些具体事实？"
        first = self.run_query(text, max_hits=1)
        cursor = first["pagination"]["next_cursor"]
        self.assertTrue(cursor)
        second = self.run_query(text, max_hits=1, cursor=cursor)
        self.assertTrue(first["clarifications"])
        for key in ("clarifications", "intents", "scope", "gaps", "task_coverage"):
            self.assertEqual(first[key], second[key])
        self.assertNotEqual(first["hits"], second["hits"])
        with self.assertRaises(ValueError):
            self.run_query("中国发明专利期限？公司住所？股东能不能分红？", max_hits=1, cursor=cursor)

    def test_excluded_broad_topic_has_no_refinement_and_unicode_spans_survive(self):
        self.add_natural_topics()
        text = "背景说明：𠮷。不要讨论股东权益的差异，只问股东能看公司账本吗？"
        result = self.run_query(text, sides=["cn"])
        self.assertEqual([row["id"] for row in result["questions"]], ["q14"])
        self.assertEqual(result["clarifications"], [])
        self.assertTrue(any(item["status"] == "excluded" for item in result["intents"]))
        self.assert_spans(result)

    def test_known_unmatured_pair_preserves_facts_and_suppresses_wrong_topics(self):
        self.add_topic("q3", "股东到期没有缴纳出资应如何处理？",
                       ["出资", "未届出资期限", "不能清偿到期债务"], "股东到期未缴纳出资，应当承担责任。")
        self.add_topic("q18", "公司减少注册资本时怎样通知债权人？",
                       ["债权人", "减少注册资本", "债务"], "公司减少注册资本，应当通知债权人。")
        text = "中国股东出资还没到期，公司还不上到期债务，债权人能否要求提前出资？"
        result = self.run_query(text)
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["questions"], [])
        self.assertEqual(result["outcome"], "no_match")
        self.assertEqual(len(result["intents"]), 1)
        self.assertEqual(result["intents"][0]["text"], text[:-1])
        self.assertIn("unmatured_early_contribution", result["task_coverage"]["known_uncovered_requirements"])
        self.assert_spans(result)
        for text, qid in (("中国股东到期没有缴纳出资？", "q3"),
                          ("中国公司减少注册资本时怎样通知债权人？", "q18")):
            with self.subTest(text=text):
                paired = self.run_query(text)
                self.assertIn(qid, [row["id"] for row in paired["questions"]])
                self.assertTrue(any(hit["question_id"] == qid for hit in paired["hits"]))

    def test_known_besides_consent_pair_is_not_excluded(self):
        self.add_topic("q90", "处理个人信息有哪些合法事由？",
                       ["个人信息", "个人同意", "处理", "事由"], "处理个人信息，可基于个人同意或者订立履行合同的必要。")
        text = "中国处理个人信息，除了取得个人同意，法律还允许基于哪些事由进行处理？"
        result = self.run_query(text)
        self.assertFalse(any(intent["status"] == "excluded" for intent in result["intents"]))
        self.assertTrue(any("除了取得个人同意" in intent["text"] and "哪些事由" in intent["text"]
                            for intent in result["intents"]))
        self.assertIn("q90", [row["id"] for row in result["questions"]])
        self.assert_spans(result)
        paired = self.run_query("不要检索个人同意相关内容，只问中国公司住所？")
        self.assertEqual(paired["intents"][0]["status"], "excluded")
        self.assertEqual([row["id"] for row in paired["questions"]], ["q10"])

    def test_besides_country_addition_and_actual_exclusion_pair(self):
        for text in ("除了中国，韩国也需要查公司住所？", "除了中国之外，韩国也查公司住所？"):
            result = self.run_query(text)
            self.assertEqual(result["scope"]["resolved"], ["cn", "kr"])
            self.assertEqual(result["scope"]["excluded"], [])
            self.assert_spans(result)
        result = self.run_query("除了韩国外，只问中国公司住所？")
        self.assertEqual(result["scope"]["resolved"], ["cn"])
        self.assertEqual(result["scope"]["excluded"], ["kr"])

    def test_known_delay_compensation_pair_never_claims_complete_answer(self):
        plain = self.run_query("中国发明专利的保护期限是多久？")
        self.assertEqual(plain["outcome"], "materials_available")
        combined = self.run_query("中国发明专利的保护期限是多久，授权延迟有补偿吗？")
        self.assertEqual(combined["outcome"], "partial")
        self.assertTrue(combined["hits"])
        self.assertTrue(any(gap["kind"] == "known_requirement_uncovered" for gap in combined["gaps"]))
        self.assertIn("authorization_delay_compensation", combined["task_coverage"]["known_uncovered_requirements"])
        self.assert_spans(combined)
        for result in (plain, combined):
            self.assertFalse(result["task_coverage"]["complete_legal_answer"])
            for key in ("semantic_entailment", "conditions_and_exceptions", "version_validity"):
                self.assertEqual(result["task_coverage"][key], "not_checked")
        strict = self.run_query("中国发明专利期限及授权延迟补偿？", accepted_only=True)
        self.assertEqual(strict["hits"], [])

    def test_material_and_task_coverage_are_independent_of_page(self):
        result = self.run_query("中国公司住所？")
        self.assertEqual(result["material_coverage"]["hit_count"], 1)
        self.assertEqual(result["material_coverage"]["draft_hit_count"], 1)
        self.assertEqual(result["material_coverage"]["accepted_hit_count"], 0)
        self.assertFalse(result["task_coverage"]["publishable"])
        self.assertEqual(result["intents"][0]["material_coverage"]["status"], "available")

    def test_stable_pages_preserve_full_intents_scope_gaps_and_original(self):
        text = "  中国发明专利期限？商标有效期？公司住所？火星签证多久？\n"
        expected = self.run_query(text)
        cursor, pages, collected = "", [], []
        for _ in range(10):
            page = self.run_query(text, max_hits=1, cursor=cursor)
            pages.append(page)
            collected.extend(page["hits"])
            self.assertEqual(page["intents"], expected["intents"])
            self.assertEqual(page["scope"], expected["scope"])
            self.assertEqual(page["gaps"], expected["gaps"])
            self.assertEqual(page["request"]["question"], text)
            self.assertEqual(page["material_coverage"], expected["material_coverage"])
            self.assertLessEqual(query.wire_size(page), 65536)
            self.assert_spans(page)
            cursor = page["pagination"]["next_cursor"]
            if not cursor:
                break
        self.assertEqual(collected, expected["hits"])
        self.assertEqual([page["pagination"]["remaining_count"] for page in pages], [2, 1, 0])
        self.assertEqual([page["pagination"]["returned_count"] for page in pages], [1, 1, 1])
        self.assertFalse(pages[-1]["pagination"]["truncated"])
        self.assertEqual(self.run_query(text, max_hits=1), pages[0])
        self.assertEqual(self.run_query(text, max_hits=1, cursor=pages[0]["pagination"]["next_cursor"]), pages[1])

    def test_byte_budget_counts_utf8_and_does_not_truncate_metadata_or_record(self):
        text = "中国发明专利期限？商标有效期？公司住所？"
        expected = self.run_query(text)
        budget = query.wire_size(expected) - 100
        page = self.run_query(text, byte_budget=budget)
        self.assertLessEqual(query.wire_size(page), budget)
        self.assertTrue(page["pagination"]["truncated"])
        self.assertEqual(page["outcome"], "partial")
        self.assertEqual(page["intents"], expected["intents"])
        self.assertEqual(page["request"]["question"], text)
        self.assertEqual(page["hits"], expected["hits"][:len(page["hits"])])
        with self.assertRaisesRegex(ValueError, "元数据"):
            self.run_query("背景说明" + "详" * 25000 + "。公司住所？", sides=["cn"])
        with self.assertRaisesRegex(ValueError, "byte_budget"):
            self.run_query(text, byte_budget=1)
        # 元数据可容纳而第一条完整材料仍不能容纳时，必须报错而不是返回空页。
        sparse = dict(expected, hits=[], cases=[])
        with self.assertRaisesRegex(ValueError, "byte_budget"):
            self.run_query(text, byte_budget=query.wire_size(sparse) + 50)

    def test_cursor_rejects_tampering_request_params_review_scope_and_source_changes(self):
        text = "中国发明专利期限？商标有效期？公司住所？"
        page = self.run_query(text, max_hits=1)
        cursor = page["pagination"]["next_cursor"]
        for kwargs in ({"cursor": cursor[:-1] + ("0" if cursor[-1] != "0" else "1")},
                       {"cursor": "v1.999." + "0" * 64}, {"cursor": 3},
                       {"cursor": cursor, "max_hits": 2}, {"cursor": cursor, "byte_budget": 65535},
                       {"cursor": cursor, "accepted_only": True}, {"cursor": cursor, "sides": ["cn", "vn"]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_query(text, **({"max_hits": 1} | kwargs))
        with self.assertRaises(ValueError):
            self.run_query(text + "背景说明。", max_hits=1, cursor=cursor)
        # 非展示字段变化也使旧 cursor 失效。
        self.conn.execute("PRAGMA query_only=OFF")
        self.conn.execute("UPDATE finding SET gloss_zh='元数据变更' WHERE provision_id='cn-q64'")
        self.conn.commit()
        self.conn.execute("PRAGMA query_only=ON")
        with self.assertRaisesRegex(ValueError, "来源已变化"):
            self.run_query(text, max_hits=1, cursor=cursor)

    def test_page_argument_types_reject_booleans_and_invalid_limits(self):
        for kwargs in ({"max_hits": 0}, {"max_hits": True}, {"max_hits": "2"},
                       {"byte_budget": 0}, {"byte_budget": False}, {"byte_budget": 3.5}, {"cursor": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_query("中国公司住所？", **kwargs)

    def test_connection_lifetime_factory_and_invalid_input(self):
        before = self.conn.row_factory
        self.run_query("公司住所？", sides=["cn"])
        self.assertIs(self.conn.row_factory, before)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM question").fetchone()[0], 4)
        self.assertEqual(self.conn.execute("PRAGMA query_only").fetchone()[0], 1)
        for kwargs in ({"question": None}, {"question": 123}, {"question": ""},
                       {"question_id": "q8"}, {"question_id": "q999"}, {"question_id": 60},
                       {"question": "公司住所", "accepted_only": "true"},
                       {"question": "公司住所", "include_cases": 1},
                       {"question": "公司住所", "conn": object()}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                query.run_query(**({"conn": self.conn, "include_cases": False} | kwargs))
        self.assertIs(self.conn.row_factory, before)


class CasesTest(unittest.TestCase):
    def setUp(self):
        self.conn = fixture()
        self.patches = [mock.patch.object(query, "CASE_DB", mock.Mock(is_file=lambda: True)),
                        mock.patch.object(query.sqlite3, "connect", side_effect=self.case_fixture)]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.conn.close()

    @staticmethod
    def case_fixture(*args, **kwargs):
        conn = SQL_CONNECT(":memory:")
        conn.execute("CREATE TABLE cases (id TEXT, origin TEXT, jurisdiction TEXT, category TEXT, category_zh TEXT, "
                     "case_number TEXT, title TEXT, decided TEXT, summary TEXT, focus TEXT, status TEXT)")
        for code in ("cn", "in", "vn"):
            for topic in ("公司住所", "商标有效期", "发明专利保护"):
                conn.execute("INSERT INTO cases VALUES (?, 'guiding', ?, 'commercial', '商事', '1', ?, '', ?, '', ?)",
                             (code + topic, code, topic + "争议", topic + "相关事实，尚需核验。",
                              "accepted" if topic == "公司住所" else "draft"))
            conn.execute("INSERT INTO cases VALUES (?, 'guiding', ?, 'commercial', '商事', '2', '无关公司诉讼', '', '', '', 'draft')",
                         (code + "unrelated", code))
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        return conn

    def test_cases_filtered_by_actual_intent_country(self):
        result = query.run_query("中国公司住所？印度商标有效期？", conn=self.conn)
        self.assertEqual({case["id"] for case in result["cases"]}, {"cn公司住所", "in商标有效期"})
        for case in result["cases"]:
            self.assertTrue(case["matched_terms"])
            self.assertTrue(case["match_reason"])
            self.assertTrue(case["origin"])
            self.assertEqual(len(case["intent_indexes"]), 1)

    def test_no_category_fallback_or_excluded_topic_cases(self):
        self.assertEqual(query.related_cases("股权穿越虫洞", sides=["cn"]), [])
        result = query.run_query("不要讨论商标有效期，只问中国公司住所？", conn=self.conn)
        self.assertEqual([case["id"] for case in result["cases"]], ["cn公司住所"])
        self.assertEqual(query.run_query("美国公司住所？", conn=self.conn)["cases"], [])

    def test_accepted_only_and_legacy_cases_without_status(self):
        result = query.run_query("中国公司住所？商标有效期？", conn=self.conn, accepted_only=True)
        self.assertEqual([case["id"] for case in result["cases"]], ["cn公司住所"])
        self.assertEqual(result["cases"][0]["status_label"], "已审定")
        legacy = self.case_fixture()
        legacy.execute("PRAGMA query_only=OFF")
        legacy.execute("ALTER TABLE cases DROP COLUMN status")
        legacy.execute("PRAGMA query_only=ON")
        with mock.patch.object(query.sqlite3, "connect", return_value=legacy):
            self.assertEqual(query.related_cases("公司住所", sides=["cn"], accepted_only=True), [])

    def test_cases_share_count_and_byte_budget_with_hits_across_pages(self):
        text = "中国公司住所？商标有效期？"
        expected = query.run_query(text, conn=self.conn)
        records, cursor = [], ""
        for _ in range(10):
            page = query.run_query(text, conn=self.conn, max_hits=1, cursor=cursor)
            records.extend(("hits", item) for item in page["hits"])
            records.extend(("cases", item) for item in page["cases"])
            self.assertEqual(page["pagination"]["returned_count"], 1)
            self.assertLessEqual(query.wire_size(page), page["pagination"]["byte_budget"])
            self.assertEqual(page["material_coverage"]["case_count"], 2)
            cursor = page["pagination"]["next_cursor"]
            if not cursor:
                break
        self.assertEqual(records, [("hits", item) for item in expected["hits"]] +
                         [("cases", item) for item in expected["cases"]])
        budget = query.wire_size(expected) - 50
        page = query.run_query(text, conn=self.conn, byte_budget=budget)
        self.assertLessEqual(query.wire_size(page), budget)
        self.assertTrue(page["pagination"]["truncated"])
        self.assertTrue(page["pagination"]["next_cursor"])
        self.assertGreater(page["pagination"]["remaining_count"], 0)
        with self.assertRaises(ValueError):
            query.run_query(text, conn=self.conn, byte_budget=budget, include_cases=False,
                            cursor=page["pagination"]["next_cursor"])

    def test_cursor_rejects_case_source_change_even_when_summary_preview_unchanged(self):
        text = "中国公司住所？商标有效期？"
        first = query.run_query(text, conn=self.conn, max_hits=1)
        original_fixture = self.case_fixture

        def changed(*args, **kwargs):
            conn = original_fixture()
            conn.execute("PRAGMA query_only=OFF")
            conn.execute("UPDATE cases SET decided='2026-01-01' WHERE id='cn公司住所'")
            conn.commit()
            conn.execute("PRAGMA query_only=ON")
            return conn

        with mock.patch.object(query.sqlite3, "connect", side_effect=changed), self.assertRaisesRegex(ValueError, "来源已变化"):
            query.run_query(text, conn=self.conn, max_hits=1, cursor=first["pagination"]["next_cursor"])

    def test_known_arbitration_and_software_case_pairs_require_business_issue(self):
        conn = SQL_CONNECT(":memory:")
        conn.execute("CREATE TABLE cases (id TEXT, origin TEXT, jurisdiction TEXT, category_zh TEXT, "
                     "case_number TEXT, title TEXT, decided TEXT, summary TEXT, focus TEXT, status TEXT)")
        rows = [
            ("wrong-resolution", "公司决议撤销之诉", "撤销公司决议争议", "撤销公司决议"),
            ("wrong-third-party", "第三人撤销之诉", "请求撤销第三人诉讼", "第三人撤销"),
            ("arbitration", "撤销仲裁裁决争议", "仲裁裁决撤销的程序争点", "撤销仲裁裁决"),
            ("wrong-software-party", "甲软件公司诉乙公司进出口代理合同纠纷", "甲软件公司提出进出口代理费用争议", "进出口代理"),
            ("software", "软件著作权侵权争议", "计算机软件著作权保护争议", "软件著作权"),
        ]
        conn.executemany("INSERT INTO cases VALUES (?, 'guiding', 'cn', '商事', '1', ?, '', ?, ?, 'draft')", rows)
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        # 每次 related_cases 关闭其连接，因此每项测试使用内存快照副本。
        def copied(*args, **kwargs):
            other = SQL_CONNECT(":memory:")
            conn.backup(other)
            return other
        try:
            with mock.patch.object(query.sqlite3, "connect", side_effect=copied):
                self.assertEqual([row["id"] for row in query.related_cases("撤销仲裁裁决", sides=["cn"],
                                                                          terms=["撤销", "仲裁裁决"])], ["arbitration"])
                self.assertEqual([row["id"] for row in query.related_cases("公司决议撤销", sides=["cn"],
                                                                          terms=["公司决议", "撤销"])], ["wrong-resolution"])
                software = query.related_cases("软件著作权保护", sides=["cn"], terms=["软件", "著作权"])
                self.assertEqual([row["id"] for row in software], ["software"])
                self.assertTrue(all(row["relation_review"] == "lexical_draft" for row in software))
                self.assertEqual(query.related_cases("软件著作权保护", sides=["cn"], terms=["软件", "著作权"],
                                                     accepted_only=True), [])
        finally:
            conn.close()

    def test_include_cases_false_does_not_open_case_db(self):
        with mock.patch.object(query.sqlite3, "connect", side_effect=AssertionError("不应打开案例库")):
            result = query.run_query("中国公司住所？", conn=self.conn, include_cases=False)
        self.assertEqual(result["cases"], [])


class CLITest(unittest.TestCase):
    def invoke(self, arguments, stdin="", mocked=True):
        output = io.StringIO()
        result = {"status": "ok", "scope": {"conflicts": []}, "trace": []}
        with mock.patch.object(sys, "argv", [str(SCRIPT)] + arguments), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(output):
            if mocked:
                with mock.patch.object(query, "run_query", return_value=result) as call:
                    query.main()
                return json.loads(output.getvalue()), call.call_args
            with self.assertRaises(SystemExit) as exit_code:
                query.main()
            self.assertEqual(exit_code.exception.code, 1)
        return json.loads(output.getvalue())

    def test_inline_file_and_stdin_args(self):
        payload = {"question": " 中国公司住所？ ", "sides": ["cn"], "accepted_only": True}
        encoded = json.dumps(payload, ensure_ascii=False)
        inline, call = self.invoke(["--args", encoded])
        self.assertEqual(inline["status"], "ok")
        self.assertEqual(call.args, (payload["question"], "", ["cn"]))
        self.assertEqual(call.kwargs, {"accepted_only": True, "include_cases": True,
                                       "max_hits": 50, "byte_budget": 65536, "cursor": ""})
        _, stdin_call = self.invoke(["--args", "-"], encoded)
        self.assertEqual(stdin_call, call)
        with mock.patch.object(Path, "read_text", return_value="\ufeff" + encoded) as read:
            _, file_call = self.invoke(["--args", "D:/temporary-query-args.json"])
        read.assert_called_once_with(encoding="utf-8")
        self.assertEqual(file_call, call)

    def test_nested_args_and_accepted_flag(self):
        payload = {"functionCall": {"args": json.dumps({"question": "公司住所？", "side": "cn"})}}
        _, call = self.invoke(["--args", json.dumps(payload), "--accepted-only"])
        self.assertEqual(call.args, ("公司住所？", "", ["cn"]))
        self.assertTrue(call.kwargs["accepted_only"])
        _, call = self.invoke(["--question", "-", "--side", "cn"], "  公司住所？\n")
        self.assertEqual(call.args[0], "  公司住所？\n")

    def test_cli_args_conflicts_visible(self):
        encoded = json.dumps({"question": "商标有效期？", "sides": ["in"]})
        result, call = self.invoke(["--args", encoded, "--question", "公司住所？", "--side", "cn"])
        self.assertEqual(result["outcome"], "needs_clarification")
        self.assertEqual(len(result["scope"]["conflicts"]), 2)
        self.assertEqual(call.args, ("公司住所？", "", ["cn"]))

    def test_cli_and_args_page_options_are_identical_and_conflicts_visible(self):
        payload = {"question": "中国公司住所？", "sides": ["cn"], "include_cases": False,
                   "max_hits": 3, "byte_budget": 12000, "cursor": "v1.1." + "a" * 64}
        _, from_args = self.invoke(["--args", json.dumps(payload)])
        _, from_cli = self.invoke(["--question", payload["question"], "--side", "cn", "--no-cases",
                                   "--max-hits", "3", "--byte-budget", "12000", "--cursor", payload["cursor"]])
        self.assertEqual(from_args, from_cli)
        self.assertEqual(from_args.kwargs["cursor"], payload["cursor"])
        payload["cursor"] = ""
        result, call = self.invoke(["--args", json.dumps(payload), "--max-hits", "2"])
        self.assertEqual(call.kwargs["max_hits"], 2)
        self.assertEqual(result["scope"]["conflicts"][0]["parameter"], "max_hits")
        result = self.invoke(["--args", json.dumps(dict(payload, cursor="old")), "--max-hits", "2"], mocked=False)
        self.assertEqual(result["status"], "error")

    def test_invalid_cli_json_returns_error_exit_one(self):
        for arguments in (["--args", "{"], ["--args", "[]"], ["--args", '{"question": 3}'],
                          ["--args", '{"question":"公司住所", "sides":[1]}'],
                          ["--args", '{"question":"公司住所", "accepted_only":"true"}'],
                          ["--args", '{"question":"公司住所", "max_hits":true}'],
                          ["--args", '{"question":"公司住所", "include_cases":1}'],
                          ["--args", '{"question":"公司住所", "byte_budget":0}'],
                          ["--args", '{"question":"公司住所", "cursor":3}'],
                          ["--question", "公司住所", "--byte-budget", "1"],
                          ["--question", "公司住所", "--max-hits", "0"],
                          ["--unknown"], ["--question", "-", "--args", "-"]):
            with self.subTest(arguments=arguments):
                result = self.invoke(arguments, mocked=False)
                self.assertEqual(result["status"], "error")
                self.assertTrue(result["message"])


@unittest.skipUnless(query.DB.is_file() and not query.DB.with_name('demo.json').is_file(), '需要完整开发库')
class RealDatabaseTest(unittest.TestCase):
    def test_patent_protection_comparison_does_not_retrieve_income_tax(self):
        conn = query.connect()
        try:
            rows, _ = query.questions(conn)
            self.assertIn("q84", {row["id"] for row in rows})
            for text in ("中美两国的企业对于专利的保护有什么不同啊？？",
                         "中美两国的企业对于专利的保护有什么差异啊？？",
                         "中美两国的企业对于专利的保护有何异同？",
                         "请问有什么不同？", "比较一下异同和差异？", "对比有什么区别？"):
                with self.subTest(text=text):
                    self.assertEqual(query.rank(text, rows, None)[0], [])
                    result = query.run_query(text, conn=conn, include_cases=False)
                    self.assertEqual(result["questions"], [])
                    self.assertEqual(result["hits"], [])
                    self.assertEqual(result["request"]["question"], text)
                    for intent in result["intents"]:
                        self.assertEqual(text[intent["start"]:intent["end"]], intent["text"])
                    if text.startswith("中美"):
                        self.assertEqual(result["scope"]["requested"], ["cn", "us"])
                        self.assertEqual(result["scope"]["unsupported"], ["us"])
            tax = query.run_query("中国企业所得税是否区分居民企业和非居民企业？",
                                  conn=conn, include_cases=False)
            self.assertIn("q84", [row["id"] for row in tax["questions"]])
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
        finally:
            conn.close()

    def test_report_examples_against_readonly_database(self):
        conn = query.connect()
        try:
            for text in ("发明专利期限？商标有效期？公司住所？",
                         "背景说明。" * 64 + "发明专利保护多少年？"):
                result = query.run_query(text, sides=["cn"], conn=conn, include_cases=False)
                self.assertEqual(result["outcome"], "materials_available")
                self.assertTrue(result["hits"])
                for hit in result["hits"]:
                    row = conn.execute("SELECT body, body_sha256 FROM provision WHERE id=?", (hit["provision_id"],)).fetchone()
                    self.assertEqual(row["body"][hit["quote_start"]:hit["quote_end"]], hit["quote"])
                    self.assertEqual(row["body_sha256"], hit["body_sha256"])
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
        finally:
            conn.close()

    def test_all_public_catalog_questions_retrieve_their_own_topic(self):
        conn = query.connect()
        try:
            rows, _ = query.questions(conn)
            self.assertTrue(rows)
            for row in rows:
                variants = (row["text"], "请问，" + row["text"],
                            row["text"].replace("是否", "是不是").replace("能否", "能不能"),
                            row["text"].replace("有权", ""))
                for text in variants:
                    with self.subTest(question=row["id"], text=text):
                        matched = [item["id"] for item in query.rank(text, rows, None)[0]]
                        self.assertIn(row["id"], matched)
                        if row["id"] == "q45":
                            self.assertNotIn("q15", matched)
        finally:
            conn.close()

    def test_real_governance_paraphrases_and_broad_china_us_refinement(self):
        conn = query.connect()
        try:
            for text in ("中国和越南的股东会和董事会分别有权决定哪些事项？",
                         "中国和越南的股东会和董事会分别决定哪些事项？",
                         "中国和越南的股东大会和董事会各管什么？"):
                with self.subTest(text=text):
                    result = query.run_query(text, conn=conn, include_cases=False)
                    self.assertEqual([row["id"] for row in result["questions"]], ["q5"])
                    self.assertEqual({hit["jurisdiction"] for hit in result["hits"]}, {"cn", "vn"})
                    self.assertEqual(result["clarifications"], [])
                    for hit in result["hits"]:
                        body = conn.execute("SELECT body FROM provision WHERE id=?", (hit["provision_id"],)).fetchone()[0]
                        self.assertEqual(body[hit["quote_start"]:hit["quote_end"]], hit["quote"])
            broad = query.run_query("中美之间的公司股东的权益差异体现在哪里？", conn=conn)
            self.assertEqual(broad["outcome"], "partial")
            self.assertTrue(broad["hits"])
            self.assertEqual({h["jurisdiction"] for h in broad["hits"]}, {"cn"})
            self.assertEqual(broad["cases"], [])
            self.assertEqual(broad["scope"]["requested"], ["cn", "us"])
            self.assertEqual(broad["clarifications"], [])
            options = broad["overviews"][0]["dimensions"]
            self.assertEqual({item["question_id"] for item in options}, {"q6", "q14", "q15", "q13", "q35", "q36", "q29"})
            us = next(item for item in broad["scope_coverage"] if item["jurisdiction"] == "us")
            self.assertEqual(us["status"], "raw_only")
            self.assertGreater(us["raw_provision_count"], 0)
            self.assertEqual(us["stored_extract_count"], 0)
            for dimension in options:
                self.assertEqual(next(c for c in dimension["coverage"] if c["jurisdiction"] == "us")["hit_count"], 0)
            option = next(item for item in options if item["question_id"] == "q14")
            refined = query.run_query("中国、美国：" + option["question"], conn=conn, include_cases=False)
            self.assertEqual([row["id"] for row in refined["questions"]], ["q14"])
            self.assertEqual(refined["scope"]["requested"], ["cn", "us"])
            self.assertEqual(refined["scope"]["unsupported"], ["us"])
            self.assertEqual({hit["jurisdiction"] for hit in refined["hits"]}, {"cn"})
            self.assertEqual(refined["outcome"], "partial")
        finally:
            conn.close()

    def test_targeted_overview_focus_and_company_form_against_readonly_sources(self):
        conn = query.connect()
        try:
            baseline = query.run_query("中美之间的公司股东的权益差异体现在哪里？",
                                       conn=conn, include_cases=False)
            expected = {"q6", "q14", "q15", "q13", "q35", "q36", "q29"}
            for text in ("中美之间的公司股东的权益差异体现在哪儿？",
                         "中美股东权益差异有哪些，尤其是知情权？"):
                with self.subTest(text=text):
                    result = query.run_query(text, conn=conn, include_cases=False)
                    self.assertEqual({q["id"] for q in result["questions"]}, expected)
                    self.assertEqual(len(result["overviews"]), 1)
                    self.assertEqual(result["hits"], baseline["hits"])
                    self.assertEqual(result["scope"]["unsupported"], ["us"])
                    for intent in result["intents"]:
                        self.assertEqual(text[intent["start"]:intent["end"]], intent["text"])
                    if "尤其是" in text:
                        focused = next(i for i in result["intents"] if i["question_ids"] == ["q14"])
                        self.assertEqual(focused["jurisdictions"], ["cn"])
                        self.assertEqual(focused["unsupported"], ["us"])
            vote = query.run_query("中国有限责任公司股东会要多少票才能通过决议？",
                                   conn=conn, include_cases=False)
            self.assertEqual([q["id"] for q in vote["questions"]], ["q15"])
            self.assertTrue(vote["hits"])
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
        finally:
            conn.close()

    def test_known_report_failures_and_pairs_against_current_sources(self):
        early = "中国股东出资还没到期，公司还不上到期债务，债权人能否要求提前出资？"
        result = query.run_query(early, include_cases=False)
        self.assertEqual(result["questions"], [])
        self.assertEqual(result["hits"], [])
        self.assertEqual(len(result["intents"]), 1)
        self.assertEqual(result["intents"][0]["text"], early[:-1])
        paired = query.run_query("中国公司减少注册资本时怎样通知债权人？", include_cases=False)
        self.assertTrue(any(row["id"] == "q18" for row in paired["questions"]))
        delay = query.run_query("中国发明专利的保护期限是多久，授权延迟有补偿吗？", include_cases=False)
        self.assertEqual(delay["outcome"], "partial")
        self.assertTrue(delay["hits"])
        self.assertIn("authorization_delay_compensation", delay["task_coverage"]["known_uncovered_requirements"])
        consent = query.run_query("中国处理个人信息，除了取得个人同意，法律还允许基于哪些事由进行处理？",
                                  include_cases=False)
        self.assertFalse(any(intent["status"] == "excluded" for intent in consent["intents"]))
        self.assertTrue(any(row["id"] == "q90" for row in consent["questions"]))
        self.assertFalse(consent["task_coverage"]["complete_legal_answer"])
        q99 = query.run_query("中国撤销仲裁裁决有哪些事由？")
        self.assertIn("q99", [row["id"] for row in q99["questions"]])
        self.assertNotIn("q90", [row["id"] for row in q99["questions"]])
        self.assertEqual(q99["cases"], [], "当前库的公司决议/第三人撤销材料不能推荐给仲裁裁决撤销")
        mixed = query.run_query("中国处理个人信息有哪些合法事由？中国撤销仲裁裁决有哪些事由？", include_cases=False)
        self.assertTrue({"q90", "q99"}.issubset({row["id"] for row in mixed["questions"]}))
        software = query.related_cases("中国软件著作权的保护期限", sides=["cn"], terms=["软件", "著作权"])
        self.assertFalse(any("进出口代理" in row["title"] for row in software))

    def test_five_full_questions_obey_default_budget_and_exhaust_stable_pages(self):
        conn = query.connect()
        try:
            rows = conn.execute("SELECT text FROM question WHERE id IN ('q5','q9','q10','q15','q16') ORDER BY id").fetchall()
            text = "；".join(row["text"] for row in rows)
            expected = query.run_query(text, conn=conn, include_cases=False, max_hits=1000, byte_budget=2000000)
            self.assertGreater(len(expected["hits"]), 50)
            cursor, seen = "", []
            for _ in range(20):
                page = query.run_query(text, conn=conn, include_cases=False, cursor=cursor)
                self.assertLessEqual(query.wire_size(page), 65536)
                self.assertLessEqual(page["pagination"]["returned_count"], 50)
                self.assertEqual(page["request"]["question"], text)
                self.assertEqual(page["intents"], expected["intents"])
                self.assertEqual(page["gaps"], expected["gaps"])
                seen.extend(page["hits"])
                cursor = page["pagination"]["next_cursor"]
                if not cursor:
                    break
            self.assertFalse(cursor)
            self.assertEqual(seen, expected["hits"])
        finally:
            conn.close()

    def test_cli_process_errors_and_accepted_only(self):
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        success = subprocess.run([sys.executable, "-B", str(SCRIPT), "--question", "中国公司住所？", "--accepted-only"],
                                 capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        self.assertEqual(success.returncode, 0, success.stderr)
        result = json.loads(success.stdout)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(all(hit["status"] == "accepted" for hit in result["hits"]))
        self.assertTrue(all(case["status"] == "accepted" for case in result["cases"]))
        failed = subprocess.run([sys.executable, "-B", str(SCRIPT), "--question", ""],
                                capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stdout)["status"], "error")


if __name__ == "__main__":
    unittest.main()
